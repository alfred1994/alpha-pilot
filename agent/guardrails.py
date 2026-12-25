"""护栏：纯函数，只拒绝或裁剪模型的指令，绝不替模型做决定。

输入是模型解析后的 actions 与系统事实（账户、行情、流动性、行业）；输出是可执行订单、
被拒绝的指令（含原因，下一轮回喂模型）以及告警。这里不读库、不联网、不取时钟，便于单测。
成交价永远由系统行情决定，模型给出的任何价格字段（除自己的止损/止盈计划外）都被忽略。
"""
import math
import re
from dataclasses import dataclass, field
from typing import Dict, List

from agent.settings import AgentSettings
from data.adjusted_daily import ELIGIBLE_CODE  # 沪深主板 + 创业板普通股

LOT = 100
LIMIT_EPS = 0.005


@dataclass
class Fees:
    commission_rate: float = 0.0003
    min_commission: float = 5.0
    stamp_tax_rate: float = 0.0005
    slippage_rate: float = 0.0005


@dataclass
class GuardCtx:
    total_assets: float
    cash: float
    day_open_equity: float
    peak_equity: float
    holdings: Dict[str, dict]     # code -> {shares, sellable, price, industry}
    info: Dict[str, dict]         # code -> {name, price, up_limit, down_limit, volume, avg_amount20, industry, quote_ok, quote_reason}
    buys_today: int = 0
    buy_amount_today: float = 0.0
    fees: Fees = field(default_factory=Fees)


@dataclass
class Order:
    code: str
    name: str
    side: str            # buy / sell
    shares: int
    ref_price: float     # 系统行情价（仅用于估算与记录；实际成交价由账户引擎按行情+滑点决定）
    notes: List[str]     # 被裁剪的说明；空表示按原样通过
    requested: dict
    plan: dict


@dataclass
class Rejection:
    code: str
    side: str
    reason: str
    requested: dict


@dataclass
class GuardResult:
    orders: List[Order] = field(default_factory=list)
    rejections: List[Rejection] = field(default_factory=list)
    plan_updates: Dict[str, dict] = field(default_factory=dict)   # 持仓上的 hold 指令只更新退出计划
    alerts: List[dict] = field(default_factory=list)


def is_delisting(name: str) -> bool:
    """退市整理期股票（名称带“退”）。ST/*ST 允许买入，风险由模型自己判断。"""
    return "退" in str(name or "")


