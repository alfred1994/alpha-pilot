"""指数基准行情：显式指数身份，不套用股票复权和股数成交量校验。"""
import math


def load_hs300_history(date):
    from data.kt_realtime import get_kt_client
    frame = get_kt_client().get_kline("sh000300", period="d", count=1000)
    if frame is None or frame.empty:
        return None
    frame = frame.loc[frame["data_date"].astype(str) <= date].copy()
    if frame.empty or frame["data_date"].duplicated().any():
        return None
    if not frame["close"].map(lambda v: math.isfinite(float(v)) and float(v) > 0).all():
        return None
    frame = frame.sort_values("data_date").rename(columns={"data_date": "date"})
    return frame
