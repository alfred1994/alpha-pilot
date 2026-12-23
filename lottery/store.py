"""体彩纸面账本存储：``data/lottery.db``（``LOTTERY_DB`` 可覆盖），与交易主库分离。

- ``snapshots``：每次抓取的竞彩与国际盘口快照，只追加；
- ``games``：每场比赛的赛程、状态、比分与开赛前最后一次国际线（收盘近似）；
- ``picks``：纸面注单，同一 (销售日, 主, 客, 策略, 玩法) 只记第一次决定，之后不改写；
  结算只补结果字段；出单时的伤停标签与名单一并写入；
- ``tickets``：主信号研究票。开了单关的是单关，没开的是 2 串 1 或 3 串 1；同一天同一策略只记第一次；
- ``injury_reports``：每支球队的伤停名单，只在名单（球员/状态/部位）变化时追加一条；
- ``runs``：定时任务运行记录，供健康页使用。
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from config import DATA_DIR
from lottery import injuries as injury_rules
from lottery.teams import ABBR2KEY

LOTTERY_DB = os.environ.get("LOTTERY_DB", os.path.join(DATA_DIR, "lottery.db"))

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT, captured_at TEXT NOT NULL, sale_date TEXT NOT NULL,
        matchnum TEXT, home TEXT NOT NULL, away TEXT NOT NULL, source TEXT NOT NULL,
        jc_line REAL, jc_sp_home REAL, jc_sp_away REAL, jc_total REAL, jc_sp_over REAL, jc_sp_under REAL,
        single_spread INTEGER, single_total INTEGER, buy_end TEXT,
        ref_provider TEXT, ref_line REAL, ref_total REAL, ref_state TEXT,
        jc_sp_ml_home REAL, jc_sp_ml_away REAL, single_ml INTEGER,
        ref_ml_home_prob REAL, ref_open_line REAL, ref_open_total REAL)""",
    "CREATE INDEX IF NOT EXISTS idx_snapshots_game ON snapshots(sale_date, home, away, captured_at)",
    """CREATE TABLE IF NOT EXISTS games (
        sale_date TEXT NOT NULL, home TEXT NOT NULL, away TEXT NOT NULL,
        matchnum TEXT, home_cn TEXT, away_cn TEXT, tip_at TEXT, buy_end TEXT, state TEXT,
        home_score INTEGER, away_score INTEGER,
        close_ref_line REAL, close_ref_total REAL, close_captured_at TEXT, updated_at TEXT,
        home_quarters TEXT, away_quarters TEXT, box_stats TEXT, leaders_json TEXT,
        close_ref_ml_home_prob REAL,
        PRIMARY KEY (sale_date, home, away))""",
    """CREATE TABLE IF NOT EXISTS picks (
        id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, sale_date TEXT NOT NULL,
        matchnum TEXT, home TEXT NOT NULL, away TEXT NOT NULL, home_cn TEXT, away_cn TEXT,
        strategy TEXT NOT NULL, market TEXT NOT NULL, side TEXT NOT NULL, line REAL NOT NULL,
        odds REAL NOT NULL, ref_line REAL, edge REAL, p_win REAL, ev REAL, single_open INTEGER,
        stake REAL NOT NULL DEFAULT 1.0, tip_at TEXT,
        result TEXT, pnl REAL, home_score INTEGER, away_score INTEGER,
        close_ref REAL, clv REAL, settled_at TEXT, source TEXT NOT NULL DEFAULT 'alphapilot',
        UNIQUE (sale_date, home, away, strategy, market))""",
    """CREATE TABLE IF NOT EXISTS tickets (
        id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, sale_date TEXT NOT NULL,
        strategy TEXT NOT NULL, kind TEXT NOT NULL, role TEXT NOT NULL, leg_key TEXT NOT NULL,
        odds REAL, p_win REAL, ev REAL, breakeven REAL, legs TEXT NOT NULL, note TEXT,
        result TEXT, pnl REAL, settled_at TEXT,
        UNIQUE (sale_date, strategy, role, leg_key))""",
    "CREATE INDEX IF NOT EXISTS idx_tickets_day ON tickets(sale_date, strategy)",
    """CREATE TABLE IF NOT EXISTS runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT NOT NULL, started_at TEXT NOT NULL,
        finished_at TEXT, status TEXT, detail TEXT)""",
    """CREATE TABLE IF NOT EXISTS injury_reports (
        id INTEGER PRIMARY KEY AUTOINCREMENT, captured_at TEXT NOT NULL, team TEXT NOT NULL,
        digest TEXT NOT NULL, items TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_injury_reports_team ON injury_reports(team, id)",
    """CREATE TABLE IF NOT EXISTS team_profiles (
        team TEXT PRIMARY KEY, updated_at TEXT, games_count INTEGER NOT NULL DEFAULT 0,
        pace REAL, margin_std REAL, total_std REAL, three_rate REAL,
        ats_residual_mean REAL, q4_collapse_rate REAL, close_shave_rate REAL,
        b2b_loss_rate REAL, tanking_score REAL, detail TEXT)""",
    """CREATE TABLE IF NOT EXISTS player_profiles (
        team TEXT NOT NULL, player TEXT NOT NULL, updated_at TEXT,
        appearances INTEGER NOT NULL DEFAULT 0, avg_rat REAL, impact_points REAL, tier TEXT,
        PRIMARY KEY (team, player))""",
    """CREATE TABLE IF NOT EXISTS ml_models (
        id INTEGER PRIMARY KEY AUTOINCREMENT, trained_at TEXT NOT NULL, model_kind TEXT NOT NULL,
        sample_size INTEGER NOT NULL, brier_model REAL, brier_baseline REAL,
        logloss_model REAL, logloss_baseline REAL, promoted INTEGER NOT NULL DEFAULT 0,
        weights_json TEXT NOT NULL, metrics_json TEXT)""",
    """CREATE TABLE IF NOT EXISTS ai_plans (
        id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, sale_date TEXT NOT NULL,
        slot TEXT NOT NULL, tier TEXT NOT NULL, kind TEXT NOT NULL, play_mode TEXT NOT NULL,
        leg_key TEXT NOT NULL, odds REAL NOT NULL, p_win REAL NOT NULL, breakeven REAL NOT NULL,
        ev REAL NOT NULL, score REAL NOT NULL, legs_json TEXT NOT NULL,
        reasons_json TEXT, warnings_json TEXT, model_version TEXT,
        result TEXT, pnl REAL, settled_at TEXT,
        UNIQUE (sale_date, slot, leg_key))""",
    "CREATE INDEX IF NOT EXISTS idx_ai_plans_day ON ai_plans(sale_date, slot)",
)
# 已上线数据库的增量列：(表, 列, 类型)
MIGRATIONS = (
    ("picks", "injury_tags", "TEXT"),
    ("picks", "injury_detail", "TEXT"),
    ("snapshots", "jc_sp_ml_home", "REAL"),
    ("snapshots", "jc_sp_ml_away", "REAL"),
    ("snapshots", "single_ml", "INTEGER"),
    ("snapshots", "ref_ml_home_prob", "REAL"),
    ("snapshots", "ref_open_line", "REAL"),
    ("snapshots", "ref_open_total", "REAL"),
    ("games", "home_quarters", "TEXT"),
    ("games", "away_quarters", "TEXT"),
    ("games", "box_stats", "TEXT"),
    ("games", "leaders_json", "TEXT"),
    ("games", "close_ref_ml_home_prob", "REAL"),
)
ALL_TEAMS = sorted(set(ABBR2KEY.values()))


def connect(db_path: str = None) -> sqlite3.Connection:
    path = os.path.abspath(db_path or LOTTERY_DB)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    for statement in SCHEMA:
        conn.execute(statement)
    for table, column, kind in MIGRATIONS:
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    return conn


@contextmanager
def session(db_path: str = None):
    with closing(connect(db_path)) as conn:
        yield conn
        conn.commit()


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def add_snapshot(conn, sale_date: str, game: dict, source: str, captured_at: str = None):
    conn.execute(
        """INSERT INTO snapshots (captured_at, sale_date, matchnum, home, away, source, jc_line, jc_sp_home,
           jc_sp_away, jc_total, jc_sp_over, jc_sp_under, single_spread, single_total, buy_end,
           ref_provider, ref_line, ref_total, ref_state,
           jc_sp_ml_home, jc_sp_ml_away, single_ml, ref_ml_home_prob, ref_open_line, ref_open_total)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (captured_at or _now(), sale_date, game.get("matchnum"), game["home"], game["away"], source,
         game.get("jc_line"), game.get("jc_sp_home"), game.get("jc_sp_away"), game.get("jc_total"),
         game.get("jc_sp_over"), game.get("jc_sp_under"),
         None if game.get("single_spread") is None else int(bool(game.get("single_spread"))),
         None if game.get("single_total") is None else int(bool(game.get("single_total"))),
         game.get("buy_end"), game.get("ref_provider"), game.get("ref_line"), game.get("ref_total"),
         game.get("state"),
         game.get("jc_sp_ml_home"), game.get("jc_sp_ml_away"),
         None if game.get("single_ml") is None else int(bool(game.get("single_ml"))),
         game.get("ref_ml_home_prob"), game.get("ref_open_line"), game.get("ref_open_total")))


