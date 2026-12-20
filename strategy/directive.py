"""AI 日终策略指令。

盘后 LLM 负责基于当天事实决定下一交易日的策略参数；本模块只负责
约束结构、版本持久化和按生效日期读取，不用固定胜率规则替 AI 调参。
"""
import json
import hashlib
import logging
import math
import re
from datetime import datetime
from typing import Callable, Dict, Optional

from scheduler.market_calendar import next_trading_day
from strategy.trading_style import (LIVE_STYLE_DESCRIPTIONS, STYLE_DESCRIPTIONS, STYLE_TEXT_LIMIT,
                                    normalize_style_plan)

logger = logging.getLogger("strategy.directive")

MIN_SCORE = 45.0
MAX_SCORE = 75.0
MIN_TOP_K = 1
MAX_TOP_K = 5
MIN_WEIGHT = 0.03
MAX_WEIGHT = 0.25
# inconclusive 时允许的 min_score 最大下调步长，以及边缘候选证据门槛
RELAX_MAX_STEP = 2.0
RELAX_BAND = 5.0
RELAX_MIN_SAMPLES = 20
RELAX_LOOKBACK_DAYS = 30

# 复盘写入的计划只能引用这些盘中真实可观测的字段与取值范围。
OBSERVABLE_FIELDS = {
    "technical": "技术面 0-100 分，置信度 0-1（9 个价量子指标均值，基于已收盘日线，盘中不变）",
    "capital": "资金面 0-100 分（两融余额变化与融资买入比）；置信度只有 0（非两融或无数据）或 0.5 两种取值",
    "sentiment": "舆情面 0-100 分，置信度 0-1（新闻/社媒 LLM 摘要）",
    "emotion": "情绪面：全市场涨跌停比，所有股票当日同一数值，不区分个股",
    "fundamental": "基本面：仅 PE 档位打分，置信度固定 0.4",
    "ml": "机器学习 0-100 分，置信度为模型样本外 AUC",
    "signal_price": "信号时点实时现价与昨收（已校验时效）；执行时偏离超过 MAX_SIGNAL_PRICE_DRIFT 自动放弃",
    "unavailable": "盘口、分时成交明细、主力资金流向、逐笔数据均不提供",
}


def marginal_band_evidence(db, min_score: float, review_date: str,
                           band: float = RELAX_BAND, lookback_days: int = RELAX_LOOKBACK_DAYS,
                           min_samples: int = RELAX_MIN_SAMPLES) -> Dict:
    """统计刚好低于 min_score 的边缘候选成熟 5 日扣费净收益，决定是否允许小步放宽。

    按 (日期, 股票) 去重，取当日首次观察；只有样本足够、均值为正且胜率不低于一半时允许。
    """
    from datetime import timedelta as _td
    start = (datetime.strptime(review_date, "%Y-%m-%d") - _td(days=lookback_days)).strftime("%Y-%m-%d")
    try:
        rows = db.conn.execute(
            "SELECT observation_date, code, score, net_return_5d FROM candidate_outcomes "
            "WHERE observation_date >= ? AND observation_date <= ? AND net_return_5d IS NOT NULL "
            "AND score >= ? AND score < ? ORDER BY observed_at",
            (start, review_date, float(min_score) - band, float(min_score)),
        ).fetchall()
    except Exception as exc:  # noqa: BLE001 - 旧库无表时视为无证据
        return {"allowed": False, "n": 0, "reason": f"反事实不可用: {type(exc).__name__}"}
    seen = {}
    for row in rows:
        seen.setdefault((row[0], row[1]), float(row[3]))
    values = list(seen.values())
    n = len(values)
    if n < min_samples:
        return {"allowed": False, "n": n, "reason": "边缘候选成熟样本不足"}
    mean = sum(values) / n
    win = sum(v > 0 for v in values) / n
    return {"allowed": mean > 0 and win >= 0.5, "n": n, "mean_net_5d": mean, "win_rate": win,
            "band": [float(min_score) - band, float(min_score)]}


