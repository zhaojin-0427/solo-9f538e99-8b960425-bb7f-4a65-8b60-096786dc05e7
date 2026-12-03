# 批量叫场 + 改分复场 —— 收尾核对报告

日期：2026-12-03　工作区：`/workspace`（FastAPI + SQLite 羽毛球双打记分服务）

## 一、结论

题目要求的「前台批量叫场」已在既有记分服务上完整落地，并与原有记分/更正
流程打通：

- 新增 `POST /court-calls` 批量叫场接口（场地号列表 + 候场局号列表，≤12 局，
  球员按登记姓名精确识别），排选严格实现「只从没报过球也没叫过场的局里选 →
  按入账时占用叫出最多局 → 同局数按候场顺序首个去留分歧取包含它的一组」。
- 整批在单个 SQLite 立即型写事务内原子生效；每局落一条分配台账并占用
  自己的场地与四名球员（`court_holds.court_no`、`player_holds.player_name`
  主键硬约束）。
- 局末报球/更正回放至结束时同事务释放占用；裁判更正使已叫场的结束局
  复场时，在同一事务内取回原场地与四名球员；任一项被其他局占用即退回
  更正（`accepted=false` + 审计），比分与分配照旧。
- 并发设计保证排选阶段不持写锁，互不争用资源的批次可先提交；并发交错
  与改分复场冲突均有自动化测试和对活服务的 curl 实测。

**测试：`pytest tests/` → 42 passed**（原 19 个全部保持通过，新增 23 个）；
`ruff check app tests` 全过；两个 e2e 脚本对运行中的服务均 `exit=0`，
其中新脚本 `scripts/e2e_court_calls.sh` 完整覆盖交错叫场与改分复场。

> 环境限制：本构建沙箱内没有 Docker CLI / dockerd / `/var/run/docker.sock`
> （容器内是 Node 基础镜像，仅有镜像自带的 `docker-entrypoint.sh`），
> 因此无法在此字面执行 `docker compose up --build`。已用**等价方式**实测：
> 以 `requirements.txt`/`requirements-dev.txt` 安装同一套依赖，用
> `uvicorn app.main:app` 启动，环境变量与 compose 一致
> （`SCORE_DB_PATH` 指向 SQLite 文件、三个 Key、`SQLITE_BUSY_TIMEOUT_MS`），
> 并跑通全部 curl 端到端脚本；`docker-compose.yml` 经 YAML 解析校验，
> Dockerfile 无需新增依赖。在有 Docker 的环境执行
> `docker compose up --build` 后访问 http://localhost:8000/docs 即可演示。

## 二、需求逐条对照

