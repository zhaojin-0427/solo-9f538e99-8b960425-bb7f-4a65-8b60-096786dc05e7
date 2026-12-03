"""批量叫场 + 改分复场 的 API 集成测试（独立临时 SQLite，TestClient）。

覆盖：
* 鉴权（无 Key/错 Key 401；前台/助理/裁判 Key 均可叫场）；
* 批量排选的“最多局数 + 候场字典序”经 HTTP 落地；
* 只选没报过球也没叫过场的局；已占用场地/球员的边界；
* 入参校验（最多 12 局、列表不重复）与别名兼容；
* 并发交错：互不争用的批次全部办完；争用同场地的批次最终占用不超卖；
* 局末释放占用并可被新局（含同名兼项球员）复用；
* 裁判改分让已叫场结束局复场：成功取回原场地+四球员；
  任一项被其他局占用则退回更正、比分与分配照旧并留审计。
"""

from __future__ import annotations

import os
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

_TMP = tempfile.mkdtemp(prefix="court-call-test-")
_DB = os.path.join(_TMP, "court.db")
os.environ.setdefault("SCORE_DB_PATH", _DB)
os.environ["UMPIRE_API_KEY"] = "umpire-key"
os.environ["ASSISTANT_API_KEY"] = "assistant-key"
os.environ["FRONTDESK_API_KEY"] = "frontdesk-key"

from fastapi.testclient import TestClient  # noqa: E402

from app.config import settings  # noqa: E402
from app.main import app  # noqa: E402

# 与同进程内其它测试模块共用 app/settings 时，把本模块库指到独立文件。
object.__setattr__(settings, "db_path", _DB)

UMPIRE = {"X-API-Key": "umpire-key"}
ASSISTANT = {"X-API-Key": "assistant-key"}
FRONTDESK = {"X-API-Key": "frontdesk-key"}

_seq_lock = threading.Lock()
_name_seq = 0
_court_seq = 5000


def unique_names(tag: str = "p") -> list[str]:
    global _name_seq
    with _seq_lock:
        _name_seq += 1
        n = _name_seq
    token = uuid.uuid4().hex[:8]
    return [f"{tag}{n}-A-{token}", f"{tag}{n}-B-{token}",
            f"{tag}{n}-C-{token}", f"{tag}{n}-D-{token}"]


