"""全市场估值与财报指标快照（同花顺），供 AI 交易员选股；盘后更新，盘中只读。"""
import logging
import math
import os
import sqlite3
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from config import DATA_DIR

logger = logging.getLogger("data.valuations")

VALUATIONS_DB = os.path.join(DATA_DIR, "valuations.db")
INDICATOR_BUDGET = 400      # 每次最多刷新多少只的财报：接口限速约每秒 1 次，新报告期约两周轮完全市场
INDICATOR_STALE_DAYS = 120
INDICATOR_FIELDS = {"index_weighted_avg_roe": "roe", "calculate_parent_holder_net_profit_yoy_growth_ratio": "np_yoy"}
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS valuations (date TEXT, code TEXT, pe_ttm REAL, pb_mrq REAL, PRIMARY KEY (date, code)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS fundamentals (code TEXT PRIMARY KEY, report TEXT, fetched_at TEXT, roe REAL, np_yoy REAL)",
)


def connect(db_path: str = None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or VALUATIONS_DB, timeout=60)
    conn.execute("PRAGMA journal_mode=WAL")
    for statement in SCHEMA:
        conn.execute(statement)
    return conn


def latest_report(today: datetime) -> str:
    """按披露截止日推断最新可得财报期：4/30 年报+一季报，8/31 中报，10/31 三季报。"""
    if today.month >= 11:
        return f"{today.year}-3"
    if today.month >= 9:
        return f"{today.year}-2"
    if today.month >= 5:
        return f"{today.year}-1"
    return f"{today.year - 1}-4"


def _previous_report(report: str) -> str:
    year, quarter = (int(part) for part in report.split("-"))
    return f"{year - 1}-4" if quarter == 1 else f"{year}-{quarter - 1}"


def _float(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def refresh_valuations(conn, client, codes: List[str], date: str) -> int:
    rows = []
    for offset in range(0, len(codes), 100):
        batch = codes[offset:offset + 100]
        try:
            items = client.get_valuations(batch).get("item") or []
        except Exception as exc:  # noqa: BLE001 - 单批失败不影响其他批次
            logger.warning("估值快照获取失败(%s只): %s", len(batch), type(exc).__name__)
            continue
        rows += [(date, str(item.get("ticker") or str(item.get("thscode") or "")[:6]), _float(item.get("pe_ttm")), _float(item.get("pb_mrq")))
                 for item in items]
    conn.executemany("INSERT OR REPLACE INTO valuations VALUES (?,?,?,?)", rows)
    conn.commit()
    return len(rows)


def _parse_indicators(payload) -> Dict[str, Optional[float]]:
    return {INDICATOR_FIELDS[i["index_id"]]: _float(i.get("value"))
            for ability in (payload or {}).get("abilities") or [] for i in ability.get("indicators") or []
            if i.get("index_id") in INDICATOR_FIELDS}


def refresh_fundamentals(conn, client, codes: List[str], today: datetime, budget: int = INDICATOR_BUDGET) -> int:
    """按预算轮转刷新财报指标：先补缺失，再补报告期落后或超过 120 天未刷新的；同级按 codes 的顺序。"""
    target = latest_report(today)
    known = {code: (report, fetched or "") for code, report, fetched in conn.execute("SELECT code, report, fetched_at FROM fundamentals")}
    stale_before = (today - timedelta(days=INDICATOR_STALE_DAYS)).isoformat()

    def priority(code):
        if code not in known:
            return 0
        report, fetched = known[code]
        if report != target:
            return 1 if fetched < today.strftime("%Y-%m-%d") else 3
        return 2 if fetched < stale_before else 9

    done = 0
    for code in sorted((c for c in codes if priority(c) < 9), key=priority)[:budget]:
        values, report = {}, target
        for candidate in (target, _previous_report(target)):
            try:
                values = _parse_indicators(client.get_indicators(code, candidate))
            except Exception:  # noqa: BLE001 - 单只失败不影响其他
                values = {}
            if values.get("roe") is not None:
                report = candidate
                break
        if values:
            conn.execute("INSERT OR REPLACE INTO fundamentals VALUES (?,?,?,?,?)",
                         (code, report, today.isoformat(timespec="seconds"), values.get("roe"), values.get("np_yoy")))
            conn.commit()
            done += 1
    return done