def _next_trading_date(date: str) -> str:
    """将交易日历返回的 YYYYMMDD 统一为数据库使用的 YYYY-MM-DD。"""
    calendar_date = str(date).replace("-", "")
    if len(calendar_date) != 8 or not calendar_date.isdigit():
        raise ValueError(f"无效复盘日期: {date}")
    value = str(next_trading_day(calendar_date))
    return f"{value[:4]}-{value[4:6]}-{value[6:8]}"


def _extract_json(text: str) -> Optional[dict]:
    """兼容 LLM 直接JSON或带 Markdown 代码块的返回。"""
    if not text:
        return None
    candidates = [text.strip()]
    candidates.extend(re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL))
    candidates.extend(re.findall(r"(\{.*\})", text, re.DOTALL))
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _number(value, field: str, minimum: float, maximum: float, integer: bool = False):
    try:
        number = int(value) if integer else float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"策略指令字段 {field} 必须是数值") from exc
    if not minimum <= number <= maximum:
        raise ValueError(f"策略指令字段 {field} 必须在 {minimum} 到 {maximum} 之间")
    return number


def _finite(value) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def style_control_bounds() -> Dict:
    """风格池模式下 AI 可调参数的硬边界，实时取自配置，LLM 无法越过。"""
    import config
    exposure_hi = float(config.STYLE_MAX_TOTAL_EXPOSURE)
    return {"exposure": (min(float(config.STYLE_EXPOSURE_FLOOR), exposure_hi), exposure_hi),
            "daily_buys": (0, int(config.STYLE_MAX_DAILY_BUYS))}


def normalize_style_controls(raw) -> Optional[Dict]:
    """风格池控制块：越界值钳制到边界，非数值字段丢弃（回退配置），整块无效返回 None。

    只控制开新仓的节奏（总仓位上限、每日新开仓数），不触发卖出；幂等，读取时可重复调用。
    """
    if not isinstance(raw, dict):
        return None
    bounds = style_control_bounds()
    controls = {}
    exposure = _finite(raw.get("max_total_exposure"))
    if exposure is not None:
        controls["max_total_exposure"] = round(min(max(exposure, bounds["exposure"][0]), bounds["exposure"][1]), 4)
    buys = _finite(raw.get("max_daily_buys"))
    if buys is not None:
        controls["max_daily_buys"] = int(min(max(round(buys), bounds["daily_buys"][0]), bounds["daily_buys"][1]))
    if not controls:
        return None
    controls["reason"] = str(raw.get("reason") or "").strip()[:200]
    return controls


def effective_style_controls(directive: Optional[Dict]) -> Dict:
    """盘中实际使用的风格池控制值：当日有效指令里的值（再钳制），缺项或无指令回退配置。"""
    import config
    controls = None
    if directive and directive.get("valid_for_date", True):
        controls = normalize_style_controls(directive.get("style_controls"))
    controls = controls or {}
    return {
        "max_total_exposure": controls.get("max_total_exposure", float(config.STYLE_MAX_TOTAL_EXPOSURE)),
        "max_daily_buys": controls.get("max_daily_buys", int(config.STYLE_MAX_DAILY_BUYS)),
        "source": "ai_directive" if controls else "config",
        "reason": controls.get("reason", ""),
    }