| 题目要求 | 实现位置 | 验证 |
| --- | --- | --- |
| 兼项球员不能在两片场地同时开打 | `scheduling.select_batch` 批内球员两两互斥；`player_holds` 主键；提交时最新快照重算 | `test_api_max_cardinality_then_waiting_order_tiebreak`、e2e 场景 2/7 |
| 前台批量叫场接口，填场地号列表 + 候场先后局号，最多 12 局 | `POST /court-calls`（`CourtCallRequest`，`games` max_length=12；别名 `/court_calls`、`/call-batch`、`/court-calls/batch`；请求字段兼容 `court_numbers`/`game_ids`/`queue` 等） | `test_request_validation_limits_and_aliases`、e2e 场景 0/1 |
| 球员按登记姓名识别 | 姓名取自 `games.team1_positions/team2_positions` 开局登记的四人，精确字符串匹配；分配时快照入 `court_assignments.players` | `test_batch_basic_response_and_occupancy`、e2e 场景 5 |
| 只从没报过球也没叫过场的局里选 | 资格判定 `rally_count==0` 且 `court_assignments` 无该 `game_id`（释放后仍算叫过） | `test_selection_only_from_pristine_uncalled_games` |
| 按入账时的占用叫出最多的局 | 排选快照含全部 `court_holds/player_holds`；枚举 ≤12 候选全部子集，先最大化可行局数（受空闲场地数与球员互斥约束） | `tests/test_scheduling.py` 11 个纯函数用例（含贪心反例、冲突三角形） |
| 局数相同，按候场顺序找两组第一个去留不同的局，选包含它的一组 | 候场 0/1 包含向量字典序最大化（Python 元组比较 `(size, lex)` 取最大） | `test_equal_size_tiebreak_picks_group_containing_earlier_difference` 等 |
| 回包列出叫到的局号和场地 | `CourtCallBatchOut.calls[].{game_id,court_no,queue_position,players}`，按候场顺序、场地按请求空闲列表顺序确定性分配 | 全部 API/e2e 断言 |
| 整批生效，每局占用自己的场地和四名球员 | 单事务写 `court_call_batches`+`court_assignments`+`court_holds`+`player_holds`；`UNIQUE(game_id)` 与两个主键兜底，失败整批回滚 | `test_concurrent_*`、代码审查 |
| 排选期间不争球员和场地的另一批仍能先办完 | 阶段一事务外只读快照 + 纯枚举；阶段二 `BEGIN IMMEDIATE` 内用最新快照重算并落库，临界区仅短事务 | `test_concurrent_disjoint_batches_all_finish`（8 批×2 局并发全成）；e2e 场景 3 两批并发 |
| 局末释放占用 | `add_rally` 回放结束时同事务 `db.release_occupancy`（删 holds、台账置 released） | `test_game_end_releases_and_reuse_court_and_names`、e2e 场景 5 前段 |
| 裁判更正会让已叫场的结束局接着打，须取回原场地和四名球员 | `correct_rally` 检测 `row.ended and not trial_state.ended` 且有台账，写事务内冲突检查后 `reacquire_occupancy`（重插 holds、台账回 held） | `test_correction_reopens_ended_called_game_and_reacquires`、e2e 场景 5 |
| 有一项已被其他局占用就退回更正，比分和分配照旧 | 冲突即写 `accepted=0` 审计并返回 `CorrectionOut(accepted=false)`，不写比分/结束标记/占用 | `test_correction_reopen_conflict_on_court_rejects_and_keeps_state`、`..._on_player_rejects`、e2e 场景 6/7 |
| 沿用 SQLite 卷，Docker Compose 启动，/docs 演示 | 表结构随 `init_db` 幂等升级；`docker-compose.yml` 仍用命名卷 `badminton-data:/data`、`SCORE_DB_PATH=/data/badminton.db`，新增 `FRONTDESK_API_KEY`；FastAPI `/docs` 自动包含新接口 | `/docs -> 200`、`/openapi.json` 含新路径；compose YAML 校验通过 |
| 收尾核对、实测交错叫场和改分复场、写清功能/结果/待补 | 本报告 + `tests/test_court_calls.py` + `scripts/e2e_court_calls.sh` + README 新章节 | 见下 |

## 三、改动文件

新增：

- `app/scheduling.py` —— 纯排选核心：`QueueGame/PlannedCall/BatchPlan`、
  `select_batch()`（资格过滤 + 2^n 枚举 + 局数优先 + 候场字典序 tie-break
  + 确定性场地分配）、`find_occupancy_conflicts()`。
- `tests/test_scheduling.py` —— 11 个排选算法单测。
- `tests/test_court_calls.py` —— 12 个 API 集成测试（独立临时 SQLite）：
  鉴权/角色、基本落库与占用、HTTP 落地的最大+字典序取舍、资格过滤、
  占用场地跳过、校验与别名、两组并发交错、局末释放与复用、改分复场
  成功取回、场地冲突退回、球员冲突退回。
- `scripts/e2e_court_calls.sh` —— 对活服务的 8 段端到端实测（带 jq 断言，
  每轮唯一 RUN，可对持久卷重复执行）。
- `REPORT.md` —— 本报告。

修改：

- `app/db.py` —— 新增 4 张表（`court_call_batches`、`court_assignments`、
  `court_holds`、`player_holds`）及批次/台账/占用的读写与
  `release_occupancy` / `reacquire_occupancy` 函数。
- `app/schemas.py` —— 新增 `CourtCallRequest`（多别名、12 局上限、
  去重/正整数校验）、`CourtCallBatchOut`、`CalledGameOut`、
  `SkippedGameOut`、`CourtOccupancyOut`、`CourtCallBatchDetailOut` 等。
- `app/services.py` —— 新增 `create_court_call_batch`（两阶段排选+原子
  提交）、`list_court_call_batches`、`court_occupancy`、快照加载与冲突
  原因格式化；`add_rally` 局末释放；`correct_rally` 增加复场取回/
  冲突退回分支。
