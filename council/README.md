# 街区议事会公示 / 收件窗口后端

本地模拟的 Python HTTP 后端（仅标准库，无第三方依赖）。办事员据布告栏张贴证据
关闭各片区的意见收件窗口；证据经补正后，不再能证明达标的窗口自动恢复收件。
另有**独立进程**的本地模拟**公报簿**（`gazette_server.py`）：议事会把已封票且
通过的动议拟成决定草稿送刊，公报簿收录后分配正式刊号，回执丢失/送撤交错/服务
重启时凭草稿号续办与核实（见文末「决定刊发与公报簿」）。

## 运行

议事会服务：

```bash
cd council
python3 server.py --host 127.0.0.1 --port 8080 --state council_state.json \
  --gazette-url http://127.0.0.1:8090
```

公报簿（**独立 HTTP 进程、独立状态文件，可与议事会分别重启**）：

```bash
cd council
python3 gazette_server.py --host 127.0.0.1 --port 8090 --state gazette_state.json
```

- 状态在每次成功变更后原子写入 `--state` 指定的 JSON 文件，重启后自动续办。
- 所有请求/响应均为 JSON。所有**写**请求必须带 `op_id`（幂等键，见下）；
  跨服务的刊发/撤回另以 `draft_id`（草稿号）为自然幂等键。
- 业务时钟为全局整数分钟，用 `POST /clock` 推进（只能向前）。

## 测试与可复跑示例

```bash
cd council
python3 -m unittest test_core test_api test_reschedule test_motions test_publication   # 单元 + 端到端 + 改签联动 + 动议表决 + 决定刊发/公报簿
python3 demo.py                          # 完整旁白式示例（开案→补报→停收→录入→更正→重启）
python3 demo_hearings.py                 # 听证场次→初始席位→整组互换邀请→答复/改选→拒绝/重启
python3 demo_motions.py                  # 动议表决→委托链→撤回失效→环拒绝→改票→封票复核→重启
python3 demo_publication.py              # 决定刊发：公报簿收录后应答丢失→两端分别重启→凭草稿号续办查回同一刊号
```

`demo_publication.py` 以真实子进程启动公报簿与议事会（各自临时状态文件与端口），
全程演示：备稿（草稿号绑定内容、首次刊号留空）→ 武装「收录后丢应答」故障 →
送刊得到「待核实」→ 直接查公报簿确认已收录 `GZ-pub-demo-001` → 分别重启公报簿
与议事会 → 重启后凭原草稿号续办查回**同一刊号** → 更正新刊（002）、旧刊按原号
可查 → 同一前刊两个草稿只收录一个（003）→ 撤回确认后迟到送刊被拒 → 对已收录
草稿申请撤回时告知原刊号。脚本结束自动清理子进程，退出码 0 并打印
`DEMO_OK draft=D-LOST issue=GZ-pub-demo-001 ...`；`test_publication.py` 中的
`DemoScriptTest` 会反复运行该脚本确保可复跑。

`demo_motions.py` 覆盖：场次进行中开设动议并冻结该场确认席位名册（法定参投席数
1..名册席数）、多级委托链（R1→R2→R3 链尾代投多席）、中文/英文票决选项、成环
变更整次拒绝、撤回一条旧委托使经过该边的票立即失效而其余票保留、当场 `quorum_gap`
差席提示、同分钟按提交顺序判定、重启后持久化与幂等重放、只改一席的替换语义、
第二个动议各自独立的名册/委托/票、场次结束后停受理但仍可封票、封票保存名册/
计入与排除记录/结果并可经 `/seal`、`/result` 取回同一结论。

## 模型与规则

- **开案**：登记开始分钟、布告栏、各片区（认可栏、每分钟须同时展示的最少栏数
  `min_boards`、连续公示分钟数 `required_minutes`）。一块栏可服务多个片区；开案时
  各栏为空，开案前的分钟一律按空栏计。
- **动作组**：`group_id`（编号，整数，全案唯一）、可能发生区间 `[lo, hi]`（含两端，
  须在开案至当前分钟之间）、各涉及栏动作后的状态（`displaying`/`empty`）。同组各栏
  在同一分钟一起变更，变更自发生分钟起生效。同一栏上的动作按编号排序、实际分钟严格
  递增。补登可用更小编号插到已知动作之前。
- **证据一致性**：每次补报/更正后，全部在册动作组必须仍存在至少一种可行现场历史，
  否则整次拒绝（`evidence_contradiction`）。更正可 `replace`（替换整组）或 `revoke`
  （撤销该组），历史全部保留（`GET .../evidence`）。
- **停收**：当前分钟 `T` 申请时检查窗口 `[T-L, T-1]`。只有在**所有**与证据相符的
  历史中，窗口内每分钟达标栏数都 ≥ `min_boards` 才签发凭据；各分钟参与达标的栏可以
  不同。拒绝时返回 `witness_schedule`（一组可行动作分钟）与 `failing_minute`（未达标
  分钟）。凭据记录签发分钟、检查时段与所采用的证据（`evidence_version` +
  `evidence_snapshot`）。已停收的片区重复申请返回当前凭据。
- **凭据失效**：补报/更正后自动复核每张有效凭据的原时段；不再能证明达标的立即失效，
  片区恢复收件并记录原因（含未达标分钟）。其余仍达标的片区不受影响。已失效凭据即使
  后来又能证明原时段达标，也保持失效，须另行申请。
- **纸件录入**：给出片区、纸件编号、实际收件分钟（须在开案至当前分钟之间）。该分钟
  若被任何仍成立的停收凭据覆盖（有效停收自签发分钟起覆盖）则拒收，否则受理。凭据
  失效则其覆盖作废，原先因此被拒的纸件可再录；已受理的意见不会因后来签发的新凭据
  改成拒收。

### 听证场次、席位与联动改签

- **听证场次**：办事员为案件登记 `session_id`、`start_minute`、`end_minute`
  （`start < end`）与正整数 `capacity`。场次区间按半开 `[start, end)` 计：一场结束
  分钟恰等于另一场开始分钟时首尾相接，不算撞期。
- **确认席位**：每份**已受理**纸件可登记一个 `seat_id`，绑定一名 `representative_id`
  （代表编号**跨案通用**，撞期检查覆盖全部案件）与一个本案场次。发出初始席位必须同时
  满足：纸件所属片区当前有有效停收凭据；当前分钟严格早于场次开始；加入后在**全部
  待定改签邀请的任意结局组合**下仍满足容量与代表时间约束（见下）。同一纸件只能绑定
  一个席位；同 `seat_id` 同内容重放返回原席位，不同内容 `seat_id_conflict`。