def upsert_game(conn, sale_date: str, game: dict):
    """新增或补全比赛信息；只覆盖本次提供的非空字段。"""
    fields = ["matchnum", "home_cn", "away_cn", "tip_at", "buy_end", "state", "home_score", "away_score",
              "close_ref_line", "close_ref_total", "close_captured_at",
              "home_quarters", "away_quarters", "box_stats", "leaders_json", "close_ref_ml_home_prob"]
    json_fields = {"home_quarters", "away_quarters", "box_stats", "leaders_json"}
    normalized = dict(game)
    if normalized.get("leaders") is not None and normalized.get("leaders_json") is None:
        normalized["leaders_json"] = normalized["leaders"]
    conn.execute("INSERT OR IGNORE INTO games (sale_date, home, away, updated_at) VALUES (?,?,?,?)",
                 (sale_date, game["home"], game["away"], _now()))
    values = {}
    for key in fields:
        raw = normalized.get(key)
        if raw is None:
            continue
        if key in json_fields and not isinstance(raw, str):
            values[key] = json.dumps(raw, ensure_ascii=False)
        else:
            values[key] = raw
    if values:
        assignments = ", ".join(f"{key}=?" for key in values)
        conn.execute(f"UPDATE games SET {assignments}, updated_at=? WHERE sale_date=? AND home=? AND away=?",
                     (*values.values(), _now(), sale_date, game["home"], game["away"]))


