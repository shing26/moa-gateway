# WD-LG-1 Warden LangGraph 对拍与 HITL 演示（实现方证据包）

> 状态：**实现完成，未做最终验收、未签收、未合并、未发布。**
> 基线：`7b4fec8b488c72f3fd7a2e36dd604ad3651487e9`（`shing26/wd-lg-1`）
> 证据生成命令：`uv run --extra langgraph python scripts/wd_lg1_warden_demo.py`

## 1. 交付物

| 路径 | 内容 |
|---|---|
| `plans/WD-LG-1.md` | 冻结契约（Allowed paths / AC / Verification / Forbidden） |
| `apps/code_review_pipeline/delivery/langgraph_flow.py` | 10 节点 LangGraph `StateGraph` 对照实现 |
| `scripts/wd_lg1_warden_demo.py` | 一条命令跑通对拍 + HITL interrupt/resume + 重启实测 |
| `tests/unit/test_wd_lg1_warden_langgraph.py` | 对拍、10 节点、审批超时、SQLite 跨进程恢复测试 |
| `docs/acceptance/wd-lg-1-20261223/parity_report.json` | 逐字段对拍报告（3 个场景，`diff_count=0`） |
| `docs/acceptance/wd-lg-1-20261223/restart_probe.json` | 重启存活实测（内存不存活 / SQLite 存活） |
| `docs/acceptance/wd-lg-1-20261223/demo.log` | 一条命令运行日志 |

主链未迁移：`DeliveryFlow`、`DeliveryRunState` 转移表、产品路由、CLI、`ENGINE`
选择均未改动。LangGraph 仍是 `pyproject.toml` 里既有的可选 extra，不新增依赖。

## 2. 10 节点拓扑

`NODE_NAMES` 恰为 10 个节点，编译后图节点集合由测试钉住：

| # | 节点 | 对应 FSM 阶段 / 作用 |
|---|---|---|
| 1 | `prepare` | `PREPARING`：建 `DeliveryRun`、落盘、`created` 审计；可选 preflight |
| 2 | `implement` | `IMPLEMENTING`：调用 `ImplementerPort`，预算/状态分支 |
| 3 | `verify` | `CHECKING`：调用 `ChangePreparerPort`，记录验证与 bundle |
| 4 | `revise` | `REVISING`：携带验证失败反馈回到 `implement` |
| 5 | `request_approval` | `READY_FOR_PUSH_APPROVAL`：落审批点 payload（不进 interrupt） |
| 6 | `await_approval` | 纯 `interrupt()` 节点：等待 `Command(resume=...)` |
| 7 | `push` | `PUSHING`：校验审批绑定（run_id/trace_id/bundle_hash）并发布 |
| 8 | `waiting_ci` | `WAITING_CI` 终态 |
| 9 | `rejected` | `REJECTED` 终态 + `approval_rejected` 失败记录 |
| 10 | `needs_human` | `NEEDS_HUMAN` / `FAILED` / `BUDGET_EXHAUSTED` / 审批超时原地失败 |

状态迁移全部调用 `apps/code_review_pipeline/delivery/state.py` 的
`assert_transition()`，没有第二份转移表。`request_approval` 与 `await_approval`
拆成两个节点，是因为 LangGraph 的 `interrupt()` 节点恢复时会从首行重放。

## 3. 对拍方法与实测结果

同一确定性任务（`fix add() in calc.py`）使用相同 clock、相同 run_id、
相同脚本化 `ImplementerPort` / `ChangePreparerPort` / `ChangePublisher`，
分别走 `DeliveryFlow`（FSM）与 `WardenLangGraphFlow`（LangGraph）：

- 比较内容：完整 `DeliveryRun.to_dict()`（状态、attempts、verification、
  bundle、push、usage、failure、时间戳）、全部审计转移（previous/current/detail）、
  审批点 payload（run_id/trace_id/bundle_hash）。
- 场景：`approve`、`reject`、`verify_failure_revision`（verify 失败 → revising →
  再次 verify → approve）。审批点比较取两端各自的权威来源：FSM 为
  `PushApprovalPort.request(run_id, bundle)` 收到的绑定值，LangGraph 为
  `interrupt()` 的 payload；两者都规范化为 `run_id/trace_id/bundle_hash` 三元组。
