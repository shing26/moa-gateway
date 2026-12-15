# W-P2 契约：审批执行面（Approval Execution）

> **状态：已冻结 v1.0（2026-12-15）。** owner 已确认 §10 Q1–Q5 全部取推荐（Q1=A、Q2=B、Q3=A、Q4=A、Q5=A，item 203 / event e3277）；阻塞项按 §2.7 默认降级口径冻结：**B1-a、B2 按 Q2-B（不改 `app/config.py`）、B3-a、B4（缺存储/token 时 503 fail-closed）、B5（POST 白名单 abandon + push-decision + merge-decision 三个）**。不扩 Allowed paths。Implementer 按本契约实现；冻结后任何口径、路径或 AC 变更必须追加 §11 修订行。
> **基线：** `origin/main` @ `526b2e475801be675b8b24e477fa4192eecc9fbb`（已核实存在；P1 已合并）。勘察工作区 `D:/orca/workspaces/moa-gateway/sheepshead` 分支 `shing26/sheepshead` @ `22d95d1`（`origin/main` 的祖先、落后 15 个 B14-WD 提交，`git status --short` 为空）；本文引用的源码行号在 `22d95d1` 与 `526b2e4` 之间一致（两提交间改动仅 `app/static/dashboard.css`、`tests/unit/test_dashboard_static_js.py`、`tests/unit/test_dashboard_product_surface.py` 的聊天示例文案 2 行）。
> **判定：** 必走验收链路（新增两个写端点、涉及鉴权/审计/合并远端写，按高一档处理）。
> **冻结权：** owner 决定 §10 的产品范围与身份口径；Cc 按第 10 节冻结技术口径；Implementer 不得改本契约。冻结后任何口径、路径或 AC 变更必须追加第 11 节修订行。
> **证据边界：** 本文所有「有/没有/硬编码」均给出 `file:line` 或实测命令；查不到的写「未找到，需 owner 确认」。不含密钥、口令、token 或 `.env` 内容。

---

## 1. 一句话

在 W-P1 审批中心（只读聚合 + abandon-only 写入口）之上，新增**两条 Web 审批执行写通道**：对**飞书模式下有 sidecar 与共享存储的 pending 推送审批**写既有 decision key（`pop_hitl` 原子认领 + bundle 绑定校验），对**状态为 `awaiting_approval` 的合并审批**复用 `MergeExecutor.execute` 执行批准/拒绝；两条通道不改交付/合并领域层，沿用 `X-HITL-Approver-Token` 令牌闸、fail-closed 与哈希链审计，并在审计与页面如实标注 Web 通道的已知身份/通道限制。

---

## 2. 背景与勘察事实

### 2.1 P1 已合并的底座

- P1 已交付并合并在 `origin/main`：只读聚合 `GET /dashboard/api/product/ops/summary`、`GET /dashboard/api/product/ops/approvals`（口径纯函数 `app/services/approval_metrics.py`）；唯一写端点 `POST /dashboard/api/product/runs/{run_id}/abandon`（`app/routes/product_surface.py:212-277`，令牌闸在解析请求体/读取任何记录之前 `:214-227`；`GATEWAY_ALLOW_INSECURE` 不绕过）。
- 前端：`/dashboard/product/approvals` 审批中心（`app/rendering/product_html.py:521`）与 `/dashboard/product/runs` 台账筛选；P1 的交互/审计/截图证据模式见 `scripts/verify_approval_center.py:1-16`、`docs/acceptance/w-p1-approval-center-live.md`。
- P1 明确把两条写通道留给 P2：P1 契约 §10 Q1/Q5 与 ADR-045 决策 2 写「不做 Web 批准/拒绝/合并」、若要做「必须另立契约重新评审」（`docs/adr/adr-045-approval-operations-center.md:27-31,53-55`）。本契约即该新契约。
- P1 §4.6 的禁面继续有效：`apps/code_review_pipeline/delivery/**`、`apps/code_review_pipeline/merge_*`、`app/middleware/auth.py`、`app/routes/chat.py`、`app/routes/feishu.py`、`app/routes/webhook.py`、`app/routes/github_delivery.py`、`app/cli.py`、`app/config.py`、`.github/workflows/**`、`pyproject.toml`、`uv.lock`、`.env.template`、`README.md`、`design-preview/**`、`logs/**`、`data/**`。

### 2.2 A. 推送审批的 Web 决策通道（P1-Q1-B）

**A1. pending 来源与字段**

- 侧车 `<run_dir>/.push-approvals/<hitl_id>.json` 由 `apps/code_review_pipeline/delivery/push_approval_registry.py` 维护：`write_pending`（`:74-101`）落盘字段固定为 `schema_version/hitl_id/run_id/repo/branch/card_message_id/target/created_at/expires_at/state`；`list_pending`（`:109-129`）、`clear_pending`（`:104-106`）、过期巡检 `sweep_push_cards`（`:166-264`，`grace_s=120`、`max_age_s=7*24*3600`）。
- **侧车不含 `bundle_hash`，也不含 `operator_login`**（`push_approval_registry.py:88-99`）。侧车自述「只是展示层：读写失败只能告警」（`:1-9`）。
- 侧车的 `hitl_id` 即 `FeishuPushApprovalPort.request` 生成的 HITL key：`HitlRequest.trace_id = hitl_id`，并先 `store_hitl` 再发卡再写侧车（`feishu_approval.py:305-342`）。`HitlRequest.delivery_payload`（`app/engine.py:27-50`）包含 `run_id/repo/branch/bundle_hash/patch_hash/verify_exit_code/file_count/operator_login/expires_at`（`feishu_approval.py:278-288`）。
- sidecar 只在 sender 返回 `message_id` 且 `registry_dir` 可写时产生（`feishu_approval.py:321-342,433-466`）；旧 sender 无 message id 则没有侧车（`:326-329`）。

**A2. 决策写入：非 CAS 的 `storage.set`**

- decision key 前缀 `moa:delivery_push_decision:<hitl_id>`（`feishu_approval.py:42,50-51`）。
- `shared_storage_available` 先读探针再判断 `using_memory`（`:58-72`）；`write_decision` 先判共享存储可用，然后 `storage.set(key, json, ttl=max(60, int(ttl_s)))`（`:75-93`），**不是 CAS / SETNX**，后写会覆盖前写。
- `read_decision` 读 JSON，损坏返回 `None`（`:96-108`）。
- 飞书回调的 TTL 为 `max(60, settings.feishu_push_approval_timeout_s + 60)`（`app/routes/feishu.py:287`；`timeout_s` 默认 1800，`app/config.py:371-375`）。

**A3. 飞书回调决策 payload 形状与校验顺序**

- `_process_hitl_card`：先 `approver_gate_error`（白名单 `HITL_APPROVER_IDS`，必须在认领前，`app/routes/feishu.py:149-161`），再 `pop_hitl` 原子认领（`:162-168`）；`pop_hitl` 基于 `RedisHitlStorage.pop` 的 GETDEL/Lua 原子取走并删除（`app/engine.py:195-221,271-295`）。
- `_handle_push_approval_decision`（`app/routes/feishu.py:269-406`）：
  - 从 `hitl.delivery_payload` 取 `run_id`、`bundle_hash`（`:283-285`）；先查共享存储（`:342-348`）。
  - **bundle 绑定**：用 `delivery_run_store.load(run_id)` 读当前 run 的 `bundle.bundle_hash`，与 `pending_hash` 比较；`run_id` 缺失 / `pending_hash` 缺失 / 不相等 → 写 **`decision="reject", reason="bundle_mismatch"`**（`:350-366`），不是返回 HTTP 错误。
  - **自审批**：`FEISHU_OPERATOR_OPEN_ID` 与回调 `operator_id` 比较；相等且非 insecure → 写 reject `reason="self_approval"`（`:368-381`）；未配置且非 insecure → 写 reject `reason="operator_unverified"`（`:382-389`）；insecure 时记 `insecure_self_approval`/`insecure_operator_unverified` gate。注意自审批判定发生在 `pop_hitl` **之后**，即飞书路径会消耗 pending 并写一条 reject。
  - 正常：`approve` → decision `approve` reason `""`；`reject` → decision `reject` reason `"rejected_by_human"`（`:393-406`）。
  - payload 形状（`_decision`，`:295-304`）：`{decision, approver, channel:"feishu", identity_verified:true, gate, bundle_hash, reason}`。`approver` 是回调 `operator_id`（飞书 open_id）。
- 下游 `DeliveryFlow` 对结果的校验（`apps/code_review_pipeline/delivery/flow.py:361-432`）：`PushApprovalTimedOut` → 原地记 `approval_timed_out`（`:366-375`）；其他异常 → `NEEDS_HUMAN/infra_error`（`:376-384`）；`approval is None` → `REJECTED/approval_rejected`（`:385-393`）；`run_id` 或 `trace_id/bundle_hash` 不匹配 → `NEEDS_HUMAN`（`:394-417`）；通过后进入 `PUSHING`，审计写 `approver/channel/identity_verified/operator_login/gate`（`:421-432`）。

**A4. CLI 侧消费（Web 写入 decision 是否无差别生效）**

- `FeishuPushApprovalPort.request` 在发卡登记后进入轮询：每 `poll_interval_s`（默认 2.0s）`read_decision(self._session_store, hitl_id)`，直到 deadline（`feishu_approval.py:344-350`）。
- 消费逻辑**只看 `decision.get("decision") == "approve"`、`decision.get("bundle_hash") == bundle.bundle_hash`、`approver`、`gate`**，不检查 `channel`、不检查 `identity_verified`、不校验 approver ≠ operator（`:371-431`）。
- reject / bundle 不匹配 → 改卡为 rejected、清侧车、返回 `None`（`:371-405`）；approve → 改卡 approved、清侧车、返回 `ChangeApproval`（`:407-431`）；超时 → 改卡 expired、清侧车、抛 `PushApprovalTimedOut`（`:351-367`）。
- 因此：**Web 只要写入同 key 同形状的 decision，且 CLI 进程在 deadline 前仍存活轮询，CLI 就无差别消费，无需改 delivery 领域层即可生效**。前提：pending 必须是飞书模式（requires `FEISHU_PUSH_APPROVAL_ENABLED`、目标会话、app 凭据、`HITL_APPROVER_IDS`/insecure、`FEISHU_OPERATOR_OPEN_ID`/insecure、共享 Redis，`feishu_approval.py:229-261`）；终端通道没有侧车与 decision key（`approval_port.py` 无 decision 轮询，P1 §2.4 已核实），Web 无法代批终端 pending。
- **关键硬编码（实现阻塞 B1）**：`ChangeApproval` 在 `feishu_approval.py:419-431` 硬编码 `channel="feishu"`、`identity_verified=True`，`operator_login=operator_login`（run 发起者的 GitHub 登录），仅 `approver/gate` 来自 decision。即使 decision 写 `channel:"web"`，`DeliveryFlow` 的 `approved` 生命周期审计仍会写 `channel="feishu", identity_verified=true`。不改该文件则无法让交付审计如实区分 Web；见 §2.7。

**A5. 审计真实语义（纠正任务前提）**

- `_handle_push_approval_decision` **不调用** `record_human_decision`，而是调用 `log_request(...)`（`app/routes/feishu.py:313-340`）：`agent_name=hitl.agent_name`（`delivery_push_gate`）、`intent=hitl.intent`（`push_approval`）、`guard_action = "push_approval_<reason or decision>"`（写失败为 `push_approval_write_failed`）、`hitl_decision`、`hitl_duration_ms`、`hitl_kind`、`hitl_operator=operator_id`、`output_text=json.dumps(payload)[:2000]`。`guard_action=hitl_approve/hitl_reject` 属于**普通聊天 HITL** 路径（`feishu.py:193-254`，尤其 `:248`），不是推送审批。
- 推送审批的 `approved`/`approval_rejected` 生命周期审计由 CLI 的 `DeliveryFlow._move` 在消费 decision 后写（`flow.py:385-432`）。
- 合并审批才调用 `record_human_decision`（`feishu.py:856-862`）；该函数定义在 `apps/code_review_pipeline/task_audit.py:107-145`，支持可选 `run_id/trace_id/bundle_hash/identity_verified/channel`（默认 `False`/`""`，诚实默认），**没有 `reason` 参数**。飞书合并回调没有传 `channel`/`identity_verified`，所以现有合并审计的这两项是空/恒为默认值；Web 路由可以直接传入 `channel="web"`（无需改 `task_audit.py`）。
- `log_request` 写 `AuditEntry` 经 `app/middleware/request_logger.py:42-139` → `app/audit/recorder.py:30-39` 单例 WAL 进哈希链。P1 审批历史只读 `agent_name == "delivery_lifecycle"` 的事件（`app/services/approval_metrics.py:29-42,267,737`），因此 Web 请求审计不会污染 P1 审批历史。

**A6. 幂等/并发/过期的可用原语**

