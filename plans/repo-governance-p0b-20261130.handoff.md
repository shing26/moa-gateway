# 交接卡：P0-B 事件分流 + issue 卡片（已冻结规格，派发实现）

- **日期**：2026-11-30
- **基线**：`7d901af`（`origin/main`，PR #186 合并后）；worktree
  `D:\HermesData\moa-gateway\.worktrees\repo-governance-p0b-20261130`，
  分支 `codex/repo-governance-p0b-20261130`。
- **唯一规格源**：`plans/repo-governance-p0b-20261130.md`（已冻结，本卡不复述
  全部字段；冲突时以规格文件为准）。
- **角色**：你是 Implementer。本会话（Claude）只做冻结与事后审计，不兼任裁决。
  完成后由**全新会话的独立 Verifier** 重跑验收；合并需所有者书面签收。

---

## 实现任务（按序）

1. **`app/routes/github_delivery.py`**
   - 保留 P0-A 的 C3 护栏现状：头缺失仍按 `pull_request`（既有 14 条用例零改动
     通过）；`check_suite`/未知事件仍 200 ignored。
   - 在 `:159-166` 的护栏之后新增分流：`issues` 的
     `opened/reopened/closed`、`issue_comment` 的 `created` 交给新 handler；
     其余 action 一律 200 `{"status":"ignored"}`，**不 claim、不写卡**。
   - 新 handler 沿用 D3 姿态：先记录 received（既有 `_record_received`），
     claim 成功后把发卡加入 `BackgroundTasks`，同步返回 202 `{"card":"queued"}`。
     claim 为 False 返回 200 `{"status":"idempotent"}`。
   - 身份校验仅 `repository.full_name` 与 `number`；缺失才 400（规格 §5）。
   - **不得**给 issue 事件建 `MergeRecord` 或调用 merge 状态机任何方法。

2. **`app/channels/feishu_cards.py`**
   - 新增 `issue_event` 到 `_HITL_TITLES` / `_HITL_TEMPLATES` /
     `_HITL_OUTPUT_LABELS` / `_NO_ACTION_KINDS` / `_TEXT_BODY_KINDS`
     （现状见 `:14-70`）。**必须**进 `_NO_ACTION_KINDS`，否则渲染按钮＝承诺
     一个点了必然失效的动作。不得改动任何既有 kind 的映射。

3. **`apps/code_review_pipeline/notifications/merge_notifier.py`**
   - 新增 `send_issue_event_card`，与 `send_pr_opened_card`（`:326-387`）同构。
   - 正文行字段名与顺序**逐字**按规格 §4；`issue_comment` 首行用 `评论:`。
   - 正文截断 500 字符 + `…`；不显示 `代理` / `意图` / `追踪` / 代码围栏。
   - 走 `card_sender.send_card(card)`，**不要**用 `send_card_with_id`。
   - 无 channel / 无 sender 时只告警返回 False，不抛异常、不阻塞 webhook。

4. **`apps/code_review_pipeline/reconcile.py`**
   - **只新增** `issue_card_claim_key(repo, number, event_id, kind="issue_event")`
     一个 helper（规格 §7），复用 `CARD_CLAIM_PREFIX`。不改既有 claim/release/
     内存闸/F7 逻辑，不动对账流程。

5. **测试**（新增用例，不删改既有断言）
   - `tests/unit/test_github_delivery_webhook.py`：规格 B1/B2/B5/B6/B7/B8。
   - `tests/unit/test_feishu_cards.py`：规格 B3（无按钮、五处映射）。
   - `tests/unit/test_merge_notifier.py`：规格 B4（字段名、截断、无内部元数据）。
   - `tests/unit/test_reconcile.py`：**只新增** §7 helper 的用例。
   - 每个测试自己 stub claim/sender，不写真实 Redis；conftest 已隔离
     `GOVERNANCE_REPOS`，不要改 conftest。

---

## 允许路径（严格）

```
app/routes/github_delivery.py
app/channels/feishu_cards.py
apps/code_review_pipeline/notifications/merge_notifier.py
apps/code_review_pipeline/reconcile.py        ← 只允许新增 §7 helper
tests/unit/test_github_delivery_webhook.py
tests/unit/test_feishu_cards.py
tests/unit/test_merge_notifier.py
tests/unit/test_reconcile.py                  ← 只允许新增 §7 helper 用例
plans/repo-governance-p0b-20261130.handoff.md
```

**禁止**（任一发生即验收失败）：

- 碰 `merge_state.py` / `merge_store.py` / `merge_poller.py` / `schema.sql` /
  `app/merge_worker.py` / `app/routes/feishu.py` / `app/config.py` / `app/cli.py` /
  `.env.template` / 任何依赖文件。
- 改/删/弱化任何既有断言；新增 skip/xfail；关 lint/typecheck；新增依赖。
- `except Exception: pass` 吞异常（展示层告警降级除外，必须 `logger.warning`）。
- 改 P0-A 的 PR 路径行为、C1–C11 语义、F6/F7/F8 已验逻辑。
- 改 GitHub webhook 订阅（O4，部署后运维动作，**本轮禁止**）。

---

## 验证（原样贴输出，含失败；最多两轮，仍红就停，**不要改断言追绿**）

```powershell
$py = 'D:\HermesData\moa-gateway\.venv\Scripts\python.exe'
$env:PYTHONPATH='.'

# V1 定向
& $py -m pytest tests/unit/test_github_delivery_webhook.py `
    tests/unit/test_feishu_cards.py tests/unit/test_merge_notifier.py `
    tests/unit/test_reconcile.py -q

# V2 全量（基线 2617 passed / 6 skipped，只许涨不许跌，skipped 必须仍为 6）
& $py -m pytest tests/unit -q

# V3 lint
& $py -m ruff check .

# V4 死代码（仓库 ruff 忽略 F401/F841，必须 --isolated 单独查）
& $py -m ruff check --isolated --select F401,F841 `
    app/routes/github_delivery.py app/channels/feishu_cards.py `
    apps/code_review_pipeline/notifications/merge_notifier.py `
    apps/code_review_pipeline/reconcile.py
```

注意：V2 约 10 分钟，耐心等它跑完；不要因为长时间无输出就中断或改断言。

---

## 交付物

- 新 commit SHA（在本分支追加，**不要** force-push、不要改基线 `7d901af`）。
- `git status --short`（工作区只剩 plan/handoff 文件）。
- V1–V4 原始输出（含 pass/fail 计数与退出码）。
- 每个缺陷/功能改在哪一行、为什么这样改。
- 明确说明：是否新增了任何既有断言的修改（应为「无」）；是否有越界文件（应为「无」）。

## 回问条件（遇到就停，不要自行决策）

- 需要动禁止路径里的任何文件；
- 规格 §4 的字段在 GitHub 真实载荷里取不到，且你觉得必须换字段名；
- claim/bot 判定与既有语义冲突；
- 验证两轮仍失败；
- 发现需要改动既有断言。
