"""备份：可还原、按库轮换、损坏的库报错且不挤掉旧备份。"""
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from data import db_maintenance as dm


class DbMaintenanceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root, self.backups = folder.name, os.path.join(folder.name, "backups")
        self.db = os.path.join(self.root, "a.db")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE t (x)")
            conn.execute("INSERT INTO t VALUES (42)")
            conn.commit()

    def test_backup_is_restorable_and_rotated_per_database(self):
        os.makedirs(self.backups)
        for i in range(9):
            open(os.path.join(self.backups, f"a_2020010{i}_000000.db"), "w").close()
        open(os.path.join(self.backups, "b_20200101_000000.db"), "w").close()
        out = dm.run_db_maintenance({"a": self.db, "b": os.path.join(self.root, "none.db")}, self.backups)
        self.assertEqual((out["errors"], out["databases"]["b"]["status"]), ([], "missing"))
        with closing(sqlite3.connect(out["databases"]["a"]["backup"])) as conn:
            self.assertEqual(conn.execute("SELECT x FROM t").fetchone(), (42,))
        names = os.listdir(self.backups)
        self.assertEqual((sum(n.startswith("a_") for n in names), sum(n.startswith("b_") for n in names)), (dm.BACKUP_KEEP_COUNT, 1))

    def test_corrupt_database_is_an_error_and_not_backed_up(self):
        with open(self.db, "wb") as f:
            f.write(b"not a database" * 100)
        out = dm.run_db_maintenance({"a": self.db}, self.backups)
        self.assertEqual((len(out["errors"]), out["databases"]["a"]["status"], os.path.exists(self.backups)), (1, "corrupt", False))

    def test_default_set_covers_every_ledger(self):
        with patch.dict(os.environ, {"AGENT_DB": self.db}):
            self.assertEqual(set(dm.databases()), {"ai_agent", "workspace", "lottery"})
            self.assertEqual(dm.databases()["ai_agent"], os.path.abspath(self.db))


if __name__ == "__main__":
    unittest.main()