def add_pick(conn, pick: dict) -> bool:
    """记录纸面注单；同一场同一策略同一玩法已有记录时不改写，返回是否新增。"""
    columns = ["created_at", "sale_date", "matchnum", "home", "away", "home_cn", "away_cn", "strategy", "market",
               "side", "line", "odds", "ref_line", "edge", "p_win", "ev", "single_open", "stake", "tip_at",
               "result", "pnl", "home_score", "away_score", "close_ref", "clv", "settled_at", "source",
               "injury_tags", "injury_detail"]
    row = {"created_at": _now(), "stake": 1.0, "source": "alphapilot", **pick}
    cursor = conn.execute(
        f"INSERT OR IGNORE INTO picks ({','.join(columns)}) VALUES ({','.join('?' * len(columns))})",
        [row.get(column) for column in columns])
    return cursor.rowcount == 1


def _ticket_leg_key(ticket: dict) -> str:
    parts = ["|".join((leg.get("matchnum") or "", leg.get("home") or "", leg.get("away") or "", leg.get("market") or ""))
             for leg in ticket.get("legs") or []]
    return ",".join(sorted(parts))


def add_ticket(conn, sale_date: str, strategy: str, ticket: dict) -> bool:
    """记下研究票。同一天、同一策略、同一组腿已有记录时不改写。"""
    legs = ticket.get("legs") or []
    cursor = conn.execute(
        """INSERT OR IGNORE INTO tickets (created_at, sale_date, strategy, kind, role, leg_key, odds, p_win, ev,
           breakeven, legs, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (_now(), sale_date, strategy, ticket["type"], ticket["role"], _ticket_leg_key(ticket),
         ticket.get("odds"), ticket.get("p_win"), ticket.get("ev"), ticket.get("breakeven"),
         json.dumps(legs, ensure_ascii=False), ticket.get("note")))
    return cursor.rowcount == 1


def count_picks(conn, sale_date: str, strategy: str) -> int:
    return conn.execute("SELECT COUNT(*) FROM picks WHERE sale_date=? AND strategy=?",
                        (sale_date, strategy)).fetchone()[0]


def save_injuries(conn, items: List[dict], captured_at: str = None) -> int:
    """按球队比较名单指纹，只为名单变化的球队追加一条；返回变化的球队数。

    不在名单里的球队记为空名单（全员可出战）。整份名单为空多半是接口异常或休赛期，不写入。
    """
    if not items:
        return 0
    captured_at = captured_at or _now()
    grouped = injury_rules.by_team(items)
    changed = 0
    for team in ALL_TEAMS:
        rows = [injury_rules.compact(r) for r in grouped.get(team, [])]
        digest = injury_rules.digest(rows)
        last = conn.execute("SELECT digest FROM injury_reports WHERE team=? ORDER BY id DESC LIMIT 1", (team,)).fetchone()
        if last and last[0] == digest:
            continue
        conn.execute("INSERT INTO injury_reports (captured_at, team, digest, items) VALUES (?,?,?,?)",
                     (captured_at, team, digest, json.dumps(rows, ensure_ascii=False)))
        changed += 1
    return changed


def injury_history(conn, teams) -> Dict[str, List[dict]]:
    """球队名单历史，按记录先后排列：``{team: [{captured_at, items}]}``。"""
    teams = list(teams)
    out: Dict[str, List[dict]] = {team: [] for team in teams}
    if not teams:
        return out
    for row in conn.execute(
            f"SELECT team, captured_at, items FROM injury_reports WHERE team IN ({','.join('?' * len(teams))}) ORDER BY id",
            teams):
        try:
            items = json.loads(row["items"])
        except ValueError:
            continue
        out[row["team"]].append({"captured_at": row["captured_at"], "items": items})
    return out


def start_run(conn, job: str) -> int:
    cursor = conn.execute("INSERT INTO runs (job, started_at, status) VALUES (?,?,?)", (job, _now(), "running"))
    conn.commit()
    return cursor.lastrowid


def finish_run(conn, run_id: int, status: str, detail: str = ""):
    conn.execute("UPDATE runs SET finished_at=?, status=?, detail=? WHERE id=?",
                 (_now(), status, (detail or "")[:500], run_id))
    conn.commit()


def upsert_team_profile(conn, profile: dict):
    conn.execute(
        """INSERT INTO team_profiles (team, updated_at, games_count, pace, margin_std, total_std, three_rate,
           ats_residual_mean, q4_collapse_rate, close_shave_rate, b2b_loss_rate, tanking_score, detail)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(team) DO UPDATE SET
           updated_at=excluded.updated_at, games_count=excluded.games_count, pace=excluded.pace,
           margin_std=excluded.margin_std, total_std=excluded.total_std, three_rate=excluded.three_rate,
           ats_residual_mean=excluded.ats_residual_mean, q4_collapse_rate=excluded.q4_collapse_rate,
           close_shave_rate=excluded.close_shave_rate, b2b_loss_rate=excluded.b2b_loss_rate,
           tanking_score=excluded.tanking_score, detail=excluded.detail""",
        (profile["team"], profile.get("updated_at") or _now(), int(profile.get("games_count") or 0),
         profile.get("pace"), profile.get("margin_std"), profile.get("total_std"), profile.get("three_rate"),
         profile.get("ats_residual_mean"), profile.get("q4_collapse_rate"), profile.get("close_shave_rate"),
         profile.get("b2b_loss_rate"), profile.get("tanking_score"),
         json.dumps(profile["detail"], ensure_ascii=False) if isinstance(profile.get("detail"), (dict, list))
         else profile.get("detail")))


def get_team_profiles(conn) -> Dict[str, dict]:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='team_profiles'").fetchone():
        return {}
    out = {}
    for row in conn.execute("SELECT * FROM team_profiles"):
        item = dict(row)
        if item.get("detail"):
            try:
                item["detail"] = json.loads(item["detail"])
            except ValueError:
                pass
        out[item["team"]] = item
    return out


def upsert_player_profile(conn, profile: dict):
    conn.execute(
        """INSERT INTO player_profiles (team, player, updated_at, appearances, avg_rat, impact_points, tier)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(team, player) DO UPDATE SET
           updated_at=excluded.updated_at, appearances=excluded.appearances, avg_rat=excluded.avg_rat,
           impact_points=excluded.impact_points, tier=excluded.tier""",
        (profile["team"], profile["player"], profile.get("updated_at") or _now(),
         int(profile.get("appearances") or 0), profile.get("avg_rat"),
         profile.get("impact_points"), profile.get("tier")))


def get_player_profiles(conn) -> Dict[Tuple[str, str], dict]:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='player_profiles'").fetchone():
        return {}
    return {(row["team"], row["player"]): dict(row) for row in conn.execute("SELECT * FROM player_profiles")}


def add_ml_model(conn, model: dict) -> int:
    cursor = conn.execute(
        """INSERT INTO ml_models (trained_at, model_kind, sample_size, brier_model, brier_baseline,
           logloss_model, logloss_baseline, promoted, weights_json, metrics_json)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (model.get("trained_at") or _now(), model["model_kind"], int(model.get("sample_size") or 0),
         model.get("brier_model"), model.get("brier_baseline"),
         model.get("logloss_model"), model.get("logloss_baseline"),
         int(bool(model.get("promoted"))),
         json.dumps(model.get("weights") or {}, ensure_ascii=False) if not isinstance(model.get("weights_json"), str)
         else model["weights_json"],
         json.dumps(model.get("metrics") or {}, ensure_ascii=False) if not isinstance(model.get("metrics_json"), str)
         else model["metrics_json"]))
    return cursor.lastrowid