def normalize_strategy_directive(raw: Dict, review_date: str, effective_date: str,
                                 regime: str, current_params: Dict = None,
                                 relax_evidence: Dict = None) -> Dict:
    """将 LLM 输出规范成可执行且可审计的策略指令。"""
    if not isinstance(raw, dict):
        raise ValueError("策略指令必须是对象")
    params = raw.get("params") or {}
    if not isinstance(params, dict):
        raise ValueError("策略指令 params 必须是对象")

    summary = str(raw.get("summary") or "").strip()
    diagnosis = str(raw.get("diagnosis") or "").strip()
    rationale = str(raw.get("rationale") or "").strip()
    if not summary or not diagnosis or not rationale:
        raise ValueError("策略指令必须包含 summary、diagnosis 和 rationale")

    evaluation = raw.get("evaluation") or {}
    if not isinstance(evaluation, dict):
        evaluation = {}
    verdict = str(evaluation.get("verdict") or "inconclusive").strip().lower()
    if verdict not in ("supported", "refuted", "inconclusive"):
        verdict = "inconclusive"

    top_k = _number(params.get("top_k"), "params.top_k", MIN_TOP_K, MAX_TOP_K, integer=True)
    min_score = _number(params.get("min_score"), "params.min_score", MIN_SCORE, MAX_SCORE)
    max_weight = _number(params.get("max_weight"), "params.max_weight", MIN_WEIGHT, MAX_WEIGHT)

    # 安全护栏：若显式评估结论为证据不足(inconclusive)，严禁下调入场门槛或提高单票仓位扩大风险。
    # 唯一例外：反事实证据显示“刚好低于门槛”的边缘候选扣费后确有正收益时，
    # 允许 min_score 最多下调 RELAX_MAX_STEP，仓位上限仍不得提高。没有成交时
    # 结论只能是 inconclusive，若无此例外参数会被永久锁死。
    has_explicit_inconclusive = (
        isinstance(raw.get("evaluation"), dict)
        and str(raw["evaluation"].get("verdict") or "").strip().lower() == "inconclusive"
    )
    if current_params and has_explicit_inconclusive:
        curr_min_score = float(current_params.get("min_score") or min_score)
        curr_max_weight = float(current_params.get("max_weight") or max_weight)
        relax_ok = bool(relax_evidence and relax_evidence.get("allowed"))
        floor_score = curr_min_score - RELAX_MAX_STEP if relax_ok else curr_min_score
        if min_score < floor_score or max_weight > curr_max_weight:
            min_score = max(min_score, floor_score)
            max_weight = min(max_weight, curr_max_weight)
            rationale += " [安全护栏: 前序策略证据不足(inconclusive)，禁止扩大风险，参数已受风控约束保持稳健]"
        if relax_ok and min_score < curr_min_score:
            rationale += (f" [边缘候选反事实证据: n={relax_evidence.get('n')} "
                          f"5日净收益均值{relax_evidence.get('mean_net_5d', 0):+.2%} "
                          f"胜率{relax_evidence.get('win_rate', 0):.0%}，允许 min_score 小步下调]")

    now = datetime.now().isoformat()
    style_plan = normalize_style_plan(raw.get("style_plan"))
    style_controls = normalize_style_controls(raw.get("style_controls"))
    version = f"directive-{effective_date.replace('-', '')}-{datetime.now().strftime('%H%M%S%f')}"
    return {
        "version": version,
        "review_date": review_date,
        "effective_date": effective_date,
        "created_at": now,
        "regime": str(raw.get("regime") or regime or "sideways"),
        "intent": str(raw.get("intent") or "平衡巡航").strip(),
        "summary": summary,
        "diagnosis": diagnosis,
        "rationale": rationale,
        "hypothesis": str(raw.get("hypothesis") or "观察该策略版本的决策质量与执行结果").strip(),
        **({"style_plan": style_plan} if style_plan else {}),
        **({"style_controls": style_controls} if style_controls else {}),
        "evaluation": {
            "previous_version": str(evaluation.get("previous_version") or "").strip(),
            "verdict": verdict,
            "evidence": str(evaluation.get("evidence") or "当日事实不足，暂不下结论").strip(),
        },
        "params": {
            "top_k": top_k,
            "min_score": min_score,
            "max_weight": max_weight,
        },
    }