- `write_decision` 非 CAS（见 A2）；但 `SessionStore.pop_hitl`/`get_hitl` 提供原子认领与只读窥视（`app/engine.py:271-308`），与飞书回调同一原语。Web 路由可在**校验通过后**调用 `pop_hitl` 认领再 `write_decision`，从而不需要在 delivery 域新增 CAS：并发的 Web/飞书只有一方拿到 HITL，另一方 409。
- HITL 记录本身有 Redis 默认 TTL 3600s（`app/engine.py:67`）、存储 key `moa:hitl`；侧车有独立 `expires_at`（`created_at + timeout_s`，`feishu_approval.py:272-288,333-342`）。`delete`/pop 后不恢复。
- 失败消耗风险：飞书回调先 `pop_hitl` 再校验 bundle/自审批/写存储（`feishu.py:162-168,342-406`），存储写失败时记录已消耗。Web 通道应把**不涉及决策的失败**（令牌/参数/过期/存储不可用/未知 hitl/已决定）全部放在 `pop_hitl` 之前，只有通过后才认领（见 §3.4 顺序）。

### 2.3 B. 合并审批的 Web 决策通道（P1-Q5-B）

**B1. 状态机与执行器（纠正任务前提：不是 16 态）**

- `apps/code_review_pipeline/merge_state.py` 定义 **8 个 `MergeState`**（`watching/ci_failed/awaiting_approval/merging/merged/rejected/failed/superseded`，`:25-43`）与 **7 个 `MergeAction`**（`ci_green/ci_red/approve/reject/complete/fail/supersede`，`:46-53`）。16 态的是交付运行状态机（`delivery/state.py`），不是合并 FSM。
- `ALLOWED_ACTIONS`（`merge_state.py:57-95`）：`AWAITING_APPROVAL` 允许 `APPROVE/REJECT/CI_RED/FAIL/SUPERSEDE`；`MERGING` 只允许 `COMPLETE/FAIL`；`MERGED/REJECTED/FAILED/SUPERSEDED` 无动作（终态）。`ACTION_TARGET`（`:98-106`）；非法转移抛 `InvalidMergeTransition`（`:109-124`）。
- `MergeRecord` 身份是 `(repo, pr_number, head_sha)` 三元组（`apps/code_review_pipeline/merge_store.py:35-84`），`task_key = owner/repo#pr@head_sha`（`:76-78`）；记录含 `state/ci_state/ci_failing/card_message_id/approver/merged_sha/failure_reason/run_id/trace_id/bundle_hash/transitions`（`:35-72`）。run 快照的 `merge` 字段是它的完整同步副本（`delivery/models.py:276-295` 序列化，字段含 `repo/pr_number/head_sha/state/bundle_hash/transitions`；`delivery/run_store.py:351-368` 反序列化）。
- `MergeStore.token_key`/transition：内存实现 `MergeStore.transition`（`merge_store.py:174-185`）直接调用共享 `_record_transition`（`:137-155`）算 `next_state`；Postgres 实现 `PostgresMergeStore.transition`（`:404-455`）用条件 UPDATE（`WHERE ... AND state = %s`，`:427-441`）做乐观锁，状态不符则重读并抛 `InvalidMergeTransition`（`:442-449`）。
- `MergeExecutor.execute(task_key, action, approver)`（`apps/code_review_pipeline/merge_executor.py:75-160`）：
  - `reject`：`transition(REJECT)` → `_sync` run → 返回 `MergeOutcome(merged=False, status="rejected", message="已拒绝")`（`:88-97`）。
  - `approve`：先 `transition(APPROVE)`（进入 `MERGING`）并同步 run（`:100-106`）；`get_pr` 异常 → `transition(FAIL)` + `_sync` + `MergeOutcome(status="error")`（`:112-123`）；`mergeable is False` 或 `mergeable_state=="dirty"` → `transition(FAIL)` + `status="not_mergeable"`（`:125-137`）；随后 `merge_pr(..., sha=record.head_sha)` 以 head_sha 为乐观锁（`:140-158`）：`merged` → `COMPLETE` 并写 `merged_sha`；否则 → `FAIL`，状态原样取自 GitHub 客户端返回。
  - `GitHubClient.merge_pr` 的可预期状态（`apps/code_review_pipeline/routing/github_client.py:569-613`）：`405→not_mergeable`、`409→sha_mismatch`、`403→forbidden`、响应体 `merged=false→refused`、`merged=true→merged/sha`；`MergeOutcome` 定义 `:159-169`。
  - `_sync` 是对 run 快照的最好努力回写，失败只记日志不抛（`merge_executor.py:59-73`；`run_store.py:176-253`）。
- 合并记录进入 run 快照的映射：`_MERGE_TO_RUN_STATE`（`run_store.py:42-49`）把 `awaiting_approval` 映到 `awaiting_merge_approval`、`merged→merged`、`rejected→rejected`、`failed/superseded→needs_human`；`_merge_target`（`:72-97`）只前进不回退。交付 Flow 在推送后以 `WAITING_CI` 结束（`delivery/flow.py:464`），`awaiting_merge_approval` 由合并轮询侧 `sync_from_merge` 写回，**此阶段通常没有交付 CLI 心跳**（`Heartbeat` 覆盖整个 flow 生命周期，`delivery/flow.py:104-123`；`app/cli.py:526`）。因此合并审批的 Web 可操作性**不能**以 run `liveness == live` 为门槛。

**B2. 飞书合并回调的现有语义**

- `_handle_merge_approval`（`app/routes/feishu.py:806-895`）：
  - 构造 `MergeExecutor(merge_store, build_github_client(), run_store=delivery_run_store, audit=WalDeliveryAudit())`（`:827-832`），`merge_store`/`delivery_run_store` 来自 `app/deps.py:60,64`。
  - `InvalidMergeTransition | MergeNotFound` → `_handle_stale_merge_approval`（`:835-841,897-952`）：解析 `hitl_id`（即 `task_key`，`_parse_merge_identity` `:961-980`）读当前记录，`state` 缺失记 `"missing"`；已 `merged` 回 `"该 PR 已合并"`，否则 `"审批卡已失效（当前状态：...）"`；改卡/回话失败只告警；**不写决策审计、不做状态迁移**；返回 HTTP **409** `{"status":"stale","state":...}`（`:952`）。
  - 其他异常 → 记录并返回 **500** `{"error":"merge_execution_failed"}`（`:842-848`），不写审计。
  - 成功后计算 `duration_ms`（`created_at` → now，`:852-854`），调用 `record_human_decision(task_id=hitl_id, repo=hitl_id.split("#")[0], operator=operator_id, decision=action, duration_ms=...)`（`:856-862`），异常只记日志不影响结果（`:863-864`）；改卡（`:866`）并回飞书消息（`:868-894`）。返回 200 `{trace_id,status,sha|message}`。
- 飞书合并路径在 `pop_hitl` 之后的 `HITL_APPROVER_IDS` 闸基于飞书 open_id（`feishu.py:152-161`）；**没有** push 路径的 `FEISHU_OPERATOR_OPEN_ID` 自审批检查（`feishu.py:806-895` 无此比较），`MergeRecord` 也不存 PR 作者/发起人（`merge_store.py:35-72`）。GitHub 评论通道另有一套五规则身份模型（白名单 `GITHUB_APPROVER_LOGINS`、非 PR 作者、正文精确 `APPROVE <bundle_hash>`、hash 绑定；`apps/code_review_pipeline/merge_comment_approval.py:1-35,100-160`），那是另一条轮询通道，不共用 Web 入口。
- 远端写性质：`approve` 会调用 GitHub `merge_pr`，不可回滚；`reject` 不调 GitHub。`MergeExecutor` 无 `reason` 参数，transfer 的 `_UPDATABLE` 白名单也无 reason 字段（`merge_store.py:240-246`）；`failure_reason` 只在 `FAIL` 时由 executor 写。`record_human_decision` 无 `reason` 参数（`task_audit.py:107-145`）。见阻塞 B3。

**B3. Web 路由落点与身份/配置约束**

- **路径参数陷阱**：`hitl_id`/`task_key` 形如 `owner/repo#123@sha`，含 `/`、`#`、`@`（`merge_store.py:76-78`），不适合直接做 FastAPI 路径参数（`#` 不进 HTTP 路径，`/` 需编码且易被框架/代理解码）。建议与 abandon 同构按 `run_id` 路由：`POST /dashboard/api/product/runs/{run_id}/merge-decision`，服务端从 `DeliveryRunStore` 读 run 快照的 `merge` 字段得 `(repo, pr_number, head_sha)`，请求体再带 `head_sha` 做二次确认绑定。
- 鉴权：与 P1 abandon 同一模式——`/dashboard` Basic（`app/middleware/auth.py:35,116`）+ 请求头 `X-HITL-Approver-Token` 等于 `settings.hitl_web_approver_token`（`app/config.py:124-127`）；令牌未配置 503 `web_approver_not_configured`；缺失/不匹配 403；`GATEWAY_ALLOW_INSECURE` 不绕过（P1 先例 `app/routes/product_surface.py:214-227`、`app/routes/chat.py:151-169`）。操作者身份 = `HITL_WEB_APPROVER_LABEL`（`config.py:125-127`），Basic 用户名不作身份。
- 共享存储/共享库前提：`merge_store` 在 `app/deps.py:60` 由 `build_merge_store()` 按 DSN 构造（`merge_store.py:498-520`），无 DSN 时是**进程内存**（只在本进程可见，与 worker/其他进程不共享）。Web 进程若拿到内存实现，必须 fail-closed 503 `merge_store_unavailable`（与 P1 `_build_abandon_merge_store` 同精神，`app/routes/product_surface.py:148-154`）。`build_github_client()` 在无 `GITHUB_TOKEN` 且非 fixture 时抛 `RuntimeError`（`apps/code_review_pipeline/routing/github_provider.py:38-55`、`github_client.py:749-755`），路线层必须在调用 `execute` **之前**预检，否则 `MergeExecutor` 的 `get_pr` 异常路径会把记录不可逆地推进到 `FAIL`（`merge_executor.py:112-123`）。
- 审计：Web 合并路由可直接调用 `record_human_decision(..., operator=settings.hitl_web_approver_label, decision=action, channel="web", identity_verified=<按 Q2>, run_id=run.run_id, trace_id=run.trace_id, bundle_hash=merge.bundle_hash)`；`task_audit.py:107-145` 已支持这些可选参数，无需改任务审计模块。`duration_ms` 建议取 merge 记录中最近一次进入 `awaiting_approval` 的 transition 的 `at` 到当前时间（与 P1「请求→决定」一致），无该 transition 时 0.0。
- **Web 合并路由不依赖/不消费 HITL 记录**：合并身份与并发由 `MergeStore` 状态机与乐观锁把关；飞书卡片对应的 HITL 可继续存在，若之后有人在飞书点，`pop_hitl` 后 `execute` 命中 `InvalidMergeTransition` → 409 stale、不写审计（`feishu.py:835-841`）。不调用 `pop_hitl` 可避免把「卡片是否还在」耦合进合并写路径（也适用于无卡片的记录）。

### 2.4 C. 前端与证据现状

- 审批中心 pending 列表由 `build_approval_queue` 生成（`app/services/product_surface.py:263-305`）：只含 `run_id/repo/state/state_label/approval_type/bundle_hash/pr_url/updated_at/gate`；`_push_sidecars`（`:167-179`）已按 `run_id` 索引侧车，但只把 `expires_at` 用于过期门禁（`:234-264`），**没有把 `hitl_id`/侧车存在性暴露到 item**，也没有把 run 快照的 `merge` 字段暴露到 pending item。P2 需要扩展只读聚合（仍只读本地文件，不读 Redis/Postgres）。
- `_pending_row`（`app/rendering/product_html.py:698-722`）：当前 `liveness == live` 一律显示「审批在终端/飞书进行，Web 不可代批」（`:702-703`）；`abandonable` 时显示 abandon 按钮（`:704-708`）。P2 需把该文案改为按类型分流：live 且带侧车的推送审批可 Web 批准/拒绝；合并审批按 merge 状态可操作，不以 liveness 为门槛。
- P1 写交互模式（`app/static/dashboard.js:1014-1097`）：`initAbandon` 打开 `<dialog>`、确认框、`reason` 必填校验、`token` 只在内存变量、`finally` 清空、`fetch` 带 `X-HITL-Approver-Token` 头、403/503/409/502 可读提示、成功后 toast + reload；HTML 对话框在 `product_html.py:662-676`。P2 复用该模式，不重构既有分发器。
- 既有静态测试钉子：`tests/unit/test_dashboard_product_surface.py:275-277` 断言 `dashboard.js` 中 `window.setInterval(` 出现次数 `== 1`（P2 不要新增 setInterval 轮询）；`tests/unit/test_dashboard_static_js.py` 逐字钉住若干 JS/CSS 字符串（`dashboard.js`/`dashboard.css` 改动只能追加，不得破坏既有字面量）；`tests/unit/test_dashboard_product_surface.py:583-649` 钉住 `_ABANDON_PATH` 与「其他既有路径仍 405」。
- 证据卡：`scripts/verify_approval_center.py` 一条命令产出 `report.json/report.md/summary.txt`（`:1-16`），fixture 段用临时目录 + `TestClient`，live 段只读真实目录（`:96-318`）。P2 建议**新增** `scripts/verify_approval_execution.py` 而不是改 P1 脚本，保留 P1 证据可复跑且不改变其判据；live 段必须**零写**（不写 run/log/Redis，不调 GitHub，不执行 merge/decision）。

