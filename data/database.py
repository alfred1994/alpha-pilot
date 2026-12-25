"""纸面账户的 SQLite 持久化：账户状态、持仓投影与成交记录在同一事务内提交，并用版本号防止并发覆盖。"""
import sqlite3
import json
import os
import logging
from datetime import datetime
from typing import Dict, List, Optional
from contextlib import nullcontext
from scheduler.persistence import json_file_lock

logger = logging.getLogger("data.database")

_UNSET_VERSION = object()


class AccountStateConflict(RuntimeError):
    """另一个写入方已更新账户；调用方必须重载后重新评估交易。"""


class Database:
    """用法：with Database(path) as db: db.get_account_state()"""

    SCHEMA_VERSION = 3

    def __init__(self, db_path: str, readonly: bool = False):
        self.db_path = db_path
        self.readonly = readonly
        self._conn = None

    def __enter__(self):
        if not self.readonly:
            self._ensure_dir()
        # WAL 模式切换与首次 DDL 也需要进程间串行；SQLite 的 busy_timeout
        # 无法保证并发 PRAGMA journal_mode=WAL 在全新库上不报 database is locked。
        schema_lock = nullcontext() if self.readonly else json_file_lock(os.path.abspath(self.db_path), timeout=30)
        with schema_lock:
            if self.readonly:
                from pathlib import Path
                if not Path(self.db_path).is_file():
                    raise FileNotFoundError(f"只读数据库不存在: {self.db_path}")
                self._conn = sqlite3.connect(Path(self.db_path).resolve().as_uri() + "?mode=ro", uri=True)
            else:
                self._conn = sqlite3.connect(self.db_path, timeout=30)
            self._conn.row_factory = sqlite3.Row
            try:
                if self.readonly:
                    self._conn.execute("PRAGMA query_only=ON")
                else:
                    self._conn.execute("PRAGMA busy_timeout=30000")
                    if self._conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                        self._conn.execute("PRAGMA journal_mode=WAL")
                    self._conn.execute("PRAGMA foreign_keys=ON")
                    if self._conn.execute("PRAGMA user_version").fetchone()[0] < self.SCHEMA_VERSION:
                        self._conn.execute("BEGIN IMMEDIATE")
                        if self._conn.execute("PRAGMA user_version").fetchone()[0] < self.SCHEMA_VERSION:
                            self._init_tables()
                        else:
                            self._conn.commit()
            except Exception:
                self._conn.close()
                self._conn = None
                raise
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._conn:
            if exc_type:
                self._conn.rollback()
            elif not self.readonly:
                self._conn.commit()
            self._conn.close()
            self._conn = None
        return False

    def _ensure_dir(self):
        """确保数据库目录存在"""
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)

    @property
    def conn(self):
        """获取当前连接（需在 with 块内使用）"""
        if self._conn is None:
            raise RuntimeError("Database 未初始化，请使用 with Database() as db: 方式调用")
        return self._conn

    def _init_tables(self):
        """初始化所有表结构"""
        c = self.conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS trades (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                code          TEXT NOT NULL,
                name          TEXT,
                action        TEXT NOT NULL,
                price         REAL,
                shares        INTEGER,
                amount        REAL,
                commission    REAL DEFAULT 0,
                reason        TEXT,
                signal_score  REAL,
                signal_detail TEXT,
                market_regime TEXT,
                dimensions    TEXT,
                pnl           REAL,
                pnl_pct       REAL,
                created_at    TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS positions (
                code               TEXT PRIMARY KEY,
                name               TEXT,
                shares             INTEGER,
                buy_price          REAL,
                buy_date           TEXT,
                cost               REAL,
                highest_price      REAL,
                current_price      REAL,
                price_updated_at   TEXT,
                allow_t0           INTEGER NOT NULL DEFAULT 0,
                atr_at_buy         REAL,
                market_regime_at_buy TEXT,
                trade_unit         INTEGER DEFAULT 100
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS account_state (
                id              INTEGER PRIMARY KEY CHECK (id = 1),
                initial_capital REAL,
                cash            REAL,
                total_assets    REAL,
                position_count  INTEGER,
                positions       TEXT,
                updated_at      TEXT DEFAULT CURRENT_TIMESTAMP,
                version         INTEGER NOT NULL DEFAULT 0
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_trades_code ON trades(code)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_trades_created ON trades(created_at)")
        self.conn.execute(f"PRAGMA user_version={self.SCHEMA_VERSION}")
        self.conn.commit()

    def _write_account_state(self, cursor, state: Dict):
        """在调用方控制的事务内写入账户快照。"""
        positions = state.get("positions", {}) or {}
        total_assets = state.get("total_assets")
        if total_assets is None:
            market_value = sum(
                (pos.get("current_price") or pos.get("buy_price") or 0) * pos.get("shares", 0)
                for pos in positions.values()
                if isinstance(pos, dict)
            )
            total_assets = state.get("cash", 0) + market_value
        row = cursor.execute("SELECT version FROM account_state WHERE id=1").fetchone()
        current_version = int(row[0]) if row else None
        expected_version = state.get("_expected_version", _UNSET_VERSION)
        if expected_version is not _UNSET_VERSION and expected_version != current_version:
            raise AccountStateConflict(
                f"账户状态版本冲突: expected={expected_version}, current={current_version}"
            )
        next_version = (current_version + 1) if current_version is not None else 0
        cursor.execute("""
            INSERT INTO account_state
            (id, initial_capital, cash, total_assets, position_count, positions, updated_at, version)
            VALUES (1, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                initial_capital=excluded.initial_capital,
                cash=excluded.cash,
                total_assets=excluded.total_assets,
                position_count=excluded.position_count,
                positions=excluded.positions,
                updated_at=excluded.updated_at,
                version=excluded.version
        """, (
            state.get("initial_capital", 0),
            state.get("cash", 0),
            total_assets,
            len(positions),
            json.dumps(positions, ensure_ascii=False),
            state.get("updated_at", datetime.now().isoformat()),
            next_version,
        ))
        return next_version

    @staticmethod
    def _replace_positions(cursor, positions: Dict[str, Dict]):
        """以账户快照重建持仓投影，保持账户和持仓表同一事务提交。"""
        cursor.execute("DELETE FROM positions")
        for code, pos in positions.items():
            cursor.execute("""
                INSERT INTO positions
                (code, name, shares, buy_price, buy_date, cost,
                 highest_price, current_price, price_updated_at, allow_t0,
                 atr_at_buy, market_regime_at_buy, trade_unit)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                code,
                pos.get("name", ""),
                pos.get("shares", 0),
                pos.get("buy_price", 0),
                pos.get("buy_date", ""),
                pos.get("cost", 0),
                pos.get("highest_price", 0),
                pos.get("current_price") or pos.get("buy_price", 0),
                pos.get("price_updated_at"),
                int(bool(pos.get("allow_t0", False))),
                pos.get("atr_at_buy"),
                pos.get("market_regime_at_buy", ""),
                pos.get("trade_unit", 100),
            ))

    @staticmethod
    def _insert_trade(cursor, trade: Dict) -> int:
        """在调用方控制的事务内写入成交记录。"""
        cursor.execute("""
            INSERT INTO trades
            (code, name, action, price, shares, amount, commission,
             reason, signal_score, signal_detail, market_regime, dimensions, pnl, pnl_pct, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            trade.get("code", ""),
            trade.get("name", ""),
            trade.get("action", ""),
            trade.get("price", 0),
            trade.get("shares", 0),
            trade.get("amount", 0),
            trade.get("commission", 0),
            trade.get("reason", ""),
            trade.get("signal_score"),
            trade.get("signal_detail"),
            trade.get("market_regime"),
            trade.get("dimensions"),
            trade.get("pnl"),
            trade.get("pnl_pct"),
            trade.get("timestamp", trade.get("created_at", datetime.now().isoformat())),
        ))
        return cursor.lastrowid

    def save_account_snapshot(self, state: Dict):
        """原子同步账户快照和持仓投影，不产生交易记录。"""
        cursor = self.conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            version = self._write_account_state(cursor, state)
            self._replace_positions(cursor, state.get("positions", {}) or {})
        except Exception:
            self.conn.rollback()
            raise
        else:
            self.conn.commit()
            return version

    def record_account_transaction(self, state: Dict, trade: Dict,
                                   return_version: bool = False):
        """原子写入账户、持仓和成交，三者不会出现半成功状态。"""
        cursor = self.conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            version = self._write_account_state(cursor, state)
            self._replace_positions(cursor, state.get("positions", {}) or {})
            trade_id = self._insert_trade(cursor, trade)
        except Exception:
            self.conn.rollback()
            raise
        else:
            self.conn.commit()
            return (trade_id, version) if return_version else trade_id

    def get_account_state(self) -> Optional[Dict]:
        """
        统一接口：读取模拟账户状态

        Returns:
            账户状态 dict，不存在则返回 None
        """
        c = self.conn.cursor()
        c.execute("SELECT * FROM account_state WHERE id = 1")
        row = c.fetchone()
        if not row:
            return None
        item = dict(row)
        try:
            item["positions"] = json.loads(item.get("positions") or "{}")
        except json.JSONDecodeError:
            item["positions"] = {}
        return item

    def get_trade_history(self, limit: int = 50) -> List[Dict]:
        """最近的成交记录，新的在前。"""
        rows = self.conn.execute("SELECT * FROM trades ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]