def fresh_courts(n: int) -> list[int]:
    global _court_seq
    with _seq_lock:
        base = _court_seq
        _court_seq += n
    return list(range(base, base + n))


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def create_game(client: TestClient, names: list[str] | None = None, headers=UMPIRE):
    names = names or unique_names()
    resp = client.post(
        "/games",
        headers=headers,
        json={
            "team1": {"left": names[0], "right": names[1]},
            "team2": {"left": names[2], "right": names[3]},
            "first_server_team": 1,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["game_id"], names


def end_game(client: TestClient, game_id: int) -> dict:
    board = None
    for _ in range(21):
        board = client.post(
            f"/games/{game_id}/rallies", headers=ASSISTANT, json={"winner": 1}
        ).json()
    assert board["ended"] is True, board
    assert board["score"] == {"1": 21, "2": 0}
    return board


def call_batch(client, courts, games, headers=UMPIRE, path="/court-calls", body=None):
    return client.post(
        path, headers=headers, json=body or {"courts": courts, "games": games}
    )


def occupancy_maps(client):
    occ = client.get("/courts/occupancy", headers=UMPIRE).json()
    courts = {c["court_no"]: c for c in occ["courts"]}
    players = {p["player"]: p for p in occ["players"]}
    return courts, players


# ---------- 鉴权与基本落库 ----------


def test_call_auth_required_and_frontdesk_role(client):
    resp = client.post("/court-calls", json={"courts": [1], "games": [1]})
    assert resp.status_code == 401
    resp = client.post(
        "/court-calls", headers={"X-API-Key": "bad-key"},
        json={"courts": [1], "games": [1]},
    )
    assert resp.status_code == 401
    # 前台 Key 通过鉴权（局不存在 -> 404，而不是 401/403）
    resp = call_batch(client, fresh_courts(1), [999999], headers=FRONTDESK)
    assert resp.status_code == 404, resp.text
    # 助理 Key 也可叫场
    gid, _ = create_game(client)
    resp = call_batch(client, fresh_courts(1), [gid], headers=ASSISTANT)
    assert resp.status_code == 201, resp.text


def test_batch_basic_response_and_occupancy(client):
    g1, n1 = create_game(client)
    g2, n2 = create_game(client)
    courts = fresh_courts(2)
    resp = call_batch(client, courts, [g1, g2], headers=FRONTDESK)
    assert resp.status_code == 201, resp.text
    out = resp.json()
    assert out["selected_count"] == 2
    assert out["requested_courts"] == courts
    assert out["queue"] == [g1, g2]
    assert [
        (c["game_id"], c["court_no"], c["queue_position"]) for c in out["calls"]
    ] == [(g1, courts[0], 1), (g2, courts[1], 2)]
    assert out["calls"][0]["players"] == n1
    assert out["calls"][1]["players"] == n2

    court_map, player_map = occupancy_maps(client)
    assert court_map[courts[0]]["game_id"] == g1
    assert court_map[courts[1]]["game_id"] == g2
    for name in n1:
        assert player_map[name]["game_id"] == g1
        assert player_map[name]["court_no"] == courts[0]
    for name in n2:
        assert player_map[name]["game_id"] == g2

    batches = client.get("/court-calls", headers=UMPIRE).json()
    batch = next(b for b in batches if b["batch_id"] == out["batch_id"])
    assert batch["selected_count"] == 2
    assert {c["game_id"] for c in batch["calls"]} == {g1, g2}


# ---------- 排选规则经 HTTP 落地 ----------


def test_api_max_cardinality_then_waiting_order_tiebreak(client):
    shared = f"兼项共享{uuid.uuid4().hex[:8]}"
    g0, n0 = create_game(
        client, [shared, f"u0a{uuid.uuid4().hex[:6]}",
                 f"u0b{uuid.uuid4().hex[:6]}", f"u0c{uuid.uuid4().hex[:6]}"]
    )
    g1, n1 = create_game(
        client, [shared, f"u1a{uuid.uuid4().hex[:6]}",
                 f"u1b{uuid.uuid4().hex[:6]}", f"u1c{uuid.uuid4().hex[:6]}"]
    )
    g2, n2 = create_game(client)
    g3, n3 = create_game(client)
    courts = fresh_courts(3)

    resp = call_batch(client, courts, [g0, g1, g2, g3])
    assert resp.status_code == 201, resp.text
    out = resp.json()
    # 两组同为 3 局时，首个去留分歧是队列第 1 位的 g0：选 {g0,g2,g3}
    assert [c["game_id"] for c in out["calls"]] == [g0, g2, g3]
    assert [c["court_no"] for c in out["calls"]] == courts
    skipped = {s["game_id"]: s for s in out["skipped"]}
    assert set(skipped) == {g1}
    assert skipped[g1]["reason"] == "player_conflict_in_batch"
    assert str(g0) in skipped[g1]["detail"] or "兼项" in skipped[g1]["detail"]

    # 落库占用与回包一致：shared 归 g0，g1 未产生任何占用
    court_map, player_map = occupancy_maps(client)
    assert court_map[courts[0]]["game_id"] == g0
    assert court_map[courts[1]]["game_id"] == g2
    assert court_map[courts[2]]["game_id"] == g3
    assert player_map[shared]["game_id"] == g0
    assert all(p["game_id"] != g1 for p in player_map.values())


def test_selection_only_from_pristine_uncalled_games(client):
    g_scored, _ = create_game(client)
    client.post(
        f"/games/{g_scored}/rallies", headers=ASSISTANT, json={"winner": 1}
    )

    g_called, _ = create_game(client)
    court_called = fresh_courts(1)[0]
    assert call_batch(client, [court_called], [g_called]).json()["selected_count"] == 1

    g_fresh, _ = create_game(client)
    court_new = fresh_courts(1)[0]
    resp = call_batch(client, [court_new], [g_scored, g_called, g_fresh])
    out = resp.json()
    assert [c["game_id"] for c in out["calls"]] == [g_fresh]
    reasons = {s["game_id"]: s["reason"] for s in out["skipped"]}
    assert reasons[g_scored] == "already_scored"
    assert reasons[g_called] == "already_called"

    # 叫过的局打完释放后，仍属“叫过场”，永远不再进入选择池
    end_game(client, g_called)
    court_map, _ = occupancy_maps(client)
    assert court_called not in court_map

    g_another, _ = create_game(client)
    court_again = fresh_courts(1)[0]
    resp = call_batch(client, [court_again], [g_called, g_another])
    out = resp.json()
    assert [c["game_id"] for c in out["calls"]] == [g_another]
    final_reason = {s["game_id"]: s["reason"] for s in out["skipped"]}[g_called]
    # 打完的叫场局同时满足“报过球”和“叫过场”，任一排除原因都正确
    assert final_reason in ("already_called", "already_scored")


def test_occupied_offered_court_is_not_assigned(client):
    ga, _ = create_game(client)
    court_a = fresh_courts(1)[0]
    assert call_batch(client, [court_a], [ga]).json()["selected_count"] == 1

    gb, _ = create_game(client)
    gc, _ = create_game(client)
    free_court = fresh_courts(1)[0]
    resp = call_batch(client, [court_a, free_court], [gb, gc])
    out = resp.json()
    # 只有一个空闲场地 -> 最多叫 1 局，候场优先取 gb 并分到 free_court
    assert [c["game_id"] for c in out["calls"]] == [gb]
    assert out["calls"][0]["court_no"] == free_court


def test_request_validation_limits_and_aliases(client):
    gid, _ = create_game(client)

    resp = client.post(
        "/court-calls", headers=UMPIRE,
        json={"courts": [1, 2], "games": list(range(13))},
    )
    assert resp.status_code == 422

    resp = client.post(
        "/court-calls", headers=UMPIRE,
        json={"courts": [3, 3], "games": [gid]},
    )
    assert resp.status_code == 422

    resp = client.post(
        "/court-calls", headers=UMPIRE,
        json={"courts": [3], "games": [gid, gid]},
    )
    assert resp.status_code == 422

    resp = client.post(
        "/court-calls", headers=UMPIRE, json={"courts": [], "games": [gid]}
    )
    assert resp.status_code == 422

    resp = call_batch(client, fresh_courts(1), [1234567])
    assert resp.status_code == 404

    # 别名请求体 + 下划线路径
    g_alias, _ = create_game(client)
    court_alias = fresh_courts(1)[0]
    resp = client.post(
        "/court_calls",
        headers=ASSISTANT,
        json={"court_numbers": [court_alias], "game_ids": [g_alias]},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["calls"][0]["court_no"] == court_alias


# ---------- 并发交错 ----------


def test_concurrent_disjoint_batches_all_finish(client):
    """不争球员和场地的多批并发：每批都完整办完，占用数与请求一致。"""
    plan = []
    for _ in range(8):
        games = [create_game(client)[0] for _ in range(2)]
        courts = fresh_courts(2)
        plan.append((courts, games))

    def fire(item):
        courts, games = item
        return call_batch(client, courts, games, headers=ASSISTANT)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(fire, plan))

    assert all(r.status_code == 201 for r in results)
    assert sum(r.json()["selected_count"] for r in results) == 16
    court_map, player_map = occupancy_maps(client)
    for courts, _ in plan:
        for c in courts:
            assert c in court_map
    assert len(player_map) >= 16 * 4


def test_concurrent_batches_contending_same_courts_no_over_sell(client):
    """六批并发争抢同两片场地：串行提交后总占用不超过场地数，且无重复占用。"""
    shared_courts = fresh_courts(2)
    queues = [[create_game(client)[0] for _ in range(2)] for _ in range(6)]

    def fire(queue):
        return call_batch(client, shared_courts, queue)

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(fire, queues))

    assert all(r.status_code == 201 for r in results)
    total_calls = sum(r.json()["selected_count"] for r in results)
    assert total_calls == 2  # 两片场地最终各归一局；其余批次重算后为空批

    court_map, player_map = occupancy_maps(client)
    on_shared = [court_map[c] for c in shared_courts if c in court_map]
    assert len(on_shared) == 2
    assert len({h["game_id"] for h in on_shared}) == 2
    # 球员占用主键全局唯一
    names = list(player_map)
    assert len(names) == len(set(names))


# ---------- 局末释放 ----------


def test_game_end_releases_and_reuse_court_and_names(client):
    g, names = create_game(client)
    court = fresh_courts(1)[0]
    assert call_batch(client, [court], [g]).json()["selected_count"] == 1

    end_game(client, g)
    court_map, player_map = occupancy_maps(client)
    assert court not in court_map
    assert not any(name in player_map for name in names)

    # 新局登记了相同四名球员（兼项）并使用同一场地：释放后可立即叫场
    g2, _ = create_game(client, names=names)
    resp = call_batch(client, [court], [g2])
    assert resp.status_code == 201, resp.text
    assert resp.json()["calls"][0]["game_id"] == g2
    court_map, player_map = occupancy_maps(client)
    assert court_map[court]["game_id"] == g2
    assert all(player_map[name]["game_id"] == g2 for name in names)


# ---------- 裁判改分复场 ----------


def test_correction_reopens_ended_called_game_and_reacquires(client):
    g, names = create_game(client)
    court = fresh_courts(1)[0]
    call_batch(client, [court], [g])
    end_game(client, g)

    # 更正第 21 球 1->2：重放为 20:1，局重新进行 -> 取回原场地与四球员
    resp = client.patch(
        f"/games/{g}/rallies/21", headers=UMPIRE, json={"new_winner": 2}
    )
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["accepted"] is True, out
    sb = out["scoreboard"]
    assert sb["ended"] is False
    assert sb["score"] == {"1": 20, "2": 1}

    court_map, player_map = occupancy_maps(client)
    assert court_map[court]["game_id"] == g
    assert all(player_map[name]["game_id"] == g for name in names)

    # 复场后再打一球到 21:1 结束，占用应再次释放（生命周期闭环）
    board = client.post(
        f"/games/{g}/rallies", headers=UMPIRE, json={"winner": 1}
    ).json()
    assert board["ended"] is True and board["score"] == {"1": 21, "2": 1}
    court_map, player_map = occupancy_maps(client)
    assert court not in court_map
    assert not any(name in player_map for name in names)


def test_correction_reopen_conflict_on_court_rejects_and_keeps_state(client):
    ga, _ = create_game(client)
    court = fresh_courts(1)[0]
    call_batch(client, [court], [ga])
    end_game(client, ga)

    # 原场地已被另一局 gb 占用
    gb, _ = create_game(client)
    assert call_batch(client, [court], [gb]).json()["selected_count"] == 1

    resp = client.patch(
        f"/games/{ga}/rallies/21", headers=UMPIRE, json={"new_winner": 2}
    )
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["accepted"] is False
    assert out["first_extraneous_seq"] is None
    assert str(court) in out["reject_reason"]
    assert str(gb) in out["reject_reason"]
    assert "退回" in out["reject_reason"]

    # 比分照旧：ga 仍是 21:0 结束
    sb = client.get(f"/games/{ga}/scoreboard").json()
    assert sb["ended"] is True
    assert sb["score"] == {"1": 21, "2": 0}
    rallies = client.get(f"/games/{ga}/rallies", headers=UMPIRE).json()
    assert [r["winner"] for r in rallies][-1] == 1

    # 分配照旧：场地仍归 gb；ga 没有任何占用
    court_map, player_map = occupancy_maps(client)
    assert court_map[court]["game_id"] == gb
    assert all(h["game_id"] != ga for h in court_map.values())
    assert all(p["game_id"] != ga for p in player_map.values())

    # 拒绝审计落库
    audits = client.get(f"/games/{ga}/corrections", headers=UMPIRE).json()
    last = audits[-1]
    assert last["accepted"] == 0
    assert "占用" in (last["reject_reason"] or "")


def test_correction_reopen_conflict_on_player_rejects(client):
    shared = f"共用球员{uuid.uuid4().hex[:8]}"
    gf, _ = create_game(
        client, [shared, f"f1{uuid.uuid4().hex[:6]}",
                 f"f2{uuid.uuid4().hex[:6]}", f"f3{uuid.uuid4().hex[:6]}"]
    )
    court_f = fresh_courts(1)[0]
    call_batch(client, [court_f], [gf])
    end_game(client, gf)

    gh, _ = create_game(
        client, [shared, f"h1{uuid.uuid4().hex[:6]}",
                 f"h2{uuid.uuid4().hex[:6]}", f"h3{uuid.uuid4().hex[:6]}"]
    )
    court_h = fresh_courts(1)[0]
    call_batch(client, [court_h], [gh])

    resp = client.patch(
        f"/games/{gf}/rallies/21", headers=UMPIRE, json={"new_winner": 2}
    )
    out = resp.json()
    assert out["accepted"] is False
    assert shared in out["reject_reason"]
    assert str(gh) in out["reject_reason"]

    sb = client.get(f"/games/{gf}/scoreboard").json()
    assert sb["ended"] is True and sb["score"] == {"1": 21, "2": 0}
    _, player_map = occupancy_maps(client)
    assert player_map[shared]["game_id"] == gh