- **改签邀请**：`seat_ids` 列出若干已确认席位（同一席位同一时刻至多属于一份
  `pending` 邀请）；`deadline` 为答复截止分钟；`plans` 为一套或多套去向，每套
  `plan_id` + `assignments` 必须为每个席位指定一个**本案**目标场次（允许指回原场，
  即部分/全部原地保留）。发邀时：当前分钟 `< deadline`；`deadline` 严格早于所有
  所涉原场与目标场的开始分钟；所有席位所属片区均处于停收。
- **可兑现性保证（发邀即验证）**：把每份待定邀请的结局视为一个互斥选择——
  「保留原席」或「整组选中某一套」。对所有邀请的所有独立组合：
  - 任一场次的合计在席数 ≤ 容量。容量是逐场计数，最坏占用 = 固定席位 +
    Σ 每份邀请在该场各结局中的最大占用，故用求和上界即可精确判定；
  - 任一代表名下各席位的场次区间两两不重叠（端点相接允许）。这是成对区间冲突，
    引擎枚举相关邀请的结局组合（规模很小）寻找反例。
  新初始席位同样带 `extra_seats` 走同一校验，因此场次席位与代表时间中已允给待定
  参与者的承诺都会被兑现。容量或时间冲突时**整次拒绝**（`409 reschedule_conflict`
  或 `seat_commit_conflict`），响应 `conflicting_sessions` /
  `conflicting_representatives` 及 `capacity_conflicts` /
  `representative_conflicts` 说明冲突场次与代表，且不写入任何状态。
  两场坐满时的整组互换可由**一份**列出全部四个席位、含互换计划的邀请表达：
  保留或互换两种结局下两场都恰好不超员，因而应予发出。跨邀请的相互腾场因无法通过
  上述任意组合保证而会被整次拒绝——组间独立、组内不混用去向。
- **答复与换发**：`POST .../invitations/{iid}/answers` 按 `representative_id`
  登记 `choice`（某个 `plan_id`，或保留字 `"reject"`）。同一代表可在截止前用新
  `op_id` 改选，`answers` 记最新选择、`answer_log` 保留全部答复。只有**全体参与
  代表**的最新选择是同一套计划时，才在该次请求内原子地把所有席位一起换发到目标场
  （席位 `history` 记录 `reschedule`，邀请记录 `chosen_plan_id` 与 `settlement`
  原场→新场清单）。
- **作废与释放**：任一代表拒绝、时钟到达截止（`deadline <= now`，在 `POST /clock`
  推进时于同一提交内结算，写操作/查询前也会惰性结算）、或任一原席所属片区因补正/
  更正使停收凭据失效而恢复收件（`report`/`corrections` 在凭据复核后连带作废相关
  邀请），整份未兑现邀请立即 `voided`，记录 `void_reason`
  （`representative_rejected` / `deadline_reached` / `district_reopened`）与
  明细；其预留去向随待定集合收缩而自动释放，当前已确认席位一律保留。片区重新停收
  后可用新 `invitation_id` 另发邀请；新邀请答复为空，旧答复不复用。已 `fulfilled`
  的改签永久有效，后续证据变化不回滚。
- **查询**：`GET .../sessions[/{sid}]`（含当前在席数、容量、`worst_case_count`
  最坏承诺占用与在场席位）、`GET .../seats[/{seat_id}]`（当前场次、
  `original_session_id` 原席、换发历史、`pending_invitation_id`）、
  `GET .../invitations[/{iid}]`（全部去向计划、按代表的答复与日志、
  `status`/`chosen_plan_id`/`settlement` 或作废原因）、
  `GET /representatives/{rid}/occupancy`（跨案当前席位与待定承诺）。

### 动议表决、委托链与封票

- **开设动议**：主持人在某听证场次**进行期间**（业务时钟满足
  `session.start_minute <= now < session.end_minute`）调用
  `POST /cases/{cid}/motions`，填写 `motion_id`（可省略，自动生成
  `MOTION-n`）、`session_id`、`text`（动议正文；也接受 `body`/`motion_text`）、
  `quorum`（法定参投席数，整数且 `1 <= quorum <= 名册席数`），可选 `title`。
  开启瞬间以该场**当前确认席位**冻结 `roster`（`seat_id` + 该席登记的
  `representative_id` 为本人）；每席一份表决权。空名册或越界 quorum 拒绝。
  场次未开始 `409 session_not_started`、已结束 `409 session_ended`、动议号
  重复 `409 motion_exists`。后续其他动议各自持有独立的名册、委托图与票。
  另有嵌套路径 `POST/GET /cases/{cid}/sessions/{sid}/motions`（路径中的
  场次号优先）。
- **委托链**：`POST .../motions/{mid}/delegations` 以
  `{representative_id, to_representative_id}` 设立或改换委托；代表必须是
  本名册内的本人代表，后手必须是**同名册内的其他代表**（自托 `400
  self_delegation`、外人 `400 representative_not_in_roster` /
  `delegate_not_in_roster`）。每位代表同一时间至多一条出边；委托沿链传递
  （代表交给后手的包括本席与经自己转交的权利），**链尾代表实际投票**。
  提交前在暂定图上做环检测：任何会形成环的变更（含自环、长环）整次拒绝
  `409 delegation_cycle`，响应含 `cycle_path`，不写任何状态；被拒 `op_id`
  不消耗，修正后可复用。`to_representative_id` 为 `null`/空或带
  `"action":"withdraw"`，或调用 `POST .../delegations/withdraw`
  `{representative_id}` 撤回；撤回不存在的委托返回 `409
  delegation_not_found`。对同一后手重复设立为 `unchanged` 空操作，不产生
  新边版本。
