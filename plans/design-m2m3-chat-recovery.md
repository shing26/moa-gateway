# 契约 — moa-gateway 对话页失败恢复 + 徽标/假 token（M2+M3，冻结 v1.0）

## 基线
仓库 shing26/moa-gateway，base = origin/main `649f036`（2026-12-05 核实）。
事实（本契约冻结前已在 base 上逐条 grep 核实）：
- `app/static/chat.js:102` 历史加载失败为 `.catch(function () { /* 历史加载失败静默 */ });`
- `app/static/chat.js:108-134` 发送时只把按钮改为「处理中…」，消息流无占位气泡。
- `app/rendering/dashboard_html.py:181-184` `sev_badge` 输出行内写死色（`#e5484d/#f5a524/#2f9e44/#6b7280`，白字），仅 `dashboard_html.py:264` 一处调用。
- `app/static/dashboard.css:745-768` 只有 `.toast[data-tone="danger"]`，而 `dashboard.js:243` 会 `toast('请先选择文件', 'warn')`。
- chat 块（`dashboard.css` 自 `.chat-root` 起）引用 3 个未定义 token：`--color-border`、`--color-muted`、`--color-surface-muted`；`tokens.css` 里真名是 `--color-line`、`--color-ink-2`、`--color-surface-2`。
- `dashboard.css:732-743` 已有 `.empty-state[data-tone="loading|empty|error"]` 三态样式，M1 已落地，应复用。
- 测试：`tests/unit/test_dashboard_static_js.py` 已有 M1 风格断言；CI 跑 `uv run pytest tests/unit`。

## Allowed paths（只允许改这些文件）
- `app/static/chat.js`
- `app/rendering/dashboard_html.py`
- `app/static/dashboard.css`
- `tests/unit/test_dashboard_static_js.py`（只追加测试，不改既有断言）
- `plans/design-m2m3-chat-recovery.md`（契约原样 + 实施记录）

## Acceptance criteria
- **AC1 历史失败可见可重试**：`loadHistory` 失败时，`#chat-messages` 内渲染错误态（复用 `.empty-state` 并带 `data-tone="error"`），文案说明「历史记录加载失败」，并提供「重试」按钮，点击后重新加载；错误态有 `role="alert"`（或等价 aria-live）。不得静默。
- **AC2 发送占位气泡**：`sendMessage` 发出请求后立即在消息流插入 assistant 占位气泡（如 `chat-row chat-assistant chat-pending`），文案「正在处理…」，带 `aria-busy`（或 `role="status"`）；成功时用真实回复**替换**该气泡（不得出现第二条 assistant 气泡，也不重复插入 user 气泡）；失败时把该气泡替换为可读错误（`role="alert"`）。
- **AC3 异常路径收口**：网络错误、非 2xx、响应非 JSON 三种失败都不留占位气泡，都显示可读错误；`busy`/按钮文案行为与今天一致。
- **AC4 徽标去行内色**：`sev_badge` 不再输出任何 `style=`；改为 `class="sev-badge sev-badge--{high|medium|low|unknown}"`，样式在 `dashboard.css` 用 token 定义。徽标文字与其背景的对比度按 oklch→sRGB 实算 **≥4.5:1**，把换算与比值写进 PR。
- **AC5 warn toast**：`dashboard.css` 增加 `.toast[data-tone="warn"]`（用 warn 语义 token），与 danger 同级；不改 `dashboard.js` 行为。
- **AC6 假 token 清理**：chat 块内 3 个未定义 token 改为已定义项（`--color-line` / `--color-ink-2` / `--color-surface-2`，或等价且语义正确的已定义项），fallback 可保留但须与真值一致；不得引入新的未定义 token。
- **AC7 测试**：在 `tests/unit/test_dashboard_static_js.py` 追加断言：历史失败分支含重试与 alert；发送插入 pending 气泡类；`sev_badge` 输出不含 `style=` 且含 `sev-badge`；CSS 含 `.toast[data-tone="warn"]` 与真 token 引用。断言必须在旧实现下失败（写进 PR 的论证）。
- **AC8 不回归**：其余页面 JS/CSS/接口不变；发送成功路径、按钮 busy 文案不变。

