"""批量叫场排选纯函数测试：最多局数 + 候场字典序取舍。"""

from app.scheduling import QueueGame, select_batch


def qg(game_id: int, idx: int, names: list[str], **kw) -> QueueGame:
    return QueueGame(game_id=game_id, queue_index=idx, players=tuple(names), **kw)


def test_disjoint_games_assigned_courts_in_queue_order():
    games = {
        1: qg(1, 0, ["a1", "a2", "a3", "a4"]),
        2: qg(2, 1, ["b1", "b2", "b3", "b4"]),
    }
    plan = select_batch([1, 2], games, offered_courts=[7, 8], held_courts=set(), held_players=set())
    assert [c.game_id for c in plan.calls] == [1, 2]
    assert [(c.game_id, c.court_no) for c in plan.calls] == [(1, 7), (2, 8)]
    assert plan.skipped == []


def test_max_cardinality_beats_queue_greedy():
    """队列首局与后两局都冲突，后两局彼此兼容：最优是叫后两局（2 局）而非首局（1 局）。"""
    games = {
        1: qg(1, 0, ["A", "B", "C", "D"]),
        2: qg(2, 1, ["A", "E", "F", "G"]),   # 与局1 共用 A
        3: qg(3, 2, ["B", "H", "I", "J"]),   # 与局1 共用 B；与局2 无交集
    }
    plan = select_batch(
        [1, 2, 3], games, offered_courts=[1, 2], held_courts=set(), held_players=set()
    )
    assert plan.selected_game_ids == [2, 3]
    # 选中局按候场顺序分配场地：局2（队列第2）-> 场地1，局3 -> 场地2
    assert [(c.game_id, c.court_no) for c in plan.calls] == [(2, 1), (3, 2)]
    skip_reasons = {s.game_id: s.reason for s in plan.skipped}
    assert skip_reasons[1] == "player_conflict_in_batch"


def test_equal_size_tiebreak_picks_group_containing_earlier_difference():
    """两组同为 3 局：{G0,G2,G3} 与 {G1,G2,G3}，首个去留分歧在队列第 1 局 G0。"""
    games = {
        0: qg(0, 0, ["A", "B", "C", "D"]),
        1: qg(1, 1, ["A", "E", "F", "G"]),  # 与 G0 共用 A，二选一
        2: qg(2, 2, ["H", "I", "J", "K"]),
        3: qg(3, 3, ["L", "M", "N", "O"]),
    }
    plan = select_batch(
        [0, 1, 2, 3],
        games,
        offered_courts=[1, 2, 3],
        held_courts=set(),
        held_players=set(),
    )
    assert plan.selected_game_ids == [0, 2, 3]
    assert [(c.game_id, c.court_no) for c in plan.calls] == [(0, 1), (2, 2), (3, 3)]
    assert [s.game_id for s in plan.skipped] == [1]


def test_lex_tiebreak_deeper_difference():
    """同局数、前两个队列局去留相同，分歧出现在更后位置时，选包含该局的组。"""
    # G0、G1 都能且必须出现在最优组里（它们与其他候选不冲突）；
    # G2 与 G3 互斥，两组 {G0,G1,G2} 与 {G0,G1,G3} 同 size，首个分歧是 G2。
    games = {
        0: qg(0, 0, ["p0a", "p0b", "p0c", "p0d"]),
        1: qg(1, 1, ["p1a", "p1b", "p1c", "p1d"]),
        2: qg(2, 2, ["X", "y2", "z2", "w2"]),
        3: qg(3, 3, ["X", "y3", "z3", "w3"]),  # 与 G2 共用 X
    }
    plan = select_batch(
        [0, 1, 2, 3], games, offered_courts=[9, 8, 7], held_courts=set(), held_players=set()
    )
    assert plan.selected_game_ids == [0, 1, 2]
    # 场地按“请求列表中空闲场地顺序”分配：9->G0, 8->G1, 7->G2
    assert [(c.game_id, c.court_no) for c in plan.calls] == [(0, 9), (1, 8), (2, 7)]


