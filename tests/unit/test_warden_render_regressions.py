"""Warden 五页视觉对齐渲染层回归（P1-2 / P1-3 / P1-4）。"""

from __future__ import annotations

from app.config import settings
from app.engine import HitlRequest, SessionStore
from app.rendering import product_html


def _detail_with_push_outcome(outcome: str) -> dict:
    return {
        "run_id": "run-1",
        "state": "merged" if outcome == "ok" else "ready_for_push_approval",
        "state_label": "已合并" if outcome == "ok" else "待推送审批",
        "branch": "feat/x",
        "verification": {
            "command": ["pytest", "-q"],
            "exit_code": 0,
            "output_excerpt": "1 passed",
        },
        "tool_calls": [
            {
                "at": "",
                "tool": "git_push",
                "arguments": {"branch": "feat/x"},
                "outcome": outcome,
            }
        ],
        "timeline": [],
        "merge": {},
        "push": {},
        "sources": {},
    }


def test_git_push_ok_renders_success_not_gate_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "delivery_run_record_dir", str(tmp_path / "runs"))
    monkeypatch.setattr(settings, "log_dir", str(tmp_path / "logs"))

    html = product_html.run_detail_page(_detail_with_push_outcome("ok"))

    assert "tool-row is-blocked" not in html
    assert "⊘ 门禁拦截" not in html
    assert 'class="tool-check"' in html

    failed_html = product_html.run_detail_page(_detail_with_push_outcome("failed"))
    assert "tool-row is-blocked" not in failed_html
    assert "⊘ 门禁拦截" not in failed_html
    assert 'class="tool-check is-fail"' in failed_html


def test_git_push_rejected_renders_gate_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "delivery_run_record_dir", str(tmp_path / "runs"))
    monkeypatch.setattr(settings, "log_dir", str(tmp_path / "logs"))

    html = product_html.run_detail_page(_detail_with_push_outcome("rejected"))

    assert "tool-row is-blocked" in html
    assert "⊘ 门禁拦截" in html
    assert "推送被门禁拦截" in html


def test_push_self_approval_reads_hitl_delivery_payload(monkeypatch):
    store = SessionStore()
    store.store_hitl(
        "delivery",
        HitlRequest(
            session_id="delivery",
            trace_id="hitl-1",
            agent_output="push approval",
            intent="delivery_push_approval",
            agent_name="delivery",
            channel="feishu",
            target="feishu",
            hitl_kind="push_approval",
            delivery_payload={
                "run_id": "run-1",
                "bundle_hash": "bundle-1",
                "operator_login": "alice",
            },
        ),
    )
    monkeypatch.setattr(settings, "hitl_web_approver_label", "alice")
    monkeypatch.setattr(settings, "github_approver_logins", ("alice", "bob"))
    monkeypatch.setattr(product_html, "_session_store_for_render", lambda: store)

    assert product_html._push_self_approval_blocked({"hitl_id": "hitl-1"}) is True
    assert product_html._push_self_approval_blocked({"hitl_id": "missing"}) is False


def test_queue_card_self_blocked_keeps_row_and_disables_decisions():
    item = {
        "run_id": "run-1",
        "repo": "owner/name",
        "state": "ready_for_push_approval",
        "state_label": "待推送审批",
        "approval_type": "push",
        "approval_type_label": "推送审批",
        "bundle_hash": "bundle-1",
        "pr_url": "",
        "branch": "feat/x",
        "expires_at": "",
        "has_push_sidecar": True,
        "push_hitl_id": "hitl-1",
        "liveness": "live",
        "merge": {},
        "verification": {
            "command": ["pytest", "-q"],
            "exit_code": 0,
        },
        "evidence_count": 3,
        "self_approval_blocked": True,
        "gate": {
            "expiry": {"status": "not_recorded", "label": "未记录"},
            "allowlist": {"status": "configured", "label": "已配置（1 人）"},
        },
    }

    html = product_html._queue_card(item)

    assert "is-self-blocked" in html
    assert html.count("disabled") == 2
    assert "操作者与发起者相同 · 自审批已拦截" in html
    assert "data-evidence-run=\"run-1\"" in html


def test_evidence_event_detail_carries_run_pr_checks_and_evidence():
    payload = {
        "state": "merged",
        "verification": {"exit_code": 0},
        "attempts": [{"steps": [{"tool": "run_command"}]}],
        "merge": {"pr_number": 126, "ci_state": "success", "ci_failing": []},
    }
    merged_event = {
        "run_id": "run-9",
        "action": "merge_sync",
        "merge_state": "merged",
        "to_state": "merged",
    }

    assert product_html._event_label(merged_event) == "合并完成"
    detail = product_html._event_detail(merged_event, payload)
    assert "run-9" in detail
    assert "PR #126" in detail
    assert "证据 4 项" in detail
    assert "checks 全绿（ci_state=success）" in detail

    rejected_payload = {
        "state": "rejected",
        "verification": {"exit_code": 1},
        "push": {"pull_request": {"url": "https://github.com/o/r/pull/129"}},
    }
    rejected_event = {
        "run_id": "run-10",
        "action": "approval_rejected",
        "to_state": "rejected",
        "approver": "bob",
    }
    assert product_html._event_label(rejected_event) == "审批退回"
    rejected_detail = product_html._event_detail(rejected_event, rejected_payload)
    assert "run-10" in rejected_detail
    assert "PR #129" in rejected_detail
    assert "退出码 1" in rejected_detail
