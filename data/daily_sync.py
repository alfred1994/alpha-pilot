"""每日盘后数据同步：复权日线 → 估值 → 财报 → 行业分类。可重复执行；日线失败则整体失败，其余按来源分别降级。"""
import logging
from contextlib import closing
from datetime import datetime

from data import adjusted_daily, industry_map, valuations

logger = logging.getLogger("data.daily_sync")


def _listed(adjusted_db: str = None):
    """(最新交易日, 当日有成交的全部股票，按成交额从大到小)：预算有限时先更新流动性好的。"""
    with closing(adjusted_daily.connect(adjusted_db, readonly=True)) as conn:
        day = conn.execute("SELECT MAX(date) FROM bars").fetchone()[0]
        return day, [r[0] for r in conn.execute("SELECT code FROM bars WHERE date=? ORDER BY amount DESC", (day,))]


def run(*, full: bool = False, client=None, now: datetime = None, adjusted_db: str = None, valuations_db: str = None,
        sync=adjusted_daily.sync, refresh_industries=industry_map.refresh_industry_map) -> dict:
    out = {"errors": []}
    try:
        out["daily"] = sync(full=True if full else None)
        day, codes = _listed(adjusted_db)
    except Exception as exc:  # noqa: BLE001 - 以非零退出码暴露给 systemd
        logger.exception("复权日线同步失败")
        return {**out, "errors": [f"daily: {type(exc).__name__}: {exc}"]}
    out.update(date=day, stocks=len(codes))
    if client is None:
        from data.hithink import get_client
        client = get_client()
    if getattr(client, "available", False):
        with closing(valuations.connect(valuations_db)) as conn:
            out["valuations"] = valuations.refresh_valuations(conn, client, codes, day)
            out["fundamentals"] = valuations.refresh_fundamentals(conn, client, codes, now or datetime.now())
        if out["valuations"] < len(codes) * 0.8:
            out["errors"].append(f"valuations: 只更新了 {out['valuations']}/{len(codes)} 只")
    else:
        out["errors"].append("valuations: 同花顺未启用或缺少密钥")
    out["industries_added"] = refresh_industries(codes, max_fetch=industry_map.DAILY_REFRESH_BUDGET)
    if out["industries_added"] is None:
        out["errors"].append("industries: 拉取失败，沿用已有缓存")
    return out
