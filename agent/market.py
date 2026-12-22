"""AI 交易员的数据来源：全部复用系统已有行情/历史/风格池/行业/情绪模块，只读，失败降级为空。

对外只有 MarketData 一个类；engine/observation 只依赖它的方法，测试用同接口的假对象替换。
"""
import logging
import math
import os
import re
import sqlite3
from contextlib import closing
from typing import Dict, List, Optional, Tuple

from data.quote_validation import validate_quote

logger = logging.getLogger("agent.market")

INDEX_SYMBOLS = {"hs300": "sh000300", "sse": "sh000001", "chinext": "sz399006"}
STALE_OK_SECONDS = 10 * 24 * 3600   # dry-run 盘外演练时放宽行情时效（只影响演练，不影响真实成交）


def board_limits(code: str, prev_close: float) -> Tuple[Optional[float], Optional[float]]:
    """涨跌停价，口径与 PaperAccount._validate_execution_quote 一致；主板 ST 自 2026-07-06 起也是 10%。"""
    if not prev_close or prev_close <= 0:
        return None, None
    ratio = 0.20 if code.startswith(("300", "301", "302", "688", "689")) else 0.10
    return round(prev_close * (1 + ratio) + 1e-8, 2), round(prev_close * (1 - ratio) + 1e-8, 2)