### 2.5 身份、鉴权与配置边界

- 全仓无多租户/RBAC、无 per-user Web 身份（P1 §2.5 已核实；`app/middleware/auth.py:35` 仅 Basic 单账号 `admin`）。Web 写端点的「审批人」只有两个来源：`HITL_WEB_APPROVER_TOKEN`（请求头，证明持有部署级令牌）+ `HITL_WEB_APPROVER_LABEL`（配置字符串，进审计）。
- 现有与审批相关的配置字段（`app/config.py`）：`hitl_approver_ids`（`:114-118`，飞书 open_id 白名单）、`hitl_web_approver_token/label`（`:124-127`）、`feishu_push_approval_timeout_s`（`:371-375`）、`feishu_operator_open_id`（`:378-380`）、`github_approver_logins`（`:422-426`，GitHub 评论合并审批白名单）、`gateway_allow_insecure`（`:433`）、`delivery_run_record_dir`（`:313-316`）。
- `tests/unit/test_config_consistency.py:97-140` 守卫单一 env 读取点：新增配置必须在 `app/config.py` 读取；而 `app/config.py` 与 `.env.template` 在 P1 §4.6 禁面内。因此 P2 若不获准扩 Allowed paths，**不能新增 `HITL_WEB_APPROVER_LOGIN` 之类配置**，只能用现有 `hitl_web_approver_label` / `github_approver_logins` / `feishu_operator_open_id` 或如实标注无法校验（见 §10 Q2 与阻塞 B2）。
- 自审批可比性事实：
  - 推送 pending 的 HITL `delivery_payload` 有 `operator_login`（CLI 的 GitHub 认证登录名，`feishu_approval.py:263,278-288`），在 `HitlRequest.delivery_payload` 中（`engine.py:27-50`）；Web 路由可在 `get_hitl` 窥视时读取。
  - 合并记录/run 快照没有发起人或 PR 作者字段（`merge_store.py:35-72`、`delivery/models.py:21-62`）；PR 作者只能额外调用 GitHub `get_pr` 的 `user.login` 获得（需额外外部读；`MergeExecutor` 内部也会 `get_pr`，`merge_executor.py:112-123`）。
  - 因此「approver ≠ 运行发起人」在 Web 通道**无法仅凭本地数据做平台级证明**；可用 `GITHUB_APPROVER_LOGINS` + 指向 GitHub login 的 `HITL_WEB_APPROVER_LABEL` 做可失败即拒绝的比对，或如实标注 `identity_verified=false`/无法判定。取舍交 owner（§10 Q2）。

### 2.6 基线、实测与数据边界

**基线与测试规模（实测命令）**

```powershell
git rev-parse origin/main          # 526b2e475801be675b8b24e477fa4192eecc9fbb
git rev-parse HEAD                 # 22d95d15e455a54274e1c85055a2d9478bd870c8（worktree，origin/main 祖先）
git status --short                 # 空（写入本草案前）
# origin/main 526b2e4 的测试规模：在临时目录 git archive origin/main 后用本 worktree .venv 实测
#   tests/unit: 205 files / 2899 collected
# worktree 22d95d1 实测：
#   tests/unit: 204 files / 2872 collected；tests/ 全量: 214 files / 2926 collected
```

- P1 契约记录的历史读数（2026-12-09，2809 unit / 2863 all）不用于 P2 判据；P2 以 `526b2e4` 实测 **unit 2899** 为基线。P2 新增测试后全量单测数只会增加，AC 不写死未来总数，只要求零失败且新增定向文件全过。

**live 只读复测（2026-12-15，部署目录，不写任何文件）**

- `D:/HermesData/moa-gateway/data/delivery-runs`：242 个 `*.json`，0 不可解析；状态 `abandoned 76 / needs_human 50 / budget_exhausted 45 / rejected 38 / failed 22 / merged 11`；`ready_for_push_approval = 0`、`awaiting_merge_approval = 0`（无在途/挂起）；最新 `updated_at` `2026-11-28T16:36:29Z`。
- `data/delivery-runs/.push-approvals`：**0 个侧车**（目录为空）。
- `D:/HermesData/moa-gateway/logs`：41 个 `audit-*.jsonl`、3126 行；最新事件 `2026-11-27T19:34:22Z`。
- 与 P1 live 文档（`docs/acceptance/w-p1-approval-center-live.md`）一致：数据陈旧、无 pending。**P2 的 live 证据只能证明「当前无待审批、证据卡 live 段只读成功」；所有写路径 AC 只能在 fixture（临时目录 + 假存储）里验证，不得为了演示在真实目录制造 pending 或执行写操作。**

### 2.7 实现阻塞（不扩 Allowed paths 时的降级口径，待 Cc/owner 裁决）

> 以下阻塞均不自行扩 §4 的 Allowed paths；Implementer 遇到时按冻结决定或降级口径实现，并在验收报告显式登记。

- **B1（推送通道审计诚实性）**：`apps/code_review_pipeline/delivery/feishu_approval.py:419-431` 的 `FeishuPushApprovalPort.request` 硬编码 `ChangeApproval(channel="feishu", identity_verified=True, operator_login=operator_login)`，不读取 decision 的 `channel`/`identity_verified`。Web 写入 `channel:"web"` 后，CLI 消费并推进的 `delivery_lifecycle` `approved` 审计仍会写 `channel="feishu"`、`identity_verified=true`；`flow.py:421-432` 只是把 `ChangeApproval` 字段照写。两条出路：
  - **B1-a（默认，不改领域层）**：接受该限制；Web 通道的 `channel="web"` 只体现在 decision payload 与 Web 路由的 `log_request` 审计行（guard_action 带 `web`）；页面/证据卡/已知限制必须如实写明「交付生命周期审计的 channel 仍为 feishu 是领域层硬编码，非本次漏写」，AC 不声称已修复。
  - **B1-b（推荐，需 Cc 书面扩 Allowed paths）**：允许对 `feishu_approval.py` 做最小改动：从 `decision` 取 `channel`/`identity_verified`/`operator_login`（缺省保持现状兼容旧飞书 decision），并同步改 `tests/unit/test_feishu_push_approval.py` 中相应断言（只允许新增/放宽到读取字段，不得删除既有行为断言）。此改动属于领域层，须另行冻结。
- **B2（Web 身份与自审批）**：无 per-user Web 身份、无法从本地数据证明 Web approver 不是运行发起人；新配置字段需要改 `app/config.py`（禁面）。可行方案只有：复用 `GITHUB_APPROVER_LOGINS` + `HITL_WEB_APPROVER_LABEL`（要求 label 是 GitHub login）对推送 `operator_login` / 合并 PR 作者（需额外 `get_pr`）比对，或接受「无法判定」如实标注。需 owner 在 Q2 选择；若要求新增配置/独立审批人身份，则成为需扩 Allowed paths 的阻塞。
- **B3（合并 reason 的持久化）**：`MergeExecutor.execute(task_id, action, approver)` 无 `reason` 参数（`merge_executor.py:75-77`），`MergeStore.transition` 的可更新列白名单无 reason（`merge_store.py:240-246`），`task_audit.record_human_decision` 无 reason 参数（`task_audit.py:107-145`）。`reason` 必填只能由 Web 路由校验并回显/记入路由日志，无法进入 `human_decision` 哈希链审计或 merge.transitions，除非：
  - **B3-a（默认）**：API 强制 `reason` 1..500 并把 reason 写入路由层 `log_request` 审计（`guard_action`/`output_preview`，不含 token），`human_decision` 行保持现有字段；AC 如实说明 reason 不在 `human_decision` 行。
  - **B3-b（推荐，需扩 Allowed paths）**：允许对 `apps/code_review_pipeline/task_audit.py` 的 `record_human_decision` 追加可选 `reason: str = ""`、`route: str = ""` 参数并写入 extra（纯增量、向后兼容），不触碰 `merge_*` 与 `delivery/**`。
- **B4（合并存储/客户端前提，不是代码阻塞但影响可用性）**：若无 `VECTOR_DB_DSN/CODE_REVIEW_DATABASE_URL/...`（`build_merge_store` 走内存，`merge_store.py:498-520`）或部署未配置 `GITHUB_TOKEN`（`github_client.py:749-755`），Web 合并端点必须 503 fail-closed；live 环境当前是否配置这两项**未找到，需 owner 确认**。这与「合并批准只在具备生产存储与 token 的部署可用」应写进验收边界。
- **B5（P1 契约冲突需修订）**：P1 §5 AC10 与 §7 第 10 条写「例外清单只允许新增 abandon 这一个 POST」；P2 新增两个 POST 是 P1 §10 Q1/Q5 预留的边界，P2 冻结时需在 §11 记录对 P1 该条目的继承性替代（P2 范围内 POST 白名单精确为 abandon + push-decision + merge-decision 三个，其余 `/dashboard/api/product/*` 的 POST 仍 405）。不改 P1 冻结文件本身。

---

## 3. 产品设计

### 3.1 用户故事

1. **审批人/维护者**：打开审批中心，看到一条正在等推送审批且有活进程心跳的 pending 运行时，能在行内点「批准推送 / 拒绝」，填原因与审批令牌后提交；页面明确告诉用户「决定已写入，CLI 将在数秒内消费；页面刷新可看到结果」，不谎称已推送。
2. **审批人/维护者**：看到一条 `awaiting_merge_approval` 的运行，能查看 PR/head_sha/CI 状态，在强确认（展示 head_sha 与 CI、输入原因、二次确认）后触发合并批准或拒绝；若状态已失效（CI 变红/别人先点/已合并/已取代），得到 409 与只读当前状态，不产生远端写与审计。
3. **复核者**：能一条命令在 fixture 中验证两条 Web 写通道的鉴权、幂等/并发、bundle/head_sha 绑定、审计与 fail-closed 映射；live 段只读真实目录，证明当前没有 pending 且未产生任何写。
4. **安全审阅者**：清楚知道 Web 审批人身份是部署级令牌 + 配置 label，自审批在 Web 通道的判定边界，以及交付审计 `channel` 硬编码的已知限制。

### 3.2 页面落点与信息层级

**落点不变：扩展 `/dashboard/product/approvals` 与 `/dashboard/product/runs/{run_id}` 的既有只读展示，不新增导航项、不新建页面、不实现 `design-preview/` 三视图。**

**待审批列表（`pending`）改动**

- `build_approval_queue` 只读扩展（数据全部来自现有本地文件）：
  - 推送 item 增加（来自已读取的侧车）：`push_hitl_id`（侧车 `hitl_id`，缺失为空）、`expires_at`（epoch 或 ISO，缺失为空）、`has_push_sidecar`（布尔）。
  - 合并 item 增加（来自 run 快照 `merge` 字段，`delivery/models.py:276-295`）：`merge = {pr_number, head_sha, state, ci_state, ci_failing, bundle_hash, approver, merged_sha, failure_reason}`（缺失为 `null`）；`merge_task_key` 可由服务端拼 `repo#pr@sha`，**不放进 HTML 属性作为 URL 路径**。
- 操作列（`_pending_row` 重构为按类型/状态返回安全 HTML 按钮）：
  - **推送审批**（`approval_type == "push"`）：
    - `liveness == live` 且 `has_push_sidecar` 且未过期（`expires_at > now`）：显示 `批准推送`（`data-push-approve`）与 `拒绝`（`data-push-reject`）按钮；同时保留「关闭并放弃」按钮？P1 规定 live 不可放弃；本契约保持 **live 不可 abandon**（`_ABANDONABLE_STATES` 且 liveness 非 live 才显示 abandon），只在 live 且有侧车时提供 Web 决策；若 live 无侧车（旧 sender 无 message id / 非飞书通道）继续显示「审批在终端/飞书进行，Web 不可代批」。
    - `liveness != live` 或侧车过期：不提供批准/拒绝；`abandonable` 时显示「关闭并放弃」（沿用 P1），并标注「无活进程心跳/已过期，Web 不能代批推送」。
  - **合并审批**（`approval_type == "merge"`）：
    - 当 `merge` 快照存在且 `merge.state == "awaiting_approval"`：显示 `批准合并`（`data-merge-approve`）与 `拒绝`（`data-merge-reject`）按钮；不受 run liveness 约束（见 §2.3 B1）。
    - `merge.state` 非 `awaiting_approval` 或 `merge` 缺失：不显示合并写按钮，显示只读原因（如 `已合并/已拒绝/已失败/已被取代/合并记录未同步`）；`abandonable` 时保留 abandon 按钮（P1 规则不变）。
  - 其他不可操作态：沿用「该状态不可放弃」等只读提示。
