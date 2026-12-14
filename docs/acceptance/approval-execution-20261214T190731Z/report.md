# W-P2 审批执行面 · 证据卡

- 生成时刻：2026-12-14T20:07:10.765664+00:00
- git.head：`136a33c8d71a884708d30432e1c8bb69539c151e`
- git.status_short：`(clean)`
- 判定：**pass**
- 判据：31/31 passed
- secret_leak_check：`{"ok": true, "expected": true}`

## 判据级对照

| 判据 | 段 | 结果 | got | expected |
| --- | --- | --- | --- | --- |
| AC1_auth_matrix_push | criterion-control | ✅ | `{"no_basic": 401, "no_header": 403, "wrong": 403, "unset": 503, "insecure_bypass": 403}` | `{"no_basic": 401, "no_header": 403, "wrong": 403, "unset": 503, "insecure_bypass": 403}` |
| AC1_auth_no_side_effects_push | criterion-control | ✅ | `{"writes": 0, "audit": 0, "hitl_present": true}` | `{"writes": 0, "audit": 0, "hitl_present": true}` |
| AC2_push_invalid_400_no_side_effects | criterion-control | ✅ | `{"statuses": [400, 400, 400, 400], "writes": 0, "audit": 0}` | `{"statuses": [400, 400, 400, 400], "writes": 0, "audit": 0}` |
| AC3_push_decision_shape_and_ttl | criterion-control | ✅ | `{"status": 200, "decision": {"decision": "approve", "approver": "approver", "channel": "web", "identity_verified": false, "gate": "web_token_github_allowlist", "bundle_hash": "5a3ca8ee73624f6dcec98b465234b3fd99b30362faf3255999ccc6e86a667269", "reason": "looks good"}, "ttls": [90], "hitl_claimed": true, "sidecar_unchanged": true}` | `{"status": 200, "decision": {"decision": "approve", "approver": "approver", "channel": "web", "identity_verified": false, "gate": "web_token_github_allowlist", "bundle_hash": "5a3ca8ee73624f6dcec98b465234b3fd99b30362faf3255999ccc6e86a667269", "reason": "looks good"}, "ttls": [90], "hitl_claimed": true, "sidecar_unchanged": true}` |
| AC6_push_route_audit_and_no_token | criterion-control | ✅ | `{"rows": 1, "guard_action": "push_approval_web_approve", "token_absent": true}` | `{"rows": 1, "guard_action": "push_approval_web_approve", "token_absent": true}` |
| AC6_cli_consumes_and_known_channel_limitation | criterion-control | ✅ | `{"approval_present": true, "approver": "approver", "bundle_hash_matches": true, "domain_channel": "feishu", "sidecar_cleared": true}` | `{"approval_present": true, "approver": "approver", "bundle_hash_matches": true, "domain_channel": "feishu (B1-a known limitation)", "sidecar_cleared": true}` |
| AC3_bundle_mismatch_policy_reject_409 | criterion-control | ✅ | `{"status": 409, "error": "bundle_mismatch", "decision": {"decision": "reject", "approver": "approver", "channel": "web", "identity_verified": false, "gate": "web_token_github_allowlist", "bundle_hash": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc", "reason": "bundle_mismatch"}, "guard_action": "push_approval_web_bundle_mismatch"}` | `{"status": 409, "error": "bundle_mismatch", "decision": "reject/bundle_mismatch/web", "guard_action": "push_approval_web_bundle_mismatch"}` |
| AC3_expired_410_no_claim_no_audit | criterion-control | ✅ | `{"status": 410, "error": "expired", "hitl_present": true, "writes": 0, "audit": 0}` | `{"status": 410, "error": "expired", "hitl_present": true, "writes": 0, "audit": 0}` |
| AC5_push_identity_gates_no_claim | criterion-control | ✅ | `{"allowlist": [403, "approver_not_allowlisted"], "self": [409, "self_approval"], "operator": [409, "operator_unverified"], "writes": 0, "audit": 0}` | `{"allowlist": [403, "approver_not_allowlisted"], "self": [409, "self_approval"], "operator": [409, "operator_unverified"], "writes": 0, "audit": 0}` |
| AC3_storage_unavailable_503_no_claim | criterion-control | ✅ | `{"status": 503, "error": "storage_unavailable", "hitl_present": true, "writes": 0, "audit": 0}` | `{"status": 503, "error": "storage_unavailable", "hitl_present": true, "writes": 0, "audit": 0}` |
| AC4_already_decided_echo_single_write | criterion-control | ✅ | `{"statuses": [200, 409], "error": "already_decided", "existing": {"decision": "approve", "approver": "approver", "channel": "web", "gate": "web_token_github_allowlist"}, "writes": 1, "audit": 1}` | `{"statuses": [200, 409], "error": "already_decided", "existing": {"decision": "approve", "approver": "approver", "channel": "web", "gate": "web_token_github_allowlist"}, "writes": 1, "audit": 1}` |
| AC4_concurrent_claim_single_write | criterion-control | ✅ | `{"statuses": [200, 409], "writes": 1, "audit": 1}` | `{"statuses": [200, 409], "writes": 1, "audit": 1}` |
| AC1_auth_matrix_merge | criterion-control | ✅ | `{"no_basic": 401, "no_header": 403, "wrong": 403, "unset": 503, "insecure_bypass": 403}` | `{"no_basic": 401, "no_header": 403, "wrong": 403, "unset": 503, "insecure_bypass": 403}` |
| AC1_auth_no_side_effects_merge | criterion-control | ✅ | `{"merge_calls": 0, "audit": 0, "state": "awaiting_approval"}` | `{"merge_calls": 0, "audit": 0, "state": "awaiting_approval"}` |
| AC2_AC9_merge_invalid_400_no_side_effects | criterion-control | ✅ | `{"statuses": [400, 400, 400, 400], "merge_calls": 0, "audit": 0, "state": "awaiting_approval"}` | `{"statuses": [400, 400, 400, 400], "merge_calls": 0, "audit": 0, "state": "awaiting_approval"}` |
| AC7_merge_approve_success_and_audit | criterion-control | ✅ | `{"status": 200, "body_status": "merged", "record_state": "merged", "approver": "approver", "merged_sha": "ffffffffffffffffffffffffffffffffffffffff", "run_state": "merged", "human_rows": 1, "human_channel": "web", "human_identity_verified": false, "reason_not_in_human": true, "route_rows": 1, "token_absent": true}` | `{"status": 200, "body_status": "merged", "record_state": "merged", "approver": "approver", "merged_sha": "ffffffffffffffffffffffffffffffffffffffff", "run_state": "merged", "human_rows": 1, "human_channel": "web", "human_identity_verified": false, "reason_not_in_human": true, "route_rows": 1, "token_absent": true}` |
| AC7_merge_reject_no_merge_and_audit | criterion-control | ✅ | `{"status": 200, "body_status": "rejected", "merge_calls": 0, "record_state": "rejected", "human_rows": 1, "human_decision": "reject", "human_channel": "web"}` | `{"status": 200, "body_status": "rejected", "merge_calls": 0, "record_state": "rejected", "human_rows": 1, "human_decision": "reject", "human_channel": "web"}` |
| AC8_AC9_merge_outcome_not_mergeable | criterion-control | ✅ | `{"status": 409, "error": "merge_failed", "outcome_status": "not_mergeable", "record_state": "failed", "human_rows": 1}` | `{"status": 409, "error": "merge_failed", "outcome_status": "not_mergeable", "record_state": "failed", "human_rows": 1}` |
| AC8_AC9_merge_outcome_sha_mismatch | criterion-control | ✅ | `{"status": 409, "error": "merge_failed", "outcome_status": "sha_mismatch", "record_state": "failed", "human_rows": 1}` | `{"status": 409, "error": "merge_failed", "outcome_status": "sha_mismatch", "record_state": "failed", "human_rows": 1}` |
| AC8_AC9_merge_outcome_forbidden | criterion-control | ✅ | `{"status": 409, "error": "merge_failed", "outcome_status": "forbidden", "record_state": "failed", "human_rows": 1}` | `{"status": 409, "error": "merge_failed", "outcome_status": "forbidden", "record_state": "failed", "human_rows": 1}` |
| AC8_AC9_merge_outcome_refused | criterion-control | ✅ | `{"status": 409, "error": "merge_failed", "outcome_status": "refused", "record_state": "failed", "human_rows": 1}` | `{"status": 409, "error": "merge_failed", "outcome_status": "refused", "record_state": "failed", "human_rows": 1}` |
| AC8_merge_get_pr_error_502_github_error | criterion-control | ✅ | `{"status": 502, "error": "github_error", "record_state": "failed", "merge_calls": 0, "human_rows": 1}` | `{"status": 502, "error": "github_error", "record_state": "failed", "merge_calls": 0, "human_rows": 1}` |
| AC8_AC2_stale_state_409_no_audit | criterion-control | ✅ | `{"status": 409, "error": "stale", "state": "rejected", "merge_calls": 0, "audit": 0}` | `{"status": 409, "error": "stale", "state": "rejected", "merge_calls": 0, "audit": 0}` |
| AC2_AC8_stale_head_sha_409_no_audit | criterion-control | ✅ | `{"status": 409, "error": "stale_head_sha", "merge_calls": 0, "audit": 0, "state": "awaiting_approval"}` | `{"status": 409, "error": "stale_head_sha", "merge_calls": 0, "audit": 0, "state": "awaiting_approval"}` |
| AC8_prechecks_fail_closed | criterion-control | ✅ | `{"store": [503, "merge_store_unavailable"], "github": [503, "github_not_configured"], "state": "awaiting_approval", "merge_calls": 0, "audit": 0}` | `{"store": [503, "merge_store_unavailable"], "github": [503, "github_not_configured"], "state": "awaiting_approval", "merge_calls": 0, "audit": 0}` |
| AC5_merge_self_approval_precheck_409 | criterion-control | ✅ | `{"status": 409, "error": "self_approval", "merge_calls": 0, "state": "awaiting_approval", "audit": 0}` | `{"status": 409, "error": "self_approval", "merge_calls": 0, "state": "awaiting_approval", "audit": 0}` |
| AC9_merge_audit_failure_502_state_changed | criterion-control | ✅ | `{"status": 502, "error": "audit_failed", "state_changed": true, "record_state": "merged", "merge_calls": 1}` | `{"status": 502, "error": "audit_failed", "state_changed": true, "record_state": "merged", "merge_calls": 1}` |
| AC10_page_dialogs_buttons_and_copy | criterion-control | ✅ | `{"status": 200, "push_dialog": true, "merge_dialog": true, "push_buttons": true, "merge_buttons": true, "limit_copy": true, "old_copy_absent": true, "no_cdn": true}` | `{"status": 200, "push_dialog": true, "merge_dialog": true, "push_buttons": true, "merge_buttons": true, "limit_copy": true, "old_copy_absent": true, "no_cdn": true}` |
| AC10_js_token_memory_only_and_no_new_timer | criterion-control | ✅ | `{"no_storage": true, "clears_tokens": true, "endpoints": true, "setInterval_literals": 1}` | `{"no_storage": true, "clears_tokens": true, "endpoints": true, "setInterval_literals": 1}` |
| AC11_post_whitelist_exactly_three | criterion-control | ✅ | `{"posts": ["/dashboard/api/product/runs/{run_id}/abandon", "/dashboard/api/product/runs/{run_id}/merge-decision", "/dashboard/api/product/runs/{run_id}/push-decision"], "gets_count": 7}` | `{"posts": ["/dashboard/api/product/runs/{run_id}/abandon", "/dashboard/api/product/runs/{run_id}/merge-decision", "/dashboard/api/product/runs/{run_id}/push-decision"], "gets_count": 7}` |
| AC13_live_zero_writes | live | ✅ | `"unchanged"` | `"unchanged"` |

