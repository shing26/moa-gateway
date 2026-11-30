"""合并审批卡片的单测。

断言：
- 按钮存在（批准/拒绝）
- trace_id/session_id 正确
- 红卡含失败 job 名
"""

from __future__ import annotations

from typing import Any

import pytest

from app import deps
from app.channels.feishu_cards import ApprovalCard
from apps.code_review_pipeline.delivery.ci_triage import (
    CiJobDiagnosis,
    CiTriageReport,
)
from apps.code_review_pipeline.merge_state import MergeState
from apps.code_review_pipeline.merge_store import MergeRecord
from apps.code_review_pipeline.notifications.merge_notifier import (
    ApprovalCardDelivery,
    MergeNotifier,
)


def _make_record(
    state: str = MergeState.AWAITING_APPROVAL.value,
    repo: str = "owner/repo",
    pr_number: int = 42,
    head_sha: str = "abc123",
    ci_state: str = "success",
    ci_failing: tuple[dict[str, str], ...] = (),
    card_message_id: str = "",
    approver: str = "",
    merged_sha: str = "",
    failure_reason: str = "",
    transitions: tuple[dict[str, Any], ...] = (),
) -> MergeRecord:
    return MergeRecord(
        repo=repo,
        pr_number=pr_number,
        head_sha=head_sha,
        state=state,
        ci_state=ci_state,
        ci_failing=ci_failing,
        card_message_id=card_message_id,
        approver=approver,
        merged_sha=merged_sha,
        failure_reason=failure_reason,
        transitions=transitions,
    )


class _FakeCardSender:
    def __init__(self) -> None:
        self.sent_cards: list[ApprovalCard] = []

    async def send_card(self, card: ApprovalCard) -> bool:
        self.sent_cards.append(card)
        return True

    async def send_card_with_id(self, card: ApprovalCard) -> str:
        self.sent_cards.append(card)
        return "om_card_1"


class _FailingCardSender:
    async def send_card(self, card: ApprovalCard) -> bool:
        return False

    async def send_card_with_id(self, card: ApprovalCard) -> str:
        return ""


class _ResolvedCardSender:
    """Records in-place card updates; optionally raises like a transport failure."""

    def __init__(self, *, raises: bool = False) -> None:
        self.updates: list[tuple[str, ApprovalCard]] = []
        self.sent_cards: list[ApprovalCard] = []
        self.raises = raises

    async def send_card(self, card: ApprovalCard) -> bool:
        self.sent_cards.append(card)
        return True

    async def send_card_with_id(self, card: ApprovalCard) -> str:
        return "om_unused"

    async def update_card(self, message_id: str, card: ApprovalCard) -> bool:
        if self.raises:
            raise RuntimeError("feishu down")
        self.updates.append((message_id, card))
        return True


_PR_DETAILS = {
    "title": "feat: enrich approval card",
    "additions": 120,
    "deletions": 7,
    "changed_files": 4,
    "base": "main",
    "html_url": "https://github.com/owner/repo/pull/42",
    "login": "shing26",
}


class _FakeSessionStore:
    """最小 SessionStore 替身，只记 store_hitl / remove_hitl。"""

    def __init__(self) -> None:
        self.stored: dict[str, Any] = {}
        self.removed: list[str] = []

    def store_hitl(self, session_id: str, request: Any) -> None:
        self.stored[request.trace_id or session_id] = request

    def remove_hitl(self, hitl_id: str) -> None:
        self.removed.append(hitl_id)
        self.stored.pop(hitl_id, None)


@pytest.mark.asyncio
async def test_approval_card_registers_hitl_pending_entry() -> None:
    """发卡必须登记待批记录，否则点击只会得到"已失效"（2026-10-09 实测）。"""
    record = _make_record()
    sender = _FakeCardSender()
    store = _FakeSessionStore()
    notifier = MergeNotifier(
        card_sender=sender, default_target="chat_123", session_store=store
    )

    ok = await notifier.send_approval_card(record)

    assert ok
    request = store.stored[record.task_key]
    assert request.hitl_kind == "merge_approval"
    assert request.trace_id == record.task_key
    assert request.session_id == record.task_key


@pytest.mark.asyncio
async def test_failed_send_withdraws_pending_entry() -> None:
    """卡片没发出去就不能留下待批记录，否则那条记录永远无人点击。"""
    record = _make_record()
    store = _FakeSessionStore()
    notifier = MergeNotifier(
        card_sender=_FailingCardSender(), default_target="chat_123", session_store=store
    )

    ok = await notifier.send_approval_card(record)

    assert not ok
    assert record.task_key in store.removed
    assert store.stored == {}


@pytest.mark.asyncio
async def test_approval_card_has_buttons() -> None:
    """审批卡片必须有批准/拒绝按钮。"""
    record = _make_record()
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_approval_card(record)

    assert ok
    assert len(sender.sent_cards) == 1
    card = sender.sent_cards[0]
    payload = card.to_card_payload()
    # 找到 action 元素
    action_elements = [
        el for el in payload["elements"] if el.get("tag") == "action"
    ]
    assert len(action_elements) == 1
    buttons = action_elements[0]["actions"]
    assert len(buttons) == 2
    assert buttons[0]["text"]["content"] == "批准"
    assert buttons[1]["text"]["content"] == "拒绝"