- **边版本与票效**：每条当前委托边有唯一 `edge_id`（即一次委托事件的序号），
  每次设立/改换产生新边化身，全部变更进入 `delegation_log`（含动作、旧边、
  新旧后手、分钟、`op_id`、序号 `seq`）。每张票（按**原席编号**逐席记录）
  在投出时保存授权路线 `auth_route` 与所经边 `auth_edges`。票仅在该依据仍
  成立时有效：
  - 改换或撤回一条委托时，所有仍 `valid` 且路线经过**该旧边化身**的票立即
    置 `invalid`（`invalid_reason` = `delegation_changed` /
    `delegation_withdrawn`，并记录 `invalidated_by` 事件），**即使新路线下
    实际投票人仍是同一位**（例如 R1→R2→R3 改为 R1→R3，R3 仍是链尾，旧票
    仍失效）；
  - 链尾把手里权利继续转出（自身新增/改换出边）时，它此前用这些权利投出的
    票（含本席票）一律失效，原因 `tail_forwarded`；
  - 与被改边无关的票继续有效（如中段断链时链尾本人席位的票）。
  - 失效是单调的：原路线后来重新设立（新边化身）也**不会复活**旧票，必须
    另投；`invalid`/`replaced` 票全部保留供核对。委托响应直接返回
    `invalidated_ballot_ids` 与最新计票。
  - 同一分钟内多个操作按全局锁内的提交顺序（动议内单调 `seq`）判定授权与
    票效：先投后撤则票被撤事件失效；撤后再以旧链尾身份提交则整批
    `409 vote_not_authorized`。
- **投票**：`POST .../motions/{mid}/votes`（别名 `.../ballots`）提交
  `{voter_representative_id, votes:[{seat_id, choice}, ...]}`，
  `choice` 接受 `yes/no/abstain` 及中文 `赞成/反对/弃权`（亦接受 approve、
  against 等常见别名）。**整批校验**：每个原席都必须在该次提交时由投票人
  作为当前链尾有权代投（或投票人即该席本人且无出边，即链尾为自己）；任一
  席无权则 `409 vote_not_authorized` 并在 `unauthorized` 中逐席给出当前
  链尾与路线，整批不落库。未知原席 `404 no_such_motion_seat`、坏选项
  `400 bad_vote_choice`、批内重复席 `400 duplicate_vote_seat`、空批
  `400 bad_votes`。成功后为批内每个原席写入一张新票，并把这些原席此前的
  **有效**最新票置 `replaced`（记录 `replaced_by_ballot_id`）；改票可以只
  含其中一席，未列出的席不动。失败请求不消耗 `op_id`。
- **计票规则**：每席至多计一票（以 `seat_latest` 指向的最新票且状态
  `valid` 为准）；弃权计入参投。`tally` 给出 `roster_size`、`quorum`、
  `participating`、`yes/no/abstain`、`not_participating`、
  `quorum_gap = max(0, quorum-participating)`（当场看出还差多少席达到法定
  参投席数）、`quorum_reached`、`yes_greater_than_no` 与 `passed`
  （= 参投 ≥ quorum **且** 赞成 > 反对），并逐席列出计入/排除原因。
  `GET .../motions/{mid}` 返回名册、当前委托图与日志、各原席当前路线/链尾
  及其最新票、全部票记录（含状态与失效依据）、批次与 `tally`。
- **时间闸门**：业务时钟到达场次结束分钟（`now >= session.end_minute`，
  半开区间）后，该场所有动议停止受理委托变动与投票（`409 session_ended`），
  但**仍可封票**；封票后一切写操作返回 `409 motion_sealed`。
- **封票与复核**：主持人 `POST .../motions/{mid}/seal`（别名 `.../close`）
  封票（开启后任何时刻均可；重复封票以新 `op_id` 调用返回
  `already_sealed:true` 与同一份封票）。封票在同一提交内固化 `seal` 快照：
  冻结名册、当时委托图与完整委托日志、全部批次与**全部票记录**、
  `seat_latest` 以及据以计入/排除的逐席结果 `result`（含最终通过结论与
  规则说明）、封票分钟与序号、`op_id`。之后 `GET .../motions/{mid}/seal`
  取回整份依据，`GET .../motions/{mid}/result` 取回结论；详情中的 `tally`
  与封票 `result` 一致。状态随每次写请求原子落盘，重启后可继续查询、重放
  成功请求（`X-Idempotent-Replay: true`）或办理未封动议。
- **幂等与并发**：动议写请求同样必须带 `op_id`，同 `op_id` 同路径同内容
  重送返回原响应与重放头，同 `op_id` 不同内容 `409 op_id_conflict`；所有
  请求在全局锁内串行提交，交错的委托、投票与封票只读取/提交一致状态。

### 停收判定的核心算法

对分钟 `m`，每组动作只有"已在 `m` 前发生 / 未发生"两种状态，已发生集合是优先图
（同栏相邻动作连边）的下闭集。可以证明：介于"必然已发生"（最晚时间 ≤ m）与"必然
未发生"（最早时间 > m）之间的**任何**下闭集都可排出可行时刻表。于是"最坏情形下
的达标栏数" = 带权最小闭集（最小割）：每组权重由其所涉栏的状态序列伸缩
（empty→displaying 为 +1，反之为 -1）得到，跨栏多栏组因此被精确耦合。窗口检查只
需在各组最早/最晚时间这些 forcing 发生变化的分钟处求值。拒绝时的见证时刻表取
"已发生组各取最早时间、其余组各取 ≥ m+1 的最早时间"。

## 幂等与并发

- 每个写请求带 `op_id`。**成功**的操作（HTTP < 300）会记录其请求指纹与响应：
  - 同 `op_id` 同内容重送 → 返回原结果（响应头 `X-Idempotent-Replay: true`）；
  - 同 `op_id` 不同内容 → `409 op_id_conflict`。
- 失败（4xx/409）不消耗 `op_id`，可在条件变化后重试（例如被拒纸件在凭据失效后用
  原 `op_id` 再录）。
- 另有领域级约束：动作组编号唯一（用过的编号不能再报，须走更正）；纸件编号与内容
  绑定，同号不同内容拒绝。
