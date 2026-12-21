"""观察构建：模型看到的一切事实都由系统计算，模型从不提供数据。

build() 产出可 JSON 化的 data（写入决策日志、供 Phase 2 复盘回放）；render() 把它渲染成提示词。
不向模型提供任何新闻原文：新闻只以本地 Laya 评分的利好/中性/利空计数出现，外部自由文本（标题、帖子）一概不进提示词。
"""
import hashlib
import json
from dataclasses import dataclass
from typing import Dict, List

from agent.guardrails import is_st
from agent.settings import AgentSettings

LIMIT_EPS = 0.005
MOVERS_UP, MOVERS_DOWN = 8, 4
WEEKDAYS = "一二三四五六日"


@dataclass
class Observation:
    data: dict
    quotes: Dict[str, dict]
    hist: Dict[str, dict]
    industries: Dict[str, str]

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
            "note": "样本=近20日成交额最大的主板+创业板股票，非全市场"}


def build(settings: AgentSettings, market, account, store, *, now, trigger: str, session: str,
          fees: dict, persist: bool = True) -> Observation:
    today = now.strftime("%Y-%m-%d")
    holdings_codes = list(account.positions)
    pool, pool_meta = market.pool_candidates(today)
    universe = market.liquid_universe()
    quotes = market.quotes(list(dict.fromkeys(holdings_codes + [c["code"] for c in pool] + universe)), now=now)
    indices = market.index_quotes(now=now)

    prices = {c: quotes[c]["price"] for c in holdings_codes if c in quotes}
    equity = account.total_assets(prices)
    mv = account.market_value(prices)

    # 候选菜单：风格池（按因子分）+ 流动性股票池里的涨跌幅榜；持仓单独成段，不占候选名额但计入总上限
    held = set(holdings_codes)
    slots = max(0, settings.candidate_cap - len(held))
    movers_pool = [quotes[c] for c in universe if c in quotes and c not in held and not is_st(quotes[c]["name"])]
    pool_items = [c for c in pool if c["code"] in quotes and c["code"] not in held]
    movers_pool_codes = {c["code"] for c in pool_items}
    movers = sorted((q for q in movers_pool if q["code"] not in movers_pool_codes and q.get("change_pct") is not None),
                    key=lambda q: -q["change_pct"])
    gainers = movers[:MOVERS_UP]
    movers_pick = gainers + [q for q in reversed(movers) if q not in gainers][:MOVERS_DOWN]
    pool_pick = pool_items[:max(0, slots - len(movers_pick))]          # 为涨跌幅榜预留名额，其余给风格池
    movers_pick = movers_pick[:max(0, slots - len(pool_pick))]

    cand_codes = [c["code"] for c in pool_pick] + [q["code"] for q in movers_pick]
    all_codes = holdings_codes + cand_codes
    hist = market.history(all_codes)
    industries = market.industries(all_codes)
    sentiment = market.sentiment(all_codes)
    per_stock_sent = sentiment.get("per_stock") or {}

    def feature_row(code: str, src: str) -> dict:
        q, h = quotes.get(code, {}), hist.get(code, {})
        sent = per_stock_sent.get(code)
        return {
            "code": code, "name": q.get("name"), "src": src, "price": _r(q.get("price")), "chg_pct": _r(q.get("change_pct")),
            "ret5": _r(h.get("ret5")), "ret20": _r(h.get("ret20")), "vol20": _r(h.get("vol20")),
            "amount_yi": _r((q.get("amount") or 0) / 1e8), "avg_amount20_yi": _r((h["avg_amount20"] or 0) / 1e8) if h.get("avg_amount20") else None,
            "limit": limit_state(q), "industry": industries.get(code, ""),
            "news": f"利好{sent['positive']}/中性{sent['neutral']}/利空{sent['negative']}" if sent else "",
        }

    cands = []
    for c in pool_pick:
        styles = ",".join(f"{s}#{c['pool_ranks'].get(s)}" for s in c.get("styles", []))
        row = feature_row(c["code"], f"风格池[{styles}] 因子分{_r(c.get('factor_score'), 0)}")
        cands.append(row)
    for q in movers_pick:
        cands.append(feature_row(q["code"], "涨跌幅榜"))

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
    }

    plans = store.plans()
    holdings = []
    for code in holdings_codes:
        pos, q = account.positions[code], quotes.get(code, {})
        price = q.get("price") or pos.get("current_price") or pos["buy_price"]
        sellable = account.get_sellable_shares(code, trade_date=today)
        plan = plans.get(code) or {}
        holdings.append({
            "code": code, "name": pos.get("name"), "shares": pos["shares"], "sellable": sellable,
            "t1": "可卖" if sellable else "今日买入，T+1锁定", "cost": _r(pos["buy_price"]), "price": _r(price),
            "unrealized_pct": _r((price / pos["buy_price"] - 1) * 100), "weight_pct": _r(price * pos["shares"] / equity * 100 if equity else 0),
            "hold_days": market.hold_days(pos.get("buy_date", today), today), "chg_pct": _r(q.get("change_pct")),
            "high": _r(q.get("high")), "low": _r(q.get("low")), "limit": limit_state(q), "industry": industries.get(code, ""),
            "plan": {k: plan.get(k) for k in ("stop_loss", "take_profit", "thesis", "invalidation", "horizon_days", "confidence")} if plan else None,
        })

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
    playbook = [{"text": p["text"], "falsification": p["falsification"]} for p in store.active_playbook(now.isoformat())]
    refl = store.last_reflection(today)
    reflection = {"date": refl["trade_date"], "summary": (refl["summary"] or "")[:300]} if refl and refl["summary"] else None

    data = {
        "time": now.strftime("%Y-%m-%d %H:%M"), "weekday": "周" + WEEKDAYS[now.weekday()], "session": session, "trigger": trigger,
        "account": account_block, "holdings": holdings,
        "market": {"indices": {k: {"price": _r(v["price"]), "chg_pct": _r(v["change_pct"])} for k, v in indices.items()},
                   "breadth": _breadth([quotes[c] for c in universe if c in quotes]),
                   "news_market": sentiment.get("market") or {}, "news_date": sentiment.get("date")},
        "candidates": cands, "pool_meta": {"fresh": bool(pool_meta.get("fresh")), "pool_date": pool_meta.get("pool_date"),
                                           "error": pool_meta.get("refresh_error", "")},
        "recent": recent, "exit_events": exit_events, "feedback": feedback, "playbook": playbook, "reflection": reflection,
        "limits": {"max_weight": settings.max_weight, "max_exposure": settings.max_exposure, "max_industry": settings.max_industry,
                   "max_positions": settings.max_positions, "min_amount_yi": settings.min_amount / 1e8,
                   "min_order_value": settings.min_order_value, "max_buys_per_day": settings.max_buys_per_day,
                   "max_turnover": settings.max_turnover, "daily_loss_halt": settings.daily_loss_halt,
                   "drawdown_pause": settings.drawdown_pause, **fees},
    }
    return Observation(data, quotes, hist, industries)