@pytest.mark.asyncio
async def test_approval_card_has_correct_trace_and_session() -> None:
    """卡片的 trace_id/session_id 与记录一致。"""
    record = _make_record()
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    await notifier.send_approval_card(record)

    card = sender.sent_cards[0]
    assert card.trace_id == record.task_key
    assert card.session_id == record.task_key


@pytest.mark.asyncio
async def test_ci_failure_card_contains_failing_job_names() -> None:
    """CI 红时卡片必须列出失败的 job 名。"""
    record = _make_record(
        state=MergeState.CI_FAILED.value,
        ci_state="failure",
        ci_failing=(
            {"name": "test", "url": "https://github.com/owner/repo/runs/123"},
            {"name": "lint", "url": ""},
        ),
    )
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_ci_failure_card(record)

    assert ok
    card = sender.sent_cards[0]
    payload = card.to_card_payload()
    # 找到所有 markdown 元素，拼成全文
    full_text = "\n".join(
        el.get("content", "") for el in payload["elements"] if el.get("tag") == "markdown"
    )
    assert "test" in full_text
    assert "https://github.com/owner/repo/runs/123" in full_text
    assert "lint" in full_text


@pytest.mark.asyncio
async def test_ci_failure_card_has_no_action_buttons() -> None:
    """CI 红时没有可批准的东西：按钮点了必然无效，不该渲染。"""
    record = _make_record(state=MergeState.CI_FAILED.value, ci_state="failure")
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    await notifier.send_ci_failure_card(record)

    payload = sender.sent_cards[0].to_card_payload()
    assert [el for el in payload["elements"] if el.get("tag") == "action"] == []


@pytest.mark.asyncio
async def test_no_card_sent_without_target() -> None:
    """没有配置收件目标时不发卡片。"""
    record = _make_record()
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="")

    ok = await notifier.send_approval_card(record)

    assert not ok
    assert len(sender.sent_cards) == 0


@pytest.mark.asyncio
async def test_notifier_reads_deps_card_sender_at_call_time(monkeypatch) -> None:
    """T5：导入期别名会绑死 None；调用时读取才能拿到 init_feishu 之后的值。"""
    sender = _FakeCardSender()
    monkeypatch.setattr(deps, "_card_sender", sender)
    notifier = MergeNotifier(default_target="chat_123")

    ok = await notifier.send_pr_opened_card(
        _make_record(), title="t", url="https://example.test/pr/1"
    )

    assert ok
    assert len(sender.sent_cards) == 1


@pytest.mark.asyncio
async def test_init_feishu_then_new_notifier_uses_global_sender(monkeypatch) -> None:
    """T5：init_feishu() 之后新建的 notifier（未注入）能拿到全局 sender。"""
    sender = _FakeCardSender()
    monkeypatch.setattr(deps, "_card_sender", None)
    monkeypatch.setattr(deps, "_feishu_config", None)
    monkeypatch.setattr(deps.settings, "feishu_app_id", "app_id")
    monkeypatch.setattr(deps.settings, "feishu_app_secret", "app_secret")
    monkeypatch.setattr(deps, "FeishuCardSender", lambda _auth: sender)

    class _PipelineStub:
        def set_card_sender(self, _card_sender) -> None:
            return None

    monkeypatch.setattr(deps, "pipeline", _PipelineStub())
    deps.init_feishu()

    notifier = MergeNotifier(default_target="chat_123")
    ok = await notifier.send_pr_opened_card(
        _make_record(), title="t", url="https://example.test/pr/2"
    )

    assert ok
    assert sender.sent_cards


@pytest.mark.asyncio
async def test_explicit_card_sender_wins_over_deps_global(monkeypatch) -> None:
    """T5：显式注入优先。"""
    explicit = _FakeCardSender()
    global_sender = _FakeCardSender()
    monkeypatch.setattr(deps, "_card_sender", global_sender)
    notifier = MergeNotifier(card_sender=explicit, default_target="chat_123")

    ok = await notifier.send_pr_opened_card(
        _make_record(), title="t", url="https://example.test/pr/3"
    )

    assert ok
    assert len(explicit.sent_cards) == 1
    assert global_sender.sent_cards == []


@pytest.mark.asyncio
async def test_no_sender_skips_with_warning_without_raising(monkeypatch, caplog) -> None:
    """T5：app.deps._card_sender 为 None 时跳过并记 warning，不抛异常。"""
    monkeypatch.setattr(deps, "_card_sender", None)
    notifier = MergeNotifier(default_target="chat_123")

    with caplog.at_level("WARNING", logger="moa.merge_notifier"):
        ok = await notifier.send_pr_opened_card(
            _make_record(), title="t", url="https://example.test/pr/4"
        )

    assert not ok
    assert "card sender not initialized" in caplog.text


def _card_text(card: ApprovalCard) -> str:
    return "\n".join(
        el.get("content", "")
        for el in card.to_card_payload()["elements"]
        if el.get("tag") == "markdown"
    )


