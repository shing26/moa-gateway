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
