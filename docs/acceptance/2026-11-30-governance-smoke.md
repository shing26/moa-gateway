# 2026-11-30 仓库治理投递冒烟（O5）

本文记录 P0-A 合并后的一次真实 PR 投递冒烟，用于验证 webhook → 飞书卡片 →
审批 → 合并的闭环在公网部署上成立。

## 前置

- `main` 已合并 PR #185（P0-A + F6/F7/F8），merge commit `7f80429`。
- `run-main` 已快进到 `7f80429` 并重启，gateway 与 merge worker 均加载新代码。
- `GOVERNANCE_REPOS=shing26/moa-gateway` 已配置，`/healthz` 的
  `checks.delivery` 为 `ok`，`last_reconcile_at` 持续更新。

## 观察项

| 阶段 | 预期卡片 |
|---|---|
| PR opened | 审批卡（有按钮，含 PR / 仓库 / 提交信息） |
| CI 绿 | 终态或状态更新卡（无按钮或按设计降级） |
| 审批通过 | 终结卡（无按钮，含审批人） |
| PR merged | 终态卡（无按钮，含 PR 与合并结果） |

实际投递结果由运维记录在 §11 的 O5 条目中；本文不预设结论。