def _f(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


class MarketData:
    def __init__(self, *, allow_stale: bool = False, adjusted_db: str = None, style_db: str = None):
        self.allow_stale = allow_stale
        self.adjusted_db = adjusted_db
        self.style_db = style_db
        self._history: Dict[str, dict] = {}
        self._history_date: Optional[str] = None   # 日线库最新日期；变化后股票池与历史特征一起失效
        self._universe: Optional[List[str]] = None

    # ── 行情 ────────────────────────────────────────────────────────
    def _fetch_rows(self, symbols: List[str]) -> List[dict]:
        """新浪快照优先，腾讯回退；统一成 dict。KT 行带 data_valid，腾讯行靠 validate_quote 判断。"""
        if not symbols:
            return []
        rows = []
        try:
            from data.kt_realtime import get_kt_client
            frame = get_kt_client().get_realtime_tick(symbols)
            for r in frame.to_dict(orient="records"):
                rows.append({"code": str(r["code"]), "name": str(r.get("name") or ""), "price": _f(r.get("price")),
                             "close_prev": _f(r.get("pre_close")), "open": _f(r.get("open")), "high": _f(r.get("high")),
                             "low": _f(r.get("low")), "volume": _f(r.get("volume_hand")), "amount": _f(r.get("amount_yuan")),
                             "timestamp": str(r.get("time") or ""), "symbol": str(r.get("symbol") or ""),
                             "sec_type": str(r.get("sec_type") or "")})
        except Exception as exc:  # noqa: BLE001
            logger.warning("KT 行情失败，回退腾讯: %s", type(exc).__name__)
        if rows:
            return rows
        try:
            from data.realtime import get_realtime
            for q in get_realtime(symbols):
                rows.append({"code": q.code, "name": q.name, "price": _f(q.price), "close_prev": _f(q.close_prev),
                             "open": _f(q.open), "high": _f(q.high), "low": _f(q.low), "volume": _f(q.volume),
                             "amount": (_f(q.amount) or 0) * 10000, "timestamp": q.timestamp, "symbol": "", "sec_type": ""})
        except Exception as exc:  # noqa: BLE001
            logger.warning("腾讯行情失败: %s", type(exc).__name__)
        return rows

    def _finish(self, row: dict, now) -> dict:
        price, prev = row["price"], row["close_prev"]
        up, down = board_limits(row["code"], prev)
        age = STALE_OK_SECONDS if self.allow_stale else 300
        check = validate_quote(row, expected_code=row["code"], now=now, max_age_seconds=age)
        row.update(up_limit=up, down_limit=down, quote_ok=bool(check.valid), quote_reason=check.reason or "",
                   change_pct=(price / prev - 1) * 100 if price and prev else None)
        return row

    def quotes(self, codes: List[str], now=None) -> Dict[str, dict]:
        from data.adjusted_daily import ELIGIBLE_CODE
        codes = [c for c in dict.fromkeys(str(c) for c in codes) if re.match(ELIGIBLE_CODE, c)]
        out = {}
        for row in self._fetch_rows(codes):
            if row["price"] and row["code"] in codes:
                out[row["code"]] = self._finish(row, now)
        return out

    def index_quotes(self, now=None) -> Dict[str, dict]:
        """沪深300 / 上证 / 创业板指：{name: {price, change_pct}}；失败的指数缺省。"""
        by_symbol = {}
        for row in self._fetch_rows(list(INDEX_SYMBOLS.values())):
            by_symbol[row["symbol"] or ("sh" + row["code"] if row["code"] in ("000001", "000300") else "sz" + row["code"])] = row
        out = {}
        for name, symbol in INDEX_SYMBOLS.items():
            row = by_symbol.get(symbol)
            if row and row["price"] and row["close_prev"]:
                out[name] = {"price": row["price"], "change_pct": (row["price"] / row["close_prev"] - 1) * 100}
        return out

    # ── 历史特征（等比复权日线库）──────────────────────────────────
    def _adjusted(self):
        from data import adjusted_daily
        return adjusted_daily

    def _refresh_day(self):
        """日线库有新交易日就清缓存：长驻进程跨日后必须用新的收盘数据。"""
        try:
            with closing(self._adjusted().connect(self.adjusted_db, readonly=True)) as conn:
                last = conn.execute("SELECT MAX(date) FROM bars").fetchone()[0]
        except (FileNotFoundError, sqlite3.Error) as exc:
            logger.warning("日线库不可用: %s", type(exc).__name__)
            return
        if last != self._history_date:
            self._history_date, self._history, self._universe = last, {}, None

    def universe(self) -> List[str]:
        """日线库最新交易日有数据的全部主板+创业板股票；读不到日线库返回空（下次再试）。"""
        self._refresh_day()
        if self._universe is None and self._history_date:
            ad = self._adjusted()
            try:
                with closing(ad.connect(self.adjusted_db, readonly=True)) as conn:
                    rows = conn.execute("SELECT code FROM bars WHERE date=? ORDER BY code", (self._history_date,)).fetchall()
            except (FileNotFoundError, sqlite3.Error) as exc:
                logger.warning("全市场股票池不可用: %s", type(exc).__name__)
                return []
            self._universe = [c for c, in rows if re.match(ad.ELIGIBLE_CODE, c)]
        return self._universe or []

    def history(self, codes: List[str]) -> Dict[str, dict]:
        """每只股票截至最近完成交易日的 ret5/ret20(%)、vol20(日波动%)、avg_amount20(元)。"""
        self._refresh_day()
        missing = [c for c in dict.fromkeys(codes) if c not in self._history]
        if missing:
            self._load_history(missing)
        return {c: self._history[c] for c in codes if self._history.get(c)}

    def _load_history(self, codes: List[str]):
        import datetime as dt
        ad = self._adjusted()
        try:
            with closing(ad.connect(self.adjusted_db, readonly=True)) as conn:
                last = conn.execute("SELECT MAX(date) FROM bars").fetchone()[0]
            start = (dt.date.fromisoformat(last) - dt.timedelta(days=45)).isoformat()
            panel = ad.load_panel(start, last, codes=codes, db_path=self.adjusted_db)
        except (FileNotFoundError, sqlite3.Error, TypeError, ValueError) as exc:
            logger.warning("日线历史不可用: %s", type(exc).__name__)
            panel = {}
        close, amount = panel.get("close"), panel.get("amount")
        for code in codes:
            self._history[code] = {}
            if close is None or code not in close.columns:
                continue
            series = close[code].dropna()
            if len(series) < 21:
                continue
            daily = series.pct_change().dropna().iloc[-20:]
            self._history[code] = {
                "ret5": float(series.iloc[-1] / series.iloc[-6] - 1) * 100,
                "ret20": float(series.iloc[-1] / series.iloc[-21] - 1) * 100,
                "vol20": float(daily.std()) * 100,
                "avg_amount20": float(amount[code].dropna().iloc[-20:].mean()) if amount is not None and code in amount.columns else None,
                "last_date": str(series.index[-1]),
            }

    def closes(self, codes: List[str], start: str, end: str) -> Dict[str, list]:
        """事后评估用：{code: [(date, 复权收盘, 不复权收盘)]}，按日期升序；日线库读不到返回空。"""
        try:
            panel = self._adjusted().load_panel(start, end, codes=list(codes), db_path=self.adjusted_db)
        except (FileNotFoundError, sqlite3.Error, ValueError) as exc:
            logger.warning("日线收盘序列不可用: %s", type(exc).__name__)
            return {}
        adj, raw = panel.get("close"), panel.get("raw_close")
        if adj is None or raw is None:
            return {}
        return {c: [(str(d), float(v), float(raw.at[d, c])) for d, v in adj[c].dropna().items() if raw.at[d, c] == raw.at[d, c]]
                for c in codes if c in adj.columns}

    def hs300_closes(self, end: str) -> Dict[str, float]:
        """沪深300 日收盘 {date: close}（截至 end）；取不到返回空，调用方据此推迟评估而不是写入缺失基准。"""
        try:
            from data.benchmark import load_hs300_history
            frame = load_hs300_history(end)
        except Exception as exc:  # noqa: BLE001
            logger.warning("沪深300 历史不可用: %s", type(exc).__name__)
            return {}
        return {} if frame is None else {str(d)[:10]: float(c) for d, c in zip(frame["date"], frame["close"])}

    # ── 基本面 / 行业 / 情绪 ─────────────────────────────────────────
    def fundamentals(self) -> Dict[str, dict]:
        """最新一日估值与财报：{code: {pe, pb, roe, np_yoy}}；只覆盖部分股票，读不到返回空。
        不提供规则账户的多因子分：实测模型会一律按它排序，选股又收敛回规则风格池。"""
        from strategy.style_shadow import STYLE_SHADOW_DB
        out: Dict[str, dict] = {}
        try:
            with closing(sqlite3.connect(f"file:{self.style_db or STYLE_SHADOW_DB}?mode=ro", uri=True, timeout=10)) as conn:
                for keys, sql in (
                        (("pe", "pb"), "SELECT code, pe_ttm, pb_mrq FROM valuations WHERE date=(SELECT MAX(date) FROM valuations)"),
                        (("roe", "np_yoy"), "SELECT code, roe, np_yoy FROM fundamentals")):
                    for code, *values in conn.execute(sql):
                        out.setdefault(code, {}).update(zip(keys, values))
        except sqlite3.Error as exc:
            logger.warning("基本面数据不可用: %s", type(exc).__name__)
        return out

    def industries(self, codes: List[str]) -> Dict[str, str]:
        from data.industry_map import load_industry_map   # 缓存缺失/损坏时返回空表：行业未知视为不受限
        mapping = load_industry_map()
        return {c: mapping[c] for c in codes if c in mapping}

    def sentiment(self, codes: List[str]) -> dict:
        """Laya 最近一次文本情绪：{date, market:{positive,neutral,negative}, per_stock:{code:{...}}}。"""
        try:
            from strategy.laya_text import load_text_sentiment_summary
            summary = load_text_sentiment_summary()
        except Exception:  # noqa: BLE001
            return {}
        if not summary:
            return {}
        per = summary.get("per_stock") or {}
        return {"date": summary.get("date"), "market": summary.get("market") or {},
                "per_stock": {c: per[c] for c in codes if c in per}}

    def hold_days(self, buy_date: str, today: str) -> int:
        try:
            from scheduler.market_calendar import get_trading_days
            return max(0, len(get_trading_days(buy_date, today)) - 1)
        except Exception:  # noqa: BLE001
            return 0

    # ── 规则账户净值（只读对照）──────────────────────────────────────
    def rule_total_assets(self, date: str) -> Optional[float]:
        from data.database import DB_PATH
        path = os.environ.get("AGENT_RULE_DB", DB_PATH)
        try:
            with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)) as conn:
                for fmt in (date, date.replace("-", "")):
                    row = conn.execute("SELECT total_assets FROM daily_snapshots WHERE date=?", (fmt,)).fetchone()
                    if row and row[0]:
                        return float(row[0])
                row = conn.execute("SELECT total_assets FROM account_state WHERE id=1").fetchone()
                return float(row[0]) if row and row[0] else None
        except sqlite3.Error:
            return None
