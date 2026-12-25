"""数据库维护：对 AI 账户、客户工作区、体彩三个库做完整性检查与在线备份，各保留最近 7 份。

日线库与估值库可从数据源重新拉取，不备份。只读校验 + 备份，不改动任何业务数据。
"""
import logging
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from typing import Dict

from config import DATA_DIR

logger = logging.getLogger("data.db_maintenance")

BACKUP_DIR = os.path.join(DATA_DIR, "backups")
BACKUP_KEEP_COUNT = 7


def databases() -> Dict[str, str]:
    from agent.settings import AgentSettings
    from lottery.store import LOTTERY_DB
    from services.workspace_db import database_path
    return {"ai_agent": AgentSettings.from_env().db_path, "workspace": str(database_path()), "lottery": LOTTERY_DB}


def _check(path: str) -> str:
    """完整时返回空串，否则返回问题描述。"""
    try:
        with closing(sqlite3.connect(path, timeout=30)) as conn:
            rows = [r[0] for r in conn.execute("PRAGMA quick_check")]
        return "" if rows == ["ok"] else "; ".join(rows[:5])
    except sqlite3.DatabaseError as exc:
        return f"无法打开数据库: {exc}"


def _backup(name: str, path: str, backup_dir: str) -> str:
    """sqlite3 在线备份：对 WAL 库安全，不需要停写。"""
    os.makedirs(backup_dir, exist_ok=True)
    target = os.path.join(backup_dir, f"{name}_{datetime.now():%Y%m%d_%H%M%S}.db")
    with closing(sqlite3.connect(path, timeout=30)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
    for stale in sorted(f for f in os.listdir(backup_dir) if f.startswith(f"{name}_") and f.endswith(".db"))[:-BACKUP_KEEP_COUNT]:
        os.unlink(os.path.join(backup_dir, stale))
    return target


def run_db_maintenance(paths: Dict[str, str] = None, backup_dir: str = None) -> dict:
    out = {"databases": {}, "errors": []}
    for name, path in (paths or databases()).items():
        if not os.path.exists(path):
            out["databases"][name] = {"status": "missing"}      # 未启用的功能没有库，不算故障
            continue
        problem = _check(path)
        if problem:                                             # 损坏的库不备份，避免把好的旧备份轮换掉
            logger.error("数据库完整性检查失败 %s: %s", name, problem)
            out["databases"][name] = {"status": "corrupt", "detail": problem}
            out["errors"].append(f"{name}: {problem}")
            continue
        out["databases"][name] = {"status": "ok", "backup": _backup(name, path, backup_dir or BACKUP_DIR)}
    return out
