"""长驻循环：定时决策 + 事件触发 + 每分钟退出计划检查 + 收盘快照。可随时重启。

只在 A 股交易日的连续竞价时段干活（9:30-11:30、13:00-15:00，午休与盘外空转）。
decision_id 对定时时段是确定的（agent:日期:slot-HHMM），重启后同一时段不会重复决策。
"""
import logging
import os
import signal
import time
from datetime import datetime, time as dtime, timedelta
from typing import Callable, Optional

from agent import reflect
from agent.engine import AgentEngine, assert_paper_mode
from agent.lock import InstanceLock
from agent.settings import AgentSettings
from scheduler.control import is_auto_paused

logger = logging.getLogger("agent.runner")
SESSIONS = ((dtime(9, 30), dtime(11, 30)), (dtime(13, 0), dtime(15, 0)))
CLOSE_SNAPSHOT_AFTER = dtime(15, 5)
REFLECT_AFTER = dtime(15, 30)


def _clock() -> datetime:
    from scheduler.market_calendar import _now_bj
    return _now_bj()


def _is_trading_day(now: datetime) -> bool:
    from scheduler.market_calendar import is_trading_day
    return is_trading_day(now.strftime("%Y%m%d"))


def in_session(now: datetime) -> bool:
    return _is_trading_day(now) and any(a <= now.time() < b for a, b in SESSIONS)


def _hhmm(value: str) -> dtime:
    hour, minute = value.split(":")
    return dtime(int(hour), int(minute))


def slot_id(settings: AgentSettings, now: datetime, slot: str) -> str:
    return f"{settings.agent_id}:{now:%Y%m%d}:slot-{slot.replace(':', '')}"


def due_slot(now: datetime, settings: AgentSettings, store) -> Optional[str]:
    """最近一个已到点、仍在宽限期内且尚未决策过的定时时段 id；没有则 None。"""
    for slot in sorted(settings.schedule, reverse=True):
        start = datetime.combine(now.date(), _hhmm(slot))
        if start <= now < start + timedelta(minutes=settings.slot_grace_minutes):
            sid = slot_id(settings, now, slot)
            return None if store.get_decision(sid) else sid
    return None


def debounced(now: datetime, settings: AgentSettings, store) -> bool:
    last = store.last_decision_ts()
    return bool(last) and now - datetime.fromisoformat(last) < timedelta(minutes=settings.debounce_minutes)


def detect_trigger(now: datetime, settings: AgentSettings, ref: dict, quotes: dict, indices: dict, holdings) -> Optional[str]:
    """事件触发：沪深300相对上次决策涨跌≥阈值；持仓涨跌≥阈值；持仓新触及涨停/跌停。ref 缺失时不触发。"""
    from agent.observation import limit_state
    if not ref or now.time() < _hhmm(min(settings.schedule)):
        return None
    hs, ref_hs = (indices.get("hs300") or {}).get("price"), ref.get("hs300")
    if hs and ref_hs and abs(hs / ref_hs - 1) * 100 >= settings.trigger_index_pct:
        return f"event:hs300_move{(hs / ref_hs - 1) * 100:+.2f}%"
    for code in holdings:
        q = quotes.get(code)
        if not q or not q.get("quote_ok"):
            continue
        state = limit_state(q)
        if state and state != (ref.get("limit") or {}).get(code, ""):
            return f"event:{code}_{'limit_up' if state == '涨停' else 'limit_down'}"
        base = (ref.get("prices") or {}).get(code)
        if base and abs(q["price"] / base - 1) * 100 >= settings.trigger_holding_pct:
            return f"event:{code}_move{(q['price'] / base - 1) * 100:+.2f}%"
    return None


def save_trigger_ref(engine: AgentEngine, now: datetime):
    from agent.observation import limit_state
    quotes = engine.market.quotes(list(engine.account.positions))
    hs = (engine.market.index_quotes().get("hs300") or {}).get("price")
    engine.store.set_meta("trigger_ref", {"hs300": hs, "prices": {c: q["price"] for c, q in quotes.items()},
                                          "limit": {c: limit_state(q) for c, q in quotes.items()}})


