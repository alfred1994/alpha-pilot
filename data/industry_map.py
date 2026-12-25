"""股票 → 证监会行业分类的本地缓存（单行业持仓上限与行业涨跌统计使用）。

盘中只读 ``data/industry_map.json``，绝不联网。盘后由 ``refresh_industry_map`` 为日线库里缓存缺失的股票
补行业（Baostock 逐只查询）并合并写入。
不用全市场批量接口：生产服务器上会被服务端中途断会话、返回残缺数据；逐只查询分批合并写入，中断也保留进度。
行业归属极少变化，已缓存的代码不重复查询，也永不被残缺结果覆盖。
缺失或读取失败时，调用方把“行业未知”的股票视为不受限。
"""
import json
import logging
import os
import time
from typing import Dict, Iterable, Optional

logger = logging.getLogger("data.industry_map")

DATA_DIR = os.path.dirname(os.path.abspath(__file__))
INDUSTRY_MAP_PATH = os.path.join(DATA_DIR, "industry_map.json")
CHUNK = 200   # 每批只数；单只约 0.3 秒，低于查询子进程 300 秒的硬超时
DAILY_REFRESH_BUDGET = 800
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
        from data.baostock_client import query_baostock_stock_industry as fetch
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
