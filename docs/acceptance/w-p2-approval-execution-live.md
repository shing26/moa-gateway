# W-P2 审批执行面 · live 边界与读数

- 契约：`plans/w-p2-approval-execution.md`（v1.0，冻结；Q1–Q5 = A/B/A/A/A）
- 证据卡：`scripts/verify_approval_execution.py`；本次证据目录
  `docs/acceptance/approval-execution-20261214T190731Z/`
- ADR：`docs/adr/adr-046-approval-execution-channel.md`

## 证据命令（一条命令复现）

```powershell
$env:DELIVERY_RUN_RECORD_DIR = 'D:/HermesData/moa-gateway/data/delivery-runs'
$env:LOG_DIR = 'D:/HermesData/moa-gateway/logs'
uv run python scripts/verify_approval_execution.py `
  --run-dir $env:DELIVERY_RUN_RECORD_DIR `
  --log-dir $env:LOG_DIR `
  --out "docs/acceptance/approval-execution-<UTC时间戳>"
```

退出码 0；产出 `report.json` / `report.md` / `summary.txt`。报告绑定
`git.head` 与 `git.status_short`；fixture 段标 `criterion-control`，live 段**只读**，
以文件集合 + size + mtime_ns 前后对照断言零写，不写 Redis、不调 GitHub、
不执行任何决定或合并。无 `--run-dir/--log-dir` 时 live 段标 `skipped`。

## live 读数（只读）

本次证据目录 `docs/acceptance/approval-execution-20261214T190731Z/` 的
`report.json` / `summary.txt` 绑定 `git.head=1ebc441cb84278725a1bd10d0b4df892f1e7744c`
与 `git.status_short=''`（clean），判定 `pass`（fixture 30/30 + live 1/1 = 31/31）：

| 项 | 读数 |
| --- | --- |
| `run_dir` | `D:/HermesData/moa-gateway/data/delivery-runs` |
| `log_dir` | `D:/HermesData/moa-gateway/logs` |
| `pending` | `{push: 0, merge: 0, total: 0}` |
| `queue` | `{count: 0, push_count: 0, merge_count: 0}` |
| `sidecar_count` | `0` |
| `source` | `run_status=ok`, `audit_status=partial`, `run_records=242`, `run_unreadable=0`, `runs_without_audit=30`, `audit_files=41`, `audit_last_event_at=2026-11-27T19:34:22.677223+00:00` |
| `data_as_of` | `2026-11-28T16:36:29.357346+00:00` |
| `files_compared` | `{run_dir: 278, log_dir: 85}`（前后文件集合 + size + mtime_ns 对照，零写） |
| `AC13_live_zero_writes` | `got == expected`（前后快照一致，真实目录零写） |
| `secret_leak_check` | `{ok: true, expected: true}` |

写路径验证全部在临时目录 + 假存储 / fake PostgresMergeStore / fake GitHub 上完成
（fixture 段，标 `criterion-control`），真实目录只用于只读对照；读数以报告为准。

## 边界（务必与页面口径说明一起读）

1. **真实写路径不在生产目录演示**：推送/合并决定的 200、409、410、502、503 语义
   只在 fixture 临时目录验证；不对真实 `data/delivery-runs`、`logs`、Redis 或
   GitHub 执行任何写操作。
2. **Web 身份不是自然人证明**：`HITL_WEB_APPROVER_TOKEN` 只证明部署级令牌持有者，
   `HITL_WEB_APPROVER_LABEL` 是审计标签；`identity_verified=false`，自审批按
   GitHub login label 大小写不敏感比对，`gate="web_token_github_allowlist"`。
3. **B1-a 已知限制**：Web 推送决定写入 decision key（`channel="web"`），但
   `apps/code_review_pipeline/delivery/feishu_approval.py` 未改，
   `FeishuPushApprovalPort` 返回的 `ChangeApproval.channel` 与交付生命周期审计
   `channel` 仍硬编码为 `feishu`。本限制已写入页面口径与证据卡。
4. **推送决定是异步生效**：Web 返回 200 仅表示 decision 已写入共享 Redis；CLI
   在下一轮轮询消费后才迁移 run 状态并清理侧车。侧车 `expires_at <= now` 返回
   410；共享存储不可用返回 503 `storage_unavailable`；写 decision 失败返回 503
   `decision_write_failed` 且 `claimed:true, written:false`。
5. **合并是远端不可回滚写**：批准直接调用 `MergeExecutor` 触发 GitHub 合并；请求
   必须精确匹配 `head_sha` 且前端显式二次确认；缺共享 PostgresMergeStore 或
   GitHub token 时 503 fail-closed；stale/预检失败不写 `human_decision` 审计；
   审计失败返回 502 `audit_failed` + `state_changed:true`，不回滚、不自动重试。
6. **B3-a 已知限制**：合并 `reason` 只进入路由级 `log_request` 审计（截断 200 字），
   不进入 hash-chain 的 `human_decision` 行。
7. **B5 POST 白名单**：`/dashboard/api/product/*` 仅允许 `abandon`、`push-decision`、
   `merge-decision` 三个 POST，其余路径与既有 GET 语义不回归。
8. **凭证不落盘**：`HITL_WEB_APPROVER_TOKEN` / `DASHBOARD_PASSWORD` 只作环境变量或
   临时 fixture；不写入页面、日志、审计、证据或报告。
