# 契约 — moa 对话发送失败丢输入 / busy 锁死（P2，冻结 v1.0）

## 基线
仓库 shing26/moa-gateway，base main `63a49838780c2f203426f55ad278a88194b9ce8c`（2026-12-06）。

审计事实：
- `app/static/chat.js:185-188` 发送前即 `input.value=''`、`busy=true`。
- `:206-213` 非 2xx 与网络异常只 `replaceMessageWithError`，不回填、无重试。
- `:214-222` `busy=false` 只在 `.finally()`；无 AbortController/超时，fetch 不 settle 时永不释放。
- 参照 `app/static/dashboard.js:545-553` 的 25 秒 AbortController 写法。

## Allowed paths
- `app/static/chat.js`
- `tests/unit/test_dashboard_static_js.py`（只允许扩展）或新增 `tests/unit/test_web_chat_recovery.py`
- `plans/design-b4-moa-chat.md`（契约原样 + 实施记录）

## Acceptance criteria
- **AC1 失败不丢输入**：请求发出前记住原文；非 2xx/网络异常时，若用户尚未输入新内容则把原文回填输入框；若用户已在输入新内容则不覆盖。错误气泡提供「重试」动作，点击重发原消息（仅一次），成功后按正常流程清空。
- **AC2 超时与停止**：fetch 加 AbortController 与超时（建议 120 秒，写进 plans 并说明理由）；超时或用户点「停止等待」时中止等待、`busy` 必在 finally 释放，气泡明确提示「已停止等待；服务端可能仍在执行」，不得显示成功。
- **AC3 不重复**：停止/超时后不会自动重发；重试按钮在途时禁用。
- **AC4 测试**：在静态 JS 测试中扩展/新增断言：存在 AbortController 与超时、失败回填原文、busy 在 finally 释放、重试只发一次、停止文案不冒充成功。（仓库无 JS 运行时测试，允许源码级契约断言，但必须逐条对应行为。）
- **AC5 门禁全绿**：`uv run pytest tests/unit -q`、`uv run ruff check app tests`、`uv run ruff check .`。
- **AC6 范围**：不改后端/接口/登录；diff 只允许上述文件。

## Forbidden
- 用「前端显示已停止」冒充服务端已取消；改既有断言；新增依赖；合并、关闭 PR。

## 交付
独立 worktree，从 base 起分支；提交 push 并开 PR 到 main；自持 PR 到 CI 全绿；回报冻结 HEAD、CI、测试结果、diff 清单与超时取值理由。不合并、不关闭。

---

## 实施记录

### 改动面
- `app/static/chat.js`
  - 新增 `CHAT_TIMEOUT_MS = 120000`、`activeController`、`activeTimer`、`stopReason`。
  - `sendMessage(retryText)`：普通发送与「重试」共用一条路径；重试不重复插入 user 气泡。
  - 失败回填：`restoreDraft(text)` 仅在 `#chat-input` 为空时写回原文，用户已输入的新草稿不覆盖；非 2xx 与网络异常两条路径都调用。
  - 错误气泡新增「重试」按钮（`.chat-error-retry`）：点击即 `data-consumed='1'` + 禁用，只重发一次；发送开始时 `setRetryButtonsDisabled(true)`，在途期间所有重试按钮禁用。
  - 占位气泡新增「停止等待」按钮（`.chat-stop-btn`）：点击置 `stopReason='stop'` 并 `activeController.abort()`。
  - 超时：`window.setTimeout(..., CHAT_TIMEOUT_MS)` 置 `stopReason='timeout'` 并 abort；`finally` 里 `clearTimeout`。
  - 停止/超时统一走 `replaceMessageWithStopped`（复用错误气泡样式，无重试按钮），文案「已停止等待；服务端可能仍在执行」，超时前缀「请求超时（超过 120 秒）」；两条 `.then`/`.catch` 分支都在成功渲染前 `return`，停止后迟到的成功响应也不会渲染为成功。
  - `busy` 统一由 `setSendBusy()` 管理，只在 `.finally()` 里释放；`activeController`/`activeTimer` 同处清理。
- `tests/unit/test_web_chat_recovery.py`：新增 6 条源码级契约断言（逐条对应 AC1–AC3），既有测试文件未改。
- 未改后端、接口、登录、CSS 与 HTML；`.chat-stop-btn` 复用既有 `.btn/.btn-ghost/.btn-sm` 样式。

### AC 映射
- AC1：`restoreDraft`（chat.js:345）、非 2xx 回填（chat.js:397）、网络异常回填（chat.js:411）、`bindRetry`（chat.js:142）、错误气泡重试按钮（chat.js:132）。
- AC2：`CHAT_TIMEOUT_MS`（chat.js:35）、`new AbortController()` + 定时 abort（chat.js:371-378）、停止按钮（chat.js:105-113）、`requestStop`（chat.js:351）、`replaceMessageWithStopped`/`stopNotice`（chat.js:190-199）、`finally` 释放 busy（chat.js:413-424）。
- AC3：`data-consumed` + 点击禁用（chat.js:146-152）、`setRetryButtonsDisabled(true)`（chat.js:369）、停止分支先 `return`（chat.js:392-395、407-410）。
- AC4：`tests/unit/test_web_chat_recovery.py` 6 条测试。
- AC5：见下方验证。
- AC6：`git diff --name-only` 仅含 Allowed paths。

### 超时取值理由（120 秒）
- `/dashboard/api/chat` 同步执行整条 Agent 管线（模型 + 工具多步），服务端没有更短的整请求超时；
- dashboard 测试台用的 25 秒是单次 webhook 代理的取值，直接照搬会误伤正常的长任务回合；
- 120 秒覆盖常见长回合，同时把「fetch 不 settle 导致 busy 永久锁死」的上限压到 2 分钟；
- abort 只停止前端等待，服务端可能仍在执行，因此停止/超时不自动重发，也不提供重试按钮，避免重复触发服务端工作。

### 验证（2026-12-06，本机 Windows 11 / uv Python 3.13）
- `uv sync --all-extras --dev`：完成（worktree 首次需装 extras，否则 langgraph 相关测试收集失败）。
- `uv run pytest tests/unit/test_web_chat_recovery.py tests/unit/test_dashboard_static_js.py -q`：`23 passed`（新增 6 条 + 既有 17 条）。
- `uv run pytest tests/unit -q`：本机 Windows 全量 2759 条极慢（约 4 秒/条），运行约 20 分钟到 10% 后停止；同一命令由 CI `test` job 全量执行并通过（2m18s），以 CI 为准（与 M2+M3 时的本机表现一致）。
- `uv run ruff check app tests`：`All checks passed!`。
- `uv run ruff check .`：`All checks passed!`。
- `uv run python -m ruff check --isolated --select F401,F841,RUF100 tests/unit/test_web_chat_recovery.py`：`All checks passed!`（仓库 ruff 忽略 F401，单独查死代码）。
- `git status --short`：干净；diff 仅 Allowed paths（`app/static/chat.js`、`tests/unit/test_web_chat_recovery.py`、本文件）。

### CI
- PR #202（https://github.com/shing26/moa-gateway/pull/202），代码提交 `cce1233`。
- `test` success 2m18s；`integration` success 47s；`docker` skipped；`mergeStateStatus=CLEAN`。
- 未合并、未关闭。