- 结果：3 个场景 `diff_count` 均为 0，总计 `diff_count=0`；
  `parity_report.json` 中 `diffs` 全为空列表。
- HITL：3 个场景都实测 `interrupt()` 挂起（`hitl_interrupted=true`）并经
  `Command(resume=...)` 恢复（`hitl_resumed=true`）；拒绝分支落到 `rejected`。
- 审批点差异为零仅指上述已建模的本地确定性路径；未建模项见 §5。

## 4. Checkpoint 机制与持久化边界（按实测记录）

| 机制 | 保存位置 | 重启/跨进程是否存活 | 实测证据 |
|---|---|---|---|
| 默认 `InMemorySaver` | 当前进程内存 | **否** | `restart_probe.json`：进程 1 完成挂起+恢复；进程 2 查同一 `thread_id` 得到 `graph_has_checkpoint=false` |
| 可选 `AsyncSqliteSaver` + `make_checkpoint_serde()` | 调用方指定的 SQLite 文件 | **是** | `restart_probe.json`：进程 1 挂起在 `ready_for_push_approval`；进程 2 读到 pending 中断并恢复，终态 `waiting_ci` |
| FSM 的 `DeliveryRun` JSON（`RunRecorderPort`） | 调用方记录存储 | 跨进程事实源 | 图 harness 使用内存记录器，不写 `data/` 或 `logs/`；生产主链仍由既有 run store 落盘 |

结论口径：LangGraph 默认 checkpoint 只保证**同一进程内**的中断/恢复；
跨进程恢复需要显式换用持久化 saver（本演示用 SQLite，仅作为可选演示；
不把 SQLite 引入主链，也不声称主链具备 LangGraph 持久化恢复）。

实现细节：图状态包含 `DeliveryRun` / `ChangeBundle` 等 dataclass，演示与测试
通过 `JsonPlusSerializer(allowed_msgpack_modules=...)` 显式放行这些类型；
未放行时 LangGraph 1.2 会打印“未来版本将阻断”的告警。这是 checkpoint
序列化的已知边界，不是主链能力。

## 5. 明确声明的范围与未建模项

- **主链权威不变**：本模块不被任何产品路由、CLI 或 `ENGINE` 分支引用。
- **心跳 sidecar 未建模**：`DeliveryFlow` 可选写 `<run_id>.heartbeat`；图 harness
  不写该文件（运行记录、审计、审批点对拍不受影响）。若要在生产中声称心跳
  等价，需要另立契约。
- **审批端口语义替换**：FSM 由 `PushApprovalPort.request()` 阻塞等人；图由
  `await_approval` 的 `interrupt()` 替代阻塞等待，恢复值包含审批身份字段，
  并交付同样的 `ChangeApproval` 校验（run_id/trace_id/bundle_hash）。
  审批超时分支已实现为等价于 FSM 的原地失败记录，并由单测覆盖。
- **仅 `single` topology**：与现有 S0 一致；`verified` 在构造时即拒绝，
  不静默降级。
- **飞书回调可选、未纳入验收**：本演示完全本地确定性，不调用飞书或真实
  审批/合并/推送接口。
- **演示使用脚本化 collaborators**：零网络、零 token、无外部配额；不是
  真实模型决策演示。

## 6. 验证命令与结果（实现方开发期自证，不替代独立验收）

```powershell
uv run --extra langgraph python scripts/wd_lg1_warden_demo.py
uv run --extra langgraph python -m pytest tests/unit/test_wd_lg1_warden_langgraph.py -q
uv run --extra langgraph python -m pytest tests/unit -q
uv run --extra langgraph ruff check .
git diff --check
```

- 演示：退出 0，`diff_count=0`，`restart_probe` 实测内存不存活、SQLite 存活；
  详见 `demo.log`、`parity_report.json`、`restart_probe.json`。
- 定向测试：`6 passed`（见最终提交说明中的实跑日志）。
- 全量测试与 ruff：见最终提交说明中的实跑结果。

最终验收需由**独立 Codex 新会话**按 `plans/WD-LG-1.md` §4 重跑并给出证据；
本实现方不自行签收、不合并、不发布，README 简历句不在本任务范围内。