- `app/main.py` —— 新增 `POST/GET /court-calls`、`GET /courts/occupancy`
  及 3 个路径别名；标题/描述/版本升至 1.1.0。
- `app/auth.py` / `app/config.py` —— 新增 `frontdesk` 角色与
  `FRONTDESK_API_KEY`（默认 `frontdesk-key`）；叫场接口允许
  umpire/assistant/frontdesk 三 Key。
- `docker-compose.yml` —— 注入 `FRONTDESK_API_KEY`（卷与其余配置不变）。
- `README.md` —— 新增「批量叫场（前台）」完整章节、接口表、角色表、
  数据模型、并发说明、测试命令与待补项。

未新增任何第三方依赖（排选只用标准库），`requirements.txt` 与
`Dockerfile` 无需改动。

## 四、实测结果（本沙箱真实执行）

### 1. 自动化测试

```
$ PYTHONPATH=/tmp/pydeps python3 -m pytest tests/
42 passed, 1 warning in 3.59s
```

分文件收集：`tests/test_api.py: 9`（原 API 集成，全绿）、
`tests/test_scoring.py: 10`（原记分规则，全绿）、
`tests/test_scheduling.py: 11`（新）、`tests/test_court_calls.py: 12`（新）。

```
$ ruff check /workspace/app /workspace/tests
All checks passed!
$ python3 -m compileall app tests   # ok
```

### 2. 活服务端到端（uvicorn + SQLite，等价 compose 运行方式）

启动：`SCORE_DB_PATH=/workspace/data/e2e-court.db python3 -m uvicorn
app.main:app --host 127.0.0.1 --port 8000`，`GET /health` → `{"status":"ok"}`，
`GET /docs` → 200（Swagger UI），`/openapi.json` 含
`/court-calls` POST 与 `/courts/occupancy` GET。

`bash scripts/e2e_court_calls.sh` → **exit=0**，关键实测摘录：

- 场景 2（排选规则）：队列 `[1,2,3,4]`、场地 `[8221,8222,8223]`，
  局 1 与局 2 共用登记姓名 `兼项1796319902221`。回包
  `calls=[{game_id:1,court:8221,pos:1},{game_id:3,court:8222,pos:3},
  {game_id:4,court:8223,pos:4}]`，局 2 `skipped` 原因
  `player_conflict_in_batch`（“与同批叫到的局 1 有兼项球员冲突”）——
  两组同为 3 局，按候场顺序首个分歧在局 2（局 1 在组内），选含局 1 的组。
- 场景 3（不相交并发）：两批 `curl &` 并发，批次 2、3 各 `selected_count=2`，
  分别落到场地 8231/8232（局 5、6）与 8233/8234（局 7、8）。
- 场景 4（同场地争抢交错）：三批并发争抢同两片场地，提交顺序决定的批次号
  为 q3→**batch_id 4（selected_count=2，局 13/14 占 8241/8242）**，
  q1/q2→batch_id 5/6（最新快照重算后 `selected_count=0`）；
  「三批合计叫出局数 = 2」，占用表中两片场地各一局、无超卖。
  这正是「排选期间另一批先办完」的真实交错：先拿到写事务的批次落 2 局，
  后到批次在提交事务内看到最新占用后得到空批（整批仍 201 生效，只是无叫中）。
- 场景 5（释放+成功复场）：局 15 叫到场地 8251 → 连赢 21 球 21:0 结束、
  占用释放 → `PATCH /games/15/rallies/21 {"new_winner":2}` 返回
  `accepted:true`，记分屏 `score={1:20,2:1}, ended:false`；随后占用表中
  场地 8251 与四名球员均重新挂到局 15。
- 场景 6（场地冲突退回）：局 16 在场地 8252 结束释放后，局 17 叫到同场地；
  更正局 16 第 21 球返回 `accepted:false`，原因原文：
  > 更正第 21 球会使已叫场的局 16 在结束后接着打，须取回原场地 8252
  > 与四名登记球员，但 场地 8252 已被局 17 占用。按规则退回本次更正，
  > 比分与场地/球员分配照旧。
  复查局 16 记分屏仍 `21:0 ended=true`、末球胜方仍为 1；场地 8252 仍归局 17；
  `corrections` 末条 `accepted=0`。
