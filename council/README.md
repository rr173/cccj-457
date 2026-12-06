# 街区议事会公示 / 收件窗口后端

本地模拟的 Python HTTP 后端（仅标准库，无第三方依赖）。办事员据布告栏张贴证据
关闭各片区的意见收件窗口；证据经补正后，不再能证明达标的窗口自动恢复收件。

## 运行

```bash
cd council
python3 server.py --host 127.0.0.1 --port 8080 --state council_state.json
```

- 状态在每次成功变更后原子写入 `--state` 指定的 JSON 文件，重启后自动续办。
- 所有请求/响应均为 JSON。所有**写**请求必须带 `op_id`（幂等键，见下）。
- 业务时钟为全局整数分钟，用 `POST /clock` 推进（只能向前）。

## 测试与可复跑示例

```bash
cd council
python3 -m unittest test_core test_api   # 单元 + 端到端测试
python3 demo.py                          # 完整旁白式示例（开案→补报→停收→录入→更正→重启）
```

`demo.py` 覆盖：开案、矛盾补报整次拒绝、过早停收被拒（给出可行动作分钟与未达标
分钟）、插在已知动作之前的补登、两片区停收、纸件受理/拒收、同号幂等、更正使凭据
失效并记录原因、被拒纸件再录、重启后续办与重放。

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

## 文件

- `core.py` — 领域逻辑：证据可行性、最小闭集保证判定、停收/凭据/纸件、持久化。
- `server.py` — HTTP 层（路由、幂等、全局锁、JSON）。
- `test_core.py` — 算法单测（含对暴力枚举的交叉验证）。
- `test_api.py` — 端到端测试（含重启持久化与幂等）。
- `demo.py` — 可复跑旁白示例。
