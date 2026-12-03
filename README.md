# 羽毛球双打单局记分 + 前台批量叫场服务（FastAPI + SQLite）

记错一球也能改，记分屏始终给出**同一入账状态**下的正确比分、下一发球员与左右区；
裁判更正旧球时按入账先后整局重放，若更正会让已记的后续球落在局末之后，
整笔更正退回并指出首个越界球。

前台还提供**批量叫场**接口：一次提交场地号列表与按候场先后排列的局号
（最多 12 局），系统只从「没报过球、也没叫过场」的局中，按当前占用
精确选出**最多的局**（兼项球员与场地互不重叠）；局数相同则按候场顺序
在两组首个去留分歧处取包含更早局的一组。整批原子生效，每局占用自己的
场地与四名登记球员；局末自动释放；裁判改分若让已叫场的结束局复场，
会取回原场地与四名球员，任一项目被其他局占用则退回更正、比分与分配照旧。

## 规则实现

采用 BWF 21 分每球得分制双打规则：

| 事件 | 加分 | 发球权 | 站位 |
| --- | --- | --- | --- |
| 发球队赢球 | 胜方 +1 | 保留 | **交换本队左右位** |
| 接发队赢球 | 胜方 +1 | 接过发球权 | 双方都**不换位** |

- 发球方当前分数**偶数在右区、奇数在左区**，发球员取本队该区队员。
- 结束条件：一方到 21 分且至少领先 2 分；20:20 后需领先 2 分，
  但**先到 30 分立即结束**（30 封顶）。
- 左/右区均以持拍该队自己的场区视角命名，随每队交换站位更新。

## 数据模型（SQLite，WAL 模式）

- `games`：双方初始左右站位（JSON）、首发队、局结束标记与胜方。
- `rallies`：逐球记录，`(game_id, seq)` 唯一，`seq` 即局内入账先后序号。
- `corrections`：更正审计（含被退回的更正、退回原因、首个越界球号）。
- `court_call_batches`：批量叫场批次（提交的场地号列表、候场局号顺序、叫中数）。
- `court_assignments`：叫场分配台账，`UNIQUE(game_id)` —— 每局最多叫场一次；
  记录原场地、四名登记球员 JSON、`held/released` 状态与释放时间，改分复场时复用。
- `court_holds` / `player_holds`：**当前生效占用**，分别以 `court_no`、
  `player_name` 为主键，从数据库层保证「一片场地同一时刻一局」
  「一名登记球员同一时刻至多在一局」。局末删除行，复场时重新插入。

任何局面都从开局配置 + 逐球胜方**重放**得到，不缓存易腐状态：

1. 报新球：局锁 + `BEGIN IMMEDIATE` 事务内追加，再整局回放核对，
   局末同步写 `ended/winner`；已结束的局再报球返回 409。
2. 更正旧球：事务外先预演整局（替换该球胜方后重放），
   若发现首个越界球则**不修改任何逐球数据**，仅写一条拒绝审计；
   通过则在单事务内替换胜方、写接受审计、更新局末标记。
3. 记分屏：一次请求、一个连接内重放整局，比分/下一发球/左右区/胜方
   必然来自同一入账状态，响应里带 `entry_seq`（已入账生效球数）便于核对。

并发：进程内按局互斥锁 + SQLite 立即型写事务 + `busy_timeout`，
裁判更正与助理同时报球按入账先后串行化。批量叫场采用「事务外快照纯排选
（≤12 局枚举全部子集）+ `BEGIN IMMEDIATE` 写事务内用最新占用重算并一次
性落库」两阶段：排选本身不持写锁，互不争用球员/场地的另一批可以先办完；
提交时整批插入批次、台账与 holds，任一约束冲突则整批回滚（409）。
`court_holds`/`player_holds` 的主键是最终硬约束。

## 角色与鉴权

请求头 `X-API-Key`（可在环境变量覆盖，见下）：

| Key（默认值） | 角色 | 权限 |
| --- | --- | --- |
| `umpire-key` | 裁判 | 开局、报新球、**更正旧球**、查审计、**批量叫场/占用查询** |
| `assistant-key` | 助理 | 开局、报新球、**批量叫场/占用查询** |
| `frontdesk-key` | 前台 | **批量叫场、查批次与当前占用** |

无 Key/错 Key → 401；助理调更正接口 → 403。
（批量叫场接口三种 Key 均可调用，便于前台与裁判/助理协同。）

