#!/usr/bin/env bash
# 批量叫场 + 交错并发 + 裁判改分复场 的端到端实测。
# 对运行中的服务（默认 http://127.0.0.1:8000）用 curl + jq 走完整流程。
# 每轮用时间戳生成唯一球员名/场地号基址，可对持久化 SQLite 卷重复执行。
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
UMPIRE=(-H 'Content-Type: application/json' -H 'X-API-Key: umpire-key')
ASSIST=(-H 'Content-Type: application/json' -H 'X-API-Key: assistant-key')
FRONT=(-H 'Content-Type: application/json' -H 'X-API-Key: frontdesk-key')

RUN="$(date +%s)$((RANDOM % 1000))"
CB=$(( 2000 + (RUN % 7000) ))   # 本轮场地号基址，避免与历史数据的活跃占用相撞
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

say() { printf '\n=== %s ===\n' "$1"; }
fail() { echo "ASSERT FAIL: $*" >&2; exit 1; }

# mk_game 姓名1..4 -> 打印新局号
mk_game() {
  local n1="$1" n2="$2" n3="$3" n4="$4"
  curl -s -X POST "$BASE/games" "${UMPIRE[@]}" \
    --data-binary "$(jq -n --arg a "$n1" --arg b "$n2" --arg c "$n3" --arg d "$n4" \
      '{team1:{left:$a,right:$b},team2:{left:$c,right:$d},first_server_team:1}')" \
    | jq -e '.game_id'
}

# batch_to_file 输出文件 场地JSON数组 局号JSON数组 然后是 curl 头参数...
batch_to_file() {
  local out="$1" courts="$2" games="$3"; shift 3
  curl -s -X POST "$BASE/court-calls" "$@" \
    --data-binary "$(jq -n --argjson c "$courts" --argjson g "$games" \
      '{courts:$c,games:$g}')" > "$out"
}

# 让一局由 1 队连赢 21 球结束（21:0）
end_game_team1() {
  local gid="$1" i
  for i in $(seq 1 21); do
    curl -s -X POST "$BASE/games/$gid/rallies" "${ASSIST[@]}" \
      -d '{"winner":1}' >/dev/null
  done
}

occupancy() { curl -s "$BASE/courts/occupancy" -H 'X-API-Key: umpire-key'; }

say "0. 服务与 /docs、OpenAPI 新路径"
curl -s "$BASE/health"; echo
curl -s -o /dev/null -w 'GET /docs -> %{http_code}\n' "$BASE/docs"
curl -s "$BASE/openapi.json" \
  | jq -e '.paths["/court-calls"].post and .paths["/courts/occupancy"].get' >/dev/null \
  && echo 'openapi 包含 POST /court-calls 与 GET /courts/occupancy'

say "1. 鉴权：无 Key 批量叫场应 401；前台 Key 可用"
curl -s -o /dev/null -w 'no-key POST /court-calls -> %{http_code}（期望 401）\n' \
  -X POST "$BASE/court-calls" -H 'Content-Type: application/json' \
  -d '{"courts":[1],"games":[1]}'
curl -s -o /dev/null -w 'frontdesk POST /court-calls(不存在局) -> %{http_code}（期望 404，证明过鉴权）\n' \
  -X POST "$BASE/court-calls" "${FRONT[@]}" -d '{"courts":[1],"games":[999999]}'

say "2. 排选规则：4 局队列，G0/G1 共用兼项球员；最优同局数组取含最早分歧 G0 的一组"
SHARED="兼项$RUN"
# G0 与 G1 的第一名球员必须是**完全相同的登记姓名**，才构成兼项冲突
G0=$(mk_game "$SHARED" "${RUN}0b" "${RUN}0c" "${RUN}0d")
G1=$(mk_game "$SHARED" "${RUN}1b" "${RUN}1c" "${RUN}1d")
G2=$(mk_game "${RUN}2a" "${RUN}2b" "${RUN}2c" "${RUN}2d")
G3=$(mk_game "${RUN}3a" "${RUN}3b" "${RUN}3c" "${RUN}3d")
C0=$CB; C1=$((CB+1)); C2=$((CB+2))
echo "RUN=$RUN  games=[$G0,$G1,$G2,$G3]  courts=[$C0,$C1,$C2]  shared=$SHARED"
batch_to_file "$WORK/a.json" "[$C0,$C1,$C2]" "[$G0,$G1,$G2,$G3]" "${UMPIRE[@]}"
jq '{batch_id, selected_count, calls: [.calls[] | {game_id, court_no, queue_position}], skipped}' "$WORK/a.json"
jq -e "[.calls[].game_id] == [$G0,$G2,$G3]" "$WORK/a.json" >/dev/null || fail "场景2 选中局应为 G0,G2,G3"
jq -e "[.calls[].court_no] == [$C0,$C1,$C2]" "$WORK/a.json" >/dev/null || fail "场景2 场地分配应为列表顺序"
jq -e '.skipped[] | select(.game_id == '"$G1"') | .reason == "player_conflict_in_batch"' "$WORK/a.json" >/dev/null \
  || fail "场景2 G1 应因批内兼项冲突落选"