- 列表头/文案更新：删除「live 表示审批在终端/飞书进行，Web 不可代批」（`product_html.py:595`）与口径面板「Web 只提供 abandon 一种写动作」（`:647`），改为准确说明：Web 支持三类写动作（abandon / 推送决定 / 合并决定）、各自前提与边界（推送需活进程+侧车+共享 Redis；合并需共享 MergeStore+GitHub token，远端写不可回滚；身份边界与审计 channel 限制）。

**确认对话框（两套，复用同一交互骨架与样式）**

1. 推送决定对话框：
   - 标题显示 Run ID / Repo / Bundle hash（截断显示实际值）/ 审批类型 / 侧车过期时间；
   - `批准推送` 或 `拒绝` 二选一（由点击按钮预置，对话框内显式展示当前选择与不可逆/远端效果说明：批准后 CLI 将在消费决定后执行 `push`，拒绝后运行落 `REJECTED`）；
   - 原因 `textarea` 必填（trim 后 1..500 字，前端校验 + 服务端 400）；
   - 审批令牌 `input type="password" autocomplete="off"`，只存内存变量，`finally` 清空，不写 `localStorage/sessionStorage`、不打日志、不回显；
   - 提交 `POST /dashboard/api/product/runs/{run_id}/push-decision`，body `{hitl_id, decision, reason}`，成功 toast「决定已写入，等待 CLI 消费」并刷新；409/410/503/403/400 显示可读原因。
2. 合并决定对话框（更强确认，见 Q4）：
   - 显示 Run ID / Repo / PR 链接 / **完整 head_sha** / bundle_hash / CI 状态（`ci_state` 与失败 check 名）/ 当前 merge state；
   - 明确红色提示「批准将立即调用 GitHub 合并该 PR，远端写不可回滚，且仅对上述 head_sha 生效」；
   - 原因必填 1..500；
   - 若 Q4 选强确认：要求用户勾选「我确认对 head_sha ... 执行合并」或输入完整 head_sha 后解锁提交；
   - 提交 `POST /dashboard/api/product/runs/{run_id}/merge-decision`，body `{decision, reason, head_sha}`，成功/失败按 §3.5 映射提示；成功后刷新详情页/列表（合并结果同步到 run 快照后可见）。
   - 令牌字段与内存规则同推送对话框（可复用组件逻辑，但两块 DOM 互不依赖）。

**页面四态**：沿用 P1 `ok/no_data/uncollected/partial/error`；P2 不新增 loading 假态；错误区块仍独立（`approval_error_page`）；`null` 显示 `—`；无 CDN/前端框架。

### 3.3 最小 API 与写路径语义

**读端点**：P1 全部 GET 保持路径与语义；仅 `GET /dashboard/api/product/approvals` 的 item 追加字段（见 §3.2）且在响应 schema 中注明可选/新增；`ops/summary`、`ops/approvals` 不改口径不变；读端点仍不读 Redis/Postgres、不调 GitHub/飞书。

**新增写端点 1（推送决定）**

`POST /dashboard/api/product/runs/{run_id}/push-decision`

- 请求头：`X-HITL-Approver-Token: <token>`（必需）。
- 请求体（JSON object）：
  ```json
  {"hitl_id": "<sidecar hitl_id>", "decision": "approve|reject", "reason": "<1..500 字>"}
  ```
  `reason` trim 后必填 1..500；`decision` 仅 `approve|reject`；`hitl_id` 必须匹配安全字符集且与 `<run_dir>/.push-approvals/<hitl_id>.json` 文件名一致。
- **处理顺序（必须在实现与测试中固定）**：
  1. 令牌闸（在解析请求体、读 run、读侧车、读 HITL 之前）：未配置令牌 503 `web_approver_not_configured`；缺失/错误 403 `unauthorized`。`GATEWAY_ALLOW_INSECURE` 不参与。
  2. 解析/校验请求体与 `reason`，失败 400 `invalid_request`，不触碰任何存储。
  3. 读 run 快照（`DeliveryRunStore(settings.delivery_run_record_dir).load(run_id)`）：不存在 404 `not_found`；非法/损坏 400/409（沿用 P1 对 `ValueError` 的处理）。
  4. 读侧车（只读，不写侧车）：按 `hitl_id` 找侧车文件；不存在或 `run_id` 不匹配 → 409 `stale_pending`；`state != "pending"` → 409 `stale_pending`；`now >= expires_at` → **410 `expired`**（不认领、不写 decision、不写审计）。
  5. 检查 `shared_storage_available(engine.session_store)`：不可用（Redis 降级/内存/未连接）→ 503 `storage_unavailable`，不认领、不写 decision、不写审计。
  6. `get_hitl(sidecar.hitl_id)` 窥视（不消耗）：不存在 → 409 `hitl_unavailable`（记录已认领/Redis 过期/重启，不写 decision）；`hitl.hitl_kind != "push_approval"` 或 `delivery_payload` 缺 `run_id/bundle_hash` → 409 `stale_pending`。
  7. 先检查是否已有决定：`read_decision(session_store, hitl_id)` 非空 → **409 `already_decided`**，body 带只读回显 `existing: {decision, approver, channel, gate}`（不返回 `reason` 以外的敏感内容；不覆盖、不写审计）。
  8. **bundle 绑定预检**：当前 run `bundle.bundle_hash`（`run.bundle` 缺失视为空）与 `hitl.delivery_payload["bundle_hash"]` 比较；不一致或 run 缺失 → 需要认领后写 reject（镜像飞书 `feishu.py:350-366`）：继续到步骤 10 以 `policy_reject_reason="bundle_mismatch"` 处理（响应 409 `bundle_mismatch`，见响应表）。
  9. **身份/自审批闸（按 §10 Q2 冻结口径）**：在 `pop_hitl` 之前完成所有只读判定；具体选项见 Q2。默认推荐 Q2-B：`HITL_WEB_APPROVER_LABEL`（大小写不敏感）必须在 `settings.github_approver_logins` 白名单内，且不等于 `hitl.delivery_payload.get("operator_login", "")`；不满足分别返回 403 `approver_not_allowlisted` / 409 `self_approval`，**不认领、不写 decision、不写审计**（保留其他通道可处理）。若 Q2 取其他选项，以冻结版替换此步。
  10. `pop_hitl(hitl_id)` 原子认领：返回 `None` → 再读 `read_decision`：存在则 409 `already_decided`（回显）；不存在则 409 `already_claimed`（并发方已认领、决定尚未写入）；不写审计。拿到 `hitl` 后再次确认 8/9 的字段来自同一对象（防窥视后变化；HITL 不可变，仅作防御）。
  11. 计算 decision payload（与飞书同形状，`feishu.py:295-304`；channel 改 `web`）：
      ```json
      {
        "decision": "approve|reject",
        "approver": "<settings.hitl_web_approver_label>",
        "channel": "web",
        "identity_verified": false,
        "gate": "web_token_github_allowlist",
        "bundle_hash": "<hitl.delivery_payload.bundle_hash>",
        "reason": "<用户 reason 或 bundle_mismatch>"
      }
      ```
      `identity_verified` 的取值按 Q2 冻结（推荐 `false`：令牌证明角色持有者，不证明自然人身份；若 Q2 决定把令牌视为已验证身份再改 `true` 并写明依据）。`gate` 精确值随 Q2 选项冻结（例如 Q2-A `web_token`、Q2-B `web_token_github_allowlist`、Q2-C `web_token_unverified_operator`）。bundle_mismatch 路径固定写 `decision="reject", reason="bundle_mismatch", gate=<基础 web gate>`，且 `approver` 仍为 label。
  12. `write_decision(engine.session_store, hitl_id, payload, ttl_s=max(60, int(settings.feishu_push_approval_timeout_s) + 60))`：
      - 返回 `True`：写审计（步骤 13），响应 200；若步骤 8 是 bundle_mismatch，响应 409 `bundle_mismatch`（decision 已写 reject）。
      - 返回 `False`：HITL 已被认领但共享存储写入失败 → 返回 503 `decision_write_failed`（body 注明 `claimed:true, written:false`；不写成功审计，写一条失败审计 `guard_action="push_approval_write_failed"` 若可写），如实说明需重新发起/超时。
  13. 审计（镜像飞书 `feishu.py:319-337`，但 guard_action 标 `web`）：
      - 成功 approve：`guard_action="push_approval_web_approve"`；用户 reject：`guard_action="push_approval_web_reject"`；bundle_mismatch reject：`guard_action="push_approval_web_bundle_mismatch"`；写失败：`"push_approval_write_failed"`。
      - `log_request(request, 200 或对应错误码, 0.0, session_id=hitl.session_id, agent_name=hitl.agent_name, intent=hitl.intent, guard_action=..., input_text="", output_text=json.dumps(hitl.delivery_payload)[:2000], hitl_decision=payload["decision"] if written else "error", hitl_duration_ms=<(now - hitl.created_at)*1000 or 0>, hitl_kind=hitl.hitl_kind, hitl_operator=settings.hitl_web_approver_label)`。绝不把令牌或 `reason` 以外未授权内容写日志；不调用 `record_human_decision`（与飞书推送路径一致）。
- **响应表（推送决定）**：

| HTTP | error | 条件 | decision 写入 | 认领/消耗 | 审计 |
| --- | --- | --- | --- | --- | --- |
| 200 | — | 正常 approve/reject | 是（请求的 decision） | 是 | 是（web guard_action） |
| 401 | unauthorized | 无 Basic / 凭据错（中间件） | 否 | 否 | 否 |
| 403 | unauthorized | 审批令牌缺失或错误 | 否 | 否 | 否 |
| 403 | approver_not_allowlisted | 按 Q2 label 不在白名单 | 否 | 否 | 否 |
| 400 | invalid_request | 非 JSON/字段非法/reason 非法 | 否 | 否 | 否 |
| 404 | not_found | run 不存在 | 否 | 否 | 否 |
| 409 | already_decided | decision key 已存在 | 否（不覆盖） | 否（若已消耗） | 否（不重复） |
| 409 | already_claimed | pop 失败且 decision 尚无 | 否 | 由并发方持有 | 否 |
| 409 | stale_pending | 侧车缺失/不匹配/非 pending | 否 | 否 | 否 |
| 409 | hitl_unavailable | 侧车在但 HITL 不存在 | 否 | 否 | 否 |
| 409 | bundle_mismatch | run 缺失或 bundle hash 不一致 | 是（reject, reason=bundle_mismatch） | 是 | 是（web bundle_mismatch） |
| 409 | self_approval / operator_unverified | 按 Q2 判定 approver == operator / operator_login 缺失 | 否（推荐；不消耗） | 否 | 否 |
| 410 | expired | now >= sidecar.expires_at | 否 | 否 | 否 |
| 503 | web_approver_not_configured | `hitl_web_approver_token` 为空 | 否 | 否 | 否 |
| 503 | storage_unavailable | 共享存储不可用 | 否 | 否 | 否 |
| 503 | decision_write_failed | 已认领后 write_decision 返回 False | 否 | 是 | 写失败审计 |

**口径：令牌未配置固定 503 `web_approver_not_configured`；缺失/错误 403 `unauthorized`。**

**新增写端点 2（合并决定）**

`POST /dashboard/api/product/runs/{run_id}/merge-decision`

