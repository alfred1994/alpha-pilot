"""AI 交易员日志库：决策、订单、退出计划、每日快照、事后评估、每日复盘与经验手册。

与 PaperAccount 共用同一个 SQLite 文件（data/ai_agent.db），表名都带 agent_ 前缀；
建表全部 IF NOT EXISTS，重复运行幂等，不触碰 PaperAccount 使用的 user_version。
"""
import json
import os
import sqlite3
from contextlib import closing
from typing import Dict, List, Optional

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS agent_decisions (
        id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, ts TEXT NOT NULL, trade_date TEXT NOT NULL,
        trigger TEXT, status TEXT NOT NULL, dry_run INTEGER NOT NULL DEFAULT 0,
        obs_hash TEXT, obs_snapshot TEXT, raw_response TEXT, parsed TEXT, guard_result TEXT,
        model TEXT, latency_ms INTEGER, prompt_tokens INTEGER, completion_tokens INTEGER, error TEXT)""",
    "CREATE INDEX IF NOT EXISTS idx_agent_decisions_ts ON agent_decisions(agent_id, ts)",
    """CREATE TABLE IF NOT EXISTS agent_orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT, decision_id TEXT NOT NULL, agent_id TEXT NOT NULL,
        ts TEXT NOT NULL, code TEXT NOT NULL, name TEXT, side TEXT NOT NULL,
        status TEXT NOT NULL, reason TEXT, requested TEXT,
        shares INTEGER, price REAL, amount REAL, pnl_pct REAL,
        UNIQUE (decision_id, code, side))""",
    """CREATE TABLE IF NOT EXISTS agent_plans (
        agent_id TEXT NOT NULL, code TEXT NOT NULL, stop_loss REAL, take_profit REAL,
        invalidation TEXT, thesis TEXT, horizon_days INTEGER, confidence REAL,
        decision_id TEXT, updated_at TEXT, PRIMARY KEY (agent_id, code))""",
    """CREATE TABLE IF NOT EXISTS agent_snapshots (
        agent_id TEXT NOT NULL, date TEXT NOT NULL, total_assets REAL, cash REAL, exposure REAL,
        position_count INTEGER, hs300_close REAL, created_at TEXT,
        PRIMARY KEY (agent_id, date))""",
    """CREATE TABLE IF NOT EXISTS agent_playbook (
        id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT NOT NULL, created TEXT NOT NULL,
        text TEXT NOT NULL, evidence TEXT, falsification TEXT,
        status TEXT NOT NULL DEFAULT 'active', expires TEXT, verified INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS agent_outcomes (
        agent_id TEXT NOT NULL, order_id INTEGER NOT NULL, horizon INTEGER NOT NULL,
        code TEXT NOT NULL, side TEXT NOT NULL, trade_date TEXT NOT NULL, eval_date TEXT NOT NULL,
        ret_pct REAL, hs300_ret_pct REAL, pool_ret_pct REAL, plan_hit TEXT, plan_day INTEGER,
        PRIMARY KEY (agent_id, order_id, horizon))""",
    """CREATE TABLE IF NOT EXISTS agent_reflections (
        agent_id TEXT NOT NULL, trade_date TEXT NOT NULL, status TEXT NOT NULL, summary TEXT, prompt TEXT,
        raw_response TEXT, parsed TEXT, model TEXT, prompt_tokens INTEGER, completion_tokens INTEGER,
        error TEXT, attempts INTEGER NOT NULL DEFAULT 1, created_at TEXT,
        PRIMARY KEY (agent_id, trade_date))""",
    """CREATE TABLE IF NOT EXISTS agent_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT NOT NULL, ts TEXT NOT NULL,
        kind TEXT NOT NULL, detail TEXT)""",
    "CREATE INDEX IF NOT EXISTS idx_agent_events_kind ON agent_events(agent_id, kind, ts)",
    """CREATE TABLE IF NOT EXISTS agent_meta (
        agent_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT, PRIMARY KEY (agent_id, key))""",
)


def _j(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


class AgentStore:
    def __init__(self, db_path: str, agent_id: str, readonly: bool = False):
        self.db_path, self.agent_id, self.readonly = db_path, agent_id, readonly
        if readonly:
            return
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        with closing(self._connect()) as conn:
            for statement in SCHEMA:
                conn.execute(statement)
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        conn = (sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=30) if self.readonly
                else sqlite3.connect(self.db_path, timeout=30))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _run(self, sql: str, params: tuple = ()) -> int:
        with closing(self._connect()) as conn:
            cur = conn.execute(sql, params)
            conn.commit()
            return cur.rowcount

    def _all(self, sql: str, params: tuple = ()) -> List[dict]:
        with closing(self._connect()) as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def _one(self, sql: str, params: tuple = ()) -> Optional[dict]:
        rows = self._all(sql, params)
        return rows[0] if rows else None

    # ── meta ────────────────────────────────────────────────────────
    def get_meta(self, key: str, default=None):
        row = self._one("SELECT value FROM agent_meta WHERE agent_id=? AND key=?", (self.agent_id, key))
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except (TypeError, ValueError):
            return default

    def set_meta(self, key: str, value):
        self._run("INSERT OR REPLACE INTO agent_meta (agent_id, key, value) VALUES (?,?,?)",
                  (self.agent_id, key, _j(value)))

    # ── 决策 ─────────────────────────────────────────────────────────
    def begin_decision(self, decision_id: str, *, ts: str, trade_date: str, trigger: str, dry_run: bool) -> bool:
        """同一 decision_id 只能开始一次；已存在返回 False（重启/重复触发不会重复决策）。"""
        return self._run(
            "INSERT OR IGNORE INTO agent_decisions (id, agent_id, ts, trade_date, trigger, status, dry_run) "
            "VALUES (?,?,?,?,?,'started',?)",
            (decision_id, self.agent_id, ts, trade_date, trigger, int(dry_run))) == 1

    def update_decision(self, decision_id: str, **fields):
        for key in ("obs_snapshot", "parsed", "guard_result"):
            if key in fields and not isinstance(fields[key], str):
                fields[key] = _j(fields[key])
        cols = ", ".join(f"{k}=?" for k in fields)
        self._run(f"UPDATE agent_decisions SET {cols} WHERE id=? AND agent_id=?",
                  (*fields.values(), decision_id, self.agent_id))

    def get_decision(self, decision_id: str) -> Optional[dict]:
        return self._one("SELECT * FROM agent_decisions WHERE id=? AND agent_id=?", (decision_id, self.agent_id))

    def last_decision(self, *, include_dry_run: bool = False) -> Optional[dict]:
        extra = "" if include_dry_run else " AND dry_run=0"
        return self._one(f"SELECT * FROM agent_decisions WHERE agent_id=?{extra} AND status IN ('done','no_trade') "
                         "ORDER BY ts DESC LIMIT 1", (self.agent_id,))

    def last_decision_ts(self) -> Optional[str]:
        """防抖基准：含失败/无交易的真实（非 dry-run）决策，因为它们同样花了一次模型调用。"""
        row = self._one("SELECT MAX(ts) AS ts FROM agent_decisions WHERE agent_id=? AND dry_run=0", (self.agent_id,))
        return row["ts"] if row else None

    def decisions_on(self, trade_date: str) -> List[dict]:
        return self._all("SELECT id, ts, trigger, parsed FROM agent_decisions WHERE agent_id=? AND trade_date=? AND dry_run=0 "
                         "AND status='done' ORDER BY ts", (self.agent_id, trade_date))

    def recent_decisions(self, limit: int) -> List[dict]:
        return self._all("SELECT id, ts, trigger, parsed, status FROM agent_decisions WHERE agent_id=? AND dry_run=0 "
                         "AND status='done' ORDER BY ts DESC LIMIT ?", (self.agent_id, limit))

    # ── 订单 ─────────────────────────────────────────────────────────
    def begin_order(self, decision_id: str, code: str, side: str, *, ts: str, name: str, requested: dict,
                    shares: int, price: float, reason: str = "") -> bool:
        """写入 submitted 占位；同键已有 filled/submitted 返回 False，failed 的可重试（退出计划逐 tick 重试）。"""
        with closing(self._connect()) as conn:
            cur = conn.execute(
                "INSERT INTO agent_orders (decision_id, agent_id, ts, code, name, side, status, reason, requested, shares, price) "
                "VALUES (?,?,?,?,?,?, 'submitted', ?,?,?,?) "
                "ON CONFLICT(decision_id, code, side) DO UPDATE SET status='submitted', ts=excluded.ts, "
                "reason=excluded.reason, shares=excluded.shares, price=excluded.price "
                "WHERE agent_orders.status='failed'",
                (decision_id, self.agent_id, ts, code, name, side, reason, _j(requested), shares, price))
            conn.commit()
            return cur.rowcount == 1

    def finish_order(self, decision_id: str, code: str, side: str, *, status: str, reason: str = None,
                     shares: int = None, price: float = None, amount: float = None, pnl_pct: float = None):
        self._run("UPDATE agent_orders SET status=?, reason=COALESCE(?, reason), shares=COALESCE(?, shares), "
                  "price=COALESCE(?, price), amount=?, pnl_pct=? WHERE decision_id=? AND code=? AND side=? AND agent_id=?",
                  (status, reason, shares, price, amount, pnl_pct, decision_id, code, side, self.agent_id))

    def record_rejection(self, decision_id: str, code: str, side: str, *, ts: str, name: str, requested: dict,
                         status: str, reason: str, shares: int = None):
        """护栏拒绝 / 裁剪记录；下一轮观察会回喂原因。"""
        self._run("INSERT OR IGNORE INTO agent_orders (decision_id, agent_id, ts, code, name, side, status, reason, requested, shares) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (decision_id, self.agent_id, ts, code, name, side, status, reason, _j(requested), shares))

    def orders_of(self, decision_id: str) -> List[dict]:
        return self._all("SELECT * FROM agent_orders WHERE decision_id=? AND agent_id=? ORDER BY id", (decision_id, self.agent_id))

    def orders_on(self, trade_date: str) -> List[dict]:
        """当日真实决策与系统退出的成交/拒绝/失败订单（排除 dry-run 决策留下的拒绝记录）。"""
        return self._all(
            "SELECT * FROM agent_orders WHERE agent_id=? AND substr(ts,1,10)=? AND status IN ('filled','rejected','failed') "
            "AND (decision_id LIKE 'exit:%' OR decision_id IN (SELECT id FROM agent_decisions WHERE agent_id=? AND dry_run=0)) "
            "ORDER BY id", (self.agent_id, trade_date, self.agent_id))

    def pending_orders(self) -> List[dict]:
        return self._all("SELECT * FROM agent_orders WHERE agent_id=? AND status='submitted'", (self.agent_id,))

    def known_order_keys(self) -> set:
        return {(r["decision_id"], r["code"], r["side"]) for r in self._all(
            "SELECT decision_id, code, side FROM agent_orders WHERE agent_id=?", (self.agent_id,))}

    def day_order_stats(self, trade_date: str) -> Dict[str, float]:
        """当日真实（非 dry-run）已成交买单数、买入额，用于换手/次数护栏。"""
        row = self._one(
            "SELECT COUNT(*) AS buys, COALESCE(SUM(o.amount), 0) AS buy_amount FROM agent_orders o "
            "JOIN agent_decisions d ON d.id=o.decision_id AND d.agent_id=o.agent_id "
            "WHERE o.agent_id=? AND o.side='buy' AND o.status='filled' AND d.trade_date=? AND d.dry_run=0",
            (self.agent_id, trade_date))
        return {"buys": int(row["buys"]), "buy_amount": float(row["buy_amount"])}

    def last_round_feedback(self) -> List[dict]:
        """上一轮被护栏拒绝/裁剪的订单（原因回喂模型）；裁剪单的 reason 记录裁剪说明，未裁剪的为空。"""
        last = self.last_decision()
        if not last:
            return []
        return [o for o in self.orders_of(last["id"]) if o["status"] == "rejected" or o["reason"]]

    # ── 退出计划 ──────────────────────────────────────────────────────
    def upsert_plan(self, code: str, plan: dict, decision_id: str, ts: str):
        self._run(
            "INSERT OR REPLACE INTO agent_plans (agent_id, code, stop_loss, take_profit, invalidation, thesis, "
            "horizon_days, confidence, decision_id, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (self.agent_id, code, plan.get("stop_loss_price"), plan.get("take_profit_price"),
             plan.get("invalidation"), plan.get("thesis"), plan.get("horizon_days"), plan.get("confidence"),
             decision_id, ts))

    def plans(self) -> Dict[str, dict]:
        return {r["code"]: r for r in self._all("SELECT * FROM agent_plans WHERE agent_id=?", (self.agent_id,))}

    def delete_plan(self, code: str):
        self._run("DELETE FROM agent_plans WHERE agent_id=? AND code=?", (self.agent_id, code))

    # ── 快照 / 事件 / 手册 ────────────────────────────────────────────
    def upsert_snapshot(self, date: str, **values):
        self._run(
            "INSERT OR REPLACE INTO agent_snapshots (agent_id, date, total_assets, cash, exposure, position_count, "
            "hs300_close, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (self.agent_id, date, values.get("total_assets"), values.get("cash"), values.get("exposure"),
             values.get("position_count"), values.get("hs300_close"), values.get("created_at")))

    def last_snapshot_before(self, date: str) -> Optional[dict]:
        return self._one("SELECT * FROM agent_snapshots WHERE agent_id=? AND date<? ORDER BY date DESC LIMIT 1",
                         (self.agent_id, date))

    def snapshot(self, date: str) -> Optional[dict]:
        return self._one("SELECT * FROM agent_snapshots WHERE agent_id=? AND date=?", (self.agent_id, date))

    def first_snapshot(self) -> Optional[dict]:
        return self._one("SELECT * FROM agent_snapshots WHERE agent_id=? ORDER BY date LIMIT 1", (self.agent_id,))

    def has_snapshot(self, date: str) -> bool:
        return self._one("SELECT 1 AS x FROM agent_snapshots WHERE agent_id=? AND date=?", (self.agent_id, date)) is not None

    def add_event(self, kind: str, detail: dict, ts: str):
        self._run("INSERT INTO agent_events (agent_id, ts, kind, detail) VALUES (?,?,?,?)",
                  (self.agent_id, ts, kind, _j(detail)))

    def events_since(self, ts: str, kinds: tuple) -> List[dict]:
        marks = ",".join("?" * len(kinds))
        return self._all(f"SELECT * FROM agent_events WHERE agent_id=? AND ts>? AND kind IN ({marks}) ORDER BY ts",
                         (self.agent_id, ts or "", *kinds))

    def has_event_on(self, kind: str, date: str) -> bool:
        return self._one("SELECT 1 AS x FROM agent_events WHERE agent_id=? AND kind=? AND ts>=?",
                         (self.agent_id, kind, date)) is not None

    def active_playbook(self, now: str, limit: int = 10) -> List[dict]:
        """盘中提示词用的经验：只含通过历史回验的。未验证的只在复盘里出现。"""
        return self._all(
            "SELECT id, created, text, evidence, falsification, expires FROM agent_playbook WHERE agent_id=? AND status='active' "
            "AND verified=1 AND (expires IS NULL OR expires='' OR expires>?) ORDER BY id DESC LIMIT ?", (self.agent_id, now, limit))

    # ── 事后评估 ──────────────────────────────────────────────────────
    def filled_orders(self, since_date: str) -> List[dict]:
        return self._all("SELECT * FROM agent_orders WHERE agent_id=? AND status='filled' AND ts>=? ORDER BY id",
                         (self.agent_id, since_date))

    def outcome_keys(self) -> set:
        return {(r["order_id"], r["horizon"]) for r in self._all(
            "SELECT order_id, horizon FROM agent_outcomes WHERE agent_id=?", (self.agent_id,))}

    def save_outcomes(self, rows: List[dict]):
        with closing(self._connect()) as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO agent_outcomes (agent_id, order_id, horizon, code, side, trade_date, eval_date, "
                "ret_pct, hs300_ret_pct, pool_ret_pct, plan_hit, plan_day) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                [(self.agent_id, r["order_id"], r["horizon"], r["code"], r["side"], r["trade_date"], r["eval_date"],
                  r["ret_pct"], r["hs300_ret_pct"], r.get("pool_ret_pct"), r.get("plan_hit"), r.get("plan_day")) for r in rows])
            conn.commit()

    def outcomes_between(self, after: str, upto: str) -> List[dict]:
        """eval_date 落在 (after, upto] 内的评估，即上次复盘之后新成熟的那些。"""
        return self._all("SELECT * FROM agent_outcomes WHERE agent_id=? AND eval_date>? AND eval_date<=? "
                         "ORDER BY eval_date, order_id, horizon", (self.agent_id, after or "", upto))

    # ── 每日复盘 ──────────────────────────────────────────────────────
    def reflection(self, trade_date: str) -> Optional[dict]:
        return self._one("SELECT * FROM agent_reflections WHERE agent_id=? AND trade_date=?", (self.agent_id, trade_date))

    def last_reflection(self, before: str) -> Optional[dict]:
        return self._one("SELECT * FROM agent_reflections WHERE agent_id=? AND status='done' AND trade_date<? "
                         "ORDER BY trade_date DESC LIMIT 1", (self.agent_id, before))

    def playbook_all_active(self) -> List[dict]:
        """所有 status=active 的经验（含已过期但尚未标记的），复盘时用来判断与清理。"""
        return self._all("SELECT id, created, text, evidence, falsification, expires, verified FROM agent_playbook "
                         "WHERE agent_id=? AND status='active' ORDER BY id", (self.agent_id,))

    def save_reflection(self, trade_date: str, row: dict, playbook: dict = None) -> List[int]:
        """复盘行与手册变更在同一个事务里提交：要么全部生效，要么都不动。

        playbook = {"changes": [(id, {列: 值})], "lessons": [{created, text, evidence, falsification, expires, verified}]}；
        为 None（失败/干跑之外的写入）时不碰手册，也不做过期标记。返回新经验的 id。
        """
        ids = []
        with closing(self._connect()) as conn:
            if playbook is not None:
                conn.execute("UPDATE agent_playbook SET status='expired' WHERE agent_id=? AND status='active' "
                             "AND expires IS NOT NULL AND expires<>'' AND expires<=?", (self.agent_id, trade_date))
                for pid, cols in playbook["changes"]:
                    conn.execute(f"UPDATE agent_playbook SET {', '.join(f'{k}=?' for k in cols)} WHERE id=? AND agent_id=?",
                                 (*cols.values(), pid, self.agent_id))
                for lesson in playbook["lessons"]:
                    cur = conn.execute("INSERT INTO agent_playbook (agent_id, created, text, evidence, falsification, expires, verified) "
                                       "VALUES (?,?,?,?,?,?,?)", (self.agent_id, lesson["created"], lesson["text"], lesson["evidence"],
                                                                  lesson["falsification"], lesson["expires"], int(lesson["verified"])))
                    ids.append(cur.lastrowid)
            if row.get("parsed") is not None and not isinstance(row["parsed"], str):
                row = {**row, "parsed": _j(row["parsed"])}
            cols = ("status", "summary", "prompt", "raw_response", "parsed", "model", "prompt_tokens", "completion_tokens",
                    "error", "attempts", "created_at")
            conn.execute(f"INSERT OR REPLACE INTO agent_reflections (agent_id, trade_date, {', '.join(cols)}) "
                         f"VALUES (?,?,{','.join('?' * len(cols))})", (self.agent_id, trade_date, *(row.get(c) for c in cols)))
            conn.commit()
        return ids
