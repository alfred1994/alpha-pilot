#!/usr/bin/env python3
"""
KT实时行情适配器单元测试（离线，不访问网络）

覆盖:
  - normalize_security 代码归一化与冲突拒绝
  - 新浪快照解析（五档盘口/时间校验/涨跌幅）
  - 腾讯分钟K线解析（OHLC合理性过滤）
"""
import os
import sys
import urllib.request
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from data.kt_realtime import KTRealtimeClient
from data.quote_validation import BEIJING_TZ


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)
    print(f"  OK {message}")


class _FakeResponse:
    """模拟 urlopen 返回的上下文管理器响应。"""

    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _sina_payload(date_text=None, time_text=None) -> bytes:
    """构造 sh600519 新浪快照: 价格1330, 五档盘口, 有效时间戳。"""
    now = datetime.now(BEIJING_TZ)
    date_text = date_text or now.strftime("%Y-%m-%d")
    time_text = time_text or now.strftime("%H:%M:%S")
    fields = [
        "贵州茅台", "1321.00", "1321.00", "1330.00", "1335.00", "1325.00",
        "1329.90", "1330.00", "4748700", "630000000",
        "100", "1329.82", "200", "1329.50", "300", "1329.00", "400", "1328.00", "500", "1327.00",
        "4626", "1330.00", "200", "1330.50", "300", "1331.00", "400", "1332.00", "500", "1333.00",
        date_text, time_text,
    ]
    line = 'var hq_str_sh600519="' + ",".join(fields) + '";\n'
    return line.encode("gbk")


def _kline_payload() -> bytes:
    """构造 sh600519 1分钟K线: 3根有效 + 1根 high<open 被过滤。"""
    import json
    payload = {
        "code": 0, "msg": "",
        "data": {"sh600519": {"m1": [
            ["202609041458", "1330.100", "1330.100", "1330.100", "1330.100", "3.0"],
            ["202609041459", "1330.100", "1330.100", "1330.100", "1330.100", "0"],
            ["202609041500", "1330.100", "1330.000", "1330.100", "1330.000", "384.0"],
            ["202609041501", "10.0", "5.0", "1.0", "2.0", "10"],
        ]}},
    }
    return json.dumps(payload).encode("utf-8")


def test_normalize_security():
    print("[1] normalize_security 代码归一化")
    client = KTRealtimeClient()
    market, code, symbol, sec_type = client.normalize_security("600519")
    assert_true((market, code, symbol, sec_type) == ("SH", "600519", "sh600519", "stock"), "裸六位沪市股票")
    market, code, symbol, sec_type = client.normalize_security("000001")
    assert_true((market, sec_type) == ("SZ", "stock"), "裸000001是深市股票")
    _, _, symbol, sec_type = client.normalize_security("sh000001")
    assert_true((symbol, sec_type) == ("sh000001", "index"), "sh000001上证指数例外")
    market, code, symbol, sec_type = client.normalize_security("301363")
    assert_true((market, code, symbol, sec_type) == ("SZ", "301363", "sz301363", "stock"), "创业板301段代码")
    market, code, symbol, sec_type = client.normalize_security("302001")
    assert_true((market, code, symbol, sec_type) == ("SZ", "302001", "sz302001", "stock"), "创业板302段代码")
    _, _, _, sec_type = client.normalize_security("920002")
    assert_true(sec_type == "stock" and client.normalize_security("920002")[0] == "BJ", "北交所代码")
    _, _, _, sec_type = client.normalize_security("113042")
    assert_true(sec_type == "convertible", "沪市可转债")
    _, _, _, sec_type = client.normalize_security("600000.SH")
    assert_true(sec_type == "stock", "后缀格式600000.SH")
    for bad in ("sz600519", "12345", "abc123", "1234567"):
        try:
            client.normalize_security(bad)
            raise AssertionError(f"{bad} 应被拒绝")
        except ValueError:
            pass
    print("  OK 非法/冲突代码全部拒绝")


def test_sina_snapshot_parse():
    print("[2] 新浪快照解析")
    original = urllib.request.urlopen
    urllib.request.urlopen = lambda req, timeout=None: _FakeResponse(_sina_payload())
    try:
        client = KTRealtimeClient()
        frame = client.get_realtime_tick(["600519"])
    finally:
        urllib.request.urlopen = original
    assert_true(len(frame) == 1, f"返回1行 (实际{len(frame)})")
    row = frame.iloc[0]
    assert_true(row["code"] == "600519" and row["sec_type"] == "stock", "代码与类型")
    assert_true(abs(row["price"] - 1330.00) < 1e-9, "现价")
    assert_true(abs(row["pre_close"] - 1321.00) < 1e-9, "昨收")
    assert_true(abs(row["pct_change"] - (1330.00 - 1321.00) / 1321.00 * 100) < 1e-6, "涨跌幅")
    assert_true(abs(row["bid1_p"] - 1329.82) < 1e-9 and abs(row["bid1_v"] - 100) < 1e-9, "买一档")
    assert_true(abs(row["ask1_p"] - 1330.00) < 1e-9 and abs(row["ask1_v"] - 4626) < 1e-9, "卖一档")
    assert_true(bool(row["data_valid"]), "时间戳有效")
    assert_true(row["amount_status"] == "provider_field_9", "成交额状态标注")
    assert_true(row["volume_hand"] == 4748700 / 100, "成交量换算为手")


def test_stale_sina_snapshot_rejected():
    print("[3] 新浪过期快照拒绝")
    original = urllib.request.urlopen
    urllib.request.urlopen = lambda req, timeout=None: _FakeResponse(
        _sina_payload("2000-01-01", "09:30:00")
    )
    try:
        frame = KTRealtimeClient().get_realtime_tick(["600519"])
    finally:
        urllib.request.urlopen = original
    assert_true(len(frame) == 1 and not bool(frame.iloc[0]["data_valid"]), "过期时间戳不得标为有效")
    assert_true("过期" in str(frame.iloc[0]["invalid_reason"]), "过期原因可审计")


def test_kline_parse():
    print("[4] 腾讯分钟K线解析")
    original = urllib.request.urlopen
    urllib.request.urlopen = lambda req, timeout=None: _FakeResponse(_kline_payload())
    try:
        client = KTRealtimeClient()
        frame = client.get_kline("600519", "1m", count=10)
    finally:
        urllib.request.urlopen = original
    assert_true(len(frame) == 3, f"high<open的异常K线被过滤 (实际{len(frame)})")
    assert_true(list(frame["datetime"])[:2] == ["2026-09-04 14:58", "2026-09-04 14:59"], "分钟时间解析")
    assert_true(frame.iloc[0]["volume_hand"] == 3.0, "成交量(手)")
    assert_true((frame["amount_yuan"].isna()).all(), "未验证的成交额字段保持NaN不伪造")


def main():
    print("=" * 60)
    print("KT实时行情适配器单元测试（离线）")
    print("=" * 60)
    test_normalize_security()
    test_sina_snapshot_parse()
    test_stale_sina_snapshot_rejected()
    test_kline_parse()
    print("=" * 60)
    print("全部通过")


if __name__ == "__main__":
    main()