def get_latest_ml_model(conn, *, promoted_only: bool = False) -> Optional[dict]:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ml_models'").fetchone():
        return None
    clause = "WHERE promoted=1" if promoted_only else ""
    row = conn.execute(f"SELECT * FROM ml_models {clause} ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return None
    item = dict(row)
    for key in ("weights_json", "metrics_json"):
        try:
            item[key[:-5]] = json.loads(item[key]) if item.get(key) else {}
        except ValueError:
            item[key[:-5]] = {}
    return item


def ai_plan_leg_key(legs: List[dict]) -> str:
    parts = [
        "|".join((str(leg.get("matchnum") or ""), str(leg.get("home") or ""), str(leg.get("away") or ""),
                  str(leg.get("market") or ""), str(leg.get("side") or "")))
        for leg in legs or []
    ]
    return ",".join(sorted(parts))


def save_ai_plan(conn, sale_date: str, slot: str, plan: dict) -> bool:
    legs = plan.get("legs") or []
    leg_key = plan.get("leg_key") or ai_plan_leg_key(legs)
    cursor = conn.execute(
        """INSERT OR IGNORE INTO ai_plans (created_at, sale_date, slot, tier, kind, play_mode, leg_key,
           odds, p_win, breakeven, ev, score, legs_json, reasons_json, warnings_json, model_version)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (plan.get("created_at") or _now(), sale_date, slot, plan.get("tier") or "首选",
         plan.get("type") or plan.get("kind") or "单关",
         plan.get("play_mode") or "", leg_key,
         float(plan["odds"]), float(plan["p_win"]), float(plan["breakeven"]),
         float(plan["ev"]), float(plan.get("score") if plan.get("score") is not None else plan["p_win"]),
         json.dumps(legs, ensure_ascii=False),
         json.dumps(plan.get("reasons") or [], ensure_ascii=False),
         json.dumps(plan.get("warnings") or [], ensure_ascii=False),
         plan.get("model_version")))
    return cursor.rowcount == 1


def get_ai_plans(conn, sale_date: str = None) -> List[dict]:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ai_plans'").fetchone():
        return []
    if sale_date:
        rows = conn.execute("SELECT * FROM ai_plans WHERE sale_date=? ORDER BY id", (sale_date,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM ai_plans ORDER BY sale_date, id").fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["type"] = item.get("kind")
        for key, target in (("legs_json", "legs"), ("reasons_json", "reasons"), ("warnings_json", "warnings")):
            try:
                item[target] = json.loads(item[key]) if item.get(key) else []
            except ValueError:
                item[target] = []
        out.append(item)
    return out