- 场景 7（球员冲突退回）：局 18 在场地 8253 结束释放后，含同一登记球员
  `共球员1796319902221` 的局 19 叫到场地 8254；更正局 18 返回
  `accepted:false` 且原因指明该球员被局 19 占用，球员占用仍归局 19
  （收尾占用表中 8253 已消失、8254 在列）。
- 收尾：`GET /court-calls` 共 11 个批次；`/courts/occupancy` 显示
  12 片活跃场地、48 条球员占用（=12 局×4，含复场成功的局 15），
  无重复主键冲突；服务日志 117+ 请求中 `Traceback/500` 计数为 0。

原记分 e2e `bash scripts/e2e.sh` 对同一服务也 **exit=0**
（401/403 鉴权、发球换位、更正重放、越界退回首球 41、21 分局末 409、
30 分封顶全部保持），说明既有功能无回归。

### 3. Compose / Docs

- `docker-compose.yml` 通过 YAML 解析：服务 `scoreboard`、命名卷
  `badminton-data`、端口 `8000:8000`、`SCORE_DB_PATH=/data/badminton.db`
  与三个 Key 环境变量齐备。
- 新接口在 `/docs` 以「批量叫场」分组展示，右上角 Authorize 输入
  `frontdesk-key`（或 `umpire-key`）即可直接试 `POST /court-calls`。

## 五、关键设计取舍

1. **精确最优而非贪心**：12 局上限对应 2^12=4096 子集，枚举成本可忽略，
   保证「最多局数」是全局最优；字典序键 `(size, queue-inclusion vector)`
   一条比较同时表达目标优先级与题目 tie-break。
2. **两阶段并发**：排选是无副作用纯函数，可在事务外基于快照反复计算；
   落库阶段在 `BEGIN IMMEDIATE` 内用最新快照重算同一算法，使「快照排选」
   与「提交时世界」一致；SQLite 写锁 + holds 主键提供跨连接/跨进程
   （未来多副本）的最终串行与硬约束。
3. **占用与台账分离**：`court_assignments` 是只增的分配历史（每局唯一、
   含 released 状态与原场地/球员快照，供复场取回），`court_holds`/
   `player_holds` 是当前真值（主键约束），释放即删行、复场即重插，
   查询与冲突判断简单且不会把已释放资源误判为占用。
4. **更正联动复用既有拒绝模式**：复场冲突与「越界更正」一样返回
   HTTP 200 + `accepted:false` + 审计，不引入新的错误码语义；
   拒绝审计与请求在同一事务提交，而比分写入在冲突分支完全不发生。

## 六、待补项 / 已知边界

1. **未在本沙箱字面跑 Docker Compose**（环境无 Docker）；已用同依赖、
   同环境变量的 uvicorn 活服务完成等价实测。交付环境执行
   `docker compose up --build` 后应先跑 `bash scripts/e2e_court_calls.sh`
   （`BASE` 可指向映射端口）复核；若使用旧命名卷，启动时会自动加表，
   但旧卷中没有叫场数据，行为等同于全新库的记分部分。
2. 接口路径/字段名按既有代码风格与题面措辞设计为 `/court-calls` +
   `{courts,games}` / `calls[].{game_id,court_no}`，并加了少量别名与
   请求字段别名兼容；若上层前台已有固定契约，可按契约再对齐
   （服务层与排选函数与 HTTP 模型解耦，改动很小）。
3. 暂无叫场撤销/改场、候场队列的持久化排序与增删、场地主数据登记
   （场地号目前由每次请求列表给出）、前台可视化页面；本版演示界面即
   FastAPI `/docs`，自动化演示见 `scripts/e2e_court_calls.sh`。
4. 鉴权仍是演示级静态 Key（新增 `frontdesk-key`）；生产应换网关/OIDC
   并经密钥管理注入。
5. 排选在 ≤12 候选下全子集精确求解；若未来批量上限放宽，需改为
   带冲突图剪枝的搜索或最大权独立集算法。
6. 多副本水平扩展时，进程内 `_game_locks` 不跨进程；所有关键串行已由
   SQLite `BEGIN IMMEDIATE` + 主键约束承担，但若写入量上升应迁移到
   更强的数据库/分布式锁。
