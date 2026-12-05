# 契约 — moa-gateway Web 对话 HITL 审批出口（P0，冻结 v1.0）

## 基线
仓库 shing26/moa-gateway，base = main `406260a`（2026-12-06 核实）。
事实：
- `app/routes/chat.py`：`POST /dashboard/api/chat` 走 `pipeline.run(..., channel="web", target=sid)`；响应含 `status`、`trace_id`、`text`；`POST /dashboard/api/chat/history` 只读历史。
- `app/pipeline.py:651-653` REVIEW 分支返回 `state="SUSPENDED"`、`status="pending_review"`，并把 HITL 记录 `store_hitl(event.session_id, hitl_request)`（`:618`）。
- `app/channels/feishu_cards.py:208-212`：非 feishu 渠道不发卡，Web 没有任何审批入口。
- `app/routes/feishu.py:126-220` 是完整的闭环参考：`approver_gate_error(...)` **先判闸** → `pop_hitl(hitl_id)` **原子认领** → `engine.decide_hitl(session_id, trace_id, approve=...)` → `log_request(..., guard_action="hitl_approve"/"hitl_reject"/"hitl_expired", hitl_kind=..., hitl_operator=..., hitl_duration_ms=从 created_at 起的真实时延)`。
- `app/middleware/auth.py:46` `approver_gate_error`；`HITL_APPROVER_IDS` 为空时 fail-closed（除非 `GATEWAY_ALLOW_INSECURE=1`）。
- `app/static/chat.js:195-198` 请求体为 `{session_id, text, user_id}`；`:206-211` 把 `pending_review` 当普通气泡渲染。
- 门禁：`uv run pytest tests/unit -q`；ruff（pyproject `[tool.ruff]`）。

## Allowed paths
- `app/routes/chat.py`
- `app/static/chat.js`
- `app/static/dashboard.css`（只允许新增审批卡样式）
- `tests/unit/test_web_chat_hitl.py`（新增）
- `plans/design-m4-web-hitl.md`（契约原样 + 实施记录）

## Acceptance criteria
- **AC1 决策端点**：新增 `POST /dashboard/api/chat/hitl/decide`，请求体 `{session_id, trace_id, action: "approve"|"reject", user_id}`。顺序必须是：**先** `approver_gate_error(user_id, settings.hitl_approver_ids, settings.gateway_allow_insecure)` → 无权限 403 且**不 pop**；**再** `pop_hitl(trace_id or session_id)` → 取不到返回 409「已失效或已被处理」；**再** `engine.decide_hitl(...)`；最后按与飞书路径**相同的字段**写审计（`guard_action`、`hitl_kind`、`hitl_operator`、`hitl_duration_ms` 用挂起时刻到决定的真实时延），并返回 `{status, text, trace_id}`。
- **AC2 幂等**：并发/连点第二次必须 409，且只产生一条决策审计（靠 `pop_hitl` 原子认领）。
- **AC3 会话语义**：`expired=true`（重启后记录残留）与飞书路径一致——审计记 `hitl_expired`，响应里给人话「审批已失效，请重新发起」，不假装成功。
- **AC4 前端审批卡**：`status="pending_review"` 的气泡下渲染「核准 / 驳回」两个按钮；点击后按钮禁用并 POST 决策端点；200 → 用返回的 `text` 替换该气泡并移除按钮；403/409/5xx → 在气泡内显示对应人话，按钮恢复可用（409 除外）。
- **AC5 测试**（`tests/unit/test_web_chat_hitl.py`）：
  1. 无权限 → 403 且 `pop_hitl` 未被调用（待审批记录仍在）；
  2. 批准 → `decide_hitl` 被调用、返回恢复后的文本、审计字段齐全；
  3. 连点两次 → 第二次 409，审计只有一条；
  4. 记录过期 → `hitl_expired` 语义与飞书一致；
  5. approve 与 reject 两条路径都覆盖。
- **AC6 门禁全绿**：
  ```
  uv run pytest tests/unit -q
  uv run ruff check app tests
  ```
