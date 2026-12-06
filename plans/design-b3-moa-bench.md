# 契约 — moa 内置测试台常规安全配置必然 401（P1，冻结 v1.0）

## 基线
仓库 shing26/moa-gateway，base main `2550a0e51c7fb560e25e8a4020d44f0855bf66fa`（2026-12-06）。

审计事实：
- `app/static/dashboard.js:555-559` 测试台直接 `fetch('/webhook/feishu', {method:'POST'})`，不带头；`app/static/` 任何地方都不设 `X-Gateway-Token`。
- `app/middleware/auth.py:127-132`：`/webhook` 前缀必须带 `X-Gateway-Token`；token 空且非 insecure → 401，token 已设置但没带 → 401。
- `app/routes/webhook.py:146` 路由为动态 `/webhook/{channel}`。
- 禁止把 `WEBHOOK_AUTH_TOKEN` 下放到浏览器 JS。

## Allowed paths
- `app/routes/dashboard.py`
- `app/static/dashboard.js`
- `tests/unit/test_dashboard_test_bench.py`（新增）
- `plans/design-b3-moa-bench.md`（契约原样 + 实施记录）

## Acceptance criteria
- **AC1 服务端代理端点**：新增 `POST /dashboard/api/test/webhook`，沿用 dashboard 现有鉴权依赖（Basic）；请求体 `{channel, payload}`；服务端读取配置的 webhook token（按仓库实际设置名，如 `webhook_auth_token`），在服务端注入 `X-Gateway-Token` 后转发到 `/webhook/{channel}`；返回上游 status 与 body（错误也如实透传）。token 不得出现在响应、日志、前端资源。
- **AC2 安全语义**：无 dashboard 凭据 → 401（沿用现有依赖）；未知 channel 按上游 404/校验处理；保留/复用限流，不得形成无限转发；`GATEWAY_ALLOW_INSECURE` 不是使用前提——常规配置（DASHBOARD_PASSWORD 设置、insecure=0）下可用。
- **AC3 前端**：测试台改调新端点；展示真实 status/body；去掉只有 insecure 才能用的隐含前提；不再由浏览器直连 `/webhook`。
- **AC4 测试（`tests/unit/test_dashboard_test_bench.py`）**：
  1. dashboard 鉴权通过 + token 已配置 → 转发请求带 `X-Gateway-Token`，返回上游结果；
  2. 无/错 dashboard 凭据 → 401，不转发；
  3. 上游 401 → 如实返回，不吞；
  4. token 不出现在响应体与日志捕获中；
  5. 限流/转发失败路径有明确状态。
- **AC5 门禁全绿**：`uv run pytest tests/unit -q`、`uv run ruff check app tests`、`uv run ruff check .`。
- **AC6 范围**：不改 `/webhook` 路由与 auth 中间件语义、不改飞书路径、不新增依赖；diff 只允许上述文件。

## Forbidden
- 把 webhook token 放进 HTML/JS/响应/日志；放宽 `/webhook` 鉴权；新增依赖；合并、关闭 PR。

## 交付
- 独立 worktree，分支从 base 起；提交并 push，开 PR 到 main；盯 CI 至全绿。
- 回报：冻结 HEAD、CI、门禁原始输出、五条测试结果、token 不外泄证据、diff 清单。不合并、不关闭 PR。

---

# 实施记录（Implementer）

## 分支与 worktree
- 独立 worktree：`D:\orca\workspaces\moa-gateway\b3-moa-bench`
- 分支：`shing26/b3-moa-bench`，起点 base `2550a0e51c7fb560e25e8a4020d44f0855bf66fa`

## 变更

### `app/routes/dashboard.py`
- 新增 `WebhookTestRequest`（`channel: str`、`payload: dict`）与 `POST /dashboard/api/test/webhook`。
- 鉴权沿用 dashboard 现有中间件（`/dashboard` 前缀 Basic），端点内不重复实现鉴权。
- `_forward_webhook()` 用 `httpx.ASGITransport(app=request.app)` 在进程内转发到
  `/webhook/{channel}`：复用上游同一套 `/webhook` 鉴权、限流与渠道处理，不另写语义。
- 服务端从 `settings.webhook_auth_token` 读取令牌并注入 `X-Gateway-Token`；令牌不写入
  响应、日志或前端资源。`raise_app_exceptions=False` 让上游 500 作为结果透传。
- 上游 status/body 原样返回（含 401/429/500）；转发异常映射为明确状态：
  超时 504、其他 `httpx.HTTPError` 502。
- `channel` 白名单 `^[A-Za-z0-9_-]{1,64}$`：拒绝 `..`/`/` 等字符，端点不可能被用作任意
  路径代理（“不得形成无限转发”）。
- 未改动 `/webhook` 路由、auth 中间件、飞书路径，未新增依赖（`httpx` 已是项目依赖）。

### `app/static/dashboard.js`
- 测试台 `onTestSubmit` 改调 `/dashboard/api/test/webhook`，请求体 `{channel: 'feishu', payload}`；
  浏览器不再直连 `/webhook`。
- 仍展示真实上游 status/statusText 与原始 body（美化 JSON 失败时保留原文），保留 25s 超时提示。

### `tests/unit/test_dashboard_test_bench.py`（新增）
- 13 条用例覆盖契约 AC4 五条 + channel 校验 + 严格鉴权（insecure=0）端到端。

## 门禁（Implementer 自测原始结论）
- `uv run ruff check app tests`：`All checks passed!`
- `uv run ruff check .`：`All checks passed!`
- `uv run pytest tests/unit -q`：`2 failed, 2744 passed, 7 skipped in 1890.32s`
  - 失败项与本次 diff 无关，且均为**全量顺序下才出现**的既有用例：
    - `tests/unit/test_bench_harness.py::test_materialize_leaves_no_original_history`
    - `tests/unit/test_experiment_batch.py::test_preregistered_batch_report_authorizes_only_complete_paired_data`
  - 证据：二者单独重跑 `2 passed`；`test_dashboard_test_bench.py + test_experiment_batch.py`
    一起重跑 `36 passed`；两个模块都不 import 本次改动的 dashboard 代码，且
    `test_bench_harness.py` 在字母序上先于新增测试文件执行，新增用例不可能影响它。
  - 权威门禁以 CI（Ubuntu，`uv sync --all-extras --dev`）为准。
- 附加（本机惯例，非契约 AC5）：`ruff check --isolated --select F401,F841,RUF100` 对新增文件
  无新增问题（`app/routes/dashboard.py` 仅命中一行**既有** `# noqa: BLE001`）。
- CI 同等附加检查本机通过：`import app.main`、`scripts/check_no_source_patch.py`、
  `bandit -r app -q -s B105,B107,B110,B112,B324`。

## 备注
- 本 worktree 首次运行单测需 `uv sync --extra langgraph`（可选 extra，非新增依赖），否则
  4 个既有测试模块在收集期因缺少 `langgraph` 报错。
