"""
每日复盘模块
盈亏归因、信号命中率、持仓检视、次日建议
"""
import json
import os
import logging
from datetime import datetime, timedelta
from typing import Dict, List, Optional
from collections import defaultdict
from dataclasses import dataclass, field, asdict

from config import DATA_DIR, INITIAL_CAPITAL

logger = logging.getLogger("review.daily")

# 复盘数据持久化目录
REVIEW_DIR = os.path.join(DATA_DIR, "reviews")


def _load_hs300_history(date):
    from data.benchmark import load_hs300_history
    try:
        frame = load_hs300_history(date, persist=True)
        if frame is not None and not frame.empty:
            return frame
    except Exception as exc:
        logger.warning("指数专用行情失败: %s", type(exc).__name__)
    from data.history import get_daily
    return get_daily("000300", start_date="20240101", end_date=date.replace("-", ""), refresh=True)


def _fetch_hs300_daily_pct(date: str = None) -> Optional[float]:
    """获取沪深300指定日期日涨跌幅（小数）。失败返回 None。

    最后一根K线必须来自目标日期(非交易日则为其前一交易日)：陈旧K线
    被当作"当日涨跌"会让基准链整体失真。取不到合格K线时返回 None。
    """
    try:
        from scheduler.market_calendar import is_trading_day, prev_trading_day
        target = date or datetime.now().strftime("%Y-%m-%d")
        end = target.replace("-", "")
        df = _load_hs300_history(target)
        if df is None or len(df) < 2 or "close" not in df.columns:
            return None
        last_date = str(df["date"].iloc[-1]).strip()[:10]
        expected = target if is_trading_day(target) else prev_trading_day(target)
        if last_date.replace("-", "") != expected.replace("-", ""):
            logger.warning(
                f"沪深300基准最后K线 {last_date} 早于 {target} 的最近交易日 "
                f"{expected}，基准收益不可用"
            )
            return None
        previous_date = str(df["date"].iloc[-2]).strip()[:10].replace("-", "")
        if previous_date != str(prev_trading_day(expected)).replace("-", ""):
            logger.warning("沪深300缺少前一交易日，不能将多日变化当成当日收益")
            return None
        closes = df["close"].astype(float)
        cur, prev = float(closes.iloc[-1]), float(closes.iloc[-2])
        if prev <= 0:
            return None
        return (cur / prev) - 1.0
    except Exception as exc:
        logger.warning(f"沪深300基准获取失败(不影响复盘): {exc}")
        return None


def _compute_benchmark_pnl_pct(date: str, review_dir: str = None) -> Optional[float]:
    """计算并累计沪深300基准收益率（相对复盘序列起点）。

    缺失日不可当作零收益；累计链有缺口时用相同起点的指数端点重算。
    """
    directory = review_dir or REVIEW_DIR
    prev_bm = 0.0
    files = []
    try:
        if os.path.exists(directory):
            files = sorted(
                f for f in os.listdir(directory)
                if f.startswith("review_") and f.endswith(".json")
                and f.replace("review_", "").replace(".json", "") < date
            )
            if files:
                with open(os.path.join(directory, files[-1]), "r", encoding="utf-8") as f:
                    previous = json.load(f).get("benchmark_pnl_pct")
                    prev_bm = float(previous) if previous is not None else None
                from scheduler.market_calendar import prev_trading_day
                previous_day = files[-1][7:-5]
                expected = str(prev_trading_day(date)).replace("-", "")
                if prev_bm is None or previous_day.replace("-", "") != expected:
                    start = files[0][7:-5].replace("-", "")
                    frame = _load_hs300_history(date)
                    if frame is None or frame.empty:
                        return None
                    prices = dict(zip(frame["date"].astype(str).str.replace("-", "").str[:8], frame["close"]))
                    base, last = prices.get(start), prices.get(date.replace("-", ""))
                    return float(last) / float(base) - 1 if base and last and base > 0 and last > 0 else None
    except Exception:
        logger.warning("沪深300累计基准历史读取失败，收益不可用")
        return None

    daily = _fetch_hs300_daily_pct(date)
    if daily is None:
        logger.warning(f"沪深300基准当日({date})取数失败，收益不可用")
        return None
    # 首份账户快照是比较起点，不能把账户登记前的指数变化算入超额。
    return (1.0 + prev_bm) * (1.0 + daily) - 1.0 if files else 0.0


