# 契约：issue_comment 的 PR 评论过滤（2026-12-01）

- 任务 id：`issue-comment-pr-filter-20261201`
- 分支：`shing26/issue-comment-pr-filter`
- 前置：`origin/main` = `fc50192`
- 判定：走验收链路。改动 webhook 事件分流（对外接口的输入语义），属业务逻辑。

## 1. 目标

在 `issue_comment` 处理路径上增加一个判定：**该评论挂在 Pull Request 上时，跳过**
（不 claim、不发卡、记日志），返回 `200 {"status": "ignored"}`。issue 上的评论行为完全不变。

## 2. Allowed paths

只允许改这三个文件：

- `app/routes/github_delivery.py`
- `tests/unit/test_github_delivery_webhook.py`
- `plans/issue-comment-pr-filter-20261201.md`（本契约）

## 3. 明确不做

- **不改** `_handle_issue_event`（`issues` 事件）。GitHub 的 `issues` 事件不会为 PR 触发，无需防御。
- **不改** merge 状态机、`merge_store`、`MergeAction`、`notifier`、`feishu_cards.py`。
- **不改** `_is_bot_comment` 的既有逻辑与判定顺序语义。
- **不改** webhook 订阅本身（那是部署动作 O4，由 Cd 做，不在本次代码范围）。
- **不改** `app/main.py`、`app/channels/**`、`scripts/**`、`apps/**`、`.github/**`、README、依赖。
- 不新增端点、不改鉴权、不改 CLAUDE/AGENTS/README。

## 4. 实现要求

1. **判定依据**：GitHub 在 PR 上的评论事件里，`issue` 对象带 `pull_request` 字段（非空对象）。判据就是 `body["issue"]["pull_request"]` 存在且为真值。
2. **位置**：在 `_handle_issue_comment` 里，`repo/number` 校验（400 分支）之后、`_is_bot_comment` 之前。理由：这不是「谁的评论」的问题，是「这条事件根本不归我们管」。
3. **行为**：命中即 `logger.info` 记录 `repo`、`number`、`delivery_id`，然后 `return JSONResponse({"status": "ignored"}, status_code=200)`。**不得** claim、**不得** `background_tasks.add_task`。
4. **健壮性**：`issue` 缺失或不是 dict 时不得抛异常（沿用现有防御写法）。
5. **测试**（加在 `tests/unit/test_github_delivery_webhook.py`）：
   - PR 评论（`issue.pull_request` 存在）→ 200 `{"status":"ignored"}`，`notifier.issue_events == []`，`state.claimed == set()`。
   - issue 评论（无 `pull_request`）→ 仍是 202 `{"card":"queued"}`（既有用例已覆盖，不要改它）。
   - 至少一条断言证明 PR 评论**没有** claim。

## 5. 验证命令

```bash
python -m pytest tests/unit/test_github_delivery_webhook.py tests/unit/test_github_webhook_e2e.py tests/unit/test_feishu_cards.py -q
python -m ruff check app/routes app/channels
git diff --check origin/main
git status --short
```

基线：改动前先跑一次上面第一条，记录 passed 数，改后不得低于基线，且新增用例要通过。

## 6. Forbidden

- 改/删/弱化任何既有断言换通过。
- 跳过测试不记录。
- 关 lint/typecheck 消警。
- 自行宣布通过；通过与否由独立 Verifier 重跑判定。
- 顺手重构、顺手改名、顺手格式化无关行。

## 7. 交付

- 提交在独立 worktree 的独立分支上，**不 push、不开 PR、不合并**。
- 报告里给出：`git rev-parse HEAD`、`git status --short`、§5 每条命令的真实输出、新增用例的名字。
- 报告里单独说明：你把 PR 判定放在了哪一行、为什么；以及 `issue` 字段缺失时的行为。

## 8. 签收

owner 人审签收后才 push / 开 PR。合并后由 Cd 部署（pull + restart），再执行 O4 扩订阅，最后 O5 冒烟。
