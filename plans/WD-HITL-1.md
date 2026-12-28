# WD-HITL-1 Warden 尾巴：HITL 审批状态重启持久化 + K=3 多轮评测（实现方冻结契约）

> 冻结时间：2026-12-28（开工读取 item 282 原文后冻结，实现前提交）。
> 基线 HEAD：`824724f176bdbca833d927a9bd53f68e0bd05312`（`ssh443/main`）。
> 分支：`shing26/wd-hitl-1`；worktree：`D:/orca/workspaces/moa-gateway/wd-hitl-1`。
> 角色：Implementer。最终验收由独立 Codex Verifier 新会话执行，实现方不自宣通过、
> 不合并、不部署、不发布、不打 tag、不删分支。
> 范围说明：本分支只实现并交付 **A. HITL 审批状态重启持久化 + 回归测试**；
> **B. K=3 多轮评测** 由另行派发的评测 worker 在干净的 `ssh443/main` worktree 上执行，
> 不混入本 PR 代码。以下冻结要求、验收标准、Verification commands、Forbidden 均逐字
> 抄录 item 282 原文，不删减、不弱化。

**批准留痕**：Shing 2026-12-28 14:34 HKT 批准处理尾巴（owner's agent handoff msg_81a6c7146a9b）。批准范围：Warden（moa-gateway）的 HITL 审批状态重启持久化 + 回归测试；K=3 多轮评测在额度允许时跑并给通过率区间、不足则记录阻塞。**飞书双向桥 / OTel 明确不在本批**。建 item 在 Coder 名下、Codex 独立验证、证据落 item、Shing 批准后才合并；不部署/发布/tag/删分支。

**基线**：`shing26/moa-gateway` `ssh443/main`（开工时 fetch 记录 SHA；本机 https origin fetch 受 127.0.0.1 代理影响失败，用 `ssh443` remote）。
**交付方式**：独立 worktree / 分支 `shing26/wd-hitl-1` / 单个 PR 指向 `main`；Implementer 与独立 Codex Verifier 分离会话；一项目一 run。

## 1. Allowed paths（仅这些；需要扩范围先回报，不得先改后报）
- `app/engine.py` — `SessionStore` / `Engine` 的 HITL 会话状态持久化与重启恢复（含 `RedisHitlStorage` 复用）
- `app/deps.py` — 仅持久化存储接线（如需）
- `app/fsm/state_machine.py` — 仅序列化所需的纯辅助（不改迁移表）
- `app/redis_state/` — 仅当需要复用/扩展存储封装（无必要不改）
- `app/merge_worker.py` — 仅过期清理与「降级内存」语义和持久化状态对齐
- `app/routes/webhook.py`、`app/routes/feishu.py` — 仅当恢复路径需要显式处理（必须保住真失效的 `hitl_expired` 语义）
- `tests/unit/test_engine_hitl.py`、`tests/unit/test_hitl_restart_persistence.py`（新）及直接相关测试
- `plans/WD-HITL-1.md`（本契约冻结）

## 2. Acceptance criteria

### 冻结要求

#### A. HITL 审批状态重启持久化 + 回归测试
1. 会话到达 `NEEDS_HUMAN`（存在挂起 HITL）时，在已配置且可用的持久存储（现有 `RedisHitlStorage` 路径）中持久化 FSM 会话上下文（`StateContext`：`state`、`state_stack`、`metadata.hitl_pending`、`retry_count` 等），TTL 与挂起 HITL 记录对齐（不短于其有效期；实现并记录取值）。
2. 模拟重启（全新 `Engine`/`SessionStore`，共享同一持久存储）后，`decide_hitl(approve=True|False)` 必须恢复会话状态并正确应用 `HUMAN_APPROVED`/`HUMAN_REJECTED`：返回 `expired=False`，状态分别到 `EXECUTING`/`REJECTED`，`state_stack`/`metadata` 正确；同一审批第二次决策不得重复生效。
3. 真正无状态/已过期（从未持久化、TTL 过期）仍返回 `expired=True`；webhook 与飞书回调保持现有 `hitl_expired` 语义（不 500、不砖化卡片）。
4. 存储降级为进程内存（Redis 不可用 fallback）不得假装跨重启持久：模拟重启后仍按失效处理。
5. 存储读取异常/损坏 payload 不得崩溃：记录告警并视为不可用/失效。
6. 审批完成（`HUMAN_APPROVED`/`HUMAN_REJECTED`，及 `RESET`/`CANCEL`）清理持久化的会话状态，避免陈旧状态重放。
7. 兼容旧 `HitlRequest` 记录（缺新字段仍可反序列化）；既有单进程流程与过期清理（`merge_worker`）不回归。
8. 回归测试覆盖：重启后批准、重启后拒绝、真失效仍 `expired`、重复决策不重复生效、降级内存不跨重启、storage 异常/损坏载荷；至少一条路由级回归（webhook 或飞书）证明重启后点批准得到 `hitl_approve` 审计而不是 `hitl_expired`。

#### B. K=3 多轮评测（按已冻结协议 `multiround-v1`）
- 协议依据：`docs/acceptance/eval-multiround-preregistration.md`（K=3、26 条用例、固定顺序、live 与 gate_state 分开、Wilson 95%、`sufficient` 规则）与 `plans/multiround-eval-20261117.md`。
- 在干净的 `ssh443/main` worktree 上执行（不混入本 PR 代码）：
  `.venv/Scripts/python.exe scripts/run_eval_baseline.py --rounds 3 --report evals/reports/<name>.json`
  再用 `.venv/Scripts/python.exe scripts/eval_report.py evals/reports/<name>.json --json` 出聚合与 Wilson 95% 区间。
