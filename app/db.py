"""SQLite 持久层。

并发模型：
* WAL 模式 + busy_timeout，多读单写；
* 所有写操作使用 ``BEGIN IMMEDIATE`` 直接拿写锁，配合路由层按局加的
  进程内互斥锁，保证“裁判更正旧球”和“助理同时报新球”按入账先后串行化，
  整局核对（逐球回放）基于一致的快照完成。
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    team1_positions     TEXT NOT NULL,          -- JSON: {"left":..., "right":...}
    team2_positions     TEXT NOT NULL,
    first_server_team   INTEGER NOT NULL,
    ended               INTEGER NOT NULL DEFAULT 0,
    winner_team         INTEGER,
    created_at          TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS rallies (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id     INTEGER NOT NULL REFERENCES games(id),
    seq         INTEGER NOT NULL,               -- 局内入账先后序号，从 1 起
    winner      INTEGER NOT NULL,               -- 1 或 2
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (game_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_rallies_game_seq ON rallies(game_id, seq);

CREATE TABLE IF NOT EXISTS corrections (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id         INTEGER NOT NULL REFERENCES games(id),
    rally_seq       INTEGER NOT NULL,
    old_winner      INTEGER NOT NULL,
    new_winner      INTEGER NOT NULL,
    accepted        INTEGER NOT NULL,
    reject_reason   TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_corrections_game ON corrections(game_id);

-- 批量叫场批次：一次请求一行，保存提交时的场地号列表与候场局号顺序。
CREATE TABLE IF NOT EXISTS court_call_batches (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    requested_courts   TEXT NOT NULL,              -- JSON: [场地号, ...]（提交顺序）
    requested_games    TEXT NOT NULL,              -- JSON: [局号, ...]（候场先后）
    selected_count     INTEGER NOT NULL DEFAULT 0,
    created_at         TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 叫场分配台账：每局最多叫场一次（UNIQUE(game_id)，释放后仍保留历史）。
-- state: held=占用中；released=局末已释放（更正复场会重新置 held）。
CREATE TABLE IF NOT EXISTS court_assignments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    INTEGER NOT NULL REFERENCES court_call_batches(id),
    game_id     INTEGER NOT NULL REFERENCES games(id),
    court_no    INTEGER NOT NULL,
    players     TEXT NOT NULL,                     -- JSON: 四名登记姓名
    state       TEXT NOT NULL DEFAULT 'held',
    called_at   TEXT NOT NULL DEFAULT (datetime('now')),
    released_at TEXT,
    UNIQUE (game_id)
);
CREATE INDEX IF NOT EXISTS idx_assignments_batch ON court_assignments(batch_id);
CREATE INDEX IF NOT EXISTS idx_assignments_state ON court_assignments(state);
CREATE INDEX IF NOT EXISTS idx_assignments_court ON court_assignments(court_no);

-- 当前场地占用：court_no 主键即“一片场地同一时刻至多一局”的硬约束。
CREATE TABLE IF NOT EXISTS court_holds (
    court_no    INTEGER PRIMARY KEY,
    game_id     INTEGER NOT NULL REFERENCES games(id),
    batch_id    INTEGER NOT NULL,
    assigned_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 当前球员占用：player_name 主键即“一名登记球员同一时刻至多在一局”的硬约束。
CREATE TABLE IF NOT EXISTS player_holds (
    player_name TEXT PRIMARY KEY,
    game_id     INTEGER NOT NULL REFERENCES games(id),
    court_no    INTEGER NOT NULL,
    batch_id    INTEGER NOT NULL,
    assigned_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_player_holds_game ON player_holds(game_id);
"""


