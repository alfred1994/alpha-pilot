"""AI 交易员健康检查：掉线、数据过期、决策失败、连续拒单、token 异常、备份与磁盘；异常发 Telegram。

只读账本与文件时间，不改任何交易状态。同一组故障只在出现时和之后每 6 小时提醒一次，恢复时再发一条。
"""
import glob
import html
import json
import os
import shutil
import sqlite3
import statistics
import time
from contextlib import closing
from datetime import datetime, timedelta
from typing import List, Optional

from agent.runner import _clock, _hhmm, _is_trading_day, is_paused
from agent.settings import AgentSettings
from agent.store import AgentStore
from config import DATA_DIR
from data import adjusted_daily, db_maintenance, valuations
from scheduler.notifier import send_message
from scheduler.persistence import atomic_json_write

STATE_FILE = os.path.join(DATA_DIR, "health_state.json")
REMIND_SECONDS = 6 * 3600
HEARTBEAT_LIMIT = 15 * 60        # 一轮决策最多两次模型调用加行情，约 5 分钟；复盘加历史回验约 4 分钟
DATA_READY_HOUR = 21             # 18:30 同步、20:30 重试，21 点后当天数据必须到位
SLOT_LIMIT_MINUTES = 35          # 宽限期 20 分钟 + 一轮决策的时间
REJECT_STREAK = 4
TOKEN_FLOOR, TOKEN_RATIO = 300_000, 3
MIN_FREE_GB = 3


def _age(path: str) -> Optional[float]:
    try:
        return time.time() - os.path.getmtime(path)
    except OSError:
        return None


def _max_date(path: str, table: str) -> Optional[str]:
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)) as conn:
            return conn.execute(f"SELECT MAX(date) FROM {table}").fetchone()[0]
    except sqlite3.Error:
        return None


def _expected_data_date(now: datetime) -> str:
    """此刻应当已经具备的最新日线日期。"""
    day = now if _is_trading_day(now) and now.hour >= DATA_READY_HOUR else now - timedelta(days=1)
    while not _is_trading_day(day):
        day -= timedelta(days=1)
    return day.strftime("%Y-%m-%d")


def token_usage(store: AgentStore, days: int = 11) -> List[dict]:
    """最近若干个有调用的日期的 token 合计（决策 + 复盘），新的在前。"""
    return store._all(
        "SELECT day, SUM(p) AS prompt_tokens, SUM(c) AS completion_tokens, SUM(p) + SUM(c) AS total FROM ("
        "SELECT trade_date AS day, COALESCE(prompt_tokens, 0) AS p, COALESCE(completion_tokens, 0) AS c FROM agent_decisions WHERE agent_id=? "
        "UNION ALL SELECT trade_date, COALESCE(prompt_tokens, 0), COALESCE(completion_tokens, 0) FROM agent_reflections WHERE agent_id=?) "
        "GROUP BY day ORDER BY day DESC LIMIT ?", (store.agent_id, store.agent_id, days))


