"""风格池与因子分的盘后影子运行、记录与评估（不下单、不写交易主库）。

每个交易日收盘后（复权日线同步完成后）运行：
1. 读取近 700 自然日的等比复权宽表，计算因子与可交易股票池；
2. 用截至当日“标签已完全可见”的窗口滚动计算因子 IC 权重，生成全池因子分；
3. 拉取估值快照与（按预算轮转的）财务指标，生成各风格候选池；
4. 计算沪深300 双通道仓位上限（影子）；
5. 全部写入 ``data/style_shadow.db``。

评估时按“t 日收盘信号、t+1 开盘买入、持有 h 日后开盘卖出、扣双边成本”计算，
并与同日可交易池等权、以及现有选股器候选（candidate_outcomes）对比。
"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Optional

import numpy as np
import pandas as pd

from config import DATA_DIR
from strategy import style_pools as sp

logger = logging.getLogger("strategy.style_shadow")

STYLE_SHADOW_DB = os.environ.get("STYLE_SHADOW_DB", os.path.join(DATA_DIR, "style_shadow.db"))
PANEL_CALENDAR_DAYS = 700
ROUND_TRIP_COST = 0.0003 * 2 + 0.0005 + 0.0005 * 2  # 佣金双边 + 印花税 + 滑点双边
INDICATOR_BUDGET = int(os.environ.get("STYLE_INDICATOR_BUDGET", "400"))
INDICATOR_STALE_DAYS = 120
PROMOTION_MIN_SIGNAL_DAYS = 20
ML_HISTORY_BARS = 120          # 计算 pooled ML 特征所需的日线长度（ma60 + 余量）
ML_PROMOTION_MIN_DAYS = 20     # ML 分进入风格内排序前所需的成熟信号日
ML_PROMOTION_MIN_RANK_IC = 0.02
# v2（相对价位 + 5 日超额标签）在 2026-11-27 回放后事先定下的前向门槛：10 日口径（与实盘持有期一致），
# 成熟信号≥20 天、RankIC≥0.02、且每 10 天取一个样本的不重叠 t≥2。不按前向结果再调整。
ML_V2_HORIZONS = (5, 10, 20)
ML_V2_GATE_HORIZON = 10
ML_V2_MIN_DAYS = 20
ML_V2_MIN_RANK_IC = 0.02
ML_V2_MIN_T = 2.0
LAYA_HORIZONS = (1, 5)          # 1 日窗口不重叠，作为门槛口径；5 日仅作参考
LAYA_PROMOTION_MIN_DAYS = 20
LAYA_PROMOTION_MIN_RANK_IC = 0.02
LAYA_MIN_CODES_PER_DAY = 8
PROMOTION_MIN_EXCESS_5D = 0.003

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS runs (date TEXT PRIMARY KEY, created_at TEXT, summary TEXT)""",
    """CREATE TABLE IF NOT EXISTS style_candidates (date TEXT, style TEXT, code TEXT, rank INTEGER,
        score REAL, detail TEXT, PRIMARY KEY (date, style, code)) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS factor_weights (date TEXT, factor TEXT, weight REAL, ic_mean REAL,
        ic_ir REAL, sign_stability REAL, samples INTEGER, PRIMARY KEY (date, factor)) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS factor_scores (date TEXT, code TEXT, score REAL,
        PRIMARY KEY (date, code)) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS market_exposure (date TEXT PRIMARY KEY, cap REAL, long_on INTEGER,
        short_on INTEGER, close REAL, source TEXT)""",
    """CREATE TABLE IF NOT EXISTS valuations (date TEXT, code TEXT, name TEXT, pe_ttm REAL, pb_mrq REAL,
        ps_ttm REAL, pcf_ttm REAL, PRIMARY KEY (date, code)) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS fundamentals (code TEXT PRIMARY KEY, report TEXT, fetched_at TEXT,
        roe REAL, np_yoy REAL, rev_yoy REAL, gross_margin REAL, debt_ratio REAL, cash_content REAL)""",
    """CREATE TABLE IF NOT EXISTS ml_scores (date TEXT, code TEXT, score REAL, model_version TEXT,
        PRIMARY KEY (date, code)) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS ml_scores_v2 (date TEXT, code TEXT, score REAL, model_version TEXT,
        PRIMARY KEY (date, code)) WITHOUT ROWID""",
)