- 所有请求在全局锁内串行提交，补正、停收、录入、查询相互交错时始终对应完整提交
  状态。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/clock` | 推进业务时钟 `{minute}`（可选 `op_id`） |
| GET | `/clock` | 当前分钟 |
| POST | `/cases` | 开案 |
| GET | `/cases` / `/cases/{cid}` | 案件列表 / 详情 |
| POST | `/cases/{cid}/reports` | 登记动作组 |
| POST | `/cases/{cid}/corrections` | 更正（`action`: `replace`/`revoke`） |
| GET | `/cases/{cid}/evidence` | 当前证据与全部历史 |
| POST | `/cases/{cid}/stops` | 申请停收 `{district_id}` |
| GET | `/cases/{cid}/stops` / `.../stops/{cred_id}` | 停收记录 / 凭据详情 |
| POST | `/cases/{cid}/papers` | 纸件录入 |
| GET | `/cases/{cid}/papers` / `.../papers/{pid}` | 纸件列表 / 详情（首次成功登记） |
| GET | `/cases/{cid}/districts` / `.../districts/{did}/status` | 片区列表 / 当前收件状态（公开查询） |
| POST | `/cases/{cid}/sessions` | 登记听证场次 `{session_id,start_minute,end_minute,capacity}` |
| GET | `/cases/{cid}/sessions` / `.../sessions/{sid}` | 场次列表 / 详情（在席数与最坏承诺占用） |
| POST | `/cases/{cid}/seats` | 登记初始席位 `{seat_id?,paper_id,representative_id,session_id}` |
| POST | `/cases/{cid}/papers/{pid}/seat` | 同上的纸件路径别名（`paper_id` 取自路径） |
| GET | `/cases/{cid}/seats` / `.../seats/{seat_id}` | 席位列表 / 详情（当前场、原席、换发历史） |
| POST | `/cases/{cid}/invitations` | 发出改签邀请 `{invitation_id?,seat_ids,deadline,plans:[{plan_id,assignments}]}` |
| GET | `/cases/{cid}/invitations` / `.../invitations/{iid}` | 邀请列表 / 详情（去向、答复、结局、换发清单） |
| POST | `/cases/{cid}/invitations/{iid}/answers` | 按代表登记/改选 `{representative_id,choice}`（`choice` 为计划号或 `"reject"`） |
| GET | `/representatives/{rid}/occupancy` | 某代表跨案当前席位与待定承诺 |
| POST | `/cases/{cid}/motions` | 开设动议表决 `{motion_id?,session_id,text,quorum,title?}`（开启时冻结该场名册） |
| GET | `/cases/{cid}/motions` / `.../motions/{mid}` | 动议列表（含计票摘要）/ 详情（名册、委托链与日志、全部票、逐席权威与计票、封票快照） |
| POST | `/cases/{cid}/motions/{mid}/delegations` | 设立/改换委托 `{representative_id,to_representative_id}`（`to` 为 null 即撤回；别名 `/proxies`） |
| POST | `/cases/{cid}/motions/{mid}/delegations/withdraw` | 撤回委托 `{representative_id}`（别名 `/proxies/withdraw`） |
| POST | `/cases/{cid}/motions/{mid}/votes` | 整批投票 `{voter_representative_id,votes:[{seat_id,choice}]}`（别名 `/ballots`；choice 支持 yes/no/abstain 与 赞成/反对/弃权） |
| POST | `/cases/{cid}/motions/{mid}/seal` | 封票并保存名册/票记录/结果（别名 `/close`；重复封票返回同一快照） |
| GET | `/cases/{cid}/motions/{mid}/seal` / `.../result` | 取回封票依据快照 / 最终结论与计票 |
| POST/GET | `/cases/{cid}/sessions/{sid}/motions` | 按场次开设 / 列出该场动议（路径场次号优先） |
| POST | `/cases/{cid}/publications/drafts` | 备稿 `{draft_id?,motion_ids:[...],body,expected_previous_issue_no?}`（首次刊号留空；草稿号绑定内容；动议须已封票且通过） |
| GET | `/cases/{cid}/publications/drafts` / `.../drafts/{did}` | 草稿列表（办理状态摘要）/ 草稿详情（尝试记录、事件、原刊号与刊号快照） |
| POST | `/cases/{cid}/publications/drafts/{did}/send` | 送刊：调用公报簿收录；应答丢失时返回 `202 pending_verification`（待核实） |
| POST | `/cases/{cid}/publications/drafts/{did}/continue` | 续办：凭草稿号向公报簿查明并落定最终结果（重启后用它恢复） |
| POST | `/cases/{cid}/publications/drafts/{did}/withdraw` | 申请撤回草稿；已收录时返回 `already_published` 与原刊号 |

公报簿（独立进程，默认 `http://127.0.0.1:8090`）接口见下文「决定刊发与公报簿」一节。

### 示例（curl）

```bash
# 开案
curl -s -X POST localhost:8080/cases -d '{
  "op_id":"open-1","case_id":"case-1","notice_text":"道路拓宽方案公示",
  "start_minute":0,"boards":["A","B"],
  "districts":[{"district_id":"北片区","boards":["A","B"],"min_boards":2,"required_minutes":3}]}'

# 推进时钟并登记动作组
curl -s -X POST localhost:8080/clock -d '{"minute":10}'
curl -s -X POST localhost:8080/cases/case-1/reports -d \
  '{"op_id":"r1","group_id":1,"lo":2,"hi":4,"changes":{"A":"displaying"}}'
curl -s -X POST localhost:8080/cases/case-1/reports -d \
  '{"op_id":"r2","group_id":2,"lo":3,"hi":5,"changes":{"B":"displaying"}}'

# 申请停收（获批则返回凭据；否则 409 并给出 witness_schedule / failing_minute）
curl -s -X POST localhost:8080/cases/case-1/stops -d '{"op_id":"s1","district_id":"北片区"}'

# 纸件录入与公开查询
curl -s -X POST localhost:8080/cases/case-1/papers -d \
  '{"op_id":"p1","paper_id":"P-1","district_id":"北片区","minute":9}'
curl -s localhost:8080/cases/case-1/districts/北片区/status
```

### 听证场次与联动改签（curl）

