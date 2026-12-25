"""进程间状态：单实例锁、JSON 跨进程原子更新、暂停开关读坏时按暂停处理。"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent.lock import InstanceLock, InstanceLockError
from scheduler.control import is_auto_paused
from scheduler.persistence import update_json


class ProcessStateTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "state.json")

    def test_lock_blocks_second_instance_and_recovers_stale_one(self):
        lock = InstanceLock(self.path, stale_after=60).acquire()
        with self.assertRaises(InstanceLockError):
            InstanceLock(self.path, stale_after=60).acquire()
        os.utime(self.path, (time.time() - 30,) * 2)
        lock.heartbeat()
        self.assertLess(time.time() - os.path.getmtime(self.path), 10)
        lock.release()
        self.assertFalse(os.path.exists(self.path))
        with open(self.path, "w", encoding="utf-8") as f:
            f.write('{"pid": 999999, "token": "stale"}')
        os.utime(self.path, (time.time() - 120,) * 2)
        InstanceLock(self.path, stale_after=60).acquire().release()
        self.assertFalse(os.path.exists(self.path))

    @unittest.skipIf(os.name == "nt", "Windows 不能用信号 0 探测进程")
    def test_lock_of_a_dead_process_is_recovered_immediately(self):
        dead = subprocess.Popen([sys.executable, "-c", ""])
        dead.wait()
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"pid": dead.pid, "token": "x"}, f)
        InstanceLock(self.path, stale_after=600).acquire().release()

    def test_json_updates_merge_across_processes(self):
        update_json(self.path, lambda _: {"counter": 0})
        code = ("from scheduler.persistence import update_json; import sys; "
                "[update_json(sys.argv[1], lambda old: {'counter': old['counter'] + 1}) for _ in range(20)]")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        workers = [subprocess.Popen([sys.executable, "-c", code, self.path], cwd=root) for _ in range(3)]
        self.assertEqual([w.wait(timeout=100) for w in workers], [0, 0, 0])
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["counter"], 60)

    def test_unreadable_control_file_means_paused(self):
        self.assertFalse(is_auto_paused(self.path))
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{")
        self.assertTrue(is_auto_paused(self.path))


if __name__ == "__main__":
    unittest.main()