- **AC7 范围**：diff 只允许上述文件；**不改飞书路径与其测试**、不改 `pipeline.py`/`engine.py`/`feishu_cards.py`、不改评测与审计字段语义。

## Forbidden
- 绕过 `approver_gate_error`；用「读→判断→删」代替 `pop_hitl`；改飞书卡片与回调；新增依赖；合并、关闭 PR。

---

## 实施记录

### 分支与基线
- 分支：`shing26/moa-webhitl`（独立 worktree `D:\orca\workspaces\moa-gateway\moa-webhitl`）
- base / 冻结 HEAD：`406260a`（main）
- 环境：`uv sync --all-extras --dev`（worktree 新建 `.venv`）

### 端点契约
`POST /dashboard/api/chat/hitl/decide`

请求体：
```json
{"session_id": "...", "trace_id": "...", "action": "approve|reject", "user_id": "..."}
```

响应：
| 场景 | HTTP | 响应体 |
| --- | --- | --- |
| 批准 | 200 | `{"status": "approved", "text": "<恢复后的输出>", "trace_id": "..."}` |
| 驳回 | 200 | `{"status": "rejected", "text": "已拒绝，输出已按你的选择丢弃", "trace_id": "..."}` |
| 记录残留但 FSM 已丢 | 200 | `{"status": "expired", "text": "审批已失效，请重新发起该请求", "trace_id": "..."}`（不假装成功） |
| 无审批权限 | 403 | `{"error": "unauthorized", "message": "没有审批该请求的权限"}` |
| 记录不存在/已处理 | 409 | `{"error": "hitl_request_not_found", "message": "该审批请求已失效或已被处理"}` |
| 处理异常 | 500 | `{"error": "internal_error", "message": "处理审批时出错了，请稍后重试"}` |

非法 `action` / 缺失 `session_id` 在闸门之前返回 400（不消耗任何记录；与 webhook 的 action 校验位置一致）。

### 闸门顺序（AC1/AC2）
1. `approver_gate_error(user_id, settings.hitl_approver_ids, raw_insecure=settings.gateway_allow_insecure)` → 拒绝即 403，**不 pop**；
2. `engine.session_store.pop_hitl(trace_id or web_session_id(session_id))` **原子认领** → `None` 即 409；连点/并发第二次必然拿不到；
3. `engine.decide_hitl(session_id, trace_id, approve=...)`；
4. 最后 `log_request(...)` 写审计。

`session_id` 先经 `web_session_id()` 规范化（`web:` 前缀），保证与 `POST /dashboard/api/chat` 写 HITL 时使用的会话标识一致。

### 审计字段（与飞书路径同名同义）
- `guard_action`：`hitl_approve` / `hitl_reject` / `hitl_expired`
- `hitl_kind`：取自挂起记录
- `hitl_operator`：决策人 `user_id`
- `hitl_duration_ms`：`round((time.time() - hitl.created_at) * 1000, 1)`，即挂起到决定的真实时延（非请求处理耗时）
- 另附 `hitl_decision`、`agent_name`、`intent`、`output_text`、`session_id`；审计 trace 通过 `bind_trace(trace_id or hitl_id)` 与触发审批的请求对齐。
- 403 / 409 路径不写决策审计（与飞书/webhook 一致）。

### 前端（AC4）
- `chat.js`：`status === "pending_review"` 时在同一气泡内渲染「核准 / 驳回」；点击后禁用两个按钮并 POST 决策端点。
  - 200 → `replaceMessage` 用返回 `text` 替换气泡，按钮随之消失；
  - 403/5xx/网络错误 → 气泡内 `.chat-approval-notice`（`role="alert"`）显示人话，按钮恢复；
  - 409 → 同样显示人话，但按钮保持禁用（记录已消耗，重试无意义）。
- `dashboard.css`：只新增 `.chat-awaiting-review`、`.chat-approval*` 样式，复用既有 token（`--color-warn`、`--color-warn-soft`、`--color-line`、`--color-ink-2`、`--color-danger`）。

