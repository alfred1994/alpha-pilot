"""盘后数据同步：行业缓存只增不减、财报按预算轮转、任一来源失败如实报错。"""
import os
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from data import adjusted_daily, daily_sync, valuations


class IndustryMapTest(unittest.TestCase):
    BANK = "J66货币金融服务"

    @staticmethod
    def rows(*pairs):
        return [["2026-12-14", ("sh." if c.startswith("6") else "sz.") + c, "名", ind, "证监会行业分类"] for c, ind in pairs]

    def test_refresh_only_fetches_missing_codes_and_merges(self):
        from data import industry_map
        calls = []

        def fetch(bs_codes):
            calls.append(list(bs_codes))
            return {"data": self.rows(("600000", self.BANK), ("000001", self.BANK), ("600001", ""))}
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "industry_map.json")
            self.assertEqual(industry_map.load_industry_map(path), {})  # 缺文件：空表
            self.assertEqual(industry_map.refresh_industry_map(["600000", "000001", "600001", "bad"], path, fetch=fetch), 2)
            self.assertEqual(calls[0], ["sz.000001", "sh.600000", "sh.600001"])  # 前缀按板块映射，非法代码丢弃
            self.assertEqual(industry_map.load_industry_map(path), {"600000": self.BANK, "000001": self.BANK})
            self.assertEqual(industry_map.refresh_industry_map(["600000", "000001"], path, fetch=fetch), 0)
            self.assertEqual(len(calls), 1)  # 已缓存的不再联网

    def test_partial_or_failed_fetch_never_shrinks_existing_cache(self):
        from data import industry_map
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "industry_map.json")
            industry_map.refresh_industry_map(["600000", "000001"], path,
                                              fetch=lambda c: {"data": self.rows(("600000", self.BANK), ("000001", self.BANK))})
            before = dict(industry_map.load_industry_map(path))
            self.assertIsNone(industry_map.refresh_industry_map(["600036"], path, fetch=lambda c: None))  # 整体失败
            self.assertEqual(industry_map.refresh_industry_map(["600036", "601398"], path,
                             fetch=lambda c: {"data": self.rows(("601398", self.BANK))}), 1)  # 残缺：只补拿到的
            self.assertEqual(industry_map.refresh_industry_map(["600036"], path, fetch=lambda c: {"data": []}), 0)
            now = industry_map.load_industry_map(path)
            self.assertEqual({k: now[k] for k in before}, before)
            self.assertNotIn("600036", now)  # 没拿到的留空（按未知处理），等下次补

    def test_large_backfill_keeps_finished_batches_when_a_later_batch_fails(self):
        from data import industry_map
        results = [{"data": self.rows(("600000", self.BANK))}, None]
        with tempfile.TemporaryDirectory() as folder, patch.object(industry_map, "CHUNK", 1):
            path = os.path.join(folder, "industry_map.json")
            self.assertEqual(industry_map.refresh_industry_map(["600000", "600001", "600002"], path, fetch=lambda c: results.pop(0)), 1)
            self.assertEqual(industry_map.load_industry_map(path), {"600000": self.BANK})

    def test_max_fetch_prioritizes_leading_codes(self):
        from data import industry_map
        calls = []

        def fetch(bs_codes):
            calls.append(list(bs_codes))
            return {"data": self.rows(("600036", self.BANK), ("000001", self.BANK))}
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "industry_map.json")
            added = industry_map.refresh_industry_map(
                ["600036", "000001", "600000"], path, fetch=fetch, max_fetch=2
            )
            self.assertEqual(added, 2)
            self.assertEqual(calls, [["sz.000001", "sh.600036"]])  # 先按输入优先级截取前2个，批内排序
            self.assertNotIn("600000", industry_map.load_industry_map(path))

    def test_worker_relogins_after_session_drop_and_returns_partial_on_deadline(self):
        from data import baostock_client

        class FakeResult:
            def __init__(self, code, error):
                self.error_code, self._rows = error, ([["d", code, "名", "J66货币金融服务", "c"]] if error == "0" else [])

            def next(self):
                if self._rows and not getattr(self, "_got", False):
                    self._got = True
                    return True
                return False

            def get_row_data(self):
                return self._rows[0]

        class FakeBs:
            def __init__(self):
                self.logins, self.drop_next = 0, True

            def login(self):
                self.logins += 1

            def logout(self):
                pass

            def query_stock_industry(self, code):
                if self.drop_next:
                    self.drop_next = False
                    return FakeResult(code, "10001001")  # 用户未登录
                return FakeResult(code, "0")
        fake = FakeBs()
        with patch.object(baostock_client, "bs", fake), patch("time.sleep"):
            result = baostock_client._query_stock_industry_rows(("sh.600000", "sz.000001"))
        self.assertEqual([r[1] for r in result["data"]], ["sh.600000", "sz.000001"])
        self.assertEqual((result["failed"], fake.logins), ([], 2))  # 掉线后重新登录并重试成功
        fake.drop_next = True
        with patch.object(baostock_client, "bs", fake), patch("time.sleep"):
            result = baostock_client._query_stock_industry_rows(("sh.600000",), deadline=-1)  # 超时：带已有结果返回
        self.assertEqual(result["data"], [])