def _num(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def plan_of(action: dict, ref_price: float, notes: List[str]) -> dict:
    """提取模型自己的退出计划；价格方向明显不合理的止损/止盈丢弃并说明（止损必须低于现价，止盈必须高于现价）。"""
    plan = {k: action.get(k) for k in ("invalidation", "thesis", "horizon_days", "confidence")}
    stop, target = _num(action.get("stop_loss_price")), _num(action.get("take_profit_price"))
    plan["stop_loss_price"] = stop if stop and 0 < stop < ref_price else None
    plan["take_profit_price"] = target if target and target > ref_price else None
    if stop is not None and plan["stop_loss_price"] is None:
        notes.append(f"止损价{stop}不低于现价{ref_price:.2f}，已忽略")
    if target is not None and plan["take_profit_price"] is None:
        notes.append(f"止盈价{target}不高于现价{ref_price:.2f}，已忽略")
    return plan


def _round_trip_cost_factor(fees: Fees) -> float:
    return 1 + fees.slippage_rate + fees.commission_rate


def evaluate(actions: List[dict], ctx: GuardCtx, limits: AgentSettings) -> GuardResult:
    """对模型 actions 逐条过护栏；先处理卖出（释放资金与额度），再处理买入。"""
    result = GuardResult()
    seen = set()
    sells, buys, holds = [], [], []
    for action in actions:
        code, side = action["code"], action["action"]
        key = (code, side)
        if side != "hold" and key in seen:
            result.rejections.append(Rejection(code, side, "同一轮重复指令，只处理第一条", action))
            continue
        seen.add(key)
        {"sell": sells, "buy": buys, "hold": holds}[side].append(action)

    # 预算：随订单通过逐步消耗
    budget = {
        "cash": ctx.cash,
        "market_value": sum(h["shares"] * h["price"] for h in ctx.holdings.values()),
        "industry": {},
        "buys": ctx.buys_today,
        "buy_amount": ctx.buy_amount_today,
        "positions": len(ctx.holdings),
    }
    for h in ctx.holdings.values():
        if h.get("industry"):
            budget["industry"][h["industry"]] = budget["industry"].get(h["industry"], 0.0) + h["shares"] * h["price"]
    sold_codes = set()

    for action in sells:
        _sell(action, ctx, result, budget, sold_codes)
    for action in holds:
        code = action["code"]
        if code in ctx.holdings and code in ctx.info:
            notes: List[str] = []
            price = ctx.info[code]["price"]
            plan = plan_of(action, price, notes)
            if plan["stop_loss_price"] or plan["take_profit_price"] or plan["invalidation"] or plan["thesis"]:
                result.plan_updates[code] = plan
    halt = _buy_halt(ctx, limits)
    exposure = _exposure_cap(ctx, limits, result)
    for action in buys:
        _buy(action, ctx, limits, result, budget, sold_codes, halt, exposure)
    return result


def _info_problem(info: dict):
    if not info:
        return "行情缺失，无法核验价格"
    if not info.get("quote_ok"):
        return f"行情无效或过期: {info.get('quote_reason') or '未通过校验'}"
    price = _num(info.get("price"))
    volume = _num(info.get("volume"))
    if not price or price <= 0:
        return "价格非法"
    if volume is not None and volume <= 0:
        return "无成交量，疑似停牌"
    return None


def _sell(action: dict, ctx: GuardCtx, result: GuardResult, budget: dict, sold_codes: set):
    code = action["code"]
    holding = ctx.holdings.get(code)

    def reject(reason: str):
        result.rejections.append(Rejection(code, "sell", reason, action))

    if not holding:
        return reject("未持有该标的，无法卖出")
    info = ctx.info.get(code)
    problem = _info_problem(info)
    if problem:
        return reject(problem)
    price = float(info["price"])
    if info.get("down_limit") and price <= float(info["down_limit"]) + LIMIT_EPS:
        return reject(f"已在跌停价{float(info['down_limit']):.2f}，按规则无法卖出，等开板后再试")
    sellable = int(holding.get("sellable", 0))
    if sellable <= 0:
        return reject("T+1：该仓位今日买入，今日不可卖出")
    held = int(holding["shares"])
    pct = _num(action.get("shares_pct"))
    pct = 1.0 if pct is None else pct
    if not 0 < pct <= 1:
        return reject(f"shares_pct={action.get('shares_pct')} 非法，必须在(0,1]")
    notes: List[str] = []
    shares = held if pct >= 0.999 else (int(held * pct) // LOT) * LOT
    if shares < LOT and held >= LOT and pct < 0.999:
        return reject(f"卖出比例{pct:.0%}不足一手(100股)")
    if shares > sellable:
        notes.append(f"可卖仅{sellable}股(T+1)，由{shares}股裁剪")
        shares = sellable
    if shares <= 0:
        return reject("可卖股数为0")
    sold_codes.add(code)
    if shares >= held:
        budget["positions"] -= 1
    est = shares * price
    gross = shares * price * (1 - ctx.fees.slippage_rate)
    fee = max(gross * ctx.fees.commission_rate, ctx.fees.min_commission) + gross * ctx.fees.stamp_tax_rate
    budget["cash"] += max(0.0, gross - fee)
    budget["market_value"] -= est
    if holding.get("industry"):
        budget["industry"][holding["industry"]] = budget["industry"].get(holding["industry"], 0.0) - est
    result.orders.append(Order(code, info.get("name") or code, "sell", shares, price, notes, action, {}))


def _buy_halt(ctx: GuardCtx, limits: AgentSettings):
    """账户级新买入闸门；触发则所有买入被拒（卖出不受影响）。"""
    if ctx.day_open_equity > 0 and ctx.total_assets / ctx.day_open_equity - 1 <= -limits.daily_loss_halt:
        return (f"当日亏损{ctx.total_assets / ctx.day_open_equity - 1:+.2%}已触及熔断线"
                f"-{limits.daily_loss_halt:.0%}，今日禁止新买入（可卖出）")
    return None


def _exposure_cap(ctx: GuardCtx, limits: AgentSettings, result: GuardResult):
    """深度回撤时降低总仓位上限。不能改成禁止买入：峰值不会自己回落，清仓后账户将永远买不回来。"""
    drawdown = 1 - ctx.total_assets / ctx.peak_equity if ctx.peak_equity > 0 else 0.0
    if drawdown < limits.drawdown_cut:
        return limits.max_exposure, f"总仓位上限{limits.max_exposure:.0%}"
    result.alerts.append({"kind": "drawdown_cut", "drawdown": round(drawdown, 4), "peak": ctx.peak_equity, "equity": ctx.total_assets})
    cap = min(limits.max_exposure, limits.drawdown_exposure)
    return cap, f"账户距峰值回撤{drawdown:.1%}，总仓位上限降为{cap:.0%}"


def _buy(action: dict, ctx: GuardCtx, limits: AgentSettings, result: GuardResult, budget: dict,
         sold_codes: set, halt, exposure):
    code = action["code"]

    def reject(reason: str):
        result.rejections.append(Rejection(code, "buy", reason, action))

    if halt:
        return reject(halt)
    if not re.match(ELIGIBLE_CODE, code):
        return reject("不在可交易范围（仅沪深主板与创业板普通股）")
    info = ctx.info.get(code)
    problem = _info_problem(info)
    if problem:
        return reject(problem)
    name = info.get("name") or code
    if is_delisting(name):
        return reject(f"{name} 处于退市整理期，不允许买入")
    price = float(info["price"])
    if info.get("up_limit") and price >= float(info["up_limit"]) - LIMIT_EPS:
        return reject(f"已在涨停价{float(info['up_limit']):.2f}，无法买入")
    avg_amount = _num(info.get("avg_amount20"))
    if avg_amount is None:
        return reject("缺少20日均成交额，无法核验流动性")
    if avg_amount < limits.min_amount:
        return reject(f"20日均成交额{avg_amount / 1e8:.2f}亿低于流动性下限{limits.min_amount / 1e8:.2f}亿")
    if code in sold_codes:
        return reject("同一轮已对该标的下达卖出，不允许同轮再买（防反复换手）")
    held = ctx.holdings.get(code)      # 加仓：target_weight 是加仓后的目标占比，只补差额，单票上限按加仓后占比计
    if not held and budget["positions"] >= limits.max_positions:
        return reject(f"持仓数已达上限{limits.max_positions}只")
    if budget["buys"] >= limits.max_buys_per_day:
        return reject(f"今日新开仓次数已达上限{limits.max_buys_per_day}")
    weight = _num(action.get("target_weight"))
    if weight is None or not 0 < weight <= 1:
        return reject(f"target_weight={action.get('target_weight')} 缺失或非法，必须在(0,1]")

    total = ctx.total_assets
    fees = ctx.fees
    existing = float(held["shares"]) * float(held["price"]) if held else 0.0
    value = weight * total - existing
    if held and value <= 0:
        return reject(f"已持有该标的，目标权重{weight:.0%}不高于现有占比{existing / total:.1%}，无需加仓")
    notes: List[str] = []

    def clip(cap: float, why: str):
        nonlocal value
        if value > cap:
            notes.append(f"{why}，目标金额{value:,.0f}→{max(cap, 0):,.0f}")
            value = max(cap, 0.0)

    clip(limits.max_weight * total - existing, f"单票上限{limits.max_weight:.0%}" + ("（含已持仓）" if held else ""))
    industry = info.get("industry")
    if industry:
        clip(limits.max_industry * total - budget["industry"].get(industry, 0.0), f"行业[{industry}]上限{limits.max_industry:.0%}")
    clip(exposure[0] * total - budget["market_value"], exposure[1])
    clip(limits.max_turnover * total - budget["buy_amount"], f"当日买入换手上限{limits.max_turnover:.0%}")
    clip(budget["cash"] / _round_trip_cost_factor(fees) - fees.min_commission, "可用现金")

    unit_price = price * (1 + fees.slippage_rate)
    shares = int(value / unit_price / LOT) * LOT
    order_value = shares * unit_price
    if shares < LOT or order_value < limits.min_order_value:
        detail = "；".join(notes) if notes else f"目标金额{value:,.0f}元"
        return reject(f"{detail}，按100股取整后为{shares}股={order_value:,.0f}元，低于最小下单额{limits.min_order_value:,.0f}元"
                      f"（1手={unit_price * LOT:,.0f}元，可用现金{budget['cash']:,.0f}元）")

    plan = plan_of(action, price, notes)
    commission = max(order_value * fees.commission_rate, fees.min_commission)
    budget["cash"] -= order_value + commission
    budget["market_value"] += order_value
    budget["buy_amount"] += order_value
    budget["buys"] += 1
    budget["positions"] += 0 if held else 1
    if industry:
        budget["industry"][industry] = budget["industry"].get(industry, 0.0) + order_value
    result.orders.append(Order(code, name, "buy", shares, price, notes, action, plan))
