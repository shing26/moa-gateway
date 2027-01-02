"""WD-CHANNEL-1：飞书长连接、证据摘要卡、统一闸门、审计与证据链回读。

覆盖契约 A–D：

* A：官方 SDK 长连接显式开关 / 缺凭据 fail-closed / 事件归一与投递 /
  重连状态 / 事件去重；长连接与 HTTP 路由共用同一处理入口。
* B：推送与合并审批卡各自带证据摘要（完整 HEAD / hash / 验证结论 / 操作者 /
  过期）与单据标识按钮；终态改卡失败不影响决策；旧卡片载荷兼容。
* C：白名单不消耗单据、approver≠operator（self_approval /
  operator_unverified）、gate 错配、bundle/HEAD 绑定、过期、并发/重复只生效一次。
* D：每次渠道动作写哈希链审计，旧记录兼容，证据链可按 run_id/hitl_id 回读。
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

import app.routes.feishu as feishu_route
import app.routes.webhook as webhook_route
from app.audit.channel_audit import (
    ChannelActionAudit,
    readback_channel_evidence,
    record_channel_action,
)
from app.channels.feishu_actions import (
    CardAction,
    EventDedupLedger,
    card_action_from_body,
    card_action_from_sdk_event,
    evaluate_card_action,
    resolve_ticket_operator,
)
from app.channels.feishu_cards import ApprovalCard
from app.channels.feishu_long_connection import FeishuLongConnection
from app.config import settings
from app.engine import HitlRequest, SessionStore
from apps.code_review_pipeline.change.bundle import ChangeBundle, FileChange
from apps.code_review_pipeline.change.refs import PullRequestRef
from apps.code_review_pipeline.delivery.feishu_approval import (
    PUSH_APPROVAL_KIND,
    FeishuPushApprovalPort,
    PushApprovalCard,
    PushApprovalUnavailable,
    read_decision,
)
from apps.code_review_pipeline.delivery.models import (
    SCHEMA_VERSION,
    AgentAttempt,
    DeliveryRequest,
    DeliveryRun,
    DeliveryRunState,
    DeliveryUsage,
    PushOutcome,
    VerificationEvidence,
    VerifierVerdict,
)
from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore
from apps.code_review_pipeline.merge_state import MergeState
from apps.code_review_pipeline.merge_store import MergeRecord
from apps.code_review_pipeline.notifications.merge_notifier import MergeNotifier


class FakeStorage:
    """最小 Redis 替身（与 SessionStore / RedisHitlStorage 调用面一致）。"""

    using_memory = False

    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    def key(self, hitl_id: str) -> str:
        return f"moa:hitl:{hitl_id}"

    def get(self, key: str) -> str | None:
        return self.data.get(key)

    def set(self, key: str, value: str, ttl: int | None = None) -> None:
        self.data[key] = value

    def pop(self, key: str) -> str | None:
        return self.data.pop(key, None)

    def delete(self, key: str) -> None:
        self.data.pop(key, None)

    def clear(self) -> None:
        self.data.clear()


def _settings(**overrides: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "hitl_approver_ids": ("ou_shing",),
        "feishu_operator_open_id": "",
        "feishu_identity_map": {},
        "gateway_allow_insecure": "0",
        "feishu_push_approval_timeout_s": 60,
        "feishu_merge_approval_ttl_s": 3600,
        "feishu_push_approval_enabled": True,
        "feishu_long_connection_enabled": False,
        "feishu_app_id": "cli_test",
        "feishu_app_secret": "secret_test_value",
        "delivery_approval_chat_id": "oc_chat",
        "delivery_run_record_dir": "",
        "code_review_merge_channel": "",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _push_hitl(
    *,
    hitl_id: str = "hitl-push-1",
    run_id: str = "run-1",
    bundle_hash: str = "b" * 64,
    head_sha: str = "c" * 40,
    operator_identity: str = "agent:wd-channel-1-implementer",
    operator_kind: str = "agent",
    operator_open_id: str = "",
    expires_at: Any = None,
    message_id: str = "",
    target: str = "oc_chat",
    payload_extra: dict[str, Any] | None = None,
) -> HitlRequest:
    payload: dict[str, Any] = {
        "gate": "push",
        "run_id": run_id,
        "bundle_hash": bundle_hash,
        "head_sha": head_sha,
        "operator_identity": operator_identity,
        "operator_kind": operator_kind,
        "operator_open_id": operator_open_id,
        "timeout_s": 60,
    }
    if expires_at is not None:
        payload["expires_at"] = expires_at
    if message_id:
        payload["message_id"] = message_id
    if payload_extra:
        payload.update(payload_extra)
    return HitlRequest(
        session_id=f"delivery:{run_id}",
        trace_id=hitl_id,
        agent_output="推送审批",
        intent=PUSH_APPROVAL_KIND,
        agent_name="delivery_push_gate",
        channel="feishu",
        target=target,
        created_at=time.time(),
        hitl_kind=PUSH_APPROVAL_KIND,
        delivery_payload=payload,
    )


def _merge_hitl(
    *,
    repo: str = "owner/repo",
    pr_number: int = 42,
    head_sha: str = "d" * 40,
    run_id: str = "run-merge-1",
    bundle_hash: str = "e" * 64,
    operator_identity: str = "github:shing26",
    operator_kind: str = "human",
    operator_open_id: str = "",
    expires_at: Any = None,
) -> HitlRequest:
    hitl_id = f"{repo}#{pr_number}@{head_sha}"
    payload: dict[str, Any] = {
        "gate": "merge",
        "run_id": run_id,
        "repo": repo,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "bundle_hash": bundle_hash,
        "operator_identity": operator_identity,
        "operator_kind": operator_kind,
        "operator_open_id": operator_open_id,
    }
    if expires_at is not None:
        payload["expires_at"] = expires_at
    return HitlRequest(
        session_id=hitl_id,
        trace_id=hitl_id,
        agent_output="合并审批",
        intent="merge_approval",
        agent_name="merge_gate",
        channel="feishu",
        target="oc_chat",
        hitl_kind="merge_approval",
        delivery_payload=payload,
    )


def _run(bundle_hash: str = "b" * 64, head_sha: str = "c" * 40) -> SimpleNamespace:
    return SimpleNamespace(
        bundle=SimpleNamespace(bundle_hash=bundle_hash),
        push=SimpleNamespace(pull_request=SimpleNamespace(head_sha=head_sha)),
    )


def _merge_record(
    *,
    head_sha: str = "d" * 40,
    bundle_hash: str = "e" * 64,
    run_id: str = "run-merge-1",
    state: str = MergeState.AWAITING_APPROVAL.value,
) -> MergeRecord:
    return MergeRecord(
        repo="owner/repo",
        pr_number=42,
        head_sha=head_sha,
        state=state,
        run_id=run_id,
        bundle_hash=bundle_hash,
    )


def _action(
    *,
    action: str = "approve",
    hitl_id: str,
    gate: str = "push",
    operator_id: str = "ou_shing",
    source: str = "long_connection",
    event_id: str = "",
    message_id: str = "om_card",
    trace_id: str = "",
) -> CardAction:
    return CardAction(
        action=action,
        hitl_id=hitl_id,
        gate=gate,
        trace_id=trace_id or hitl_id,
        session_id=hitl_id,
        operator_id=operator_id,
        message_id=message_id,
        chat_id="oc_chat",
        event_id=event_id,
        source=source,
        value={},
    )


@pytest.fixture(autouse=True)
def _clean_event_ledger():
    from app.channels.feishu_actions import EVENT_LEDGER

    EVENT_LEDGER.clear()
    yield
    EVENT_LEDGER.clear()


# ── A. 官方 SDK 长连接 ──────────────────────────────────────────────────


def test_long_connection_disabled_by_default_does_not_start() -> None:
    lc = FeishuLongConnection(
        app_id="cli_test",
        app_secret="secret_value_should_not_leak",
        enabled=False,
        dispatch=lambda _action: asyncio.sleep(0),
    )
    status = lc.start()
    assert status["state"] == "disabled"
    assert status["enabled"] is False
    assert status["events_received"] == 0
    config = lc.redacted_config()
    assert config["app_id_configured"] is True
    assert config["app_secret_configured"] is True
    assert config["public_exposure"] == "none"
    assert "secret_value_should_not_leak" not in json.dumps(config)
    assert "cli_test" not in json.dumps(config)
    asyncio.run(lc.stop())


def test_long_connection_missing_credentials_fails_closed() -> None:
    lc = FeishuLongConnection(
        app_id="",
        app_secret="",
        enabled=True,
        dispatch=lambda _action: asyncio.sleep(0),
    )
    status = lc.start()
    assert status["state"] == "credentials_missing"
    assert status["enabled"] is True
    assert "FEISHU_APP_ID" in status["last_error"]
    asyncio.run(lc.stop())
    assert lc.status()["state"] == "credentials_missing"


def test_long_connection_missing_sdk_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.channels.feishu_long_connection.importlib.util.find_spec",
        lambda _name: None,
    )
    lc = FeishuLongConnection(
        app_id="cli_test",
        app_secret="secret_value",
        enabled=True,
        dispatch=lambda _action: asyncio.sleep(0),
    )
    status = lc.start()
    assert status["state"] == "sdk_unavailable"
    assert "lark-oapi" in status["last_error"]


def test_long_connection_reconnect_status_is_observable() -> None:
    lc = FeishuLongConnection(
        app_id="cli_test",
        app_secret="secret_value",
        enabled=True,
        dispatch=lambda _action: asyncio.sleep(0),
    )
    lc._on_reconnecting()
    assert lc.status()["state"] == "reconnecting"
    assert lc.status()["reconnect_count"] == 1
    lc._on_reconnected()
    assert lc.status()["state"] == "running"
    assert lc.status()["reconnect_count"] == 1
    assert "secret_value" not in json.dumps(lc.status())


@pytest.mark.asyncio
async def test_sdk_card_event_dispatches_to_main_loop_handler() -> None:
    received: list[CardAction] = []

    async def dispatch(action: CardAction) -> None:
        received.append(action)

    lc = FeishuLongConnection(
        app_id="cli_test",
        app_secret="secret_value",
        enabled=True,
        dispatch=dispatch,
    )
    lc._main_loop = asyncio.get_running_loop()
    event = SimpleNamespace(
        header=SimpleNamespace(event_id="ev-long-1"),
        event=SimpleNamespace(
            operator=SimpleNamespace(open_id="ou_shing", user_id=""),
            action=SimpleNamespace(
                value={
                    "action": "approve",
                    "hitl_id": "hitl-long-1",
                    "gate": "push",
                    "trace_id": "hitl-long-1",
                }
            ),
            context=SimpleNamespace(
                open_message_id="om_long_1", open_chat_id="oc_chat"
            ),
        ),
    )

    lc._handle_sdk_event(event)
    for _ in range(50):
        if received:
            break
        await asyncio.sleep(0)

    assert lc.status()["events_received"] == 1
    assert lc.status()["last_event_at"]
    assert len(received) == 1
    action = received[0]
    assert action.source == "long_connection"
    assert action.action == "approve"
    assert action.hitl_id == "hitl-long-1"
    assert action.gate == "push"
    assert action.operator_id == "ou_shing"
    assert action.message_id == "om_long_1"
    assert action.event_id == "ev-long-1"


def test_sdk_event_parser_reads_p2_card_action_fields() -> None:
    event = SimpleNamespace(
        header=SimpleNamespace(event_id="ev-parse"),
        event=SimpleNamespace(
            operator=SimpleNamespace(open_id="ou_a", user_id="u_a"),
            action=SimpleNamespace(
                value={"action": "reject", "hitl_id": "h-1", "gate": "merge"}
            ),
            context=SimpleNamespace(
                open_message_id="om_1", open_chat_id="oc_1"
            ),
        ),
    )
    action = card_action_from_sdk_event(event)
    assert action is not None
    assert action.action == "reject"
    assert action.hitl_id == "h-1"
    assert action.gate == "merge"
    assert action.operator_id == "ou_a"
    assert action.event_id == "ev-parse"
    assert action.source == "long_connection"


def test_event_dedup_ledger_suppresses_event_and_card_replays() -> None:
    ledger = EventDedupLedger()
    action = _action(hitl_id="h-dedup", event_id="ev-1")
    assert ledger.mark_action(action) is True
    assert ledger.mark_action(action) is False
    assert ledger.mark_action(
        _action(hitl_id="h-dedup", event_id="ev-2")
    ) is True
    no_event = _action(hitl_id="h-dedup", event_id="")
    assert ledger.mark_action(no_event) is True
    assert ledger.mark_action(no_event) is False
    assert ledger.mark_action(
        _action(hitl_id="h-dedup", event_id="", action="reject")
    ) is True


@pytest.mark.asyncio
async def test_long_connection_dispatch_uses_canonical_card_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[CardAction, str]] = []

    async def fake_process(action: CardAction, *, reply_mode: str = "feishu"):
        seen.append((action, reply_mode))
        return {"status": "ok"}

    monkeypatch.setattr(feishu_route, "_process_card_action", fake_process)
    action = _action(hitl_id="h-canonical", event_id="ev-canonical")
    await feishu_route._dispatch_long_connection_action(action)
    assert seen == [(action, "feishu")]


def test_card_action_from_body_parses_v2_and_v1() -> None:
    v2 = {
        "header": {"event_id": "ev-body"},
        "event": {
            "operator": {"open_id": "ou_body"},
            "action": {
                "value": {
                    "action": "approve",
                    "hitl_id": "h-body",
                    "gate": "merge",
                }
            },
            "context": {"open_message_id": "om_body", "open_chat_id": "oc_body"},
        },
    }
    parsed = card_action_from_body(v2)
    assert parsed is not None
    assert parsed.action == "approve"
    assert parsed.hitl_id == "h-body"
    assert parsed.gate == "merge"
    assert parsed.operator_id == "ou_body"
    assert parsed.event_id == "ev-body"
    assert parsed.message_id == "om_body"
    assert parsed.source == "http_callback"

    v1 = {
        "open_id": "ou_v1",
        "event_id": "ev-v1",
        "action": {
            "value": {
                "action": "reject",
                "trace_id": "h-v1",
                "session_id": "sess-v1",
            }
        },
    }
    parsed_v1 = card_action_from_body(v1)
    assert parsed_v1 is not None
    assert parsed_v1.action == "reject"
    assert parsed_v1.hitl_id == "h-v1"
    assert parsed_v1.operator_id == "ou_v1"
    assert parsed_v1.gate == ""


# ── B. 审批卡片：证据摘要 + 批准/拒绝 ────────────────────────────────────


def test_legacy_approval_card_payload_is_unchanged_without_hitl_id() -> None:
    card = ApprovalCard(
        session_id="sess-legacy",
        trace_id="trace-legacy",
        agent_name="coder",
        intent="coding",
        agent_output="hello",
        channel="feishu",
        target="oc_chat",
    )
    payload = card.to_card_payload()
    actions = [
        el for el in payload["elements"] if el.get("tag") == "action"
    ]
    assert len(actions) == 1
    buttons = actions[0]["actions"]
    assert buttons[0]["value"] == {
        "action": "approve",
        "session_id": "sess-legacy",
        "trace_id": "trace-legacy",
    }
    assert buttons[1]["value"] == {
        "action": "reject",
        "session_id": "sess-legacy",
        "trace_id": "trace-legacy",
    }


def test_approval_card_with_identifier_only_carries_ticket_fields() -> None:
    card = ApprovalCard(
        session_id="owner/repo#42@abc",
        trace_id="owner/repo#42@abc",
        agent_name="merge_gate",
        intent="merge_approval",
        agent_output="merge",
        channel="feishu",
        target="oc_chat",
        hitl_kind="merge_approval",
        hitl_id="owner/repo#42@abc",
        gate="merge",
        evidence_lines=("**证据摘要**", "- HEAD SHA: `" + "a" * 40 + "`"),
    )
    payload = card.to_card_payload()
    text = json.dumps(payload, ensure_ascii=False)
    assert "证据摘要" in text
    assert "a" * 40 in text
    actions = [el for el in payload["elements"] if el.get("tag") == "action"]
    for button in actions[0]["actions"]:
        value = button["value"]
        assert value["hitl_id"] == "owner/repo#42@abc"
        assert value["gate"] == "merge"
        assert value["trace_id"] == "owner/repo#42@abc"
        assert "approver" not in value
        assert "operator" not in value
        assert "open_id" not in value
        assert "decision" not in value


def test_push_approval_card_shows_full_evidence_summary() -> None:
    card = PushApprovalCard(
        session_id="delivery:run-1",
        trace_id="hitl-1",
        hitl_id="hitl-1",
        gate="push",
        target="oc_chat",
        run_id="run-1",
        repo="shing26/moa-gateway",
        branch="shing26/wd-channel-1",
        bundle_hash="b" * 64,
        patch_hash="p" * 64,
        verify_exit_code=0,
        file_count=12,
        expires_at="2027-01-02T12:00:00+00:00",
        applicant="shing26",
        head_sha="f" * 40,
        operator="agent:wd-channel-1-implementer",
        verifier_conclusion="approved: tests pass",
        test_summary="3012 passed, 0 failed",
    )
    payload = card.to_card_payload()
    text = json.dumps(payload, ensure_ascii=False)
    for fragment in (
        "run-1",
        "shing26/moa-gateway",
        "shing26/wd-channel-1",
        "f" * 40,
        "b" * 64,
        "p" * 64,
        "approved: tests pass",
        "3012 passed, 0 failed",
        "12",
        "agent:wd-channel-1-implementer",
        "2027-01-02T12:00:00+00:00",
        "批准推送",
        "拒绝",
    ):
        assert fragment in text
    actions = [el for el in payload["elements"] if el.get("tag") == "action"]
    values = [button["value"] for button in actions[0]["actions"]]
    for value in values:
        assert value["hitl_id"] == "hitl-1"
        assert value["gate"] == "push"
        assert "operator" not in value and "approver" not in value


@pytest.mark.asyncio
async def test_merge_approval_card_derives_evidence_from_run_and_registers_gate(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = ChangeBundle(
        base_sha="a" * 40,
        branch="shing26/wd-channel-1",
        title="feat: channel approval",
        body="",
        files=(
            FileChange(
                path="app/x.py",
                kind="modified",
                before_hash="1" * 8,
                after_hash="2" * 8,
            ),
        ),
        patch="diff --git a/app/x.py b/app/x.py",
        patch_hash="p" * 64,
        verify_command=("pytest", "-q", "tests/unit"),
        verify_exit_code=0,
        verify_output="3012 passed",
        model="test-model",
        trace_id="trace-merge",
        verify_output_hash="o" * 64,
    )
    attempt = AgentAttempt(
        role="implementer",
        status="completed",
        summary="done",
        stop_reason="finish",
        usage=DeliveryUsage(),
        steps=(),
    )
    run = DeliveryRun(
        schema_version=SCHEMA_VERSION,
        run_id="run-merge-1",
        trace_id="trace-merge",
        request=DeliveryRequest(
            trace_id="trace-merge",
            repo="shing26/moa-gateway",
            base_sha="a" * 40,
            base_branch="main",
            branch="shing26/wd-channel-1",
            goal="deliver channel approval",
            title="feat: channel approval",
            body="",
        ),
        topology="single",
        state=DeliveryRunState.AWAITING_MERGE_APPROVAL,
        attempts=(attempt,),
        verification=VerificationEvidence(
            command=("pytest", "-q", "tests/unit"),
            exit_code=0,
            output_hash="o" * 64,
            output_excerpt="3012 passed",
        ),
        verifier_verdicts=(
            VerifierVerdict(
                decision="approved",
                reason="tests pass and scope matches",
                instructions="",
                evidence=(),
                reviewed_bundle_hash=bundle.bundle_hash,
                reviewed_patch_hash=bundle.patch_hash,
                attempt=attempt,
            ),
        ),
        bundle=bundle,
        push=PushOutcome(
            branch="shing26/wd-channel-1",
            commit_sha="f" * 40,
            pull_request=PullRequestRef(
                number=42,
                url="https://github.com/shing26/moa-gateway/pull/42",
                head_sha="f" * 40,
            ),
        ),
        merge=None,
        usage=DeliveryUsage(),
        failure=None,
        started_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    run_dir = tmp_path / "runs"
    await DeliveryRunStore(run_dir).save(run)
    monkeypatch.setattr(settings, "delivery_run_record_dir", str(run_dir))
    monkeypatch.setattr(settings, "feishu_merge_approval_ttl_s", 120)

    class Sender:
        def __init__(self) -> None:
            self.cards: list[ApprovalCard] = []

        async def send_card_with_id(self, card: ApprovalCard) -> str:
            self.cards.append(card)
            return "om_merge_1"

        async def send_card(self, card: ApprovalCard) -> bool:
            self.cards.append(card)
            return True

    class HitlStore:
        def __init__(self) -> None:
            self.stored: dict[str, Any] = {}

        def store_hitl(self, session_id: str, request: Any) -> None:
            self.stored[request.trace_id or session_id] = request

        def remove_hitl(self, hitl_id: str) -> None:
            self.stored.pop(hitl_id, None)

    sender = Sender()
    store = HitlStore()
    notifier = MergeNotifier(
        card_sender=sender, default_target="oc_chat", session_store=store
    )
    record = _merge_record(head_sha="f" * 40, bundle_hash=bundle.bundle_hash)
    delivery = await notifier.send_approval_card(
        record,
        {
            "title": "feat: channel approval",
            "additions": 10,
            "deletions": 2,
            "changed_files": 3,
            "base": "main",
            "html_url": "https://github.com/shing26/moa-gateway/pull/42",
            "login": "shing26",
            "head_ref": "shing26/wd-channel-1",
        },
    )
    assert delivery.sent
    card = sender.cards[0]
    text = "\n".join(
        el.get("content", "")
        for el in card.to_card_payload()["elements"]
        if el.get("tag") == "markdown"
    )
    for fragment in (
        "run-merge-1",
        "shing26/moa-gateway",
        "#42",
        "shing26/wd-channel-1",
        "f" * 40,
        bundle.bundle_hash,
        bundle.patch_hash,
        "verify exit=0",
        "approved",
        "pytest -q tests/unit",
        "github:shing26",
    ):
        assert fragment in text
    assert card.hitl_id == record.task_key
    assert card.gate == "merge"
    buttons = [
        el for el in card.to_card_payload()["elements"] if el.get("tag") == "action"
    ][0]["actions"]
    for button in buttons:
        assert button["value"]["hitl_id"] == record.task_key
        assert button["value"]["gate"] == "merge"
    request = store.stored[record.task_key]
    assert request.delivery_payload["gate"] == "merge"
    assert request.delivery_payload["head_sha"] == "f" * 40
    assert request.delivery_payload["bundle_hash"] == bundle.bundle_hash
    assert request.delivery_payload["operator_identity"] == "github:shing26"
    assert request.delivery_payload["expires_at"]


# ── C. 统一闸门 ─────────────────────────────────────────────────────────


def test_gate_allowlist_outsider_denied_and_not_consumed() -> None:
    cfg = _settings()
    hitl = _push_hitl()
    verdict = evaluate_card_action(
        _action(hitl_id="hitl-push-1", operator_id="ou_outsider"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: _run(),
    )
    assert verdict.allowed is False
    assert verdict.reason == "not_allowlisted"
    assert verdict.consume_for_denial is False
    assert verdict.gate_mode == "allowlist"


def test_gate_token_ttl_expires_and_marks_denied_reject() -> None:
    cfg = _settings()
    hitl = _push_hitl(expires_at=time.time() - 1)
    verdict = evaluate_card_action(
        _action(hitl_id="hitl-push-1"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: _run(),
    )
    assert verdict.allowed is False
    assert verdict.reason == "expired"
    assert verdict.expired is True
    assert verdict.consume_for_denial is True
    assert verdict.effective_decision == "reject"


def test_gate_self_approval_by_legacy_operator_open_id() -> None:
    cfg = _settings()
    hitl = _push_hitl(
        operator_identity="github:shing26",
        operator_kind="human",
        operator_open_id="ou_shing",
    )
    verdict = evaluate_card_action(
        _action(hitl_id="hitl-push-1"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: _run(),
    )
    assert verdict.allowed is False
    assert verdict.reason == "self_approval"
    assert verdict.consume_for_denial is True
    assert verdict.effective_decision == "reject"


def test_gate_self_approval_by_explicit_identity_map() -> None:
    cfg = _settings(feishu_identity_map={"ou_shing": "github:shing26"})
    hitl = _push_hitl(
        operator_identity="github:shing26",
        operator_kind="human",
        operator_open_id="",
    )
    verdict = evaluate_card_action(
        _action(hitl_id="hitl-push-1"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: _run(),
    )
    assert verdict.allowed is False
    assert verdict.reason == "self_approval"


def test_gate_operator_unverified_when_no_operator_identity() -> None:
    cfg = _settings()
    hitl = _push_hitl(
        operator_identity="",
        operator_kind="",
        operator_open_id="",
    )
    hitl.applicant = ""
    hitl.delivery_payload.pop("operator_identity", None)
    hitl.delivery_payload.pop("operator_kind", None)
    verdict = evaluate_card_action(
        _action(hitl_id="hitl-push-1"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: _run(),
    )
    assert verdict.allowed is False
    assert verdict.reason == "operator_unverified"
    assert verdict.consume_for_denial is True
    assert verdict.effective_decision == "reject"


def test_gate_explicit_agent_operator_is_distinct_and_verified() -> None:
    cfg = _settings(feishu_operator_open_id="ou_shing")
    hitl = _push_hitl(
        operator_identity="agent:wd-channel-1-implementer",
        operator_kind="agent",
        operator_open_id="",
    )
    identity = resolve_ticket_operator(hitl, cfg)
    assert identity is not None
    assert identity.kind == "agent"
    assert identity.feishu_open_id == ""
    verdict = evaluate_card_action(
        _action(hitl_id="hitl-push-1"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: _run(),
    )
    assert verdict.allowed is True
    assert verdict.identity_verified is True
    assert verdict.operator == "agent:wd-channel-1-implementer"
    assert verdict.operator_kind == "agent"
    assert verdict.gate_mode == "allowlist"


def test_gate_agent_operator_ignores_stale_operator_open_id() -> None:
    cfg = _settings(feishu_operator_open_id="ou_shing")
    hitl = _push_hitl(
        operator_identity="agent:wd-channel-1-implementer",
        operator_kind="agent",
        operator_open_id="ou_shing",
    )
    identity = resolve_ticket_operator(hitl, cfg)
    assert identity is not None and identity.feishu_open_id == ""
    verdict = evaluate_card_action(
        _action(hitl_id="hitl-push-1"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: _run(),
    )
    assert verdict.allowed is True
    assert verdict.identity_verified is True


def test_gate_wrong_gate_rejected_without_consuming() -> None:
    cfg = _settings()
    hitl = _push_hitl()
    verdict = evaluate_card_action(
        _action(hitl_id="hitl-push-1", gate="merge"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: _run(),
    )
    assert verdict.allowed is False
    assert verdict.reason == "wrong_gate"
    assert verdict.consume_for_denial is False
    assert verdict.gate == "push"


def test_gate_push_bundle_and_head_binding() -> None:
    cfg = _settings()
    hitl = _push_hitl()
    bundle_mismatch = evaluate_card_action(
        _action(hitl_id="hitl-push-1"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: _run(bundle_hash="x" * 64),
    )
    assert bundle_mismatch.allowed is False
    assert bundle_mismatch.reason == "bundle_mismatch"
    assert bundle_mismatch.effective_decision == "reject"

    head_mismatch = evaluate_card_action(
        _action(hitl_id="hitl-push-1"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: _run(head_sha="9" * 40),
    )
    assert head_mismatch.allowed is False
    assert head_mismatch.reason == "head_mismatch"
    assert head_mismatch.effective_decision == "reject"

    missing_run = evaluate_card_action(
        _action(hitl_id="hitl-push-1"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: (_ for _ in ()).throw(FileNotFoundError("missing")),
    )
    assert missing_run.allowed is False
    assert missing_run.reason == "bundle_mismatch"


def test_gate_merge_bundle_and_head_binding() -> None:
    cfg = _settings()
    hitl = _merge_hitl(
        operator_identity="agent:wd-channel-1-implementer",
        operator_kind="agent",
    )
    record = _merge_record()
    hitl_id = hitl.trace_id
    valid = evaluate_card_action(
        _action(hitl_id=hitl_id, gate="merge"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: None,
        merge_lookup=lambda _id: record,
    )
    assert valid.allowed is True
    assert valid.head_sha == "d" * 40
    assert valid.bundle_hash == "e" * 64

    head_bad = evaluate_card_action(
        _action(hitl_id=hitl_id, gate="merge"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: None,
        merge_lookup=lambda _id: _merge_record(head_sha="1" * 40),
    )
    assert head_bad.allowed is False
    assert head_bad.reason == "head_mismatch"

    bundle_bad = evaluate_card_action(
        _action(hitl_id=hitl_id, gate="merge"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: None,
        merge_lookup=lambda _id: _merge_record(bundle_hash="2" * 64),
    )
    assert bundle_bad.allowed is False
    assert bundle_bad.reason == "bundle_mismatch"

    run_head_bad = evaluate_card_action(
        _action(hitl_id=hitl_id, gate="merge"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: _run(bundle_hash="e" * 64, head_sha="3" * 40),
        merge_lookup=lambda _id: record,
    )
    assert run_head_bad.allowed is False
    assert run_head_bad.reason == "head_mismatch"


def test_gate_untrusted_source_unknown_action_and_missing_ticket() -> None:
    cfg = _settings()
    hitl = _push_hitl()
    untrusted = evaluate_card_action(
        _action(hitl_id="hitl-push-1", source="card_click_value"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: _run(),
    )
    assert untrusted.reason == "untrusted_source"
    unknown = evaluate_card_action(
        _action(hitl_id="hitl-push-1", action="maybe"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: _run(),
    )
    assert unknown.reason == "unknown_action"
    claimed = evaluate_card_action(
        _action(hitl_id="hitl-push-1"),
        settings_obj=cfg,
        get_hitl=lambda _id: None,
        run_lookup=lambda _id: _run(),
        decision_exists=lambda _id: False,
    )
    assert claimed.reason == "already_claimed"
    decided = evaluate_card_action(
        _action(hitl_id="hitl-push-1"),
        settings_obj=cfg,
        get_hitl=lambda _id: None,
        run_lookup=lambda _id: _run(),
        decision_exists=lambda _id: True,
    )
    assert decided.reason == "already_decided"


# ── 推送端口：ticket 显式 operator 与证据摘要 ────────────────────────────


class _PortStorage(FakeStorage):
    pass


class _PortSender:
    def __init__(self, *, ok: bool = True) -> None:
        self.ok = ok
        self.cards: list[Any] = []
        self.updates: list[tuple[str, Any]] = []

    async def send_card_with_id(self, card: Any) -> str:
        self.cards.append(card)
        return "om_push_1" if self.ok else ""

    async def send_card(self, card: Any) -> bool:
        self.cards.append(card)
        return self.ok

    async def update_card(self, message_id: str, card: Any) -> bool:
        self.updates.append((message_id, card))
        return True


class _PortRunStore:
    def __init__(self, run: Any) -> None:
        self.run = run
        self._directory = None

    def load(self, run_id: str) -> Any:
        if self.run is None or self.run.run_id != run_id:
            raise FileNotFoundError(run_id)
        return self.run


class _PortGitHub:
    async def get_authenticated_login(self) -> str:
        return "shing26"


def _port_run() -> Any:
    return SimpleNamespace(
        run_id="run-port-1",
        request=SimpleNamespace(repo="shing26/moa-gateway"),
        bundle=None,
        push=None,
        merge=None,
        verifier_verdicts=(),
        verification=None,
    )


def _port_bundle() -> Any:
    return SimpleNamespace(
        base_sha="a" * 40,
        branch="shing26/wd-channel-1",
        bundle_hash="b" * 64,
        patch_hash="p" * 64,
        verify_exit_code=0,
        files=(object(), object()),
        trace_id="trace-port-1",
    )


@pytest.mark.asyncio
async def test_push_port_agent_operator_ticket_card_and_terminal_update(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _settings(feishu_operator_open_id="ou_shing")
    store = SessionStore(storage=_PortStorage())
    sender = _PortSender()
    port = FeishuPushApprovalPort(
        card_sender=sender,
        session_store=store,
        run_store=_PortRunStore(_port_run()),
        github=_PortGitHub(),
        settings_obj=cfg,
        id_factory=lambda: "hitl-port-1",
        poll_interval_s=0.001,
        registry_dir=tmp_path,
    )
    task = asyncio.create_task(
        port.request(
            run_id="run-port-1",
            bundle=_port_bundle(),
            operator_identity="agent:wd-channel-1-implementer",
            operator_kind="agent",
            head_sha="f" * 40,
            verifier_conclusion="approved: scope matches",
            test_summary="3012 passed; ruff clean",
        )
    )
    for _ in range(200):
        if sender.cards:
            break
        await asyncio.sleep(0)
    assert sender.cards
    card = sender.cards[0]
    assert card.operator == "agent:wd-channel-1-implementer"
    assert card.head_sha == "f" * 40
    assert card.verifier_conclusion == "approved: scope matches"
    assert card.test_summary == "3012 passed; ruff clean"
    hitl = store.get_hitl("hitl-port-1")
    assert hitl is not None
    assert hitl.delivery_payload["operator_kind"] == "agent"
    assert hitl.delivery_payload["operator_open_id"] == ""
    assert hitl.delivery_payload["head_sha"] == "f" * 40
    assert hitl.delivery_payload["message_id"] == "om_push_1"
    assert hitl.delivery_payload["gate"] == "push"
    assert hitl.delivery_payload["expires_at"]
    # 写 decision 结束后端口改终态卡并返回审批对象。
    from apps.code_review_pipeline.delivery.feishu_approval import write_decision

    stored = write_decision(
        store,
        "hitl-port-1",
        {
            "decision": "approve",
            "approver": "ou_shing",
            "channel": "feishu",
            "identity_verified": True,
            "gate": "allowlist",
            "bundle_hash": "b" * 64,
        },
        ttl_s=60,
    )
    assert stored is True
    approval = await task
    assert approval is not None
    assert approval.approver == "ou_shing"
    assert any(kind.hitl_kind == "push_resolved_approved" for _, kind in sender.updates)


@pytest.mark.asyncio
async def test_push_port_agent_operator_does_not_need_operator_open_id() -> None:
    cfg = _settings(feishu_operator_open_id="", hitl_approver_ids=("ou_shing",))
    store = SessionStore(storage=_PortStorage())
    sender = _PortSender()
    port = FeishuPushApprovalPort(
        card_sender=sender,
        session_store=store,
        run_store=_PortRunStore(_port_run()),
        github=_PortGitHub(),
        settings_obj=cfg,
        id_factory=lambda: "hitl-agent-only",
        poll_interval_s=0.001,
    )
    task = asyncio.create_task(
        port.request(
            run_id="run-port-1",
            bundle=_port_bundle(),
            operator_identity="agent:wd-channel-1-implementer",
            operator_kind="agent",
        )
    )
    for _ in range(200):
        if sender.cards:
            break
        await asyncio.sleep(0)
    assert sender.cards
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_push_port_human_operator_still_requires_operator_identity_source() -> None:
    cfg = _settings(feishu_operator_open_id="", feishu_identity_map={})
    store = SessionStore(storage=_PortStorage())
    port = FeishuPushApprovalPort(
        card_sender=_PortSender(),
        session_store=store,
        run_store=_PortRunStore(_port_run()),
        github=_PortGitHub(),
        settings_obj=cfg,
        id_factory=lambda: "hitl-human-1",
        poll_interval_s=0.001,
    )
    with pytest.raises(PushApprovalUnavailable, match="FEISHU_OPERATOR_OPEN_ID"):
        asyncio.run(port.request(run_id="run-port-1", bundle=_port_bundle()))


# ── D. 路由级：统一入口、审计、终态卡、幂等 ──────────────────────────────


def _route_env(
    monkeypatch: pytest.MonkeyPatch,
    store: SessionStore,
    *,
    run_lookup=None,
    merge_lookup=None,
    **settings_overrides: Any,
) -> list[ChannelActionAudit]:
    audits: list[ChannelActionAudit] = []
    sent: list[tuple[str, str]] = []

    async def fake_record(audit: ChannelActionAudit) -> None:
        audits.append(audit)

    async def fake_send(target: str, text: str, trace_id: str) -> None:
        sent.append((target, text))

    async def fake_log(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(
        feishu_route, "engine", SimpleNamespace(session_store=store)
    )
    monkeypatch.setattr(
        feishu_route,
        "delivery_run_store",
        SimpleNamespace(load=run_lookup or (lambda _id: _run())),
    )
    monkeypatch.setattr(
        feishu_route,
        "merge_store",
        SimpleNamespace(get=merge_lookup or (lambda _identity: None)),
    )
    monkeypatch.setattr(feishu_route, "record_channel_action", fake_record)
    monkeypatch.setattr(feishu_route, "_safe_send", fake_send)
    monkeypatch.setattr(feishu_route, "log_request", fake_log)
    monkeypatch.setattr(feishu_route, "_feishu_card_sender", lambda: None)
    base = _settings()
    for key in (
        "hitl_approver_ids",
        "feishu_operator_open_id",
        "feishu_identity_map",
        "gateway_allow_insecure",
        "feishu_push_approval_timeout_s",
        "feishu_app_id",
        "feishu_app_secret",
    ):
        monkeypatch.setattr(settings, key, getattr(base, key))
    for key, value in settings_overrides.items():
        monkeypatch.setattr(settings, key, value)
    _route_env.sent = sent  # type: ignore[attr-defined]
    return audits


@pytest.mark.asyncio
async def test_route_agent_approval_applies_and_writes_full_channel_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(storage=FakeStorage())
    store.store_hitl("hitl-push-1", _push_hitl())
    audits = _route_env(monkeypatch, store)

    response = await feishu_route._process_card_action(
        _action(
            hitl_id="hitl-push-1",
            event_id="ev-apply-1",
            message_id="om_apply_1",
            source="long_connection",
        )
    )
    assert response.status_code == 200
    decision = read_decision(store, "hitl-push-1")
    assert decision is not None
    assert decision["decision"] == "approve"
    assert decision["approver"] == "ou_shing"
    assert decision["gate"] == "allowlist"
    assert decision["bundle_hash"] == "b" * 64
    assert decision["identity_verified"] is True
    assert store.get_hitl("hitl-push-1") is None
    assert len(audits) == 1
    audit = audits[0]
    assert audit.result == "applied"
    assert audit.decision == "approve"
    assert audit.effective_decision == "approve"
    assert audit.reason == ""
    assert audit.channel == "feishu"
    assert audit.gate == "push"
    assert audit.gate_mode == "allowlist"
    assert audit.approver_open_id == "ou_shing"
    assert audit.operator == "agent:wd-channel-1-implementer"
    assert audit.operator_kind == "agent"
    assert audit.identity_verified is True
    assert audit.run_id == "run-1"
    assert audit.hitl_id == "hitl-push-1"
    assert audit.bundle_hash == "b" * 64
    assert audit.head_sha == "c" * 40
    assert audit.message_id == "om_apply_1"
    assert audit.event_id == "ev-apply-1"
    assert audit.event_source == "long_connection"
    assert audit.duration_ms >= 0


@pytest.mark.asyncio
async def test_route_outsider_is_denied_audited_and_ticket_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(storage=FakeStorage())
    store.store_hitl("hitl-push-1", _push_hitl())
    audits = _route_env(monkeypatch, store)
    response = await feishu_route._process_card_action(
        _action(hitl_id="hitl-push-1", operator_id="ou_outsider")
    )
    assert response.status_code == 403
    assert read_decision(store, "hitl-push-1") is None
    assert store.get_hitl("hitl-push-1") is not None
    assert len(audits) == 1
    assert audits[0].result == "denied"
    assert audits[0].reason == "not_allowlisted"
    assert audits[0].effective_decision == ""
    assert audits[0].decision == "approve"


@pytest.mark.asyncio
async def test_route_self_approval_never_writes_approval_and_audits_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(storage=FakeStorage())
    store.store_hitl(
        "hitl-push-1",
        _push_hitl(
            operator_identity="github:shing26",
            operator_kind="human",
            operator_open_id="ou_shing",
        ),
    )
    audits = _route_env(monkeypatch, store)
    response = await feishu_route._process_card_action(
        _action(hitl_id="hitl-push-1")
    )
    assert response.status_code == 409
    decision = read_decision(store, "hitl-push-1")
    assert decision is not None
    assert decision["decision"] == "reject"
    assert decision["reason"] == "self_approval"
    assert len(audits) == 1
    assert audits[0].result == "denied"
    assert audits[0].reason == "self_approval"
    assert audits[0].effective_decision == "reject"


@pytest.mark.asyncio
async def test_route_operator_unverified_is_denied_and_audited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(storage=FakeStorage())
    hitl = _push_hitl(operator_identity="", operator_kind="", operator_open_id="")
    store.store_hitl("hitl-push-1", hitl)
    audits = _route_env(monkeypatch, store)
    response = await feishu_route._process_card_action(
        _action(hitl_id="hitl-push-1")
    )
    assert response.status_code == 409
    decision = read_decision(store, "hitl-push-1")
    assert decision is not None and decision["decision"] == "reject"
    assert decision["reason"] == "operator_unverified"
    assert audits[0].reason == "operator_unverified"


@pytest.mark.asyncio
async def test_route_wrong_gate_head_and_bundle_mismatch_are_audited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(storage=FakeStorage())
    store.store_hitl("hitl-push-1", _push_hitl())
    audits = _route_env(monkeypatch, store)

    wrong = await feishu_route._process_card_action(
        _action(hitl_id="hitl-push-1", gate="merge", event_id="ev-wrong")
    )
    assert wrong.status_code == 409
    assert audits[-1].reason == "wrong_gate"
    assert store.get_hitl("hitl-push-1") is not None
    assert read_decision(store, "hitl-push-1") is None

    store.store_hitl("hitl-push-1", _push_hitl())
    monkeypatch.setattr(
        feishu_route,
        "delivery_run_store",
        SimpleNamespace(load=lambda _id: _run(head_sha="9" * 40)),
    )
    head = await feishu_route._process_card_action(
        _action(hitl_id="hitl-push-1", event_id="ev-head")
    )
    assert head.status_code == 409
    assert audits[-1].reason == "head_mismatch"
    assert read_decision(store, "hitl-push-1")["reason"] == "head_mismatch"

    store.store_hitl("hitl-push-1", _push_hitl())
    monkeypatch.setattr(
        feishu_route,
        "delivery_run_store",
        SimpleNamespace(load=lambda _id: _run(bundle_hash="x" * 64)),
    )
    bundle = await feishu_route._process_card_action(
        _action(hitl_id="hitl-push-1", event_id="ev-bundle")
    )
    assert bundle.status_code == 409
    assert audits[-1].reason == "bundle_mismatch"
    assert read_decision(store, "hitl-push-1")["reason"] == "bundle_mismatch"


@pytest.mark.asyncio
async def test_route_expired_denies_without_approval_and_updates_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(storage=FakeStorage())
    store.store_hitl(
        "hitl-push-1",
        _push_hitl(expires_at=time.time() - 5, message_id="om_expired"),
    )
    audits = _route_env(monkeypatch, store)
    updates: list[tuple[str, Any]] = []

    class Sender:
        async def update_card(self, message_id: str, card: Any) -> bool:
            updates.append((message_id, card))
            return True

    monkeypatch.setattr(feishu_route, "_feishu_card_sender", lambda: Sender())
    response = await feishu_route._process_card_action(
        _action(hitl_id="hitl-push-1", event_id="ev-expired")
    )
    assert response.status_code == 410
    decision = read_decision(store, "hitl-push-1")
    assert decision is not None
    assert decision["decision"] == "reject"
    assert decision["reason"] == "expired"
    assert store.get_hitl("hitl-push-1") is None
    assert audits[-1].reason == "expired"
    assert audits[-1].result == "denied"
    assert updates and updates[0][0] == "om_expired"


@pytest.mark.asyncio
async def test_route_merge_self_approval_keeps_state_and_ticket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(storage=FakeStorage())
    hitl = _merge_hitl(
        operator_identity="github:shing26",
        operator_kind="human",
        operator_open_id="ou_shing",
    )
    hitl_id = hitl.trace_id
    store.store_hitl(hitl_id, hitl)
    record = _merge_record(head_sha="d" * 40, bundle_hash="e" * 64)
    audits = _route_env(
        monkeypatch,
        store,
        merge_lookup=lambda _identity: record,
    )
    response = await feishu_route._process_card_action(
        _action(hitl_id=hitl_id, gate="merge", event_id="ev-merge-self")
    )
    assert response.status_code == 409
    assert store.get_hitl(hitl_id) is not None
    assert record.state == MergeState.AWAITING_APPROVAL.value
    assert audits[-1].result == "denied"
    assert audits[-1].reason == "self_approval"
    assert audits[-1].gate == "merge"


@pytest.mark.asyncio
async def test_route_duplicate_event_and_double_click_apply_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(storage=FakeStorage())
    store.store_hitl("hitl-push-1", _push_hitl())
    audits = _route_env(monkeypatch, store)
    first = await feishu_route._process_card_action(
        _action(hitl_id="hitl-push-1", event_id="ev-dup-1")
    )
    assert first.status_code == 200
    decision = read_decision(store, "hitl-push-1")
    assert decision is not None and decision["decision"] == "approve"

    replay = await feishu_route._process_card_action(
        _action(hitl_id="hitl-push-1", event_id="ev-dup-1")
    )
    assert replay.status_code == 409
    assert json.loads(replay.body)["status"] == "duplicate"

    second_click = await feishu_route._process_card_action(
        _action(hitl_id="hitl-push-1", event_id="ev-dup-2")
    )
    assert second_click.status_code == 409
    assert json.loads(second_click.body)["status"] in (
        "already_claimed",
        "already_decided",
    )
    assert read_decision(store, "hitl-push-1") == decision
    applied = [audit for audit in audits if audit.result == "applied"]
    assert len(applied) == 1
    denied_reasons = [audit.reason for audit in audits if audit.result == "denied"]
    assert "duplicate" in denied_reasons
    assert any(
        reason in ("already_claimed", "already_decided")
        for reason in denied_reasons
    )


@pytest.mark.asyncio
async def test_http_duplicate_card_event_writes_duplicate_denied_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from httpx import ASGITransport, AsyncClient

    from app.main import app

    store = SessionStore(storage=FakeStorage())
    store.store_hitl("hitl-push-1", _push_hitl())
    audits = _route_env(
        monkeypatch,
        store,
        feishu_verification_token="test-verification-token",
    )
    feishu_route._seen_events.clear()
    body = {
        "schema": "2.0",
        "header": {
            "event_type": "card.action.trigger",
            "event_id": "ev-http-dup-1",
            "token": "test-verification-token",
        },
        "event": {
            "operator": {"open_id": "ou_shing"},
            "action": {
                "value": {
                    "action": "approve",
                    "hitl_id": "hitl-push-1",
                    "gate": "push",
                    "trace_id": "hitl-push-1",
                }
            },
            "context": {
                "open_chat_id": "oc_chat",
                "open_message_id": "om_http_card",
            },
        },
    }
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        first = await client.post("/feishu/event", json=body)
        assert first.status_code == 200
        assert first.json() == {}
        if feishu_route._background_tasks:
            await asyncio.gather(*list(feishu_route._background_tasks))
        assert len([a for a in audits if a.result == "applied"]) == 1

        second = await client.post("/feishu/event", json=body)
        assert second.status_code == 200
        assert second.json() == {}

        non_card = {
            "schema": "2.0",
            "header": {
                "event_type": "unknown.event",
                "event_id": "ev-http-noncard-dup",
                "token": "test-verification-token",
            },
            "event": {},
        }
        first_non_card = await client.post("/feishu/event", json=non_card)
        assert first_non_card.status_code == 200
        assert first_non_card.json() == {"msg": "ignored"}
        replay_non_card = await client.post("/feishu/event", json=non_card)
        assert replay_non_card.status_code == 200
        assert replay_non_card.json() == {}

    duplicates = [
        audit
        for audit in audits
        if audit.result == "denied" and audit.reason == "duplicate"
    ]
    assert len(duplicates) == 1
    duplicate = duplicates[0]
    assert duplicate.channel == "feishu"
    assert duplicate.gate == "push"
    assert duplicate.gate_mode == "allowlist"
    assert duplicate.decision == "approve"
    assert duplicate.result == "denied"
    assert duplicate.reason == "duplicate"
    assert duplicate.hitl_id == "hitl-push-1"
    assert duplicate.trace_id == "hitl-push-1"
    assert "run_id" in duplicate.to_entry().extra
    assert duplicate.event_id == "ev-http-dup-1"
    assert duplicate.message_id == "om_http_card"
    assert duplicate.event_source == "http_callback"
    assert duplicate.identity_verified is False
    assert len([a for a in audits if a.result == "applied"]) == 1


@pytest.mark.asyncio
async def test_route_concurrent_clicks_write_single_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(storage=FakeStorage())
    store.store_hitl("hitl-push-1", _push_hitl())
    audits = _route_env(monkeypatch, store)

    async def yielding_send(target: str, text: str, trace_id: str) -> None:
        await asyncio.sleep(0)

    monkeypatch.setattr(feishu_route, "_safe_send", yielding_send)
    responses = await asyncio.gather(
        feishu_route._process_card_action(
            _action(hitl_id="hitl-push-1", event_id="ev-conc-1")
        ),
        feishu_route._process_card_action(
            _action(hitl_id="hitl-push-1", event_id="ev-conc-2")
        ),
    )
    codes = sorted(response.status_code for response in responses)
    assert codes == [200, 409]
    decision = read_decision(store, "hitl-push-1")
    assert decision is not None and decision["decision"] == "approve"
    assert len([audit for audit in audits if audit.result == "applied"]) == 1
    assert len([audit for audit in audits if audit.result == "denied"]) == 1


@pytest.mark.asyncio
async def test_route_terminal_card_failure_does_not_change_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(storage=FakeStorage())
    store.store_hitl(
        "hitl-push-1", _push_hitl(message_id="om_fail_update")
    )
    _route_env(monkeypatch, store)

    class BrokenSender:
        async def update_card(self, message_id: str, card: Any) -> bool:
            raise RuntimeError("feishu update down")

    monkeypatch.setattr(feishu_route, "_feishu_card_sender", lambda: BrokenSender())
    response = await feishu_route._process_card_action(
        _action(hitl_id="hitl-push-1", event_id="ev-terminal-fail")
    )
    assert response.status_code == 200
    decision = read_decision(store, "hitl-push-1")
    assert decision is not None and decision["decision"] == "approve"


@pytest.mark.asyncio
async def test_webhook_push_callback_delegates_to_shared_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(storage=FakeStorage())
    store.store_hitl("hitl-push-1", _push_hitl())
    seen: list[tuple[CardAction, str]] = []

    async def fake_process(action: CardAction, *, reply_mode: str = "feishu"):
        from fastapi.responses import JSONResponse

        seen.append((action, reply_mode))
        return JSONResponse({"status": "delegated"})

    monkeypatch.setattr(feishu_route, "_process_card_action", fake_process)
    monkeypatch.setattr(webhook_route, "engine", SimpleNamespace(session_store=store))
    monkeypatch.setattr(webhook_route, "merge_store", SimpleNamespace(get=lambda _i: None))
    monkeypatch.setattr(settings, "feishu_verification_token", "")
    monkeypatch.setattr(settings, "gateway_allow_insecure", "1")

    class Request:
        async def json(self) -> dict[str, Any]:
            return {
                "header": {"event_id": "ev-webhook-push"},
                "event": {
                    "operator": {"open_id": "ou_shing"},
                    "action": {
                        "value": {
                            "action": "approve",
                            "hitl_id": "hitl-push-1",
                            "gate": "push",
                            "trace_id": "hitl-push-1",
                        }
                    },
                    "context": {"open_message_id": "om_wh"},
                },
            }

    response = await webhook_route.webhook_callback(Request())
    assert response.status_code == 200
    assert json.loads(response.body) == {"status": "delegated"}
    assert len(seen) == 1
    assert seen[0][1] == "http"
    assert seen[0][0].source == "http_callback"


# ── D. 审计链与证据链回读 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_channel_audit_record_and_readback_project_all_fields() -> None:
    unique = f"hitl-audit-{time.time_ns()}"
    audit = ChannelActionAudit(
        hitl_id=unique,
        trace_id=unique,
        run_id="run-audit-1",
        session_id="delivery:run-audit-1",
        gate="push",
        gate_mode="allowlist",
        decision="approve",
        effective_decision="approve",
        result="applied",
        reason="",
        approver_open_id="ou_shing",
        operator="agent:wd-channel-1-implementer",
        operator_kind="agent",
        identity_verified=True,
        channel="feishu",
        bundle_hash="b" * 64,
        head_sha="c" * 40,
        message_id="om_audit_1",
        event_id="ev_audit_1",
        event_source="long_connection",
        duration_ms=12.5,
    )
    await record_channel_action(audit)
    readback = readback_channel_evidence(
        settings.log_dir, hitl_id=unique, run_id="run-audit-1"
    )
    assert readback["channel_event_count"] == 1
    event = readback["channel_events"][0]
    assert event["channel"] == "feishu"
    assert event["gate"] == "push"
    assert event["gate_mode"] == "allowlist"
    assert event["decision"] == "approve"
    assert event["effective_decision"] == "approve"
    assert event["result"] == "applied"
    assert event["reason"] == ""
    assert event["approver_open_id"] == "ou_shing"
    assert event["operator"] == "agent:wd-channel-1-implementer"
    assert event["operator_kind"] == "agent"
    assert event["identity_verified"] is True
    assert event["run_id"] == "run-audit-1"
    assert event["hitl_id"] == unique
    assert event["trace_id"] == unique
    assert event["bundle_hash"] == "b" * 64
    assert event["head_sha"] == "c" * 40
    assert event["message_id"] == "om_audit_1"
    assert event["event_id"] == "ev_audit_1"
    assert event["event_source"] == "long_connection"
    assert event["decided_at"]
    assert event["timestamp"]
    assert readback["evidence_record_count"] >= 1
    assert readback["audit_chain"]["broken_files"] == 0


def test_read_channel_evidence_script_outputs_readable_json(
    tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    import scripts.read_channel_evidence as script

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    row = {
        "timestamp": "2027-01-02T10:00:00+00:00",
        "agent_name": "channel_approval",
        "intent": "channel_approval",
        "hitl_id": "hitl-script-1",
        "hitl_decision": "approve",
        "decision": "approve",
        "result": "applied",
        "gate": "push",
        "channel": "feishu",
        "run_id": "run-script-1",
        "message_id": "om_script",
    }
    (log_dir / "audit-2027-01-02.jsonl").write_text(
        json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    exit_code = script.main(
        [
            "--hitl-id",
            "hitl-script-1",
            "--logs-dir",
            str(log_dir),
            "--run-dir",
            str(tmp_path / "runs"),
        ]
    )
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["channel_event_count"] == 1
    assert payload["channel_events"][0]["message_id"] == "om_script"
    assert payload["evidence_record_count"] == 1


def test_legacy_hitl_request_without_channel_fields_still_deserializes() -> None:
    legacy = HitlRequest(
        session_id="legacy-session",
        trace_id="legacy-trace",
        agent_output="out",
        intent="coding",
        agent_name="coder",
        channel="feishu",
        target="oc_legacy",
    )
    assert legacy.delivery_payload == {}
    restored = HitlRequest(**json.loads(json.dumps(legacy.__dict__)))
    assert restored.delivery_payload == {}
    assert restored.trace_id == "legacy-trace"


# ── A（补）：SDK 1.12.0 WS 客户端丢弃 card 帧的桥接 ──────────────────────
# 上游 issue #126：lark_oapi.ws.Client._handle_data_frame 对 MessageType.CARD
# 直接 return（不派发 handler、不回写 ack），飞书客户端点击约 3s 后报 200671/
# 200340。_card_aware_ws_client_class 继承官方客户端只补齐 CARD 帧的派发与响应。


def _make_ws_frame(message_type: str, payload: dict[str, Any]) -> Any:
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    frame = Frame()
    frame.SeqID = 0
    frame.LogID = 0
    frame.service = 0
    frame.method = 1
    for key, value in (
        ("type", message_type),
        ("message_id", "msg-frame-1"),
        ("trace_id", "trace-frame-1"),
        ("sum", "1"),
        ("seq", "0"),
    ):
        header = frame.headers.add()
        header.key = key
        header.value = value
    frame.payload = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return frame


def _card_action_callback_payload() -> dict[str, Any]:
    return {
        "schema": "2.0",
        "header": {
            "event_id": "ev-card-frame-1",
            "event_type": "card.action.trigger",
            "token": "tok_frame",
            "create_time": "1798864194000",
            "app_id": "cli_test",
            "tenant_key": "tenant_test",
        },
        "event": {
            "operator": {"open_id": "ou_operator", "user_id": ""},
            "token": "cb_tok",
            "action": {
                "value": {
                    "action": "approve",
                    "hitl_id": "wdch1-live-633f08b824f6",
                    "gate": "push",
                },
                "tag": "button",
            },
            "host": "im_message",
            "context": {
                "open_message_id": "om_card_1",
                "open_chat_id": "oc_chat_1",
            },
        },
    }


def test_long_connection_client_is_card_aware_sdk_subclass() -> None:
    from lark_oapi.ws import Client as SdkClient

    from app.channels.feishu_long_connection import _card_aware_ws_client_class

    client_cls = _card_aware_ws_client_class()
    assert issubclass(client_cls, SdkClient)
    assert client_cls._handle_data_frame is not SdkClient._handle_data_frame


@pytest.mark.asyncio
async def test_long_connection_card_frame_dispatches_and_writes_ok_ack() -> None:
    import base64
    import http

    from lark_oapi.event.callback.model.p2_card_action_trigger import (
        CallBackToast,
        P2CardActionTriggerResponse,
    )
    from lark_oapi.event.dispatcher_handler import EventDispatcherHandler
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    from app.channels.feishu_long_connection import _card_aware_ws_client_class

    seen: list[Any] = []

    def on_card(data: Any) -> Any:
        seen.append(data)
        response = P2CardActionTriggerResponse()
        toast = CallBackToast()
        toast.type = "info"
        toast.content = "已受理，正在处理"
        response.toast = toast
        return response

    handler = (
        EventDispatcherHandler.builder("", "")
        .register_p2_card_action_trigger(on_card)
        .build()
    )
    client_cls = _card_aware_ws_client_class()
    client = client_cls("cli_test", "secret_test", event_handler=handler)
    written: list[bytes] = []

    async def fake_write(data: bytes) -> None:
        written.append(data)

    client._write_message = fake_write

    frame = _make_ws_frame("card", _card_action_callback_payload())
    await client._handle_data_frame(frame)

    assert len(seen) == 1
    assert seen[0].header.event_id == "ev-card-frame-1"
    assert seen[0].event.operator.open_id == "ou_operator"
    assert seen[0].event.action.value["hitl_id"] == "wdch1-live-633f08b824f6"
    assert seen[0].event.context.open_message_id == "om_card_1"

    assert len(written) == 1
    reply = Frame()
    reply.ParseFromString(written[0])
    headers = {header.key: header.value for header in reply.headers}
    assert headers["type"] == "card"
    assert headers["message_id"] == "msg-frame-1"
    assert "biz_rt" in headers
    body = json.loads(bytes(reply.payload).decode("utf-8"))
    assert body["code"] == http.HTTPStatus.OK
    encoded = json.loads(base64.b64decode(body["data"]).decode("utf-8"))
    assert encoded["toast"]["type"] == "info"
    assert encoded["toast"]["content"] == "已受理，正在处理"


@pytest.mark.asyncio
async def test_long_connection_card_frame_handler_error_writes_500_ack() -> None:
    import http

    from lark_oapi.event.dispatcher_handler import EventDispatcherHandler
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    from app.channels.feishu_long_connection import _card_aware_ws_client_class

    def on_card(_data: Any) -> Any:
        raise RuntimeError("handler boom")

    handler = (
        EventDispatcherHandler.builder("", "")
        .register_p2_card_action_trigger(on_card)
        .build()
    )
    client_cls = _card_aware_ws_client_class()
    client = client_cls("cli_test", "secret_test", event_handler=handler)
    written: list[bytes] = []

    async def fake_write(data: bytes) -> None:
        written.append(data)

    client._write_message = fake_write

    await client._handle_data_frame(
        _make_ws_frame("card", _card_action_callback_payload())
    )

    assert len(written) == 1
    reply = Frame()
    reply.ParseFromString(written[0])
    body = json.loads(bytes(reply.payload).decode("utf-8"))
    assert body["code"] == http.HTTPStatus.INTERNAL_SERVER_ERROR


@pytest.mark.asyncio
async def test_long_connection_frame_log_records_metadata_not_payload(caplog) -> None:
    from lark_oapi.event.callback.model.p2_card_action_trigger import (
        CallBackToast,
        P2CardActionTriggerResponse,
    )
    from lark_oapi.event.dispatcher_handler import EventDispatcherHandler

    from app.channels.feishu_long_connection import _card_aware_ws_client_class

    def on_card(_data: Any) -> Any:
        response = P2CardActionTriggerResponse()
        toast = CallBackToast()
        toast.type = "info"
        toast.content = "已受理"
        response.toast = toast
        return response

    seen_events: list[Any] = []
    handler = (
        EventDispatcherHandler.builder("", "")
        .register_p2_card_action_trigger(on_card)
        .register_p2_customized_event("probe.event_v1", seen_events.append)
        .build()
    )
    client = _card_aware_ws_client_class()(
        "cli_test", "secret_test", event_handler=handler
    )
    written: list[bytes] = []

    async def fake_write(data: bytes) -> None:
        written.append(data)

    client._write_message = fake_write
    caplog.set_level("INFO", logger="moa.channels.feishu_long_connection")

    await client._handle_data_frame(
        _make_ws_frame("card", _card_action_callback_payload())
    )
    await client._handle_data_frame(
        _make_ws_frame(
            "event",
            {
                "schema": "2.0",
                "header": {
                    "event_id": "ev-probe-1",
                    "event_type": "probe.event_v1",
                    "token": "tok_probe_secret",
                },
                "event": {"detail": "payload_body_secret"},
            },
        )
    )

    logs = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name == "moa.channels.feishu_long_connection"
    )
    assert (
        "frame_type=card event_type=card.action.trigger event_id=ev-card-frame-1 "
        "message_id=msg-frame-1 trace_id=trace-frame-1"
    ) in logs
    assert (
        "frame_type=event event_type=probe.event_v1 event_id=ev-probe-1 "
        "message_id=msg-frame-1 trace_id=trace-frame-1"
    ) in logs
    assert "ack_code=200" in logs
    assert "ou_operator" not in logs
    assert "tok_frame" not in logs
    assert "tok_probe_secret" not in logs
    assert "payload_body_secret" not in logs
    assert len(seen_events) == 1
    assert len(written) == 2
