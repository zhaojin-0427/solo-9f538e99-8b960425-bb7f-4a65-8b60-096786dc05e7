"""批量叫场的纯排选逻辑（无数据库 / 框架依赖，便于单测与并发快照复用）。

业务约束（题目规则）：

1. 一次批量请求给出「场地号列表」``offered_courts`` 与「按候场先后排列的
   局号列表」``queue``（最多 12 局）。
2. 只从**没报过球、也没叫过场**的局里选；球员按登记姓名（开局配置中的
   四个名字）精确识别，兼项球员不得在同一批/当前占用中出现在两局。
3. 以排选入账时刻的**当前占用**（其他批次尚未释放的场地与球员）为边界：
   已被占用的场地不能再分，已被占用的球员所在局不可选。
4. 目标：在可行组合中叫出**最多的局**（受空闲场地数与球员互斥约束）。
5. 局数相同的两组，按候场顺序找第一处「去留不同」的局，选**包含它**
   的一组 —— 等价于对候场包含向量做字典序最大化（越早的局越优先保留）。

候选至多 12 个，直接枚举全部子集（2**12 = 4096）即可精确求最优，
不依赖启发式贪心（贪心在“早局与两个晚局冲突、晚局彼此兼容”时会少叫）。

场地分配是确定性的：被选中的局按候场顺序，依次占用 ``offered_courts``
中当前空闲的场地（保持请求里的场地号顺序）。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

MAX_BATCH_GAMES = 12


@dataclass(frozen=True)
class QueueGame:
    """候场队列中的一局及其排选所需快照。"""

    game_id: int
    queue_index: int  # 0-based，候场先后
    players: tuple[str, ...]  # 四名登记姓名（顺序仅用于展示/落库）
    exists: bool = True
    rally_count: int = 0  # 已入账球数；>0 即“报过球”
    ever_called: bool = False  # 历史上是否叫过场（含已释放）

    @property
    def player_set(self) -> frozenset[str]:
        return frozenset(self.players)

    def ineligible_reason(self, held_players: frozenset[str]) -> str | None:
        """返回不可入选原因代码；可入选返回 None。"""
        if not self.exists:
            return "game_missing"
        if self.rally_count > 0:
            return "already_scored"
        if self.ever_called:
            return "already_called"
        if self.player_set & held_players:
            return "player_occupied"
        return None


@dataclass(frozen=True)
class PlannedCall:
    """排选结果中的一次叫场分配。"""

    game_id: int
    queue_index: int
    court_no: int
    players: tuple[str, ...]


@dataclass(frozen=True)
class SkippedGame:
    """队列中未被叫到的局及原因。"""

    game_id: int
    queue_index: int
    reason: str
    detail: str | None = None


@dataclass
class BatchPlan:
    """一次批量排选的完整结果。"""

    calls: list[PlannedCall] = field(default_factory=list)  # 按候场顺序
    skipped: list[SkippedGame] = field(default_factory=list)
    free_courts: list[int] = field(default_factory=list)

    @property
    def selected_game_ids(self) -> list[int]:
        return [c.game_id for c in self.calls]


def _detail_for_reason(
    reason: str,
    qg: QueueGame,
    held_players: frozenset[str],
    held_courts: frozenset[int],
) -> str | None:
    if reason == "game_missing":
        return f"局 {qg.game_id} 不存在"
    if reason == "already_scored":
        return f"局 {qg.game_id} 已有 {qg.rally_count} 个入账球，不能再叫场"
    if reason == "already_called":
        return f"局 {qg.game_id} 此前已经叫过场，每局只能叫场一次"
    if reason == "player_occupied":
        busy = sorted(qg.player_set & held_players)
        return f"球员 {('、'.join(busy))} 已被其他进行中的局占用"
    if reason == "court_shortage":
        return "空闲场地不足"
    return None


def select_batch(
    queue: list[int],
    games: dict[int, QueueGame],
    offered_courts: list[int],
    held_courts: frozenset[int] | set[int],
    held_players: frozenset[str] | set[str],
) -> BatchPlan:
    """对一次批量请求做精确排选。

    参数均为排选时刻的只读快照；本函数不访问数据库、不加锁，可在事务外
    反复调用（提交阶段会用最新快照再算一次）。
    """
    held_courts = frozenset(held_courts)
    held_players = frozenset(held_players)

    # 请求场地列表中、当前未被占用的场地，保持提交顺序。
    free_courts = [c for c in offered_courts if c not in held_courts]

    queue_games: list[QueueGame] = []
    for idx, gid in enumerate(queue):
        qg = games.get(gid)
        if qg is None:
            qg = QueueGame(game_id=gid, queue_index=idx, players=(), exists=False)
        else:
            # 队列位置以本次请求的排列为准（同一局在请求中不允许重复）。
            qg = replace(qg, queue_index=idx)
        queue_games.append(qg)

    # 先做资格过滤（没报过球、没叫过场、球员当前空闲）。
    eligible: list[QueueGame] = []
    skipped: list[SkippedGame] = []
    for qg in queue_games:
        reason = qg.ineligible_reason(held_players)
        if reason is None:
            eligible.append(qg)
        else:
            skipped.append(
                SkippedGame(
                    game_id=qg.game_id,
                    queue_index=qg.queue_index,
                    reason=reason,
                    detail=_detail_for_reason(reason, qg, held_players, held_courts),
                )
            )

    m = len(eligible)
    # 候场包含向量的字典序键：长度为整条队列，位置上 1=该局入选。
    # 枚举所有子集，按 (入选局数, 包含向量) 取最大 —— 局数优先，
    # 同局数时最早去留分歧局取“包含”的一组。
    best_mask = 0
    best_size = -1
    best_lex: tuple[int, ...] | None = None
    for mask in range(1 << m):
        subset = [eligible[i] for i in range(m) if (mask >> i) & 1]
        size = len(subset)
        if size > len(free_courts):
            continue
        # 批内球员互斥：任意两局不得共用登记姓名。
        disjoint = True
        for i in range(size):
            for j in range(i + 1, size):
                if subset[i].player_set & subset[j].player_set:
                    disjoint = False
                    break
            if not disjoint:
                break
        if not disjoint:
            continue

        chosen_positions = {qg.queue_index for qg in subset}
        lex = tuple(1 if idx in chosen_positions else 0 for idx in range(len(queue)))
        if size > best_size or (size == best_size and (best_lex is None or lex > best_lex)):
            best_size = size
            best_lex = lex
            best_mask = mask

    chosen = [eligible[i] for i in range(m) if (best_mask >> i) & 1]
    # 按候场顺序分配场地：第 k 个选中局 -> 第 k 个空闲场地。
    chosen.sort(key=lambda qg: qg.queue_index)
    calls = [
        PlannedCall(
            game_id=qg.game_id,
            queue_index=qg.queue_index,
            court_no=free_courts[k],
            players=qg.players,
        )
        for k, qg in enumerate(chosen)
    ]

    chosen_ids = {c.game_id for c in calls}
    for qg in queue_games:
        if qg.game_id in chosen_ids:
            continue
        if any(s.game_id == qg.game_id for s in skipped):
            continue
        # 合格但未进入最优组：要么与入选组球员冲突，要么受场地/最优组合
        # 的全局取舍影响而落选。
        blocked_by: list[int] = []
        for call in calls:
            call_players = frozenset(call.players)
            if qg.player_set & call_players:
                blocked_by.append(call.game_id)
        if len(calls) >= len(free_courts) and not blocked_by:
            reason = "court_shortage"
            detail = _detail_for_reason(reason, qg, held_players, held_courts)
        elif blocked_by:
            reason = "player_conflict_in_batch"
            detail = f"与同批叫到的局 {'、'.join(map(str, blocked_by))} 有兼项球员冲突"
        else:
            reason = "not_in_optimal_group"
            detail = "同局数候选组按候场顺序比较后，最优组不包含本局"
        skipped.append(
            SkippedGame(
                game_id=qg.game_id,
                queue_index=qg.queue_index,
                reason=reason,
                detail=detail,
            )
        )

    skipped.sort(key=lambda s: s.queue_index)
    return BatchPlan(calls=calls, skipped=skipped, free_courts=list(free_courts))


def find_occupancy_conflicts(
    court_no: int,
    players: tuple[str, ...] | list[str],
    *,
    court_holder_game: int | None,
    player_holders: dict[str, int],
    self_game_id: int,
) -> list[dict[str, object]]:
    """更正复场前的占用冲突检查（快照由调用方在写事务内重读后传入）。

    返回冲突项列表；每项形如 ``{"kind": "court"|"player", "item": 场地号/姓名,
    "held_by_game": 局号}``。属于本局自身的旧占用不算冲突（正常释放后
    不应存在，这里仍做防御性忽略）。
    """
    conflicts: list[dict[str, object]] = []
    if court_holder_game is not None and court_holder_game != self_game_id:
        conflicts.append(
            {"kind": "court", "item": court_no, "held_by_game": court_holder_game}
        )
    for name in players:
        holder = player_holders.get(name)
        if holder is not None and holder != self_game_id:
            conflicts.append(
                {"kind": "player", "item": name, "held_by_game": holder}
            )
    return conflicts
