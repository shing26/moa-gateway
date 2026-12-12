from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def _dashboard_js() -> str:
    with TestClient(app) as client:
        return client.get("/dashboard/static/dashboard.js").text


def _dashboard_css() -> str:
    with TestClient(app) as client:
        return client.get("/dashboard/static/dashboard.css").text


def test_fetchjson_shows_server_error_detail() -> None:
    js = _dashboard_js()
    assert "data.detail || data.error || data.message" in js
    assert "请求失败: " in js


def test_detail_delete_toast_survives_redirect() -> None:
    js = _dashboard_js()
    assert "sessionStorage.setItem('moaToast', '已删除文档')" in js
    assert "sessionStorage.getItem('moaToast')" in js


def test_obsidian_sync_disabled_shows_clear_message() -> None:
    js = _dashboard_js()
    assert "data.enabled === false" in js
    assert "Obsidian 未启用，未执行同步" in js


def test_ops_status_dots_use_real_state() -> None:
    js = _dashboard_js()
    assert "status-' + item.tone" in js
    assert "checks.redis" in js


def test_overview_polling_backs_off_after_failure() -> None:
    js = _dashboard_js()
    assert "Math.min(overviewInterval * 2, 30000)" in js
    assert "window.setTimeout(overviewTick" in js


def test_test_bench_has_timeout_feedback() -> None:
    js = _dashboard_js()
    assert "controller.abort()" in js
    assert "请求超时（超过 25 秒）" in js


def test_ops_test_shows_progress_after_wait() -> None:
    js = _dashboard_js()
    assert "仍在等待响应（正在尝试模型）" in js


def test_ops_save_shows_gate_hint_on_403() -> None:
    """ADR-038：ops 写入被闸门拒绝（403）时给出可读提示，不重构面板。"""
    js = _dashboard_js()
    assert "ops_write_disabled" in js
    assert "DASHBOARD_OPS_WRITE" in js


def test_table_states_use_distinct_tone_classes() -> None:
    """AC1/AC2：加载/空/错误三态各自有独立语义类，.row-empty 不再兼任三态。"""
    js = _dashboard_js()
    assert 'class="row-state" data-tone="' in js
    assert "'loading'" in js
    assert "'empty'" in js
    assert "'error'" in js
    # 旧的“一行担三态”写法必须消失
    assert 'class="row-empty"' not in js


def test_error_rows_carry_alert_role() -> None:
    """AC1：错误行有明确可访问性标识（role="alert"），加载行标 aria-busy。"""
    js = _dashboard_js()
    assert 'role="alert"' in js
    assert 'aria-busy="true"' in js


def test_error_state_uses_danger_semantic_color() -> None:
    """AC1：错误态沿用项目 danger 语义 token，而不是自造颜色。"""
    css = _dashboard_css()
    assert '.row-state[data-tone="error"]' in css
    assert '.empty-state[data-tone="error"]' in css
    assert "var(--color-danger)" in css
    assert "var(--color-danger-soft)" in css


def test_table_state_colspans_match_headers() -> None:
    """AC3：logs 8 列 / sessions-docs 4 列 / flags 3 列的 colspan 与表头一致。"""
    js = _dashboard_js()
    assert "rowState('loading', '加载中…', 8)" in js
    assert "rowState('error', err.message, 8)" in js
    assert "rowState('loading', '加载中…', 4)" in js
    assert "rowState('error', err.message, 4)" in js
    assert "rowState('empty', '暂无 Feature Flags', 3)" in js
    assert "rowState('error', err.message, 3)" in js


def test_session_views_mark_pending_review_drafts() -> None:
    """AC3/AC4/AC6b：会话列表与详情用既有 warn badge 标注待审批草稿。

    标注是**追加**而非替换：普通行渲染与内容转义（``esc``）保持原样，也不
    新增 CSS 类——复用已有的 ``badge()`` 与 ``badge-warn``。
    """
    js = _dashboard_js()
    assert "h.pending_review === true" in js
    assert "badge('待审批', 'warn')" in js
    assert "badge('待审批草稿（未交付）', 'warn')" in js
    # 历史渲染仍对内容调用 esc()，标注没有越过转义。
    assert "esc(h.content)" in js


def _chat_js() -> str:
    with TestClient(app) as client:
        return client.get("/dashboard/static/chat.js").text


