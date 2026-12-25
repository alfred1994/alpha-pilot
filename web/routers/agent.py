"""AI 交易员的公开只读接口：运行状态、账户与持仓、每日决策、经验手册。"""
import json
import logging
import os
import re
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from agent import monitor, outcomes
from agent.market import MarketData
from agent.runner import is_paused
from agent.settings import AgentSettings
from agent.store import AgentStore
from execution.paper_account import PaperAccount
from web.api_errors import unavailable
from web.public_safety import sanitize_public_text as clean
from web.snapshot_cache import cache

logger = logging.getLogger("web.agent")
router = APIRouter()


def _open():
    settings = AgentSettings.from_env()
    return settings, AgentStore(settings.db_path, settings.agent_id, readonly=True)


def _serve(key, build):
    try:
        return cache.get(key, build)
    except Exception:  # noqa: BLE001 - 公网只给统一提示，细节留在服务端日志
        logger.exception("看板数据构建失败: %s", key[0])
        return unavailable()


def _loads(value) -> dict:
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _status() -> dict:
    settings = AgentSettings.from_env()
    items = [{**i, "detail": clean(i["detail"], 160)} for i in monitor.check(settings)]
    usage = []
    if os.path.exists(settings.db_path):
        usage = monitor.token_usage(AgentStore(settings.db_path, settings.agent_id, readonly=True))
    return {"success": True, "mode": "paper", "model": settings.model, "enabled": settings.enabled, "paused": is_paused(settings),
            "ok": all(i["ok"] for i in items), "items": items, "token_usage": usage}


def _overview() -> dict:
    settings, store = _open()
    account = PaperAccount(os.path.join(settings.state_dir, "paper_account.json"), settings.db_path, read_only=True)
    market = MarketData(allow_stale=True)       # 盘后也要能显示最后成交价；价格时间随持仓一起给出
    quotes, plans = market.quotes(list(account.positions)), store.plans()
    industries = market.industries(list(account.positions))
    prices = {c: q["price"] for c, q in quotes.items()}
    equity, today = account.total_assets(prices), monitor._clock().strftime("%Y-%m-%d")
    snapshots = store._all("SELECT date, total_assets, hs300_close FROM agent_snapshots WHERE agent_id=? ORDER BY date", (store.agent_id,))
    base = store.get_meta("hs300_start") or next((s["hs300_close"] for s in snapshots if s["hs300_close"]), None)
    hs300 = (market.index_quotes().get("hs300") or {}).get("price")
    prev = next((s for s in reversed(snapshots) if s["date"] < today), None)
    peak = max([account.initial_capital, equity] + [s["total_assets"] for s in snapshots])
    holdings = []
    for code, pos in account.positions.items():
        q, plan = quotes.get(code) or {}, plans.get(code) or {}
        price = q.get("price") or pos.get("current_price") or pos["buy_price"]
        holdings.append({
            "code": code, "name": pos.get("name") or code, "shares": pos["shares"], "cost": pos["buy_price"], "price": price,
            "price_time": q.get("timestamp"), "change_pct": q.get("change_pct"), "pnl": (price - pos["buy_price"]) * pos["shares"],
            "pnl_pct": (price / pos["buy_price"] - 1) * 100, "weight_pct": price * pos["shares"] / equity * 100 if equity else 0,
            "hold_days": market.hold_days(pos.get("buy_date") or today, today), "industry": industries.get(code, ""),
            "stop_loss": plan.get("stop_loss"), "take_profit": plan.get("take_profit"), "horizon_days": plan.get("horizon_days"),
            "thesis": clean(plan.get("thesis"), 240), "invalidation": clean(plan.get("invalidation"), 160)})
    sells = store._all("SELECT pnl_pct FROM agent_orders WHERE agent_id=? AND side='sell' AND status='filled' AND pnl_pct IS NOT NULL", (store.agent_id,))
    since_start, index_pct = (equity / account.initial_capital - 1) * 100, (hs300 / base - 1) * 100 if hs300 and base else None
    return {
        "success": True,
        "account": {
            "initial_capital": account.initial_capital, "total_assets": equity, "cash": account.cash,
            "exposure_pct": account.market_value(prices) / equity * 100 if equity else 0, "since_start_pct": since_start,
            "today_pct": (equity / (prev["total_assets"] if prev else account.initial_capital) - 1) * 100,
            "hs300_pct": index_pct, "excess_pct": since_start - index_pct if index_pct is not None else None,
            "drawdown_pct": (1 - equity / peak) * 100, "closed_trades": len(sells),
            "win_rate": sum(s["pnl_pct"] > 0 for s in sells) / len(sells) if sells else None},
        "curve": [{"date": s["date"], "agent_pct": (s["total_assets"] / account.initial_capital - 1) * 100,
                   "hs300_pct": (s["hs300_close"] / base - 1) * 100 if s["hs300_close"] and base else None} for s in snapshots],
        "holdings": sorted(holdings, key=lambda h: -h["weight_pct"]),
        "limits": {k: getattr(settings, k) for k in ("max_weight", "max_positions", "max_industry", "daily_loss_halt", "drawdown_cut", "drawdown_exposure")},
    }


