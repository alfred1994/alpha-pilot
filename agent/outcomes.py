"""事后评估（确定性，不调模型）：成交后 1/5/10 个交易日相对沪深300 的表现，以及买入时自己的止损/止盈有没有被走到。

口径：以成交当日收盘（等比复权）为起点、第 N 个后续交易日收盘为终点；沪深300 取同两个日期的收盘。
卖出单的 ret_pct 是卖出之后该股的涨跌：负数 = 避开了下跌，正数 = 卖飞。
止损/止盈优先使用不复权日内最低/最高价判断（兼容仅有收盘价的 3 元组序列），只看买入单的第 10 日评估行。
一个 (订单, 周期) 只在数据齐全（该股与沪深300 在两个日期都有收盘）时写入一次，写入后永不重算。
"""
import json
from datetime import date, timedelta
from typing import Dict, List, Tuple

HORIZONS = (1, 5, 10)
LOOKBACK_DAYS = 60     # 只回看近 60 天的成交；更早且仍缺数据的（停牌/退市）不再重试


def _plan_hit(req: dict, fill: float, series: list, i0: int, horizon: int):
    stop, target = req.get("stop_loss_price"), req.get("take_profit_price")
    stop = stop if isinstance(stop, (int, float)) and 0 < stop < fill else None
    target = target if isinstance(target, (int, float)) and target > fill else None
    if stop is None and target is None:
        return None, None
    for k in range(1, horizon + 1):
        bar = series[i0 + k]
        low = bar[3] if len(bar) >= 5 and bar[3] is not None else bar[2]
        high = bar[4] if len(bar) >= 5 and bar[4] is not None else bar[2]
        if stop is not None and low <= stop:
            return "stop", k
        if target is not None and high >= target:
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
        index = {bar[0]: i for i, bar in enumerate(series)}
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

    pnl_pct 取自账户成交（相对持仓均价，未扣费）；持有天数 = 首次建仓买入到本次卖出的交易日数（加仓不重置）。
    """
    since = (date.fromisoformat(upto) - timedelta(days=days)).isoformat()
    filled = store.filled_orders((date.fromisoformat(upto) - timedelta(days=LOOKBACK_DAYS + days)).isoformat())
    first_buy, open_shares, out = {}, {}, []
    for o in filled:
        day = o["ts"][:10]
        if day > upto:
            break
        code = o["code"]
        shares = int(o.get("shares") or 0)
        if o["side"] == "buy":
            if open_shares.get(code, 0) <= 0:
                first_buy[code] = day
            open_shares[code] = open_shares.get(code, 0) + shares
        else:
            if day >= since:
                reason = o["decision_id"].rsplit(":", 1)[-1] if o["decision_id"].startswith("exit:") else "model_sell"
                out.append({"code": code, "sell_date": day, "pnl_pct": (o["pnl_pct"] or 0) * 100,
                            "hold_days": market.hold_days(first_buy[code], day) if code in first_buy else None,
                            "exit": reason})
            if shares <= 0 or open_shares.get(code, 0) <= shares:
                open_shares[code] = 0
                first_buy.pop(code, None)
            else:
                open_shares[code] -= shares
    return out


def scorecards(store, horizon: int = 5) -> Tuple[Dict[int, dict], Dict[str, dict]]:
    """按经验编号 playbook_ids 与战法标签 setup 聚合买入单的成熟超额收益统计。"""
    rows = store._all(
        "SELECT oc.ret_pct, oc.hs300_ret_pct, o.requested FROM agent_outcomes oc "
        "JOIN agent_orders o ON o.id = oc.order_id AND o.agent_id = oc.agent_id "
        "WHERE oc.agent_id=? AND oc.side='buy' AND oc.horizon=?",
        (store.agent_id, horizon))
    pb_acc: Dict[int, List[float]] = {}
    setup_acc: Dict[str, List[float]] = {}
    for r in rows:
        if r["ret_pct"] is None or r["hs300_ret_pct"] is None:
            continue
        excess = float(r["ret_pct"]) - float(r["hs300_ret_pct"])
        try:
            req = json.loads(r["requested"] or "{}")
        except (TypeError, ValueError):
            req = {}
        if not isinstance(req, dict):
            continue
        setup = str(req.get("setup") or "").strip()
        if setup:
            setup_acc.setdefault(setup, []).append(excess)
        raw_ids = req.get("playbook_ids")
        if isinstance(raw_ids, list):
            seen = set()
            for pid in raw_ids:
                if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or pid in seen:
                    continue
                seen.add(pid)
                pb_acc.setdefault(pid, []).append(excess)

    def _summarize(acc: dict) -> dict:
        return {k: {"n": len(v), "mean_excess": sum(v) / len(v), "win_rate": sum(1 for x in v if x > 0) / len(v)}
                for k, v in acc.items()}

    return _summarize(pb_acc), _summarize(setup_acc)