```bash
# 前置：开案 -> 时钟 5 -> 两组证据（A、B 均在 [1,2] 挂上）-> 停收 D
curl -s -X POST localhost:8080/cases -d '{
  "op_id":"open-h","case_id":"case-h","start_minute":0,"boards":["A","B"],
  "districts":[{"district_id":"D","boards":["A","B"],"min_boards":2,"required_minutes":2}]}'
curl -s -X POST localhost:8080/clock -d '{"minute":5}'
curl -s -X POST localhost:8080/cases/case-h/reports -d \
  '{"op_id":"r-h1","group_id":1,"lo":1,"hi":2,"changes":{"A":"displaying"}}'
curl -s -X POST localhost:8080/cases/case-h/reports -d \
  '{"op_id":"r-h2","group_id":2,"lo":1,"hi":2,"changes":{"B":"displaying"}}'
curl -s -X POST localhost:8080/cases/case-h/stops -d '{"op_id":"stop-h","district_id":"D"}'

# 登记两场（各 2 席）；四份纸件（第 4 分钟收到，早于第 5 分钟签发的停收）受理
for p in P1 P2 P3 P4; do
  curl -s -X POST localhost:8080/cases/case-h/papers -d \
    "{\"op_id\":\"paper-$p\",\"paper_id\":\"$p\",\"district_id\":\"D\",\"minute\":4}" >/dev/null
done
curl -s -X POST localhost:8080/cases/case-h/sessions -d \
  '{"op_id":"s-H1","session_id":"H1","start_minute":20,"end_minute":30,"capacity":2}'
curl -s -X POST localhost:8080/cases/case-h/sessions -d \
  '{"op_id":"s-H2","session_id":"H2","start_minute":40,"end_minute":50,"capacity":2}'

# 初始席位：S1/S2 -> H1（坐满），S3/S4 -> H2（坐满）；代表编号跨案通用
curl -s -X POST localhost:8080/cases/case-h/seats -d \
  '{"op_id":"seat-S1","seat_id":"S1","paper_id":"P1","representative_id":"R1","session_id":"H1"}'
curl -s -X POST localhost:8080/cases/case-h/seats -d \
  '{"op_id":"seat-S2","seat_id":"S2","paper_id":"P2","representative_id":"R2","session_id":"H1"}'
curl -s -X POST localhost:8080/cases/case-h/seats -d \
  '{"op_id":"seat-S3","seat_id":"S3","paper_id":"P3","representative_id":"R3","session_id":"H2"}'
curl -s -X POST localhost:8080/cases/case-h/seats -d \
  '{"op_id":"seat-S4","seat_id":"S4","paper_id":"P4","representative_id":"R4","session_id":"H2"}'

# 一份邀请列出整组四席，给两套去向；截止 15 早于所有场次开始（20/40）
curl -s -X POST localhost:8080/cases/case-h/invitations -d '{
  "op_id":"inv-I1","invitation_id":"I1","seat_ids":["S1","S2","S3","S4"],"deadline":15,
  "plans":[
    {"plan_id":"swap","assignments":{"S1":"H2","S2":"H2","S3":"H1","S4":"H1"}},
    {"plan_id":"keep-all","assignments":{"S1":"H1","S2":"H1","S3":"H2","S4":"H2"}}]}'

# 按代表登记答复（可在截止前用新 op_id 改选）；全体同一套才立即换发
for r in R1 R2 R3 R4; do
  curl -s -X POST localhost:8080/cases/case-h/invitations/I1/answers -d \
    "{\"op_id\":\"ans-$r-swap\",\"representative_id\":\"$r\",\"choice\":\"swap\"}"
done

# 查询：席位当前场/原席/历史；邀请去向、答复与结局；场次占用
curl -s localhost:8080/cases/case-h/seats/S1
curl -s localhost:8080/cases/case-h/invitations/I1
curl -s localhost:8080/cases/case-h/sessions/H1
curl -s localhost:8080/representatives/R1/occupancy
```

冲突时（容量超员或代表撞期）写操作返回 `409`，错误体含
`conflicting_sessions` / `conflicting_representatives` 与明细，且整次不落库。
作废三途径：答复 `{"representative_id":"R1","choice":"reject"}`、
`POST /clock {"minute":15}` 到达截止、或补正证据使 `D` 的停收凭据失效
（`POST /cases/case-h/corrections` 撤销动作组 2）。

### 动议表决、委托链与封票（curl）

下面是**可从空状态直接复制运行**的完整序列（先按既有流程备齐案件、停收凭据、
场次 `H` [20,40) 与四席 S1..S4/R1..R4）：

```bash
# 0) 启动服务（另一个终端）：python3 server.py --host 127.0.0.1 --port 8080 --state state.json
B=localhost:8080
curl -s -X POST $B/cases -d '{
  "op_id":"open-h","case_id":"case-h","start_minute":0,"boards":["A","B"],
  "districts":[{"district_id":"D","boards":["A","B"],"min_boards":2,"required_minutes":2}]}'
curl -s -X POST $B/clock -d '{"minute":5}' >/dev/null
curl -s -X POST $B/cases/case-h/reports -d \
  '{"op_id":"r1","group_id":1,"lo":1,"hi":2,"changes":{"A":"displaying"}}' >/dev/null
curl -s -X POST $B/cases/case-h/reports -d \
  '{"op_id":"r2","group_id":2,"lo":1,"hi":2,"changes":{"B":"displaying"}}' >/dev/null
curl -s -X POST $B/cases/case-h/stops -d '{"op_id":"stop-d","district_id":"D"}' >/dev/null
curl -s -X POST $B/cases/case-h/sessions -d \
  '{"op_id":"ses-h","session_id":"H","start_minute":20,"end_minute":40,"capacity":4}' >/dev/null
for i in 1 2 3 4; do
  curl -s -X POST $B/cases/case-h/papers -d \
    "{\"op_id\":\"p$i\",\"paper_id\":\"P$i\",\"district_id\":\"D\",\"minute\":4}" >/dev/null
  curl -s -X POST $B/cases/case-h/seats -d \
    "{\"op_id\":\"seat$i\",\"seat_id\":\"S$i\",\"paper_id\":\"P$i\",\"representative_id\":\"R$i\",\"session_id\":\"H\"}" >/dev/null
done

# 1) 推进到场次进行中，主持人开设动议：编号、正文、法定参投席数（1..名册席数=4）；开启即冻结名册
curl -s -X POST $B/clock -d '{"minute":20}' >/dev/null
curl -s -X POST $B/cases/case-h/motions -d '{
  "op_id":"m1","motion_id":"M-1","session_id":"H",
  "text":"是否通过道路拓宽施工期间的限行方案","quorum":3}'

# 2) 委托链 R1->R2->R3（链尾 R3 实际投票）；R4 不委托
curl -s -X POST $B/cases/case-h/motions/M-1/delegations -d \
  '{"op_id":"d1","representative_id":"R1","to_representative_id":"R2"}'
curl -s -X POST $B/cases/case-h/motions/M-1/delegations -d \
  '{"op_id":"d2","representative_id":"R2","to_representative_id":"R3"}'

# 3) 成环变更整次拒绝（R3->R1 形成 R1->R2->R3->R1），响应含 cycle_path，不写状态
curl -s -X POST $B/cases/case-h/motions/M-1/delegations -d \
  '{"op_id":"dc","representative_id":"R3","to_representative_id":"R1"}'

# 4) 链尾 R3 一批代投三席（中文选项同样接受）；R4 投本席
curl -s -X POST $B/cases/case-h/motions/M-1/votes -d '{
  "op_id":"v1","voter_representative_id":"R3",
  "votes":[{"seat_id":"S1","choice":"赞成"},
           {"seat_id":"S2","choice":"反对"},
           {"seat_id":"S3","choice":"yes"}]}'
curl -s -X POST $B/cases/case-h/motions/M-1/votes -d '{
  "op_id":"v2","voter_representative_id":"R4",
  "votes":[{"seat_id":"S4","choice":"yes"}]}'

# 5) 撤回旧委托 R2->R3：经过该边的 S1/S2 票立即失效（返回 invalidated_ballot_ids），
#    S3（R3 本席）与 S4 继续有效；tally.quorum_gap 当场显示还差几席
curl -s -X POST $B/cases/case-h/motions/M-1/delegations/withdraw \
  -d '{"op_id":"wd1","representative_id":"R2"}'

# 6) 新链尾 R2 只改投 S1 一席（改票可只改其中一席；此前有效票被替换）
curl -s -X POST $B/cases/case-h/motions/M-1/votes -d '{
  "op_id":"v3","voter_representative_id":"R2",
  "votes":[{"seat_id":"S1","choice":"yes"}]}'

# 7) 查询：各原席当前路线/链尾、每张票 valid/invalid/replaced 及原因、当下计票
curl -s $B/cases/case-h/motions/M-1 | python3 -m json.tool

# 8) 时钟到场次结束 40 后：委托/投票 409 session_ended，仍可封票
curl -s -X POST $B/clock -d '{"minute":40}' >/dev/null
curl -s -X POST $B/cases/case-h/motions/M-1/seal -d '{"op_id":"seal1"}'

# 9) 封票后取回同一结论与依据；重送同一 op_id 返回原结果（X-Idempotent-Replay: true）
curl -s $B/cases/case-h/motions/M-1/result | python3 -m json.tool
curl -s $B/cases/case-h/motions/M-1/seal | python3 -m json.tool
curl -s -D - -o /dev/null -X POST $B/cases/case-h/motions/M-1/seal \
  -d '{"op_id":"seal1"}' | grep -i idempotent
```