def _has_action_buttons(card: ApprovalCard) -> bool:
    return any(
        el.get("tag") == "action" for el in card.to_card_payload()["elements"]
    )


def _triage(
    jobs: tuple[CiJobDiagnosis, ...],
    *,
    unavailable: str = "",
) -> CiTriageReport:
    return CiTriageReport(
        schema_version=1,
        repo="shing26/moa-gateway",
        head_sha="4f2a9c1b7d3e",
        trace_id="trace-1",
        base_branch="",
        branch="",
        checks=(),
        jobs=jobs,
        actions_unavailable_reason=unavailable,
        jobs_truncated=False,
        created_at="2026-11-26T00:00:00+00:00",
    )


def _job(
    *,
    job_id: int = 1,
    name: str = "test",
    category: str = "test_failure",
    url: str = "https://github.com/shing26/moa-gateway/actions/runs/123",
    evidence: tuple[str, ...] = (
        "FAILED tests/unit/test_x.py::test_y - AssertionError: 1 == 2",
    ),
) -> CiJobDiagnosis:
    return CiJobDiagnosis(
        run_id=123,
        job_id=job_id,
        workflow_name="CI",
        name=name,
        conclusion="failure",
        url=url,
        category=category,
        evidence_lines=evidence,
        log_sha256="",
    )


@pytest.mark.asyncio
async def test_d2_a1_triage_card_has_conclusion_evidence_and_link() -> None:
    record = _make_record(
        state=MergeState.CI_FAILED.value,
        ci_state="failure",
        ci_failing=(
            {"name": "test", "url": "https://github.com/owner/repo/runs/123"},
        ),
    )
    report = _triage(
        (
            _job(
                evidence=(
                    "FAILED tests/unit/test_x.py::test_y - AssertionError: 1 == 2",
                    "E   assert 1 == 2",
                )
            ),
            _job(
                job_id=2,
                evidence=("1 failed, 10 passed", "E   assert 1 == 2"),
            ),
            _job(job_id=3, category="unknown", evidence=("boom", "bam")),
        )
    )
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_ci_failure_card(record, report)

    assert ok
    card = sender.sent_cards[0]
    text = _card_text(card)
    assert "结论: test_failure 2 · unknown 1（3 个失败 job）" in text
    evidence_lines = [
        line for line in text.splitlines() if line.startswith("  · ")
    ]
    assert 1 <= len(evidence_lines) <= 3
    assert "先查: https://github.com/shing26/moa-gateway/actions/runs/123" in text
    assert not _has_action_buttons(card)


@pytest.mark.asyncio
async def test_d2_a11_unknown_majority_does_not_win() -> None:
    record = _make_record(state=MergeState.CI_FAILED.value, ci_state="failure")
    report = _triage(
        (
            _job(job_id=1, category="unknown"),
            _job(job_id=2, category="unknown"),
            _job(job_id=3, category="test_failure"),
        )
    )
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    await notifier.send_ci_failure_card(record, report)

    text = _card_text(sender.sent_cards[0])
    assert "结论: test_failure 1 · unknown 2（3 个失败 job）" in text


@pytest.mark.asyncio
async def test_d2_a11_all_unknown_still_reports_unknown() -> None:
    record = _make_record(state=MergeState.CI_FAILED.value, ci_state="failure")
    report = _triage(
        (
            _job(job_id=1, category="unknown"),
            _job(job_id=2, category="unknown"),
            _job(job_id=3, category="unknown"),
        )
    )
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    await notifier.send_ci_failure_card(record, report)

    text = _card_text(sender.sent_cards[0])
    assert "结论: unknown 3（3 个失败 job）" in text


@pytest.mark.asyncio
async def test_d2_a11_ties_follow_contract_priority() -> None:
    record = _make_record(state=MergeState.CI_FAILED.value, ci_state="failure")
    report = _triage(
        (
            _job(job_id=1, category="timeout"),
            _job(job_id=2, category="syntax_or_build"),
            _job(job_id=3, category="unknown"),
        )
    )
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    await notifier.send_ci_failure_card(record, report)

    text = _card_text(sender.sent_cards[0])
    assert "结论: syntax_or_build 1 · timeout 1 · unknown 1（3 个失败 job）" in text


@pytest.mark.asyncio
async def test_d2_a2_log_secrets_are_redacted_again_at_render() -> None:
    token = "ghp_" + "a" * 30
    record = _make_record(state=MergeState.CI_FAILED.value, ci_state="failure")
    report = _triage(
        (
            _job(
                evidence=(
                    f"token={token}",
                    "Authorization: Bearer supersecrettoken123",
                    "E   assert 1 == 2",
                )
            ),
        )
    )
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    await notifier.send_ci_failure_card(record, report)

    text = _card_text(sender.sent_cards[0])
    assert token not in text
    assert "supersecrettoken123" not in text
    assert "[REDACTED]" in text


