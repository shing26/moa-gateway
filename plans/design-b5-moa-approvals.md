# 契约 — moa 审批队列每行死胡同（P2，冻结 v1.0）

## 基线
仓库 shing26/moa-gateway，base master `a86121447620fb1f10e7be1199710458043161f9`（第四批合并后）。

审计事实：
- `app/rendering/product_html.py` 审批队列行的 Run ID 是 `<td ...>{esc(item["run_id"])}</td>`，纯文本；没有详情/证据链接，没有批准/拒绝动作，只有外部 PR 链接。
- 同文件 DeliveryRun 列表的 Run ID 已是 `<a href="/dashboard/product/runs/{run_id}">`，详情路由存在。
- `app/routes/product_surface.py` 明确本轮只读；批准/拒绝属于写动作，不在本契约内。

## Allowed paths
- `app/rendering/product_html.py`
- `tests/unit/test_dashboard_product_surface.py`（只扩展）
- `plans/design-b5-moa-approvals.md`（契约原样 + 实施记录）

## Acceptance criteria
- **AC1 可进详情**：审批队列每行的 Run ID 渲染为链接到 `/dashboard/product/runs/{run_id}`（href 属性按 URL 安全编码/转义），保留外部 PR 链接；点击后进入现有 Run 详情页（bundle hash、验证命令、退出码可核对）。
- **AC2 不做写动作**：不新增批准/拒绝按钮或写接口；路由仍全部 GET。
- **AC3 边界**：run_id 含空格/斜杠等字符时链接可用且不破 HTML；不存在的 run_id 仍落到现有 404 页；空队列空态不变。
- **AC4 测试**：扩展 `tests/unit/test_dashboard_product_surface.py`：构造审批队列 HTML，断言每行 Run ID 是带正确 href 的锚点、仍含 PR 链接；base 上必须红（纯文本单元格），不是导入级失败。
- **AC5 门禁全绿**（仓库根）：
  ```
  uv run pytest tests/unit -q
  uv run ruff check app tests
  uv run ruff check .
  ```
- **AC6 范围**：diff 只允许上述文件；无新依赖；不改鉴权/路由。

## Forbidden
- 只改文案；新增写审批动作；用 JS 跳转冒充链接；改既有断言换绿；合并、关闭 PR。

## 交付
独立 worktree，从 base 起分支；提交 push 并开 PR 到 main；自持 PR 到 CI 全绿；回报冻结 HEAD、CI、测试数、旧实现红证据、diff 清单。不合并、不关闭。

---

## 实施记录

### 改动面
- `app/rendering/product_html.py`
  - 新增 `_run_detail_link(run_id)`：`href` 先 `urllib.parse.quote(str(run_id), safe="")` 做 URL 编码，再经 `esc()` 做 HTML 转义；锚点文案仍显示 `esc(run_id)` 原文。
  - 审批队列行的 Run ID 单元格从纯文本改为 `_run_detail_link(item["run_id"])`；其余列与外部 PR 链接 `_pr_link` 不变。
  - DeliveryRun 列表（`runs_page`）未改，保持原渲染；未新增任何写动作/按钮，路由未动。
- `tests/unit/test_dashboard_product_surface.py`（只扩展）
  - `test_approval_page_links_run_id_to_detail_page`：真实保存一条待推送审批 run，断言页面含 `href="/dashboard/product/runs/run-push"` 锚点、仍含外部 PR 链接，且该 href 对应的详情页 200 并渲染「验证命令与结果」。
  - `test_approval_run_id_link_encodes_special_characters`：直接用 `approvals_page` 构造含 `run 1/a&b` 的队列 HTML，断言 href 为 `run%201%2Fa%26b`、显示文案为转义原文、PR 链接保留。
  - 既有断言未改。

### AC 映射
- AC1：`_run_detail_link`（`app/rendering/product_html.py`）；审批行引用点；外部 PR 链接保持不变。
- AC2：未新增按钮/写接口；`app/routes/product_surface.py` 零改动，仍全部 `@router.get`。
- AC3：`quote(..., safe="")` 编码空格/斜杠/`&`；`esc()` 转义 HTML；不存在的 run_id 走既有 404 页（既有 `test_run_detail_unknown_returns_not_found` 未动）；空队列空态（既有 `test_product_pages_render_empty_states`）未动。
- AC4：新增 2 条测试；base 纯文本实现上均为断言失败（非导入错误），见下方红证据。
- AC5：见「验证」。
- AC6：`git diff --name-only` 仅含 Allowed paths（外加本设计文档）。

### 红证据（base 实现）
把 `app/rendering/product_html.py` 临时还原到 `a861214` 后运行新增两条测试：

```
FAILED tests/unit/test_dashboard_product_surface.py::test_approval_page_links_run_id_to_detail_page
  assert '<a class="text-link" href="/dashboard/product/runs/run-push">run-push</a>' in '<!DOCTYPE html>...'
FAILED tests/unit/test_dashboard_product_surface.py::test_approval_run_id_link_encodes_special_characters
  assert 'href="/dashboard/product/runs/run%201%2Fa%26b"' in '\n<section ...'
2 failed
```

失败点是断言（单元格为纯文本），不是 `ImportError`/collection error。

### 验证

```
uv run pytest tests/unit -q
uv run ruff check app tests
uv run ruff check .
```

- `uv run pytest tests/unit -q`：`2 failed, 2752 passed, 7 skipped in 2162.22s`。
  两条失败均与本 diff 无关，且在本机可复现为环境/时区问题：
  - `tests/unit/test_bench_harness.py::test_extra_tasks_fail_first_fails_on_the_fix_surface[a746b81]`：子进程 pytest 在临时目录收集时抛 `OSError: [WinError 1450] 系统资源不足`，即本机内存压力导致；单独重跑 `4 passed in 51.82s`。
  - `tests/unit/test_dashboard_product_surface.py::test_evidence_chain_reports_valid_chain`：既有测试写死 `audit-2026-11-30.jsonl`，`load_audit_entries(7)` 按本地日期取 7 天窗口；本机本地时区已到 2026-12-07（UTC 仍为 12-06），窗口起点变为 12-01，文件被过滤导致 `event_count==0`。CI 运行在 UTC，预期恢复；与本次渲染改动无关，且不在 Allowed paths，未修改。
- `uv run ruff check app tests`：All checks passed。
- `uv run ruff check .`：All checks passed。

完整套件中新增两条测试均通过（`test_dashboard_product_surface.py` 本文件 17 passed / 1 个上述既有失败）。