def check(settings: AgentSettings = None, now: datetime = None, *, adjusted_db: str = None, valuations_db: str = None,
          backup_dir: str = None) -> List[dict]:
    """返回 [{name, ok, detail}]。"""
    s, now = settings or AgentSettings.from_env(), now or _clock()
    today, trading_day = now.strftime("%Y-%m-%d"), _is_trading_day(now)
    items = []

    def add(name, ok, detail):
        items.append({"name": name, "ok": bool(ok), "detail": detail})

    expected = _expected_data_date(now)
    for name, path, table in (("日线数据", adjusted_db or adjusted_daily.ADJUSTED_DAILY_DB, "bars"),
                              ("估值数据", valuations_db or valuations.VALUATIONS_DB, "valuations")):
        last = _max_date(path, table)
        add(name, last and last >= expected, f"最新 {last or '无'}，应为 {expected}")
    free = shutil.disk_usage(DATA_DIR).free / 1e9
    add("磁盘空间", free >= MIN_FREE_GB, f"剩余 {free:.1f} GB")
    if not s.enabled:
        add("AI 交易员", True, "未启用")
        return items

    beat = _age(os.path.join(s.state_dir, "agent.lock"))
    add("AI 交易员", beat is not None and beat < HEARTBEAT_LIMIT, "进程不在运行" if beat is None else f"上次心跳 {beat:.0f} 秒前")
    backups = [a for a in map(_age, glob.glob(os.path.join(backup_dir or db_maintenance.BACKUP_DIR, "ai_agent_*.db"))) if a is not None]
    add("账本备份", backups and min(backups) < 2 * 86400, f"最近一次 {min(backups) / 3600:.0f} 小时前" if backups else "还没有备份")

    if not os.path.exists(s.db_path):
        add("账本", False, "账户数据库不存在")
        return items
    store = AgentStore(s.db_path, s.agent_id, readonly=True)
    decisions = store._all("SELECT ts, status, error FROM agent_decisions WHERE agent_id=? AND trade_date=? AND dry_run=0 ORDER BY ts",
                           (s.agent_id, today))
    if is_paused(s):
        add("定时决策", True, "已人工暂停")
    elif trading_day:
        due = [t for t in s.schedule if now >= datetime.combine(now.date(), _hhmm(t)) + timedelta(minutes=SLOT_LIMIT_MINUTES)]
        slot = datetime.combine(now.date(), _hhmm(max(due))) if due else None
        # 事件触发的决策会顶掉十分钟内的定时决策，所以往前多看一个防抖间隔
        made = [d for d in decisions if slot and datetime.fromisoformat(d["ts"]) >= slot - timedelta(minutes=s.debounce_minutes)]
        add("定时决策", not slot or made, f"今日 {len(decisions)} 轮" if not slot or made else f"{max(due)} 这一轮没有决策记录")
    failed = [d for d in decisions if d["status"] in ("error", "no_trade")]
    streak = len(decisions) >= 2 and all(d["status"] in ("error", "no_trade") for d in decisions[-2:])
    add("模型输出", not streak, f"连续失败：{failed[-1]['error']}" if streak else f"今日失败 {len(failed)} 轮")
    orders = [o for o in store.orders_on(today) if not o["decision_id"].startswith("exit:")]
    tail = orders[-REJECT_STREAK:]
    bad = len(tail) == REJECT_STREAK and all(o["status"] != "filled" for o in tail)
    add("下单结果", not bad, f"连续 {REJECT_STREAK} 笔未成交，最近原因：{tail[-1]['reason']}" if bad
        else f"今日成交 {sum(o['status'] == 'filled' for o in orders)}/{len(orders)}")
    if trading_day and decisions and (now.hour, now.minute) >= (15, 30):
        add("收盘快照", store.has_snapshot(today), "已记录" if store.has_snapshot(today) else "今日缺失")
    usage = token_usage(store)
    current = next((u["total"] for u in usage if u["day"] == today), 0)
    past = [u["total"] for u in usage if u["day"] < today and u["total"]]
    limit = max(TOKEN_FLOOR, TOKEN_RATIO * statistics.median(past)) if past else TOKEN_FLOOR * TOKEN_RATIO
    add("token 用量", current <= limit, f"今日 {current:,}，近期日中位 {int(statistics.median(past)) if past else 0:,}，提醒线 {int(limit):,}")
    return items


def _notify(items: List[dict], state_file: str, send) -> Optional[str]:
    try:
        with open(state_file, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    bad = {i["name"]: i["detail"] for i in items if not i["ok"]}
    known, sent_at = set(state.get("failing") or []), float(state.get("sent_at") or 0)
    text = None
    if set(bad) - known or (bad and time.time() - sent_at >= REMIND_SECONDS):
        text = "⚠️ <b>AlphaPilot 异常</b>\n" + "\n".join(f"• {_escape(k)}：{_escape(v)}" for k, v in bad.items())
    elif known and not bad:
        text = f"✅ AlphaPilot 已恢复：{_escape('、'.join(sorted(known)))}"
    if text and not send(text):
        return None                     # 没发出去就不记账，下次重试
    if text or set(bad) != known:
        atomic_json_write(state_file, {"failing": sorted(bad), "sent_at": time.time() if text else sent_at})
    return text


def _escape(value) -> str:
    return html.escape(str(value)[:300])


def run(*, notify: bool = False, settings: AgentSettings = None, now: datetime = None, state_file: str = STATE_FILE,
        send=send_message, **paths) -> dict:
    items = check(settings, now, **paths)
    out = {"items": items, "errors": [f"{i['name']}: {i['detail']}" for i in items if not i["ok"]]}
    if notify:
        out["notified"] = _notify(items, state_file, send)
        out["errors"] = []              # 已经通过消息告警，定时任务本身算成功
    return out