occupancy | jq -e "any(.players[]; .player == \"$SHARED\" and .game_id == $G0)" >/dev/null \
  || fail "场景2 共用球员应挂在 G0"

say "3. 交错叫场 A：两批互不争用（球员/场地全不相交）并发提交，都应 2 局全叫"
P1=$(mk_game "${RUN}P1a" "${RUN}P1b" "${RUN}P1c" "${RUN}P1d")
P2=$(mk_game "${RUN}P2a" "${RUN}P2b" "${RUN}P2c" "${RUN}P2d")
P3=$(mk_game "${RUN}P3a" "${RUN}P3b" "${RUN}P3c" "${RUN}P3d")
P4=$(mk_game "${RUN}P4a" "${RUN}P4b" "${RUN}P4c" "${RUN}P4d")
XA0=$((CB+10)); XA1=$((CB+11)); XB0=$((CB+12)); XB1=$((CB+13))
batch_to_file "$WORK/x.json" "[$XA0,$XA1]" "[$P1,$P2]" "${ASSIST[@]}" &
batch_to_file "$WORK/y.json" "[$XB0,$XB1]" "[$P3,$P4]" "${FRONT[@]}" &
wait
jq '{batch_id, selected_count, calls: [.calls[] | {game_id, court_no}]}' "$WORK/x.json"
jq '{batch_id, selected_count, calls: [.calls[] | {game_id, court_no}]}' "$WORK/y.json"
jq -e '.selected_count == 2' "$WORK/x.json" >/dev/null || fail "交错A 批次X 应叫 2 局"
jq -e '.selected_count == 2' "$WORK/y.json" >/dev/null || fail "交错A 批次Y 应叫 2 局"

say "4. 交错叫场 B：三批并发争抢同两片场地（每批 2 局、球员互不相同），总叫出必须恰为 2"
CQ0=$((CB+20)); CQ1=$((CB+21))
QIDS=()
for i in 1 2 3; do
  for j in 1 2; do
    QIDS+=("$(mk_game "${RUN}Q${i}${j}a" "${RUN}Q${i}${j}b" "${RUN}Q${i}${j}c" "${RUN}Q${i}${j}d")")
  done
done
batch_to_file "$WORK/q1.json" "[$CQ0,$CQ1]" "[${QIDS[0]},${QIDS[1]}]" "${UMPIRE[@]}" &
batch_to_file "$WORK/q2.json" "[$CQ0,$CQ1]" "[${QIDS[2]},${QIDS[3]}]" "${UMPIRE[@]}" &
batch_to_file "$WORK/q3.json" "[$CQ0,$CQ1]" "[${QIDS[4]},${QIDS[5]}]" "${UMPIRE[@]}" &
wait
TOTAL=0
for f in "$WORK"/q1.json "$WORK"/q2.json "$WORK"/q3.json; do
  echo "--- $f ---"; jq '{batch_id, selected_count, calls: [.calls[] | {game_id, court_no}], skipped_count: (.skipped|length)}' "$f"
  TOTAL=$((TOTAL + $(jq '.selected_count' "$f")))
done
echo "三批合计叫出局数 = $TOTAL（期望 2）"
[ "$TOTAL" -eq 2 ] || fail "交错B 同场地争抢后总占用应为 2"
occupancy | jq -e "([.courts[] | select(.court_no == $CQ0 or .court_no == $CQ1)] | length) == 2" >/dev/null \
  || fail "交错B 两片争抢场地应各有一局"

say "5. 局末释放 + 改分复场（成功取回原场地与四名球员）"
GA=$(mk_game "${RUN}Ca" "${RUN}Cb" "${RUN}Cc" "${RUN}Cd")
CC=$((CB+30))
batch_to_file "$WORK/c.json" "[$CC]" "[$GA]" "${FRONT[@]}" >/dev/null
echo "叫场：局 $GA -> 场地 $CC"
end_game_team1 "$GA"
echo "已让局 $GA 连赢 21 球结束（21:0），占用应释放"
occupancy | jq -e "any(.courts[]; .court_no == $CC) | not" >/dev/null || fail "局末场地 $CC 应已释放"
CORR=$(curl -s -X PATCH "$BASE/games/$GA/rallies/21" "${UMPIRE[@]}" -d '{"new_winner":2}')
echo "$CORR" | jq '{accepted, reject_reason, scoreboard: {score: .scoreboard.score, ended: .scoreboard.ended}}'
jq -e '.accepted == true and .scoreboard.ended == false and .scoreboard.score == {"1":20,"2":1}' \
  <<<"$CORR" >/dev/null || fail "改分复场应被接受并重放为 20:1 进行中"