- 额度/环境允许则跑完 3 轮：只在 ≥3 轮时给通过率结论；同时报告轮数、分子/分母、Wilson 95% 区间、per-case 向量、per-class 分解、excluded 计数；不得合并 live 与 gate_state。
- 额度/环境不足（模型端点 429/额度、Postgres/Redis 不可用、Docker 缺失等）则记录精确阻塞证据（命令、报错原文、时间、缺失项），不得伪造数字、不得改协议/用例/模型快照、不得挑轮次或选例；少于 3 轮不得对外宣称通过率。
- 预注册 §7 已登记成本：约 6.7h / ~47M tokens；Shing 2026-12-28 14:34 的批准是本批开跑依据。
- 评测报告保留在 worktree `evals/reports/`（不提交进仓库，另行附 item 证据）；不 push eval 分支、不删分支/标签。

### 验收标准
- A 全项实现 + 回归测试通过；B 按协议完成并给出区间，或给出可复核阻塞记录。
- 窄测、相关回归、全量 `tests/unit` 全绿；`ruff check`、`git diff --check` 绿；不删/弱化测试、不 skip、不关 lint/typecheck。
- 独立 Codex Verifier 会话（只读，位于被审代码最近上下文）复验 PASS；证据绑定 PR HEAD SHA + `git status --short`；若评测跑成则独立复算聚合/区间，若阻塞则核对阻塞证据。
- 证据包落 item；Shing 看证据在 item 批准后才合并（仅合并）；不部署/发布/tag/删分支。

## 3. Verification commands
- 窄测：`.venv/Scripts/python.exe -m pytest tests/unit/test_engine_hitl.py tests/unit/test_hitl_restart_persistence.py -q`
- 相关回归：`.venv/Scripts/python.exe -m pytest tests/unit/test_feishu_route.py tests/unit/test_health_merge_worker.py tests/unit/test_webhook_logging.py tests/unit/test_collaboration_checkpoint.py -q`
- 全量：`.venv/Scripts/python.exe -m pytest tests/unit -q`（按仓库 CI 口径；如有 integration 测试也按 CI 跑）
- Lint：`.venv/Scripts/python.exe -m ruff check app tests/unit/<相关测试>`
- 评测：`.venv/Scripts/python.exe scripts/run_eval_baseline.py --rounds 3 --report evals/reports/<name>.json` → `scripts/eval_report.py ... --json`
- `git diff --check`

## 4. Forbidden
- 不做飞书双向桥、不做 OTel/可观测性扩展；不动不相关模块；不动其他仓库。
- 不改 `eval/l0.py` 判据、用例语料、模型/环境快照、预注册协议；不选例/选轮次；<3 轮不对外宣称通过率。
- 不写密钥/真实凭据进仓库、不打印 secret、不改 `.env`。
- 不删/弱化测试断言、不 skip 测试、不关 lint/typecheck。
- 不合并、不部署、不发布、不打 tag、不删分支；Implementer 不自宣验收通过；不修改先前证据原件。

## 5. 实现记录（实现后按实填）
- 持久化位置与键：复用现有 `SessionStore` 的 `RedisHitlStorage` 路径（`app/engine.py`，未新增第二套存储）；
  键为 `moa:hitl_session:<session_id>`（与挂起 HITL 记录 `moa:hitl:<hitl_id>` 分开命名空间），
  值为 `StateContext` 的 JSON 快照（`schema` / `session_id` / `trace_id` / `state` /
  `retry_count` / `state_stack` / `metadata` / `hitl_pending`）。
  写入时机：`Engine._handle_event_locked` 处理 `Event.NEEDS_HUMAN` 后。
  恢复时机：`decide_hitl` 在 `_session_states` 缺失时先读快照并校验（必须 `SUSPENDED` 且
  `hitl_pending=true`、`session_id` 一致），再应用 `HUMAN_APPROVED`/`HUMAN_REJECTED`。
- TTL 取值与对齐说明：不设更短独立 TTL，复用底层存储默认 TTL——`RedisHitlStorage.DEFAULT_TTL = 3600` 秒
  （或构造参数 `ttl` 覆盖值），与 `store_hitl` 写出的挂起记录同一有效期；实现上对持久化
  `set` 传 `ttl=getattr(storage, "ttl", None)`。`test_hitl_restart_persistence.py` 断言默认 3600s
  与自定义 120s 两种配置下会话状态 TTL 均等于挂起记录 TTL。
- 降级内存语义：`SessionStore._has_durable_storage()` 要求 `_storage is not None` 且
  `using_memory` 为假；无持久存储或 Redis 已降级为进程内存时**跳过持久化**；若写入过程中
  发生降级则删除进程内存副本。`get_session_state` 在降级时返回 `None`，因此模拟重启后
  仍按失效处理（`expired=True`）。storage 读/写异常与损坏载荷均记 warning 并视为不可用/
  失效，不崩溃。
- 清理时机：`HUMAN_APPROVED` / `HUMAN_REJECTED` 应用成功后、`RESET` / `CANCEL` 事件、
  `Engine.reset_session()` 以及 `decide_hitl` 判失效时删除持久化快照；TTL 作为兜底。