def _row(r: dict) -> str:
    def v(key, unit=""):
        return "-" if r.get(key) is None else f"{r[key]}{unit}"
    return (f"{r['code']} {r['name']} | {r.get('src', '')} | 价{v('price')} 日{v('chg_pct', '%')} 5日{v('ret5', '%')} 20日{v('ret20', '%')} "
            f"波动{v('vol20', '%')} 额{v('amount_yi')}亿/20日均{v('avg_amount20_yi')}亿 {r.get('limit') or ''} "
            f"行业:{r.get('industry') or '未知'} 新闻{r.get('news') or '无'}")


def render(data: dict) -> str:
    a, m, lim = data["account"], data["market"], data["limits"]
    lines = [f"【时间】{data['time']} {data['weekday']} 时段:{data['session']} 触发:{data['trigger']}"]
    lines.append(f"""【规则与护栏】A股纸面账户。T+1：当日买入的股票当日不可卖；涨停价不能买、跌停价不能卖；买卖按100股整手（卖出可清零股）；
成交价=系统行情价±滑点{lim['slippage_rate']:.2%}；佣金{lim['commission_rate']:.2%}(最低{lim['min_commission']:.0f}元)，卖出另收印花税{lim['stamp_tax_rate']:.2%}。
只能交易沪深主板与创业板普通股，不能买ST；可对已持仓标的加仓：target_weight 是加仓后该标的占总资产的目标比例（系统只补差额），加仓部分当日同样T+1锁定，原有部分不受影响。
护栏(超限会被拒绝或裁剪，并在下轮告知原因)：单票≤{lim['max_weight']:.0%}总资产；总仓位≤{lim['max_exposure']:.0%}；单行业≤{lim['max_industry']:.0%}；
持仓≤{lim['max_positions']}只；20日均成交额≥{lim['min_amount_yi']:.1f}亿；单笔≥{lim['min_order_value']:.0f}元；每日新开仓≤{lim['max_buys_per_day']}次；
当日买入额≤{lim['max_turnover']:.0%}总资产；当日亏损≥{lim['daily_loss_halt']:.0%}禁止新买；距峰值回撤≥{lim['drawdown_pause']:.0%}暂停新买(均可卖出)。""")
    lines.append(f"""【账户】总资产{a['total_assets']:,.0f} 现金{a['cash']:,.0f} 持仓市值{a['market_value']:,.0f} 仓位{a['exposure']:.1%}
今日{a['today_pnl_pct']:+.2f}% | 自起始({a['initial_cash']:,.0f})累计{a['since_start_pct']:+.2f}% | 同期沪深300 {('%+.2f%%' % a['hs300_since_start_pct']) if a['hs300_since_start_pct'] is not None else '未知'} | 超额{('%+.2f%%' % a['excess_vs_hs300_pct']) if a['excess_vs_hs300_pct'] is not None else '未知'} | 距峰值回撤{a['drawdown_from_peak_pct']:.2f}%
今日已开仓{a['buys_today']}次，买入额占比{a['buy_turnover_today_pct']:.1f}%""")
    lines.append("【持仓】" + ("空仓" if not data["holdings"] else ""))
    for h in data["holdings"]:
        plan = h["plan"] or {}
        plan_txt = (f"你的计划: 止损{plan.get('stop_loss')} 止盈{plan.get('take_profit')} 周期{plan.get('horizon_days')}日 "
                    f"理由[{plan.get('thesis') or ''}] 失效[{plan.get('invalidation') or ''}]") if plan else "你尚未为它设退出计划"
        lines.append(f"{h['code']} {h['name']} {h['shares']}股(可卖{h['sellable']}，{h['t1']}) 成本{h['cost']} 现价{h['price']} "
                     f"浮盈{h['unrealized_pct']:+.2f}% 占比{h['weight_pct']}% 持有{h['hold_days']}日 今日{h['chg_pct']}% 高{h['high']}/低{h['low']} "
                     f"{h['limit']} 行业:{h['industry'] or '未知'}\n    {plan_txt}")
    idx = "，".join(f"{({'hs300': '沪深300', 'sse': '上证', 'chinext': '创业板指'}[k])} {v['price']}({v['chg_pct']:+.2f}%)" for k, v in m["indices"].items())
    b = m["breadth"]
    nm = m["news_market"]
    lines.append(f"【大盘】{idx or '指数缺失'}\n广度(样本{b['sample']}只): 上涨{b['up']} 下跌{b['down']} 平{b['flat']} 涨停{b['limit_up']} 跌停{b['limit_down']}（{b['note']}）"
                 + (f"\n财经头条情绪({m['news_date']}): 利好{nm.get('positive', 0)} 中性{nm.get('neutral', 0)} 利空{nm.get('negative', 0)}" if nm else ""))
    pm = data["pool_meta"]
    lines.append(f"【候选清单】仅为参考菜单，不是任务。数据均为系统计算；5日/20日涨幅与波动截至昨收。风格池日期{pm['pool_date']}"
                 + ("" if pm["fresh"] else f"（风格池不可用: {pm['error']}）"))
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
        lines.extend(f"- {p['text']}（证伪条件: {p['falsification'] or '无'}）" for p in data["playbook"])
    if data.get("reflection"):
        lines.append(f"【你最近一次收盘复盘（{data['reflection']['date']}，仅供参考）】{data['reflection']['summary']}")
    return "\n".join(lines)