### 测试（AC5）
`tests/unit/test_web_chat_hitl.py`，5 条：
1. `test_decision_by_unauthorized_operator_is_403_and_does_not_pop` —— 403 且 `pop_hitl` 未被调用、记录仍在；
2. `test_approve_calls_decide_restores_text_and_writes_full_audit` —— `decide_hitl` 被调用、返回恢复文本、审计四字段齐全、`hitl_duration_ms` 为真实时延；
3. `test_reject_discards_output_and_writes_audit` —— reject 路径、不泄漏被拒输出、审计齐全；
4. `test_double_click_second_call_is_409_with_single_audit` —— 第二次 409、审计仅一条；
5. `test_expired_session_records_hitl_expired_and_asks_to_retry` —— `hitl_expired` + 人话提示 + 记录被认领。

### 门禁输出
```
$ uv run pytest tests/unit -q
2731 passed, 7 skipped in 1518.14s (0:25:18)

$ uv run ruff check app tests
All checks passed!

$ uv run ruff check .        # 与 CI 的 `ruff check .` 一致
All checks passed!
```

### Diff 清单
- `app/routes/chat.py`
- `app/static/chat.js`
- `app/static/dashboard.css`
- `tests/unit/test_web_chat_hitl.py`（新增）
- `plans/design-m4-web-hitl.md`（本文件，新增）

---

# 契约修订 v1.1 — 审批身份改为独立审批令牌（owner 2026-12-06 裁决）

## 背景
v1.0 的 Web 审批把请求体 `user_id` 当审批身份。dashboard 只有 Basic 共享口令，任何持口令者都能自报白名单 open_id 通过 `approver_gate_error`，审计把人记成白名单里的某人——身份可伪造。owner 选择「加独立审批令牌」。

## 设计（冻结，勿另定）
- 新配置（`app/config.py`）：
  - `hitl_web_approver_token: str = ""`，来自环境变量 `HITL_WEB_APPROVER_TOKEN`；
  - `hitl_web_approver_label: str = "web-approver"`，来自 `HITL_WEB_APPROVER_LABEL`，仅用于审计里的审批人标识。
- 决策端点 `POST /dashboard/api/chat/hitl/decide`：
  - 请求体改为 `{session_id, trace_id, action: "approve"|"reject"}`，**不再接受 user_id 作为身份**；
  - 审批令牌放请求头 `X-HITL-Approver-Token`；
  - 顺序：**令牌闸** → `pop_hitl` 原子认领（取不到 409「已失效或已被处理」）→ `engine.decide_hitl(...)` → 审计（字段与飞书一致：`guard_action`、`hitl_kind`、`hitl_operator = settings.hitl_web_approver_label`、`hitl_duration_ms` 为挂起→决定真实时延）→ 返回 `{status, text, trace_id}`。
- 令牌闸规则（fail-closed）：
  - `hitl_web_approver_token` 为空 → 503「Web 审批未配置」，**不 pop**；
  - 请求头缺失或不匹配 → 403，**不 pop**；比较必须用 `hmac.compare_digest`；
  - `GATEWAY_ALLOW_INSECURE` **不得**绕过令牌闸；
  - 令牌不得写日志、不得回显、不得进审计原文。
- 前端卡：`pending_review` 气泡下的核准/驳回卡增加一个令牌输入（type=password、autocomplete=off、不持久化到 localStorage/sessionStorage）；提交时带该请求头；成功即清空输入；403 显示「审批令牌无效」、503「Web 审批未配置」、409「已失效或已被处理」，403/5xx 恢复按钮、409 不恢复。

