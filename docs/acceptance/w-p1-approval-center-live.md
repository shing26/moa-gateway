# W-P1 审批与交付运营中心 · live 边界与读数

- 契约：`plans/w-p1-approval-center.md`（v1.0，冻结）
- 证据卡：`scripts/verify_approval_center.py`；本次证据目录
  `docs/acceptance/approval-center-20261210T113554Z/`（14/14 checks pass，
  报告绑定 `git.head=0a9f3c5` 且 `git.status_short=(clean)`，
  含 4 张截图：live 1280/390、空态、台账筛选）
- ADR：`docs/adr/adr-045-approval-operations-center.md`

## 证据命令（一条命令复现）

```powershell
$env:DELIVERY_RUN_RECORD_DIR = 'D:/HermesData/moa-gateway/data/delivery-runs'
$env:LOG_DIR = 'D:/HermesData/moa-gateway/logs'
uv run python scripts/verify_approval_center.py `
  --run-dir $env:DELIVERY_RUN_RECORD_DIR `
  --log-dir $env:LOG_DIR `
  --window 30d `
  --out "docs/acceptance/approval-center-<UTC时间戳>"
```

退出码 0；产出 `report.json` / `report.md` / `summary.txt`。报告绑定
`git.head` 与 `git.status_short`；live 段**只读**，不做任何写操作。

## 2026-12-10 live 读数（30d 窗口，run_dir/log_dir 为部署真实目录）

| 指标 | 读数 |
| --- | --- |
| run_records / unreadable | 242 / 0 |
| audit_files / last_event_at | 41 / 2026-11-27T19:34:22Z |
| runs_without_audit | 30 |
| audit_status | partial（最后事件早于窗口结束 24h） |
| pending push/merge/total | 0 / 0 / 0 |
| 审批 cohort（推送） | requests 51 · approved 5 · rejected 4 · expired 22 · abandoned 0 · unresolved 20 |
| pass_rate / expiry_rate | 0.556 / 0.431 |
| 审批时延 p50/p90/samples | 98.2 s / 36 273.6 s / 9 |
| 台账 total_in_window | 184（abandoned 73 · needs_human 44 · rejected 30 · budget_exhausted 23 · failed 9 · merged 5） |
| success_rate | 0.045（5 / (5+9+23+30+44)） |
| retries | total 1 · merged 0 |
| 合并审批 | requests 6 · approved 6 · samples 6（契约 §2.7 勘察为 7 条：一条合并请求的
`awaiting_approval` 起点在窗口边界附近，按 `[start, end)` 半开区间与生成时刻差异落在界外；口径一致，读数差异来自窗口推进） |

与契约 AC3 期望逐项一致：requests 51 / approved 5 / rejected 4 / expired 22 /
unresolved 20 / pass_rate 0.556 / expiry_rate 0.431 / latency.samples 9。

## 边界（务必与页面口径说明一起读）

1. **数据陈旧是常态**：run 最新 `updated_at` 2026-11-28、审计最新事件 2026-11-27。
   默认 7d 窗口读数为 0，这是真实事实而非故障；证据卡用 30d。
2. **过期是清扫时间**：`stale_push_approval_expired` 是过期巡检/批量清理的写入时间，
   不是审批截止时间；审批时延只取人工决定（approved/approval_rejected）。
3. **旧事件无操作者**：2026-11-04 之前的 `approved` 事件没有 `approver`/`channel` 字段，
   页面显示「未记录」，不从 run_id/session_id 推断。
4. **审计覆盖不完整**：242 条 run 中 30 条没有任何审计事件；`runs_without_audit`
   如实返回，cohort 的 `unresolved` 因此可能偏高。
5. **合并审批可能滞后**：读端点只读 run 快照的 `merge.transitions` 同步副本，
   不读 Postgres（P1 不把 Dashboard 变成数据库代理）。
6. **心跳存活**：`unknown`（无心跳文件或不可解析）不得当作 `live`；live/stale 由
   心跳年龄与 `DELIVERY_HEARTBEAT_S` 的 3 倍阈值判定。
7. **写端点边界**：唯一写动作 `POST /dashboard/api/product/runs/{run_id}/abandon`；
   需要 `HITL_WEB_APPROVER_TOKEN`（请求头 `X-HITL-Approver-Token`，fail-closed，
   未配置 503；insecure 不绕过）。操作者审计身份来自 `HITL_WEB_APPROVER_LABEL`。
   本文档与验证均只在临时目录执行写操作，**绝不对真实 run abandon**。
8. **凭证不落盘**：`HITL_WEB_APPROVER_TOKEN` / `DASHBOARD_PASSWORD` 只作为环境变量
   或测试 fixture；不写入任何证据文件。