## Verification commands（实现方亲自跑，Verifier 重跑）
```
uv sync --all-extras --dev        # 首次
uv run pytest tests/unit -q
uv run ruff check .
uv run bandit -r app -q -s B105,B107,B110,B112,B324
uv run python -c "import app.main"
```
另：`git status --short` 记录；diff 只含 Allowed paths。

## Forbidden
- 改后端/API/接口契约；新增依赖；改 CI 配置；改其它页面或 `tokens.css` 既有值。
- 用内联 `style=` 代替 CSS；改或弱化既有测试断言；删测试；关 lint 让命令变绿。
- 合并、关闭 PR。

## 工作要求（M2+M3 / Cc item 88）
1. 在 D:/HermesData/moa-gateway 的独立 worktree/分支工作（建议 feat/design-m2m3-chat-recovery），不要动主工作树。
2. 第一个 commit 把上面契约原样写入 plans/design-m2m3-chat-recovery.md。
3. 只改 Allowed paths 内的文件；超出即停并回报。
4. 亲自跑完全部 Verification commands（uv 环境：首次 uv sync --all-extras --dev），贴命令与结果到 PR 描述。
5. 线上 8083 服务的就是 origin/main 的 app/static 静态文件；只改仓库，不要碰 8083 进程或任何运行中的服务。
6. 开 PR 指向 main；PR 描述含契约摘要、改动面、验证结果、AC4 的对比度实算、AC7 的“旧实现会红”论证、风险。
7. 你拥有这个 PR 直到可以合并：盯 CI 与 review，失败或被打回自行修，修好再回报。不要合并、不要自行关闭。
8. 完成后回报：分支、HEAD SHA、PR 完整 URL、CI 状态。
9. 不引入新依赖、不改设计语言、不做契约外的顺手重构。

## 额外输出（Verifier 会用）
- oklch→sRGB 的对比度换算表（sev_badge 四档文字/背景）。
- 历史失败、发送占位、失败替换三个状态在代码里的具体行与类名清单。

---

## 实施记录

### 改动面
- `app/static/chat.js`
  - 抽出 `bubbleHtml`；新增 `addPendingMessage`：`.chat-row.chat-assistant.chat-pending`，`aria-busy="true"`，`role="status"`，文案「正在处理…」。
  - 新增 `replaceMessage` / `replaceMessageWithError`，成功与失败都复用占位节点，不追加第二条 assistant 气泡。
  - 新增 `renderHistoryError`：`.empty-state[data-tone="error"]` + `role="alert"` + 「重试」按钮（`id="chat-history-retry"`）；`loadHistory` 对非 2xx 也进入错误态，不再静默。
  - 2xx 但响应非 JSON 时抛「响应格式异常」并替换占位气泡；非 2xx 保留服务端 `message/error` 文案。
- `app/rendering/dashboard_html.py`
  - `sev_badge` 输出 `class="sev-badge sev-badge--high|medium|low|unknown"`，删除全部 `style=`。
- `app/static/dashboard.css`
  - `.sev-badge` 四档：语义软底色 + `--color-ink`（unknown 用 `--color-ink-2`）。
  - 新增 `.toast[data-tone="warn"]`。
  - chat 块 3 个未定义 token 改为 `--color-line` / `--color-ink-2` / `--color-surface-2`，并移除与真值不一致的 fallback。
  - 新增 `.chat-pending` / `.chat-pending-text` / `.chat-bubble-error` / `.chat-error` / `.chat-retry-btn`。
- `tests/unit/test_dashboard_static_js.py`：只追加 5 条测试，既有断言未改。