def _parse_dimensions(raw) -> dict:
    """解析成交记录中的六维信号快照（DB 中为 JSON 字符串，容错解析）。"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (ValueError, TypeError):
            return {}
    return {}


@dataclass
class DailyPnL:
    """单只股票日盈亏"""
    code: str
    name: str
    buy_price: float
    prev_price: float      # 昨收
    current_price: float   # 今收
    shares: int
    daily_pnl: float       # 日盈亏额
    daily_pnl_pct: float   # 日盈亏率
    total_pnl: float       # 累计盈亏
    total_pnl_pct: float   # 累计盈亏率
    weight: float          # 仓位占比
    reason: str = ""       # 归因


@dataclass
class TradeReview:
    """单笔交易复盘"""
    code: str
    name: str
    action: str
    price: float
    shares: int
    reason: str
    signal_score: float = 0.0
    result_pct: float = 0.0  # 如果是卖出，记录盈亏
    hit: bool = True         # 信号是否命中（盈利=命中）
    market_regime: str = ""  # 成交时的市场环境（用于分环境归因）
    dimensions: dict = None  # 六维信号得分快照（用于信号质量归因）


@dataclass
class DailyReviewResult:
    """每日复盘结果"""
    date: str
    initial_capital: float
    total_assets: float
    daily_pnl: float
    daily_pnl_pct: float
    cumulative_pnl: float
    cumulative_pnl_pct: float
    cash: float
    market_value: float
    position_count: int

    # 持仓明细
    position_pnls: List[DailyPnL] = field(default_factory=list)
    # 当日交易
    trade_reviews: List[TradeReview] = field(default_factory=list)

    # 信号命中统计
    total_trades: int = 0
    win_trades: int = 0
    lose_trades: int = 0
    win_rate: float = 0.0

    # 基准与区间绩效（进 LLM 复盘 prompt 与策略指令 prompt 的决策链输入）
    benchmark_pnl_pct: Optional[float] = None   # 沪深300累计收益率，None=未取到
    performance: Dict = field(default_factory=dict)          # 区间绩效指标快照
    regime_attribution: Dict = field(default_factory=dict)   # 分市场环境胜率归因

    # 次日建议
    suggestions: List[str] = field(default_factory=list)


class DailyReviewer:
    """
    每日复盘器

    功能:
        1. 计算日盈亏和累计盈亏
        2. 持仓盈亏归因
        3. 当日交易信号命中率
        4. 生成次日操作建议
        5. 持久化复盘记录
    """

    def __init__(self, review_dir: str = None, db_path: str = None):
        self.review_dir = review_dir or REVIEW_DIR
        self.db_path = db_path
        os.makedirs(self.review_dir, exist_ok=True)

    def _load_previous_total_assets(self, date: str) -> Optional[float]:
        """读取指定日期之前最近一次总资产，用于计算账户级每日盈亏。

        同一日期同时存在复盘文件和快照时，优先复盘：复盘在盘后用最新
        收盘价重估，快照可能在收盘价写回前就已落库，两者口径不一致时
        以复盘为准，避免日盈亏混用成本口径。
        """
        candidates = []
        review_dates = set()

        if os.path.exists(self.review_dir):
            for filename in os.listdir(self.review_dir):
                if not filename.startswith("review_") or not filename.endswith(".json"):
                    continue
                item_date = filename.replace("review_", "").replace(".json", "")
                if item_date >= date:
                    continue
                filepath = os.path.join(self.review_dir, filename)
                try:
                    with open(filepath, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    total_assets = data.get("total_assets")
                    if total_assets is not None:
                        candidates.append((item_date, float(total_assets)))
                        review_dates.add(item_date)
                except Exception:
                    continue

        try:
            from data.database import Database
            with Database(db_path=self.db_path) as db:
                row = db.conn.execute(
                    """
                    SELECT date, total_assets
                    FROM daily_snapshots
                    WHERE date < ? AND total_assets IS NOT NULL
                    ORDER BY date DESC LIMIT 1
                    """,
                    (date,),
                ).fetchone()
                if row and row["date"] not in review_dates:
                    candidates.append((row["date"], float(row["total_assets"])))
        except Exception:
            pass

        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])
        return candidates[-1][1]

    def _fallback_daily_pnl(self, position_pnls: List[DailyPnL], trades: List[dict]) -> float:
        """无上一日快照时，用持仓日内浮盈亏与成交影响兜底估算日盈亏。"""
        daily_pnl = sum(p.daily_pnl for p in position_pnls)
        for trade in trades:
            action = str(trade.get("action", "")).upper()
            if action == "SELL":
                daily_pnl += float(trade.get("pnl") or 0)
            elif action == "BUY":
                daily_pnl -= float(trade.get("commission") or 0)
        return daily_pnl

    def run_review(
        self,
        date: str,
        positions: Dict[str, dict],
        trades: List[dict],
        prices: Dict[str, float],
        prev_prices: Dict[str, float],
        cash: float,
        initial_capital: float = None,
    ) -> DailyReviewResult:
        """
        执行每日复盘

        Args:
            date: 复盘日期
            positions: 当前持仓 {code: pos_dict}
            trades: 当日交易记录列表
            prices: 今日收盘价 {code: price}
            prev_prices: 昨日收盘价 {code: price}
            cash: 可用现金
            initial_capital: 初始资金

        Returns:
            DailyReviewResult
        """
        if initial_capital is None:
            initial_capital = INITIAL_CAPITAL

        # 1. 计算持仓市值和日盈亏
        market_value = 0.0
        position_pnls = []
        total_assets = cash

        for code, pos in positions.items():
            current = prices.get(code, pos["buy_price"])
            if pos.get("buy_date") == date:
                prev = pos["buy_price"]
            else:
                prev = prev_prices.get(code, pos["buy_price"])
            shares = pos["shares"]
            buy_price = pos["buy_price"]

            mv = current * shares
            market_value += mv
            total_assets += mv

            daily_pnl = (current - prev) * shares
            daily_pnl_pct = (current - prev) / prev if prev > 0 else 0
            total_pnl = (current - buy_price) * shares
            total_pnl_pct = (current - buy_price) / buy_price if buy_price > 0 else 0

            # 归因分析
            reason = self._analyze_pnl_reason(daily_pnl_pct)

            position_pnls.append(DailyPnL(
                code=code,
                name=pos.get("name", code),
                buy_price=buy_price,
                prev_price=prev,
                current_price=current,
                shares=shares,
                daily_pnl=daily_pnl,
                daily_pnl_pct=daily_pnl_pct,
                total_pnl=total_pnl,
                total_pnl_pct=total_pnl_pct,
                weight=mv / total_assets if total_assets > 0 else 0,
                reason=reason,
            ))

        # 2. 复盘当日交易
        trade_reviews = []
        win_count = 0
        lose_count = 0

        for t in trades:
            action = t.get("action", "")
            code = t.get("code", "")
            raw_pnl_pct = t.get("pnl_pct")
            if raw_pnl_pct is None and "profit_pct" in t:
                # 兼容旧内存对象（例如 profit_pct=5.0 代表 5%）
                try:
                    raw_pnl_pct = float(t.get("profit_pct", 0)) / 100.0 if t.get("profit_pct") is not None else None
                except (TypeError, ValueError):
                    raw_pnl_pct = None
            pnl_pct = float(raw_pnl_pct) if raw_pnl_pct is not None else 0.0
            # 必须具有明确有效收益数据且 >= 0 才判断为命中；缺失数据绝不默认判为命中
            hit = (raw_pnl_pct is not None and pnl_pct >= 0) if action == "SELL" else True

            if action == "SELL":
                exit_reason = str(t.get("reason") or "")
                system_exit = (not hit) and any(
                    token in exit_reason for token in ("止损", "移动止损", "风控")
                )
                # 系统退出用于评估风控，不作为选股胜负样本，避免低胜率
                # 反馈把 LLM 推向永久 HOLD。
                if not system_exit:
                    if hit:
                        win_count += 1
                    else:
                        lose_count += 1

            trade_reviews.append(TradeReview(
                code=code,
                name=t.get("name", code),
                action=action,
                price=t.get("price", 0),
                shares=t.get("shares", 0),
                reason=t.get("reason", ""),
                signal_score=t.get("signal_score") or 0,
                result_pct=pnl_pct,
                hit=hit,
                market_regime=str(t.get("market_regime") or ""),
                dimensions=_parse_dimensions(t.get("dimensions")),
            ))

        total_trades = win_count + lose_count
        win_rate = win_count / total_trades if total_trades > 0 else 0

        # 3. 计算日盈亏：优先使用账户总资产相邻快照差额，避免持仓和成交口径不一致。
        previous_total_assets = self._load_previous_total_assets(date)
        if previous_total_assets is not None:
            daily_pnl = total_assets - previous_total_assets
            daily_pnl_pct = daily_pnl / previous_total_assets if previous_total_assets > 0 else 0
        else:
            daily_pnl = self._fallback_daily_pnl(position_pnls, trades)
            denominator = total_assets - daily_pnl
            daily_pnl_pct = daily_pnl / denominator if denominator > 0 else 0

        cumulative_pnl = total_assets - initial_capital
        cumulative_pnl_pct = cumulative_pnl / initial_capital if initial_capital > 0 else 0

        # 4. 生成次日建议
        suggestions = self._generate_suggestions(
            position_pnls, trade_reviews, win_rate, total_assets, initial_capital
        )

        # 5. 基准、区间绩效与分环境归因（供报告展示与 LLM/指令 prompt 消费）
        benchmark_pnl_pct = _compute_benchmark_pnl_pct(date, self.review_dir)
        result = DailyReviewResult(
            date=date,
            initial_capital=initial_capital,
            total_assets=total_assets,
            daily_pnl=daily_pnl,
            daily_pnl_pct=daily_pnl_pct,
            cumulative_pnl=cumulative_pnl,
            cumulative_pnl_pct=cumulative_pnl_pct,
            cash=cash,
            market_value=market_value,
            position_count=len(positions),
            position_pnls=position_pnls,
            trade_reviews=trade_reviews,
            total_trades=total_trades,
            win_trades=win_count,
            lose_trades=lose_count,
            win_rate=win_rate,
            benchmark_pnl_pct=benchmark_pnl_pct,
            performance=self._compute_performance_summary(
                date, total_assets, initial_capital, benchmark_pnl_pct, trade_reviews
            ),
            regime_attribution=self.compute_regime_attribution(as_of=date),
            suggestions=suggestions,
        )

        # 持久化
        self._save_review(result)

        return result

    def _compute_performance_summary(
        self,
        date: str,
        total_assets: float,
        initial_capital: float,
        benchmark_pnl_pct: Optional[float],
        trade_reviews: List[TradeReview],
    ) -> Dict:
        """基于历史复盘JSON+当日快照计算区间绩效指标快照（失败返回空dict）。"""
        try:
            from review.performance import PerformanceAnalyzer

            nav_series = []
            benchmark_nav = []
            if os.path.exists(self.review_dir):
                for fname in sorted(os.listdir(self.review_dir)):
                    if not fname.startswith("review_") or not fname.endswith(".json"):
                        continue
                    # 只取早于当日的复盘，防当日重跑重复计入；也不泄露未来净值
                    if fname.replace("review_", "").replace(".json", "") >= date:
                        continue
                    try:
                        with open(os.path.join(self.review_dir, fname), "r", encoding="utf-8") as f:
                            data = json.load(f)
                        nav_series.append({
                            "date": data["date"],
                            "total_assets": float(data["total_assets"]),
                        })
                        if data.get("benchmark_pnl_pct") is not None:
                            benchmark_nav.append({"date": data["date"], "nav": 1.0 + float(data["benchmark_pnl_pct"])})
                    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                        continue
            nav_series.append({"date": date, "total_assets": float(total_assets)})
            if benchmark_pnl_pct is not None:
                benchmark_nav.append({"date": date, "nav": 1.0 + float(benchmark_pnl_pct)})
            benchmark_complete = len(benchmark_nav) == len(nav_series)

            metrics = PerformanceAnalyzer().analyze_from_nav_series(
                nav_series,
                trades=[asdict(t) for t in trade_reviews],
                initial_capital=initial_capital,
                benchmark_nav=benchmark_nav if benchmark_complete else [],
            )
            return {
                "start_date": metrics.start_date,
                "end_date": metrics.end_date,
                "trading_days": metrics.trading_days,
                "total_return": round(metrics.total_return, 6),
                "annualized_return": round(metrics.annualized_return, 6),
                "volatility": round(metrics.volatility, 6),
                "max_drawdown": round(metrics.max_drawdown, 6),
                "sharpe_ratio": round(metrics.sharpe_ratio, 4),
                "sortino_ratio": round(metrics.sortino_ratio, 4),
                "calmar_ratio": round(metrics.calmar_ratio, 4),
                "benchmark_available": benchmark_complete,
                "information_ratio": round(metrics.information_ratio, 4) if benchmark_complete else None,
                "tracking_error": round(metrics.tracking_error, 6) if benchmark_complete else None,
                "benchmark_return": round(metrics.benchmark_return, 6) if benchmark_complete else None,
                "total_trades": metrics.total_trades,
                "win_rate": round(metrics.win_rate, 4),
                "profit_factor": (
                    round(metrics.profit_factor, 4)
                    if metrics.profit_factor != float("inf") else None
                ),
            }
        except Exception as exc:
            logger.warning(f"区间绩效计算失败(非致命): {exc}")
            return {}

    def compute_regime_attribution(self, days: int = 90, as_of: str = "") -> Dict:
        """分市场环境胜率归因。

        两个口径（均只统计截至 as_of 近 N 天，缺 regime 的样本归入 unknown）：
        - trades_by_regime: 已平仓 SELL 交易的 pnl_pct；
        - candidates_by_regime: candidate_outcomes 反事实的 T+5 净收益。
        """
        attribution = {"trades_by_regime": {}, "candidates_by_regime": {}}
        anchor = datetime.now()
        if as_of:
            try:
                anchor = datetime.strptime(as_of[:10], "%Y-%m-%d")
            except ValueError:
                pass
        cutoff = (anchor - timedelta(days=days)).strftime("%Y-%m-%d")
        end_date = anchor.strftime("%Y-%m-%d")
        try:
            from data.database import Database
            with Database(db_path=self.db_path) as db:
                rows = db.conn.execute(
                    """
                    SELECT COALESCE(NULLIF(market_regime, ''), 'unknown') AS regime,
                           COUNT(*) AS total,
                           SUM(CASE WHEN pnl_pct > 0 THEN 1 ELSE 0 END) AS wins,
                           AVG(pnl_pct) AS avg_pnl
                    FROM trades
                    WHERE action = 'SELL' AND pnl_pct IS NOT NULL
                      AND COALESCE(is_replay, 0) = 0
                      AND substr(created_at, 1, 10) >= ?
                      AND substr(created_at, 1, 10) <= ?
                    GROUP BY regime ORDER BY total DESC
                    """,
                    (cutoff, end_date),
                ).fetchall()
                for row in rows:
                    total = row["total"] or 0
                    attribution["trades_by_regime"][row["regime"]] = {
                        "trades": total,
                        "win_rate": round((row["wins"] or 0) / total, 4) if total else 0.0,
                        "avg_pnl_pct": round(row["avg_pnl"] or 0.0, 6),
                    }

                rows = db.conn.execute(
                    """
                    SELECT COALESCE(NULLIF(regime, ''), 'unknown') AS regime,
                           COUNT(*) AS total,
                           SUM(CASE WHEN net_return_5d > 0 THEN 1 ELSE 0 END) AS wins,
                           AVG(net_return_5d) AS avg_net_5d
                    FROM candidate_outcomes
                    WHERE net_return_5d IS NOT NULL
                      AND observation_date >= ?
                      AND observation_date <= ?
                    GROUP BY regime ORDER BY total DESC
                    """,
                    (cutoff, end_date),
                ).fetchall()
                for row in rows:
                    total = row["total"] or 0
                    attribution["candidates_by_regime"][row["regime"]] = {
                        "samples": total,
                        "win_rate": round((row["wins"] or 0) / total, 4) if total else 0.0,
                        "avg_net_5d": round(row["avg_net_5d"] or 0.0, 6),
                    }
        except Exception as exc:
            logger.debug(f"分环境归因计算失败(非致命): {exc}")
        return attribution

    def _analyze_pnl_reason(self, pnl_pct: float) -> str:
        """盈亏归因分析"""
        if pnl_pct >= 0.05:
            return "大幅上涨"
        elif pnl_pct >= 0.02:
            return "上涨"
        elif pnl_pct > -0.02:
            return "横盘"
        elif pnl_pct > -0.05:
            return "下跌"
        else:
            return "大幅下跌"

    def _generate_suggestions(
        self,
        position_pnls: List[DailyPnL],
        trade_reviews: List[TradeReview],
        win_rate: float,
        total_assets: float,
        initial_capital: float,
    ) -> List[str]:
        """生成次日操作建议"""
        suggestions = []

        # 回撤预警
        drawdown = (total_assets - initial_capital) / initial_capital
        if drawdown < -0.10:
            suggestions.append("回撤超过10%，建议降低仓位或暂停交易")
        elif drawdown < -0.05:
            suggestions.append("回撤超过5%，建议关注止损位")

        # 连续亏损
        if win_rate < 0.3 and len(trade_reviews) >= 3:
            suggestions.append("近期胜率偏低，建议减少交易频率")

        # 仓位过重的股票
        for p in position_pnls:
            if p.weight > 0.18:
                suggestions.append(f"{p.name}仓位{p.weight:.1%}接近上限，注意风险")
            if p.total_pnl_pct < -0.03:
                suggestions.append(f"{p.name}累计亏损{p.total_pnl_pct:+.1%}，关注止损")

        # 涨幅过大
        for p in position_pnls:
            if p.total_pnl_pct > 0.08:
                suggestions.append(f"{p.name}涨幅{p.total_pnl_pct:+.1%}，可考虑部分止盈")

        if not suggestions:
            suggestions.append("持仓状态良好，继续持有观察")

        return suggestions

    def _save_review(self, result: DailyReviewResult):
        """保存复盘记录到JSON"""
        # run_review 已预取基准；直接调用 _save_review 的路径兜底现算
        benchmark_pnl_pct = result.benchmark_pnl_pct
        if benchmark_pnl_pct is None:
            benchmark_pnl_pct = _compute_benchmark_pnl_pct(result.date, self.review_dir)
            result.benchmark_pnl_pct = benchmark_pnl_pct
        filepath = os.path.join(self.review_dir, f"review_{result.date}.json")
        data = {
            "date": result.date,
            "initial_capital": result.initial_capital,
            "total_assets": result.total_assets,
            "daily_pnl": result.daily_pnl,
            "daily_pnl_pct": result.daily_pnl_pct,
            "cumulative_pnl": result.cumulative_pnl,
            "cumulative_pnl_pct": result.cumulative_pnl_pct,
            "benchmark_pnl_pct": benchmark_pnl_pct,
            "performance": result.performance or {},
            "regime_attribution": result.regime_attribution or {},
            "cash": result.cash,
            "market_value": result.market_value,
            "position_count": result.position_count,
            "position_pnls": [
                {
                    "code": p.code, "name": p.name,
                    "buy_price": p.buy_price, "prev_price": p.prev_price,
                    "current_price": p.current_price, "shares": p.shares,
                    "daily_pnl": p.daily_pnl, "daily_pnl_pct": p.daily_pnl_pct,
                    "total_pnl": p.total_pnl, "total_pnl_pct": p.total_pnl_pct,
                    "weight": p.weight, "reason": p.reason,
                }
                for p in result.position_pnls
            ],
            "trade_reviews": [
                {
                    "code": t.code, "name": t.name,
                    "action": t.action, "price": t.price,
                    "shares": t.shares, "reason": t.reason,
                    "signal_score": t.signal_score,
                    "market_regime": t.market_regime,
                    "dimensions": t.dimensions or {},
                    "result_pct": t.result_pct, "hit": t.hit,
                }
                for t in result.trade_reviews
            ],
            "win_rate": result.win_rate,
            "suggestions": result.suggestions,
            "created_at": datetime.now().isoformat(),
        }

        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        logger.info(f"复盘记录已保存: {filepath}")

        # 双写：复盘快照同步到 SQLite
        try:
            from data.database import Database
            with Database(db_path=self.db_path) as db:
                db.save_review_snapshot(result.date, data)
        except Exception as e:
            logger.warning(f"SQLite双写失败(不影响JSON): {e}")

    def load_review(self, date: str) -> Optional[dict]:
        """加载历史复盘记录"""
        filepath = os.path.join(self.review_dir, f"review_{date}.json")
        if os.path.exists(filepath):
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        return None

    def backfill_decision_outcomes(self, date: str = None) -> int:
        """
        回填llm_decisions表的outcome和outcome_pct

        逻辑:
        1. 查找指定日期所有llm_decisions记录（outcome为空的）
        2. 对BUY决策：通过code关联trades表，找到对应的卖出交易
        3. 计算盈亏百分比，更新outcome='win'/'lose'/'breakeven'和outcome_pct
        4. 对SELL决策：通过code关联trades表，找到卖出交易的profit_pct

        Args:
            date: 回填日期，默认今天

        Returns:
            更新的记录数
        """
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")

        updated_count = 0
        try:
            from data.database import Database
            with Database(db_path=self.db_path) as db:
                # 1. 查找今日outcome为空的决策记录
                decisions = db.get_llm_decisions(start_date=date, end_date=date, limit=200)
                # 过滤出outcome为空的
                pending = [d for d in decisions if not d.get("outcome")]
                if not pending:
                    logger.info(f"[outcome回填] {date} 无待回填决策")
                    return 0

                # 2. 获取今日所有交易记录
                trades = db.get_trades(start_date=date, end_date=date, limit=500)

                # 按code分组交易
                trades_by_code = {}
                for t in trades:
                    code = t.get("code", "")
                    if code not in trades_by_code:
                        trades_by_code[code] = []
                    trades_by_code[code].append(t)

                # 3. 逐条回填
                for dec in pending:
                    dec_id = dec["id"]
                    dec_code = dec.get("code", "")
                    dec_action = dec.get("action", "")
                    dec_date = dec.get("date", date)

                    code_trades = trades_by_code.get(dec_code, [])
                    if not code_trades:
                        continue

                    outcome = None
                    outcome_pct = None

                    if dec_action == "BUY":
                        # BUY决策：找对应的卖出交易，计算盈亏
                        buy_trade = None
                        sell_trade = None
                        for t in code_trades:
                            if t.get("action") == "BUY" and not buy_trade:
                                buy_trade = t
                            if t.get("action") == "SELL":
                                sell_trade = t  # 取最后一笔卖出

                        if buy_trade and sell_trade:
                            buy_price = buy_trade.get("price", 0)
                            sell_price = sell_trade.get("price", 0)
                            if buy_price > 0:
                                outcome_pct = (sell_price - buy_price) / buy_price * 100
                                outcome = "win" if outcome_pct > 0 else ("lose" if outcome_pct < 0 else "breakeven")

                    elif dec_action == "SELL":
                        # SELL决策：直接用交易记录的pnl_pct/profit_pct
                        sell_trade = None
                        for t in code_trades:
                            if t.get("action") == "SELL":
                                sell_trade = t
                                break
                        if sell_trade:
                            raw_pnl = sell_trade.get("pnl_pct")
                            if raw_pnl is None and "profit_pct" in sell_trade:
                                try:
                                    raw_pnl = float(sell_trade["profit_pct"]) / 100.0 if sell_trade["profit_pct"] is not None else None
                                except (TypeError, ValueError):
                                    raw_pnl = None
                            if raw_pnl is not None:
                                outcome_pct = float(raw_pnl) * 100.0
                                outcome = "win" if outcome_pct > 0 else ("lose" if outcome_pct < 0 else "breakeven")

                    if outcome is not None:
                        db.update_llm_decision(dec_id, {
                            "outcome": outcome,
                            "outcome_pct": round(outcome_pct, 2) if outcome_pct is not None else None,
                        })
                        updated_count += 1
                        logger.debug(f"[outcome回填] {dec_code} {dec_action} → {outcome} ({outcome_pct:+.1f}%)")

                logger.info(f"[outcome回填] {date} 更新{updated_count}/{len(pending)}条决策")

        except Exception as e:
            logger.warning(f"[outcome回填] 失败(非致命): {e}")

        return updated_count

    def backfill_outcomes(self) -> int:
        """
        回填所有未结算的LLM决策outcome（跨日期全量扫描）

        与 backfill_decision_outcomes 的区别:
          - 不限日期，扫描所有 outcome IS NULL 的决策记录
          - 通过 code + date 双键匹配交易记录，提高关联准确度
          - 适合批量补填历史遗漏数据

        逻辑:
          1. 查询 llm_decisions 表中 outcome 为空的所有记录
          2. 按决策日期范围，批量拉取对应的交易记录
          3. 对每条决策，按 code+date 匹配交易，计算盈亏百分比
          4. 根据 action 类型（BUY/SELL）采用不同的盈亏计算策略
          5. 将结果写回 llm_decisions 的 outcome 和 outcome_pct 字段

        Returns:
            成功更新的记录数
        """
        updated_count = 0
        try:
            from data.database import Database
            with Database() as db:
                # 1. 查询所有 outcome 为空的决策记录（不限日期，最多500条）
                c = db.conn.cursor()
                c.execute("""
                    SELECT id, code, date, action
                    FROM llm_decisions
                    WHERE outcome IS NULL
                    ORDER BY date ASC
                    LIMIT 500
                """)
                pending = [dict(row) for row in c.fetchall()]

                if not pending:
                    logger.info("[backfill_outcomes] 无待回填的决策记录")
                    return 0

                # 2. 确定日期范围，批量拉取交易记录（减少DB查询次数）
                min_date = min(d["date"] for d in pending if d.get("date"))
                max_date = max(d["date"] for d in pending if d.get("date"))
                # 交易记录的 created_at 是 ISO 格式，用日期前缀匹配
                trades = db.get_trades(
                    start_date=min_date,
                    end_date=max_date,
                    limit=2000,
                )

                # 3. 按 (code, date) 双键建立交易索引，方便快速查找
                #    key = "code|YYYY-MM-DD"，value = 该股票当天的交易列表
                trades_by_code_date = {}
                for t in trades:
                    code = t.get("code", "")
                    # created_at 格式如 "2026-06-08T10:30:00"，取日期部分
                    trade_date = (t.get("created_at") or "")[:10]
                    key = f"{code}|{trade_date}"
                    trades_by_code_date.setdefault(key, []).append(t)

                # 4. 逐条决策进行匹配和回填
                for dec in pending:
                    dec_id = dec["id"]
                    dec_code = dec.get("code", "")
                    dec_date = dec.get("date", "")
                    dec_action = dec.get("action", "")

                    # 用 code+date 精确匹配当天的交易记录
                    key = f"{dec_code}|{dec_date}"
                    matched_trades = trades_by_code_date.get(key, [])
                    if not matched_trades:
                        # 当天无交易记录，跳过（可能是决策未执行）
                        continue

                    outcome = None
                    outcome_pct = None

                    if dec_action == "BUY":
                        # ── BUY决策的盈亏计算 ──
                        # 逻辑: 找到买入价和卖出价，计算价差百分比
                        # 如果只有买入没有卖出，说明仍持仓，无法计算outcome
                        buy_price = 0
                        sell_price = 0
                        for t in matched_trades:
                            act = t.get("action", "")
                            if act == "BUY" and buy_price == 0:
                                buy_price = t.get("price", 0)
                            if act == "SELL":
                                # 取最后一笔卖出价格
                                sell_price = t.get("price", 0)

                        if buy_price > 0 and sell_price > 0:
                            # 已清仓：用卖出价与买入价计算盈亏
                            outcome_pct = (sell_price - buy_price) / buy_price * 100
                            outcome = "win" if outcome_pct > 0 else (
                                "lose" if outcome_pct < 0 else "breakeven"
                            )

                    elif dec_action == "SELL":
                        # ── SELL决策的盈亏计算 ──
                        # 逻辑: SELL决策的好坏看卖出是否及时
                        # 直接使用交易记录中的 pnl_pct / profit_pct
                        sell_trade = None
                        for t in matched_trades:
                            if t.get("action") == "SELL":
                                sell_trade = t
                                # 取最后一笔卖出
                        if sell_trade:
                            raw_pnl = sell_trade.get("pnl_pct")
                            if raw_pnl is None and "profit_pct" in sell_trade:
                                try:
                                    raw_pnl = float(sell_trade["profit_pct"]) / 100.0 if sell_trade["profit_pct"] is not None else None
                                except (TypeError, ValueError):
                                    raw_pnl = None
                            if raw_pnl is not None:
                                outcome_pct = float(raw_pnl) * 100.0
                                outcome = "win" if outcome_pct > 0 else (
                                    "lose" if outcome_pct < 0 else "breakeven"
                                )

                    # 5. 写回数据库
                    if outcome is not None:
                        db.update_llm_decision(dec_id, {
                            "outcome": outcome,
                            "outcome_pct": round(outcome_pct, 2) if outcome_pct is not None else None,
                        })
                        updated_count += 1
                        logger.debug(
                            f"[backfill_outcomes] {dec_code} {dec_action} "
                            f"@{dec_date} → {outcome} ({outcome_pct:+.1f}%)"
                        )

                logger.info(
                    f"[backfill_outcomes] 扫描{len(pending)}条, "
                    f"成功回填{updated_count}条"
                )

        except Exception as e:
            logger.warning(f"[backfill_outcomes] 回填失败(非致命): {e}")

        return updated_count

    def format_review(self, result: DailyReviewResult) -> str:
        """格式化复盘报告"""
        lines = [
            "=" * 65,
            f"每日复盘 {result.date}",
            "=" * 65,
            f"初始资金:   {result.initial_capital:>14,.0f}",
            f"总资产:     {result.total_assets:>14,.0f}",
            f"可用现金:   {result.cash:>14,.0f}",
            f"持仓市值:   {result.market_value:>14,.0f}",
            f"日盈亏:     {result.daily_pnl:>+14,.0f} ({result.daily_pnl_pct:+.2%})",
            f"累计盈亏:   {result.cumulative_pnl:>+14,.0f} ({result.cumulative_pnl_pct:+.2%})",
        ]
        if result.benchmark_pnl_pct is not None:
            excess = result.cumulative_pnl_pct - result.benchmark_pnl_pct
            lines.append(
                f"基准累计:   {result.benchmark_pnl_pct:>+14.2%} (超额{excess:+.2%})"
            )
        lines += [
            "-" * 65,
        ]

        # 持仓盈亏
        if result.position_pnls:
            lines.append("持仓盈亏:")
            lines.append(
                f"  {'代码':<8} {'名称':<8} {'昨收':>8} {'今收':>8} "
                f"{'日盈亏%':>8} {'累计%':>8} {'仓位%':>6}"
            )
            lines.append("  " + "-" * 60)
            for p in result.position_pnls:
                lines.append(
                    f"  {p.code:<8} {p.name:<8} {p.prev_price:>8.2f} "
                    f"{p.current_price:>8.2f} {p.daily_pnl_pct:>+7.1%} "
                    f"{p.total_pnl_pct:>+7.1%} {p.weight:>5.1%}"
                )

        # 当日交易
        if result.trade_reviews:
            lines.append("-" * 65)
            lines.append("当日交易:")
            for t in result.trade_reviews:
                hit_str = "OK" if t.hit else "MISS"
                pnl_str = f" {t.result_pct:+.1%}" if t.action == "SELL" else ""
                lines.append(
                    f"  [{t.action}] {t.code} {t.name} {t.shares}股@{t.price:.2f} "
                    f"{hit_str}{pnl_str} | {t.reason}"
                )

        # 命中率
        if result.total_trades > 0:
            lines.append("-" * 65)
            lines.append(
                f"信号命中率: {result.win_rate:.0%} "
                f"(盈利{result.win_trades}/亏损{result.lose_trades})"
            )

        # 区间绩效
        perf = result.performance or {}
        if perf:
            lines.append("-" * 65)
            lines.append(
                f"区间绩效({perf.get('start_date', '')}~{perf.get('end_date', '')}, "
                f"{perf.get('trading_days', 0)}个交易日):"
            )
            lines.append(
                f"  总收益{perf.get('total_return', 0):+.2%} "
                f"年化{perf.get('annualized_return', 0):+.2%} "
                f"最大回撤{perf.get('max_drawdown', 0):+.2%}"
            )
            lines.append(
                f"  夏普{perf.get('sharpe_ratio', 0):.2f} "
                f"索提诺{perf.get('sortino_ratio', 0):.2f} "
                f"卡尔玛{perf.get('calmar_ratio', 0):.2f} "
                f"信息比率{perf.get('information_ratio', 0):.2f}"
            )

        # 分市场环境归因
        regime_attr = result.regime_attribution or {}
        trades_by_regime = regime_attr.get("trades_by_regime") or {}
        if trades_by_regime:
            lines.append("-" * 65)
            lines.append("分环境胜率(已平仓):")
            for regime, stats in trades_by_regime.items():
                lines.append(
                    f"  {regime:<10} {stats.get('trades', 0)}笔 "
                    f"胜率{stats.get('win_rate', 0):.0%} "
                    f"均盈{stats.get('avg_pnl_pct', 0):+.2%}"
                )

        # 次日建议
        if result.suggestions:
            lines.append("-" * 65)
            lines.append("次日建议:")
            for s in result.suggestions:
                lines.append(f"  - {s}")

        lines.append("=" * 65)
        return "\n".join(lines)


def run_daily_review(return_data: bool = False):
    """包装函数：自动从模拟账户收集数据并执行复盘"""
    from execution.broker import get_broker_adapter
    from data.realtime import get_realtime

    broker = get_broker_adapter()
    account = broker.account if hasattr(broker, "account") else broker
    today = datetime.now().strftime("%Y-%m-%d")

    # 当前持仓
    positions = broker.get_positions() or {}
    # 当日交易记录
    trades = getattr(account, "trades", []) or []
    today_trades = [
        t for t in trades
        if (t.get("timestamp") or t.get("created_at") or t.get("date") or "").startswith(today)
    ]

    # 获取当前/最新价格
    codes = list(positions.keys())
    prices = {}
    prev_prices = {}
    if codes:
        quotes = get_realtime(codes)
        for q in quotes:
            prices[q.code] = q.price
            prev_prices[q.code] = q.close_prev

    reviewer = DailyReviewer()
    result = reviewer.run_review(
        date=today,
        positions=positions,
        trades=today_trades,
        prices=prices,
        prev_prices=prev_prices,
        cash=broker.get_cash(),
        initial_capital=getattr(account, "initial_capital", INITIAL_CAPITAL),
    )

    # 【TaskA】收盘复盘时回填LLM决策的outcome
    try:
        reviewer.backfill_decision_outcomes(today)
    except Exception as e:
        logger.warning(f"outcome回填失败(非致命): {e}")

    text = reviewer.format_review(result)
    if return_data:
        return {"text": text, "data": asdict(result)}
    return text


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s")

    reviewer = DailyReviewer()

    # 模拟复盘
    positions = {
        "600519": {"name": "贵州茅台", "buy_price": 1800, "shares": 100},
        "300750": {"name": "宁德时代", "buy_price": 200, "shares": 500},
    }
    trades = [
        {"action": "SELL", "code": "000858", "name": "五粮液", "price": 160,
         "shares": 200, "reason": "止盈", "profit_pct": 8.5},
    ]
    prices = {"600519": 1850, "300750": 195}
    prev_prices = {"600519": 1820, "300750": 200}

    result = reviewer.run_review(
        date="2024-01-15",
        positions=positions,
        trades=trades,
        prices=prices,
        prev_prices=prev_prices,
        cash=400_000,
    )
    print(reviewer.format_review(result))
