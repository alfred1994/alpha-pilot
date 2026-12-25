"""Baostock 查询：交易日历与证监会行业分类。放进子进程执行，超时直接终止，避免底层 socket 卡死主进程。"""
import logging
import multiprocessing as mp
import os
import queue
import time
from typing import Optional

import baostock as bs

from config import BAOSTOCK_TIMEOUT

logger = logging.getLogger("data.baostock")


def _query_stock_industry_rows(bs_codes: tuple, deadline: float = 240.0) -> dict:
    """在当前进程内逐只查询Baostock证监会行业分类。

    全市场一次查询会被服务端中途断会话(10001001用户未登录)而残缺，所以只查需要的代码；
    会话失效时重新登录并重试，整体超过 deadline 秒就带着已拿到的结果返回。
    """
    start, data, failed = time.time(), [], []
    bs.login()
    try:
        for code in bs_codes:
            for attempt in range(3):
                if time.time() - start > deadline:
                    break
                rs = bs.query_stock_industry(code=code)
                rows = []
                while rs.error_code == "0" and rs.next():
                    rows.append(rs.get_row_data())
                if rs.error_code == "0":
                    data.extend(rows)
                    break
                bs.logout()
                time.sleep(1 + attempt)
                bs.login()
            else:
                failed.append(code)
        return {"data": data, "failed": failed, "error_code": "0", "error_msg": ""}
    finally:
        bs.logout()


def _query_trade_dates_rows(start_date: str, end_date: str) -> dict:
    """在当前进程内执行Baostock交易日历查询。"""
    bs.login()
    try:
        rs = bs.query_trade_dates(start_date=start_date, end_date=end_date)
        data = []
        while rs.error_code == "0" and rs.next():
            data.append(rs.get_row_data())
        return {"data": data, "error_code": rs.error_code, "error_msg": rs.error_msg}
    finally:
        bs.logout()


_TASKS = {"stock_industry": _query_stock_industry_rows, "trade_dates": _query_trade_dates_rows}


def _baostock_worker(kind: str, args: tuple, result_queue):
    if os.environ.get("ALPHAPILOT_OFFLINE_TEST") == "1":
        result_queue.put({"ok": False, "error": "离线回归禁止调用 Baostock"})
        return
    try:
        result_queue.put({"ok": True, "result": _TASKS[kind](*args)})
    except Exception as e:  # noqa: BLE001 - 子进程异常交回父进程记录
        result_queue.put({"ok": False, "error": str(e)})


def _run_baostock(kind: str, args: tuple = (), timeout: int = BAOSTOCK_TIMEOUT) -> Optional[dict]:
    """用子进程执行Baostock调用，超时后终止子进程。"""
    ctx = mp.get_context("spawn" if os.name == "nt" else "fork")
    result_queue = ctx.Queue(maxsize=1)
    proc = ctx.Process(target=_baostock_worker, args=(kind, args, result_queue))
    proc.daemon = True
    proc.start()
    try:
        payload = result_queue.get(timeout=float(timeout))
    except queue.Empty:
        logger.warning(f"Baostock调用超时或无返回({timeout}s): {kind}")
        return None
    finally:
        if proc.is_alive():
            proc.terminate()
            proc.join(3)
            if proc.is_alive():
                proc.kill()
                proc.join(1)
        result_queue.close()
    if not payload.get("ok"):
        logger.warning(f"Baostock调用失败({kind}): {payload.get('error')}")
        return None
    return payload.get("result") or {}


def query_baostock_stock_industry(bs_codes, timeout: int = 300) -> Optional[dict]:
    """对外提供带超时保护的Baostock证监会行业分类查询（逐只，bs_codes 形如 sh.600000）。"""
    return _run_baostock("stock_industry", (tuple(bs_codes),), timeout=timeout)


def query_baostock_trade_dates(start_date: str, end_date: str,
                               timeout: int = BAOSTOCK_TIMEOUT) -> Optional[dict]:
    """对外提供带超时保护的Baostock交易日历原始查询。"""
    return _run_baostock("trade_dates", (start_date, end_date), timeout=timeout)