## live 读数（只读）

- run_dir：`D:\HermesData\moa-gateway\data\delivery-runs`
- log_dir：`D:\HermesData\moa-gateway\logs`
- pending：`{"push": 0, "merge": 0, "total": 0}`
- queue：`{"count": 0, "push_count": 0, "merge_count": 0}`
- sidecar_count：`0`
- source：`{"run_dir": "D:\\HermesData\\moa-gateway\\data\\delivery-runs", "log_dir": "D:\\HermesData\\moa-gateway\\logs", "run_status": "ok", "audit_status": "partial", "run_records": 242, "run_unreadable": 0, "runs_without_audit": 30, "audit_files": 41, "audit_last_event_at": "2026-11-27T19:34:22.677223+00:00"}`
- data_as_of：`2026-11-28T16:36:29.357346+00:00`
- files_compared：`{"run_dir": 278, "log_dir": 85}`
- note：live 段只读真实目录（文件集合 + size + mtime_ns 前后对照），不写 Redis、不调 GitHub、不执行任何决定/合并。

## 已知限制

- B1-a：Web 推送决定 payload 的 channel=web、identity_verified=false；但领域层 FeishuPushApprovalPort 返回的 ChangeApproval.channel 与交付生命周期审计仍硬编码为 feishu / identity_verified=true，本次未改交付领域文件。
- B1-a：Web 通道使用部署级令牌 + HITL_WEB_APPROVER_LABEL + GITHUB_APPROVER_LOGINS 白名单，无法证明自然人身份（identity_verified=false），自审批仅按 GitHub login label 比对。
- B3-a：合并决定的 reason 只进入路由级 log_request 审计（截断 200 字）；hash-chain 的 human_decision 行不含 reason（不改 task_audit 领域接口）。
- B4：合并执行要求共享 PostgresMergeStore 与可用 GitHub token；缺失时始终 503 fail-closed（merge_store_unavailable / github_not_configured）。
- B4：推送决定复用 CLI 侧车与共享 Redis；Web 返回 200 仅表示 decision 已写入，需 CLI 在有效期内轮询消费；无共享存储返回 503，过期侧车返回 410。
- B5：/dashboard/api/product/* 的 POST 白名单精确为 abandon + push-decision + merge-decision 三个；其余路径保持 405。
- live 部署可能当前无 pending（pending=0、侧车=0）；写路径真实验证只在临时目录 + 假存储/假 GitHub 的 fixture 段完成，不触碰生产 Redis / GitHub。

## 边界

- fixture 段全部在临时目录 + 假存储 / fake PostgresMergeStore / fake GitHub 执行，标 `criterion-control`。
- live 段只读真实目录并对照文件集合/size/mtime_ns，零写、不写 Redis、不调 GitHub、不执行决定或合并。
- 本报告不含 token、口令或 .env 内容（已做序列化自检）。
