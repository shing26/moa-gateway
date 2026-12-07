# B6-moa：对话页空状态示例对齐 Web Agent 能力

- 任务：item 135，B6-moa
- 契约：`C:\Users\Shing\AppData\Roaming\orca\chat-scratch\e7cb12d9acb8daa5334f175118ec3ee3\contract-b6-moa-example.md`（v1.1 追加日期修复授权，2026-12-07）
- base：`756bdf22a03deb79871d93caec71b306fe8b0e94`
- 分支 / PR：`shing26/b6-moa-example` / #205

## 目标

Web 对话页空状态曾承诺「检查当前仓库的测试失败原因」，但无 `workspace_path` 的 Web Agent 只有全局工具
`knowledge_search` 与 `current_time`，没有仓库/测试/git 能力。把两处空状态示例改为只依赖这两个工具的任务。

## 改动

1. `app/rendering/dashboard_html.py`：服务端 chat 页空状态示例改为
   「从知识库里找出关于报销流程的文档，并给出引用出处」。
2. `app/static/chat.js`：历史为空时的空状态示例改为同一句。
3. `tests/unit/test_dashboard_product_surface.py`：在既有
   `test_product_pages_render_empty_states` 内扩断言（chat 页与 chat.js 都含新示例、都不含旧句
   「检查当前仓库」）；未新增 `def test_`。
4. 同一文件 `test_evidence_chain_reports_valid_chain` 的夹具日期改为运行期日期（见下）。

## base 既有缺陷与最小修复（契约 v1.1）

`app/services/audit_stats.py::load_audit_entries` 只读取最近 7 天（`date.today() - 6d`），而
`test_evidence_chain_reports_valid_chain` 把审计文件固定写成 `audit-2026-11-30.jsonl`。本地日期进入
2026-12-07 后，11-30 落在窗口外，`event_count` 变为 0，用例失败。

base 复现（`D:/HermesData/moa-gateway/.worktrees/run-main`，HEAD `756bdf2`，无本地 diff）：

```
FAILED tests/unit/test_dashboard_product_surface.py::test_evidence_chain_reports_valid_chain
1 failed in 8.12s
```

CI（PR #205 第一次 run）同样只在此点失败：`1 failed, 2754 passed, 6 skipped`。main 分支保护要求
`test` 检查且 `enforce_admins`，红色无法合并。

最小修复（协调者裁决 (b)）：仅把该用例的文件名与两条 timestamp 改为运行期 `datetime.now(UTC).date()`；
断言、测试意图、app 逻辑与其他测试均未改。`test_evidence_chain_reports_broken_chain` 未改动，且仍通过
（它断言链完整性，不断言 7 天窗口内的事件数）。

## 行为级红

把两处文案临时还原为 base（保留扩展断言）后：

```
$ uv run pytest tests/unit/test_dashboard_product_surface.py::test_product_pages_render_empty_states -q
F
>           assert "检查当前仓库" not in chat.text
E           assert '检查当前仓库' not in '<!DOCTYPE h...>\n</html>\n'
E             '检查当前仓库' is contained here:
E               要完成的任务，例如：检查当前仓库的测试失败原因，给出可复核的修复方案...
FAILED tests/unit/test_dashboard_product_surface.py::test_product_pages_render_empty_states
1 failed in 7.98s
```

恢复新文案后：`1 passed`。

## 门禁（最终树）

- `uv run pytest tests/unit -q`：见提交后全量运行结果。
- `uv run ruff check app tests`：All checks passed!
- `uv run ruff check .`：All checks passed!

## 测试计数

`tests/unit/test_dashboard_product_surface.py` 的 `def test_` 声明数：base 14 → head 14（只扩断言与改夹具日期）。
