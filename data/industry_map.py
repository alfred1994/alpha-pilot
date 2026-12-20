"""股票 → 证监会行业分类的本地缓存（风格池行业集中度上限使用）。

盘中只读 ``data/industry_map.json``，绝不联网；缓存由盘后任务调用
``refresh_industry_map`` 更新（Baostock ``query_stock_industry``，一次请求全市场）。
行业归属极少变化，默认 7 天内不重复拉取。缺失或读取失败时返回空表，
调用方把"行业未知"的股票视为不受限。
"""
import json
import logging
import os
import time
from typing import Dict, Optional

logger = logging.getLogger("data.industry_map")

DATA_DIR = os.path.dirname(os.path.abspath(__file__))
INDUSTRY_MAP_PATH = os.path.join(DATA_DIR, "industry_map.json")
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


def refresh_industry_map(path: str = None, *, max_age_days: float = 7, force: bool = False,
                         fetch=None) -> Optional[int]:
    """缓存过期（或 force）时重新拉取并原子写入；返回写入条数，未更新/失败返回 None。"""
    path = path or INDUSTRY_MAP_PATH
    if not force and os.path.exists(path) and time.time() - os.path.getmtime(path) < max_age_days * 86400:
        return None
    if fetch is None:
        from data.history import query_baostock_stock_industry as fetch
    result = fetch()
    rows = (result or {}).get("data") or []
    mapping = {}
    for row in rows:  # [updateDate, code(sh.600000), code_name, industry, classification]
        code, industry = str(row[1]).split(".")[-1], str(row[3]).strip()
        if len(code) == 6 and industry:
            mapping[code] = industry
    if not mapping:
        logger.warning("行业分类拉取失败或为空，保留旧缓存: %s", (result or {}).get("error_msg", ""))
        return None
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "source": "baostock:证监会行业分类",
                   "industries": mapping}, f, ensure_ascii=False)
    os.replace(tmp, path)
    return len(mapping)