- 请求体：`{"decision": "approve|reject", "reason": "<1..500 字>", "head_sha": "<run.merge.head_sha>"}`。
- 处理顺序：
  1. 令牌闸（同点 1，503/403，前置于一切读取）。
  2. 解析/校验 body：`decision` 枚举、`reason` 1..500、`head_sha` 非空字符串；失败 400，无副作用。
  3. 读 run 快照（不存在 404；损坏 400）。
  4. 取 `run.merge`：缺失 → 409 `stale`（`state:"missing"`）；`merge.state != "awaiting_approval"` → 409 `stale` 回显 `state`（不调用 executor，不写审计）；请求 `head_sha != merge.head_sha` → 409 `stale_head_sha`（回显当前 head_sha；不调用 executor）。
  5. 解析合并身份 `(merge.repo, merge.pr_number, merge.head_sha)`，`task_key = f"{repo}#{pr}@{head_sha}"`。
  6. 取共享 MergeStore：从 `app.deps.merge_store`（或可注入运行时）取；若为进程内存 `MergeStore` 而非 `PostgresMergeStore`（测试注入除外）→ 503 `merge_store_unavailable`，不调用 executor。读取记录 `store.get(identity)`：`None` → 409 `stale`（`state:"missing"`）；`record.state != "awaiting_approval"` → 409 `stale` 回显 `state`；`record.head_sha != request.head_sha` → 409 `stale_head_sha`。此步骤是预检，真正并发裁决仍由 `MergeStore.transition` 的乐观锁/状态机负责。
  7. GitHub client 预检：构造 `build_github_client()`；抛异常（无 token/配置缺失）→ 503 `github_not_configured`，**在调用 executor 之前返回**，避免 `execute` 内 `get_pr` 异常把记录推进 `FAIL`（`merge_executor.py:112-123`）。
  8. 执行：`MergeExecutor(store, github, run_store=DeliveryRunStore(settings.delivery_run_record_dir), audit=WalDeliveryAudit()).execute(task_key, decision, settings.hitl_web_approver_label)`。
  9. 捕获：
     - `InvalidMergeTransition` / `MergeNotFound` → 409 `{ok:false, error:"stale", state:<exception.state 或当前记录 state 或 "missing">, message}`；**不写审计**；可读回当前记录只读摘要（state/approver/merged_sha/failure_reason）但不做任何迁移；不通知/不改飞书卡片（不在 P2 范围）。
     - 其他异常 → 502 `{ok:false, error:"merge_execution_failed", message, state:<readback>}`（对齐飞书 500 语义，Web 以 502 表示上游失败；不写审计；如实回读当前 merge state；若 executor 在 `APPROVE` 后崩在中间，记录保持 `MERGING`，不得自动重试）。
  10. 读回权威记录 `authoritative = store.get(identity)`（可能为 updated），构造响应并写审计：
      - `record_human_decision(task_id=task_key, repo=merge.repo, operator=label, decision=decision, duration_ms=<awaiting_approval transition at → now, 无则 0.0>, run_id=run.run_id, trace_id=run.trace_id, bundle_hash=record_bundle_hash, identity_verified=<按 Q2，推荐 false>, channel="web")`；`reason` 按 §2.7 B3 冻结处理（默认另写路由级 `log_request` 审计，body/output 截断、不含 token）。
      - 审计失败：已执行远端操作的，不回滚、不重试；返回 502 `{ok:false, error:"audit_failed", state_changed:true, outcome:{...}, warning:"..."}`（若 owner 选择与飞书一致的 200+warning，需在 Q4 改写；默认按 P1 审计失败不假装成功的姿势）。
  11. 结果映射（`outcome` = executor 返回的 `MergeOutcome`；`authoritative.state` 为最终状态）：
      - `outcome.merged == True`（status `merged`）→ **200** `{ok:true, decision:"approve", status:"merged", sha: outcome.sha, merge_state:"merged", run_state:<sync 后或快照回读>}`。
      - `decision == "reject"`（status `rejected`）→ **200** `{ok:true, decision:"reject", status:"rejected", message: outcome.message, merge_state:"rejected"}`。
      - approve 但 `outcome.status in {"not_mergeable","sha_mismatch","forbidden","refused"}`（记录已转 `FAIL`，人已批准但合并未完成）→ **409** `{ok:false, error:"merge_failed", status:<outcome.status>, message: outcome.message, merge_state:"failed"}`。
      - approve 但 `outcome.status == "error"`（`get_pr` 失败，记录已 `FAIL`）→ **502** `{ok:false, error:"github_error", status:"error", message: outcome.message, merge_state:"failed"}`。
      - 所有非 stale 的已执行结果（200/409/502 中的 executed 路径）都写一条 `human_decision` 审计（若 B3-b 允许则含 reason；若审计本身失败走 10 的 502 audit_failed）；只有 stale/预检失败/异常未执行路径不写审计。
      - 注：`MergeExecutor._sync` 回写 run 快照失败只记日志（`merge_executor.py:59-73`），响应中的 `merge_state` 以 `MergeStore` 读回为准，不假装 run 快照已同步；页面刷新后可能短暂看到旧快照，口径说明需标注。

**幂等/并发汇总**

- 推送：双写保护靠 `pop_hitl` 原子认领（GETDEL/Lua，`engine.py:195-221`），不依赖非 CAS 的 `storage.set`；重复/并发请求恰好一个写入 decision，其余 409；已存在 decision 不覆盖。
- 合并：并发保护靠 `MergeStore.transition`（PG 条件 UPDATE 乐观锁 / 内存单事件循环），重复请求/飞书先点是 409 stale，不会二次 `merge_pr` 或重复 `human_decision` 审计（stale 在审计之前返回）。
- 失败不消耗：推送端所有令牌/参数/过期/存储不可用/未知 hitl/已决定/身份拒绝都发生在 `pop_hitl` 之前；bundle_mismatch 是刻意的策略性 reject（会消耗并写 reject，镜像飞书），证据卡/测试必须显式断言这一特例。
- 过期：推送以侧车 `expires_at` 为准（`now >= expires_at` → 410）；合并无过期字段，按 merge 状态机（`awaiting_approval` 可操作）。

### 3.4 自审批与身份口径（按 Q2 冻结；推荐默认 Q2-B）

- `HITL_WEB_APPROVER_TOKEN` 只证明持有部署级审批令牌；`HITL_WEB_APPROVER_LABEL` 是审计标签，不是密码学身份。两者都不作为「具体自然人」证明。
- 推荐默认 Q2-B（复用现有配置、不改 `config.py`）：
  - 推送：`label.lower() ∈ {l.lower() for l in settings.github_approver_logins}`；且 `label.lower() != hitl.delivery_payload.get("operator_login","").lower()`；`operator_login` 缺失/空 → 409 `operator_unverified`（不认领、不写 decision）；label 不在白名单 → 403 `approver_not_allowlisted`；相等 → 409 `self_approval`。decision `identity_verified=false`，`gate="web_token_github_allowlist"`。若 `operator_login` 永远不会为空（`feishu_approval.py:263` 在发 pending 前取得，失败则不会产生 pending），该 fail-closed 对旧/异常记录生效。
  - 合并：`label.lower()` 必须在 `github_approver_logins` 且额外在预检时通过 `github.get_pr` 读取 PR 作者 `user.login`，与 label 比较；相等 → 409 `self_approval`；读不到 PR 作者 → 409 `operator_unverified`，均不调用 executor、不写审计（注意这会多一次 GitHub 读；若 owner 不接受额外读，可用 Q2-A 的「不校验+如实标注」替代）。decision/audit `identity_verified=false`，`gate="web_token_github_allowlist"`。
- 若 Q2-A（轻量）：不做自审批比较，`gate="web_token"`，`identity_verified=false`；页面与证据卡明确「Web 通道无法判定 approver ≠ 运行发起人」；仅适用于单部署单审批人的受控环境。
- 若 Q2-C（维持飞书式三态，新增独立配置如 `HITL_WEB_APPROVER_LOGIN`）：需扩 Allowed paths 到 `app/config.py`（+ `.env.template` 说明），作为 B2 阻塞由 Cc/owner 决定；未批准前不得实现。

### 3.5 审计字段与已知限制（如实记录）

- 推送 Web 决定写两类痕迹：
  1. **decision payload**（Redis）：`channel:"web"`、`approver:<label>`、`identity_verified:<按 Q2>`、`gate`、`bundle_hash`、`reason`。
  2. **Web 路由请求审计**（`log_request` → 哈希链）：`guard_action=push_approval_web_*`、`hitl_operator=<label>`、`hitl_decision`、`hitl_duration_ms`、`hitl_kind=push_approval`、`intent=push_approval`、`agent_name=delivery_push_gate`。
  3. **CLI 消费后**：`DeliveryFlow` 写 `delivery_lifecycle` `approved`/`approval_rejected`；在 B1-a（不改 `feishu_approval.py`）下其 `channel` 仍为 `feishu`、`identity_verified` 仍为 `true`、`operator_login` 仍为发起者登录名；**验收报告必须把此点列为已知限制，不得声称交付审计已区分 Web**。若 Cc 批准 B1-b 并改了 `feishu_approval.py`，则按 decision 字段透传并把 AC 相应改严。
- 合并 Web 决定写：
  1. `human_decision` 审计行（`task_audit.record_human_decision`）：`task_id=task_key`、`operator=<label>`、`decision=approve|reject`、`hitl_duration_ms`、`channel="web"`、`identity_verified=<按 Q2>`、`run_id/trace_id/bundle_hash`；若 B3-b 批准则加 `reason`/`route`。
  2. `MergeExecutor` 通过 `_sync` 可能写 `merge_sync` 生命周期审计（`run_store.py:222-253`，仅当 run 状态变化）。
  3. 默认 B3-a 下 `reason` 不进入 `human_decision` 行，只在路由级 `log_request` 审计与响应中回显；证据卡必须显式测试该限制并写入报告。
- 绝不把 `X-HITL-Approver-Token`、`DASHBOARD_PASSWORD`、`.env` 内容或完整 token 写入审计/日志/证据/响应。`log_request` 的 `output_text` 只包含 `hitl.delivery_payload`（无 token；含 operator_login 等既有字段，镜像飞书）。
- `MergeStore` 读回状态与 run 快照可能滞后（`_sync` 是 best-effort）；审计条目与响应以 `MergeStore` 为权威并分别标注来源。

### 3.6 空态 / 未采集 / 错误 / 权限提示

- 页面四态沿用 P1；待审批列表无 pending 时继续显示「暂无待审批运行」；推送侧车缺失时不显示推送写按钮（不伪造 `hitl_id`）；合并记录缺失时不显示合并写按钮。
- 错误响应可读中文提示：401/403/503/409/410/400/404/502 均带 `{ok:false, error, message}`；前端按状态码显示 `message` 并保留对话框（除成功/410/404 外可重试），令牌字段始终清空。
- 键盘可达：按钮原生 `<button>`，`<dialog>` 焦点管理沿用 abandon 模式；触屏目标 ≥44px；1280 与 390 无横向溢出；不使用外部 CDN/框架。

### 3.7 与 P1、设计稿和 ADR 的关系

- 扩展现有审批中心，不新增页面/导航（沿用 ADR-031 决策 8 与 ADR-045 决策 3）。
- 不实现 `design-preview/` 三视图；不改测试台默认值（见 §10 Q5）。
- 新增 ADR-046 记录「Web 审批执行通道（push decision + merge executor）」、否决项（不改领域层、不引入 CAS、不做终端代批）、已知限制与失败回滚语义；不修改 ADR-045 正文（其明确说未来须另立契约）。

---

## 4. Allowed paths（草案）

> 除下列路径外不得改动。新增文件只在列出的位置；不得顺手重构、不得改无关测试、不得改 gold/阈值/分母。若 §10/阻塞裁决要求扩面（B1-b/B2 新配置/B3-b），必须先在 §11 追加修订行并更新本列表，未更新前保持禁止。

### 4.1 契约与证据文档

- `plans/w-p2-approval-execution.md`（本文件；**仅 Cc/owner 维护**，Implementer 不得改）
- `docs/adr/adr-046-approval-execution-channel.md`（新增；记录 Web 推送/合并写通道、权限/身份/幂等/失败语义、阻塞降级口径与否决项）
- `docs/acceptance/w-p2-approval-execution-live.md`（新增；live 只读读数、命令、边界、已知限制）
- `docs/acceptance/approval-execution-*/**`（新增证据目录：`report.json`、`report.md`、`summary.txt`、截图；不得含 token/口令/`.env` 内容或生产数据整份副本）

### 4.2 后端

- `app/services/approval_execution.py`（新增；推送决定与合并决定的适配/校验/响应映射纯逻辑 + 可注入依赖；不 import FastAPI 路由，不直接改领域文件；负责 decision payload 构造、前置校验与错误码）
- `app/services/product_surface.py`（只扩展 `build_approval_queue` item 字段：侧车 `hitl_id/expires_at/has_sidecar` 与 run 快照 `merge` 只读摘要；保持不写、不读 Redis/Postgres）
- `app/routes/product_surface.py`（新增两个 POST 路由：`POST /dashboard/api/product/runs/{run_id}/push-decision`、`POST /dashboard/api/product/runs/{run_id}/merge-decision`；复用令牌闸模式；现有 GET/POST abandon 路由行为不变；导入 `app.deps` 运行时依赖可在测试中替换）
- `app/schemas/product_surface.py`（新增请求/响应模型；现有模型只增可选字段，不删不改语义）

### 4.3 渲染与静态资源

- `app/rendering/product_html.py`（pending 行操作列、两套对话框、copy/口径面板更新、合并只读摘要展示）
- `app/static/dashboard.js`（新增推送/合并对话框逻辑；保持 `initAbandon` 与既有分发；**不得新增 `window.setInterval(` 字面量**，保持既有 pinned 断言）
- `app/static/dashboard.css`（仅新增必要样式；复用 `tokens.css` 变量；不引入新 token 名或外部字体/CDN）

### 4.4 测试