occupancy | jq -e "any(.courts[]; .court_no == $CC and .game_id == $GA)" >/dev/null \
  || fail "复场后原场地 $CC 应取回给局 $GA"
for n in "${RUN}Ca" "${RUN}Cb" "${RUN}Cc" "${RUN}Cd"; do
  occupancy | jq -e "any(.players[]; .player == \"$n\" and .game_id == $GA)" >/dev/null \
    || fail "复场后球员 $n 应取回给局 $GA"
done
echo "原场地与四名球员均已取回"

say "6. 改分复场冲突（场地被其他局占用）：更正退回，比分与分配照旧"
GD=$(mk_game "${RUN}Da" "${RUN}Db" "${RUN}Dc" "${RUN}Dd")
CD=$((CB+31))
batch_to_file "$WORK/d.json" "[$CD]" "[$GD]" "${UMPIRE[@]}" >/dev/null
end_game_team1 "$GD"
GE=$(mk_game "${RUN}Ea" "${RUN}Eb" "${RUN}Ec" "${RUN}Ed")
batch_to_file "$WORK/e.json" "[$CD]" "[$GE]" "${UMPIRE[@]}" >/dev/null
echo "局 $GD 已结束并释放场地 $CD；局 $GE 已叫到同一场地 $CD"
CORRD=$(curl -s -X PATCH "$BASE/games/$GD/rallies/21" "${UMPIRE[@]}" -d '{"new_winner":2}')
echo "$CORRD" | jq '{accepted, reject_reason}'
jq -e '.accepted == false
  and (.reject_reason | contains("场地 '"$CD"'"))
  and (.reject_reason | contains("局 '"$GE"'"))' <<<"$CORRD" >/dev/null || fail "场景6 应因场地冲突退回并指明占用局"
curl -s "$BASE/games/$GD/scoreboard" | jq -e '.ended == true and .score == {"1":21,"2":0}' >/dev/null \
  || fail "场景6 退回后 GD 比分应仍是 21:0 结束"
occupancy | jq -e "any(.courts[]; .court_no == $CD and .game_id == $GE)" >/dev/null \
  || fail "场景6 场地 $CD 分配应仍归 GE"
curl -s "$BASE/games/$GD/corrections" -H 'X-API-Key: umpire-key' \
  | jq -e '.[-1].accepted == 0 and (.[-1].reject_reason | contains("占用"))' >/dev/null \
  || fail "场景6 应有 accepted=0 的更正审计"

say "7. 改分复场冲突（兼项球员被其他局占用）：更正退回"
SHARED2="共球员$RUN"
GF=$(mk_game "$SHARED2" "${RUN}Fb" "${RUN}Fc" "${RUN}Fd")
CF=$((CB+32))
batch_to_file "$WORK/f.json" "[$CF]" "[$GF]" "${UMPIRE[@]}" >/dev/null
end_game_team1 "$GF"
GH=$(mk_game "$SHARED2" "${RUN}Hb" "${RUN}Hc" "${RUN}Hd")
CH=$((CB+33))
batch_to_file "$WORK/h.json" "[$CH]" "[$GH]" "${UMPIRE[@]}" >/dev/null
CORRE=$(curl -s -X PATCH "$BASE/games/$GF/rallies/21" "${UMPIRE[@]}" -d '{"new_winner":2}')
echo "$CORRE" | jq '{accepted, reject_reason}'
jq -e '.accepted == false
  and (.reject_reason | contains("球员 '"$SHARED2"'"))
  and (.reject_reason | contains("局 '"$GH"'"))' <<<"$CORRE" >/dev/null || fail "场景7 应因球员冲突退回并指明占用局"
occupancy | jq -e "any(.players[]; .player == \"$SHARED2\" and .game_id == $GH)" >/dev/null \
  || fail "场景7 共用球员应仍归 GH"

say "8. 收尾：批次台账与当前占用总览"
echo -n '批次总数: '; curl -s "$BASE/court-calls" -H 'X-API-Key: umpire-key' | jq 'length'
occupancy | jq '{active_courts: [.courts[].court_no], active_players: (.players|length)}'

echo
echo 'ALL COURT-CALL E2E STEPS DONE'
