"""纸面账户的底线：非法输入、T+1、单票上限、交易时段、涨跌停、并发覆盖与账本原子性。"""
import math
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import MAX_SINGLE_PCT, PAPER_SLIPPAGE_RATE
from data.database import Database
from data.quote_validation import BEIJING_TZ
from execution.paper_account import PaperAccount


def quote(code="600519", price=10.0, **extra):
    return {"code": code, "price": price, "close_prev": 10.0, "volume": 1000, "up_limit": 11.0, "down_limit": 9.0,
            "timestamp": datetime.now(BEIJING_TZ).isoformat(), **extra}


class PaperAccountTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.paths = os.path.join(folder.name, "account.json"), os.path.join(folder.name, "account.db")
        self.account = PaperAccount(*self.paths)

    def replay(self, side, *args, **kwargs):
        return getattr(self.account, side)(*args, execution_context="replay", **kwargs)

    def test_invalid_input_never_changes_the_book(self):
        cash = self.account.cash
        for price in (0, -1, math.nan, math.inf):
            self.assertIsNone(self.replay("buy", "600519", "甲", price, shares=100))
        for shares in (-100, 50):
            self.assertIsNone(self.replay("buy", "600519", "甲", 10, shares=shares))
        self.assertEqual((self.account.cash, self.account.positions), (cash, {}))
        self.replay("buy", "600519", "甲", 10, shares=200, trade_date="2026-08-03")
        cash = self.account.cash
        for price, shares in ((10, -100), (0, 100), (10, 50), (10, 300)):
            self.assertIsNone(self.replay("sell", "600519", price, shares=shares, trade_date="2026-08-04"))
        self.assertEqual((self.account.cash, self.account.positions["600519"]["shares"]), (cash, 200))

    def test_t_plus_1_and_state_positions_trades_commit_together(self):
        self.assertIsNotNone(self.replay("buy", "600519", "甲", 10, shares=100, trade_date="2026-08-03"))
        self.assertIsNone(self.replay("sell", "600519", 10, shares=100, trade_date="2026-08-03"))
        with Database(self.paths[1]) as db:
            state, trades = db.get_account_state(), db.get_trade_history()
            shares = [r[0] for r in db.conn.execute("SELECT shares FROM positions")]
        self.assertEqual((state["cash"], shares, [t["action"] for t in trades]), (self.account.cash, [100], ["BUY"]))
        self.assertIsNotNone(self.replay("sell", "600519", 10, shares=100, trade_date="2026-08-04"))
        self.assertEqual(PaperAccount(*self.paths).cash, self.account.cash)

    def test_single_position_cap_applies_to_explicit_shares(self):
        cap = self.account.total_assets() * MAX_SINGLE_PCT
        self.replay("buy", "600519", "甲", 50.0, shares=6000)
        self.assertEqual(self.account.positions["600519"]["shares"], int(cap / 50 / 100) * 100)
        self.assertIsNone(self.replay("buy", "603001", "高价股", 5000.0, shares=100))      # 上限内不足 1 手

    def test_paper_fill_needs_quote_slippage_and_respects_price_limits(self):
        self.assertIsNone(self.account.buy("600519", "甲", 10, shares=100))
        trade = self.account.buy("600519", "甲", 10, shares=100, quote=quote(), trade_date="2026-08-03")
        self.assertAlmostEqual(trade["price"], 10 * (1 + PAPER_SLIPPAGE_RATE))
        self.assertIsNone(self.account.buy("000001", "涨停", 11, shares=100, quote=quote("000001", 11.0), prices={"600519": 10}))
        self.assertIsNone(self.account.sell("600519", 9.0, shares=100, quote=quote(price=9.0)))                    # 跌停卖不出

    def test_paper_fill_requires_trading_session(self):
        """生产账户曾在凌晨 05:12 写入 7 笔成交，凭空抬高净值；闸门在账户层，谁都绕不过。"""
        with patch.dict(os.environ):
            os.environ.pop("ALPHAPILOT_ALLOW_OFFSESSION_TRADE", None)
            for status in ("盘前", "午休", "盘后", "休市"):
                with patch("scheduler.market_calendar.get_market_status", return_value=status):
                    self.assertIsNone(self.account.buy("600519", "甲", 10, shares=100, quote=quote()), status)
            with patch("scheduler.market_calendar.get_market_status", return_value="盘中"):
                self.assertIsNotNone(self.account.buy("600519", "甲", 10, shares=100, quote=quote()))

    def test_pause_switch_blocks_fills(self):
        from scheduler.control import pause_auto_trader, resume_auto_trader
        path = os.path.join(os.path.dirname(self.paths[0]), "auto_control.json")
        pause_auto_trader("人工", control_file=path)
        self.assertIsNone(self.account.buy("600519", "甲", 10, shares=100, quote=quote()))
        resume_auto_trader(control_file=path)
        self.assertIsNotNone(self.account.buy("600519", "甲", 10, shares=100, quote=quote()))

    def test_stale_copy_cannot_overwrite_a_newer_trade(self):
        stale = PaperAccount(*self.paths)
        self.replay("buy", "600519", "甲", 10, shares=100)
        self.assertIsNone(stale.buy("000001", "过期账户", 10, shares=100, execution_context="replay"))
        with Database(self.paths[1], readonly=True) as db:
            self.assertEqual((set(db.get_account_state()["positions"]), len(db.get_trade_history())), ({"600519"}, 1))

    def test_readonly_account_neither_initializes_nor_trades(self):
        with self.assertRaises(OSError):
            PaperAccount(self.paths[0], self.paths[1] + ".absent", read_only=True)
        self.assertFalse(os.path.exists(self.paths[1] + ".absent"))
        self.assertIsNone(PaperAccount(*self.paths, read_only=True).buy("600519", "甲", 10, shares=100, execution_context="replay"))


if __name__ == "__main__":
    unittest.main()
