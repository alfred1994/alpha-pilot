"""健康检查：掉线、数据过期、漏轮、模型连续失败、连续拒单、token 暴涨都要报；同一故障不刷屏，恢复要通知。"""
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent import monitor
from agent.runner import control_file
from agent.settings import AgentSettings
from agent.store import AgentStore
from scheduler.control import pause_auto_trader

NOW = datetime(2026, 12, 21, 13, 50)      # 周一；11:05、13:05 两个时段都已过检查线


class MonitorTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = folder.name
        self.settings = AgentSettings.from_env({"AGENT_DB": os.path.join(root, "agent.db"), "AGENT_ENABLED": "1"})
        self.store = AgentStore(self.settings.db_path, self.settings.agent_id)
        self.paths = {"adjusted_db": os.path.join(root, "bars.db"), "valuations_db": os.path.join(root, "vals.db"), "backup_dir": root}
        for path, table in ((self.paths["adjusted_db"], "bars"), (self.paths["valuations_db"], "valuations")):
            with closing(sqlite3.connect(path)) as conn:
                conn.execute(f"CREATE TABLE {table} (date TEXT)")
                conn.execute(f"INSERT INTO {table} VALUES ('2026-12-18')")
                conn.commit()
        self.lock, self.state = os.path.join(self.settings.state_dir, "agent.lock"), os.path.join(root, "health.json")
        os.makedirs(self.settings.state_dir)
        for path in (self.lock, os.path.join(root, "ai_agent_20261220_234000.db")):
            open(path, "w").close()
        for patcher in (patch("scheduler.market_calendar.is_trading_day", side_effect=lambda d: datetime.strptime(d, "%Y%m%d").weekday() < 5),
                        patch("shutil.disk_usage", return_value=type("U", (), {"free": 50e9}))):
            patcher.start()
            self.addCleanup(patcher.stop)
        for i, slot in enumerate(("11:05", "13:05")):
            self.decide(f"d{i}", slot)

    def decide(self, did, hhmm, status="done", day="2026-12-21", tokens=20_000, error=None):
        self.store.begin_decision(did, ts=f"{day}T{hhmm}:30", trade_date=day, trigger="scheduled", dry_run=False)
        self.store.update_decision(did, status=status, prompt_tokens=tokens, completion_tokens=0, error=error)

    def failing(self, now=NOW):
        return {i["name"] for i in monitor.check(self.settings, now, **self.paths) if not i["ok"]}

    def test_healthy_system_is_quiet_on_trading_days_and_weekends(self):
        self.assertEqual(self.failing(), set())
        self.assertEqual(self.failing(datetime(2026, 12, 20, 12, 0)), set())

    def test_dead_process_missing_round_and_stale_data(self):
        os.utime(self.lock, (time.time() - 3600,) * 2)
        self.assertEqual(self.failing(), {"AI 交易员"})
        os.unlink(self.lock)
        self.assertEqual(self.failing(datetime(2026, 12, 21, 14, 50)), {"AI 交易员", "定时决策"})      # 14:05 没有决策
        self.assertEqual(self.failing(datetime(2026, 12, 22, 9, 0)), {"AI 交易员", "日线数据", "估值数据"})
        self.assertEqual(self.failing(datetime(2026, 12, 21, 21, 30)) - {"AI 交易员"}, {"日线数据", "估值数据", "定时决策", "收盘快照"})

    def test_pause_is_not_a_missed_round(self):
        pause_auto_trader("人工", control_file=control_file(self.settings))
        self.assertEqual(self.failing(datetime(2026, 12, 21, 14, 50)), set())

    def test_model_failures_and_rejection_streak(self):
        self.decide("bad1", "13:20", status="no_trade", error="模型调用失败: HTTPError")
        self.assertEqual(self.failing(), set())
        self.decide("bad2", "13:35", status="error", error="模型调用失败: HTTPError")
        self.assertEqual(self.failing(), {"模型输出"})
        for i in range(4):
            self.store.record_rejection("d1", f"60000{i}", "buy", ts="2026-12-21T13:05:40", name="", requested={}, status="rejected", reason="行情时间戳超过当前时间")
        self.assertEqual(self.failing(), {"模型输出", "下单结果"})

    def test_token_spike(self):
        for day in range(14, 19):
            self.decide(f"old{day}", "10:05", day=f"2026-12-{day}", tokens=150_000)
        self.assertEqual(self.failing(), set())
        self.decide("huge", "13:30", tokens=500_000)
        self.assertEqual(self.failing(), {"token 用量"})

    def test_notifies_once_reminds_later_and_reports_recovery(self):
        sent = []

        def run(ok=True):
            return monitor.run(notify=True, settings=self.settings, now=NOW, state_file=self.state, send=lambda t: sent.append(t) or ok, **self.paths)
        run()
        self.assertEqual(sent, [])
        os.utime(self.lock, (time.time() - 3600,) * 2)
        run(ok=False)                                   # 没发出去：下次还要再发
        run()
        run()
        self.assertEqual(len(sent), 2)
        self.assertIn("AI 交易员", sent[-1])
        with patch.object(monitor.time, "time", return_value=time.time() + monitor.REMIND_SECONDS + 1):
            run()
        self.assertEqual(len(sent), 3)
        os.remove(os.path.join(self.paths["backup_dir"], "ai_agent_20261220_234000.db"))    # 又坏一项，随后先坏的那项恢复：两次都要说清楚是哪一项
        run()
        os.utime(self.lock)
        run()
        run()
        self.assertEqual(len(sent), 5)
        self.assertIn("账本备份", sent[-2])
        self.assertEqual(sent[-1], "✅ AlphaPilot 已恢复：AI 交易员")


if __name__ == "__main__":
    unittest.main()