## Acceptance criteria（v1.1 覆盖 AC1/AC5，其余沿用）
- **AC1' 端点与顺序**：令牌闸先于任何 pop；无配置 503、错令牌 403 均不消费待审批记录；正确令牌才认领、决策、按同字段审计。
- **AC2 幂等**：连点/并发第二次 409，只产生一条决策审计。
- **AC3 过期**：`hitl_expired` 审计与人话响应，与飞书路径一致。
- **AC4' 前端卡**：如上「前端卡」；令牌仅随请求头发送。
- **AC5' 测试**（`tests/unit/test_web_chat_hitl.py`）：
  1. 令牌未配置 → 503 且 `pop_hitl` 未被调用（记录仍在）；
  2. 令牌缺失/错误 → 403 且 `pop_hitl` 未被调用；
  3. 正确令牌 approve → `decide_hitl` 被调用、返回恢复文本、审计字段齐全且 `hitl_operator` = 配置的 label；
  4. 连点两次 → 第二次 409，审计只有一条；
  5. 过期记录 → `hitl_expired` 语义与飞书一致；
  6. reject 路径同样走通并正确审计。
  另断言：`GATEWAY_ALLOW_INSECURE=1` 也不能绕过令牌闸；错误路径不把令牌写进日志/响应。
- **AC6 门禁**：`uv run pytest tests/unit -q`；`uv run ruff check app tests`；`uv run ruff check .`。
- **AC7 范围**：diff 只允许上述路径；不改飞书路径/测试、`pipeline.py`/`engine.py`/`feishu_cards.py`、审计字段语义。

## 实施记录 v1.1

### 配置（`app/config.py`）
只新增两项与读取：
- `hitl_web_approver_token` ← `HITL_WEB_APPROVER_TOKEN`（空 = fail-closed）
- `hitl_web_approver_label` ← `HITL_WEB_APPROVER_LABEL`（默认 `web-approver`，仅审计标识）

仓库没有 `.env.example`（只有不在 allowed paths 的 `.env.template`），故未改动任何 env 模板。

### 端点（`app/routes/chat.py`）
- 请求模型删去 `user_id`；身份只来自请求头 `X-HITL-Approver-Token`。
- 顺序：校验 action/session（400，不消费）→ **令牌闸**（未配置 503 / 缺失或错误 403，均不 pop；`hmac.compare_digest`）→ `pop_hitl`（409）→ `decide_hitl` → 审计。
- 令牌闸不读取 `GATEWAY_ALLOW_INSECURE`，不存在任何旁路；`approver_gate_error` 不再参与 Web 决策。
- 审计 `hitl_operator = settings.hitl_web_approver_label`；其余字段（`guard_action` / `hitl_kind` / `hitl_decision` / `hitl_duration_ms`）语义不变。
- 令牌只出现在比较逻辑里：不写日志、不进响应、不进审计（测试逐项断言）。

### 前端（`app/static/chat.js`、`app/static/dashboard.css`）
- 审批卡新增 `type="password" autocomplete="off"` 的令牌输入，仅随请求头发送，不写入任何 storage。
- 403 →「审批令牌无效」、503 →「Web 审批未配置」、409 →「已失效或已被处理」；403/5xx/网络失败恢复控件，409 保持禁用；成功清空输入并替换气泡。
- CSS 仅新增 `.chat-approval-token` 一条布局样式。

### 红绿证据
红（旧实现 `beb6194`，临时 detached worktree，拷入 v1.1 测试）：
```
$ pytest tests/unit/test_web_chat_hitl.py -q
7 failed in 5.57s
E  AttributeError: <app.config.Settings object ...> has no attribute 'hitl_web_approver_token'
```
（v1.0 既没有令牌配置，端点也没有令牌闸，7 条 v1.1 用例全部无法成立。）

绿（本 worktree）：
```
$ uv run pytest tests/unit/test_web_chat_hitl.py -q
7 passed in 4.52s
```

### 门禁
```
$ uv run pytest tests/unit -q
2733 passed, 7 skipped in 992.98s (0:16:32)

$ uv run ruff check app tests
All checks passed!

$ uv run ruff check .
All checks passed!
```

### Diff 清单（v1.1 增量，叠在 PR #199 上）
- `app/config.py`
- `app/routes/chat.py`
- `app/static/chat.js`
- `app/static/dashboard.css`
- `tests/unit/test_web_chat_hitl.py`
- `plans/design-m4-web-hitl.md`