预期关键结论：第 5 步撤回后 `invalidated_ballot_ids` 为 S1/S2 对应的两张票，
计票只剩 S3 赞成、S4 赞成（参投 2，`quorum_gap=1`，不通过）；第 6 步 R2 重投
S1 后参投 3 达到法定 3 席且赞成 3 > 反对 0，`passed=true`；第 8 步封票结果保存
同一结论，S2 的失效反对票作为排除记录保留在封票快照中。

可复跑的完整旁白示例（含重启续办与重放、第二个动议的独立名册）：
`python3 demo_motions.py`（每次使用全新临时状态文件）。

## 决定刊发与公报簿（跨进程工作流）

议事会通过动议并封票后，办事员把正式决定送到**公报簿**收录；公报簿收录后决定
才生效。系统由两个**各自持久化、可分别重启**的 HTTP 进程组成：

| 进程 | 文件 | 默认地址 | 状态文件 | 职责 |
| --- | --- | --- | --- | --- |
| 议事会服务 | `server.py` + `core.py` + `publication.py` | `127.0.0.1:8080` | `council_state.json` | 案件/动议/封票；持有草稿与办理状态；作为公报簿的客户端 |
| 公报簿 | `gazette_server.py` + `gazette_core.py` | `127.0.0.1:8090` | `gazette_state.json` | 每案一份现行决定与完整历史刊号链；刊号分配；收录/撤回仲裁 |

议事会用 `--gazette-url`（或环境变量 `COUNCIL_GAZETTE_URL`）指向公报簿。公报簿
不依赖议事会进程，重启公报簿不影响议事会；议事会重启后凭持久化的草稿号即可续办。

### 草稿与刊号规则

- **备稿** `POST /cases/{cid}/publications/drafts`：给出 `draft_id`（可省略，自动
  生成 `DRAFT-n`）、`motion_ids`（该案**一份或多份已封票且 `result.passed=true`**
  的动议；缺封票 `409 motion_not_sealed`、封票未通过 `409 motion_not_passed`、
  未知动议 `404 no_such_motion`）、公开正文 `body`（也接受 `public_text` 等别名）、
  `expected_previous_issue_no`（预计替换的现行刊号；**首次刊发传 `null`/空串或
  省略**）。草稿号与这一份内容（动议清单+正文+预期前刊）做指纹绑定：同号同内容
  重放返回同一草稿；同号不同内容 `409 draft_id_conflict`。备稿时冻结各动议的
  来源快照（编号、标题、正文、封票分钟、计票结论），随收录请求送交公报簿。
- **刊号**：公报簿按案顺序编号 `GZ-{case_id}-{seq:03d}`（如 `GZ-case-001`），
  全局另有单调 `commit_seq`。每案 `current[case_id]` 指向唯一现行刊号；旧刊记录
  保留，状态置 `superseded` 并记 `superseded_by`，仍可按原刊号完整查阅。
- **收录的前刊校验**：公报簿在全局锁内原子提交，收录时草稿绑定的
  `expected_previous_issue_no` 必须等于该案**当时**的现行刊号——首次刊发要求
  当前无刊；更正稿必须绑定备稿时的现行刊。不符则整次拒绝
  `409 previous_issue_mismatch`，响应给出 `expected_previous_issue_no`、
  `actual_current_issue_no` 与 `current_issue`，不产生刊号。因此**两个基于同一
  前刊的不同草稿至多收录一个**：先提交者把现行指针推进到新刊，后到者绑定的旧前
  刊不再匹配。
- **收录成功**返回 `201 {included:true, issue_no, issue}`；刊号记录保存
  `body`（公开正文）、`motion_sources`（动议来源与封票通过结果）、
  `previous_issue_no`（匹配上的前一刊号；首次为 `null`）、`draft_id` 并更新现行
  决定。同一 `draft_id` 在公报簿是自然幂等键：重复收录请求返回**同一刊号**
  （`already_included:true`），即使该刊后来已被更正替代，该草稿也永远只对应这
  一个正式刊号。
