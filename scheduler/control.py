"""AI 交易员的暂停开关：状态写入本地 JSON，命令行与常驻进程共享。

暂停期间不巡检、不调用模型、账户层拒绝成交；收盘快照与复盘照常。
"""
import json
import os
from typing import Dict

from scheduler.market_calendar import _now_bj
from scheduler.persistence import update_json


def _default_state() -> Dict:
    return {"paused": False, "reason": "", "updated_at": "", "updated_by": "system"}


def get_auto_control_state(control_file: str) -> Dict:
    if not os.path.exists(control_file):
        return _default_state()
    try:
        with open(control_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {**_default_state(), **(data if isinstance(data, dict) else {})}
    except Exception:  # noqa: BLE001 - 读不出就按暂停处理，宁可停也不误交易
        return {**_default_state(), "paused": True, "reason": "控制状态不可读，暂停交易等待检查", "updated_by": "state_error"}


def _save(control_file: str, **state) -> Dict:
    os.makedirs(os.path.dirname(control_file), exist_ok=True)
    state["updated_at"] = _now_bj().isoformat()
    return update_json(control_file, lambda previous: {**_default_state(), **previous, **state})


def pause_auto_trader(reason: str = "", *, control_file: str, updated_by: str = "manual") -> Dict:
    return _save(control_file, paused=True, reason=reason or "manual pause", updated_by=updated_by)


def resume_auto_trader(reason: str = "", *, control_file: str, updated_by: str = "manual") -> Dict:
    return _save(control_file, paused=False, reason=reason or "manual resume", updated_by=updated_by)


def is_auto_paused(control_file: str) -> bool:
    return bool(get_auto_control_state(control_file).get("paused"))
