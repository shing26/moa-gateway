# ADR-046：审批执行面（Web 推送决定与合并决定通道）

- 状态：已接受（2026-12-15，随 W-P2 契约 v1.0 冻结实现）
- 关联：ADR-045（审批与交付运营中心）、ADR-042（飞书推送审批）、ADR-021（审批门控合并）、ADR-038（dashboard 运维写门禁）
- 契约：`plans/w-p2-approval-execution.md`（v1.0，冻结；Q1–Q5 = A/B/A/A/A）

## 背景

W-P1 的审批中心只能看与 `abandon`，推送审批仍只能走飞书卡片、合并审批只能走飞书/GitHub
通道。Web 端需要在不改交付领域层（`apps/code_review_pipeline/delivery/**`、`merge_*`）
的前提下补上两条写通道，并保持 fail-closed、审计可追溯、并发不重复执行。

## 决策

1. **新增且仅新增两个 POST**：`/dashboard/api/product/runs/{run_id}/push-decision`
   与 `/merge-decision`；连同既有 `abandon`，`/dashboard/api/product/*` 的 POST
   白名单精确为三个（B5），其余路径仍 405，既有 GET 路径与输出字段不变。
2. **推送决定（Q1=A / Q3=A）**：复用飞书推送的侧车 `.push-approvals/<hitl_id>.json`、
   共享 Redis decision key `moa:delivery_push_decision:<hitl_id>` 与
   `SessionStore.pop_hitl` 原子认领。
   - 处理顺序固定在契约 §3.3：令牌闸 → 请求校验 → 读 run → 只读侧车（过期 410）→
     共享存储检查（不可用 503）→ `get_hitl` 窥视 → `read_decision` 幂等回显 →
     bundle 绑定预检 → 身份闸 → `pop_hitl` 认领 → 写 decision → 审计。
   - `decision` payload 形状与飞书一致但 `channel="web"`、`identity_verified=false`、
     `gate="web_token_github_allowlist"`；TTL = `max(60, timeout+60)`。
   - `run.bundle.bundle_hash != hitl.delivery_payload.bundle_hash` 是唯一「认领后写
     reject 再回 409 `bundle_mismatch`」的策略性特例。
   - 已存在 decision 返回 409 `already_decided` 并只读回显；并发由 `pop_hitl` 唯一裁决，
     另一请求 409 `already_claimed`/`already_decided`，不覆盖、不重复审计。
   - Web 返回 200 仅表示决定已写入，CLI 下一轮轮询消费后交付状态才迁移。
3. **合并决定（Q1=A / Q4=A）**：`approve`/`reject` 直接驱动既有
   `MergeExecutor.execute(task_key, action, approver)`；请求必须带 1..500 字 `reason`
   与精确匹配的 `head_sha`，前端要求显式二次确认。
   - 共享 `PostgresMergeStore` 与 GitHub token 是硬前置：内存 MergeStore 返回 503
     `merge_store_unavailable`，`build_github_client()` 抛错返回 503
     `github_not_configured`，均在 executor 之前返回（B4 fail-closed）。
   - 快照/记录的 `state != awaiting_approval` 或 `head_sha` 不一致返回 409
     `stale`/`stale_head_sha`，不调用 executor、不写审计；并发最终由
     `MergeStore.transition` 乐观锁裁决。
   - 结果映射：`merged`/`rejected` → 200；`not_mergeable`/`sha_mismatch`/`forbidden`/
     `refused` → 409 `merge_failed`；`error`/`github_error` → 502；审计失败返回 502
     `audit_failed` + `state_changed:true`，不回滚、不自动重试。
4. **身份与自审批（Q2=B）**：复用既有 `GITHUB_APPROVER_LOGINS` 与
   `HITL_WEB_APPROVER_LABEL`，不新增配置、不改 `app/config.py`。推送在认领前比对
   label 白名单与 `operator_login`；合并预检额外用 `github.get_pr` 读 PR 作者，
   相等返回 409 `self_approval`，读不到作者返回 409 `operator_unverified`。
   两种通道的 `gate="web_token_github_allowlist"`、`identity_verified=false`：部署级
   令牌只证明角色持有者，不证明自然人身份。
5. **审计**：推送写路由级 `log_request`（`guard_action=push_approval_web_*`、
   `hitl_operator=label`，不写令牌）；合并写 `task_audit.record_human_decision(...,
   channel="web", identity_verified=False)` 与路由级 `log_request`（B3-a：`reason`
   只进路由审计，不进 hash-chain 的 `human_decision` 行）。
6. **产品面（Q5=A）**：不纳入 design-preview 三视图/测试台默认值。
   `/dashboard/product/approvals` 的待审批行按状态展示推送/合并按钮；两套对话框
   原因必填、令牌 `type=password` 仅存内存并在 `finally` 清空，不写
   localStorage/sessionStorage/日志；合并框展示远端不可回滚警告与 `head_sha`；
   页面口径写明 Web 身份与领域层 channel 硬编码限制。无侧车/过期/非 live 的推送行
   与 merge 非 awaiting 行不显示写按钮。
7. **证据卡**：`scripts/verify_approval_execution.py` 一条命令产出
   `report.json/report.md/summary.txt`；fixture 段（`criterion-control`）在临时目录
   与假存储/fake MergeStore/fake GitHub 上覆盖 AC1–AC9，live 段只读真实
   `--run-dir/--log-dir` 并以文件集合 + size + mtime 前后对照断言零写；无参数时
   live 标 skipped。报告绑定 `git.head` 与 `git.status_short`、已知限制、判据级
   got/expected，且自检不含令牌/口令。

## 已知限制（未在本期修复，如实登记）

- **B1-a**：`feishu_approval.py` 未改；Web 推送 decision payload 的 `channel=web`，
  但 `FeishuPushApprovalPort` 返回的 `ChangeApproval.channel` 与交付生命周期审计
  `channel` 仍硬编码为 `feishu`（`identity_verified=true` 的领域现状）。Web 通道
  只在 decision payload 与路由级审计中体现。
- **B3-a**：合并 `reason` 不进入 `human_decision` hash-chain 行，仅在路由级
  `log_request` 审计中（截断 200 字）。
- **B4**：无共享 PostgresMergeStore / GitHub token 时合并始终 503 fail-closed；
  推送依赖共享 Redis 与 CLI 轮询，Web 200 不代表运行已迁移。
- **B5**：POST 白名单为三个；不改 P1 冻结文件。

## 后果

- Web 获得可审计的推送/合并决定入口，但没有任何新表、迁移、依赖或前端框架；
  交付领域与认证中间件零改动。
- 远端合并写不可回滚；页面与契约均明确提示。并发/重复请求由既有领域原语与
  乐观锁兜底，Web 路由只做前置校验与错误映射。
- 真实写路径验证只在临时目录与 fake 依赖中执行；部署 live 段保持只读，不制造
  或演示真实合并。