- **更正**：对现行刊不满意时，按当前现行刊号另备一份新草稿（新草稿号）送刊，
  产生下一刊；旧刊不删除、不改写，读者按原刊号仍可查阅原文。

### 草稿办理状态机（议事会侧持久化）

```
prepared 备稿完成
   │ send 送刊
   ├─ 公报簿明确收录(200/201) ──────────────► published 已收录（存 issue_no/issue）
   ├─ 公报簿明确撤回拒绝(409 draft_withdrawn) ► withdrawn 已撤回
   ├─ 公报簿明确前刊不符(409 mismatch) ─────► previous_mismatch 前刊不符（终态）
   └─ 连接中断/重置/超时/应答损坏（结果未知）─► pending_verification 待核实（202）
                                                     │ continue 续办（查公报簿草稿记录）
                     ┌──────────────────────────────────┼───────────────────────────┐
                     ▼ included                       ▼ withdrawn                 ▼ unknown（重放未落地的送刊/撤回）
                published                          withdrawn                 重新送刊或重发撤回
```

- 送刊 `POST .../drafts/{did}/send`：首次尝试收录；对 `prepared` 与
  `pending_verification` 草稿都安全（公报簿按草稿号幂等）。网络层歧义时不臆测
  结果，落库为 `pending_verification` 并返回 **HTTP 202** 与中文提示；每次尝试
  记入 `attempts`（含 `RemoteDisconnected`/`Connection refused`/超时等错误类型），
  状态变迁记入 `events`。
- 续办 `POST .../drafts/{did}/continue`（**重启后的主恢复入口，只凭草稿号**）：
  先 `GET 公报簿 /gazette/drafts/{did}` 取权威结果——`included` 则确认
  `published` 并查回刊号（`confirmed.via="verification"`）；`withdrawn` 则确认
  `withdrawn`；`unknown` 说明此前写请求可能根本没到达，按草稿未决意图重放
  （曾申请撤回则重发撤回，否则重发送刊；两者在公报簿均幂等）。公报簿仍不可达时
  保持 `pending_verification` 并再次返回 202。已终态草稿续办直接返回当前结果。
- 撤回 `POST .../drafts/{did}/withdraw`：
  - 草稿未收录：向公报簿登记撤回墓碑 `POST /gazette/withdrawals`。公报簿锁内
    仲裁：若该草稿已收录，返回 `409 draft_already_included`（带原刊号与刊号
    记录），议事会据此把草稿确认为 `published` 并向办事员返回
    `200 {result:"already_published", issue_no, withdrawable:false}`——**收到撤回
    申请时明确告知已收录并查回原刊号**；
  - 撤回确认（`withdrawn`）后，任何后来或迟到的 `send`（含新 `op_id` 重送）都
    得到 `409 draft_withdrawn`，公报簿对直接的收录请求同样拒绝；撤回本身幂等；
  - 撤回应答丢失时同样进入 `pending_verification`（`pending_operation="withdraw"`），
    由续办查明。
- **交错唯一性**：议事会所有请求在全局锁内串行提交（跨服务 HTTP 调用也在该锁内
  发起，本地模拟下边界清晰）；真正的跨进程交错由公报簿的全局锁 + `draft_id`
  唯一结果仲裁——收录先提交则撤回只能得到 `draft_already_included`，撤回先提交
  则收录得到 `draft_withdrawn`。`test_publication.py` 用 12 组并发
  inclusion/withdrawal 对与议事会侧双线程交错验证了这一点。
- **案卷查询**：`GET /cases/{cid}` 的 `publication_drafts` 字段给出本案全部草稿的
  `draft_id / status / status_zh / issue_no / expected_previous_issue_no /
  motion_ids / pending_operation` 摘要；`GET .../drafts/{did}` 给出含尝试日志、
  事件、刊号快照的完整办理记录。

### 公报簿 HTTP 接口（读者与对账用）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查与提交序号 |
| POST | `/gazette/inclusions` | 收录 `{draft_id,case_id,body,motion_sources[],expected_previous_issue_no?,content_fingerprint?}`；幂等（按 `draft_id`）；成功 201/重放 200 |
| POST | `/gazette/withdrawals` | 撤回登记 `{draft_id,case_id?,reason?}`；已收录返回 `409 draft_already_included`（含 `issue_no`/`issue`）；重复确认返回 200 |
| GET | `/gazette/drafts/{draft_id}` | 权威草稿状态 `{state:"included"\|"withdrawn"\|"unknown", issue?}`——续办的查明依据 |
| GET | `/gazette/drafts` | 全部草稿结果摘要 |
| GET | `/gazette/cases/{cid}` | 案件总览：`current_issue_no`、`current` 完整现行刊、`issues` 历史摘要链 |
| GET | `/gazette/cases/{cid}/current` | 现行决定完整记录（无刊时 404 `no_current_issue`） |
| GET | `/gazette/cases/{cid}/issues` | 本案全部刊号摘要（按案内序号） |
| GET | `/gazette/cases/{cid}/issues/{issue_no}` | 按原刊号查阅任意旧刊完整内容（正文/动议来源/前刊号/状态） |
| GET | `/gazette/issues/{issue_no}` | 跨案按刊号查阅 |
| POST | `/admin/faults` | 故障注入 `{fault:"drop_response",target:"inclusion"\|"withdrawal"\|"any",times:n}` |
| GET/POST | `/admin/faults`、`/admin/faults/clear` | 查看/清空故障；`GET /admin/state` 为持久化审计视图 |

故障 `drop_response` 在**写请求已提交并原子落盘之后**关闭 TCP 连接且不发 HTTP
响应（客户端看到 `Remote end closed connection without response`），精确模拟
「公报簿已收录、回执丢失」。故障仅存内存，公报簿重启即清除；该接口只绑定
loopback，仅供本地演练与测试。

### 可复跑 curl 流程（回执丢失 → 重启议事会 → 凭草稿号查回同一刊号）

先在两个终端分别启动公报簿（8090）与议事会（8080，`--gazette-url` 指向 8090），
然后准备一份已封票通过的动议（可直接跑 `python3 demo_motions.py` 后参考其状态，
或用 `demo_publication.py` 一键完成）。下面是最小手工序列（案件 `case-pub`，
动议 `M-1` 已按既有动议流程投票并封票通过）：