- `tests/unit/test_approval_push_decision_api.py`（新增：鉴权矩阵、校验、过期、bundle 绑定、claim/幂等/并发、身份口径、审计、CLI 消费集成、无副作用断言）
- `tests/unit/test_approval_merge_decision_api.py`（新增：鉴权矩阵、head_sha 确认、merged/rejected/not_mergeable/sha_mismatch/forbidden/refused/error 映射、stale 409 无审计、并发、存储/客户端预检、审计 channel/identity、run 同步断言）
- `tests/unit/test_dashboard_product_surface.py`（只扩展：新增队列字段/页面操作按钮/口径文案断言；**预列**：`_ABANDON_PATH` 与 `test_abandon_is_the_only_allowed_post` 保持原断言，新增测试钉住三个允许 POST 路径及「其余既有路径仍 405」；`test_product_apis_are_get_only` 的 GET 路径清单不变，不把新 POST 加入 GET 路径参数化清单；例外清单仅允许 abandon + push-decision + merge-decision 三个，**其余路径仍必须 405**）
- `tests/unit/test_approval_execution_ui.py`（新增：DOM/静态断言：对话框字段、reason 必填、token 仅内存变量/请求后清空、文案更新、无外部 CDN；不修改既有 pinned 静态测试文件）
- `tests/unit/test_dashboard_static_js.py`（**不改**；P2 只需保证既有断言继续通过）
- P1 既有 `tests/unit/test_approval_abandon_api.py`、`tests/unit/test_approval_metrics.py`、`tests/unit/test_feishu_push_approval.py`、`tests/unit/test_merge_audit.py` 等保持不改且全绿（除非 B1-b 获准改动 `feishu_approval.py` 时按修订行处理）。

### 4.5 证据脚本

- `scripts/verify_approval_execution.py`（新增；stdlib + `fastapi.testclient`，可注入临时目录/假存储/假 MergeStore/假 GitHub；fixture 段标 `criterion-control` 覆盖 AC1–AC11 关键判据；live 段只读 `--run-dir/--log-dir`，**零写**、不实例化写路径、不压 Redis；无参数时 live 标 `skipped`；报告含 `git.head`/`git.status_short`、已知限制、无 secret）

### 4.6 明确不在 Allowed paths（本次不得改；P1 §4.6 全部继承）

`apps/code_review_pipeline/delivery/**`、`apps/code_review_pipeline/merge_*`（`merge_state.py`、`merge_executor.py`、`merge_store.py`、`merge_comment_approval.py`、`merge_preflight.py`、`merge_poller.py` 等）、`app/middleware/auth.py`、`app/routes/chat.py`、`app/routes/feishu.py`、`app/routes/webhook.py`、`app/routes/github_delivery.py`、`app/cli.py`、`app/config.py`、`.github/workflows/**`、`pyproject.toml`、`uv.lock`、`.env.template`、`README.md`、`design-preview/**`、`logs/**`、`data/**`、`tests/unit/test_dashboard_static_js.py`、`scripts/verify_approval_center.py`、`plans/w-p1-approval-center.md`、`docs/adr/adr-045-approval-operations-center.md`、`app/static/chat.js`、`app/agents/**`、`app/router/**`、`app/guard/**`、`app/audit/**`、`app/engine.py`、`app/deps.py`。

> 明确：`app/services/approval_metrics.py`（P1 纯函数口径）不改；P1 读端点输出形状不变（只增可选字段由 `product_surface.py` 负责）。

---

## 5. Acceptance criteria（逐条可判定）

> 每条证据落在对应测试文件或证据卡报告；Verifier 独立重跑。涉及 Q2/Q4 的条目在冻结时把选项代号替换为明确口径；以下按推荐默认（Q1=A 两者都做、Q2=B、Q3=A、Q4=A、Q5=A）书写，若 owner 改选，Cc 在 §11 记录对应 AC 替换文本。

**AC1 — 写端点范围与鉴权矩阵**
- 新增且仅新增两个 POST：`POST /dashboard/api/product/runs/{run_id}/push-decision`、`POST /dashboard/api/product/runs/{run_id}/merge-decision`；既有 `abandon` 路由不变。
- 两个端点在以下矩阵下行为一致：无 Basic → 401；Basic 正确无令牌 → 403 `unauthorized`；令牌错误 → 403 `unauthorized`；`hitl_web_approver_token` 未配置 → 503 `web_approver_not_configured`；`GATEWAY_ALLOW_INSECURE=1` 不能绕过（仍 403）。
- 任一鉴权失败请求不得读取/改变 run、不得写 decision、不得消耗 HITL、不得写审计。
- 证据：`test_approval_push_decision_api.py`、`test_approval_merge_decision_api.py` 参数化鉴权矩阵。

**AC2 — 请求校验与失败无副作用**
- 推送：非 JSON/非对象/`decision` 非枚举/`reason` 空或 >500/`hitl_id` 非法 → 400，无存储写；run 不存在 404。
- 合并：同上 + `head_sha` 空 → 400；run 不存在 404；`run.merge` 缺失/非 `awaiting_approval`/`head_sha` 不一致 → 409 `stale`/`stale_head_sha`，不调用 executor、不写审计。
- 证据：两测试文件的校验用例，断言 run 字节/merge 记录/审计文件/存储完全不变。

**AC3 — 推送 decision 写入形状、TTL 与 bundle 绑定**
- 正常 approve/reject 后，`decision key == "moa:delivery_push_decision:<hitl_id>"` 的 JSON 字段恰好包含 `decision/approver/channel=="web"/identity_verified(按 Q2)/gate/bundle_hash/reason`；`approver == settings.hitl_web_approver_label`；TTL 通过注入 timer/fake redis 断言 `max(60, settings.feishu_push_approval_timeout_s + 60)`。
- 当 run 快照缺失或当前 `run.bundle.bundle_hash != hitl.delivery_payload.bundle_hash`：写入 `{decision:"reject", reason:"bundle_mismatch", channel:"web", ...}`，返回 409 `bundle_mismatch`，且不返回 200。
- 侧车 `expires_at <= now` → 410 `expired`，不写 decision、不 `pop_hitl`、不写审计；HITL 缺失 → 409 `hitl_unavailable`，不写 decision；共享存储不可用 → 503 `storage_unavailable`，不 `pop_hitl`。
- 证据：fixture 使用临时 run 目录、`.push-approvals` 侧车、`SessionStore(FakeStorage)`；断言 sidecar 文件字节不被 Web 路由修改（只由 CLI/巡检清理）。

**AC4 — 推送幂等与并发**
- 已存在 decision key 时，再次 POST 返回 409 `already_decided` 并回显 `existing:{decision,approver,channel,gate}`；原 decision 字节不变，无新审计、无新 decision 写。
- 并发两个请求（approve/reject 同时）与「飞书回调 + Web 并发」：恰好一个写入 decision（`pop_hitl` 认领），另一个 409（`already_decided`/`already_claimed`）；decision 只出现一次写入；无重复审计。
- 未知 sidecar/hitl 组合、非 `push_approval` 的 hitl、`run_id` 不匹配侧车 → 409 `stale_pending`，不认领。
- 证据：异步并发测试（`asyncio.gather` / 线程 TestClient 等价）+ fake decision write 计数。

**AC5 — 推送身份/自审批口径（按 Q2 冻结）**
- 按推荐 Q2-B：`HITL_WEB_APPROVER_LABEL` 不在 `settings.github_approver_logins` → 403 `approver_not_allowlisted`；`label.lower() == hitl.delivery_payload.operator_login.lower()` → 409 `self_approval`；`operator_login` 缺失 → 409 `operator_unverified`；三者均不认领、不写 decision、不写审计。
- 若冻结为 Q2-A：断言 `gate=="web_token"`、`identity_verified==false`、页面/报告明确「无法判定」；若 Q2-C：按冻结的新配置断言 fail-closed。
- 证据：`test_approval_push_decision_api.py` 身份矩阵 + 页面/报告文本断言。

**AC6 — 推送 CLl 无差别消费与审计**
- 使用临时目录侧车 + `SessionStore(FakeStorage)` + `FeishuPushApprovalPort`（fake card sender，注入 clock/sleep）：
  - Web 写 approve decision 后，`FeishuPushApprovalPort.request` 在下一轮轮询读到 decision，返回 `ChangeApproval`（`approver == label`、`bundle_hash == bundle.bundle_hash`），清侧车并 `remove_hitl`；不修改 delivery 领域文件。
  - Web 写 reject 后，`request()` 返回 `None`（清侧车/改卡）。
  - bundle 不匹配的 Web reject decision 被 CLI 识别为 reject，返回 `None`。
- 审计：Web 路由产生一条 `log_request` 审计行（哈希链可校验），`guard_action` 为 `push_approval_web_approve` / `push_approval_web_reject` / `push_approval_web_bundle_mismatch`（依据结果），`hitl_operator == label`、`hitl_decision`、`hitl_kind == "push_approval"`；审计不含 token。
- 证据：集成式单测；若 B1-b 被拒，测试显式断言「decision payload channel=web，但 `FeishuPushApprovalPort` 返回的 `ChangeApproval.channel` 仍为 feishu」并在报告登记已知限制。

**AC7 — 合并决定成功/拒绝路径与审计**
- fixture：临时 run 快照 `awaiting_merge_approval`（`merge` 字段含 head_sha/state=awaiting_approval/ci_state/bundle_hash），注入 `MergeStore` 记录 `awaiting_approval`，fake GitHub。
- approve 成功：executor 调 `get_pr`/`merge_pr(sha=head_sha)` 一次，返回 200 `{ok:true,status:"merged",sha,merge_state:"merged"}`；MergeStore 记录 `state=merged`、`approver==label`、`merged_sha==outcome.sha`；run 快照（若 fake run_store 可写）同步为 `merged`；审计出现一条 `human_decision` 行：`task_id==task_key`、`operator==label`、`decision=="approve"`、`channel=="web"`、`identity_verified==false`（按 Q2），duration_ms 来自 awaiting_approval transition（无则 0.0）。
- reject：不调用 `merge_pr`，返回 200 `{ok:true,status:"rejected",merge_state:"rejected"}`；记录 `state=rejected`、`approver==label`；写一条 `human_decision`（decision reject, channel web）。
- 证据：`test_approval_merge_decision_api.py`。

**AC8 — 合并 stale、并发、fail-closed 与预检**
- 记录已是 `merged/rejected/failed/superseded` 或 `MergeNotFound` 或请求 `head_sha` 不等于当前记录/快照 head_sha → 409 `stale`/`stale_head_sha` 并回显当前 state（缺失用 `"missing"`）；不写 `human_decision`、不迁移、不调 GitHub。
- 两个并发请求同一运行（或 Web + 模拟飞书 executor 并发）：恰好一个执行一次 `merge_pr`/transition 并写一条审计，另一个 409 stale；`merge_pr` 调用次数 ≤1。
- approve 时 `get_pr` 返回 `mergeable=false`/`dirty` → 409 `merge_failed`/`not_mergeable`，记录终态 `failed`；`merge_pr` 返回 405/409/403/refused → 409 `merge_failed` 带对应 `status`，记录 `failed`；`get_pr` 抛异常 → 502 `github_error`，记录 `failed`；以上均已执行人决定，审计写一条（若审计失败见 AC9 的 502 语义）。
- 预检：MergeStore 为内存实现（模拟无 DSN）→ 503 `merge_store_unavailable`，不调用 executor；`build_github_client` 抛错 → 503 `github_not_configured`，记录保持 `awaiting_approval`（绝不因缺 token 走到 `get_pr` FAIL）。
- 证据：`test_approval_merge_decision_api.py` fake GitHub/store 注入。

**AC9 — 合并 reason/确认强度与响应映射（按 Q4 冻结）**
- 请求缺 `reason`（或 >500）→ 400，不调 executor；批准请求缺/错 `head_sha` → 409/400 按冻结；页面确认框展示 PR/head_sha/bundle/CI 状态且必须完成冻结强度的确认（Q4-A：reason + head_sha 精确匹配 + 对话框显式二次确认；Q4-C 另需输入确认短语）。
- `record_human_decision` 调用失败（monkeypatch 抛错）且 executor 已执行 → 返回 502 `audit_failed` 且 `state_changed=true`、带 outcome，不返回 200，不自动重试（按默认口径；若 Q4 选 200+warning，按冻结断言）。
- `reason` 持久化按 B3 冻结：B3-a 下路由级审计含 reason（截断）且 `human_decision` 行不含 reason；B3-b 下 `human_decision` extra 含 `reason`/`route`。
- 证据：`test_approval_merge_decision_api.py` + 审计行断言。

**AC10 — 产品面与交互**
- `/dashboard/product/approvals`：live 且带侧车未过期的推送行显示 approve/reject；合并 `awaiting_approval` 行显示 approve/reject 并展示 head_sha/PR/CI；无侧车/过期/非 live 的推送行不显示写按钮且可 abandon（按 P1 状态规则）；merge 非 awaiting 不显示合并写按钮。
- 两套确认框：原因必填、令牌 `type=password` 仅存内存、提交后 `finally` 清空、不写入 localStorage/sessionStorage、不写日志；合并框显式展示远端不可回滚警告与 head_sha；403/409/410/503/502 有可读提示。
- 口径面板文案已删除「Web 不可代批/Web 只提供 abandon」的旧说法并写明已知限制（Web 身份/交付审计 channel 硬编码/异步消费）；四态与空态不回归；`null` 显示 `—`；键盘可达、触屏 ≥44px、1280 与 390 无横向溢出、无外部 CDN/框架。
- 证据：`test_dashboard_product_surface.py` 扩展 + `test_approval_execution_ui.py` + 截图（仅临时目录 fixture 页面，**不得在真实 run 上写**；修复/无浏览器时按 P1 AC9 替代规则）。