def test_eligibility_filters_scored_called_and_player_occupied():
    games = {
        1: qg(1, 0, ["a", "b", "c", "d"], rally_count=3),
        2: qg(2, 1, ["e", "f", "g", "h"], ever_called=True),
        3: qg(3, 2, ["busy", "b2", "b3", "b4"]),
        4: qg(4, 3, ["free1", "free2", "free3", "free4"]),
    }
    plan = select_batch(
        [1, 2, 3, 4],
        games,
        offered_courts=[1, 2, 3, 4],
        held_courts=set(),
        held_players=frozenset({"busy"}),
    )
    assert plan.selected_game_ids == [4]
    reasons = {s.game_id: s.reason for s in plan.skipped}
    assert reasons == {1: "already_scored", 2: "already_called", 3: "player_occupied"}
    # 占用球员的明细
    detail3 = next(s.detail for s in plan.skipped if s.game_id == 3)
    assert "busy" in detail3


def test_held_courts_are_skipped_in_assignment_but_list_preserved():
    games = {1: qg(1, 0, ["a", "b", "c", "d"]), 2: qg(2, 1, ["e", "f", "g", "h"])}
    plan = select_batch(
        [1, 2],
        games,
        offered_courts=[5, 6, 7],
        held_courts=frozenset({6}),
        held_players=set(),
    )
    assert plan.free_courts == [5, 7]
    assert [(c.game_id, c.court_no) for c in plan.calls] == [(1, 5), (2, 7)]


def test_court_count_limits_selected_number():
    games = {i: qg(i, i, [f"p{i}_{j}" for j in range(4)]) for i in range(5)}
    plan = select_batch(
        [0, 1, 2, 3, 4], games, offered_courts=[1, 2], held_courts=set(), held_players=set()
    )
    assert plan.selected_game_ids == [0, 1]
    assert all(c.court_no in (1, 2) for c in plan.calls)


def test_no_free_court_yields_empty_plan():
    games = {1: qg(1, 0, ["a", "b", "c", "d"])}
    plan = select_batch([1], games, offered_courts=[1], held_courts={1}, held_players=set())
    assert plan.calls == []
    assert plan.skipped[0].reason == "court_shortage"


def test_missing_game_marked_skipped():
    plan = select_batch([42], {}, offered_courts=[1], held_courts=set(), held_players=set())
    assert plan.calls == []
    assert plan.skipped[0].reason == "game_missing"


def test_twelve_candidates_all_selected_when_disjoint():
    ids = list(range(12))
    games = {i: qg(i, i, [f"g{i}p{j}" for j in range(4)]) for i in ids}
    plan = select_batch(
        ids, games, offered_courts=list(range(100, 112)), held_courts=set(), held_players=set()
    )
    assert len(plan.calls) == 12
    assert [c.court_no for c in plan.calls] == list(range(100, 112))


def test_enumeration_is_exact_for_conflict_graph():
    """随机小图上与暴力参照一致（这里直接验证一个含三角形冲突的情形）。"""
    # 4 局，球员冲突构成：G0 与 G1/G2 冲突，G1 与 G2 也冲突（共用 x），
    # G3 与所有局兼容。最大可行 = {G3 + 三者中至多一个} = 2 局；
    # 同 size 组 {G0,G3} / {G1,G3} / {G2,G3}，按候场顺序取含 G0 的组。
    games = {
        0: qg(0, 0, ["x", "0a", "0b", "0c"]),
        1: qg(1, 1, ["x", "1a", "1b", "1c"]),
        2: qg(2, 2, ["x", "2a", "2b", "2c"]),
        3: qg(3, 3, ["z", "3a", "3b", "3c"]),
    }
    plan = select_batch(
        [0, 1, 2, 3], games, offered_courts=[1, 2], held_courts=set(), held_players=set()
    )
    assert plan.selected_game_ids == [0, 3]