@pytest.mark.asyncio
async def test_d2_a3_none_triage_keeps_legacy_card_exact() -> None:
    record = _make_record(
        state=MergeState.CI_FAILED.value,
        ci_state="failure",
        ci_failing=(
            {"name": "test", "url": "https://github.com/owner/repo/runs/123"},
            {"name": "lint", "url": ""},
        ),
    )
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    await notifier.send_ci_failure_card(record)

    assert sender.sent_cards[0].agent_output == (
        "PR: owner/repo#42\n"
        "SHA: abc123\n"
        "CI: failure\n"
        "\n"
        "失败的 check:\n"
        "  - test: https://github.com/owner/repo/runs/123\n"
        "  - lint"
    )


@pytest.mark.asyncio
async def test_d2_a16_none_triage_with_pr_details_keeps_legacy_body() -> None:
    record = _make_record(
        state=MergeState.CI_FAILED.value,
        ci_state="failure",
        ci_failing=(
            {"name": "test", "url": "https://github.com/owner/repo/runs/123"},
            {"name": "lint", "url": ""},
        ),
    )
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    await notifier.send_ci_failure_card(record, None, _PR_DETAILS)

    text = sender.sent_cards[0].agent_output
    assert text == (
        "PR  : #42 feat: enrich approval card\n"
        "作者: shing26\n"
        "链接: https://github.com/owner/repo/pull/42\n"
        "SHA: abc123\n"
        "CI: failure\n"
        "\n"
        "失败的 check:\n"
        "  - test: https://github.com/owner/repo/runs/123\n"
        "  - lint"
    )
    for marker in ("结论:", "证据:", "先查:"):
        assert marker not in text


@pytest.mark.asyncio
async def test_d2_a16_none_pr_details_keeps_legacy_card_exact() -> None:
    record = _make_record(
        state=MergeState.CI_FAILED.value,
        ci_state="failure",
        ci_failing=(
            {"name": "test", "url": "https://github.com/owner/repo/runs/123"},
            {"name": "lint", "url": ""},
        ),
    )
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    await notifier.send_ci_failure_card(record, None, None)

    assert sender.sent_cards[0].agent_output == (
        "PR: owner/repo#42\n"
        "SHA: abc123\n"
        "CI: failure\n"
        "\n"
        "失败的 check:\n"
        "  - test: https://github.com/owner/repo/runs/123\n"
        "  - lint"
    )


@pytest.mark.asyncio
async def test_d2_a16_unavailable_reason_with_pr_details_allows_pr_header() -> None:
    record = _make_record(
        state=MergeState.CI_FAILED.value,
        ci_state="failure",
        ci_failing=(
            {"name": "test", "url": "https://github.com/owner/repo/runs/123"},
        ),
    )
    report = _triage((), unavailable="GitHub Actions: HTTP 403")
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    await notifier.send_ci_failure_card(record, report, _PR_DETAILS)

    text = sender.sent_cards[0].agent_output
    assert "PR  : #42 feat: enrich approval card" in text
    assert "作者: shing26" in text
    assert "链接: https://github.com/owner/repo/pull/42" in text
    assert "结论: 日志不可用（GitHub Actions: HTTP 403）" in text
    assert "  - test: https://github.com/owner/repo/runs/123" in text


@pytest.mark.asyncio
async def test_d2_a4_actions_unavailable_lists_checks() -> None:
    record = _make_record(
        state=MergeState.CI_FAILED.value,
        ci_state="failure",
        ci_failing=(
            {"name": "test", "url": "https://github.com/owner/repo/runs/123"},
        ),
    )
    report = _triage((), unavailable="GitHub Actions: HTTP 403")
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    await notifier.send_ci_failure_card(record, report)

    text = _card_text(sender.sent_cards[0])
    assert "结论: 日志不可用（GitHub Actions: HTTP 403）" in text
    assert "test" in text
    assert "https://github.com/owner/repo/runs/123" in text


@pytest.mark.asyncio
async def test_approval_card_is_enriched_with_pr_details() -> None:
    """T1：富化成功时卡片含标题、变更统计、作者、链接、短 SHA 与批准后说明。"""
    record = _make_record(head_sha="deadbeef1234567890")
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    delivery = await notifier.send_approval_card(record, _PR_DETAILS)

    assert delivery.sent
    assert delivery.message_id == "om_card_1"
    card = sender.sent_cards[0]
    text = _card_text(card)
    assert "标题: feat: enrich approval card" in text
    assert "变更: 4 files  +120 −7  → main" in text
    assert "作者: shing26" in text
    assert "PR  : #42 https://github.com/owner/repo/pull/42" in text
    assert "SHA : deadbeef1234" in text
    assert "CI  : success" in text
    assert "批准后: 以 merge commit 合并到 main，并写入审计（审批人 + 时间）" in text
    assert card.hitl_kind == "merge_approval"
    assert _has_action_buttons(card)


@pytest.mark.asyncio
async def test_approval_card_falls_back_to_three_lines_without_details() -> None:
    """T1：没有富化数据时仍是旧三行，卡片照发。"""
    record = _make_record(head_sha="deadbeef1234567890")
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    delivery = await notifier.send_approval_card(record, None)

    assert delivery.sent
    assert sender.sent_cards[0].agent_output == (
        "PR: owner/repo#42\n"
        "SHA: deadbeef1234567890\n"
        "CI: success"
    )