**AC11 — 既有只读面与 POST 白名单不回归**
- `/dashboard/api/product/*` 仅允许三个 POST（abandon、push-decision、merge-decision）；其余既有路径 POST 仍 405；GET 路径（`approvals/runs/evidence/pr-ci/ops/summary/ops/approvals`）行为与 P1 断言全绿；`test_product_apis_are_get_only` 与 `test_abandon_is_the_only_allowed_post` 原有断言不被弱化或删除。
- `ops/summary`/`ops/approvals` 口径、数值、`null` 语义不变；审批历史不混入 `human_decision`/`delivery_push_gate` 审计行；`build_approval_queue` 新增字段不改变既有字段含义（旧测试全过）。
- 证据：既有测试文件 diff 仅允许在 `test_dashboard_product_surface.py` 追加；全量单测。

**AC12 — 门禁全绿与变更面封闭**
- `uv run pytest tests/unit -q` 全绿（基线 2899 + 新增测试）；定向测试全绿；`uv run ruff check app tests`、`uv run ruff check .`、`node --check app/static/dashboard.js`、`git diff --check` 全绿；`uv lock --check` 不变；未新增依赖；Python/JS 均未引入新第三方库。
- `git diff --name-only` 只含 §4 Allowed paths；`apps/code_review_pipeline/delivery/**`、`merge_*`、`app/middleware/auth.py`、`app/routes/feishu.py`、`app/routes/webhook.py`、`app/cli.py`、`app/config.py`、`.github/**`、`README.md`、`.env.template` 零改动（除非 Cc 以 §11 修订明确批准阻塞项）。
- 证据：Verifier 亲跑输出 + HEAD SHA + `git status --short`。

**AC13 — 证据卡一条命令**
- `uv run python scripts/verify_approval_execution.py --run-dir <dir> --log-dir <dir> --out <dir>` 退出码 0；产出 `report.json/report.md/summary.txt`；fixture 段覆盖 AC1–AC9 的关键判据（鉴权矩阵、decision 写形状、幂等/并发、bundle_mismatch、merge 四类 outcome、stale 无审计、预检、页面/审计限制），全部在临时目录/假存储执行。
- live 段只读真实 `--run-dir/--log-dir`：记录 `pending` 计数、侧车数、run/audit 状态、`data_as_of`，并断言 live 期间未修改任何 run/log 文件（可用前后 mtime/文件集合对照或只读路径），不写 Redis、不调 GitHub、不执行任何决定/合并；无 `--run-dir/--log-dir` 时 live 标 `skipped`。
- 报告含 `git.head`、`git.status_short`、限制清单、判据级 got/expected，无 token、口令或环境文件内容。
- 证据：报告文件 + 退出码 + `git status --short` 仅新增证据目录。

---

## 6. Verification commands

> 环境前提：Python 3.12+、`uv sync --all-extras --dev` 已完成；Windows 用 PowerShell。**所有写路径测试只用临时目录/内存或假存储；不得对真实 `data/delivery-runs`、`logs` 执行任何写操作。** live 只读证据使用部署真实目录；若部署目录与环境变量不在，live 段标 skipped，不得伪造 live 读数。

```powershell
# 0) 基线与变更面
git rev-parse HEAD
git rev-parse origin/main
git status --short
git diff --name-only
git diff --name-only -- apps/code_review_pipeline/delivery apps/code_review_pipeline/merge_state.py apps/code_review_pipeline/merge_executor.py apps/code_review_pipeline/merge_store.py app/middleware/auth.py app/routes/feishu.py app/routes/webhook.py app/cli.py app/config.py .github README.md .env.template

# 1) 定向单测（写通道 + 产品面 + 既有不回归）
uv run pytest `
  tests/unit/test_approval_push_decision_api.py `
  tests/unit/test_approval_merge_decision_api.py `
  tests/unit/test_dashboard_product_surface.py `
  tests/unit/test_approval_execution_ui.py `
  tests/unit/test_approval_abandon_api.py `
  tests/unit/test_feishu_push_approval.py `
  tests/unit/test_merge_audit.py `
  -q

# 2) 全量单测、静态门禁与依赖检查
uv run pytest tests/unit -q
uv run ruff check app tests
uv run ruff check .
node --check app/static/dashboard.js
git diff --check
uv lock --check

# 3) 证据卡（fixture + live 只读；live 绝不执行真实写）
$stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssZ")
uv run python scripts/verify_approval_execution.py `
  --run-dir $env:DELIVERY_RUN_RECORD_DIR `
  --log-dir $env:LOG_DIR `
  --out "docs/acceptance/approval-execution-$stamp"

# 4) 可选：对运行中的应用做只读抽查（只 GET，不 POST）
#    $env:DASHBOARD_PASSWORD 由部署提供，不写入仓库
curl.exe -sS -u "admin:$env:DASHBOARD_PASSWORD" "http://127.0.0.1:8081/dashboard/api/product/approvals"
curl.exe -sS -u "admin:$env:DASHBOARD_PASSWORD" "http://127.0.0.1:8081/dashboard/api/product/ops/summary?window=30d"