## 启动（Docker Compose）

```bash
docker compose up --build
# 服务： http://localhost:8000
# 演示文档（可直接在页面 Authorize 后试接口）： http://localhost:8000/docs
```

数据保存在命名卷 `badminton-data` 的 `/data/badminton.db`（沿用既有 SQLite 卷，
旧库启动时自动 `CREATE TABLE IF NOT EXISTS` 升级叫场相关表）。
生产环境请通过环境变量覆盖 Key：`UMPIRE_API_KEY`、`ASSISTANT_API_KEY`、
`FRONTDESK_API_KEY`、`SCORE_DB_PATH`、`SQLITE_BUSY_TIMEOUT_MS`。

本地无 Docker 时的等价启动：

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/games` | 开局：双方初始左右站位 + 首发队 |
| GET | `/games/{id}/scoreboard` | 记分屏：比分、下一发球/接发球员、左右区、胜方 |
| POST | `/games/{id}/rallies` | 报新球（裁判/助理）；局末同事务释放场地与球员占用 |
| PATCH | `/games/{id}/rallies/{seq}` | 裁判更正第 seq 球胜方；改分复场冲突时退回 |
| GET | `/games/{id}/rallies` | 逐球胜方（按入账先后） |
| GET | `/games/{id}/corrections` | 更正审计记录 |
| POST | `/court-calls` | **前台批量叫场**：`{courts:[场地号], games:[候场局号≤12]}`，整批原子生效（别名 `/court_calls`、`/call-batch`；请求字段也接受 `court_numbers`/`game_ids` 等） |
| GET | `/court-calls` | 全部叫场批次及其叫到的局号/场地/球员 |
| GET | `/courts/occupancy` | 当前生效的场地占用与球员占用 |
| GET | `/health` | 健康检查 |

记分屏响应示例（进行中）：

```json
{
  "game_id": 2,
  "entry_seq": 3,
  "score": {"1": 1, "2": 2},
  "positions": {
    "1": {"left": "甲右", "right": "甲左"},
    "2": {"left": "乙右", "right": "乙左"}
  },
  "next_server": {"team": 2, "side": "right", "player": "乙左"},
  "next_receiver": {"team": 1, "side": "right", "player": "甲左"},
  "ended": false,
  "winner_team": null,
  "end_reason": null
}
```

更正被退回时（HTTP 200，业务拒绝，数据不变）：

```json
{
  "accepted": false,
  "first_extraneous_seq": 41,
  "reject_reason": "更正第 39 球会使本局提前结束，第 41 球及之后的已记球落在局末之后，更正已退回",
  ...
}
```

## 批量叫场（前台）

### 请求

`POST /court-calls`（请求头 `X-API-Key`：`frontdesk-key` / `umpire-key` / `assistant-key` 均可）：

```json
{
  "courts": [1, 2, 3],
  "games": [10, 12, 15, 18]
}
```

- `courts`：场地号列表（正整数、不重复）；其中当前已被其他进行中局占用的场地
  会被自动跳过，其余按列表顺序作为场地分配顺序。
- `games`：**按候场先后排列**的局号列表，1～12 个、不重复；局号即 `POST /games`
  返回的 `game_id`，四名球员以开局登记姓名为准（精确匹配，兼项=同名）。

### 排选规则（`app/scheduling.py`，纯函数 + 子集枚举）

1. 资格过滤：局存在、`rallies` 数为 0（**没报过球**）、`court_assignments`
   中无记录（**没叫过场**，释放后也不算）、四名球员当前都不在 `player_holds`
   中（没有被其他进行中的局占用）。
2. 可行组合：入选局两两之间不得共用任何登记姓名（兼项球员不能在两片场地
   同时开打），且局数不超过请求列表中空闲场地数。
3. 第一目标 **叫出最多的局**：对至多 12 个候选枚举全部 `2^12` 个子集，
   取可行且规模最大者（贪心在冲突图上可能少叫，例如早局与两个互容晚局
   都冲突时，最优是两个晚局）。
4. 同局数 tie-break：把每个组合写成整条候场队列的 0/1 包含向量，
   字典序最大者胜出 —— 即按候场顺序找到两组**第一个去留不同的局**，
   选包含它的那一组。
5. 场地分配确定性：选中局按候场顺序，依次占用空闲场地列表的第 1、2、… 个。

### 回包（整批生效）

```json
{
  "batch_id": 1,
  "requested_courts": [8622, 8623, 8624],
  "queue": [1, 2, 3, 4],
  "selected_count": 3,
  "calls": [
    {"game_id": 1, "court_no": 8622, "queue_position": 1,
     "players": ["兼项xxx", "1b", "1c", "1d"]},
    {"game_id": 3, "court_no": 8623, "queue_position": 3, "players": ["…"]},
    {"game_id": 4, "court_no": 8624, "queue_position": 4, "players": ["…"]}
  ],
  "skipped": [
    {"game_id": 2, "queue_position": 2, "reason": "player_conflict_in_batch",
     "detail": "与同批叫到的局 1 有兼项球员冲突"}
  ]
}
```

`skipped[].reason` 取值：`game_missing` / `already_scored` / `already_called` /
`player_occupied`（排选快照时球员已被其他局占用）/ `player_conflict_in_batch` /
`court_shortage` / `not_in_optimal_group`。请求体校验失败（超过 12 局、
列表重复、空列表等）→ 422；任一局号不存在 → 404 且整批不受理。

**原子与并发**：批次、分配台账、`court_holds`/`player_holds` 在同一个
`BEGIN IMMEDIATE` 事务内写入，要么全部生效要么全部回滚；提交前用最新占用
快照重算同一确定性算法，因此排选期间抢先办完的不相关批次会被正确纳入。
`GET /court-calls` 查批次台账，`GET /courts/occupancy` 查实时占用。

### 局末释放与裁判改分复场

- 报球使一局回放至结束时，`add_rally` 在同一事务内删除该局的
  `court_holds`/`player_holds` 并把台账置为 `released` —— 场地与四名球员
  立即可被后续批次选用（同名兼项球员打完即可上另一片场地）。
- 裁判更正旧球后整局重放：若更正会让一个**已叫场且已结束**的局重新变成
  进行中（典型：21:0 中更正最后一球为对方得分 → 20:1），`correct_rally`
  在写事务内检查其**原场地**与**四名登记球员**的当前占用并取回
  （holds 重新插入、台账回到 `held`）。
- 取回时只要有**一项**（场地或任一球员）已被其他局占用，就按既有更正
  审计模式退回：本次比分修改不写入、局结束标记与分配保持原样，返回
  `200 {"accepted": false, "reject_reason": "…场地 X 已被局 Y 占用…"}`，
  并在 `corrections` 表留 `accepted=0` 审计。

## 测试与实测

```bash
pip install -r requirements-dev.txt
pytest -q                     # 42 个测试：记分规则单测 + API 集成 + 叫场排选/并发/复场
bash scripts/e2e.sh           # 对运行中的服务做记分流程 curl 端到端实测
bash scripts/e2e_court_calls.sh  # 批量叫场：排选取舍、交错并发、局末释放、改分复场/冲突退回
```

`scripts/e2e_court_calls.sh` 每轮用时间戳生成唯一球员名与场地号基址，
可对持久化 SQLite 卷反复执行；脚本内对每一步都有 `jq` 断言，失败即非零退出。
本轮在无 Docker 的构建沙箱中以等价 `uvicorn` + 同一 SQLite 路径完成实测，
结果与报告见 `REPORT.md`。

## 待补项 / 已知边界

- 鉴权为演示级静态 API Key；生产应换 OIDC/JWT 或网关鉴权，并经密钥管理注入。
- 进程内局锁只覆盖单容器单进程；多副本水平扩展时需把串行化下沉到数据库
  （`BEGIN IMMEDIATE` 已具备跨进程写串行，必要时再加应用层分布式锁）。
- 仅支持单局；多局团体赛、换边间歇、弃权判定、分页查询未纳入本版。
- 更正采用“替换胜方后整局重放”模型，不支持插入/删除球（改入账长度）。
- 时间戳使用 SQLite `datetime('now')`（UTC），未做本地化展示。
- 批量叫场目前只有“提交队列 → 系统排选”的批量接口，尚无叫场撤销/换场、
  候场队列持久化排序管理、场地台账登记（场地号以请求列表为准）与前台页面；
  `/docs` 即本版演示界面。
- 排选在候选 ≤12 时用全子集枚举（精确最优）；若未来放宽到更大队列，
  需改为带剪枝的搜索/最大权独立集求解。
