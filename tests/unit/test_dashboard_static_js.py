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