@pytest.mark.asyncio
async def test_send_approval_card_failure_returns_empty_message_id() -> None:
    """T2：发送失败时显式返回 sent=False 且 message_id 为空。"""
    notifier = MergeNotifier(
        card_sender=_FailingCardSender(), default_target="chat_123"
    )

    delivery = await notifier.send_approval_card(_make_record(), _PR_DETAILS)

    assert isinstance(delivery, ApprovalCardDelivery)
    assert not delivery
    assert delivery.sent is False
    assert delivery.message_id == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "detail", "expected"),
    [
        (
            "merged",
            "0123456789abcdef",
            "✅ 已合并 0123456789ab（审批人 alice）",
        ),
        (
            "superseded",
            "",
            "⚠️ 本卡已作废：PR head 变了（abc123）；新记录已重建",
        ),
        (
            "failed",
            "merge conflict on main",
            "❌ 合并失败：merge conflict on main",
        ),
    ],
)
async def test_resolved_card_updates_in_place_without_buttons(
    outcome: str, detail: str, expected: str
) -> None:
    """T3：三种终态各改一次卡，文案正确且无按钮。"""
    record = _make_record(
        state=MergeState.MERGED.value if outcome == "merged" else MergeState.FAILED.value,
        ci_state="success",
        card_message_id="om_old",
        approver="alice",
        head_sha="abc123",
        transitions=(
            {
                "from": MergeState.AWAITING_APPROVAL.value,
                "to": MergeState.MERGING.value,
                "action": "approve",
                "at": "2026-11-29T00:00:00+00:00",
            },
        )
        if outcome == "merged"
        else (),
    )
    sender = _ResolvedCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_resolved_card(record, outcome, detail)

    assert ok
    assert len(sender.updates) == 1
    message_id, card = sender.updates[0]
    assert message_id == "om_old"
    assert expected in _card_text(card)
    assert not _has_action_buttons(card)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "detail", "status"),
    [
        ("rejected", "ou_alice", "已拒绝"),
        ("superseded", "", "已作废"),
        ("expired", "", "审批已过期"),
        ("failed", "boom", "合并失败"),
    ],
)
async def test_terminal_card_always_has_pr_approver_and_time(
    outcome: str, detail: str, status: str
) -> None:
    """R5：失败/作废/拒绝/过期终态卡也要有 PR、状态、审批人和时间。"""
    record = _make_record(
        state=MergeState.FAILED.value,
        card_message_id="om_old",
        approver="alice",
        transitions=({"at": "2026-11-29T00:00:00+00:00"},),
    )
    sender = _ResolvedCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_resolved_card(record, outcome, detail)

    assert ok
    _message_id, card = sender.updates[0]
    text = _card_text(card)
    assert "PR: owner/repo#42" in text
    assert f"状态: {status}" in text
    assert "审批人: alice" in text
    assert "时间: 2026-11-29T00:00:00+00:00" in text


@pytest.mark.asyncio
async def test_resolved_card_without_message_id_sends_standalone_card() -> None:
    """F6（2026-11-30 所有者裁决）：无 message id 时改发独立终态卡。

    进入卡与对账补发的记录都没有 message id；旧行为"静默丢弃"让 C5 的补发
    终态卡在真实环境不成立。现在必须发一张新卡，且内容正确、没有按钮。
    """
    sender = _ResolvedCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_resolved_card(
        _make_record(card_message_id=""), "merged", "0123456789abcdef"
    )

    assert ok is True
    assert len(sender.sent_cards) == 1
    card = sender.sent_cards[0]
    text = _card_text(card)
    assert "PR: owner/repo#42" in text
    assert "已合并" in text
    assert not _has_action_buttons(card)


@pytest.mark.asyncio
async def test_external_merged_card_is_orange_and_never_green() -> None:
    """C1：通道外合并必须用橙色「未经审批合并」，不得出现成功符号。"""
    record = _make_record(
        state=MergeState.FAILED.value,
        card_message_id="om_old",
        approver="",
        failure_reason="PR 已在 GitHub 侧合并，未经本通道审批",
        transitions=(
            {
                "from": MergeState.AWAITING_APPROVAL.value,
                "to": MergeState.FAILED.value,
                "action": "fail",
                "at": "2026-11-29T00:00:00+00:00",
            },
        ),
    )
    sender = _ResolvedCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_resolved_card(
        record, "merged", "0123456789abcdef"
    )

    assert ok
    _message_id, card = sender.updates[0]
    text = _card_text(card)
    assert card.hitl_kind == "merge_resolved_external_merged"
    assert card.to_card_payload()["header"]["template"] == "orange"
    assert "未经本通道审批" in text
    assert "审批人: 无（通道外合并）" in text
    assert "✅" not in text
    assert not _has_action_buttons(card)


@pytest.mark.asyncio
async def test_merged_outcome_without_approve_transition_degrades() -> None:
    """C3：approver 有值但缺 approve 转移，也不得渲染成绿色成功。"""
    record = _make_record(
        state=MergeState.MERGED.value,
        card_message_id="om_old",
        approver="alice",
        transitions=(),
    )
    sender = _ResolvedCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_resolved_card(record, "merged", "abc123")

    assert ok
    _message_id, card = sender.updates[0]
    assert card.hitl_kind == "merge_resolved_external_merged"
    assert "✅" not in _card_text(card)