class FakeClient:
    available = True

    def __init__(self, failing_batches=False):
        self.failing_batches, self.indicator_calls = failing_batches, []

    def get_valuations(self, codes):
        if self.failing_batches:
            raise RuntimeError("down")
        return {"item": [{"ticker": c, "pe_ttm": 12.5, "pb_mrq": "bad"} for c in codes]}

    def get_indicators(self, code, report):
        self.indicator_calls.append((code, report))
        if report == "2026-3" and code == "600001":        # 三季报还没披露：退回中报
            return {"abilities": []}
        return {"abilities": [{"indicators": [{"index_id": "index_weighted_avg_roe", "value": 8.0}, {"index_id": "other", "value": 1}]}]}


class DailySyncTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.bars, self.vals = os.path.join(folder.name, "bars.db"), os.path.join(folder.name, "vals.db")
        with closing(adjusted_daily.connect(self.bars)) as conn:
            conn.executemany("INSERT INTO bars (code,date,open,high,low,close,volume,amount,ref,ret,factor) VALUES (?,?,1,1,1,1,1,?,1,0,1)",
                             [("600001", "2026-12-24", 5e7), ("600002", "2026-12-24", 9e7), ("600003", "2026-12-23", 9e9)])
            conn.commit()

    def run_sync(self, client, refresh=lambda codes, max_fetch: 0, sync=lambda full: {"rows": 3}):
        return daily_sync.run(client=client, now=datetime(2026, 12, 24, 18, 30), adjusted_db=self.bars, valuations_db=self.vals,
                              sync=sync, refresh_industries=refresh)

    def test_updates_every_listed_stock_liquid_first(self):
        client, asked = FakeClient(), []
        out = self.run_sync(client, refresh=lambda codes, max_fetch: asked.extend(codes) or 0)
        self.assertEqual((out["errors"], out["date"], out["stocks"], asked), ([], "2026-12-24", 2, ["600002", "600001"]))
        self.assertEqual(client.indicator_calls, [("600002", "2026-3"), ("600001", "2026-3"), ("600001", "2026-2")])
        with closing(valuations.connect(self.vals)) as conn:
            self.assertEqual(conn.execute("SELECT * FROM valuations WHERE code='600001'").fetchall(), [("2026-12-24", "600001", 12.5, None)])
            self.assertEqual(conn.execute("SELECT code, report, roe FROM fundamentals ORDER BY code").fetchall(),
                             [("600001", "2026-2", 8.0), ("600002", "2026-3", 8.0)])
        again = FakeClient()
        self.run_sync(again)
        self.assertEqual({c for c, _ in again.indicator_calls}, {"600001"})        # 已是最新报告期的不重复拉

    def test_budget_limits_requests(self):
        client = FakeClient()
        with closing(valuations.connect(self.vals)) as conn:
            self.assertEqual(valuations.refresh_fundamentals(conn, client, ["600002", "600001"], datetime(2026, 12, 24), budget=1), 1)
        self.assertEqual({c for c, _ in client.indicator_calls}, {"600002"})

    def test_failures_are_reported_not_hidden(self):
        def broken(full):
            raise RuntimeError("no dump")
        self.assertIn("daily", self.run_sync(FakeClient(), sync=broken)["errors"][0])
        errors = self.run_sync(FakeClient(failing_batches=True), refresh=lambda codes, max_fetch: None)["errors"]
        self.assertEqual([e.split(":")[0] for e in errors], ["valuations", "industries"])
        self.assertIn("未启用", self.run_sync(SimpleNamespace(available=False))["errors"][0])


if __name__ == "__main__":
    unittest.main()