def tick(engine: AgentEngine, now: datetime) -> dict:
    """一次盘中巡检：先机械执行退出计划，再判断是否需要决策（定时或事件，10 分钟防抖）。"""
    s, store = engine.settings, engine.store
    holdings = list(engine.account.positions)
    quotes = engine.market.quotes(holdings) if holdings else {}
    out = {"exits": engine.check_exit_plans(now, quotes), "decision": None}
    if debounced(now, s, store):
        return out
    sid = due_slot(now, s, store)
    trigger = "scheduled" if sid else None
    ref = store.get_meta("trigger_ref")
    if trigger is None and ref:
        trigger = detect_trigger(now, s, ref, quotes, engine.market.index_quotes(), list(engine.account.positions))
    if trigger:
        result = engine.run_round(trigger, now, decision_id=sid, session="盘中")
        if result["status"] != "skipped":
            save_trigger_ref(engine, now)
        out["decision"] = {k: result.get(k) for k in ("decision_id", "status", "error")}
    return out


def after_close(engine: AgentEngine, now: datetime):
    if not _is_trading_day(now):
        return
    today = now.strftime("%Y-%m-%d")
    if now.time() >= CLOSE_SNAPSHOT_AFTER and not engine.store.has_snapshot(today):
        logger.info("收盘快照: %s", engine.close_snapshot(now))
    if now.time() >= REFLECT_AFTER and reflect.due(engine, now):
        out = reflect.run_reflection(engine, today, now)
        logger.info("每日复盘 %s: %s", today, out["status"])


def control_file(settings: AgentSettings) -> str:
    return os.path.join(settings.state_dir, "auto_control.json")


def is_paused(settings: AgentSettings) -> bool:
    return is_auto_paused(control_file(settings))


def run_loop(settings: AgentSettings, *, engine: AgentEngine = None, clock: Callable = _clock,
             sleep: Callable = time.sleep, max_loops: int = None) -> dict:
    if not settings.enabled:
        logger.warning("AGENT_ENABLED 未开启，AI 交易员不启动（设置 AGENT_ENABLED=1 后重启服务）")
        return {"status": "disabled"}
    assert_paper_mode()
    lock = InstanceLock(os.path.join(settings.state_dir, "agent.lock"), stale_after=600).acquire()
    try:
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(SystemExit(0)))  # systemd stop 时走 finally 释放锁
    except ValueError:  # 非主线程（测试）无法注册信号
        pass
    loops = 0
    try:
        engine = engine or AgentEngine(settings)
        logger.info("AI 交易员启动 agent=%s model=%s 对账=%s", settings.agent_id, settings.model, engine.reconcile(clock()))
        while max_loops is None or loops < max_loops:
            loops += 1
            now = clock()
            lock.heartbeat()
            try:
                if in_session(now):
                    if not is_paused(settings):   # 暂停期间不巡检也不调用模型，收盘快照与复盘照常
                        tick(engine, now)
                else:
                    after_close(engine, now)
            except Exception:  # noqa: BLE001 - 巡检异常只记录，下一轮继续
                logger.exception("AI 交易员巡检异常")
            sleep(settings.exit_check_seconds if in_session(now) else 30)
    finally:
        lock.release()
    return {"status": "stopped", "loops": loops}


def run_once(settings: AgentSettings, *, dry_run: bool = False, clock: Callable = _clock, engine_factory=AgentEngine) -> dict:
    """单轮决策。盘外自动降级为 dry-run（账户闸门盘外也不允许成交）。"""
    assert_paper_mode()
    now = clock()
    session = "盘中" if in_session(now) else "盘外演练"
    if session != "盘中" and not dry_run:
        logger.warning("当前非交易时段，降级为 dry-run（不成交）")
        dry_run = True
    engine = engine_factory(settings, dry_run=dry_run)
    result = engine.run_round("once-dry-run" if dry_run else "once", now, session=session)
    result["dry_run"] = dry_run
    return result


def run_reflect_once(settings: AgentSettings, *, trade_date: str = None, dry_run: bool = False, clock: Callable = _clock,
                     engine_factory=AgentEngine) -> dict:
    """手动复盘/补跑指定交易日（默认今天）。dry_run 只打印提示词与解析结果，不写任何东西。"""
    assert_paper_mode()
    now = clock()
    trade_date = trade_date or now.strftime("%Y-%m-%d")
    try:
        day = datetime.strptime(trade_date, "%Y-%m-%d")
    except ValueError:
        return {"status": "error", "error": f"--date 必须是 YYYY-MM-DD: {trade_date!r}"}
    if not _is_trading_day(day):
        return {"status": "error", "error": f"{trade_date} 不是交易日"}
    return reflect.run_reflection(engine_factory(settings, dry_run=dry_run), trade_date, now, dry_run=dry_run)