def test_chat_history_failure_is_visible_and_retryable() -> None:
    """AC1：历史加载失败渲染可重试错误态，不再静默。"""
    js = _chat_js()
    assert 'data-tone="error"' in js
    assert 'role="alert"' in js
    assert "历史记录加载失败" in js
    assert "重试" in js
    assert "chat-history-retry" in js
    # 旧实现的静默分支必须消失，否则本断言在旧实现下失败
    assert "历史加载失败静默" not in js


def test_chat_send_inserts_pending_bubble() -> None:
    """AC2：发送后立即插入 assistant 占位气泡，成功/失败替换同一个气泡。"""
    js = _chat_js()
    assert "chat-pending" in js
    assert "正在处理…" in js
    assert "aria-busy" in js
    assert "replaceMessage(pending" in js
    assert "replaceMessageWithError(pending" in js


def test_chat_error_paths_replace_pending_bubble() -> None:
    """AC3：非 JSON 响应也走可读错误，且错误节点带 role="alert"。"""
    js = _chat_js()
    assert "响应格式异常" in js
    assert 'class="chat-error" role="alert"' in js


def test_chat_history_rebuilds_pending_review_card() -> None:
    """AC4/AC6c：历史渲染识别 pending_review 并用该条 trace_id 重建审批卡；
    普通条目仍走原来的普通气泡渲染。"""
    js = _chat_js()
    render_history = js.split("function renderHistory", 1)[1].split(
        "function renderHistoryError", 1
    )[0]
    assert "item.pending_review === true" in render_history
    assert "item.trace_id" in render_history
    assert "renderPendingReview(pendingBubble, item.content, item.trace_id" in (
        render_history
    )
    # 普通条目渲染与现状一致（同一行 addMessage 调用仍在）。
    assert (
        "addMessage(item.role === 'user' ? 'user' : 'assistant', item.content);"
        in render_history
    )
    # 实时审批卡结构不变：令牌输入 + 核准 / 驳回。
    assert "chat-approval-token" in js
    assert "chat-approve-btn" in js
    assert "chat-reject-btn" in js


def test_sev_badge_has_no_inline_style() -> None:
    """AC4：严重度徽标改用类名 + token，不再输出行内色。"""
    from app.rendering.dashboard_html import sev_badge

    for tone in ("high", "medium", "low", "unknown"):
        html = sev_badge(tone)
        assert f'class="sev-badge sev-badge--{tone}"' in html
        assert "style=" not in html
    assert "sev-badge--unknown" in sev_badge("unexpected")


def test_warn_toast_and_real_tokens_in_css() -> None:
    """AC5/AC6：warn toast 有样式，chat 块只引用已定义 token。"""
    css = _dashboard_css()
    assert '.toast[data-tone="warn"]' in css
    assert "var(--color-warn)" in css
    assert "var(--color-line)" in css
    assert "var(--color-ink-2)" in css
    assert "var(--color-surface-2)" in css
    assert ".sev-badge--high" in css
    assert "var(--color-border" not in css
    assert "var(--color-muted" not in css
    assert "var(--color-surface-muted" not in css


def test_chat_sources_panel_links_and_escapes() -> None:
    """B14-WD AC5：来源面板可点回知识库详情页，动态文本经 esc()。"""
    js = _chat_js()
    assert "chat-sources" in js
    assert 'href="/dashboard/knowledge/' in js
    assert "encodeURIComponent(String(s.doc_id))" in js
    assert "esc(s.title || '(无标题)')" in js
    assert "chat-source-pill" in js
    # sources=[] 不渲染面板（空列表短路）
    assert "if (!items.length) return '';" in js
    # 实时响应与历史重建都传 sources（Q3 裁决 A）
    assert "result.data.sources || []" in js
    assert "item.sources || []" in js


def test_chat_unverified_warning_not_disguised() -> None:
    """B14-WD AC4/AC5：无锚点时渲染「未验证」警示，带 role="alert"。"""
    js = _chat_js()
    assert "chat-sources-unverified" in js
    assert 'role="alert"' in js
    assert "未找到可核对的出处，本次回答未经验证" in js
    assert "result.data.status === 'unverified'" in js


def test_chat_sources_styles_use_real_tokens() -> None:
    """B14-WD AC5：来源面板样式只引用已定义 token。"""
    css = _dashboard_css()
    assert ".chat-sources" in css
    assert ".chat-sources-unverified" in css
    assert "var(--color-warn)" in css
    assert "var(--color-success)" in css
    assert "var(--color-accent-strong)" in css