INDICATOR_FIELDS = {
    "index_weighted_avg_roe": "roe",
    "calculate_parent_holder_net_profit_yoy_growth_ratio": "np_yoy",
    "calculate_operating_income_yoy_growth_ratio": "rev_yoy",
    "sale_gross_margin": "gross_margin",
    "assets_debt_ratio": "debt_ratio",
    "net_profit_cash_content": "cash_content",
}


def connect(db_path: str = None, readonly: bool = False) -> sqlite3.Connection:
    path = os.path.abspath(db_path or STYLE_SHADOW_DB)
    if readonly:
        if not os.path.exists(path):
            raise FileNotFoundError(path)
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=60)
    conn.execute("PRAGMA journal_mode=WAL")
    for statement in SCHEMA:
        conn.execute(statement)
    return conn


# ── 外部快照（估值、财务指标） ─────────────────────────────────────


def latest_report(today: datetime) -> str:
    """按披露截止日推断最新可得财报期：4/30 年报+一季报，8/31 中报，10/31 三季报。"""
    y, m = today.year, today.month
    if m >= 11:
        return f"{y}-3"
    if m >= 9:
        return f"{y}-2"
    if m >= 5:
        return f"{y}-1"
    return f"{y - 1}-4"


def _previous_report(report: str) -> str:
    year, quarter = (int(part) for part in report.split("-"))
    return f"{year - 1}-4" if quarter == 1 else f"{year}-{quarter - 1}"