def _order_view(o: dict) -> dict:
    kind = o["decision_id"].rsplit(":", 1)[-1] if o["decision_id"].startswith("exit:") else None
    return {"time": o["ts"][11:16], "code": o["code"], "name": o["name"] or o["code"], "side": o["side"], "status": o["status"],
            "shares": o["shares"], "price": o["price"], "amount": o["amount"], "pnl_pct": (o["pnl_pct"] or 0) * 100 if o["side"] == "sell" else None,
            "reason": clean(o["reason"], 240), "exit_kind": kind}


def _day(day: Optional[str]) -> dict:
    _, store = _open()
    dates = [r["d"] for r in store._all(
        "SELECT DISTINCT trade_date AS d FROM agent_decisions WHERE agent_id=? AND dry_run=0 ORDER BY d DESC LIMIT 60", (store.agent_id,))]
    day = day or (dates[0] if dates else None)
    if day is None:
        return {"success": True, "date": None, "dates": [], "decisions": [], "exits": [], "reflection": None}
    names = {r["code"]: r["name"] for r in store._all("SELECT code, name FROM agent_orders WHERE agent_id=? AND name IS NOT NULL", (store.agent_id,))}
    decisions = []
    for d in store._all(
            "SELECT id, ts, trigger, status, parsed, error, latency_ms, prompt_tokens, completion_tokens, "
            "json_extract(obs_snapshot, '$.screen.screens') AS screens, json_extract(obs_snapshot, '$.candidates') AS candidates "
            "FROM agent_decisions WHERE agent_id=? AND trade_date=? AND dry_run=0 ORDER BY ts DESC", (store.agent_id, day)):
        parsed = _loads(d["parsed"])
        names.update({c["code"]: c["name"] for c in json.loads(d["candidates"] or "[]") if c.get("name")})
        swap = parsed.get("swap_check")
        decisions.append({
            "time": d["ts"][11:16], "trigger": "定时" if d["trigger"] == "scheduled" else clean(d["trigger"].replace("event:", "事件 "), 60),
            "status": d["status"], "market_view": clean(parsed.get("market_view"), 400), "plan": clean(parsed.get("plan"), 400),
            "error": clean(d["error"], 160), "latency_seconds": round((d["latency_ms"] or 0) / 1000, 1),
            "tokens": (d["prompt_tokens"] or 0) + (d["completion_tokens"] or 0),
            "swap_check": swap and {"weakest": names.get(swap["weakest"], clean(swap["weakest"], 12)), "challenger": names.get(swap["challenger"], clean(swap["challenger"], 12)),
                                    "swap": swap["swap"], "reason": clean(swap["reason"], 160)},
            "screens": [{"name": clean(s.get("name"), 40), "matched": s.get("matched")} for s in json.loads(d["screens"] or "[]")],
            "actions": [{"code": a["code"], "name": names.get(a["code"], a["code"]), "action": a["action"], "target_weight": a.get("target_weight"),
                         "setup": clean(a.get("setup"), 40), "thesis": clean(a.get("thesis"), 240)} for a in parsed.get("actions") or []],
            "orders": [_order_view(o) for o in store.orders_of(d["id"])]})
    refl = store.reflection(day)
    return {"success": True, "date": day, "dates": dates, "decisions": decisions,
            "exits": [_order_view(o) for o in store.orders_on(day) if o["decision_id"].startswith("exit:")],
            "reflection": clean(refl["summary"], 1000) if refl and refl["status"] == "done" else None}


def _playbook() -> dict:
    _, store = _open()
    by_lesson, by_setup = outcomes.scorecards(store)
    lessons = store._all("SELECT id, created, text, evidence, falsification, expires, status, verified FROM agent_playbook WHERE agent_id=? "
                         "ORDER BY status='active' DESC, verified DESC, id DESC LIMIT 40", (store.agent_id,))
    return {"success": True,
            "lessons": [{**l, "verified": bool(l["verified"]), **{k: clean(l[k], 320) for k in ("text", "evidence", "falsification")},
                         "stats": by_lesson.get(l["id"])} for l in lessons],
            "setups": sorted(({"setup": clean(k, 40), **v} for k, v in by_setup.items()), key=lambda s: -s["n"])}


@router.get("/status")
def status():
    return _serve(("status",), _status)


@router.get("/agent/overview")
def overview():
    return _serve(("overview",), _overview)


@router.get("/agent/day")
def day(date: Optional[str] = Query(None)):
    if date is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise HTTPException(422, "date 必须是 YYYY-MM-DD")
    return _serve(("day", date), lambda: _day(date))


@router.get("/agent/playbook")
def playbook():
    return _serve(("playbook",), _playbook)
