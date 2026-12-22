"""事后评估（确定性，不调模型）：成交后 1/5/10 个交易日相对沪深300 的表现，以及买入时自己的止损/止盈有没有被走到。

口径：以成交当日收盘（等比复权）为起点、第 N 个后续交易日收盘为终点；沪深300 取同两个日期的收盘。
卖出单的 ret_pct 是卖出之后该股的涨跌：负数 = 避开了下跌，正数 = 卖飞。
止损/止盈用收盘价（不复权）判断，只看买入单的第 10 日评估行；盘中触及不算，所以这是"收盘口径的近似"。
一个 (订单, 周期) 只在数据齐全（该股与沪深300 在两个日期都有收盘）时写入一次，写入后永不重算。
"""
import json
from datetime import date, timedelta
from typing import Dict, List

HORIZONS = (1, 5, 10)
LOOKBACK_DAYS = 60     # 只回看近 60 天的成交；更早且仍缺数据的（停牌/退市）不再重试


def _plan_hit(req: dict, fill: float, series: list, i0: int, horizon: int):
    stop, target = req.get("stop_loss_price"), req.get("take_profit_price")
    stop = stop if isinstance(stop, (int, float)) and 0 < stop < fill else None
    target = target if isinstance(target, (int, float)) and target > fill else None
    if stop is None and target is None:
        return None, None
    for k in range(1, horizon + 1):
        raw = series[i0 + k][2]
        if stop is not None and raw <= stop:
            return "stop", k
        if target is not None and raw >= target:
            return "target", k
    return "none", None


def evaluate(store, market, upto: str) -> List[dict]:
    """返回截至 upto（含）已成熟、尚未入库的评估行；不写库，调用方决定是否 save_outcomes。"""
    done = store.outcome_keys()
    since = (date.fromisoformat(upto) - timedelta(days=LOOKBACK_DAYS)).isoformat()
    orders = [o for o in store.filled_orders(since) if o["ts"][:10] < upto and o["price"]
              and any((o["id"], h) not in done for h in HORIZONS)]
    if not orders:
        return []
    codes = sorted({o["code"] for o in orders})
    closes = market.closes(codes, since, upto)
    hs300 = market.hs300_closes(upto)
    rows = []
    for o in orders:
        series = closes.get(o["code"]) or []
        index = {d: i for i, (d, _, _) in enumerate(series)}
        i0 = index.get(o["ts"][:10])
        if i0 is None:
            continue
        req = json.loads(o["requested"] or "{}") if o["side"] == "buy" else {}
        for h in HORIZONS:
            if (o["id"], h) in done or i0 + h >= len(series):
                continue
            d0, dj = series[i0][0], series[i0 + h][0]
            if d0 not in hs300 or dj not in hs300:
                continue
            row = {"order_id": o["id"], "horizon": h, "code": o["code"], "side": o["side"], "trade_date": o["ts"][:10],
                   "eval_date": dj, "ret_pct": (series[i0 + h][1] / series[i0][1] - 1) * 100,
                   "hs300_ret_pct": (hs300[dj] / hs300[d0] - 1) * 100, "plan_hit": None, "plan_day": None}
            if o["side"] == "buy" and h == HORIZONS[-1]:
                row["plan_hit"], row["plan_day"] = _plan_hit(req, float(o["price"]), series, i0, h)
            rows.append(row)
    return rows


def round_trips(store, market, upto: str, days: int = 30) -> List[Dict]:
    """近 days 天的已成交卖出：实现盈亏、持有天数、退出原因（stop_loss/take_profit/model_sell）。

    pnl_pct 取自账户成交（相对持仓均价，未扣费）；持有天数 = 最近一笔同代码买入到本次卖出的交易日数。
    """
    since = (date.fromisoformat(upto) - timedelta(days=days)).isoformat()
    filled = store.filled_orders((date.fromisoformat(upto) - timedelta(days=LOOKBACK_DAYS + days)).isoformat())
    last_buy, out = {}, []
    for o in filled:
        if o["ts"][:10] > upto:
            break
        if o["side"] == "buy":
            last_buy[o["code"]] = o["ts"][:10]
        elif o["ts"][:10] >= since:
            reason = o["decision_id"].rsplit(":", 1)[-1] if o["decision_id"].startswith("exit:") else "model_sell"
            out.append({"code": o["code"], "sell_date": o["ts"][:10], "pnl_pct": (o["pnl_pct"] or 0) * 100,
                        "hold_days": market.hold_days(last_buy[o["code"]], o["ts"][:10]) if o["code"] in last_buy else None,
                        "exit": reason})
    return out
