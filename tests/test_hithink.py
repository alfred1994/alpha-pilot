"""Fuyao 官方 REST 合同的离线回归；不调用付费或真实数据服务。"""
import os
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests
from data.hithink import HiThinkClient, HiThinkError, HiThinkUnavailable, normalize_code, get_client


def response(data=None, *, code=0, status=200, headers=None):
    result = Mock(status_code=status, headers=headers or {})
    result.json.return_value = {"code": code, "data": data if data is not None else {"item": []}}
    return result


class HiThinkTests(unittest.TestCase):
    def setUp(self):
        self.client = HiThinkClient("secret-test-key", min_interval=0)
        self.net = patch("data.hithink.requests.get").start()
        self.sleep = patch("data.hithink.time.sleep").start()
        self.addCleanup(patch.stopall)

    def test_missing_key_never_calls_network(self):
        with patch.dict(os.environ, {}, clear=True):
            client = HiThinkClient()
        self.assertFalse(client.available)
        with self.assertRaises(HiThinkUnavailable):
            client.get_valuations(["600000"])
        self.net.assert_not_called()

    def test_alias_key(self):
        with patch.dict(os.environ, {"FUYAO_API_KEY": "key"}, clear=True):
            self.assertTrue(HiThinkClient().available)

    def test_explicit_feature_gate(self):
        with patch.dict(os.environ, {"FUYAO_API_KEY": "key"}, clear=True):
            self.assertIsNone(get_client())
            os.environ["HITHINK_ENABLED"] = "1"
            self.assertIsNotNone(get_client())
            del os.environ["FUYAO_API_KEY"]
            self.assertIsNone(get_client())
        self.net.assert_not_called()

    def test_normalization(self):
        for raw, expected in [("sh.600000", "600000.SH"), ("000001", "000001.SZ"),
                              ("920002", "920002.BJ"), ("000001.SH", "000001.SH")]:
            self.assertEqual(normalize_code(raw), expected)
        for bad in ("abc600000xyz", "60000", "600000.SH,000001.SZ"):
            with self.assertRaises(ValueError):
                normalize_code(bad)

    def test_http_and_business_auth_no_retry(self):
        for code, status in [(2001, 200), (2003, 200), (0, 401), (0, 302)]:
            self.net.reset_mock()
            self.net.return_value = response(code=code, status=status)
            with self.assertRaises(HiThinkError):
                self.client.get_valuations(["600000"])
            self.assertEqual(self.net.call_count, 1)
            self.net.return_value.close.assert_called_once()

    def test_rate_limit_both_forms_and_bounded(self):
        self.net.side_effect = [response(status=429), response(code=4001), response()]
        self.assertEqual(self.client.get_valuations(["600000"])["item"], [])
        self.assertEqual(self.net.call_count, 3)
        self.net.side_effect = [response(status=429)] * 3
        with self.assertRaisesRegex(HiThinkError, "rate limit exhausted"):
            self.client.get_valuations(["600000"])

    def test_retry_after_respected_or_deferred(self):
        self.net.side_effect = [response(status=429, headers={"Retry-After": "10"}), response()]
        self.client.get_valuations(["600000"])
        self.sleep.assert_any_call(10)
        self.net.side_effect = [response(status=429, headers={"Retry-After": "120"})]
        with self.assertRaisesRegex(HiThinkError, "later retry"):
            self.client.get_valuations(["600000"])

    def test_safe_errors(self):
        self.net.side_effect = requests.ConnectionError("secret-test-key")
        with self.assertRaises(HiThinkError) as error:
            self.client.get_valuations(["600000"])
        self.assertNotIn("secret-test-key", str(error.exception))
        self.assertTrue(error.exception.__suppress_context__)

    def test_transient_network_and_gateway_retry_once(self):
        self.net.side_effect = [requests.Timeout("secret-test-key"), response()]
        self.assertEqual(self.client.get_valuations(["600000"])["item"], [])
        self.assertEqual(self.net.call_count, 2)
        self.net.reset_mock()
        gateway = response(status=503)
        self.net.side_effect = [gateway, response()]
        self.assertEqual(self.client.get_valuations(["600000"])["item"], [])
        self.assertEqual(self.net.call_count, 2)
        gateway.close.assert_called_once()
        self.net.reset_mock()
        self.net.side_effect = requests.Timeout("secret-test-key")
        with self.assertRaisesRegex(HiThinkError, "Timeout"):
            self.client.get_valuations(["600000"])
        self.assertEqual(self.net.call_count, 2)

    def test_envelope_validation(self):
        for invalid in ([], {}, {"code": False}, {"code": 0, "data": None},
                        {"code": 0, "data": {"item": "bad"}}):
            self.net.return_value = response()
            self.net.return_value.json.return_value = invalid
            with self.assertRaises(HiThinkError):
                self.client.get_valuations(["600000"])

    def test_batch_missing_and_timestamp_scope(self):
        codes = [f"{600000+i}.SH" for i in range(101)]
        self.net.side_effect = [response({"timestamp": 123, "item": [{"thscode": codes[0], "volume": 100}]}),
                                response({"timestamp": 456, "item": []})]
        data = self.client.get_valuations(codes)
        self.assertEqual(self.net.call_count, 2)
        self.assertEqual(len(data["missing_codes"]), 100)
        self.assertNotIn("timestamp", data["item"][0])
        self.assertFalse(data["per_symbol_timestamp_available"])
        self.assertEqual(data["batches"][0]["latest_upstream_timestamp_ms"], 123)

    def test_other_endpoints(self):
        self.net.return_value = response()
        self.client.get_indicators("600000", "2025-4")
        self.assertEqual(self.net.call_args.kwargs["params"]["report"], "2025-4")
        self.client.get_valuations(["600000"])
        self.assertTrue(self.net.call_args.args[0].endswith("/valuations/snapshot"))
        self.client.get_market_dump()
        self.assertTrue(self.net.call_args.args[0].endswith("/api/dump/market-dumps/daily-k-10d/download-url"))
        self.assertEqual(self.net.call_count, 3)


if __name__ == "__main__":
    unittest.main()