@pytest.mark.asyncio
async def test_approve_transition_without_approver_degrades() -> None:
    """C3：有 approve 转移但审批人为空，同样不得渲染成绿色成功。"""
    record = _make_record(
        state=MergeState.MERGED.value,
        card_message_id="om_old",
        approver="",
        transitions=(
            {
                "from": MergeState.AWAITING_APPROVAL.value,
                "to": MergeState.MERGING.value,
                "action": "approve",
                "at": "2026-11-29T00:00:00+00:00",
            },
        ),
    )
    sender = _ResolvedCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_resolved_card(record, "merged", "abc123")

    assert ok
    _message_id, card = sender.updates[0]
    assert card.hitl_kind == "merge_resolved_external_merged"
    assert "✅" not in _card_text(card)


@pytest.mark.asyncio
async def test_pr_opened_card_is_an_immutable_event_notice() -> None:
    """C6：没有 message id 的事件卡必须明说不会更新，且不暴露内部元数据。"""
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")
    record = _make_record(transitions=({"at": "2026-11-29T00:00:00+00:00"},))

    ok = await notifier.send_pr_opened_card(
        record, title="fix: card truth", url="https://github.com/o/r/pull/42"
    )

    assert ok
    card = sender.sent_cards[0]
    text = _card_text(card)
    assert "本卡不会更新" in text
    assert "CI 观察中" not in text
    assert "代理" not in text
    assert "追踪" not in text
    assert not _has_action_buttons(card)


@pytest.mark.asyncio
async def test_digest_card_is_plain_text_without_internal_meta() -> None:
    """C7：摘要卡用普通 Markdown，不显示代理/意图/追踪。"""
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_digest")

    await notifier.send_digest_card("近 24h: 新开 1")

    card = sender.sent_cards[0]
    text = _card_text(card)
    assert "近 24h" in text
    assert "```" not in text
    assert "代理" not in text
    assert "追踪" not in text


@pytest.mark.asyncio
async def test_rejected_resolved_card_text_and_no_buttons() -> None:
    """F2：拒绝终态文案含 🚫 已拒绝，且卡片没有审批按钮。"""
    record = _make_record(
        state=MergeState.REJECTED.value,
        card_message_id="om_old",
        approver="alice",
    )
    sender = _ResolvedCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_resolved_card(record, "rejected", "ou_alice")

    assert ok
    assert len(sender.updates) == 1
    _message_id, card = sender.updates[0]
    assert "🚫 已拒绝（审批人 alice）" in _card_text(card)
    assert not _has_action_buttons(card)


@pytest.mark.asyncio
async def test_resolved_card_update_exception_only_warns(caplog) -> None:
    """T3：update_card 抛异常只告警，不向外抛。"""
    sender = _ResolvedCardSender(raises=True)
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    with caplog.at_level("WARNING", logger="moa.merge_notifier"):
        ok = await notifier.send_resolved_card(
            _make_record(card_message_id="om_old"), "failed", "boom"
        )

    assert not ok
    assert "resolved card update failed" in caplog.text


@pytest.mark.asyncio
async def test_expired_resolved_card_text_and_no_buttons() -> None:
    """T6：过期终态文案固定，沿用失败标题族且没有按钮。"""
    record = _make_record(card_message_id="om_old")
    sender = _ResolvedCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_resolved_card(record, "expired")

    assert ok
    assert len(sender.updates) == 1
    message_id, card = sender.updates[0]
    assert message_id == "om_old"
    assert "⏳ 审批已过期，已重发新卡" in _card_text(card)
    assert card.hitl_kind == "merge_resolved_failed"
    assert not _has_action_buttons(card)


@pytest.mark.parametrize(
    ("outcome", "detail", "expected"),
    [
        (
            "merged",
            "0123456789abcdef",
            (
                "✅ 已合并 0123456789ab（审批人 alice）\n"
                "PR: owner/repo#42\n"
                "状态: 已合并（本通道审批通过）\n"
                "审批人: alice"
            ),
        ),
            (
                "rejected",
                "ou_alice",
                (
                    "🚫 已拒绝（审批人 alice）\n"
                    "PR: owner/repo#42\n"
                    "状态: 已拒绝\n"
                    "审批人: alice"
                ),
            ),
        (
            "superseded",
            "",
                (
                    "⚠️ 本卡已作废：PR head 变了（abc123）；新记录已重建\n"
                    "PR: owner/repo#42\n"
                    "状态: 已作废\n"
                    "审批人: alice"
                ),
            ),
            (
                "failed",
                "merge conflict on main",
                (
                    "❌ 合并失败：merge conflict on main\n"
                    "PR: owner/repo#42\n"
                    "状态: 合并失败\n"
                    "审批人: alice"
                ),
        ),
    ],
)
def test_expired_outcome_does_not_change_existing_texts(
    outcome: str, detail: str, expected: str
) -> None:
    """T6：新增 expired 分支不得挪动既有四种终态的文案。"""
    record = _make_record(head_sha="abc123", approver="alice")

    assert MergeNotifier._resolved_output(record, outcome, detail) == expected


