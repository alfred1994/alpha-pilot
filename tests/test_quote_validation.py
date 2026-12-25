"""行情时效与身份校验：错标、过期、缺时间戳的报价一律不能用于成交。"""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from data.quote_validation import validate_quote
from data.realtime import _parse_tencent_line
from scheduler.market_calendar import _now_bj


class QuoteValidationTests(unittest.TestCase):
    def test_contract(self):
        stamp = _now_bj().strftime("%Y-%m-%d %H:%M:%S")
        fresh = SimpleNamespace(code="600519", price=10.0, timestamp=stamp)
        self.assertTrue(validate_quote(fresh, expected_code="600519").valid)
        self.assertFalse(validate_quote(fresh, expected_code="000001").valid)
        self.assertFalse(validate_quote(fresh, max_age_seconds=float("inf")).valid)
        for bad in ({"price": True, "timestamp": stamp}, {"price": 10.0, "timestamp": "2000-01-01 09:30:00"}, {"price": 10.0, "timestamp": ""}):
            self.assertFalse(validate_quote({"code": "600519", **bad}, expected_code="600519").valid, bad)

    def test_tencent_timestamp_is_never_fabricated(self):
        parts = ["1"] * 60
        parts[1], parts[2], parts[3], parts[4] = "甲", "600519", "10", "9.9"
        for stamp in ("", "20260911150003"):
            parts[30] = stamp
            self.assertEqual(_parse_tencent_line('v_sh600519="' + "~".join(parts) + '"').timestamp, stamp)


if __name__ == "__main__":
    unittest.main()
