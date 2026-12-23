"""股票 → 证监会行业分类的本地缓存（风格池行业集中度上限使用）。

盘中只读 ``data/industry_map.json``，绝不联网。盘后由 ``refresh_industry_map`` 只为
持仓、最新风格池与日线库全部股票里缓存缺失的代码补行业（Baostock 逐只查询）并合并写入。
不用全市场批量接口：生产服务器上会被服务端中途断会话、返回残缺数据；逐只查询分批合并写入，中断也保留进度。
行业归属极少变化，已缓存的代码不重复查询，也永不被残缺结果覆盖。
缺失或读取失败时，调用方把“行业未知”的股票视为不受限。
"""
import json
import logging
import os
import sqlite3
import time
from contextlib import closing
from typing import Dict, Iterable, List, Optional

logger = logging.getLogger("data.industry_map")

DATA_DIR = os.path.dirname(os.path.abspath(__file__))
INDUSTRY_MAP_PATH = os.path.join(DATA_DIR, "industry_map.json")
CHUNK = 200   # 每批只数；单只约 0.3 秒，低于查询子进程 300 秒的硬超时
DAILY_REFRESH_BUDGET = int(os.environ.get("INDUSTRY_REFRESH_BUDGET", "800"))
_cache = {"path": None, "mtime": None, "map": {}}


def load_industry_map(path: str = None) -> Dict[str, str]:
    """读取 {6位代码: 行业}；按文件修改时间缓存，文件不存在或损坏返回空表。"""
    path = path or INDUSTRY_MAP_PATH
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}
    if _cache["path"] == path and _cache["mtime"] == mtime:
        return _cache["map"]
    try:
        with open(path, encoding="utf-8") as f:
            mapping = {str(k): str(v) for k, v in (json.load(f).get("industries") or {}).items() if v}
    except (OSError, ValueError, AttributeError) as exc:
        logger.warning("行业缓存读取失败，按行业未知处理: %s", exc)
        return {}
    _cache.update(path=path, mtime=mtime, map=mapping)
    return mapping


def live_codes() -> List[str]:
    """按优先级去重保序返回需要行业的代码：当前持仓（规则账户+AI账户） → 最新风格池候选 → 日线库最新交易日其余股票。"""
    from config import STYLE_LIVE_STYLES
    ordered: List[str] = []
    seen = set()

    def _extend(items):
        for item in items:
            code = str(item)
            if code and code not in seen:
                seen.add(code)
                ordered.append(code)

    try:
        from execution.paper_account import PaperAccount
        _extend(PaperAccount().positions or {})
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取持仓失败，行业缓存只覆盖风格池: %s", exc)
    agent_db = os.path.join(DATA_DIR, "ai_agent.db")
    if os.path.exists(agent_db):
        try:
            with closing(sqlite3.connect(f"file:{agent_db}?mode=ro", uri=True, timeout=30)) as conn:
                _extend(r[0] for r in conn.execute("SELECT code FROM positions"))
        except sqlite3.Error:
            pass
    try:
        from strategy.style_shadow import STYLE_SHADOW_DB
        marks = ",".join("?" * len(STYLE_LIVE_STYLES))
        with closing(sqlite3.connect(f"file:{STYLE_SHADOW_DB}?mode=ro", uri=True, timeout=30)) as conn:
            _extend(sorted(r[0] for r in conn.execute(
                f"SELECT DISTINCT code FROM style_candidates WHERE style IN ({marks}) "
                f"AND date=(SELECT MAX(date) FROM style_candidates)", tuple(STYLE_LIVE_STYLES))))
    except sqlite3.Error as exc:
        logger.warning("读取风格池失败，行业缓存只覆盖持仓: %s", exc)
    try:
        from data import adjusted_daily
        with closing(adjusted_daily.connect(readonly=True)) as conn:
            _extend(sorted(r[0] for r in conn.execute("SELECT code FROM bars WHERE date=(SELECT MAX(date) FROM bars)")))
    except (FileNotFoundError, sqlite3.Error) as exc:
        logger.warning("读取日线库失败，行业缓存不含全市场: %s", exc)
    return ordered


def refresh_industry_map(codes: Iterable[str], path: str = None, *, fetch=None,
                         max_fetch: Optional[int] = None) -> Optional[int]:
    """为 codes 中缓存缺失的代码补行业并合并写入；返回新增条数，没有缺口返回 0，整体拉取失败返回 None。

    按输入顺序截取 max_fetch 个高优先级缺口；批次内按代码排序。
    只增不删：拉取不全或出错时已有缓存原样保留，缺口留到下次盘后再补。
    """
    path = path or INDUSTRY_MAP_PATH
    mapping = dict(load_industry_map(path))
    ordered_missing = [
        c for c in dict.fromkeys(str(x) for x in codes)
        if len(c) == 6 and c.isdigit() and c not in mapping
    ]
    if max_fetch is not None:
        ordered_missing = ordered_missing[:max(0, int(max_fetch))]
    if not ordered_missing:
        return 0
    if fetch is None:
        from data.history import query_baostock_stock_industry as fetch
    added = {}
    for start in range(0, len(ordered_missing), CHUNK):
        batch = sorted(ordered_missing[start:start + CHUNK])
        result = fetch([("sh." if c.startswith(("5", "6", "9")) else "sz.") + c for c in batch])
        if result is None:
            logger.warning("行业分类拉取失败，保留已有缓存，缺口%s只", len(ordered_missing) - len(added))
            if not added:
                return None
            break
        got = {}
        for row in result.get("data") or []:  # [updateDate, code(sh.600000), code_name, industry, classification]
            code, industry = str(row[1]).split(".")[-1], str(row[3]).strip()
            if code in batch and industry:
                got[code] = industry
        if got:
            added.update(got)
            mapping.update(got)
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "source": "baostock:证监会行业分类",
                           "industries": mapping}, f, ensure_ascii=False)
            os.replace(tmp, path)
    left = sorted(set(ordered_missing) - set(added))
    if left:
        logger.warning("行业仍缺%s只(拉取失败或无分类): %s", len(left), left[:10])
    return len(added)