def _build_prompt(review_date: str, effective_date: str, review_data: Dict,
                  llm_review: str, regime: str, current_params: Dict,
                  current_directive: Dict = None) -> str:
    """要求 LLM 为下一交易日直接输出结构化策略版本。"""
    daily_facts = review_data.get("daily_facts") or {}
    current_directive = current_directive or {}

    # 基准与区间绩效：让"相对基准改善"的决策要求有数据可依
    benchmark_lines = []
    cumulative_pnl_pct = review_data.get("cumulative_pnl_pct")
    benchmark_pnl_pct = review_data.get("benchmark_pnl_pct")
    if benchmark_pnl_pct is not None:
        excess = (cumulative_pnl_pct or 0) - benchmark_pnl_pct
        benchmark_lines.append(
            f"账户累计收益率：{cumulative_pnl_pct or 0:+.2%}"
            f"（基准沪深300 {benchmark_pnl_pct:+.2%}，相对超额 {excess:+.2%}）"
        )
    performance = review_data.get("performance") or {}
    if performance:
        benchmark_lines.append(
            "区间绩效：总收益 {total_return:+.2%}，最大回撤 {max_drawdown:+.2%}，"
            "夏普 {sharpe_ratio:.2f}（{trading_days}个交易日）".format(
                **{key: performance.get(key) or 0 for key in (
                    "total_return", "max_drawdown", "sharpe_ratio",
                    "information_ratio", "trading_days")}
            )
        )
        if performance.get("benchmark_available") is False:
            benchmark_lines.append("基准不完整，信息比率不可用。")
        elif performance.get("information_ratio") is not None:
            benchmark_lines.append(f"信息比率：{performance['information_ratio']:.2f}")
    if benchmark_pnl_pct is None:
        benchmark_lines.append("基准收益未知，禁止将缺行情解释为基准零收益或与基准持平。")
    regime_attr = review_data.get("regime_attribution") or {}
    if regime_attr:
        benchmark_lines.append(
            f"分市场环境归因：{json.dumps(regime_attr, ensure_ascii=False)}"
        )

    benchmark_block = ""
    if benchmark_lines:
        benchmark_block = "\n相对基准与区间绩效：\n" + "\n".join(
            f"- {line}" for line in benchmark_lines
        ) + "\n"

    import config
    style_mode = config.CANDIDATE_SOURCE == "style_pools"
    if style_mode:
        style_enum = {k: v for k, v in LIVE_STYLE_DESCRIPTIONS.items() if k in config.STYLE_LIVE_STYLES}
        example_styles = json.dumps(list(style_enum)[:2], ensure_ascii=False)
    else:
        style_enum, example_styles = STYLE_DESCRIPTIONS, '["trend_following", "swing"]'
    style_controls_rule = style_controls_json = ""
    if style_mode:
        bounds = style_control_bounds()
        market_value, total_assets = review_data.get("market_value"), review_data.get("total_assets")
        exposure_text = (f"{market_value / total_assets:.1%}" if market_value is not None and total_assets
                         else "未知")
        effective = effective_style_controls(current_directive or None)
        style_controls_rule = f"""13. 当前运行在风格池模式：买入由硬规则按风格名额与 LLM 风险否决完成，params.top_k/min_score/max_weight 盘中不生效，仅作记录。
    你真正能调的是 style_controls，它只控制明日开新仓的节奏，不会触发卖出；单票仓位、止损、持有期、风格名额不可调：
    - max_total_exposure：股票总仓位上限，小数，范围 {bounds['exposure'][0]:.2f}-{bounds['exposure'][1]:.2f}，越界会被系统钳制；
    - max_daily_buys：明日最多新开仓只数，整数，范围 {bounds['daily_buys'][0]}-{bounds['daily_buys'][1]}，越界会被系统钳制；
    - reason：不超过 200 字，必须引用下列证据。
    当前持仓仓位占总资产 {exposure_text}，市场环境 {regime}，现行生效值 max_total_exposure={effective['max_total_exposure']:.2f} max_daily_buys={effective['max_daily_buys']}（来源 {effective['source']}）。
    账户相对沪深300的表现见上文；降低仓位会在上涨市中落后指数，提高仓位会放大回撤，请据证据权衡，不要机械地逢熊就降、逢涨就加。证据不足时保持现行值。
"""
        style_controls_json = """,
  "style_controls": {"max_total_exposure": 0.5, "max_daily_buys": 2, "reason": "引用仓位、环境、相对基准表现说明为何调整或保持"}"""
    return f"""你是 AlphaPilot 的独立复盘与策略评估智能体，与盘中交易员分工。
请检查交易员的成绩、踏空与错误入场，为下一交易日生成有版本的策略和动态提示计划。
你的任务是纠错与比较替代方案，不能因为交易员给出了理由就认定其正确，也不改写硬风控。

复盘日期：{review_date}
生效日期：{effective_date}
市场环境：{regime}
账户总资产：{review_data.get('total_assets', 0):.2f}
当日盈亏：{review_data.get('daily_pnl', 0):.2f}
当日交易数：{len(review_data.get('trade_reviews') or [])}
当前策略参数：{json.dumps(current_params, ensure_ascii=False)}
当前完整策略：{json.dumps(current_directive, ensure_ascii=False)}
{benchmark_block}
当日决策与执行事实：
{json.dumps(daily_facts, ensure_ascii=False)}

已有日终复盘：
{llm_review or '无'}

自主决策与风控要求：
1. 你可以保持、探索、收紧或放宽策略；不要机械地按连续天数或单一胜率规则行动。
2. 要区分“市场无机会”“评分门槛压制”“模型或数据降级”“计划被阻断”和“执行失败”。
3. 严禁以“产生更多买单”作为策略成功的标准。调整依据必须是成熟样本的真实净收益、哪类拒绝产生错误，以及相对基准的改善；若提供了相对基准与分环境归因数据，必须引用。
4. 必须依据当日决策漏斗评估上一策略的 hypothesis；证据不足时 verdict 必须为 inconclusive。
5. 当 verdict 为 inconclusive 时，严禁下调入场门槛 (降低 min_score) 或放大单票仓位 (提高 max_weight) 扩大风险。
6. 只输出一个 JSON 对象，不要 Markdown 或额外文字。
7. params.top_k 必须是 1-5 的整数；params.min_score 必须为 45-75；params.max_weight 必须为 0.03-0.25。
8. 同时检查空仓HOLD的机会成本、持仓HOLD、T+1锁定、解析失败与实际买入成绩；同日同股重复扫描不能充数。
   事后最高价只说明曾有波段空间，不等于能成交；缺日线、样本未成熟或收益口径未核验必须写明未知。
9. 根据市场状态选择趋势跟随、波段、超跌反弹、事件或防守重点；不只寻找低估股，也不把熊市当作永久禁买。
   T+0必须有执行链路和证券制度支持；不得以提示词将普通A股改成T+0，不得把短线波动直接称为套利。
10. style_plan 只调整分析重点、待验证假设和失效条件，不修改系统规则。
    计划仅在生效日期且市场状态匹配时使用；盘中状态切换按当前市场重评。
    preferred_styles 从以下枚举选择1-4个，不重复：{json.dumps(style_enum, ensure_ascii=False)}
    focus 和 invalidate_when 各不超过{STYLE_TEXT_LIMIT}字（超出会被截断）。缺少有效收益证据时可提出分析假设，但不能宣称已验证提升。
11. style_plan 中的入场/观察条件只能引用下列盘中可观测字段，且数值必须落在其实际取值范围内；
    不得要求不存在的数据（盘口、分时、主力资金流向），也不得设置字段从未达到过的阈值：
    {json.dumps(OBSERVABLE_FIELDS, ensure_ascii=False)}
12. 边缘候选（综合分低于 min_score 不超过 {RELAX_BAND:.0f} 分）近期成熟反事实证据：{json.dumps(review_data.get('relax_evidence') or {'allowed': False, 'reason': '未提供'}, ensure_ascii=False)}
    仅当 allowed 为 true 时，inconclusive 下才允许 min_score 最多下调 {RELAX_MAX_STEP:.0f} 分；max_weight 仍不得提高。
{style_controls_rule}
JSON 格式：
{{
  "intent": "平衡巡航/谨慎探索/主动进攻/防守观察等简短意图",
  "regime": "bull/bear/sideways/rebound",
  "summary": "给用户的一句话驾驶结论",
  "diagnosis": "候选、评分、LLM判断、计划或执行链路的主要诊断",
  "rationale": "为什么选择这些参数，必须引用当天事实",
  "hypothesis": "明日怎样的结果会支持或否定这次调整",
  "evaluation": {{"previous_version": "当前策略版本", "verdict": "supported/refuted/inconclusive", "evidence": "引用当日漏斗和执行事实"}},
  "params": {{"top_k": 3, "min_score": 58, "max_weight": 0.1}},
  "style_plan": {{"preferred_styles": {example_styles}, "focus": "引用成绩证据，说明优先分析的机会及待验证假设", "invalidate_when": "什么市场变化或后续结果将否定计划"}}{style_controls_json}
}}"""


