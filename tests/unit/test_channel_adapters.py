"""WD-CHANNEL-1 契约补充 F：统一渠道接口 + 钉钉适配器（mock-only）。

覆盖：

* 渠道无关统一接口（发卡 / 收回调 / 身份映射）与适配器注册表；
* 飞书适配器兼容（allowlist / identity map / token 校验）；
* 钉钉互动卡片模板（证据摘要 + 批准/拒绝按钮 + 终态模板，按钮仅带单据标识）；
* 钉钉官方回调格式解析、签名校验、时间戳窗口与重放防护负向；
* 钉钉 mock 样本「批准 / 拒绝 / 自批拒绝」走同一套统一闸门 / 路由 / 审计；
* `channel` 来自适配器而非硬编码 feishu（旧 record 缺省兼容 feishu）。
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

import pytest

import app.routes.feishu as feishu_route
from app.audit.channel_audit import ChannelActionAudit
from app.channels.contracts import (
    ChannelApprovalAdapter,
    clear_channel_adapters,
    get_channel_adapter,
    normalize_channel,
    register_channel_adapter,
)
from app.channels.dingtalk import (
    DingTalkApprovalAdapter,
    build_dingtalk_card,
    compute_dingtalk_signature,
)
from app.channels.feishu_actions import (
    CardAction,
    EventDedupLedger,
    evaluate_card_action,
    resolve_ticket_operator,
)
from app.channels.feishu_adapter import FeishuApprovalAdapter
from app.channels.feishu_cards import ApprovalCard
from app.config import settings
from app.engine import HitlRequest, SessionStore
from apps.code_review_pipeline.delivery.feishu_approval import (
    PUSH_APPROVAL_KIND,
    read_decision,
)


class FakeStorage:
    """最小 Redis 替身（与 SessionStore 调用面一致）。"""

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
        "hitl_approver_ids": (),
        "dingtalk_approver_ids": (),
        "dingtalk_identity_map": {},
        "dingtalk_callback_secret": "test-dingtalk-secret",
        "dingtalk_outbound_enabled": False,
        "feishu_operator_open_id": "",
        "feishu_identity_map": {},
        "feishu_verification_token": "",
        "gateway_allow_insecure": "0",
        "feishu_push_approval_timeout_s": 60,
        "feishu_merge_approval_ttl_s": 3600,
        "feishu_push_approval_enabled": True,
        "feishu_long_connection_enabled": False,
        "feishu_app_id": "cli_test",
        "feishu_app_secret": "secret_test_value",
        "delivery_approval_chat_id": "cid_test",
        "delivery_run_record_dir": "",
        "code_review_merge_channel": "",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _push_hitl(
    *,
    hitl_id: str = "hitl-dt-1",
    run_id: str = "run-dt",
    bundle_hash: str = "b" * 64,
    head_sha: str = "c" * 40,
    operator_identity: str = "agent:dingtalk-mock-agent",
    operator_kind: str = "agent",
    message_id: str = "card-dt",
    target: str = "cid_mock_space",
) -> HitlRequest:
    payload: dict[str, Any] = {
        "gate": "push",
        "run_id": run_id,
        "bundle_hash": bundle_hash,
        "head_sha": head_sha,
        "operator_identity": operator_identity,
        "operator_kind": operator_kind,
        "operator_open_id": "",
        "timeout_s": 60,
    }
    if message_id:
        payload["message_id"] = message_id
    return HitlRequest(
        session_id=f"delivery:{run_id}",
        trace_id=hitl_id,
        agent_output="钉钉 mock 推送审批",
        intent=PUSH_APPROVAL_KIND,
        agent_name="delivery_push_gate",
        channel="dingtalk",
        target=target,
        created_at=time.time(),
        hitl_kind=PUSH_APPROVAL_KIND,
        delivery_payload=payload,
    )


def _run(bundle_hash: str = "b" * 64, head_sha: str = "c" * 40) -> SimpleNamespace:
    return SimpleNamespace(
        bundle=SimpleNamespace(bundle_hash=bundle_hash),
        push=SimpleNamespace(pull_request=SimpleNamespace(head_sha=head_sha)),
    )


def _dingtalk_body(
    *,
    hitl_id: str = "hitl-dt-1",
    gate: str = "push",
    action: str = "approve",
    user_id: str = "dt_shing",
    card_instance_id: str = "card-dt",
    session_id: str = "delivery:run-dt",
    trace_id: str = "",
    event_id: str = "",
    content_as_str: bool = True,
) -> dict[str, Any]:
    params = {
        "hitl_id": hitl_id,
        "gate": gate,
        "trace_id": trace_id or hitl_id,
        "session_id": session_id,
    }
    content: dict[str, Any] = {
        "cardPrivateData": {"actionIds": [action], "params": params}
    }
    body: dict[str, Any] = {
        "corpId": "ding_corp_mock",
        "userId": user_id,
        "outTrackId": f"track-{hitl_id}",
        "cardInstanceId": card_instance_id,
        "spaceType": "IM_GROUP",
        "spaceId": "cid_mock_space",
        "type": "actionCallback",
        "content": json.dumps(content, ensure_ascii=False) if content_as_str else content,
    }
    if event_id:
        body["eventId"] = event_id
    return body


def _signed_headers(
    secret: str = "test-dingtalk-secret", *, now: float
) -> tuple[dict[str, str], float]:
    timestamp = str(int(now * 1000))
    headers = {
        "timestamp": timestamp,
        "sign": compute_dingtalk_signature(timestamp, secret),
    }
    return headers, float(timestamp) / 1000.0


@pytest.fixture(autouse=True)
def _clean_registry() -> Any:
    from app.channels.feishu_actions import EVENT_LEDGER

    clear_channel_adapters()
    EVENT_LEDGER.clear()
    yield
    clear_channel_adapters()
    EVENT_LEDGER.clear()


# ── 统一接口与飞书适配器 ─────────────────────────────────────────────────


def test_channel_adapter_registry_and_normalization() -> None:
    assert normalize_channel(None) == "feishu"
    assert normalize_channel("") == "feishu"
    assert normalize_channel(" DingTalk ") == "dingtalk"
    feishu = get_channel_adapter("feishu")
    assert feishu is not None and feishu.channel == "feishu"
    legacy = get_channel_adapter("")
    assert legacy is not None and legacy.channel == "feishu"
    dingtalk = get_channel_adapter("dingtalk")
    assert dingtalk is not None and dingtalk.channel == "dingtalk"
    assert isinstance(feishu, ChannelApprovalAdapter)
    assert isinstance(dingtalk, ChannelApprovalAdapter)
    assert get_channel_adapter("slack") is None


def test_feishu_adapter_identity_allowlist_and_callback_verify() -> None:
    cfg = _settings(
        hitl_approver_ids=("ou_shing",),
        feishu_identity_map={"ou_shing": "github:shing26"},
        feishu_verification_token="tok_test",
    )
    adapter = FeishuApprovalAdapter()
    assert adapter.allowlist(cfg) == ("ou_shing",)
    mapped = adapter.map_identity("ou_shing", cfg)
    assert mapped.channel == "feishu"
    assert mapped.identity == "github:shing26"
    assert mapped.mapped is True
    unmapped = adapter.map_identity("ou_other", cfg)
    assert unmapped.identity == "feishu:ou_other"
    assert unmapped.mapped is False

    body = {
        "header": {"token": "tok_test", "event_id": "ev-feishu-1"},
        "event": {
            "operator": {"open_id": "ou_shing"},
            "action": {
                "value": {
                    "action": "approve",
                    "hitl_id": "hitl-f-1",
                    "gate": "push",
                    "trace_id": "hitl-f-1",
                }
            },
            "context": {"open_message_id": "om_f1"},
        },
    }
    result = adapter.verify_callback(body, settings_obj=cfg)
    assert result.ok is True
    assert result.action.channel == "feishu"
    assert result.action.operator_id == "ou_shing"
    assert result.action.hitl_id == "hitl-f-1"

    bad = adapter.verify_callback(
        {
            "header": {"token": "wrong"},
            "event": {"action": {"value": {"action": "approve", "hitl_id": "x"}}},
        },
        settings_obj=cfg,
    )
    assert bad.verified is False
    assert bad.reason == "unauthorized"


# ── 钉钉互动卡片模板 ──────────────────────────────────────────────────────


def test_dingtalk_card_template_has_evidence_buttons_and_terminal_state() -> None:
    card = ApprovalCard(
        session_id="delivery:run-dt",
        trace_id="hitl-dt-1",
        agent_name="delivery_push_gate",
        intent=PUSH_APPROVAL_KIND,
        agent_output="推送审批",
        channel="dingtalk",
        target="dt_chat",
        hitl_kind=PUSH_APPROVAL_KIND,
        applicant="agent:dingtalk-mock-agent",
        hitl_id="hitl-dt-1",
        gate="push",
        evidence_lines=(
            "**Run**: run-dt",
            f"**HEAD SHA**: `{'a' * 40}`",
            f"**Bundle**: `{'b' * 64}`",
            "**验证结论**: PASS",
        ),
    )
    adapter = DingTalkApprovalAdapter()
    payload = adapter.build_approval_card(card)
    assert payload["header"]["title"]["text"] == "moa-gateway - 人工审批请求"
    markdown = "\n".join(
        item["text"] for item in payload["contents"] if item.get("type") == "markdown"
    )
    assert "run-dt" in markdown
    assert "a" * 40 in markdown
    assert "b" * 64 in markdown
    assert "PASS" in markdown
    assert "agent:dingtalk-mock-agent" in markdown
    actions = next(
        item["actions"] for item in payload["contents"] if item.get("type") == "action"
    )
    assert [item["actionId"] for item in actions] == ["approve", "reject"]
    for item in actions:
        params = item["params"]
        assert set(params) <= {"hitl_id", "gate", "trace_id", "session_id"}
        assert params["hitl_id"] == "hitl-dt-1"
        assert params["gate"] == "push"
        for forbidden in ("decision", "operator", "identity", "approver"):
            assert forbidden not in params

    terminal = ApprovalCard(
        session_id="delivery:run-dt",
        trace_id="hitl-dt-1",
        agent_name="delivery_push_gate",
        intent=PUSH_APPROVAL_KIND,
        agent_output="已批准推送",
        channel="dingtalk",
        target="dt_chat",
        hitl_kind="push_resolved_approved",
        show_meta=False,
        show_trace=False,
    )
    tpayload = adapter.build_approval_card(terminal)
    assert tpayload["header"]["title"]["text"] == "moa-gateway - 推送已批准"
    assert all(item.get("type") != "action" for item in tpayload["contents"])
    assert "已批准推送" in build_dingtalk_card(terminal)["contents"][0]["text"]


# ── 钉钉回调格式解析 / 验签 / 时间戳 / 重放 ──────────────────────────────


def test_dingtalk_callback_verify_parse_and_identity_mapping() -> None:
    cfg = _settings(
        dingtalk_approver_ids=("dt_shing",),
        dingtalk_identity_map={"dt_shing": "github:shing26"},
        dingtalk_callback_secret="test-dingtalk-secret",
    )
    adapter = DingTalkApprovalAdapter(
        secret="test-dingtalk-secret", replay_ledger=EventDedupLedger()
    )
    body = _dingtalk_body(
        hitl_id="hitl-dt-parse",
        action="reject",
        event_id="ev-dt-parse",
        card_instance_id="card-parse",
    )
    headers, now = _signed_headers(now=1_800_000_000.0)
    result = adapter.verify_callback(body, headers=headers, now=now, settings_obj=cfg)
    assert result.ok is True
    action = result.action
    assert action.channel == "dingtalk"
    assert action.source == "http_callback"
    assert action.action == "reject"
    assert action.hitl_id == "hitl-dt-parse"
    assert action.gate == "push"
    assert action.operator_id == "dt_shing"
    assert action.message_id == "card-parse"
    assert action.chat_id == "cid_mock_space"
    assert action.event_id == "ev-dt-parse"

    mapped = adapter.map_identity("dt_shing", cfg)
    assert mapped.channel == "dingtalk"
    assert mapped.identity == "github:shing26"
    assert mapped.mapped is True
    unmapped = adapter.map_identity("dt_other", cfg)
    assert unmapped.identity == "dingtalk:dt_other"
    assert unmapped.mapped is False
    assert adapter.allowlist(cfg) == ("dt_shing",)
    fallback_cfg = _settings(
        dingtalk_approver_ids=(), hitl_approver_ids=("dt_fallback",)
    )
    assert adapter.allowlist(fallback_cfg) == ("dt_fallback",)

    # content 也可直接是对象形式
    obj_body = _dingtalk_body(hitl_id="hitl-dt-obj", content_as_str=False)
    obj_headers, obj_now = _signed_headers(now=1_800_000_100.0)
    obj_result = adapter.verify_callback(
        obj_body, headers=obj_headers, now=obj_now, settings_obj=cfg
    )
    assert obj_result.ok is True
    assert obj_result.action.hitl_id == "hitl-dt-obj"


def test_dingtalk_verify_rejects_bad_signature_stale_timestamp_and_replay() -> None:
    cfg = _settings(dingtalk_callback_secret="test-dingtalk-secret")
    adapter = DingTalkApprovalAdapter(
        secret="test-dingtalk-secret",
        replay_ledger=EventDedupLedger(),
        max_skew_s=300,
    )
    body = _dingtalk_body(hitl_id="hitl-dt-neg", event_id="ev-dt-neg")
    headers, now = _signed_headers(now=1_800_000_000.0)

    bad_sign = adapter.verify_callback(
        body,
        headers={"timestamp": headers["timestamp"], "sign": "invalid-sign"},
        now=now,
        settings_obj=cfg,
    )
    assert bad_sign.verified is False
    assert bad_sign.reason == "bad_signature"
    assert bad_sign.action is None

    missing = adapter.verify_callback(
        body, headers={"sign": headers["sign"]}, now=now, settings_obj=cfg
    )
    assert missing.verified is False
    assert missing.reason == "missing_signature"

    stale_headers, stale_ts = _signed_headers(now=1_800_000_000.0 - 3600)
    stale = adapter.verify_callback(
        body, headers=stale_headers, now=now, settings_obj=cfg
    )
    assert stale.verified is False
    assert stale.reason == "timestamp_expired"

    first = adapter.verify_callback(body, headers=headers, now=now, settings_obj=cfg)
    assert first.ok is True
    replay = adapter.verify_callback(body, headers=headers, now=now, settings_obj=cfg)
    assert replay.verified is False
    assert replay.reason == "replay"
    assert replay.action is None

    no_secret = DingTalkApprovalAdapter(
        secret="", replay_ledger=EventDedupLedger()
    ).verify_callback(
        body,
        headers=headers,
        now=now,
        settings_obj=_settings(dingtalk_callback_secret=""),
    )
    assert no_secret.verified is False
    assert no_secret.reason == "secret_missing"


# ── 钉钉 mock 样本走同一闸门 / 路由 / 审计 ───────────────────────────────


def test_gate_uses_dingtalk_adapter_for_allowlist_identity_and_unsupported_channel() -> None:
    cfg = _settings(
        hitl_approver_ids=(),
        dingtalk_approver_ids=("dt_shing",),
        dingtalk_identity_map={"dt_shing": "github:shing26"},
        gateway_allow_insecure="0",
    )
    hitl = _push_hitl(
        hitl_id="hitl-dt-gate",
        operator_identity="github:shing26",
        operator_kind="human",
    )

    def _action(**overrides: Any) -> CardAction:
        base: dict[str, Any] = {
            "action": "approve",
            "hitl_id": "hitl-dt-gate",
            "gate": "push",
            "trace_id": "hitl-dt-gate",
            "session_id": "delivery:run-dt",
            "operator_id": "dt_shing",
            "message_id": "card-dt",
            "source": "http_callback",
            "channel": "dingtalk",
        }
        base.update(overrides)
        return CardAction(**base)

    self_verdict = evaluate_card_action(
        _action(),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: _run(),
    )
    assert self_verdict.allowed is False
    assert self_verdict.reason == "self_approval"
    assert self_verdict.channel == "dingtalk"
    assert self_verdict.gate_mode == "allowlist"

    outsider = evaluate_card_action(
        _action(operator_id="dt_outsider"),
        settings_obj=cfg,
        get_hitl=lambda _id: hitl,
        run_lookup=lambda _id: _run(),
    )
    assert outsider.allowed is False
    assert outsider.reason == "not_allowlisted"
    assert outsider.channel == "dingtalk"

    agent_hitl = _push_hitl(hitl_id="hitl-dt-agent")
    allowed = evaluate_card_action(
        _action(hitl_id="hitl-dt-agent", trace_id="hitl-dt-agent"),
        settings_obj=cfg,
        get_hitl=lambda _id: agent_hitl,
        run_lookup=lambda _id: _run(),
    )
    assert allowed.allowed is True
    assert allowed.identity_verified is True
    assert allowed.operator == "agent:dingtalk-mock-agent"
    assert allowed.channel == "dingtalk"

    unsupported = evaluate_card_action(
        _action(channel="slack"),
        settings_obj=cfg,
        get_hitl=lambda _id: agent_hitl,
        run_lookup=lambda _id: _run(),
    )
    assert unsupported.allowed is False
    assert unsupported.reason == "unsupported_channel"

    legacy = evaluate_card_action(
        CardAction(
            action="approve",
            hitl_id="hitl-dt-agent",
            gate="push",
            trace_id="hitl-dt-agent",
            session_id="delivery:run-dt",
            operator_id="dt_shing",
            message_id="card-dt",
            source="http_callback",
        ),
        settings_obj=_settings(hitl_approver_ids=("ou_shing",)),
        get_hitl=lambda _id: agent_hitl,
        run_lookup=lambda _id: _run(),
    )
    # 缺省 channel 兼容为 feishu：用飞书白名单/身份命名空间判定
    assert legacy.channel == "feishu"
    assert legacy.allowed is False
    assert legacy.reason == "not_allowlisted"


class _RecordingSender:
    def __init__(self) -> None:
        self.sent: list[Any] = []
        self.updates: list[tuple[str, Any]] = []

    async def send_card_with_id(self, card: Any) -> str:
        self.sent.append(card)
        return "om_dt_sent"

    async def update_card(self, message_id: str, card: Any) -> bool:
        self.updates.append((message_id, card))
        return True


def _route_env(
    monkeypatch: pytest.MonkeyPatch,
    store: SessionStore,
    *,
    sender: _RecordingSender | None = None,
    **settings_overrides: Any,
) -> list[ChannelActionAudit]:
    audits: list[ChannelActionAudit] = []

    async def fake_record(audit: ChannelActionAudit) -> None:
        audits.append(audit)

    async def fake_send(target: str, text: str, trace_id: str) -> None:
        return None

    async def fake_log(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(feishu_route, "engine", SimpleNamespace(session_store=store))
    monkeypatch.setattr(
        feishu_route,
        "delivery_run_store",
        SimpleNamespace(load=lambda _id: _run()),
    )
    monkeypatch.setattr(
        feishu_route, "merge_store", SimpleNamespace(get=lambda _identity: None)
    )
    monkeypatch.setattr(feishu_route, "record_channel_action", fake_record)
    monkeypatch.setattr(feishu_route, "_safe_send", fake_send)
    monkeypatch.setattr(feishu_route, "log_request", fake_log)
    monkeypatch.setattr(feishu_route, "_feishu_card_sender", lambda: None)
    base = _settings()
    for key in (
        "hitl_approver_ids",
        "dingtalk_approver_ids",
        "dingtalk_identity_map",
        "dingtalk_callback_secret",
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
    if sender is not None:
        register_channel_adapter(
            DingTalkApprovalAdapter(
                sender=sender,
                outbound_enabled=True,
                replay_ledger=EventDedupLedger(),
            )
        )
    return audits


@pytest.mark.asyncio
async def test_dingtalk_mock_samples_approve_reject_and_self_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _RecordingSender()
    store = SessionStore(storage=FakeStorage())
    audits = _route_env(
        monkeypatch,
        store,
        sender=recorder,
        hitl_approver_ids=(),
        dingtalk_approver_ids=("dt_shing",),
        dingtalk_identity_map={"dt_shing": "github:shing26"},
        dingtalk_callback_secret="test-dingtalk-secret",
        gateway_allow_insecure="0",
    )
    adapter = get_channel_adapter("dingtalk")
    assert adapter is not None
    now = 1_800_000_000.0

    # 样本 1：批准（operator=agent，approver=Shing 的钉钉映射）
    store.store_hitl(
        "hitl-dt-approve",
        _push_hitl(hitl_id="hitl-dt-approve", message_id="card-approve"),
    )
    approve_body = _dingtalk_body(
        hitl_id="hitl-dt-approve",
        action="approve",
        card_instance_id="card-approve",
        event_id="ev-dt-approve",
    )
    approve_headers, _ = _signed_headers(now=now)
    verified = adapter.verify_callback(
        approve_body, headers=approve_headers, now=now, settings_obj=settings
    )
    assert verified.ok is True
    response = await feishu_route._process_card_action(
        verified.action, reply_mode="dingtalk"
    )
    assert response.status_code == 200
    decision = read_decision(store, "hitl-dt-approve")
    assert decision is not None
    assert decision["decision"] == "approve"
    assert decision["channel"] == "dingtalk"
    assert decision["gate"] == "allowlist"
    assert decision["identity_verified"] is True
    assert store.get_hitl("hitl-dt-approve") is None
    audit = audits[-1]
    assert audit.channel == "dingtalk"
    assert audit.gate == "push"
    assert audit.gate_mode == "allowlist"
    assert audit.result == "applied"
    assert audit.reason == ""
    assert audit.decision == "approve"
    assert audit.effective_decision == "approve"
    assert audit.approver_open_id == "dt_shing"
    assert audit.operator == "agent:dingtalk-mock-agent"
    assert audit.identity_verified is True
    assert audit.message_id == "card-approve"
    assert audit.event_id == "ev-dt-approve"
    assert recorder.updates and recorder.updates[-1][0] == "card-approve"
    terminal_card = recorder.updates[-1][1]
    assert terminal_card.channel == "dingtalk"
    assert terminal_card.hitl_kind == "push_resolved_approved"
    assert build_dingtalk_card(terminal_card)["header"]["title"]["text"] == (
        "moa-gateway - 推送已批准"
    )

    # 样本 2：拒绝
    store.store_hitl(
        "hitl-dt-reject",
        _push_hitl(hitl_id="hitl-dt-reject", message_id="card-reject"),
    )
    reject_body = _dingtalk_body(
        hitl_id="hitl-dt-reject",
        action="reject",
        card_instance_id="card-reject",
        event_id="ev-dt-reject",
    )
    reject_headers, _ = _signed_headers(now=now + 1)
    verified_reject = adapter.verify_callback(
        reject_body, headers=reject_headers, now=now + 1, settings_obj=settings
    )
    assert verified_reject.ok is True
    reject_response = await feishu_route._process_card_action(
        verified_reject.action, reply_mode="dingtalk"
    )
    assert reject_response.status_code == 200
    reject_decision = read_decision(store, "hitl-dt-reject")
    assert reject_decision is not None
    assert reject_decision["decision"] == "reject"
    assert reject_decision["reason"] == "rejected_by_human"
    assert reject_decision["channel"] == "dingtalk"
    reject_audit = audits[-1]
    assert reject_audit.channel == "dingtalk"
    assert reject_audit.gate_mode == "allowlist"
    assert reject_audit.result == "applied"
    assert reject_audit.effective_decision == "reject"
    assert reject_audit.reason == ""
    assert recorder.updates[-1][0] == "card-reject"
    assert recorder.updates[-1][1].hitl_kind == "push_resolved_rejected"

    # 样本 3：自批拒绝（approver 映射到 github:shing26 == operator）
    store.store_hitl(
        "hitl-dt-self",
        _push_hitl(
            hitl_id="hitl-dt-self",
            operator_identity="github:shing26",
            operator_kind="human",
            message_id="card-self",
        ),
    )
    self_body = _dingtalk_body(
        hitl_id="hitl-dt-self",
        action="approve",
        card_instance_id="card-self",
        event_id="ev-dt-self",
    )
    self_headers, _ = _signed_headers(now=now + 2)
    verified_self = adapter.verify_callback(
        self_body, headers=self_headers, now=now + 2, settings_obj=settings
    )
    assert verified_self.ok is True
    self_response = await feishu_route._process_card_action(
        verified_self.action, reply_mode="dingtalk"
    )
    assert self_response.status_code == 409
    assert json.loads(self_response.body)["status"] == "self_approval"
    self_decision = read_decision(store, "hitl-dt-self")
    assert self_decision is not None
    assert self_decision["decision"] == "reject"
    assert self_decision["reason"] == "self_approval"
    assert self_decision["decision"] != "approve"
    self_audits = [item for item in audits if item.hitl_id == "hitl-dt-self"]
    assert len(self_audits) == 1
    self_audit = self_audits[0]
    assert self_audit.channel == "dingtalk"
    assert self_audit.gate_mode == "allowlist"
    assert not self_audit.gate_mode.startswith("insecure_")
    assert self_audit.result == "denied"
    assert self_audit.reason == "self_approval"
    assert self_audit.effective_decision == "reject"
    assert self_audit.identity_verified is False

    applied = [item for item in audits if item.result == "applied"]
    assert len(applied) == 2
    assert all(item.channel == "dingtalk" for item in audits)
    assert all(item.gate_mode == "allowlist" for item in audits)

    # 重放同一签名请求：adapter 直接拒绝，不会再触发决策/审计
    replay = adapter.verify_callback(
        approve_body, headers=approve_headers, now=now, settings_obj=settings
    )
    assert replay.verified is False
    assert replay.reason == "replay"
    assert len([item for item in audits if item.result == "applied"]) == 2


@pytest.mark.asyncio
async def test_dingtalk_duplicate_event_and_double_click_apply_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _RecordingSender()
    store = SessionStore(storage=FakeStorage())
    audits = _route_env(
        monkeypatch,
        store,
        sender=recorder,
        dingtalk_approver_ids=("dt_shing",),
        dingtalk_identity_map={"dt_shing": "github:shing26"},
        gateway_allow_insecure="0",
    )
    adapter = get_channel_adapter("dingtalk")
    assert adapter is not None
    store.store_hitl(
        "hitl-dt-dup",
        _push_hitl(hitl_id="hitl-dt-dup", message_id="card-dup"),
    )
    headers, now = _signed_headers(now=1_800_000_000.0)
    first_body = _dingtalk_body(
        hitl_id="hitl-dt-dup",
        action="approve",
        card_instance_id="card-dup",
        event_id="ev-dt-dup-1",
    )
    first = adapter.verify_callback(
        first_body, headers=headers, now=now, settings_obj=settings
    )
    assert first.ok is True
    response = await feishu_route._process_card_action(
        first.action, reply_mode="dingtalk"
    )
    assert response.status_code == 200
    decision = read_decision(store, "hitl-dt-dup")
    assert decision is not None and decision["decision"] == "approve"

    # 同 event_id 重投 → duplicate，不重复生效
    replay = await feishu_route._process_card_action(
        first.action, reply_mode="dingtalk"
    )
    assert replay.status_code == 409
    assert json.loads(replay.body)["status"] == "duplicate"

    # 同卡片第二次点击（新事件）→ already_decided / already_claimed，不重复生效
    second_headers, second_now = _signed_headers(now=1_800_000_010.0)
    second_body = _dingtalk_body(
        hitl_id="hitl-dt-dup",
        action="approve",
        card_instance_id="card-dup",
        event_id="ev-dt-dup-2",
    )
    second = adapter.verify_callback(
        second_body, headers=second_headers, now=second_now, settings_obj=settings
    )
    assert second.ok is True
    second_response = await feishu_route._process_card_action(
        second.action, reply_mode="dingtalk"
    )
    assert second_response.status_code == 409
    assert json.loads(second_response.body)["status"] in (
        "already_claimed",
        "already_decided",
    )
    assert read_decision(store, "hitl-dt-dup") == decision
    applied = [item for item in audits if item.result == "applied"]
    assert len(applied) == 1
    denied_reasons = [item.reason for item in audits if item.result == "denied"]
    assert "duplicate" in denied_reasons
    assert any(
        reason in ("already_claimed", "already_decided") for reason in denied_reasons
    )
    assert all(item.channel == "dingtalk" for item in audits)
