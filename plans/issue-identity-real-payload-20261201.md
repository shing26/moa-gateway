# 契约：issue / issue_comment 身份解析适配真实载荷（2026-12-01）

任务 id：`issue-identity-real-payload-20261201`

## 0. 缺陷

P0-B 的 issue 通道在**真实** GitHub 投递上返回 400，一张卡都发不出去。

`app/routes/github_delivery.py` 的 `_issue_identity`：

```python
number = int(body.get("number") or 0)
```

真实载荷里没有顶层 `number`：

| 事件 | 顶层 `number` | 编号位置 |
|---|---|---|
| `pull_request` | 有 | `body.number` |
| `issues` | **无** | `body.issue.number` |
| `issue_comment` | **无** | `body.issue.number` |

单测用的是合成载荷 `{"action": "opened", "number": 42}`，所以 22 条 issue 用例全绿，
真实事件 100% 400。2026-12-01 20:16:01Z 的真实投递已证实：`issues/opened` → 400，
日志 `issues payload missing repo/number (action=opened)`。

连带影响：`_record_received`（同文件第 100 行）也用 `body.get("number")`，
所以 `DELIVERY_LAST_RECEIVED_KEY` 里记录的 number 恒为 0，观测数据不可信。

## 1. 判定

编号取 `body.number`，缺失时回退 `body.issue.number`。这是**唯一**缺陷点；
`issue.title` / `issue.html_url` / `issue.body` / `comment.html_url` / `sender.login`
等字段的读法已与真实载荷一致，不动。

**不改**分流顺序：`_handle_issue_comment` 里 `_issue_identity` 仍在 PR 过滤之前。
修复后 PR 评论的 `issue.number` 能正常解析，随后被 `issue.pull_request` 过滤拦下，
行为正确；调整顺序属额外的防御性重构，不在本契约范围。

## 2. Allowed paths

```
app/routes/github_delivery.py
tests/unit/test_github_delivery_webhook.py
plans/issue-identity-real-payload-20261201.md
```

**Forbidden（改动即验收失败）**：

- 改、删、弱化任何既有断言
- 改 webhook 订阅（`gh api -X PATCH .../hooks/714345144`）
- 改 `.env` 任何值
- 重启 gateway / merge worker
- 动 `merge_store`、`MergeAction`、合并状态机
- 为 `pull_request_review` 增加处理分支（P1 范围）
- 跳测试不记录、关 lint/typecheck 消警

## 3. Acceptance criteria

| # | 条件 |
|---|---|
| A1 | `issues` + `opened`，真实形状（无顶层 `number`，`issue.number` 存在）→ **202** `{"card":"queued"}` |
| A2 | `issues` + `closed`，真实形状 → **202** |
| A3 | `issue_comment` + `created`（issue 上），真实形状 → **202** |
| A4 | `issue_comment` + `created`（PR 上，`issue.pull_request` 非空，无顶层 `number`）→ **200 ignored**，日志含 `skip issue_comment on pull request` |
| A5 | 畸形载荷（`number="abc"` 且 `issue` 无 `number`）→ 仍 **400**，与改前一致 |
| A6 | `_record_received` 在无顶层 `number` 时记录 `issue.number`，不再是 0 |
| A7 | 既有 22 条 issue/comment 用例**一字未改**且全部通过 |
| A8 | 全量 `tests/unit` 不少于基线 **2677 passed / 6 skipped** |

A1–A4、A6 必须是**新增**用例，载荷形状照抄 GitHub 真实事件（顶层只有
`action` / `issue` / `comment` / `repository` / `sender`）。

## 4. Verification commands

```powershell
# V1 定向
.venv\Scripts\python.exe -m pytest tests/unit/test_github_delivery_webhook.py -q

# V2 全量回归（基线 2677 passed, 6 skipped）
.venv\Scripts\python.exe -m pytest tests/unit -q

# V3 lint
.venv\Scripts\python.exe -m ruff check app/routes/github_delivery.py tests/unit/test_github_delivery_webhook.py

# V4 死代码（仓库 ruff 忽略 F401/F841，必须 --isolated 单独查）
.venv\Scripts\python.exe -m ruff check --isolated --select F401,F841 app/routes/github_delivery.py
```

## 5. 证据与流程

- 证据绑定 HEAD SHA + `git status --short`
- 独立 `verifier` 子代理亲自重跑 V1–V4，实现方贴的日志与自评不构成证据
- owner 书面签收后才 push / 开 PR
- 部署验证（redeliver 或制造新事件）由 Cd 在合并部署后执行，不计入本契约的验收条件