def _call_directive_llm(prompt: str) -> Optional[str]:
    """结构化指令使用独立协议，不把推理文本当 JSON 或复盘散文。"""
    from strategy.mimo_client import post_chat_completion
    from review.llm_review import LLM_MODEL, MIMO_API_KEY, MIMO_BASE_URL
    payload = {
        "model": LLM_MODEL,
        "messages": [
            {"role": "system", "content": "你生成受风控约束的策略 JSON。只输出一个完整 JSON 对象，不要分析过程、Markdown或额外文字。"},
            {"role": "user", "content": prompt},
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": 6000, "temperature": 0.2,
    }
    response = post_chat_completion(payload=payload, base_url=MIMO_BASE_URL,
                                    api_key=MIMO_API_KEY, http_timeout=120)
    choices = (response or {}).get("choices") or []
    if not choices:
        logger.warning("策略指令调用未返回 choices")
        return None
    choice = choices[0]
    content = (choice.get("message") or {}).get("content") or ""
    logger.info("策略指令响应: finish_reason=%s chars=%s sha256=%s",
                choice.get("finish_reason"), len(content), hashlib.sha256(content.encode()).hexdigest())
    if choice.get("finish_reason") in ("length", "content_filter"):
        return None
    return content.strip() or None


def generate_and_save_strategy_directive(review_date: str, review_data: Dict,
                                         llm_review: str, regime: str,
                                         current_params: Dict,
                                         db_path: str = None,
                                         effective_date: str = None,
                                         llm_call: Callable[[str], Optional[str]] = None,
                                         current_directive: Dict = None) -> Optional[Dict]:
    """生成并持久化下一交易日策略指令；失败时保留上一有效版本。"""
    effective_date = effective_date or _next_trading_date(review_date)
    relax_evidence = review_data.get("relax_evidence")
    if relax_evidence is None and current_params and current_params.get("min_score") is not None:
        try:
            from data.database import Database
            with Database(db_path=db_path, readonly=True) as _db:
                relax_evidence = marginal_band_evidence(_db, float(current_params["min_score"]), review_date)
        except Exception as exc:  # noqa: BLE001 - 证据不可用时维持锁定
            relax_evidence = {"allowed": False, "n": 0, "reason": f"反事实不可用: {type(exc).__name__}"}
        review_data = {**review_data, "relax_evidence": relax_evidence}
    prompt = _build_prompt(
        review_date,
        effective_date,
        review_data,
        llm_review,
        regime,
        current_params,
        current_directive=current_directive,
    )
    if llm_call is None:
        llm_call = _call_directive_llm
    raw_text = llm_call(prompt)
    raw = _extract_json(raw_text or "")
    if raw is None:
        logger.warning("AI 未返回可解析的策略指令，沿用上一有效版本")
        return None
    try:
        directive = normalize_strategy_directive(raw, review_date, effective_date, regime,
                                                 current_params=current_params,
                                                 relax_evidence=relax_evidence)
    except ValueError as exc:
        logger.warning("AI 策略指令无效，沿用上一有效版本: %s", exc)
        return None

    from data.database import Database
    with Database(db_path=db_path) as db:
        db.save_strategy_directive(directive, review_text=llm_review)
    logger.info("AI 策略指令已保存: %s，%s 生效", directive["version"], effective_date)
    return directive


def get_effective_trade_policy(date: str, regime: str, db_path: str = None,
                               readonly: bool = True) -> Optional[Dict]:
    """返回当天生效的 AI 策略参数；不存在时由调用方走兼容默认策略。"""
    from data.database import Database
    with Database(db_path=db_path, readonly=readonly) as db:
        directive = db.get_effective_strategy_directive(date)
    if not directive:
        return None
    params = directive.get("params") or {}
    try:
        normalized = normalize_strategy_directive(
            directive,
            directive.get("review_date", date),
            directive.get("effective_date", date),
            directive.get("regime", regime),
        )
    except ValueError as exc:
        logger.warning("已保存策略指令无效，忽略: %s", exc)
        return None
    normalized["version"] = directive.get("version", normalized["version"])
    normalized["valid_for_date"] = directive.get("effective_date") == date
    return normalized
