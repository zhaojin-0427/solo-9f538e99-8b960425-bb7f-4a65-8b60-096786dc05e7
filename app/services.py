"""业务服务层：把逐球回放规则与 SQLite 事务粘合起来。"""

from __future__ import annotations

import json
import sqlite3
import threading

from . import db, scheduling
from .schemas import (
    CorrectionOut,
    CourtCallBatchDetailOut,
    CourtCallBatchOut,
    CourtCallRequest,
    CourtHoldOut,
    CourtOccupancyOut,
    CalledGameOut,
    GameCreatedOut,
    PlayerHoldOut,
    PlayerInfo,
    RallyOut,
    ScoreboardResponse,
    SkippedGameOut,
    TeamPositions,
)
from .scoring import (
    GameConfig,
    InvalidConfigError,
    next_receiver,
    next_server,
    replay,
)

# 进程内按局互斥：同一局的入账/更正串行化，不同局互不阻塞。
# 数据库层 BEGIN IMMEDIATE 再保证跨连接（以及多进程下）的写串行。
_locks_guard = threading.Lock()
_game_locks: dict[int, threading.Lock] = {}


def game_lock(game_id: int) -> threading.Lock:
    with _locks_guard:
        lock = _game_locks.get(game_id)
        if lock is None:
            lock = threading.Lock()
            _game_locks[game_id] = lock
        return lock


