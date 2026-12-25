"""观察构建：模型看到的一切事实都由系统计算，模型从不提供数据。

build() 产出可 JSON 化的 data（写入决策日志、供 Phase 2 复盘回放）；render() 把它渲染成提示词。
不向模型提供任何外部自由文本（新闻标题、帖子），只给系统算出的数字。
"""
import hashlib
import json
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import pandas as pd

from agent.guardrails import is_delisting
from agent.settings import AgentSettings

LIMIT_EPS = 0.005
INDUSTRY_SHOW, INDUSTRY_MIN = 8, 5   # 行业涨跌榜各列几个；少于几只股票的行业不列
WEEKDAYS = "一二三四五六日"


@dataclass
class Observation:
    data: dict
    quotes: Dict[str, dict]
    hist: Dict[str, dict]
    industries: Dict[str, str]
    rows: Dict[str, dict] = field(default_factory=dict)   # 全市场可买股票的特征行，供模型自己的筛选条件执行

    @property
    def digest(self) -> str:
        return hashlib.sha1(json.dumps(self.data, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _r(value, digits=2):
    return None if value is None else round(float(value), digits)


def limit_state(q: dict) -> str:
    if not q or not q.get("price"):
        return ""
    if q.get("up_limit") and q["price"] >= q["up_limit"] - LIMIT_EPS:
        return "涨停"
    if q.get("down_limit") and q["price"] <= q["down_limit"] + LIMIT_EPS:
        return "跌停"
    return ""


def _breadth(universe_quotes: List[dict]) -> dict:
    up = sum(1 for q in universe_quotes if (q.get("change_pct") or 0) > 0)
    down = sum(1 for q in universe_quotes if (q.get("change_pct") or 0) < 0)
    return {"sample": len(universe_quotes), "up": up, "down": down, "flat": len(universe_quotes) - up - down,
            "limit_up": sum(1 for q in universe_quotes if limit_state(q) == "涨停"),
            "limit_down": sum(1 for q in universe_quotes if limit_state(q) == "跌停"),
            "note": "样本=沪深主板+创业板全部有行情的股票"}


def _industry_moves(rows: Dict[str, dict]) -> List[dict]:
    groups: Dict[str, list] = {}
    for r in rows.values():
        if r["industry"] and r["chg_pct"] is not None:
            groups.setdefault(r["industry"], []).append(r["chg_pct"])
    return sorted(({"industry": k, "chg_pct": _r(sum(v) / len(v)), "count": len(v)} for k, v in groups.items() if len(v) >= INDUSTRY_MIN),
                  key=lambda x: -x["chg_pct"])


def _portfolio_vol(holdings: List[dict], hist: Dict[str, dict]) -> Optional[float]:
    """按当前权重合并近 20 日实际走势得到账户日波动(%)，含股票间联动；任何一只缺历史就不给数，避免低估。"""
    if not holdings:
        return 0.0
    series = [(h["weight_pct"], (hist.get(h["code"]) or {}).get("daily")) for h in holdings]
    if any(daily is None for _, daily in series):
        return None
    return float(pd.concat([daily * weight for weight, daily in series], axis=1).fillna(0.0).sum(axis=1).std())


def build(settings: AgentSettings, market, account, store, *, now, trigger: str, session: str,
          fees: dict, persist: bool = True) -> Observation:
    today = now.strftime("%Y-%m-%d")
    holdings_codes = list(account.positions)
    universe = market.universe()
    quotes = market.quotes(list(dict.fromkeys(holdings_codes + universe)))
    indices = market.index_quotes()

    prices = {c: quotes[c]["price"] for c in holdings_codes if c in quotes}
    equity = account.total_assets(prices)
    mv = account.market_value(prices)

    # 全市场特征行：候选由模型自己筛选（agent/screen.py），这里只剔除护栏必然拒绝的（退市整理、流动性不足）与已持仓
    held = set(holdings_codes)
    all_codes = list(quotes)
    hist = market.history(all_codes)
    industries = market.industries(all_codes)
    fundamentals = market.fundamentals()

    def feature_row(code: str) -> dict:
        q, h, f = quotes[code], hist.get(code, {}), fundamentals.get(code, {})
        avg_amt = h.get("avg_amount20")
        return {
            "code": code, "name": q.get("name"), "price": _r(q.get("price")), "chg_pct": _r(q.get("change_pct")),
            "ret5": _r(h.get("ret5")), "ret20": _r(h.get("ret20")), "vol20": _r(h.get("vol20")),
            "pos60": _r(h.get("pos60")), "ma20_bias": _r(h.get("ma20_bias")), "atr_pct": _r(h.get("atr_pct")),
            "amount_yi": _r((q.get("amount") or 0) / 1e8), "avg_amount20_yi": _r(avg_amt / 1e8) if avg_amt else None,
            "vol_ratio": _r(q.get("vol_ratio")), "turnover": _r(q.get("turnover")), "float_mv_yi": _r(q.get("float_mv_yi")),
            **{k: _r(f.get(k)) for k in ("pe", "pb", "roe", "np_yoy")},
            "st": int("ST" in str(q.get("name") or "").upper()), "limit": limit_state(q), "industry": industries.get(code, ""),
        }

    rows = {c: feature_row(c) for c in all_codes if c not in held and not is_delisting(quotes[c]["name"])
            and quotes[c].get("quote_ok") and (quotes[c].get("volume") or 0) > 0
            and (hist.get(c, {}).get("avg_amount20") or 0) >= settings.min_amount}

    # 账户
    prev = store.last_snapshot_before(today)
    day_open = float(prev["total_assets"]) if prev and prev.get("total_assets") else account.initial_capital
    peak = max(float(store.get_meta("peak_equity", account.initial_capital) or 0), equity)
    if persist:
        store.set_meta("peak_equity", peak)
    hs300_now = (indices.get("hs300") or {}).get("price")
    hs300_start = store.get_meta("hs300_start")
    if hs300_start is None and hs300_now:
        hs300_start = hs300_now
        if persist:
            store.set_meta("hs300_start", hs300_start)
    stats = store.day_order_stats(today)
    since_start = equity / account.initial_capital - 1
    hs300_pct = (hs300_now / hs300_start - 1) if hs300_now and hs300_start else None
    account_block = {
        "cash": _r(account.cash, 0), "total_assets": _r(equity, 0), "market_value": _r(mv, 0),
        "exposure": _r(mv / equity if equity else 0, 4), "today_pnl_pct": _r((equity / day_open - 1) * 100),
        "since_start_pct": _r(since_start * 100), "hs300_since_start_pct": _r(hs300_pct * 100) if hs300_pct is not None else None,
        "excess_vs_hs300_pct": _r((since_start - hs300_pct) * 100) if hs300_pct is not None else None,
        "drawdown_from_peak_pct": _r((1 - equity / peak) * 100 if peak else 0),
        "initial_cash": _r(account.initial_capital, 0), "day_open_equity": day_open, "peak_equity": peak, "buys_today": stats["buys"],
        "buy_turnover_today_pct": _r(stats["buy_amount"] / equity * 100 if equity else 0),
        "slots_left": sum(1 for slot in settings.schedule if slot.zfill(5) > now.strftime("%H:%M")),
    }

    plans = store.plans()
    holdings = []
    for code in holdings_codes:
        pos, q = account.positions[code], quotes.get(code, {})
        price = q.get("price") or pos.get("current_price") or pos["buy_price"]
        sellable = account.get_sellable_shares(code, trade_date=today)
        plan = plans.get(code) or {}
        h_hist = hist.get(code, {})
        f = fundamentals.get(code, {})
        holdings.append({
            "code": code, "name": pos.get("name"), "shares": pos["shares"], "sellable": sellable,
            "t1": "可卖" if sellable else "今日买入，T+1锁定", "cost": _r(pos["buy_price"]), "price": _r(price),
            "unrealized_pct": _r((price / pos["buy_price"] - 1) * 100), "weight_pct": _r(price * pos["shares"] / equity * 100 if equity else 0),
            "hold_days": market.hold_days(pos.get("buy_date", today), today), "chg_pct": _r(q.get("change_pct")),
            "high": _r(q.get("high")), "low": _r(q.get("low")), "limit": limit_state(q), "industry": industries.get(code, ""),
            "ret5": _r(h_hist.get("ret5")), "ret20": _r(h_hist.get("ret20")), "vol20": _r(h_hist.get("vol20")),
            "pos60": _r(h_hist.get("pos60")), "ma20_bias": _r(h_hist.get("ma20_bias")), "atr_pct": _r(h_hist.get("atr_pct")),
            **{k: _r(f.get(k)) for k in ("pe", "pb", "roe", "np_yoy")},
            "plan": {k: plan.get(k) for k in ("stop_loss", "take_profit", "thesis", "invalidation", "horizon_days", "confidence")} if plan else None,
        })

    account_block["est_vol_pct"] = _r(_portfolio_vol(holdings, hist))

    last = store.last_decision()
    recent = []
    for d in store.recent_decisions(settings.recent_decisions):
        parsed = json.loads(d["parsed"]) if d.get("parsed") else {}
        outcomes = []
        for o in store.orders_of(d["id"]):
            if o["status"] == "filled" and o["side"] == "buy":
                q = quotes.get(o["code"])
                outcomes.append(f"买入{o['code']}@{o['price']:.2f} → " + (
                    f"现{(q['price'] / o['price'] - 1) * 100:+.1f}%" if o["code"] in held and q else "已不在持仓"))
            elif o["status"] == "filled":
                outcomes.append(f"卖出{o['code']}@{o['price']:.2f} 实现{(o['pnl_pct'] or 0) * 100:+.1f}%")
            elif o["status"] == "rejected":
                outcomes.append(f"{o['side']} {o['code']} 被护栏拒绝")
        recent.append({"ts": d["ts"][:16], "trigger": d["trigger"], "market_view": parsed.get("market_view", ""),
                       "outcomes": outcomes})
    exit_events = [json.loads(e["detail"]) for e in store.events_since(last["ts"] if last else "", ("exit_plan_executed",))]
    feedback = [{"code": o["code"], "side": o["side"], "status": o["status"], "reason": o["reason"]}
                for o in store.last_round_feedback()]
    playbook = [{"id": p["id"], "text": p["text"], "falsification": p["falsification"]} for p in store.active_playbook(now.isoformat())]
    refl = store.last_reflection(today)
    reflection = {"date": refl["trade_date"], "summary": (refl["summary"] or "")[:300]} if refl and refl["summary"] else None
    hs300_trend_raw = getattr(market, "hs300_trend", lambda *_: {})(today) or {}
    hs300_trend = ({k: _r(v) if k != "last_date" else v for k, v in hs300_trend_raw.items()}
                   if hs300_trend_raw else {})

    data = {
        "time": now.strftime("%Y-%m-%d %H:%M"), "weekday": "周" + WEEKDAYS[now.weekday()], "session": session, "trigger": trigger,
        "account": account_block, "holdings": holdings,
        "market": {"indices": {k: {"price": _r(v["price"]), "chg_pct": _r(v["change_pct"])} for k, v in indices.items()},
                   "hs300_trend": hs300_trend,
                   "breadth": _breadth([quotes[c] for c in universe if c in quotes]),
                   "industry_moves": _industry_moves(rows)},
        "swap_required": len(holdings) >= settings.max_positions and any(h["sellable"] for h in holdings),
        "candidates": [], "screen": {},   # 由 engine 执行模型的筛选条件后填入
        "recent": recent, "exit_events": exit_events, "feedback": feedback, "playbook": playbook, "reflection": reflection,
        "limits": {"max_weight": settings.max_weight, "max_exposure": settings.max_exposure, "max_industry": settings.max_industry,
                   "max_positions": settings.max_positions, "min_amount_yi": settings.min_amount / 1e8,
                   "min_order_value": settings.min_order_value, "max_buys_per_day": settings.max_buys_per_day,
                   "max_turnover": settings.max_turnover, "daily_loss_halt": settings.daily_loss_halt,
                   "drawdown_cut": settings.drawdown_cut, "drawdown_exposure": settings.drawdown_exposure, **fees},
    }
    return Observation(data, quotes, hist, industries, rows)


def _row(r: dict) -> str:
    def v(key, unit=""):
        return "-" if r.get(key) is None else f"{r[key]}{unit}"
    return (f"{r['code']} {r['name']} | {r.get('src', '')} | 价{v('price')} 日{v('chg_pct', '%')} 5日{v('ret5', '%')} 20日{v('ret20', '%')} "
            f"波动{v('vol20', '%')} 60分位{v('pos60')} MA20偏{v('ma20_bias', '%')} ATR{v('atr_pct', '%')} "
            f"额{v('amount_yi')}亿/20日均{v('avg_amount20_yi')}亿 量比{v('vol_ratio')} 换手{v('turnover', '%')} 流通市值{v('float_mv_yi')}亿 "
            f"PE{v('pe')} PB{v('pb')} ROE{v('roe', '%')} 净利同比{v('np_yoy', '%')} {r.get('limit') or ''} "
            f"行业:{r.get('industry') or '未知'}")


def render(data: dict) -> str:
    a, m, lim = data["account"], data["market"], data["limits"]
    lines = [f"【时间】{data['time']} {data['weekday']} 时段:{data['session']} 触发:{data['trigger']}"]
    lines.append(f"""【规则与护栏】A股纸面账户。T+1：当日买入的股票当日不可卖；涨停价不能买、跌停价不能卖；买卖按100股整手（卖出可清零股）；
成交价=系统行情价±滑点{lim['slippage_rate']:.2%}；佣金{lim['commission_rate']:.2%}(最低{lim['min_commission']:.0f}元)，卖出另收印花税{lim['stamp_tax_rate']:.2%}。
只能交易沪深主板与创业板普通股；可以买ST/*ST（主板涨跌幅限制同为10%，*ST有退市风险），不能买名称带“退”的退市整理股；可对已持仓标的加仓：target_weight 是加仓后该标的占总资产的目标比例（系统只补差额），加仓部分当日同样T+1锁定，原有部分不受影响。
护栏(超限会被拒绝或裁剪，并在下轮告知原因)：单票≤{lim['max_weight']:.0%}总资产；总仓位≤{lim['max_exposure']:.0%}；单行业≤{lim['max_industry']:.0%}；
持仓≤{lim['max_positions']}只；20日均成交额≥{lim['min_amount_yi']:.1f}亿；单笔≥{lim['min_order_value']:.0f}元；每日新开仓≤{lim['max_buys_per_day']}次；
当日买入额≤{lim['max_turnover']:.0%}总资产；当日亏损≥{lim['daily_loss_halt']:.0%}禁止新买(可卖出)；距峰值回撤≥{lim['drawdown_cut']:.0%}后总仓位上限降为{lim['drawdown_exposure']:.0%}。""")
    lines.append(f"""【账户】总资产{a['total_assets']:,.0f} 现金{a['cash']:,.0f} 持仓市值{a['market_value']:,.0f} 仓位{a['exposure']:.1%}
今日{a['today_pnl_pct']:+.2f}% | 自起始({a['initial_cash']:,.0f})累计{a['since_start_pct']:+.2f}% | 同期沪深300 {('%+.2f%%' % a['hs300_since_start_pct']) if a['hs300_since_start_pct'] is not None else '未知'} | 超额{('%+.2f%%' % a['excess_vs_hs300_pct']) if a['excess_vs_hs300_pct'] is not None else '未知'} | 距峰值回撤{a['drawdown_from_peak_pct']:.2f}%
账户日波动估算{('%.2f%%' % a['est_vol_pct']) if a['est_vol_pct'] is not None else '未知(有持仓缺历史)'}（按当前持仓权重合并近20日实际走势；参考区间1.5%～2%）
今日已开仓{a['buys_today']}次，买入额占比{a['buy_turnover_today_pct']:.1f}%；剩余可开仓{max(0, lim['max_buys_per_day'] - a['buys_today'])}次，剩余买入额度{max(0.0, lim['max_turnover'] * 100 - a['buy_turnover_today_pct']):.1f}%。
本轮之后今日还有{a['slots_left']}个定时决策时段共用这些额度；当日买入当日不能卖，不必急于用完。""")
    lines.append("【持仓】" + ("空仓" if not data["holdings"] else ""))
    for h in data["holdings"]:
        plan = h["plan"] or {}
        plan_txt = (f"你的计划: 止损{plan.get('stop_loss')} 止盈{plan.get('take_profit')} 周期{plan.get('horizon_days')}日 "
                    f"理由[{plan.get('thesis') or ''}] 失效[{plan.get('invalidation') or ''}]") if plan else "你尚未为它设退出计划"
        meta_parts = []
        tech = [f"{lbl}{h[k]}{u}" for lbl, k, u in (
            ("5日", "ret5", "%"), ("20日", "ret20", "%"), ("波动", "vol20", "%"),
            ("60日分位", "pos60", ""), ("MA20偏离", "ma20_bias", "%"), ("ATR", "atr_pct", "%")) if h.get(k) is not None]
        if tech:
            meta_parts.append(" ".join(tech))
        fund = [f"{lbl}{h[k]}{u}" for lbl, k, u in (
            ("PE", "pe", ""), ("PB", "pb", ""), ("ROE", "roe", "%"), ("净利同比", "np_yoy", "%")) if h.get(k) is not None]
        if fund:
            meta_parts.append(" ".join(fund))
        extra_line = ("\n    " + " | ".join(meta_parts)) if meta_parts else ""
        lines.append(f"{h['code']} {h['name']} {h['shares']}股(可卖{h['sellable']}，{h['t1']}) 成本{h['cost']} 现价{h['price']} "
                     f"浮盈{h['unrealized_pct']:+.2f}% 占比{h['weight_pct']}% 持有{h['hold_days']}日 今日{h['chg_pct']}% 高{h['high']}/低{h['low']} "
                     f"{h['limit']} 行业:{h['industry'] or '未知'}{extra_line}\n    {plan_txt}")
    if data["swap_required"]:
        cost = 2 * (lim["commission_rate"] + lim["slippage_rate"]) + lim["stamp_tax_rate"]
        lines.append(f"【满仓比较】持仓已满{lim['max_positions']}只。本轮决策必须从可卖的持仓里挑出最弱的一只，和你看到的最强新候选比一次，结论写进 swap_check；"
                     f"换一次来回成本约{cost:.2%}，优势明显大于成本才换，要换就同时给出 sell 和 buy。")
    idx = "，".join(f"{({'hs300': '沪深300', 'sse': '上证', 'chinext': '创业板指'}[k])} {v['price']}({v['chg_pct']:+.2f}%)" for k, v in m["indices"].items())
    tr = m.get("hs300_trend") or {}
    trend_parts = [f"{lbl}{tr[k]:+.2f}%" for lbl, k in (("5日", "ret5"), ("20日", "ret20"), ("MA20偏离", "ma20_bias")) if tr.get(k) is not None]
    trend_line = (f"\n沪深300中期趋势(截至{tr.get('last_date') or '昨收'}): " + " ".join(trend_parts)) if trend_parts else ""
    b = m["breadth"]
    lines.append(f"【大盘】{idx or '指数缺失'}{trend_line}\n广度(样本{b['sample']}只): 上涨{b['up']} 下跌{b['down']} 平{b['flat']} 涨停{b['limit_up']} 跌停{b['limit_down']}（{b['note']}）")
    if m["industry_moves"]:
        def moves(items):
            return "，".join(f"{i['industry']}{i['chg_pct']:+.2f}%({i['count']}只)" for i in items)
        if data["screen"]:
            lines.append(f"行业平均涨跌 领涨: {moves(m['industry_moves'][:INDUSTRY_SHOW])}\n领跌: {moves(m['industry_moves'][::-1][:INDUSTRY_SHOW])}")
        else:        # 筛选步骤：列出全部行业，行业关键词要能对上
            lines.append(f"行业列表与平均涨跌: {moves(m['industry_moves'])}")
    sc = data["screen"]
    if sc:
        lines.append(f"【候选清单】{'你的筛选没有可用结果，以下为系统的中性默认筛选' if sc['fallback'] else '由你自己的筛选条件产生'}，范围为全部{sc['universe']}只可买股票；"
                     "不是任务，也可以买清单之外的合规标的。5日/20日涨幅与波动截至昨收。\n命中数: "
                     + "；".join(f"{s['name']} {s['matched']}只" for s in sc["screens"])
                     + (f"；点名但已持有/查不到/不可买: {','.join(sc['missing_codes'])}" if sc["missing_codes"] else "")
                     + (f"；被丢弃的筛选: {'；'.join(sc['dropped'])}" if sc.get("dropped") else ""))
        lines.extend([_row(c) for c in data["candidates"]] or ["（无）"])
    if data["recent"]:
        lines.append("【你最近的决策与结果】")
        lines.extend(f"{d['ts']} [{d['trigger']}] {d['market_view']} → " + ("；".join(d["outcomes"]) or "无交易") for d in data["recent"])
    if data["exit_events"]:
        lines.append("【上次决策以来系统按你的退出计划自动执行的卖出】")
        lines.extend(f"{e.get('code')} {e.get('kind')} 触发价{e.get('trigger_price')} 成交{e.get('price')} 盈亏{(e.get('pnl_pct') or 0) * 100:+.1f}%" for e in data["exit_events"])
    if data["feedback"]:
        lines.append("【上一轮护栏反馈】")
        lines.extend(f"{f['side']} {f['code']} {({'rejected': '被拒绝', 'failed': '未成交'}).get(f['status'], '被裁剪(其余部分已执行)')}: {f['reason']}" for f in data["feedback"])
    if data["playbook"]:
        lines.append("【你自己总结的经验手册（仅供参考，须结合当前行情独立判断，随时可被证伪）】")
        lines.extend((f"- #{p['id']} " if p.get("id") is not None else "- ") + f"{p['text']}（证伪条件: {p['falsification'] or '无'}）"
                     for p in data["playbook"])
    if data.get("reflection"):
        lines.append(f"【你最近一次收盘复盘（{data['reflection']['date']}，仅供参考）】{data['reflection']['summary']}")
    return "\n".join(lines)
