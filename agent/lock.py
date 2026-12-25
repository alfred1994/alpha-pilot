"""单实例锁：同一账户只允许一个长驻循环；锁文件的修改时间同时就是心跳，健康检查据此判断进程是否存活。"""
import json
import logging
import os
import time

from scheduler.market_calendar import _now_bj

logger = logging.getLogger("agent.lock")


class InstanceLockError(RuntimeError):
    """另一个实例已在运行"""


class InstanceLock:
    """锁文件单实例锁；超过 stale_after 秒没有心跳的锁视为崩溃残留，自动回收。"""

    def __init__(self, lock_file: str, stale_after: int):
        self.lock_file = lock_file
        self.stale_after = stale_after
        self.token = f"{os.getpid()}-{time.time():.6f}"
        self.acquired = False

    def _payload(self) -> dict:
        return {
            "pid": os.getpid(),
            "token": self.token,
            "updated_at": _now_bj().isoformat(),
        }

    def _read_payload(self) -> dict:
        try:
            with open(self.lock_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _is_stale(self) -> bool:
        if os.name == "posix":        # 被强杀后锁会残留；进程已不存在就立即回收，不必干等 stale_after
            try:
                os.kill(int(self._read_payload().get("pid") or 0) or os.getpid(), 0)
            except ProcessLookupError:
                return True
            except (PermissionError, ValueError, TypeError):
                pass
        try:
            age = time.time() - os.path.getmtime(self.lock_file)
            return age > self.stale_after
        except OSError:
            return True

    def _write_payload_fd(self, fd):
        data = json.dumps(self._payload(), ensure_ascii=False, indent=2).encode("utf-8")
        os.write(fd, data)

    def acquire(self):
        os.makedirs(os.path.dirname(self.lock_file), exist_ok=True)
        while True:
            try:
                fd = os.open(self.lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    self._write_payload_fd(fd)
                finally:
                    os.close(fd)
                self.acquired = True
                return self
            except FileExistsError:
                payload = self._read_payload()
                if self._is_stale():
                    try:
                        os.remove(self.lock_file)
                        logger.warning(f"实例锁已过期，回收: {payload}")
                        continue
                    except OSError:
                        pass
                raise InstanceLockError(
                    f"AI 交易员可能已在运行 lock={self.lock_file} pid={payload.get('pid')}"
                )

    def heartbeat(self):
        if not self.acquired:
            return
        tmp_file = self.lock_file + ".heartbeat"
        try:
            # 先写入临时文件，避免写入过程中锁文件处于不完整状态
            data = json.dumps(self._payload(), ensure_ascii=False, indent=2)
            fd = os.open(tmp_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
            try:
                os.write(fd, data.encode("utf-8"))
            finally:
                os.close(fd)
            # 原子替换锁文件（POSIX rename保证原子性）
            if not os.path.exists(self.lock_file):
                logger.info("实例锁已被释放，跳过本次心跳")
                return
            os.replace(tmp_file, self.lock_file)
            # 替换后验证token，检测是否被其他进程抢占
            payload = self._read_payload()
            if payload.get("token") != self.token:
                logger.warning("实例锁已被其他进程接管，停止刷新心跳")
                self.acquired = False
        except FileNotFoundError:
            # 释放与心跳并发时锁文件可能已被正常删除，不视为故障。
            logger.info("实例锁已不存在，停止刷新心跳")
            self.acquired = False
        except Exception as e:
            logger.warning(f"实例锁心跳失败: {e}")
        finally:
            try:
                os.remove(tmp_file)
            except OSError:
                pass

    def release(self):
        if not self.acquired:
            return
        try:
            payload = self._read_payload()
            if payload.get("token") == self.token and os.path.exists(self.lock_file):
                os.remove(self.lock_file)
        except Exception as e:
            logger.warning(f"实例锁释放失败: {e}")
        finally:
            self.acquired = False

    def __enter__(self):
        return self.acquire()

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()
        return False