### AC 映射
- AC1：`renderHistoryError`（chat.js:157）+ `loadHistory` catch（chat.js:179）。
- AC2：`addPendingMessage`（chat.js:87）、`replaceMessage`（chat.js:103）、发送处（chat.js:194/211）。
- AC3：`errorBubbleHtml`（chat.js:115）、`replaceMessageWithError`（chat.js:132）、非 JSON 分支（chat.js:200-202）、错误替换（chat.js:208/213）。
- AC4：`sev_badge`（dashboard_html.py:181）+ `.sev-badge*`（dashboard.css）。
- AC5：`.toast[data-tone="warn"]`（dashboard.css）。
- AC6：chat 块 token 引用已换真名，`grep` 无 `--color-border/--color-muted/--color-surface-muted`。
- AC7：新增 5 条测试（多条断言，见测试文件末尾）。
- AC8：只改 chat 块与徽标/toast；发送成功路径与按钮 busy 文案未变。

### AC4 对比度实算（oklch → sRGB → WCAG 相对亮度）
| 档位 | 文字 → sRGB | 背景 → sRGB | 对比度 |
| --- | --- | --- | --- |
| high | `--color-ink` oklch(24% 0.022 260) → `#19202a` | `--color-danger-soft` oklch(94.5% 0.05 25) → `#ffe1dc` | 13.34:1 |
| medium | `--color-ink` → `#19202a` | `--color-warn-soft` oklch(95.5% 0.04 85) → `#fdefd2` | 14.43:1 |
| low | `--color-ink` → `#19202a` | `--color-success-soft` oklch(94.5% 0.035 155) → `#dbf4e3` | 14.18:1 |
| unknown | `--color-ink-2` oklch(42% 0.018 258) → `#474e57` | `--color-surface-3` oklch(93.2% 0.008 220) → `#e3eaec` | 6.94:1 |

换算：OKLCH → OKLab → 线性 sRGB（标准矩阵）→ gamma 编码 → WCAG 相对亮度；四档均 ≥4.5:1。

### 三个状态的位置与类名
- 历史失败：`chat.js:157` `renderHistoryError`，类名 `.empty-state` + `data-tone="error"`，`role="alert"`，按钮 `#chat-history-retry`。
- 发送占位：`chat.js:87` `addPendingMessage`，类名 `.chat-row.chat-assistant.chat-pending`，`aria-busy="true"`，`.chat-pending-text` + `role="status"`。
- 失败替换：`chat.js:132` `replaceMessageWithError`，复用同一节点，类名 `.chat-bubble-error`，`.chat-error` + `role="alert"`。

### 验证（2026-12-05，本机 Windows 11 / uv Python 3.13）
- `uv sync --all-extras --dev`：完成。
- `uv run pytest tests/unit/test_dashboard_static_js.py -q`：`17 passed in 2.86s`。
- `uv run pytest tests/unit -q`：`2726 passed, 7 skipped in 875.10s (0:14:35)`，exit 0；目标文件 17 条全部 PASSED。
- `uv run ruff check .`：`All checks passed!`。
- `uv run python -m ruff check --isolated --select F401,F841,RUF100 tests/unit/test_dashboard_static_js.py app/rendering/dashboard_html.py`：`All checks passed!`。
- `uv run bandit -r app -q -s B105,B107,B110,B112,B324`：exit 0（仅既有 B608 nosec 提示）。
- `uv run python -c "import app.main"`：`import ok`。
- `git status --short`：工作树干净；diff 只含 Allowed paths。
- CI（PR #198；代码提交 `ef02640`、文档提交 `9ccfa98` 均通过）：`test` success（`2727 passed, 6 skipped in 77.82s`）、`integration` success、`docker` skipped；`mergeStateStatus=CLEAN`。
- 旧实现对照：base `649f036` + 新测试文件 → `5 failed, 12 passed`，即 5 条新测试在旧实现下全红。

PR：https://github.com/shing26/moa-gateway/pull/198