def _float(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def refresh_valuations(conn, client, codes: List[str], date: str) -> int:
    rows = []
    for offset in range(0, len(codes), 100):
        batch = codes[offset:offset + 100]
        try:
            items = client.get_valuations(batch).get("item") or []
        except Exception as exc:  # noqa: BLE001 - 估值缺失时风格池按无估值降级
            logger.warning("估值快照获取失败(%s只): %s", len(batch), type(exc).__name__)
            continue
        for item in items:
            code = str(item.get("ticker") or str(item.get("thscode") or "")[:6])
            rows.append((date, code, str(item.get("name") or ""), _float(item.get("pe_ttm")),
                         _float(item.get("pb_mrq")), _float(item.get("ps_ttm")), _float(item.get("pcf_ttm"))))
    conn.executemany("INSERT OR REPLACE INTO valuations VALUES (?,?,?,?,?,?,?)", rows)
    return len(rows)


def _parse_indicators(payload) -> Dict[str, Optional[float]]:
    out = {}
    for ability in (payload or {}).get("abilities") or []:
        for indicator in ability.get("indicators") or []:
            name = INDICATOR_FIELDS.get(indicator.get("index_id"))
            if name:
                out[name] = _float(indicator.get("value"))
    return out


def refresh_fundamentals(conn, client, codes: List[str], today: datetime, budget: int = INDICATOR_BUDGET) -> int:
    """按预算轮转刷新财务指标：先补缺失，再补报告期落后或超过 120 天未刷新的。"""
    target = latest_report(today)
    known = {row[0]: (row[1], row[2]) for row in conn.execute("SELECT code, report, fetched_at FROM fundamentals")}
    stale_before = (today - timedelta(days=INDICATOR_STALE_DAYS)).isoformat()

    def priority(code):
        if code not in known:
            return 0
        report, fetched = known[code]
        if report != target:
            return 1 if (fetched or "") < today.strftime("%Y-%m-%d") else 3
        return 2 if (fetched or "") < stale_before else 9

    queue = sorted((code for code in codes if priority(code) < 9), key=priority)[:max(0, budget)]
    done = 0
    for code in queue:
        values = {}
        report = target
        for candidate in (target, _previous_report(target)):
            try:
                values = _parse_indicators(client.get_indicators(code, candidate))
            except Exception:  # noqa: BLE001 - 单只失败不影响其他
                values = {}
            if values.get("roe") is not None:
                report = candidate
                break
        if not values:
            continue
        conn.execute(
            "INSERT OR REPLACE INTO fundamentals VALUES (?,?,?,?,?,?,?,?,?)",
            (code, report, today.isoformat(timespec="seconds"), *(values.get(k) for k in
             ("roe", "np_yoy", "rev_yoy", "gross_margin", "debt_ratio", "cash_content"))))
        done += 1
        if done % 50 == 0:
            conn.commit()
    return done


# ── 大盘仓位上限（影子） ─────────────────────────────────────────


def market_exposure(main_db: str = None) -> Optional[dict]:
    """沪深300 双通道仓位上限；读取主库 k_daily 的指数日线（只读）。"""
    from strategy.trend_channel import dtc_states
    path = main_db or os.path.join(DATA_DIR, "quant.db")
    try:
        with closing(sqlite3.connect(f"file:{os.path.abspath(path)}?mode=ro", uri=True, timeout=30)) as conn:
            frame = pd.read_sql_query(
                "SELECT date, high, low, close FROM k_daily WHERE code='000300' AND source='tencent_index' ORDER BY date",
                conn)
    except (sqlite3.Error, pd.errors.DatabaseError):
        return None
    if len(frame) < 200:
        return None
    frame = frame.set_index("date").astype(float)
    long_on, short_on = dtc_states(frame["high"], frame["low"], frame["close"])
    cap = 1.0 if (long_on.iloc[-1] and short_on.iloc[-1]) else (0.3 if long_on.iloc[-1] else 0.0)
    return {"date": frame.index[-1], "cap": cap, "long_on": int(long_on.iloc[-1]),
            "short_on": int(short_on.iloc[-1]), "close": float(frame["close"].iloc[-1]), "source": "k_daily:000300"}


# ── 每日运行 ───────────────────────────────────────────────────────


def _load_snapshot(conn, date: str):
    valuations = pd.read_sql_query(
        "SELECT code, name, pe_ttm, pb_mrq FROM valuations WHERE date=(SELECT MAX(date) FROM valuations WHERE date<=?)",
        conn, params=(date,)).set_index("code")
    fundamentals = pd.read_sql_query("SELECT * FROM fundamentals", conn).set_index("code")
    return valuations, fundamentals


def _ml_frames(panel: Dict[str, pd.DataFrame], asof: str, codes: Iterable[str]) -> Dict[str, pd.DataFrame]:
    """把复权宽表切成 pooled ML 需要的单股日线。

    ML 特征含绝对价位（均线/ATR），训练用 k_daily 前复权口径；这里把后复权价按截至日的
    不复权收盘整体缩放，得到截至日价位一致的等比前复权序列，涨跌幅取复权收盘的日收益。
    """
    pos = list(panel["close"].index).index(asof)
    window = slice(max(0, pos - ML_HISTORY_BARS + 1), pos + 1)
    frames = {}
    for code in codes:
        if code not in panel["close"].columns:
            continue
        adj_close = panel["close"][code].iloc[window]
        raw_last, adj_last = panel["raw_close"][code].iloc[pos], adj_close.iloc[-1]
        if not (raw_last > 0 and adj_last > 0):
            continue
        scale = raw_last / adj_last
        frame = pd.DataFrame({column: panel[column][code].iloc[window] * scale
                              for column in ("open", "high", "low", "close")})
        frame["volume"] = panel["volume"][code].iloc[window]
        frame["amount"] = panel["amount"][code].iloc[window]
        frame["pctChg"] = adj_close.pct_change() * 100
        frames[code] = frame.dropna(subset=["close"])
    return frames


def record_ml_scores(conn, panel: Dict[str, pd.DataFrame], asof: str, codes: Iterable[str],
                     predict_fn=None) -> dict:
    """影子记录风格池成员的 pooled ML 分（不参与选股/交易），供 ``evaluate`` 计算 RankIC。

    只在截至日为面板最新日、且模型数据截止不晚于截至日时记录，避免回补历史时用到未来训练的模型。
    """
    if asof != panel["close"].index[-1]:
        return {"status": "skipped", "reason": "not_latest_date"}
    if predict_fn is None:
        from strategy.pooled_ml import predict_frames as predict_fn
    scores, metadata = predict_fn(_ml_frames(panel, asof, codes))
    cutoff = str(metadata.get("data_cutoff") or "")
    if not scores:
        return {"status": "unavailable", "reason": metadata.get("reason", "no_scores")}
    if cutoff > asof:
        return {"status": "skipped", "reason": f"model_cutoff_after_asof({cutoff})"}
    version = str(metadata.get("model_version") or "")
    conn.execute("DELETE FROM ml_scores WHERE date=?", (asof,))
    conn.executemany("INSERT INTO ml_scores VALUES (?,?,?,?)",
                     [(asof, code, float(score), version) for code, score in scores.items()])
    return {"status": "ok", "scored": len(scores), "model_version": version}


def run_daily(*, date: str = None, client=None, adjusted_db: str = None, db_path: str = None,
              main_db: str = None, fetch_external: bool = True, panel: Dict[str, pd.DataFrame] = None,
              now: datetime = None) -> dict:
    """计算并记录某个收盘日的风格池、因子权重/分数与大盘仓位上限。"""
    from data import adjusted_daily
    now = now or datetime.now()
    if panel is None:
        start = (now - timedelta(days=PANEL_CALENDAR_DAYS)).strftime("%Y-%m-%d")
        panel = adjusted_daily.load_panel(start, date, db_path=adjusted_db)
    if not panel:
        return {"status": "unavailable", "reason": "复权日线库为空，请先运行 --adjusted-daily-sync"}
    factors = sp.compute_factors(panel)
    universe = sp.universe_mask(panel, factors)
    dates = list(panel["close"].index)
    asof = date or dates[-1]
    if asof not in dates:
        return {"status": "unavailable", "reason": f"复权日线缺少 {asof}"}
    pos = dates.index(asof)
    codes = sorted(universe.columns[universe.loc[asof].fillna(False).astype(bool)])

    with closing(connect(db_path)) as conn:
        external = {"valuations": 0, "fundamentals": 0}
        if fetch_external and client is not None and getattr(client, "available", False):
            external["valuations"] = refresh_valuations(conn, client, codes, asof)
            conn.commit()
            external["fundamentals"] = refresh_fundamentals(conn, client, codes, now)
            conn.commit()
        valuations, fundamentals = _load_snapshot(conn, asof)
        if not valuations.empty:
            # 名称含 ST/退 的从当日股票池剔除（历史 ST 状态不可得，仅对有快照的日期生效）
            bad = valuations.index[valuations["name"].fillna("").str.upper().str.contains("ST|退", regex=True)]
            universe.loc[asof, universe.columns.intersection(bad)] = False
            codes = [code for code in codes if code not in set(bad)]

        weights = sp.ic_weights(factors, universe, sp.forward_returns(panel, sp.ICConfig().horizon), pos)
        scores = sp.factor_scores(factors, universe, asof, weights)
        pools = sp.select_pools(factors, universe, asof, valuations=valuations,
                                fundamentals=fundamentals if not fundamentals.empty else None, scores=scores)
        exposure = market_exposure(main_db)
        pool_codes = sorted({code for frame in pools.values() for code in frame["code"]})
        try:
            ml = record_ml_scores(conn, panel, asof, pool_codes)
        except Exception as exc:  # noqa: BLE001 - ML 影子失败不影响风格池
            logger.warning("风格池 ML 影子打分失败: %s", exc)
            ml = {"status": "error", "reason": type(exc).__name__}
        try:
            from strategy import style_ml_v2
            ml_v2 = style_ml_v2.record(conn, panel, asof, pool_codes)
        except Exception as exc:  # noqa: BLE001 - v2 影子失败不影响风格池与 v1
            logger.warning("风格池 ML v2 影子打分失败: %s", exc)
            ml_v2 = {"status": "error", "reason": type(exc).__name__}

        conn.execute("DELETE FROM style_candidates WHERE date=?", (asof,))
        for style, frame in pools.items():
            extra = [c for c in frame.columns if c not in ("code", "rank", "score")]
            conn.executemany("INSERT INTO style_candidates VALUES (?,?,?,?,?,?)", [
                (asof, style, row["code"], int(row["rank"]), float(row["score"]),
                 json.dumps({c: (None if pd.isna(row[c]) else round(float(row[c]), 6)) for c in extra}))
                for _, row in frame.iterrows()])
        conn.executemany("INSERT OR REPLACE INTO factor_weights VALUES (?,?,?,?,?,?,?)", [
            (asof, name, stat.get("weight"), stat.get("ic_mean"), stat.get("ic_ir"),
             stat.get("sign_stability"), stat.get("samples")) for name, stat in weights.items()])
        conn.execute("DELETE FROM factor_scores WHERE date=?", (asof,))
        conn.executemany("INSERT INTO factor_scores VALUES (?,?,?)",
                         [(asof, code, float(value)) for code, value in scores.items()])
        if exposure:
            conn.execute("INSERT OR REPLACE INTO market_exposure VALUES (?,?,?,?,?,?)",
                         (exposure["date"], exposure["cap"], exposure["long_on"], exposure["short_on"],
                          exposure["close"], exposure["source"]))
        summary = {
            "status": "ok", "date": asof, "universe": len(codes),
            "pools": {style: int(len(frame)) for style, frame in pools.items()},
            "active_factors": {k: round(v["weight"], 3) for k, v in weights.items() if v.get("weight")},
            "market_exposure_cap": exposure["cap"] if exposure else None, "external": external,
            "ml": ml, "ml_v2": ml_v2,
        }
        conn.execute("INSERT OR REPLACE INTO runs VALUES (?,?,?)",
                     (asof, now.isoformat(timespec="seconds"), json.dumps(summary, ensure_ascii=False)))
        conn.commit()
    return summary


# ── 评估与晋级门槛 ─────────────────────────────────────────────────


def _legacy_candidates(main_db: str, since: str) -> pd.DataFrame:
    try:
        with closing(sqlite3.connect(f"file:{os.path.abspath(main_db)}?mode=ro", uri=True, timeout=30)) as conn:
            frame = pd.read_sql_query(
                "SELECT observation_date AS date, code FROM candidate_outcomes WHERE observation_date>=? "
                "GROUP BY observation_date, code", conn, params=(since,))
    except (sqlite3.Error, pd.errors.DatabaseError):
        return pd.DataFrame(columns=["date", "code"])
    frame["style"] = "legacy_picker"
    return frame


def evaluate(*, db_path: str = None, adjusted_db: str = None, main_db: str = None,
             horizons=(5, 20), since: str = None, panel=None, laya_dir: str = None) -> dict:
    """按风格汇总已成熟样本的扣费收益，并与等权股票池、现有选股器对比。"""
    from data import adjusted_daily
    with closing(connect(db_path, readonly=True)) as conn:
        picks = pd.read_sql_query("SELECT date, style, code FROM style_candidates"
                                  + (" WHERE date>=?" if since else ""), conn,
                                  params=(since,) if since else ())
    if picks.empty:
        return {"status": "empty", "styles": {}}
    first = picks["date"].min()
    main_db = main_db or os.path.join(DATA_DIR, "quant.db")
    picks = pd.concat([picks, _legacy_candidates(main_db, first)], ignore_index=True)
    if panel is None:
        start = (datetime.strptime(first, "%Y-%m-%d") - timedelta(days=400)).strftime("%Y-%m-%d")
        panel = adjusted_daily.load_panel(start, db_path=adjusted_db)
    factors = sp.compute_factors(panel)
    universe = sp.universe_mask(panel, factors)
    result = {"status": "ok", "styles": {}, "horizons": list(horizons)}
    for h in horizons:
        fwd = sp.forward_returns(panel, h) - ROUND_TRIP_COST
        bench = fwd.where(universe).mean(axis=1)
        stacked = fwd.stack().rename("ret").reset_index()
        stacked.columns = ["date", "code", "ret"]
        merged = picks.merge(stacked, on=["date", "code"], how="inner").dropna(subset=["ret"])
        merged["excess"] = merged["ret"] - merged["date"].map(bench)
        for style, group in merged.groupby("style"):
            daily = group.groupby("date")[["ret", "excess"]].mean()
            info = result["styles"].setdefault(style, {})
            info[f"{h}d"] = {
                "signal_days": int(len(daily)), "picks": int(len(group)),
                "mean_net": float(daily["ret"].mean()), "mean_excess": float(daily["excess"].mean()),
                "win_rate": float((group["ret"] > 0).mean()),
                "days_beating_universe": float((daily["excess"] > 0).mean()),
            }
    result["ml"] = _ml_rank_ic(db_path, panel, horizons, since)
    result["ml_v2"] = _ml_v2_rank_ic(db_path, panel, since)
    result["laya_text"] = _laya_text_rank_ic(laya_dir, panel, since)
    for style, info in result["styles"].items():
        five = info.get("5d") or {}
        legacy = (result["styles"].get("legacy_picker") or {}).get("5d") or {}
        info["promotion_ready"] = bool(
            style not in ("legacy_picker", "trend_strength")
            and five.get("signal_days", 0) >= PROMOTION_MIN_SIGNAL_DAYS
            and five.get("mean_excess", -1) >= PROMOTION_MIN_EXCESS_5D
            and five.get("mean_net", -1) > legacy.get("mean_net", -1)
        )
    return result


def _ml_rank_ic(db_path, panel, horizons, since) -> dict:
    """风格池成员内 pooled ML 分与扣费前瞻收益的逐日 Spearman RankIC。"""
    with closing(connect(db_path, readonly=True)) as conn:
        scores = pd.read_sql_query("SELECT date, code, score FROM ml_scores" + (" WHERE date>=?" if since else ""),
                                   conn, params=(since,) if since else ())
    out = {}
    if scores.empty:
        return out
    for h in horizons:
        fwd = (sp.forward_returns(panel, h) - ROUND_TRIP_COST).stack().rename("ret").reset_index()
        fwd.columns = ["date", "code", "ret"]
        merged = scores.merge(fwd, on=["date", "code"], how="inner").dropna(subset=["ret"])
        ics = [group["score"].corr(group["ret"], method="spearman")
               for _, group in merged.groupby("date") if len(group) >= 10 and group["score"].nunique() > 1]
        ics = [ic for ic in ics if pd.notna(ic)]
        if ics:
            out[f"{h}d"] = {"signal_days": len(ics), "mean_rank_ic": float(np.mean(ics)),
                            "positive_share": float(np.mean([ic > 0 for ic in ics]))}
    gate = out.get("5d") or {}
    out["promotion_ready"] = bool(gate.get("signal_days", 0) >= ML_PROMOTION_MIN_DAYS
                                  and gate.get("mean_rank_ic", 0) >= ML_PROMOTION_MIN_RANK_IC)
    return out


def _ml_v2_rank_ic(db_path, panel, since) -> dict:
    """v2 影子分的池内 RankIC；门槛口径为 10 日，t 值每 10 天取一个样本以避免持有期重叠。"""
    with closing(connect(db_path, readonly=True)) as conn:
        has_table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ml_scores_v2'").fetchone()
        scores = pd.read_sql_query("SELECT date, code, score FROM ml_scores_v2" + (" WHERE date>=?" if since else ""),
                                   conn, params=(since,) if since else ()) if has_table else pd.DataFrame()
    out = {}
    if scores.empty:
        return out
    for h in ML_V2_HORIZONS:
        fwd = (sp.forward_returns(panel, h) - ROUND_TRIP_COST).stack().rename("ret").reset_index()
        fwd.columns = ["date", "code", "ret"]
        merged = scores.merge(fwd, on=["date", "code"], how="inner").dropna(subset=["ret"])
        daily = pd.Series({d: g["score"].corr(g["ret"], method="spearman") for d, g in merged.groupby("date")
                           if len(g) >= 10 and g["score"].nunique() > 1}, dtype=float).dropna().sort_index()
        if daily.empty:
            continue
        sparse = daily.iloc[::h]
        t_stat = (float(sparse.mean() / sparse.std(ddof=1) * np.sqrt(len(sparse)))
                  if len(sparse) > 2 and sparse.std(ddof=1) > 0 else None)
        out[f"{h}d"] = {"signal_days": int(len(daily)), "mean_rank_ic": float(daily.mean()),
                        "positive_share": float((daily > 0).mean()), "t_nonoverlap": t_stat}
    gate = out.get(f"{ML_V2_GATE_HORIZON}d") or {}
    out["promotion_ready"] = bool(gate.get("signal_days", 0) >= ML_V2_MIN_DAYS
                                  and gate.get("mean_rank_ic", 0) >= ML_V2_MIN_RANK_IC
                                  and (gate.get("t_nonoverlap") or 0) >= ML_V2_MIN_T)
    return out


def _laya_text_scores(laya_dir: str = None, since: str = None) -> pd.DataFrame:
    """读取盘后 Laya 个股新闻情绪（data/laya/text_sentiment_<date>.json）。

    情绪分 = (利好条数 - 利空条数) / 已评条数；无新闻的股票不计入。文件在当日 16:05
    收盘后生成，与“t 日收盘信号、t+1 开盘买入”的口径一致。
    """
    import glob
    folder = laya_dir or os.path.join(DATA_DIR, "laya")
    rows = []
    for path in sorted(glob.glob(os.path.join(folder, "text_sentiment_????-??-??.json"))):
        try:
            with open(path, encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, ValueError) as exc:
            logger.warning("Laya 情绪文件无法读取 %s: %s", os.path.basename(path), exc)
            continue
        date = str(payload.get("date") or "")
        if not date or (since and date < since):
            continue
        for code, s in (payload.get("per_stock") or {}).items():
            pos, neu, neg = (int(s.get(k) or 0) for k in ("positive", "neutral", "negative"))
            if pos + neu + neg:
                rows.append((date, str(code), (pos - neg) / (pos + neu + neg)))
    return pd.DataFrame(rows, columns=["date", "code", "score"])


def _laya_text_rank_ic(laya_dir, panel, since) -> dict:
    """Laya 个股新闻情绪与扣费前瞻收益的逐日 RankIC、利空组超额，以及与当日涨跌的相关。

    same_day_rank_ic 用来识别“新闻只是在复述当天行情”：若它很高而前瞻 IC 来自反转/动量，
    情绪分就不是独立信息。
    """
    scores = _laya_text_scores(laya_dir, since)
    out = {}
    if scores.empty:
        return out

    def daily_ic(frame, col):
        ics = [g["score"].corr(g[col], method="spearman") for _, g in frame.groupby("date")
               if len(g) >= LAYA_MIN_CODES_PER_DAY and g["score"].nunique() > 1]
        return [ic for ic in ics if pd.notna(ic)]

    same = (panel["close"] / panel["close"].shift(1) - 1).stack().rename("same").reset_index()
    same.columns = ["date", "code", "same"]
    ics = daily_ic(scores.merge(same, on=["date", "code"]).dropna(subset=["same"]), "same")
    if ics:
        out["same_day_rank_ic"] = float(np.mean(ics))
    for h in LAYA_HORIZONS:
        fwd = (sp.forward_returns(panel, h) - ROUND_TRIP_COST).stack().rename("ret").reset_index()
        fwd.columns = ["date", "code", "ret"]
        merged = scores.merge(fwd, on=["date", "code"], how="inner").dropna(subset=["ret"])
        ics = daily_ic(merged, "ret")
        if not ics:
            continue
        merged["excess"] = merged["ret"] - merged.groupby("date")["ret"].transform("mean")
        neg = merged[merged["score"] < 0]
        out[f"{h}d"] = {"signal_days": len(ics), "mean_rank_ic": float(np.mean(ics)),
                        "positive_share": float(np.mean([ic > 0 for ic in ics])),
                        "negative_picks": int(len(neg)),
                        "negative_excess": float(neg["excess"].mean()) if len(neg) else None}
    gate = out.get("1d") or {}
    out["promotion_ready"] = bool(gate.get("signal_days", 0) >= LAYA_PROMOTION_MIN_DAYS
                                  and gate.get("mean_rank_ic", 0) >= LAYA_PROMOTION_MIN_RANK_IC)
    return out


def format_report(report: dict) -> str:
    if report.get("status") != "ok":
        return "风格影子暂无可评估样本"
    lines = ["风格池影子评估（t+1开盘买入，持有h日后开盘卖出，已扣双边成本）"]
    for style, info in sorted(report["styles"].items()):
        label = sp.STYLE_LABELS.get(style, "现有选股器" if style == "legacy_picker" else style)
        parts = []
        for h in report["horizons"]:
            m = info.get(f"{h}d")
            if m:
                parts.append(f"{h}日: 信号{m['signal_days']}天/{m['picks']}只 净{m['mean_net']*100:+.2f}% "
                             f"超额{m['mean_excess']*100:+.2f}% 胜率{m['win_rate']:.0%}")
        ready = " ✅达到晋级门槛(需人工确认)" if info.get("promotion_ready") else ""
        lines.append(f"- {label}: " + " | ".join(parts) + ready)
    lines.append(f"晋级门槛: 5日成熟信号≥{PROMOTION_MIN_SIGNAL_DAYS}天、相对等权超额≥{PROMOTION_MIN_EXCESS_5D:.1%}、"
                 "且净收益优于现有选股器；达到后仍需人工确认才切换。")
    ml = report.get("ml") or {}
    parts = [f"{h}日: {m['signal_days']}天 RankIC {m['mean_rank_ic']:+.3f}（为正 {m['positive_share']:.0%}）"
             for h in report["horizons"] if (m := ml.get(f"{h}d"))]
    if parts:
        ready = " ✅达到排序门槛(需人工确认)" if ml.get("promotion_ready") else ""
        lines.append("- 池内 ML 分(影子): " + " | ".join(parts) + ready)
        lines.append(f"ML 排序门槛: 5日成熟信号≥{ML_PROMOTION_MIN_DAYS}天且 RankIC≥{ML_PROMOTION_MIN_RANK_IC}。")
    v2 = report.get("ml_v2") or {}
    parts = [f"{h}日: {m['signal_days']}天 RankIC {m['mean_rank_ic']:+.3f}（为正 {m['positive_share']:.0%}"
             + (f"，不重叠t {m['t_nonoverlap']:+.1f}" if m.get("t_nonoverlap") is not None else "") + "）"
             for h in ML_V2_HORIZONS if (m := v2.get(f"{h}d"))]
    if parts:
        ready = " ✅达到排序门槛(需人工确认)" if v2.get("promotion_ready") else ""
        lines.append("- 池内 ML v2 分(影子，相对价位+5日标签): " + " | ".join(parts) + ready)
        lines.append(f"ML v2 门槛: {ML_V2_GATE_HORIZON}日成熟信号≥{ML_V2_MIN_DAYS}天、RankIC≥{ML_V2_MIN_RANK_IC}"
                     f"且不重叠 t≥{ML_V2_MIN_T}。")
    laya = report.get("laya_text") or {}
    parts = []
    for h in LAYA_HORIZONS:
        m = laya.get(f"{h}d")
        if m:
            neg = ("" if m["negative_excess"] is None else
                   f" 利空组{m['negative_picks']}只超额{m['negative_excess']*100:+.2f}%")
            parts.append(f"{h}日: {m['signal_days']}天 RankIC {m['mean_rank_ic']:+.3f}（为正 {m['positive_share']:.0%}）{neg}")
    if parts:
        ready = " ✅达到门槛(需人工确认)" if laya.get("promotion_ready") else ""
        same = (f"；与当日涨跌 RankIC {laya['same_day_rank_ic']:+.3f}" if "same_day_rank_ic" in laya else "")
        lines.append("- Laya 新闻情绪(影子): " + " | ".join(parts) + same + ready)
        lines.append(f"Laya 门槛: 1日(不重叠)信号≥{LAYA_PROMOTION_MIN_DAYS}天且 RankIC≥{LAYA_PROMOTION_MIN_RANK_IC}；"
                     "与当日涨跌高度相关时需先排除“复述行情”。")
    return "\n".join(lines)