class _DualRecordingSender:
    """Records both in-place updates and newly sent cards for R1 assertions."""

    def __init__(
        self, *, update_result: bool = True, update_raises: bool = False
    ) -> None:
        self.sent: list[ApprovalCard] = []
        self.update_attempts: list[tuple[str, ApprovalCard]] = []
        self.updates: list[tuple[str, ApprovalCard]] = []
        self._update_result = update_result
        self._update_raises = update_raises

    async def send_card(self, card: ApprovalCard) -> bool:
        self.sent.append(card)
        return True

    async def send_card_with_id(self, card: ApprovalCard) -> str:
        self.sent.append(card)
        return "om_new"

    async def update_card(self, message_id: str, card: ApprovalCard) -> bool:
        self.update_attempts.append((message_id, card))
        if self._update_raises:
            raise RuntimeError("feishu down")
        if not self._update_result:
            return False
        self.updates.append((message_id, card))
        return True


@pytest.mark.asyncio
async def test_t1_ci_failure_updates_existing_card_in_place() -> None:
    """T1：有审批卡时改卡，不发新卡，正文列出两个失败 job。"""
    record = _make_record(
        state=MergeState.CI_FAILED.value,
        ci_state="failure",
        card_message_id="om_card_1",
    )
    report = _triage(
        (_job(job_id=1, name="pytest"), _job(job_id=2, name="lint"))
    )
    sender = _DualRecordingSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_ci_failure_card(record, report)

    assert ok
    assert sender.sent == []
    assert len(sender.updates) == 1
    message_id, card = sender.updates[0]
    assert message_id == "om_card_1"
    assert card.hitl_kind == "merge_resolved_failed"
    text = _card_text(card)
    assert "❌ 合并失败：CI 未通过（pytest, lint）" in text
    assert not _has_action_buttons(card)


@pytest.mark.asyncio
async def test_t2_update_returning_false_falls_back_to_new_card() -> None:
    """T2：改卡返回 False → 退回发一张新诊断卡，返回 True。"""
    record = _make_record(
        state=MergeState.CI_FAILED.value,
        ci_state="failure",
        card_message_id="om_card_1",
    )
    sender = _DualRecordingSender(update_result=False)
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_ci_failure_card(record, _triage(()))

    assert ok
    assert len(sender.update_attempts) == 1
    assert len(sender.sent) == 1
    assert sender.sent[0].hitl_kind == "merge_ci_failure"


@pytest.mark.asyncio
async def test_t3_update_exception_falls_back_without_leaking() -> None:
    """T3：改卡抛异常 → 退回发新卡，异常不外泄。"""
    record = _make_record(
        state=MergeState.CI_FAILED.value,
        ci_state="failure",
        card_message_id="om_card_1",
    )
    sender = _DualRecordingSender(update_raises=True)
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_ci_failure_card(record, _triage(()))

    assert ok
    assert len(sender.update_attempts) == 1
    assert len(sender.sent) == 1


@pytest.mark.asyncio
async def test_t4_without_card_message_id_keeps_legacy_send() -> None:
    """T4：没有卡片 id 时不改卡，按既有行为直接发诊断卡。"""
    record = _make_record(
        state=MergeState.CI_FAILED.value,
        ci_state="failure",
        card_message_id="",
    )
    sender = _DualRecordingSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_ci_failure_card(record, _triage(()))

    assert ok
    assert sender.update_attempts == []
    assert len(sender.sent) == 1


@pytest.mark.asyncio
async def test_t5_no_job_names_degrades_to_plain_ci_failed() -> None:
    """T5：triage 与 ci_failing 都空 → 正文退化为「CI 未通过」，仍走改卡。"""
    record = _make_record(
        state=MergeState.CI_FAILED.value,
        ci_state="failure",
        ci_failing=(),
        card_message_id="om_card_1",
    )
    sender = _DualRecordingSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_ci_failure_card(record, _triage(()))

    assert ok
    assert sender.sent == []
    assert len(sender.updates) == 1
    _message_id, card = sender.updates[0]
    assert card.agent_output == (
        "❌ 合并失败：CI 未通过\n"
        "PR: owner/repo#42\n"
        "状态: 合并失败\n"
        "审批人: 无"
    )


def test_withdraw_pending_approval_removes_hitl_entry() -> None:
    """公开撤登记入口撤掉 HITL 待批记录，供 worker 终结外部合并/关闭使用。"""
    record = _make_record()
    store = _FakeSessionStore()
    store.stored[record.task_key] = object()
    notifier = MergeNotifier(session_store=store)

    notifier.withdraw_pending_approval(record)

    assert store.removed == [record.task_key]
    assert record.task_key not in store.stored


