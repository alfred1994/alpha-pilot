"""公网看板：只读、脱敏、数据库缺失时给统一提示且不创建文件。"""
import json
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

from tests.test_ai_agent import MON, EngineTestBase, buy_action
from web.public_safety import sanitize_public_text
from web.snapshot_cache import SnapshotCache

with patch.dict(os.environ, {"ALPHAPILOT_ENV": "production"}):
    from web import server
    from web.routers import agent as routes


class DashboardTests(EngineTestBase):
    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {"AGENT_DB": self.settings.db_path, "AGENT_ENABLED": "1"})
        env.start()
        self.addCleanup(env.stop)
        for patcher in (patch.object(routes, "cache", SnapshotCache(ttl=0)), patch.object(routes, "MarketData", lambda **_: self.market)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(server.app)

    def trade(self):
        engine = self.engine(self.decision([buy_action(thesis="看 /home/ubuntu/x 与 token=abc123 <b>"), buy_action("600003", weight=0.001)]))
        engine.run_round("scheduled", MON, decision_id="w1")
        engine.close_snapshot(MON.replace(hour=15, minute=6))
        engine.store._run("INSERT INTO agent_playbook (agent_id, created, text, evidence, falsification, verified) VALUES (?,?,?,?,?,1)",
                          (engine.store.agent_id, "2026-12-21", "回避突破追高", "600001", "连续三次失效"))
        return engine

    def test_overview_day_and_playbook_reflect_the_ledger(self):
        engine = self.trade()
        out = self.client.get("/api/agent/overview").json()
        self.assertEqual((out["success"], [h["code"] for h in out["holdings"]], len(out["curve"])), (True, ["600001"], 1))
        self.assertAlmostEqual(out["account"]["total_assets"], engine.account.total_assets({"600001": 10.0}))
        day = self.client.get("/api/agent/day").json()
        self.assertEqual((day["date"], len(day["decisions"])), ("2026-12-21", 1))
        self.assertEqual({(o["code"], o["status"]) for o in day["decisions"][0]["orders"]}, {("600001", "filled"), ("600003", "rejected")})
        self.assertTrue(self.client.get("/api/agent/playbook").json()["lessons"][0]["verified"])
        status = self.client.get("/api/status").json()
        self.assertEqual((status["mode"], status["enabled"]), ("paper", True))
        text = json.dumps([out, day, status], ensure_ascii=False)
        for secret in ("/home/", "abc123", self.settings.db_path.replace("\\", "\\\\"), "【规则与护栏】"):
            self.assertNotIn(secret, text)

    def test_missing_ledger_is_a_generic_503_and_nothing_is_created(self):
        with patch.dict(os.environ, {"AGENT_DB": self.settings.db_path + ".absent"}):
            for path in ("overview", "day", "playbook"):
                response = self.client.get(f"/api/agent/{path}")
                self.assertEqual((response.status_code, response.json()["success"]), (503, False))
            self.assertEqual(self.client.get("/api/status").status_code, 200)       # 部署健康检查仍能读到状态
        self.assertFalse(os.path.exists(self.settings.db_path + ".absent"))

    def test_public_surface_is_read_only(self):
        self.assertEqual(self.client.get("/api/agent/day?date=2026-1-1;x").status_code, 422)
        for route in server.app.routes:
            if getattr(route, "path", "").startswith("/api/") and not route.path.startswith("/api/workspace"):
                self.assertLessEqual(route.methods, {"GET", "HEAD"}, route.path)
        self.assertEqual(self.client.get("/docs").status_code, 404)
        self.assertIn("default-src 'self'", self.client.get("/").headers["content-security-policy"])

    def test_sanitizer(self):
        for raw in ("Authorization: Bearer sk-1", "DEEPSEEK_API_KEY=sk-1", r"C:\Users\me\x.db", "https://api.example.com/v1?key=1",
                    "python main.py --ai-agent", "systemctl --user restart alpha-pilot-agent.service", "Traceback (most recent call last): boom"):
            cleaned = sanitize_public_text(raw)
            self.assertRegex(cleaned, "已脱敏|已隐藏")
            self.assertNotRegex(cleaned, "sk-1|Users|example|main.py|restart|boom")


if __name__ == "__main__":
    unittest.main()
