# Item 263 / WD-LG-1：Warden LangGraph 对拍与 HITL 演示（冻结契约 v1.0）

> 冻结时间：2026-12-23（owner 于 2026-12-23 14:20 CST 批准本契约）。
> 基线 HEAD：`7b4fec8b488c72f3fd7a2e36dd604ad3651487e9`（`shing26/wd-lg-1`）。
> 本任务只做实现；最终验收由独立 Codex 新会话执行，实现方不自行签收、不合并、不发布。

## 1. 目标

为 Warden delivery 主链提供**第二个引擎的对照实现**：同一任务分别走自建
`DeliveryFlow` FSM 与 10 节点 LangGraph `StateGraph`，输出逐字段对拍报告
（状态、产物、审批点），以及 HITL `interrupt()` / `Command(resume=...)` 演示。

边界不变：主链仍由 `DeliveryFlow` 与 `apps/code_review_pipeline/delivery/state.py`
的转移表定义；LangGraph 只是对照/演示，不被任何产品路由调用。不新增依赖、
不新增外部配额服务、不改主链默认运行时。

## 2. Allowed paths

只允许新增或修改以下路径：

- `plans/WD-LG-1.md`（本契约）
- `apps/code_review_pipeline/delivery/langgraph_flow.py`（新增：10 节点 StateGraph 适配器）
- `scripts/wd_lg1_warden_demo.py`（新增：一条命令跑通对拍 + HITL 演示 + 重启实测）
- `tests/unit/test_wd_lg1_warden_langgraph.py`（新增：对拍、HITL、checkpoint 边界测试）
- `docs/acceptance/wd-lg-1-20261223/report.md`（新增：证据说明与限制）
- `docs/acceptance/wd-lg-1-20261223/parity_report.json`（新增：逐字段对拍报告）
- `docs/acceptance/wd-lg-1-20261223/restart_probe.json`（新增：重启存活实测记录）
- `docs/acceptance/wd-lg-1-20261223/demo.log`（新增：一条命令运行日志）

约定：不改既有 `flow.py`、`state.py`、`models.py`、`ports.py`、`run_store.py`
等主链文件；实现完全复用现有端口/模型/转移校验。

## 3. Acceptance criteria（实现方自证仅限开发期，验收由独立 Verifier 重跑）

- AC1 10 节点 StateGraph：`langgraph_flow.py` 编译出的图恰有 10 个节点
  （`prepare` / `implement` / `verify` / `revise` / `request_approval` /
  `await_approval` / `push` / `waiting_ci` / `rejected` / `needs_human`），
  且每个状态变更都经 `assert_transition()` 校验，不另造转移表。
- AC2 对拍零差异：同一确定性任务（含 approve 与 reject 两条审批分支，以及
  验证失败修订分支）分别走 FSM 与 LangGraph，在相同 clock/run_id 下比较
  `DeliveryRun.to_dict()` 的全部字段、审计转移序列、审批点 payload；报告写入
  `parity_report.json`，差异必须为空列表，或逐条标注原因。
- AC3 HITL 中断/恢复：图在 `await_approval` 节点通过 `interrupt()` 挂起，
  批准与拒绝均能经 `Command(resume=...)` 恢复并得到正确终态
  （`waiting_ci` / `rejected`）；挂起期间状态为 `ready_for_push_approval`，
  重启后不重复执行实现者/验证者（approve 分支一次性副作用）。
- AC4 一条命令跑通：`uv run --extra langgraph python scripts/wd_lg1_warden_demo.py`
  在本地确定性档零网络、零 token、零外部配额，60 秒内完成并写出证据文件；
  飞书回调不在范围内。
- AC5 Checkpoint 实情：如实记录默认 `InMemorySaver` 与可选 SQLite checkpointer
  的持久化边界；重启是否存活必须有实测记录（`restart_probe.json`），不得夸大。
  默认内存 checkpoint 只在本进程内有效；SQLite checkpoint 跨进程存活以实测为准。
- AC6 全量单元测试通过：`uv run pytest tests/unit -q` 无失败；本文件新增测试
  自身不得 skip（除明确的 langgraph 可选 extra 未安装时的 importorskip）。
- AC7 不触碰主链与简历句：`git diff --name-only <base>..HEAD` 仅包含 §2 路径；
  `README.md`、`app/**`、既有 `apps/code_review_pipeline/delivery/*.py`、
  `pyproject.toml`、`uv.lock` 零改动；不合并、不发布。

## 4. Verification commands（Verifier 亲自重跑）

```powershell
git rev-parse HEAD
git status --short
git diff --name-only 7b4fec8b488c72f3fd7a2e36dd604ad3651487e9..HEAD
uv run --extra langgraph python scripts/wd_lg1_warden_demo.py
uv run --extra langgraph python -m pytest tests/unit/test_wd_lg1_warden_langgraph.py -q
uv run --extra langgraph python -m pytest tests/unit -q
uv run --extra langgraph ruff check .
git diff --check
```

验收判据：AC1–AC7 逐条核对；`parity_report.json` 的 `diff_count == 0`；
`restart_probe.json` 同时记录内存不存活与 SQLite 跨进程存活的实测结果；
`demo.log` 含一条命令的完整输出；证据文件已提交到本分支。

## 5. Forbidden

- 不把主链迁到 LangGraph：不改 `DeliveryFlow` 默认执行路径、不改 `ENGINE`
  选择、不改任何产品路由/CLI 的 delivery 行为。
- 不弱化/删除/跳过既有测试，不关闭 lint/typecheck，不改冻结契约。
- 不新增依赖、不改 `pyproject.toml` / `uv.lock`、不新增外部配额服务。
- 不调用真实审批/合并/推送接口，不写 `data/` / `logs/` / `.env`，不触碰远端。
- 不改 `README.md` 的简历句（由 Scout 在验收后回填）。
- 不自行最终验收、不签收、不合并、不发布；不中途切换模型额度。

## 6. 实现说明（Checkpoint 与持久化边界，实现后按实测回填）

- 默认 checkpointer 为 `InMemorySaver`：只保存当前进程内存中的线程快照，
  进程退出即丢失；FSM 的 `DeliveryRun` 记录（`RunRecorderPort`）是跨进程的
  事实源，而不是 LangGraph checkpoint。
- 可选 `SqliteSaver`（`--checkpoint sqlite:<path>`）：把 checkpoint 写到
  SQLite 文件，可跨进程恢复中断的图；这是演示/对照用可选能力，不改变主链。
- 重启实测结果见 `docs/acceptance/wd-lg-1-20261223/restart_probe.json`；
  本文不预写结论，以实测记录为准。