# 5) 写端点手工验证只允许在临时 DELIVERY_RUN_RECORD_DIR + 测试 fixture 中；
#    HITL_WEB_APPROVER_TOKEN 从环境读取、不打印、不落盘；不提供对真实 run 的 POST 示例。
```

Linux/macOS 等价：把 `.venv\Scripts\python.exe` / PowerShell 反引号换成 `uv run ...` 与 `\`。

> **Verifier 必须亲自重跑**；实现方贴日志与自评不构成证据。证据绑定 HEAD SHA + `git status --short` + 每条读数 + 已知限制清单。

---

## 7. Forbidden（任一发生即验收失败）

1. 改/删/弱化任何既有断言、阈值、超时或 CI 配置；跳测试不记录；关 lint/typecheck 消警；改 `test_dashboard_static_js.py` 或删除/弱化 P1 的 `test_product_apis_are_get_only`、`test_abandon_is_the_only_allowed_post`。
2. 改 `apps/code_review_pipeline/delivery/**`、`apps/code_review_pipeline/merge_*`、`app/middleware/auth.py`、`app/routes/feishu.py`、`app/routes/webhook.py`、`app/routes/github_delivery.py`、`app/cli.py`、`app/config.py`、`.github/**`、`README.md`、`.env.template`、`design-preview/**`（除 §11 修订明确批准的阻塞项外零改动）。
3. 新增除 `push-decision`、`merge-decision` 之外的写端点；把新 POST 加入 GET-only 参数化测试的路径列表；让其他既有 `/dashboard/api/product/*` 的 POST 不再是 405。
4. 在真实 `data/delivery-runs`、`logs`、Redis 上执行 push decision / merge decision / 任何写操作；live 证据段做真实写（含调用 executor 或 `merge_pr`）；把 fixture 当 live 展示。
5. 绕过 `X-HITL-Approver-Token`；用 Basic 用户名作审批人身份；让 `GATEWAY_ALLOW_INSECURE` 绕过令牌闸；把令牌写入日志/审计/响应/证据/localStorage。
6. 在未通过令牌闸、参数校验、过期检查、存储可用性检查、身份闸之前调用 `pop_hitl`（bundle_mismatch 策略性 reject 是唯一许可的「认领后写 reject」特例，且必须在测试中显式断言）。
7. 用非 CAS 的 `write_decision` 作为唯一并发保护（必须保留 `pop_hitl` 认领）；覆盖已存在的 decision key；把 `already_decided` 当成功 200；对并发失败返回 200。
8. 未检查 `run.bundle.bundle_hash == hitl.delivery_payload.bundle_hash` 就写 approve；在 bundle 不一致时仍返回 200 或批准。
9. 把 `identity_verified: true` 写成未经 Q2 冻结口径的假声明；在审计或页面隐瞒「Web 通道无法验证自然人身份 / known channel 硬编码 / reason 未入 human_decision 行」等限制。
10. 合并决定不做 `head_sha` 校验/确认；不预检 MergeStore 共享实现与 GitHub client 就调用 `execute`（避免缺 token 把记录不可逆地推进 `FAIL`）；把 `not_mergeable`/`sha_mismatch`/`forbidden`/`refused`/`error` 映射成 200 成功；在 stale 路径写 `human_decision` 审计或做状态迁移；重复调用 `merge_pr`。
11. 在合并审计失败时返回 200 假装成功（按冻结的 502 `state_changed=true` 口径）；自动重试合并；声称远端写可回滚。
12. 新增数据库表/迁移、CAS 原语改造、交付队列、生产依赖、前端框架/CDN/图表库；改 `pyproject.toml`/`uv.lock`。
13. 未经 §11 修订就扩 §4 Allowed paths、改接口路径/字段/错误码口径、改 AC 或承诺已修复 B1/B2/B3 限制。
14. Implementer 自宣通过；无独立 Verifier 证据与人审签收就提交/开 PR/合并。

---

## 8. 风险与边界

**数据与环境**

- **当前无真实 pending**：live 复测（2026-12-15）pending=0、侧车=0、数据截止 2026-11-28；两条写通道的真实运行证据只能来自 fixture（临时目录 + 假存储/假 GitHub）。不得为了演示在生产目录制造 pending 或调用真实合并。legacy 数据中 30 条 run 无审计、合并记录可能滞后等 P1 限制继续适用。
- **推送 Web 依赖共享 Redis 与 CLI 存活**：必须满足 `FEISHU_PUSH_APPROVAL_ENABLED`、目标会话、飞书凭据、`HITL_APPROVER_IDS`/insecure、`FEISHU_OPERATOR_OPEN_ID`/insecure、共享 Redis（`feishu_approval.py:229-261`），且 CLI 进程在 `expires_at` 前轮询（默认 1800s）。Redis 降级为内存或无共享存储 → 503 fail-closed；CLI 已死但心跳 stale/侧车未过期 → Web 只会拦在 UI/预检；若 CLI 在决定写入前超时，decision 留在 TTL 内但无人消费，直到下次 sweep/过期。
- **推送决定是异步生效**：Web 返回 200 仅表示「decision 已写入」，不代表运行已推送/已拒绝；CLI 消费后 `DeliveryFlow` 才迁移状态并写 `approved/approval_rejected` 生命周期审计。页面刷新可能短暂仍显示 pending（侧车由 CLI 清理），证据卡/页面文案必须说清楚。
- **合并依赖共享 MergeStore 与 GitHub token**：无 DSN 时 `build_merge_store()` 是进程内存（`merge_store.py:498-520`），Web 进程与 worker 不共享；必须 503 fail-closed。无 `GITHUB_TOKEN`（且未用 fixture）时预检 503，不得让 `execute` 进入 `get_pr` FAIL 路径。live 环境是否配置 DSN/GitHub token：**未找到，需 owner 确认**。
- **合并是远端不可逆写**：`approve` 调 `merge_pr(sha=head_sha)`；GitHub 405/409/403/refused 会转 `FAIL` 终态，不能自动重试同一记录（需人工重新发起/reconcile）。`MergeExecutor._sync` 回写 run 快照失败只记日志（`merge_executor.py:59-73`），页面可能滞后于 MergeStore。
- **合并阶段 run 心跳不可用**：`awaiting_merge_approval` 由合并轮询侧 `sync_from_merge` 写入，交付 flow 已结束（`flow.py:464`），不能以 run `liveness` 判定合并可操作性；页面应显示 merge state 与来源而非把 unknown 当 dead/alive。

**身份与安全**

- 单 Basic 账号 + 独立审批令牌 + 配置 label；无 RBAC/多租户/自然人 Web 身份。`HITL_WEB_APPROVER_LABEL` 是审计标签，不是可验证个人身份（与 P1 §8 同一限制）。
- 推荐 Q2-B 用 `GITHUB_APPROVER_LOGINS` + label 作为 fail-closed 白名单与自审批比较；但 `GITHUB_APPROVER_LOGINS` 原本面向 GitHub 评论合并审批（`config.py:411-426`、`merge_comment_approval.py:1-35`），复用到 Web 推送/合并是新的语义绑定，冻结时必须在 ADR-046 写明；若部署 label 不是 GitHub login，所有 Web 写都会 403 fail-closed（预期安全行为，需要配置对齐）。
- 推送 bundle_mismatch/身份拒绝的消耗语义：bundle_mismatch 镜像飞书会认领并写 reject（消耗 pending）；身份拒绝（推荐）不认领不写 decision。测试必须分别断言，避免把「失败无副作用」误写成对所有 409 成立。
- 无 CSRF token；依赖自定义头 + 同源 + 无外部 CDN。合并批准是高风险远端写，确认框/强确认与页面警告不可省略。
- 令牌未在 `.env.template` 中记录（P1 已知文档缺口，不在本期改模板）；验收文档写明变量名与用途。

**口径与证据**

- 已知限制清单必须进 evidence 报告与 live acceptance：交付领域层硬编码 `channel="feishu"`/`identity_verified=true`（B1-a 若未获准改）；合并 `reason` 不入 `human_decision`（B3-a）；Web 自审批判定边界（Q2）；合并快照同步可能滞后。
- P1 的只读口径与页面不变；P2 新增字段必须向后兼容，不能改变既有 `null`/未采集语义。
- 证据卡 live 段只读；因为当前无 pending，live 只能证明「读取成功且无写」，不能替代 fixture 判据。

**未找到 / 需 owner 确认**

- 生产部署是否配置共享 Redis、`FEISHU_PUSH_APPROVAL_ENABLED`、`FEISHU_OPERATOR_OPEN_ID`、`GITHUB_TOKEN`、`VECTOR_DB_DSN`/`CODE_REVIEW_DATABASE_URL`：**未找到，需 owner 确认**（影响 Web 写通道在生产是否可用与失败表现）。
- 生产 `HITL_WEB_APPROVER_LABEL` 是否已设为 GitHub 登录名：**未找到，需 owner 确认**（Q2-B 前置）。
- 是否批准在 P2 扩 Allowed paths 处理 B1-b/B2 新配置/B3-b：待 Cc/owner 裁决。

---

## 9. 实施顺序

1. **冻结**：owner 回答 §10 Q1–Q5（重点是 Q1 范围、Q2 身份口径、Q4 确认强度/映射）；Cc 决定 B1/B2/B3 取默认降级还是扩 Allowed paths，并冻结 §4/§5 具体选项文本。
2. **只读聚合扩展**：`app/services/product_surface.py` 的 pending item 字段（不改写、不读外部服务）+ `product_html.py` 只读摘要/文案准备 + 单测。
3. **服务适配层**：新增 `app/services/approval_execution.py`（纯校验/decision 构造/映射，依赖注入），先写 `test_approval_push_decision_api.py` 的鉴权/校验/幂等/bundle/CLI 消费用例（fixture 临时目录 + FakeStorage + fake sender）。
4. **推送 POST**：`app/routes/product_surface.py` 接入 `push-decision`（令牌闸 → 校验 → 侧车/过期 → 共享存储 → 窥视/已决定 → 认领 → 写 decision → 审计 → 响应映射）；补并发测试。
5. **合并 POST**：接入 `merge-decision`（令牌闸 → 校验/head_sha → run/merge 快照 → 共享 MergeStore/GitHub 预检 → `MergeExecutor.execute` → stale/异常/结果映射 → `record_human_decision(channel="web")` + 路由审计 → 响应）；写 `test_approval_merge_decision_api.py`（fake store/GitHub，不触真网络/真库）。
6. **前端**：`product_html.py` 操作列/两套对话框/口径文案；`dashboard.js` 新增事件与提交（不新增 setInterval、不破坏 pinned 断言）；必要时 `dashboard.css`；`test_dashboard_product_surface.py` 扩展 + `test_approval_execution_ui.py`；DOM/临时 fixture 页面截图（不碰真实 run）。
7. **证据卡**：新增 `scripts/verify_approval_execution.py`；先跑 fixture，再对真实目录只读跑 live（预期 pending=0、sidecar=0、无文件变化）。
8. **文档**：ADR-046、`docs/acceptance/w-p2-approval-execution-live.md`（记录 live 读数、限制、未执行真实写）。
9. **验证与人审**：§6 全部命令；记录 HEAD + `git status --short`；交独立 Verifier 重跑；人审四问（真实数据/无 pending 边界、两通道鉴权与身份限制、合并远端写与回滚、窄屏/可访问性）；owner 书面签收后才提交/开 PR。

---

## 10. 决策与待决问题（最多 5 个）

> 以下为草案推荐；owner 确认后在 §11 写冻结记录。Q1–Q5 冻结前不得实现对应口径。

### Q1 本期写范围：推送决定与合并决定都做，还是只做其一？

- **A（推荐）**：推送决定 + 合并决定都做，但按两个独立切片实施与验收（先推送，后合并）；合并路由在缺共享 MergeStore/GitHub token 时始终 fail-closed 503，且必须通过 Q4 的强确认。
- **B**：只做推送决定（写 decision key，由 CLI 执行 push）；合并 Web 批准留待后续。风险最低，生产不依赖 Postgres/GitHub token 即可用推送写通道。
- **C**：只做合并决定。放弃推送 Web 决策，收益窄且合并风险最高，不推荐。

**推荐 A 的理由**：P1 预留的两条缺口（Q1-B/Q5-B）共享同一审批中心与令牌闸/审计模式；推送通道已具备原子认领与 CLI 消费路径，合并通道复用 `MergeExecutor` 的状态机/乐观锁；两者分期验收可控制合并远端写风险，同时产出完整「审批执行面」的面试信号。

### Q2 Web 审批人身份与自审批防护口径？

- **A（轻量）**：`HITL_WEB_APPROVER_TOKEN` 认证部署级审批角色，`approver=HITL_WEB_APPROVER_LABEL`；不做 approver≠发起人比较，`gate="web_token"`、`identity_verified=false`，页面/报告如实标注无法判定自审批；不消耗失败请求（仅令牌/参数/状态检查）。
- **B（推荐）**：复用现有 `GITHUB_APPROVER_LOGINS`：要求 `HITL_WEB_APPROVER_LABEL`（大小写不敏感）在白名单内（否则 403）；推送比较 label vs `hitl.delivery_payload.operator_login`（相等 409 self_approval；缺失 409 operator_unverified）；合并预检额外读 GitHub PR 作者 `user.login` 比较（相等/缺失 409），均不认领/不写 decision/不写审计。`gate="web_token_github_allowlist"`、`identity_verified=false`。
- **C**：新增独立 Web 审批人配置（如 `HITL_WEB_APPROVER_LOGIN`/独立 key），严格三态；需扩 Allowed paths 到 `app/config.py`（及 `.env.template` 说明），实现前必须先冻结扩面。

**推荐 B 的理由**：维持 repo 的 fail-closed 姿态且不改配置层；推送有可信 `operator_login` 来源、合并虽需多一次 `get_pr` 但可在调用 executor 前失败即拒绝；`identity_verified=false` 诚实标注不是自然人验证。若 owner 不希望复用 `GITHUB_APPROVER_LOGINS` 语义或部署 label 不是 GitHub 登录名，则选 A 或 C。

### Q3 推送 decision 幂等/并发语义：already 回显 vs 409？

- **A（推荐）**：`pop_hitl` 原子认领作唯一并发入口；已有 decision key / 认领失败 → **409 `already_decided`（带只读 existing 回显）或 409 `already_claimed`**；不覆盖、不重复审计；不引入 delivery 层 CAS。
- **B**：已有 decision 返回 **200 `already:true`** 并回显现有 decision（客户端幂等成功语义）；仍需 `pop_hitl` 防新写入，但不覆盖。
- **C**：引入 Redis SETNX/CAS 改造 `write_decision`（需要改 `apps/code_review_pipeline/delivery/feishu_approval.py`，属扩 Allowed paths）。

**推荐 A 的理由**：与 P1 abandon 的「重复状态拒绝/状态回显」和飞书「已处理」一致；显式 409 避免把「别人已拒绝」展示成「你的批准成功」；`pop_hitl` 已是原子原语，无需动 delivery 域或 CAS 改造（C 是不必要且触碰禁面的方案）。若 owner 更看重客户端重复提交的幂等 UX，B 也可；但必须保证不覆盖相反决定。

### Q4 合并批准的确认强度与 fail-closed 响应映射？

- **A（推荐）**：确认框展示 PR/head_sha/bundle_hash/CI 状态，要求原因 1..500 + 请求体 `head_sha` 精确等于当前记录 + 显式二次确认；服务端先预检共享 MergeStore/GitHub client（失败 503），再 `execute`。映射：`merged→200`；`rejected→200`；`not_mergeable/sha_mismatch/forbidden/refused→409 merge_failed`（记录已 `failed`）；`get_pr error→502 github_error`（记录已 `failed`）；stale→409 无审计；审计失败→502 `audit_failed, state_changed:true`。
- **B**：确认框只需原因 + 二次确认，不要求请求体回传 `head_sha`（服务端以快照/记录身份为准即可）；其余映射同 A。
- **C**：最强确认：需输入完整 `head_sha` 或 `APPROVE <bundle_hash>` 确认短语 + 原因，其余同 A；或对 `not_mergeable` 等映射改为 200 + `ok:false`（按业务偏好）。

**推荐 A 的理由**：`head_sha` 绑定把 UI 确认对象与 GitHub 乐观锁对齐（防旧页面批准新 commit），原因满足审计要求，fail-closed 映射区分「人已决定、远端未成功」与「未执行/失效」；C 增加操作摩擦但对单人 dogfood 收益低，可作为选项供 owner 选择。映射细节（尤其审计失败是否 502）在冻结时写死。

### Q5 design-preview 3 视图/测试台默认值是否纳入本期？

- **A（推荐）**：不纳入。P2 只扩审批中心的 pending 操作列/对话框与只读摘要；不实现 design-preview 三视图、不改测试台默认值（`hello/dash-test/admin`）。
- **B**：顺带实现 design-preview 三视图（需另立后端支撑与信息架构评审，超出审批执行面）。
- **C**：仅清理测试台默认值（与审批执行无关的小改动）。

**推荐 A 的理由**：P1 已明确 design-preview 无后端支撑且信息架构不同（P1 §3.6、`design-preview/HANDOFF.md`）；测试台默认值是既有演示面、改动与审批写路径无关，纳入只会扩大变更面、加剧人审与回归成本；面试信号集中在「真实审批执行 + 安全边界 + 证据链」。

---

## 11. 契约修订记录

| 日期 | 版本 | 变更 | 依据 |
| --- | --- | --- | --- |
| 2026-12-15 | **v1.0（冻结）** | owner 确认 Q1–Q5 全部取推荐：Q1=A（推送+合并都做，分两片实施验收，合并缺共享 MergeStore/GitHub token 恒 503 fail-closed）；Q2=B（复用 `GITHUB_APPROVER_LOGINS`：label 不在白名单 403 `approver_not_allowlisted`、label==operator_login 409 `self_approval`、operator_login 缺失 409 `operator_unverified`，合并预检另读 PR 作者比较，均不认领/不写 decision/不写审计；`gate="web_token_github_allowlist"`、`identity_verified=false`）；Q3=A（`pop_hitl` 原子认领唯一并发入口，已决定/已认领 → 409 `already_decided/already_claimed` 带只读回显，不引入 CAS）；Q4=A（reason 1..500 + 请求体 `head_sha` 精确匹配 + 显式二次确认；merged/rejected→200、not_mergeable/sha_mismatch/forbidden/refused→409 `merge_failed`、get_pr 异常→502 `github_error`、stale→409 无审计、审计失败→502 `state_changed:true`）；Q5=A（design-preview 三视图与测试台默认值均不纳入）。阻塞项冻结为默认降级：B1-a（不改 `feishu_approval.py`，交付审计 channel 仍为 feishu 属已知限制，AC/报告如实登记）、B3-a（reason 只入路由级 `log_request` 审计，不入 `human_decision` 行）、B4（无 DSN/token 时 503 fail-closed）、B5（P2 范围内 POST 白名单精确为 abandon + push-decision + merge-decision，其余仍 405）。不扩 Allowed paths；§4/§5 按草案推荐口径生效。 | owner 2026-12-15 裁决（item 203 / event e3277）；草案 v1 实测（origin/main `526b2e4`，unit 2899/205 files） |
| 2026-12-15 | 草案 v1 | 只读勘察完成：核实 P1 已合并底座（origin/main `526b2e4`）；查证推送侧车/decision key/飞书回调/CLI 消费、合并 FSM/Executor/Store/回调、鉴权与现有配置；纠正三处任务前提（侧车无 bundle_hash/operator_login、推送回调不调 `record_human_decision` 而用 `log_request(guard_action=push_approval_*)`、合并 FSM 是 8 态而非 16 态）；列实现阻塞 B1（交付审计 channel 硬编码 feishu）、B2（Web 身份/自审批口径）、B3（合并 reason 持久化）、B4（共享存储/GitHub token 前提）；给出两条 POST 草案、Allowed paths、13 条 AC、验证命令、Forbidden、Q1–Q5；基线测试规模 origin/main unit 2899/205 files（实测），live 复测 pending=0/侧车=0。 | 本阶段任务书；基线 `526b2e4`；实测 2026-12-15 |
