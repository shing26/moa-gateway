# W-P1 审批与交付运营中心 · 证据卡

- 生成时刻：2026-12-09T19:54:23.993722+00:00
- git.head：`d2d7394df7310842611addc9170946c40976176c`
- git.status_short：`M app/rendering/dashboard_html.py
 M app/rendering/product_html.py
 M app/routes/product_surface.py
 M app/schemas/product_surface.py
 M app/services/product_surface.py
 M app/static/dashboard.css
 M app/static/dashboard.js
 M tests/unit/test_dashboard_product_surface.py
?? app/services/approval_metrics.py
?? docs/acceptance/w-p1-approval-center-live.md
?? docs/adr/adr-045-approval-operations-center.md
?? scripts/verify_approval_center.py
?? tests/unit/test_approval_abandon_api.py
?? tests/unit/test_approval_metrics.py`
- 判定：**pass**

## 判据级对照

| 判据 | 段 | 结果 | got | expected |
| --- | --- | --- | --- | --- |
| http_summary_200 | criterion-control | ✅ | 200 | 200 |
| http_approvals_200 | criterion-control | ✅ | 200 | 200 |
| AC2_identity | criterion-control | ✅ | 4 | 4 |
| AC2_pass_rate_denominator | criterion-control | ✅ | 0.5 | 0.5 |
| AC3_samples_only_decisions | criterion-control | ✅ | 2 | 2 |
| AC3_latency_excludes_sweep | criterion-control | ✅ | {'p50': 50.0, 'p90': 100.0, 'samples': 2} | {'p50': 50.0, 'p90': 100.0} |
| AC4_runs_in_window | criterion-control | ✅ | 8 | 7 |
| AC4_unknown_not_live | criterion-control | ✅ | {'live': 1, 'stale': 1, 'unknown': 1, 'total': 3} | live=1 stale=1 unknown>=1 |
| AC4_retries | criterion-control | ✅ | 1 | 1 |
| AC5_approvals_desc | criterion-control | ✅ | 7 | descending |
| AC5_operator_missing_recorded | criterion-control | ✅ | 未记录 | 未记录 |
| AC2_live_identity | live | ✅ | 51 | 51 |
| AC1_run_records_match | live | ✅ | 242 | >=1 |

## live 读数

- run_dir：`D:/HermesData/moa-gateway/data/delivery-runs`
- log_dir：`D:/HermesData/moa-gateway/logs`
- source：`{"run_dir": "D:/HermesData/moa-gateway/data/delivery-runs", "log_dir": "D:/HermesData/moa-gateway/logs", "run_status": "ok", "audit_status": "partial", "run_records": 242, "run_unreadable": 0, "runs_without_audit": 30, "audit_files": 41, "audit_last_event_at": "2026-11-27T19:34:22.677223+00:00"}`
- pending：`{"push": 0, "merge": 0, "total": 0}`
- approval：`{"requests": 51, "approved": 5, "rejected": 4, "expired": 22, "abandoned": 0, "unresolved": 20, "pass_rate": 0.556, "expiry_rate": 0.431, "latency_seconds": {"p50": 98.2, "p90": 36273.6, "samples": 9}}`
- runs：`{"total_in_window": 184, "by_state": {"abandoned": 73, "budget_exhausted": 23, "failed": 9, "merged": 5, "needs_human": 44, "rejected": 30}, "failure_codes": [{"code": "abandoned", "count": 73}, {"code": "infra_error", "count": 31}, {"code": "approval_timed_out", "count": 22}, {"code": "verify_failed", "count": 21}, {"code": "approval_rejected", "count": 8}, {"code": "no_changes", "count": 1}], "success_rate": 0.045, "in_flight": {"live": 0, "stale": 0, "unknown": 0, "total": 0}, "retries": {"total": 1, "merged": 0}}`
- merge_approval：`{"requests": 6, "approved": 6, "rejected": 0, "voided": 0, "unresolved": 0, "latency_seconds": {"p50": 87.6, "p90": 12378.7, "samples": 6}}`
- data_as_of：`2026-11-28T16:36:29.357346+00:00`

## 边界

- live 段只读，不做任何写操作（真实 run 绝不 abandon）。
- fixture 段标 `criterion-control`，全部在临时目录构造，不触碰生产数据。
- 审批时延只含人工决定；过期清扫（stale_push_approval_expired）明确排除。
- 本报告不含 token、口令或 .env 内容。