class ServiceError(Exception):
    """带 HTTP 状态码的业务错误。"""

    def __init__(self, status_code: int, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.extra = extra or {}


def build_config(row: sqlite3.Row) -> GameConfig:
    config = GameConfig(
        team1=json.loads(row["team1_positions"]),
        team2=json.loads(row["team2_positions"]),
        first_server_team=row["first_server_team"],
    )
    config.validate()
    return config


def _scoreboard(
    conn: sqlite3.Connection, game_id: int, config: GameConfig | None = None
) -> ScoreboardResponse:
    """一次读取内回放整局，保证比分/发球员/左右区来自同一入账状态。"""
    row = db.get_game(conn, game_id)
    if row is None:
        raise ServiceError(404, f"局 {game_id} 不存在")
    config = config or build_config(row)
    winners = [(r["seq"], r["winner"]) for r in db.list_rallies(conn, game_id)]
    state = replay(config, winners)
    srv = next_server(state)
    rcv = next_receiver(state)
    return ScoreboardResponse(
        game_id=game_id,
        entry_seq=state.rallies_played,
        score=state.score,
        positions={
            1: TeamPositions(**state.positions[1]),
            2: TeamPositions(**state.positions[2]),
        },
        next_server=PlayerInfo(**srv) if srv else None,
        next_receiver=PlayerInfo(**rcv) if rcv else None,
        ended=state.ended,
        winner_team=state.winner,
        end_reason=state.end_reason,
    )


def list_rallies(conn: sqlite3.Connection, game_id: int) -> list[RallyOut]:
    if db.get_game(conn, game_id) is None:
        raise ServiceError(404, f"局 {game_id} 不存在")
    return [
        RallyOut(id=r["id"], seq=r["seq"], winner=r["winner"], created_at=r["created_at"])
        for r in db.list_rallies(conn, game_id)
    ]


def create_game(conn: sqlite3.Connection, payload) -> GameCreatedOut:
    team1 = payload.team1.model_dump()
    team2 = payload.team2.model_dump()
    try:
        config = GameConfig(team1=team1, team2=team2, first_server_team=payload.first_server_team)
        config.validate()
    except InvalidConfigError as exc:
        raise ServiceError(422, str(exc)) from exc
    with db.transaction(conn):
        game_id = db.create_game(conn, team1, team2, payload.first_server_team)
    return GameCreatedOut(game_id=game_id, scoreboard=_scoreboard(conn, game_id, config))


def add_rally(conn: sqlite3.Connection, game_id: int, winner: int) -> ScoreboardResponse:
    """助理/裁判报新球：按入账先后追加，并以整局回放核对结果。"""
    with game_lock(game_id):
        row = db.get_game(conn, game_id)
        if row is None:
            raise ServiceError(404, f"局 {game_id} 不存在")
        config = build_config(row)
        with db.transaction(conn):
            # 事务内回放，防止与更正并发交叉
            current = _scoreboard(conn, game_id, config)
            if current.ended:
                raise ServiceError(
                    409,
                    f"本局已结束（胜方：{current.winner_team} 队），不能再入账新球",
                )
            seq = db.next_seq(conn, game_id)
            db.insert_rally(conn, game_id, seq, winner)
            board = _scoreboard(conn, game_id, config)
            if not board.ended:
                return board
            db.update_game_end(conn, game_id, True, board.winner_team)
            # 局末：同事务释放该局占用的场地与四名球员，供后续叫场复用。
            db.release_occupancy(conn, game_id)
        # 事务提交后再读一次，返回已落盘的同一状态
        return _scoreboard(conn, game_id, config)


def _registered_players(row: sqlite3.Row) -> list[str]:
    """从开局配置取四名登记球员，固定顺序：1 队左/右、2 队左/右。"""
    team1 = json.loads(row["team1_positions"])
    team2 = json.loads(row["team2_positions"])
    return [team1["left"], team1["right"], team2["left"], team2["right"]]


def _format_reopen_conflict_reason(
    game_id: int, seq: int, assignment: sqlite3.Row, conflicts: list[dict]
) -> str:
    occupied = "；".join(
        (
            f"场地 {c['item']} 已被局 {c['held_by_game']} 占用"
            if c["kind"] == "court"
            else f"球员 {c['item']} 已被局 {c['held_by_game']} 占用"
        )
        for c in conflicts
    )
    return (
        f"更正第 {seq} 球会使已叫场的局 {game_id} 在结束后接着打，"
        f"须取回原场地 {assignment['court_no']} 与四名登记球员，"
        f"但 {occupied}。按规则退回本次更正，比分与场地/球员分配照旧"
    )


def correct_rally(
    conn: sqlite3.Connection, game_id: int, seq: int, new_winner: int
) -> CorrectionOut:
    """裁判更正旧球胜方。

    预演整局：若更正会让已记的后续球落在局末之后，则整体退回（不写库），
    并指出首个越界球序号；通过则原子替换并重放后续全部球。

    占用联动：若更正会让一个「已叫场且已结束」的局重新进行，必须在同一
    写事务内取回它的原场地与四名球员；任一项目前被其他局占用，则退回
    更正（比分与分配均不变），仅写一条拒绝审计。
    """
    with game_lock(game_id):
        row = db.get_game(conn, game_id)
        if row is None:
            raise ServiceError(404, f"局 {game_id} 不存在")
        config = build_config(row)
        target = db.get_rally_by_seq(conn, game_id, seq)
        if target is None:
            raise ServiceError(404, f"局 {game_id} 第 {seq} 球不存在，无法更正")
        old_winner = int(target["winner"])
        if old_winner == new_winner:
            raise ServiceError(
                422,
                f"第 {seq} 球原胜方已是 {old_winner} 队，无需更正",
            )

        # 预演：替换该球后按入账先后重放整局，检查越界
        trial_winners = [
            (r["seq"], new_winner if r["seq"] == seq else r["winner"])
            for r in db.list_rallies(conn, game_id)
        ]
        trial_state = replay(config, trial_winners, stop_on_extraneous=True)
        if trial_state.first_extraneous is not None:
            reason = (
                f"更正第 {seq} 球会使本局提前结束，"
                f"第 {trial_state.first_extraneous} 球及之后的已记球落在局末之后，"
                "更正已退回"
            )
            with db.transaction(conn):
                db.record_correction(conn, game_id, seq, old_winner, new_winner, False, reason)
            return CorrectionOut(
                game_id=game_id,
                rally_seq=seq,
                old_winner=old_winner,
                new_winner=new_winner,
                accepted=False,
                reject_reason=reason,
                first_extraneous_seq=trial_state.first_extraneous,
                scoreboard=_scoreboard(conn, game_id, config),
            )

        currently_ended = bool(row["ended"])
        will_reopen = currently_ended and not trial_state.ended
        assignment = (
            db.get_assignment_by_game(conn, game_id) if will_reopen else None
        )
        original_players = tuple(_registered_players(row))

        # 改分复场：更正会让已叫场的结束局接着打 -> 先查原场地/四球员能否取回。
        if will_reopen and assignment is not None:
            with db.transaction(conn):
                court_hold = db.get_court_hold(conn, int(assignment["court_no"]))
                player_holders: dict[str, int] = {}
                for name in original_players:
                    hold = db.get_player_hold(conn, name)
                    if hold is not None:
                        player_holders[name] = int(hold["game_id"])
                conflicts = scheduling.find_occupancy_conflicts(
                    int(assignment["court_no"]),
                    original_players,
                    court_holder_game=None
                    if court_hold is None
                    else int(court_hold["game_id"]),
                    player_holders=player_holders,
                    self_game_id=game_id,
                )
                if conflicts:
                    # 有一项已被其他局占用：退回更正，比分与分配照旧；
                    # 拒绝审计在本事务内提交（前面没有任何比分/分配写入）。
                    reason = _format_reopen_conflict_reason(
                        game_id, seq, assignment, conflicts
                    )
                    db.record_correction(
                        conn, game_id, seq, old_winner, new_winner, False, reason
                    )
                    return CorrectionOut(
                        game_id=game_id,
                        rally_seq=seq,
                        old_winner=old_winner,
                        new_winner=new_winner,
                        accepted=False,
                        reject_reason=reason,
                        first_extraneous_seq=None,
                        scoreboard=_scoreboard(conn, game_id, config),
                    )

                # 全部可取回：单事务内改比分、写审计、重放、复场占用。
                db.update_rally_winner(conn, target["id"], new_winner)
                db.record_correction(conn, game_id, seq, old_winner, new_winner, True, None)
                board = _scoreboard(conn, game_id, config)
                db.update_game_end(conn, game_id, board.ended, board.winner_team)
                db.reacquire_occupancy(
                    conn,
                    game_id,
                    int(assignment["court_no"]),
                    list(original_players),
                    int(assignment["batch_id"]),
                )
            return CorrectionOut(
                game_id=game_id,
                rally_seq=seq,
                old_winner=old_winner,
                new_winner=new_winner,
                accepted=True,
                reject_reason=None,
                first_extraneous_seq=None,
                scoreboard=_scoreboard(conn, game_id, config),
            )

        # 普通通过：原子写入更正，再整局回放并同步局结束标记与占用释放。
        with db.transaction(conn):
            db.update_rally_winner(conn, target["id"], new_winner)
            db.record_correction(conn, game_id, seq, old_winner, new_winner, True, None)
            board = _scoreboard(conn, game_id, config)
            db.update_game_end(conn, game_id, board.ended, board.winner_team)
            if board.ended:
                # 更正后仍是结束局：占用保持/置为释放（幂等）。
                db.release_occupancy(conn, game_id)
        return CorrectionOut(
            game_id=game_id,
            rally_seq=seq,
            old_winner=old_winner,
            new_winner=new_winner,
            accepted=True,
            reject_reason=None,
            first_extraneous_seq=None,
            scoreboard=_scoreboard(conn, game_id, config),
        )


def list_corrections(conn: sqlite3.Connection, game_id: int) -> list[dict]:
    if db.get_game(conn, game_id) is None:
        raise ServiceError(404, f"局 {game_id} 不存在")
    rows = conn.execute(
        "SELECT * FROM corrections WHERE game_id = ? ORDER BY id", (game_id,)
    ).fetchall()
    return [dict(r) for r in rows]


# ---------- 前台批量叫场 ----------


def _load_queue_snapshot(
    conn: sqlite3.Connection, queue: list[int]
) -> tuple[
    dict[int, scheduling.QueueGame],
    frozenset[int],
    frozenset[str],
]:
    """读取排选快照：队列各局的登记球员/球数/叫场历史 + 当前全部占用。"""
    games: dict[int, scheduling.QueueGame] = {}
    if queue:
        placeholders = ",".join("?" for _ in queue)
        rows = {
            int(r["id"]): r
            for r in conn.execute(
                f"SELECT * FROM games WHERE id IN ({placeholders})", queue
            ).fetchall()
        }
        counts = db.rally_counts_by_game(conn, queue)
        called = db.called_game_ids(conn, queue)
        for idx, gid in enumerate(queue):
            row = rows.get(gid)
            if row is None:
                games[gid] = scheduling.QueueGame(
                    game_id=gid, queue_index=idx, players=(), exists=False
                )
                continue
            players = tuple(_registered_players(row))
            games[gid] = scheduling.QueueGame(
                game_id=gid,
                queue_index=idx,
                players=players,
                exists=True,
                rally_count=counts.get(gid, 0),
                ever_called=gid in called,
            )
    held_courts = frozenset(int(r["court_no"]) for r in db.list_court_holds(conn))
    held_players = frozenset(str(r["player_name"]) for r in db.list_player_holds(conn))
    return games, held_courts, held_players


def _batch_out(
    batch_id: int,
    requested_courts: list[int],
    queue: list[int],
    plan: scheduling.BatchPlan,
) -> CourtCallBatchOut:
    return CourtCallBatchOut(
        batch_id=batch_id,
        requested_courts=list(requested_courts),
        queue=list(queue),
        selected_count=len(plan.calls),
        calls=[
            CalledGameOut(
                game_id=call.game_id,
                court_no=call.court_no,
                queue_position=call.queue_index + 1,
                players=list(call.players),
            )
            for call in plan.calls
        ],
        skipped=[
            SkippedGameOut(
                game_id=item.game_id,
                queue_position=item.queue_index + 1,
                reason=item.reason,
                detail=item.detail,
            )
            for item in plan.skipped
        ],
    )


def create_court_call_batch(
    conn: sqlite3.Connection, payload: CourtCallRequest
) -> CourtCallBatchOut:
    """前台批量叫场：快照排选（最多局数 + 候场字典序），整批原子生效。

    两阶段：
    1. 事务外读快照并做纯枚举排选 —— 不持写锁，排选期间不相关批次
       可以先办完；
    2. ``BEGIN IMMEDIATE`` 写事务内用最新占用快照重算同一确定性算法，
       然后一次性写入批次、分配台账与场地/球员占用（holds 表主键是
       最终硬约束），整批提交或整体回滚。
    """
    queue = list(payload.games)
    offered = list(payload.courts)

    missing = [gid for gid in queue if db.get_game(conn, gid) is None]
    if missing:
        raise ServiceError(
            404, f"候场局不存在，整批未受理：{', '.join(map(str, missing))}"
        )

    # 阶段一（排选）：在写事务外读快照并跑纯枚举，排选期间不持任何写锁，
    # 互不争用资源的其他批次可在此期间先提交。该预判结果不落库；
    # 阶段二会在写事务内用最新快照重算同一确定性算法作为生效计划。
    games, held_courts, held_players = _load_queue_snapshot(conn, queue)
    _preliminary_plan = scheduling.select_batch(
        queue, games, offered, held_courts, held_players
    )

    # 阶段二（生效）：最新快照重算 + 单事务原子落库。
    try:
        with db.transaction(conn):
            fresh_games, fresh_courts, fresh_players = _load_queue_snapshot(conn, queue)
            plan = scheduling.select_batch(
                queue, fresh_games, offered, fresh_courts, fresh_players
            )
            batch_id = db.insert_batch(conn, offered, queue)
            for call in plan.calls:
                players = list(call.players)
                db.insert_assignment(
                    conn, batch_id, call.game_id, call.court_no, players
                )
                db.insert_court_hold(conn, call.court_no, call.game_id, batch_id)
                db.insert_player_holds(
                    conn, players, call.game_id, call.court_no, batch_id
                )
            db.set_batch_selected_count(conn, batch_id, len(plan.calls))
    except sqlite3.IntegrityError as exc:
        # 并发下主键/唯一约束兜底：整批已回滚，提示前台重试。
        raise ServiceError(409, f"叫场资源冲突，整批未生效：{exc}") from exc

    return _batch_out(batch_id, offered, queue, plan)


def list_court_call_batches(conn: sqlite3.Connection) -> list[CourtCallBatchDetailOut]:
    result: list[CourtCallBatchDetailOut] = []
    for batch in db.list_batches(conn):
        queue = json.loads(batch["requested_games"])
        position_of = {gid: i + 1 for i, gid in enumerate(queue)}
        calls = [
            CalledGameOut(
                game_id=int(a["game_id"]),
                court_no=int(a["court_no"]),
                queue_position=position_of.get(int(a["game_id"]), 0),
                players=json.loads(a["players"]),
            )
            for a in db.list_assignments(conn, int(batch["id"]))
        ]
        calls.sort(key=lambda c: c.queue_position)
        result.append(
            CourtCallBatchDetailOut(
                batch_id=int(batch["id"]),
                requested_courts=json.loads(batch["requested_courts"]),
                requested_games=queue,
                selected_count=int(batch["selected_count"]),
                created_at=batch["created_at"],
                calls=calls,
            )
        )
    return result


def court_occupancy(conn: sqlite3.Connection) -> CourtOccupancyOut:
    """当前生效中的场地与球员占用（局末释放 / 更正复场后实时变化）。"""
    return CourtOccupancyOut(
        courts=[
            CourtHoldOut(
                court_no=int(r["court_no"]),
                game_id=int(r["game_id"]),
                batch_id=int(r["batch_id"]),
            )
            for r in db.list_court_holds(conn)
        ],
        players=[
            PlayerHoldOut(
                player=str(r["player_name"]),
                game_id=int(r["game_id"]),
                court_no=int(r["court_no"]),
                batch_id=int(r["batch_id"]),
            )
            for r in db.list_player_holds(conn)
        ],
    )