@pytest.mark.asyncio
async def test_superseded_resolved_card_shows_external_reason() -> None:
    """外部合并/关闭的作废卡展示真实原因，不再是「head 变了」的旧文案。"""
    record = _make_record(card_message_id="om_old")
    sender = _ResolvedCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")
    detail = (
        "PR 已在 GitHub 侧合并，未经本通道审批（外部 sha 4e2852e）"
    )

    ok = await notifier.send_resolved_card(record, "superseded", detail)

    assert ok
    assert len(sender.updates) == 1
    message_id, card = sender.updates[0]
    assert message_id == "om_old"
    assert card.hitl_kind == "merge_resolved_superseded"
    text = _card_text(card)
    assert "未经本通道审批" in text
    assert "4e2852e" in text
    assert "head 变了" not in text
    assert not _has_action_buttons(card)


@pytest.mark.asyncio
async def test_pr_opened_card_renders_source_only_when_given() -> None:
    """P0-A §5：来源行是二选一——空值保持既有文案，非空如实渲染。"""
    record = _make_record(state=MergeState.WATCHING.value)
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    assert await notifier.send_pr_opened_card(record, title="t", url="u")
    assert "来源:" not in _card_text(sender.sent_cards[-1])

    assert await notifier.send_pr_opened_card(
        record,
        title="t",
        url="u",
        source="对账补发（webhook 可能漏投）",
    )
    assert "来源: 对账补发（webhook 可能漏投）" in _card_text(sender.sent_cards[-1])


# ── P0-B：issue 事件卡（B4）──────────────────────────────────────────


@pytest.mark.asyncio
async def test_issue_event_card_fields_and_order_are_frozen() -> None:
    """B4：字段名与顺序逐字按 §4；issue 首行用 Issue:。"""
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_issue_event_card(
        repo="owner/repo",
        number=7,
        action="opened",
        title="Bug",
        url="https://github.com/owner/repo/issues/7",
        actor="alice",
        content="body text",
        at="2026-11-30T00:00:00+00:00",
    )

    assert ok is True
    assert len(sender.sent_cards) == 1
    card = sender.sent_cards[0]
    assert card.hitl_kind == "issue_event"
    assert card.show_meta is False
    assert card.show_trace is False
    assert card.reason == "Issue 新建"
    assert card.agent_output.split("\n") == [
        "Issue: owner/repo#7",
        "标题: Bug",
        "链接: https://github.com/owner/repo/issues/7",
        "动作: opened",
        "发起人: alice",
        "内容: body text",
        "时间: 2026-11-30T00:00:00+00:00",
        "来源: webhook",
        "事件通知（本卡不会更新）",
    ]


@pytest.mark.asyncio
async def test_issue_event_comment_first_line_and_truncation() -> None:
    """B4：issue_comment 首行用「评论」；正文 >500 字符截断并以 … 结尾。"""
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    ok = await notifier.send_issue_event_card(
        repo="owner/repo",
        number=7,
        action="commented",
        title="Bug",
        url="https://github.com/owner/repo/issues/7#issuecomment-1",
        actor="alice",
        content="x" * 600,
        at="2026-11-30T00:00:00+00:00",
        is_comment=True,
    )

    assert ok is True
    card = sender.sent_cards[0]
    assert card.reason == "Issue 新评论"
    lines = card.agent_output.split("\n")
    assert lines[0] == "评论: owner/repo#7"
    content_line = next(line for line in lines if line.startswith("内容: "))
    truncated = content_line[len("内容: ") :]
    assert truncated.endswith("…")
    assert len(truncated) == 501  # 500 字符 + 省略号


@pytest.mark.asyncio
async def test_issue_event_card_has_no_internal_metadata_or_fences() -> None:
    """B4：卡片正文不含 代理 / 意图 / 追踪 / 代码围栏。"""
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="chat_123")

    await notifier.send_issue_event_card(
        repo="owner/repo",
        number=7,
        action="opened",
        title="T",
        url="u",
        actor="a",
        content="hello ``` world",
        at="t",
    )

    body = _card_text(sender.sent_cards[0])
    for forbidden in ("代理", "意图", "追踪", "```"):
        assert forbidden not in body
    assert not _has_action_buttons(sender.sent_cards[0])


@pytest.mark.asyncio
async def test_issue_event_card_skipped_without_target(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """B4：没有 CODE_REVIEW_MERGE_CHANNEL 时 info + False，不发卡。"""
    sender = _FakeCardSender()
    notifier = MergeNotifier(card_sender=sender, default_target="")

    with caplog.at_level("INFO", logger="moa.merge_notifier"):
        ok = await notifier.send_issue_event_card(
            repo="owner/repo", number=1, action="opened"
        )

    assert ok is False
    assert sender.sent_cards == []
    assert "no merge channel configured" in caplog.text


@pytest.mark.asyncio
async def test_issue_event_card_skipped_without_sender(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """B4：sender 未初始化时 warning + False，不抛异常。"""
    monkeypatch.setattr(deps, "_card_sender", None)
    notifier = MergeNotifier(default_target="chat_123")

    with caplog.at_level("WARNING", logger="moa.merge_notifier"):
        ok = await notifier.send_issue_event_card(
            repo="owner/repo", number=1, action="opened"
        )

    assert ok is False
    assert "card sender not initialized" in caplog.text