```bash
B=localhost:8080; G=localhost:8090
# 1) 备稿 D-LOST：首次刊发，expected_previous_issue_no 留空
curl -s -X POST $B/cases/case-pub/publications/drafts -d '{
  "op_id":"draft-D-LOST","draft_id":"D-LOST","motion_ids":["M-1"],
  "body":"正式决定正文：……","expected_previous_issue_no":null}'

# 2) 武装一次性「收录后丢应答」故障
curl -s -X POST $G/admin/faults -d '{"fault":"drop_response","target":"inclusion","times":1}'

# 3) 送刊：议事会与公报簿之间应答丢失；议事会返回 202 待核实
curl -s -i -X POST $B/cases/case-pub/publications/drafts/D-LOST/send \
  -d '{"op_id":"send-D-LOST-1"}' | head -20
curl -s $B/cases/case-pub/publications/drafts/D-LOST | python3 -m json.tool
#   -> draft.status = "pending_verification"，attempts 记录 RemoteDisconnected

# 4) 直接查公报簿：其实已收录，刊号 GZ-case-pub-001 已分配
curl -s $G/gazette/drafts/D-LOST | python3 -m json.tool
curl -s $G/gazette/cases/case-pub/current | python3 -m json.tool

# 5) 重启议事会进程（Ctrl-C 后用同一 --state council_state.json 与同一
#    --gazette-url 重新启动）；公报簿保持运行（也可同样重启，记录不丢）

# 6) 重启后的办事员仅凭原草稿号续办（新 op_id）：查明并查回同一刊号
curl -s -X POST $B/cases/case-pub/publications/drafts/D-LOST/continue \
  -d '{"op_id":"continue-D-LOST-after-restart"}' | python3 -m json.tool
#   -> {"result":"published","verified":true,"issue_no":"GZ-case-pub-001", ...}

# 7) 案卷查询可见草稿状态；读者在公报簿查现行与历史；旧刊按原号可查
curl -s $B/cases/case-pub | python3 -m json.tool          # publication_drafts
curl -s $G/gazette/cases/case-pub                         # 现行 + 历史链
curl -s $G/gazette/cases/case-pub/issues/GZ-case-pub-001  # 原刊完整记录
```

竞争与撤回规则的手工验证：

```bash
# 更正稿绑定现行 001 -> 收录 002；旧刊 001 变 superseded 但仍可查
curl -s -X POST $B/cases/case-pub/publications/drafts -d '{
  "op_id":"d-FIX","draft_id":"D-FIX","motion_ids":["M-1"],
  "body":"更正正文……","expected_previous_issue_no":"GZ-case-pub-001"}'
curl -s -X POST $B/cases/case-pub/publications/drafts/D-FIX/send -d '{"op_id":"s-FIX"}'

# 两个基于同一前刊 002 的草稿：D-A 得 003，D-B 收 409 previous_issue_mismatch
# 撤回 D-WD 确认后，其 send 与公报簿直接 inclusion 均为 409 draft_withdrawn
# 对已收录的 D-LOST 调 withdraw -> 200 already_published + issue_no GZ-case-pub-001
```

一键可复跑的完整旁白示例（自动拉起/清理两个真实子进程、自动构造封票通过动议、
自动完成上面全部断言）：`python3 demo_publication.py`；自动化覆盖见
`python3 -m unittest test_publication -v`。

## 文件

- `core.py` — 领域逻辑：证据可行性、最小闭集保证判定、停收/凭据/纸件、听证场次/席位/
  改签邀请的可兑现性校验（容量求和上界 + 代表时间组合枚举）、动议名册冻结、委托链/
  环检测、票证授权与失效生命周期、计票与封票快照、结算与持久化；`Service` 持有
  刊发工作流 `PublicationManager`，案卷详情附草稿办理状态。
- `server.py` — 议事会 HTTP 层（路由、幂等、全局锁、JSON、`--gazette-url`/
  `--port-file`、刊发草稿的备稿/送刊/续办/撤回路由）。
- `publication.py` — 议事会侧刊发工作流：`GazetteClient`（HTTP + 歧义传输错误
  分类）、草稿内容绑定与动议封票/通过校验、草稿状态机（prepared/待核实/已收录/
  已撤回/前刊不符）、送刊与续办的查明-重放仲裁、撤回交错处理与持久化记录。
- `gazette_core.py` — 公报簿独立领域逻辑与持久化：每案现行决定与刊号链、
  `GZ-{case}-{seq:03d}` 编号、前刊相符校验、同一前刊唯一收录、草稿号幂等、
  撤回墓碑与收录/撤回线性仲裁、旧刊留存查阅。
- `gazette_server.py` — 公报簿独立 HTTP 进程（`--port 8090 --state
  gazette_state.json`）：收录/撤回/草稿查明/现行与历史查询、loopback 故障注入
  （收录提交落盘后丢应答）、`--port-file`。
- `test_core.py` — 算法单测（含对暴力枚举的交叉验证）。
- `test_api.py` — 端到端测试（含重启持久化与幂等）。
- `test_reschedule.py` — 联动改签端到端测试（初始席位规则、保证校验、共识/改选/拒绝/
  截止/片区恢复作废、重启续办、重放）。
- `test_motions.py` — 动议表决端到端测试（名册/quorum 校验、委托链与环拒绝、
  边变更/撤回/链尾转出的票失效、同分钟顺序、整批授权原子性、替换与单席改票、
  场次结束闸门、封票快照与复核、多动议独立、别名、重启与重放）。
- `test_publication.py` — 决定刊发/公报簿端到端测试（备稿绑定与动议闸门、前刊
  匹配与兄弟草稿唯一胜出、更正新刊与旧刊查阅、撤回阻断/已收录告知、丢应答+议事会
  重启续办查回同一刊号、公报簿独立重启、失联重放、并发送撤仲裁、子进程示例回归）。
- `demo.py` — 公示收件主线的可复跑旁白示例。
- `demo_hearings.py` — 听证联动改签主线的可复跑旁白示例。
- `demo_motions.py` — 动议表决/委托链/撤回失效/封票复核/重启的可复跑旁白示例。
- `demo_publication.py` — 决定刊发与公报簿主线的可复跑旁白示例（真实双进程、
  丢回执、分别重启、凭草稿号续办查回同一刊号、更正/竞争/撤回全规则）。
