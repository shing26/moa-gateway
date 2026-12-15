"""审批执行面静态 UI 契约回归（W-P2 契约 §4、AC10、AC13）。

钉住：三类写动作文案、推送/合并对话框字段与令牌处理、无写按钮时的
abandon 出口、合并行展示 head_sha/PR/CI、以及不引入外部脚本或新定时器。
"""

from __future__ import annotations

import re
from pathlib import Path

from app.rendering.product_html import approval_center_page, approvals_page

ROOT = Path(__file__).resolve().parents[2]
DASHBOARD_JS = (ROOT / "app" / "static" / "dashboard.js").read_text(encoding="utf-8")
CSS = (ROOT / "app" / "static" / "dashboard.css").read_text(encoding="utf-8")


def _item(**overrides):
    item = {
        "run_id": "run-1",
        "repo": "owner/name",
        "state": "ready_for_push_approval",
        "state_label": "待推送审批",
        "bundle_hash": "b" * 64,
        "approval_type": "push",
        "approval_type_label": "推送",
        "gate": {
            "expiry": {"status": "valid", "label": "有效", "source": "sidecar"},
            "allowlist": {"status": "configured", "label": "已配置", "source": "env"},
            "self_approval": {"status": "checkable", "label": "可校验", "source": "env"},
        },
        "pr_url": "",
        "liveness": "live",
        "abandonable": True,
        "push_hitl_id": "hitl-1",
        "expires_at": "2026-12-15T12:00:00+00:00",
        "has_push_sidecar": True,
        "merge": None,
    }
    if "gate" in overrides:
        gate = dict(item["gate"])
        gate.update(overrides.pop("gate"))
        item.update(overrides)
        item["gate"] = gate
    else:
        item.update(overrides)
    return item


def _page(items):
    summary = {
        "generated_at": "2026-12-15T00:00:00+00:00",
        "window": {"key": "7d", "start": "2026-12-08", "end": "2026-12-15"},
        "source": {"run_status": "ok", "audit_status": "ok"},
        "pending": {"push": len(items), "merge": 0},
    }
    return approval_center_page(summary, {"items": []}, {"items": items})


def test_dialogs_have_required_fields_and_token_not_persisted():
    page = _page([_item()])
    for dialog_id in ("push-dialog", "merge-dialog", "abandon-dialog"):
        assert f'<dialog id="{dialog_id}"' in page
    for field_id in (
        "push-reason",
        "push-token",
        "push-hitl-id",
        "push-bundle",
        "push-expires",
        "push-repo",
        "push-type",
        "merge-reason",
        "merge-head-sha",
        "merge-pr",
        "merge-repo",
        "merge-bundle",
        "merge-ci",
        "merge-state",
        "merge-confirm-check",
        "merge-token",
    ):
        assert f'id="{field_id}"' in page
    for field in ("push-reason", "merge-reason"):
        match = re.search(rf'<textarea[^>]*id="{field}"[^>]*>', page)
        assert match, field
        assert 'maxlength="500"' in match.group(0)
        assert "required" in match.group(0)
    for field in ("push-token", "merge-token"):
        match = re.search(rf'<input[^>]*id="{field}"[^>]*>', page)
        assert match, field
        assert 'type="password"' in match.group(0)
        assert 'autocomplete="off"' in match.group(0)
        assert "required" in match.group(0)
    assert "远端写不可回滚" in page
    assert "head_sha" in page


def test_copy_updated_and_old_denial_removed():
    page = _page([_item()])
    assert "Web 不可代批" not in page
    assert "Web 只提供" not in page
    assert "关闭并放弃" in page
    assert "推送决定" in page
    assert "合并决定" in page
    assert "交付生命周期审计" in page
    assert "feishu" in page


def test_push_row_buttons_gated_by_live_sidecar_and_expiry():
    live_ok = _page([_item()])
    assert "data-push-approve=" in live_ok
    assert "data-push-reject=" in live_ok
    assert 'data-push-hitl="hitl-1"' in live_ok
    assert 'data-push-kind="approve"' in live_ok

    no_sidecar = _page([_item(has_push_sidecar=False, push_hitl_id="")])
    assert "data-push-approve=" not in no_sidecar
    assert "data-push-reject=" not in no_sidecar
    assert "无活进程侧车" in no_sidecar
    assert "data-abandon-run=" in no_sidecar

    expired = _page(
        [_item(gate={"expiry": {"status": "expired", "label": "已过期", "source": "sidecar"}})]
    )
    assert "data-push-approve=" not in expired
    assert "data-push-reject=" not in expired
    assert "data-abandon-run=" in expired

    stale = _page([_item(liveness="stale")])
    assert "data-push-approve=" not in stale
    assert "data-push-reject=" not in stale
    assert "data-abandon-run=" in stale


def test_merge_row_shows_summary_and_buttons_only_when_awaiting():
    merge = {
        "pr_number": 42,
        "head_sha": "e" * 40,
        "state": "awaiting_approval",
        "ci_state": "failure",
        "ci_failing": [{"name": "unit"}],
        "bundle_hash": "b" * 64,
        "approver": "",
        "merged_sha": "",
        "failure_reason": "",
    }
    awaiting = _page(
        [_item(
            approval_type="merge",
            approval_type_label="合并",
            state="awaiting_merge_approval",
            state_label="待合并审批",
            pr_url="https://github.com/owner/name/pull/42",
            merge=merge,
        )]
    )
    assert "data-merge-approve=" in awaiting
    assert "data-merge-reject=" in awaiting
    assert 'data-merge-sha="' + "e" * 40 + '"' in awaiting
    assert "data-merge-pr=" in awaiting
    assert "unit" in awaiting
    assert "failure" in awaiting
    assert "e" * 40 in awaiting

    done = _page(
        [_item(
            approval_type="merge",
            approval_type_label="合并",
            state="merged",
            state_label="已合并",
            merge={**merge, "state": "merged"},
        )]
    )
    assert "data-merge-approve=" not in done
    assert "data-merge-reject=" not in done
    assert "已合并" in done


def test_dashboard_js_clears_tokens_and_avoids_storage_or_timers():
    start = DASHBOARD_JS.index("function initApprovalExecution()")
    end = DASHBOARD_JS.index("document.addEventListener('DOMContentLoaded'", start)
    block = DASHBOARD_JS[start:end]
    assert "localStorage" not in block
    assert "sessionStorage" not in block
    assert "token.value = ''" in block
    assert "mergeToken.value = ''" in block
    assert block.count("finally(") >= 2
    assert "push-decision" in block
    assert "merge-decision" in block
    assert "X-HITL-Approver-Token" in block
    for code in ("403:", "409:", "410:", "503:", "502:"):
        assert code in block
    assert DASHBOARD_JS.count("window.setInterval(") == 1
    # 对话框容器与表单样式在 dashboard.css 中定义，触屏目标 >=44px。
    assert ".approval-dialog" in CSS
    assert "form-check" in CSS
    assert ".approval-dialog .btn" in CSS
    assert "min-height: 44px" in CSS
    assert "@media (max-width: 390px)" in CSS


def test_pages_have_no_external_cdn_scripts():
    page = _page([_item()])
    assert "<script src=\"http" not in page
    assert "<link" not in page or "http" not in page.split("<link", 1)[1].split(">", 1)[0]
    assert "cdn." not in page
    # 既有 approvals_page 也保持无外部资源。
    simple = approvals_page({"source": {}, "summary": {}, "runs": [], "count": 0})
    assert "cdn." not in simple