def connect() -> sqlite3.Connection:
    # check_same_thread=False：每请求一个连接，FastAPI 线程池可能把请求
    # 分派到不同线程；写串行性由 BEGIN IMMEDIATE + 局锁保证。
    conn = sqlite3.connect(
        settings.db_path,
        timeout=settings.busy_timeout_ms / 1000,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {settings.busy_timeout_ms}")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    os.makedirs(os.path.dirname(settings.db_path) or ".", exist_ok=True)
    conn = connect()
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """立即型写事务：进入即拿写锁，提交/回滚由上下文负责。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


# ---------- games ----------


def create_game(
    conn: sqlite3.Connection,
    team1: dict[str, str],
    team2: dict[str, str],
    first_server_team: int,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO games (team1_positions, team2_positions, first_server_team)
        VALUES (?, ?, ?)
        """,
        (
            json.dumps(team1, ensure_ascii=False),
            json.dumps(team2, ensure_ascii=False),
            first_server_team,
        ),
    )
    return int(cur.lastrowid)


def get_game(conn: sqlite3.Connection, game_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()


def update_game_end(
    conn: sqlite3.Connection, game_id: int, ended: bool, winner_team: int | None
) -> None:
    conn.execute(
        "UPDATE games SET ended = ?, winner_team = ? WHERE id = ?",
        (1 if ended else 0, winner_team, game_id),
    )


# ---------- rallies ----------


def next_seq(conn: sqlite3.Connection, game_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM rallies WHERE game_id = ?",
        (game_id,),
    ).fetchone()
    return int(row["next_seq"])


def insert_rally(conn: sqlite3.Connection, game_id: int, seq: int, winner: int) -> int:
    cur = conn.execute(
        "INSERT INTO rallies (game_id, seq, winner) VALUES (?, ?, ?)",
        (game_id, seq, winner),
    )
    return int(cur.lastrowid)


def list_rallies(conn: sqlite3.Connection, game_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, seq, winner, created_at FROM rallies WHERE game_id = ? ORDER BY seq",
        (game_id,),
    ).fetchall()


def get_rally_by_seq(conn: sqlite3.Connection, game_id: int, seq: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM rallies WHERE game_id = ? AND seq = ?",
        (game_id, seq),
    ).fetchone()


def update_rally_winner(conn: sqlite3.Connection, rally_id: int, new_winner: int) -> None:
    conn.execute("UPDATE rallies SET winner = ? WHERE id = ?", (new_winner, rally_id))


def record_correction(
    conn: sqlite3.Connection,
    game_id: int,
    rally_seq: int,
    old_winner: int,
    new_winner: int,
    accepted: bool,
    reject_reason: str | None,
) -> None:
    conn.execute(
        """
        INSERT INTO corrections
            (game_id, rally_seq, old_winner, new_winner, accepted, reject_reason)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (game_id, rally_seq, old_winner, new_winner, 1 if accepted else 0, reject_reason),
    )


# ---------- 批量叫场 / 占用 ----------


def insert_batch(
    conn: sqlite3.Connection, requested_courts: list[int], requested_games: list[int]
) -> int:
    cur = conn.execute(
        """
        INSERT INTO court_call_batches (requested_courts, requested_games, selected_count)
        VALUES (?, ?, 0)
        """,
        (json.dumps(requested_courts), json.dumps(requested_games)),
    )
    return int(cur.lastrowid)


def set_batch_selected_count(conn: sqlite3.Connection, batch_id: int, count: int) -> None:
    conn.execute(
        "UPDATE court_call_batches SET selected_count = ? WHERE id = ?",
        (count, batch_id),
    )


def insert_assignment(
    conn: sqlite3.Connection,
    batch_id: int,
    game_id: int,
    court_no: int,
    players: list[str],
) -> int:
    cur = conn.execute(
        """
        INSERT INTO court_assignments (batch_id, game_id, court_no, players, state)
        VALUES (?, ?, ?, ?, 'held')
        """,
        (batch_id, game_id, court_no, json.dumps(players, ensure_ascii=False)),
    )
    return int(cur.lastrowid)


def insert_court_hold(
    conn: sqlite3.Connection, court_no: int, game_id: int, batch_id: int
) -> None:
    conn.execute(
        "INSERT INTO court_holds (court_no, game_id, batch_id) VALUES (?, ?, ?)",
        (court_no, game_id, batch_id),
    )


def insert_player_holds(
    conn: sqlite3.Connection,
    players: list[str],
    game_id: int,
    court_no: int,
    batch_id: int,
) -> None:
    conn.executemany(
        """
        INSERT INTO player_holds (player_name, game_id, court_no, batch_id)
        VALUES (?, ?, ?, ?)
        """,
        [(name, game_id, court_no, batch_id) for name in players],
    )


def get_assignment_by_game(conn: sqlite3.Connection, game_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM court_assignments WHERE game_id = ?", (game_id,)
    ).fetchone()


def list_assignments(conn: sqlite3.Connection, batch_id: int | None = None) -> list[sqlite3.Row]:
    if batch_id is None:
        return conn.execute("SELECT * FROM court_assignments ORDER BY id").fetchall()
    return conn.execute(
        "SELECT * FROM court_assignments WHERE batch_id = ? ORDER BY id", (batch_id,)
    ).fetchall()


def list_batches(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM court_call_batches ORDER BY id").fetchall()


def list_court_holds(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM court_holds ORDER BY court_no").fetchall()


def list_player_holds(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM player_holds ORDER BY player_name").fetchall()


def get_court_hold(conn: sqlite3.Connection, court_no: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM court_holds WHERE court_no = ?", (court_no,)
    ).fetchone()


def get_player_hold(conn: sqlite3.Connection, player_name: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM player_holds WHERE player_name = ?", (player_name,)
    ).fetchone()


def rally_counts_by_game(conn: sqlite3.Connection, game_ids: list[int]) -> dict[int, int]:
    if not game_ids:
        return {}
    placeholders = ",".join("?" for _ in game_ids)
    rows = conn.execute(
        f"SELECT game_id, COUNT(*) AS cnt FROM rallies WHERE game_id IN ({placeholders}) "
        "GROUP BY game_id",
        game_ids,
    ).fetchall()
    return {int(r["game_id"]): int(r["cnt"]) for r in rows}


def called_game_ids(conn: sqlite3.Connection, game_ids: list[int]) -> set[int]:
    if not game_ids:
        return set()
    placeholders = ",".join("?" for _ in game_ids)
    rows = conn.execute(
        f"SELECT DISTINCT game_id FROM court_assignments WHERE game_id IN ({placeholders})",
        game_ids,
    ).fetchall()
    return {int(r["game_id"]) for r in rows}


def release_occupancy(conn: sqlite3.Connection, game_id: int) -> None:
    """局末释放：删除当前场地/球员占用，并把台账置为 released（幂等）。"""
    conn.execute("DELETE FROM court_holds WHERE game_id = ?", (game_id,))
    conn.execute("DELETE FROM player_holds WHERE game_id = ?", (game_id,))
    conn.execute(
        """
        UPDATE court_assignments
           SET state = 'released', released_at = datetime('now')
         WHERE game_id = ? AND state = 'held'
        """,
        (game_id,),
    )


def reacquire_occupancy(
    conn: sqlite3.Connection,
    game_id: int,
    court_no: int,
    players: list[str],
    batch_id: int,
) -> None:
    """裁判更正让已结束的叫场局复场：取回原场地与四名球员。

    调用方必须已在写事务内确认没有任何一项被其他局占用；
    两个 holds 表的主键仍是最终硬约束。
    """
    conn.execute(
        "INSERT INTO court_holds (court_no, game_id, batch_id) VALUES (?, ?, ?)",
        (court_no, game_id, batch_id),
    )
    conn.executemany(
        """
        INSERT INTO player_holds (player_name, game_id, court_no, batch_id)
        VALUES (?, ?, ?, ?)
        """,
        [(name, game_id, court_no, batch_id) for name in players],
    )
    conn.execute(
        """
        UPDATE court_assignments
           SET state = 'held', released_at = NULL, court_no = ?
         WHERE game_id = ?
        """,
        (court_no, game_id),
    )
