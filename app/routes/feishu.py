from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import os
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.audit.channel_audit import ChannelActionAudit, record_channel_action
from app.channels.base import ChannelMessage
from app.channels.contracts import get_channel_adapter, normalize_channel
from app.channels.feishu import FeishuChannelAdapter, FeishuConfig
from app.channels.feishu_actions import (
    CardAction,
    EVENT_LEDGER,
    GateVerdict,
    card_action_from_body,
    evaluate_card_action,
    parse_merge_identity,
    ticket_gate,
)
from app.channels.feishu_auth import FeishuAuthConfig, FeishuTokenProvider
from app.channels.feishu_cards import ApprovalCard, FeishuCardSender
from app.channels.feishu_event import parse_feishu_event
from app.channels.feishu_long_connection import FeishuLongConnection
from app.channels.feishu_signature import verify_verification_token
from app.config import settings
from app.deps import (
    adapter,
    delivery_run_store,
    engine,
    memory,
    merge_store,
    pipeline,
)
from app.middleware.auth import approver_gate_error, insecure_mode_enabled
from app.middleware.request_logger import bind_trace, log_request
from app.models.errors import ErrorCode
from app.fsm.state_machine import Event as FsmEvent
from app.models.events import MoAEvent, new_trace_id
from app.pipeline import PipelineResult
from apps.code_review_pipeline.delivery.audit import WalDeliveryAudit
from apps.code_review_pipeline.delivery.feishu_approval import (
    PUSH_APPROVAL_KIND,
    read_decision,
    shared_storage_available,
    write_decision,
)
from apps.code_review_pipeline.merge_executor import MergeExecutor
from apps.code_review_pipeline.merge_state import (
    InvalidMergeTransition,
    MergeState,
)
from apps.code_review_pipeline.merge_store import MergeNotFound
from apps.code_review_pipeline.notifications.merge_notifier import MergeNotifier
from apps.code_review_pipeline.routing.github_provider import build_github_client


router = APIRouter()
_adapter = None
_long_connection: FeishuLongConnection | None = None
_seen_events = set()
_MAX_SEEN = 100
# fire-and-forget 的 HITL 闭环任务必须持引用：asyncio 只保留弱引用，
# 请求作用域结束后任务可能被 GC 回收、中途静默消失（官方文档明确警告）。
_background_tasks: set[asyncio.Task] = set()
_review_store = None
# Review-card callbacks are low volume. Serialize them inside the gateway so a
# double-click cannot write two conflicting human-decision audits before the
# database state transition rejects the loser.
_review_action_lock = asyncio.Lock()

logger = logging.getLogger("moa.routes.feishu")


def _get_review_store():
    global _review_store
    if _review_store is None:
        from apps.code_review_pipeline.storage.review_store import build_review_store

        _review_store = build_review_store()
    return _review_store


def _review_task_id(trace_id: str) -> str:
    return trace_id.removeprefix("cr_")


def _review_finding_dicts(findings: tuple[object, ...]) -> tuple[dict, ...]:
    return tuple(
        {
            "finding_uid": item.finding_uid,
            "severity": item.severity,
            "file": item.file,
            "line": item.line,
            "title": item.title,
            "description": item.description,
            "suggestion": item.suggestion,
            "evidence": list(item.evidence),
        }
        for item in findings
        if getattr(item, "status", "") == "published"
    )

async def get_adapter():
    global _adapter
    if _adapter is not None:
        return _adapter
    app_id = settings.feishu_app_id
    app_secret = settings.feishu_app_secret
    if app_id and app_secret:
        auth = FeishuTokenProvider(FeishuAuthConfig(app_id=app_id, app_secret=app_secret))
        _adapter = FeishuChannelAdapter(FeishuConfig(app_id=app_id, app_secret=app_secret), auth=auth)
    return _adapter

def _dedup(event_id: str) -> bool:
    global _seen_events
    if event_id in _seen_events:
        return False
    _seen_events.add(event_id)
    if len(_seen_events) > _MAX_SEEN:
        _seen_events.clear()
    return True


async def _safe_send(target: str, text: str, trace_id: str) -> None:
    adp = await get_adapter()
    if not adp:
        logger.error("card_action adapter is None; drop reply to %s", target)
        return
    await adp.send(ChannelMessage(channel="feishu", target=target, text=text, trace_id=trace_id))


_DENIED_MESSAGES: dict[str, str] = {
    "not_allowlisted": "你没有审批该请求的权限",
    "wrong_gate": "卡片 gate 与单据不匹配，已拒绝（wrong_gate）",
    "self_approval": "不能批准自己发起的审批（self_approval）",
    "operator_unverified": "无法证明操作者与审批人不同人（operator_unverified）",
    "bundle_mismatch": "bundle 已变化或记录不存在，本次审批作废（bundle_mismatch）",
    "head_mismatch": "HEAD 已变化，本次审批作废（head_mismatch）",
    "expired": "该审批已过期，本次点击无效（expired）",
    "expired_local": "该审批已失效（审批可能已处理，或服务重启过），请重新发起该请求",
    "storage_unavailable": "审批存储不可用（Redis 未连接），本次点击未记录",
    "already_claimed": "该审批请求已失效或已被处理",
    "already_decided": "该审批请求已失效或已被处理",
    "duplicate": "该审批请求已失效或已被处理",
    "invalid_ticket": "卡片缺少有效单据标识",
    "unknown_action": "未知卡片动作",
    "untrusted_source": "卡片动作来源不可信",
}

_DENIED_STATUS_CODES: dict[str, int] = {
    "not_allowlisted": 403,
    "wrong_gate": 409,
    "self_approval": 409,
    "operator_unverified": 409,
    "bundle_mismatch": 409,
    "head_mismatch": 409,
    "expired": 410,
    "expired_local": 410,
    "storage_unavailable": 503,
    "already_claimed": 409,
    "already_decided": 409,
    "duplicate": 409,
    "invalid_ticket": 400,
    "unknown_action": 400,
    "untrusted_source": 403,
}


def _card_action_target(action: CardAction, verdict: GateVerdict | None = None) -> str:
    if verdict is not None and verdict.target:
        return verdict.target
    return action.chat_id or action.session_id or action.hitl_id


def _delivery_run_lookup(run_id: str) -> Any:
    return delivery_run_store.load(run_id)


def _merge_record_lookup(hitl_id: str):
    identity = parse_merge_identity(hitl_id)
    if identity is None:
        return None
    return merge_store.get(identity)


def _push_decision_exists(hitl_id: str) -> bool:
    try:
        return read_decision(engine.session_store, hitl_id) is not None
    except Exception:  # noqa: BLE001 - 查询已决标记失败按未决处理，不吞掉异常
        return False


def _merge_decision_exists(verdict: GateVerdict) -> bool:
    try:
        record = _merge_record_lookup(verdict.hitl_id)
    except Exception:  # noqa: BLE001 - 查询合并记录失败按未决处理
        return False
    if record is None:
        return False
    state = str(getattr(record, "state", "") or "")
    return state not in ("", "awaiting_approval")


def _any_decision_exists(hitl_id: str) -> bool:
    if _push_decision_exists(hitl_id):
        return True
    try:
        record = _merge_record_lookup(hitl_id)
    except Exception:  # noqa: BLE001 - 查询合并记录失败按未决处理
        return False
    if record is None:
        return False
    return str(getattr(record, "state", "") or "") not in ("", "awaiting_approval")


def _audit_for_action(
    action: CardAction,
    verdict: GateVerdict,
    *,
    result: str,
    effective_decision: str = "",
) -> ChannelActionAudit:
    duration_ms = max(0.0, round((time.time() - action.received_at) * 1000, 1))
    channel = normalize_channel(
        getattr(action, "channel", "") or getattr(verdict, "channel", "")
    )
    return ChannelActionAudit(
        hitl_id=verdict.hitl_id or action.hitl_id,
        trace_id=verdict.trace_id or action.trace_id or action.hitl_id,
        run_id=verdict.run_id,
        session_id=action.session_id or verdict.target,
        gate=verdict.gate or action.gate or "chat",
        gate_mode=verdict.gate_mode,
        decision=action.action,
        effective_decision=effective_decision,
        result=result,
        reason=verdict.reason,
        approver_open_id=action.operator_id,
        operator=verdict.operator,
        operator_kind=verdict.operator_kind,
        identity_verified=verdict.identity_verified,
        channel=channel,
        bundle_hash=verdict.bundle_hash,
        head_sha=verdict.head_sha,
        message_id=verdict.message_id or action.message_id,
        event_id=action.event_id,
        event_source=action.source,
        duration_ms=duration_ms,
    )


def _feishu_card_sender() -> FeishuCardSender | None:
    app_id = str(getattr(settings, "feishu_app_id", "") or "").strip()
    app_secret = str(getattr(settings, "feishu_app_secret", "") or "").strip()
    if not app_id or not app_secret:
        return None
    auth = FeishuTokenProvider(FeishuAuthConfig(app_id=app_id, app_secret=app_secret))
    return FeishuCardSender(auth)


def _card_sender_for_channel(channel: str) -> Any:
    """Resolve the terminal-card sender for a channel adapter.

    Feishu keeps the historical ``_feishu_card_sender()`` hook (tests monkeypatch
    it); other adapters expose their injected/mock-only sender via ``get_sender``.
    """
    key = normalize_channel(channel)
    if key == "feishu":
        return _feishu_card_sender()
    adapter_obj = get_channel_adapter(key)
    if adapter_obj is None:
        return None
    getter = getattr(adapter_obj, "get_sender", None)
    return getter() if callable(getter) else None


async def _update_push_terminal_card(
    hitl: Any,
    verdict: GateVerdict,
    *,
    kind: str,
    text: str,
) -> None:
    """Best-effort terminal card update for push approval; never changes decision."""
    message_id = str(
        verdict.message_id
        or (getattr(hitl, "delivery_payload", None) or {}).get("message_id")
        or ""
    )
    if not message_id:
        return
    channel = normalize_channel(
        getattr(verdict, "channel", "") or getattr(hitl, "channel", "")
    )
    sender = _card_sender_for_channel(channel)
    if sender is None:
        return
    card = ApprovalCard(
        session_id=f"delivery:{verdict.run_id}" if verdict.run_id else verdict.hitl_id,
        trace_id=verdict.hitl_id,
        agent_name=str(getattr(hitl, "agent_name", "") or "delivery_push_gate"),
        intent=str(getattr(hitl, "intent", "") or PUSH_APPROVAL_KIND),
        agent_output=text,
        channel=channel,
        target=verdict.target,
        hitl_kind=kind,
        show_meta=False,
        show_trace=False,
    )
    try:
        await sender.update_card(message_id, card)
    except Exception:  # noqa: BLE001 - 卡片终态是展示层，失败不影响已生效决策与审计
        logger.warning(
            "failed to update push approval card hitl_id=%s kind=%s",
            verdict.hitl_id,
            kind,
            exc_info=True,
        )


async def _update_merge_expired_card(verdict: GateVerdict) -> None:
    """Best-effort terminal card update when a merge approval click is expired."""
    identity = parse_merge_identity(verdict.hitl_id)
    if identity is None:
        return
    try:
        record = merge_store.get(identity)
    except Exception:  # noqa: BLE001 - 改卡前读记录失败只告警，不影响拒绝结论
        logger.warning(
            "failed to read merge record for expired click %s",
            verdict.hitl_id,
            exc_info=True,
        )
        return
    if record is None:
        return
    try:
        await _merge_notifier().send_resolved_card(
            record, "failed", "审批已过期（expired）"
        )
    except Exception:  # noqa: BLE001 - 改卡是展示层：失败只告警，不改变拒绝与审计
        logger.warning(
            "failed to resolve expired merge card for %s",
            verdict.hitl_id,
            exc_info=True,
        )


async def _write_push_decision_only(
    *,
    hitl: Any,
    hitl_id: str,
    action: str,
    decision: str,
    reason: str,
    gate: str,
    identity_verified: bool,
    operator_id: str,
    session_id: str,
    trace_id: str,
    message: str,
    notify: bool = True,
    channel: str = "feishu",
) -> bool:
    payload = dict(getattr(hitl, "delivery_payload", None) or {})
    ttl_s = max(60, int(settings.feishu_push_approval_timeout_s) + 60)
    human_latency_ms = (
        round((time.time() - hitl.created_at) * 1000, 1)
        if getattr(hitl, "created_at", 0.0) > 0
        else 0.0
    )
    decision_payload = {
        "decision": decision,
        "approver": operator_id,
        "channel": normalize_channel(channel),
        "identity_verified": bool(identity_verified),
        "gate": gate,
        "bundle_hash": str(payload.get("bundle_hash", "")),
        "reason": reason,
    }
    stored = write_decision(
        engine.session_store,
        hitl_id,
        decision_payload,
        ttl_s=ttl_s,
    )
    guard_action = (
        f"push_approval_{reason or decision}" if stored else "push_approval_write_failed"
    )
    await log_request(
        None,
        200,
        0.0,
        session_id=session_id,
        agent_name=hitl.agent_name,
        intent=hitl.intent,
        guard_action=guard_action,
        input_text="",
        output_text=json.dumps(payload, ensure_ascii=False)[:2000],
        hitl_decision=decision if stored else "error",
        hitl_duration_ms=human_latency_ms,
        hitl_kind=hitl.hitl_kind,
        hitl_operator=operator_id,
    )
    if not stored:
        message = "审批决定未能写入共享存储（Redis 未连接），请检查后重试"
    if notify:
        reply_target = getattr(hitl, "target", "") or session_id
        await _safe_send(reply_target, message, trace_id)
    return bool(stored)


async def _process_hitl_card(
    action: str,
    trace_id: str,
    session_id: str,
    operator_id: str = "",
    *,
    hitl_id: str = "",
    gate: str = "",
    message_id: str = "",
    chat_id: str = "",
    event_id: str = "",
    source: str = "http_callback",
    value: dict[str, Any] | None = None,
    reply_mode: str = "feishu",
) -> JSONResponse:
    """Backwards-compatible entry; all paths normalize into one canonical action."""
    resolved_hitl_id = hitl_id or trace_id or session_id
    card_action = CardAction(
        action=action,
        hitl_id=resolved_hitl_id,
        gate=gate,
        trace_id=trace_id,
        session_id=session_id,
        operator_id=operator_id,
        message_id=message_id,
        chat_id=chat_id or session_id,
        event_id=event_id,
        source=source,
        value=dict(value or {}),
    )
    return await _process_card_action(card_action, reply_mode=reply_mode)


def _card_action_from_http_event(
    body: dict[str, Any], parsed: dict[str, Any], event_id: str = ""
) -> CardAction:
    """Build the canonical CardAction for an HTTP card callback body."""
    action_value = parsed.get("action", {})
    if not isinstance(action_value, dict):
        action_value = {}
    action = action_value.get("action", "")
    trace_id = action_value.get("trace_id", "")
    parsed_chat_id = parsed.get("chat_id", "")
    session_id = action_value.get("session_id") or parsed_chat_id
    card_action = card_action_from_body(body, source="http_callback")
    if card_action is not None:
        return card_action
    return CardAction(
        action=action,
        hitl_id=(
            action_value.get("hitl_id")
            or trace_id
            or action_value.get("session_id")
            or ""
        ),
        gate=str(action_value.get("gate") or ""),
        trace_id=trace_id,
        session_id=session_id,
        operator_id=str(parsed.get("operator_id") or ""),
        message_id=str(parsed.get("message_id") or ""),
        chat_id=str(parsed_chat_id or ""),
        event_id=str(parsed.get("event_id") or event_id or ""),
        source="http_callback",
        value=dict(action_value),
    )


async def _record_duplicate_card_action(card_action: CardAction) -> None:
    """Write the same duplicate-denied audit for long connection and HTTP replays."""
    trace_id = card_action.trace_id or card_action.hitl_id or card_action.session_id
    hitl_id = card_action.hitl_id or trace_id
    logger.info(
        "card_action duplicate event_id=%s hitl_id=%s ignored",
        card_action.event_id,
        hitl_id,
    )
    existing = None
    try:
        existing = engine.session_store.get_hitl(hitl_id)
    except Exception:  # noqa: BLE001 - 重复事件降级审计只补定位字段
        existing = None
    duplicate_verdict = GateVerdict(
        allowed=False,
        reason="duplicate",
        gate=(card_action.gate or "").strip().lower()
        or (ticket_gate(existing) if existing is not None else "chat"),
        hitl=existing,
        hitl_id=hitl_id,
        trace_id=trace_id,
        run_id=str((getattr(existing, "delivery_payload", None) or {}).get("run_id", ""))
        if existing is not None
        else "",
        message_id=card_action.message_id,
    )
    await record_channel_action(
        _audit_for_action(card_action, duplicate_verdict, result="denied")
    )


async def _process_card_action(
    card_action: CardAction, *, reply_mode: str = "feishu"
) -> JSONResponse:
    """Canonical card-action pipeline shared by long connection and HTTP callbacks."""
    trace_id = card_action.trace_id or card_action.hitl_id or card_action.session_id
    hitl_id = card_action.hitl_id or trace_id
    target = _card_action_target(card_action)
    notify = reply_mode == "feishu"
    started = time.time()
    outcome = "channel_action_rejected"
    bind_trace(trace_id)
    if not card_action.trace_id and hitl_id:
        logger.warning(
            "card_action 未携带 trace_id，本次决策无法按 trace 回流评测（hitl_id=%s）",
            hitl_id,
        )
    if card_action.event_id and not EVENT_LEDGER.mark_action(card_action):
        await _record_duplicate_card_action(card_action)
        return JSONResponse({"status": "duplicate"}, status_code=409)
    try:
        verdict = evaluate_card_action(
            card_action,
            settings_obj=settings,
            get_hitl=engine.session_store.get_hitl,
            run_lookup=_delivery_run_lookup,
            merge_lookup=_merge_record_lookup,
            decision_exists=_any_decision_exists,
        )
        if not verdict.allowed:
            reason = verdict.reason
            if reason in ("already_claimed", "already_decided"):
                # 并发/连点/已决后的第一次点击：写一条 denied 审计（D.1/D.2，
                # 原因即 already_*/duplicate），但绝不写第二条生效决定（C.4）。
                await record_channel_action(
                    _audit_for_action(card_action, verdict, result="denied")
                )
                message = _DENIED_MESSAGES.get(reason, "该审批请求已失效或已被处理")
                if notify:
                    await _safe_send(target, message, trace_id)
                return JSONResponse(
                    {"status": reason, "message": message},
                    status_code=_DENIED_STATUS_CODES.get(reason, 409),
                )
            consumed = None
            if verdict.consume_for_denial and verdict.hitl_id:
                consumed = engine.session_store.pop_hitl(verdict.hitl_id)
                if consumed is None:
                    message = "该审批请求已失效或已被处理"
                    claimed = GateVerdict(
                        allowed=False,
                        reason=(
                            "already_decided"
                            if _any_decision_exists(verdict.hitl_id)
                            else "already_claimed"
                        ),
                        gate=verdict.gate,
                        gate_mode=verdict.gate_mode,
                        hitl_id=verdict.hitl_id,
                        trace_id=verdict.trace_id,
                        run_id=verdict.run_id,
                        bundle_hash=verdict.bundle_hash,
                        head_sha=verdict.head_sha,
                        message_id=verdict.message_id,
                        target=verdict.target,
                    )
                    await record_channel_action(
                        _audit_for_action(card_action, claimed, result="denied")
                    )
                    if notify:
                        await _safe_send(target, message, trace_id)
                    return JSONResponse(
                        {"status": "already_claimed", "message": message},
                        status_code=409,
                    )
            message = _DENIED_MESSAGES.get(reason, "该审批被拒绝")
            if verdict.gate == "push" and verdict.effective_decision and consumed is not None:
                stored = await _write_push_decision_only(
                    hitl=consumed,
                    hitl_id=verdict.hitl_id,
                    action=card_action.action,
                    decision=verdict.effective_decision,
                    reason=reason,
                    gate=verdict.gate_mode,
                    identity_verified=verdict.identity_verified,
                    operator_id=card_action.operator_id,
                    session_id=card_action.session_id,
                    trace_id=trace_id,
                    message=message,
                    notify=notify,
                    channel=card_action.channel,
                )
                await _update_push_terminal_card(
                    consumed,
                    verdict,
                    kind="push_resolved_expired" if verdict.expired else "push_resolved_rejected",
                    text=(
                        "⏰ 审批已过期，未推送"
                        if verdict.expired
                        else f"🚫 审批被拒绝（{reason}）"
                    ),
                )
                if stored:
                    outcome = "push_denied_decision_recorded"
            await record_channel_action(
                _audit_for_action(
                    card_action,
                    verdict,
                    result="denied",
                    effective_decision=verdict.effective_decision,
                )
            )
            if verdict.gate == "merge" and verdict.expired:
                await _update_merge_expired_card(verdict)
            if notify and not (
                verdict.gate == "push"
                and verdict.effective_decision
                and consumed is not None
            ):
                await _safe_send(target, message, trace_id)
            logger.info(
                "card_action denied reason=%s hitl_id=%s event_id=%s source=%s",
                reason,
                hitl_id,
                card_action.event_id,
                card_action.source,
            )
            return JSONResponse(
                {"status": reason, "message": message},
                status_code=_DENIED_STATUS_CODES.get(reason, 409),
            )

        if verdict.gate == "push" and not shared_storage_available(engine.session_store):
            verdict.allowed = False
            verdict.reason = "storage_unavailable"
            await record_channel_action(
                _audit_for_action(card_action, verdict, result="denied")
            )
            message = _DENIED_MESSAGES["storage_unavailable"]
            if notify:
                await _safe_send(target, message, trace_id)
            return JSONResponse(
                {"status": "storage_unavailable", "message": message},
                status_code=503,
            )

        hitl = engine.session_store.pop_hitl(hitl_id)
        if hitl is None:
            if verdict.gate == "push":
                reason = "already_decided" if _push_decision_exists(hitl_id) else "already_claimed"
            elif verdict.gate == "merge":
                reason = "already_decided" if _merge_decision_exists(verdict) else "already_claimed"
            else:
                reason = "already_claimed"
            claimed = GateVerdict(
                allowed=False,
                reason=reason,
                gate=verdict.gate,
                gate_mode=verdict.gate_mode,
                hitl_id=verdict.hitl_id,
                trace_id=verdict.trace_id,
                run_id=verdict.run_id,
                bundle_hash=verdict.bundle_hash,
                head_sha=verdict.head_sha,
                message_id=verdict.message_id,
                target=verdict.target,
            )
            await record_channel_action(
                _audit_for_action(card_action, claimed, result="denied")
            )
            message = _DENIED_MESSAGES[reason]
            logger.warning("card_action hitl not available hitl_id=%s reason=%s", hitl_id, reason)
            if notify:
                await _safe_send(target, message, trace_id)
            return JSONResponse({"status": reason, "message": message}, status_code=409)

        verdict.hitl = hitl
        if verdict.gate == "merge":
            response = await _handle_merge_approval(
                hitl_id=hitl_id,
                action=card_action.action,
                operator_id=card_action.operator_id,
                session_id=card_action.session_id or target,
                trace_id=card_action.trace_id or hitl_id,
                created_at=getattr(hitl, "created_at", 0.0),
                verdict=verdict,
                card_action=card_action,
                notify=notify,
            )
            if response.status_code == 200:
                await record_channel_action(
                    _audit_for_action(
                        card_action,
                        verdict,
                        result="applied",
                        effective_decision=card_action.action,
                    )
                )
            elif response.status_code == 409:
                verdict.reason = "stale"
                await record_channel_action(
                    _audit_for_action(card_action, verdict, result="denied")
                )
            else:
                verdict.reason = "merge_execution_failed"
                await record_channel_action(
                    _audit_for_action(card_action, verdict, result="denied")
                )
            outcome = f"merge_{card_action.action}"
            return response

        if verdict.gate == "push":
            result = await _handle_push_approval_decision(
                hitl=hitl,
                hitl_id=hitl_id,
                action=card_action.action,
                operator_id=card_action.operator_id,
                session_id=card_action.session_id,
                trace_id=card_action.trace_id or hitl_id,
                verdict=verdict,
                card_action=card_action,
                notify=notify,
                channel=card_action.channel,
            )
            effective = "approve" if card_action.action == "approve" else "reject"
            if result.get("stored"):
                await record_channel_action(
                    _audit_for_action(
                        card_action,
                        verdict,
                        result="applied",
                        effective_decision=effective,
                    )
                )
                kind = (
                    "push_resolved_approved"
                    if effective == "approve"
                    else "push_resolved_rejected"
                )
                await _update_push_terminal_card(
                    hitl,
                    verdict,
                    kind=kind,
                    text=(
                        f"✅ 已批准推送（审批人 {card_action.operator_id}）"
                        if effective == "approve"
                        else f"🚫 已拒绝推送（审批人 {card_action.operator_id}）"
                    ),
                )
                outcome = f"push_approval_{effective}"
            else:
                verdict.reason = "decision_write_failed"
                await record_channel_action(
                    _audit_for_action(card_action, verdict, result="denied")
                )
                outcome = "push_approval_write_failed"
            return JSONResponse(
                {
                    "status": result.get("status", outcome),
                    "decision": effective if result.get("stored") else "",
                    "hitl_id": hitl_id,
                },
                status_code=200 if result.get("stored") else 503,
            )

        response = await _handle_chat_card_action(
            card_action=card_action,
            verdict=verdict,
            hitl=hitl,
            started=started,
            notify=notify,
        )
        return response
    except Exception:  # noqa: BLE001 - 卡片动作处理：任意失败记录并回告用户，回调必须闭环
        outcome = "hitl_error"
        logger.exception(
            "card_action processing failed trace=%s action=%s",
            trace_id,
            card_action.action,
        )
        try:
            if notify:
                await _safe_send(target, "处理审批时出错了，请稍后重试", trace_id)
        except Exception:  # noqa: BLE001 - 错误通知失败只记录，不能掩盖原始错误
            logger.exception("card_action error notify also failed trace=%s", trace_id)
        return JSONResponse(
            {"status": "error", "message": "处理审批时出错了，请稍后重试"},
            status_code=500,
        )
    finally:
        logger.info(
            "card_action closed trace=%s action=%s outcome=%s duration_ms=%s",
            trace_id,
            card_action.action,
            outcome,
            round((time.time() - started) * 1000, 1),
        )


async def _handle_chat_card_action(
    *,
    card_action: CardAction,
    verdict: GateVerdict,
    hitl: Any,
    started: float,
    notify: bool,
) -> JSONResponse:
    """Existing chat HITL semantics, after the shared gate/atomic claim."""
    trace_id = card_action.trace_id or hitl.trace_id or verdict.hitl_id
    session_id = hitl.session_id or card_action.session_id
    action = card_action.action
    duration_ms = 0.0
    ctx, expired = await engine.decide_hitl(
        session_id=session_id,
        trace_id=card_action.trace_id or verdict.hitl_id,
        approve=(action == "approve"),
    )
    human_latency_ms = (
        round((time.time() - hitl.created_at) * 1000, 1)
        if getattr(hitl, "created_at", 0.0) > 0
        else 0.0
    )
    if expired:
        duration_ms = round((time.time() - started) * 1000, 1)
        await log_request(
            None,
            200,
            duration_ms,
            session_id=session_id,
            agent_name=hitl.agent_name,
            intent=hitl.intent,
            guard_action="hitl_expired",
            input_text="",
            output_text=hitl.agent_output[:2000],
            hitl_decision=action,
            hitl_duration_ms=human_latency_ms,
            hitl_kind=hitl.hitl_kind,
            hitl_operator=card_action.operator_id,
        )
        verdict.reason = "expired"
        verdict.expired = True
        await record_channel_action(
            _audit_for_action(card_action, verdict, result="denied", effective_decision="")
        )
        if notify:
            await _safe_send(
                session_id,
                _DENIED_MESSAGES["expired_local"],
                trace_id,
            )
        return JSONResponse(
            {"status": "expired", "message": _DENIED_MESSAGES["expired_local"]},
            status_code=410,
        )
    if action == "approve":
        adapted = adapter.adapt(hitl.agent_output, channel=hitl.channel, target=hitl.target)
        final_text = adapted.text or hitl.agent_output
        body = "✅ 已批准，以下是输出：\n" + final_text
    else:
        final_text = "已拒绝，输出已按你的选择丢弃"
        body = "❌ 已拒绝，输出已按你的选择丢弃"
    try:
        memory.resolve_pending(
            hitl.session_id or session_id, trace_id, final_text
        )
    except Exception:  # noqa: BLE001 - 历史写回旁路：失败只告警，审批结果已经生效
        logger.warning(
            "feishu hitl history write-back failed session=%s trace=%s",
            hitl.session_id or session_id,
            trace_id,
            exc_info=True,
        )
    duration_ms = round((time.time() - started) * 1000, 1)
    await log_request(
        None,
        200,
        duration_ms,
        session_id=session_id,
        agent_name=hitl.agent_name,
        intent=hitl.intent,
        guard_action=f"hitl_{action}",
        input_text="",
        output_text=hitl.agent_output[:2000],
        hitl_decision=action,
        hitl_duration_ms=human_latency_ms,
        hitl_kind=hitl.hitl_kind,
        hitl_operator=card_action.operator_id,
    )
    verdict.reason = ""
    await record_channel_action(
        _audit_for_action(
            card_action,
            verdict,
            result="applied",
            effective_decision=action,
        )
    )
    if notify:
        await _safe_send(session_id, body, trace_id)
    if action == "approve":
        return JSONResponse(
            {
                "trace_id": trace_id,
                "state": getattr(ctx, "state", None).value if ctx is not None else "",
                "text": final_text,
                "status": "approved",
            }
        )
    return JSONResponse(
        {
            "trace_id": trace_id,
            "state": getattr(ctx, "state", None).value if ctx is not None else "",
            "status": "rejected",
        }
    )


async def _handle_push_approval_decision(
    *,
    hitl: Any,
    hitl_id: str,
    action: str,
    operator_id: str,
    session_id: str,
    trace_id: str,
    verdict: GateVerdict | None = None,
    card_action: CardAction | None = None,
    notify: bool = True,
    channel: str = "feishu",
) -> dict[str, Any]:
    """A1 推送审批回调：只写 decision，不执行推送。

    身份、gate、过期、bundle/HEAD 与 approver≠operator 已由统一闸门判定；
    本函数只负责写共享 decision 与回告，保留旧内部调用的兼容回退。
    """
    payload = dict(getattr(hitl, "delivery_payload", None) or {})
    reply_target = getattr(hitl, "target", "") or session_id
    if not shared_storage_available(engine.session_store):
        if notify:
            await _safe_send(
                reply_target,
                _DENIED_MESSAGES["storage_unavailable"],
                trace_id,
            )
        return {"status": "storage_unavailable", "stored": False}

    if verdict is None:
        # 仅兼容旧内部调用；正常入口都会传入 evaluate_card_action 的 verdict。
        base_gate = "allowlist" if settings.hitl_approver_ids else "insecure_allowlist_empty"
        resolved = evaluate_card_action(
            CardAction(
                action=action,
                hitl_id=hitl_id,
                gate="push",
                trace_id=trace_id,
                session_id=session_id,
                operator_id=operator_id,
                channel=channel,
            ),
            settings_obj=settings,
            get_hitl=lambda _hitl_id: hitl,
            run_lookup=_delivery_run_lookup,
        )
        if not resolved.allowed:
            desired = resolved.effective_decision or "reject"
            stored = await _write_push_decision_only(
                hitl=hitl,
                hitl_id=hitl_id,
                action=action,
                decision=desired,
                reason=resolved.reason,
                gate=resolved.gate_mode or base_gate,
                identity_verified=resolved.identity_verified,
                operator_id=operator_id,
                session_id=session_id,
                trace_id=trace_id,
                message=_DENIED_MESSAGES.get(resolved.reason, "该审批被拒绝"),
                notify=notify,
                channel=channel,
            )
            return {
                "status": resolved.reason,
                "stored": stored,
                "decision": desired if stored else "",
            }
        verdict = resolved

    effective = "approve" if action == "approve" else "reject"
    reason = "" if effective == "approve" else "rejected_by_human"
    message = (
        "✅ 已批准推送；操作者终端将继续执行"
        if effective == "approve"
        else "❌ 已拒绝推送"
    )
    stored = await _write_push_decision_only(
        hitl=hitl,
        hitl_id=hitl_id,
        action=action,
        decision=effective,
        reason=reason,
        gate=verdict.gate_mode or ("allowlist" if settings.hitl_approver_ids else "fail_closed"),
        identity_verified=verdict.identity_verified,
        operator_id=operator_id,
        session_id=session_id,
        trace_id=trace_id,
        message=message,
        notify=notify,
        channel=channel,
    )
    return {
        "status": "approved" if effective == "approve" else "rejected",
        "stored": stored,
        "decision": effective if stored else "",
    }


async def _process_review_card_action(
    *,
    action: str,
    value: dict,
    operator_id: str,
    session_id: str,
    event_id: str,
    message_id: str = "",
) -> None:
    """Handle per-finding feedback and the terminal publish/reject decisions.

    This path is intentionally separate from chat HITL and merge approval. It
    only acts on persisted review findings and never calls the merge API.
    """
    trace_id = str(value.get("trace_id") or "")
    head_sha = str(value.get("head_sha") or "")
    gate_error = approver_gate_error(
        operator_id,
        settings.hitl_approver_ids,
        raw_insecure=settings.gateway_allow_insecure,
    )
    if gate_error is not None:
        logger.warning("review card action rejected: %s trace=%s", gate_error, trace_id)
        await _safe_send(session_id, "你没有审批该请求的权限", trace_id)
        return
    if not trace_id:
        await _safe_send(session_id, "卡片缺少 trace_id，已忽略", trace_id)
        return
    if not settings.code_review_finding_feedback_enabled:
        await _safe_send(session_id, "PR finding 反馈闭环当前已关闭", trace_id)
        return

    store = _get_review_store()
    record = store.get(trace_id)
    if record is None:
        await _safe_send(session_id, "审查记录不存在或已过期", trace_id)
        return
    current_trace = store.current_trace_id(record.repo, record.pr_number)
    if current_trace and current_trace != trace_id:
        await _safe_send(session_id, "该卡片对应的审查版本已过期，请使用最新卡片", trace_id)
        return
    identity = (record.repo, record.pr_number, record.head_sha)
    if head_sha and head_sha != record.head_sha:
        await _safe_send(session_id, "该卡片对应的 head SHA 已过期，请使用最新卡片", trace_id)
        return
    review_run_id = str(value.get("review_run_id") or "")
    if review_run_id != record.review_run_id:
        await _safe_send(session_id, "该卡片对应的审查运行版本已过期，请使用最新卡片", trace_id)
        return
    state = store.get_task_state(identity)
    recorded_review_id = store.get_posted_review_id(identity)
    if action == "review_publish" and recorded_review_id and state != "posting":
        await _safe_send(
            session_id,
            f"该审查已写回 GitHub（already_posted, review={recorded_review_id}）",
            trace_id,
        )
        return
    posting_retry = action == "review_publish" and state == "posting"
    if state not in {"running", "waiting_approval"} and not posting_retry:
        await _safe_send(session_id, f"当前任务状态为 {state or 'unknown'}，不能再执行该操作", trace_id)
        return

    if action == "review_finding_feedback":
        await _record_review_feedback(
            store=store,
            record=record,
            value=value,
            operator_id=operator_id,
            session_id=session_id,
            event_id=event_id,
            message_id=message_id,
        )
        return
    if action not in {"review_publish", "review_reject"}:
        logger.warning("unknown review card action=%s trace=%s", action, trace_id)
        return

    status = store.feedback_status(trace_id)
    if not status.complete and not posting_retry:
        await _safe_send(
            session_id,
            f"还有 {status.total_findings - status.labelled_findings} 条 finding 未标注",
            trace_id,
        )
        return

    # Feedback can span minutes. Recheck immediately before the terminal action;
    # the database transition remains the authoritative final guard.
    current_trace = store.current_trace_id(record.repo, record.pr_number)
    if current_trace and current_trace != trace_id:
        await _safe_send(
            session_id,
            "该卡片对应的审查版本已过期，请使用最新卡片",
            trace_id,
        )
        return

    # Finding pages are delivered while the worker remains ``running`` so a
    # crash before notification is still reclaimable. A terminal action that
    # arrives before the worker's final transition can safely establish the
    # waiting state itself once every finding has been labelled.
    if state == "running":
        try:
            store.transition_task(
                identity,
                "request_approval",
                expected_review_run_id=record.review_run_id,
            )
        except Exception:  # noqa: BLE001 - 幂等转换：任意异常先查当前状态，只有已是 waiting_approval 才吞，其余原样上抛
            current = store.get_task_state(identity)
            if current != "waiting_approval":
                raise

    findings = store.list_findings(trace_id)
    if action == "review_publish":
        from apps.code_review_pipeline.approval import approve_task

        github = build_github_client()
        try:
            outcome = await approve_task(
                store,
                github,
                identity,
                trace_id,
                operator=operator_id,
                summary=(
                    f"moa code review: `{_review_task_id(trace_id)}`\n\n"
                    f"人工已逐条标注 {status.total_findings} 条 finding。"
                ),
                findings=_review_finding_dicts(findings),
                require_feedback=True,
                dry_run=settings.code_review_publish_dry_run,
                expected_review_run_id=record.review_run_id,
            )
        except Exception as exc:  # noqa: BLE001 - review 写回：任意失败告知用户并停止成功路径，不能假装已写回
            logger.exception("review publish failed trace=%s", trace_id)
            await _safe_send(session_id, f"写回 GitHub 失败：{exc}", trace_id)
            return
        finally:
            close = getattr(github, "aclose", None)
            if close is not None:
                await close()
        if outcome.status == "dry_run":
            message = "审批已通过，但 CODE_REVIEW_PUBLISH_DRY_RUN 已开启；本次未写回 GitHub"
        else:
            message = (
                "已批准并写回 GitHub"
                f"（{outcome.status}, review={outcome.review_id or '-'}）"
            )
        await _safe_send(session_id, message, trace_id)
        return

    from apps.code_review_pipeline.approval import reject_task

    await reject_task(
        store,
        identity,
        trace_id,
        operator=operator_id,
        reason="rejected from Feishu finding review",
        expected_review_run_id=record.review_run_id,
    )
    await _safe_send(session_id, "已拒绝，未写回 GitHub", trace_id)


async def _process_review_card_action_serialized(**kwargs) -> None:
    async with _review_action_lock:
        await _process_review_card_action(**kwargs)


async def _record_review_feedback(
    *,
    store,
    record,
    value: dict,
    operator_id: str,
    session_id: str,
    event_id: str,
    message_id: str = "",
) -> None:
    from apps.code_review_pipeline.schemas.feedback import FindingFeedback

    disposition = str(value.get("disposition") or "")
    finding_uid = str(value.get("finding_uid") or "")
    reason_code = str(value.get("reason_code") or "")
    if not finding_uid:
        await _safe_send(session_id, "卡片缺少 finding_uid，已忽略", record.trace_id)
        return
    if not event_id:
        await _safe_send(
            session_id,
            "卡片回调缺少 event_id，无法保证反馈幂等，已忽略",
            record.trace_id,
        )
        return
    callback_event_id = event_id
    try:
        feedback = FindingFeedback(
            event_id=callback_event_id,
            trace_id=record.trace_id,
            finding_uid=finding_uid,
            disposition=disposition,
            reason_code=reason_code,
            actor=operator_id,
            created_at=datetime.now(timezone.utc).isoformat(),
            review_run_id=record.review_run_id,
        )
        inserted = store.record_feedback(feedback)
    except ValueError as exc:
        await _safe_send(session_id, f"反馈未保存：{exc}", record.trace_id)
        return
    if not inserted:
        logger.info("duplicate finding feedback event=%s trace=%s", callback_event_id, record.trace_id)
        return

    status = store.feedback_status(record.trace_id)
    if message_id:
        from apps.code_review_pipeline.notifications.feishu_notifier import (
            FeishuReviewNotifier,
        )

        updated = await FeishuReviewNotifier.from_env().update_feedback_card(
            message_id=message_id,
            trace_id=record.trace_id,
            repo=record.repo,
            pr_number=record.pr_number,
            head_sha=record.head_sha,
            review_run_id=record.review_run_id,
            findings=store.list_findings(record.trace_id),
            feedback_by_uid={
                uid: event.disposition
                for uid, event in status.latest_human_by_finding.items()
            },
            page=int(value.get("page") or 1),
            total_pages=int(value.get("total_pages") or 1),
        )
        if not updated:
            logger.warning("feedback card update failed trace=%s", record.trace_id)
    if status.complete:
        from apps.code_review_pipeline.notifications.feishu_notifier import (
            FeishuReviewNotifier,
        )

        sent = await FeishuReviewNotifier.from_env().send_publish_control(
            trace_id=record.trace_id,
            repo=record.repo,
            pr_number=record.pr_number,
            head_sha=record.head_sha,
            review_run_id=record.review_run_id,
        )
        if not sent:
            logger.warning("publish control card not sent trace=%s", record.trace_id)
            await _safe_send(
                session_id,
                "标注已保存，但发布控制卡发送失败；请重新点击任一 finding 标注按钮以重试",
                record.trace_id,
            )
    else:
        await _safe_send(
            session_id,
            f"已记录，还差 {status.total_findings - status.labelled_findings} 条 finding",
            record.trace_id,
        )

@router.post("/feishu/event")
async def feishu_event(request: Request):
    # 卡片回调有 3 秒响应窗口，处理耗时必须可观测（否则只能猜是不是网络）。
    started = time.monotonic()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - 请求体解析：任意解析失败返回 400，回调端点不能 500
        return JSONResponse({"error":"invalid_json"}, status_code=400)
    if isinstance(body, dict) and body.get("encrypt"):
        # 加密模式未实现（见 README 已知边界）。此前这种请求落到 "ignored" 分支被**静默丢弃**
        # ——配了加密后收不到任何事件、日志里也看不出原因。现在明确报错（2026-09-23）。
        logger.error(
            "feishu_event 收到加密事件（body.encrypt）但加密模式未实现："
            "请在开放平台关闭加密，或先实现 AES 解密 + X-Lark-Signature 校验"
        )
        return JSONResponse({"error": "encrypted_events_unsupported"}, status_code=400)
    if not verify_verification_token(
        body,
        settings.feishu_verification_token,
        allow_insecure=insecure_mode_enabled(settings.gateway_allow_insecure),
    ):
        # 此前本函数只看顶层 token，而 v2 的 token 在 header.token —— 于是"配了也
        # 从不比对"，等于这道门一直开着（2026-09-23 修）。拒绝时打点便于现网定位：
        # 若真实回调被拒，说明平台带的字段位置与我实现的不一致。
        logger.warning(
            "feishu_event rejected by token check: has_top_token=%s has_header_token=%s configured=%s",
            isinstance(body.get("token"), str) and bool(body.get("token")),
            isinstance(body.get("header"), dict) and bool(body["header"].get("token")),
            bool(settings.feishu_verification_token),
        )
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    header = body.get("header", {}) if isinstance(body.get("header"), dict) else {}
    event_id = header.get("event_id", body.get("event_id", ""))
    if event_id and not _dedup(event_id):
        # 卡片回调必须回**空对象**（2026-09-29 修）：返回 {"msg": ...} 会被客户端当成
        # 卡片更新去解析、解析失败即报 200341。而重投很容易走到这里——第一次响应慢、
        # 平台重投同一条，第二投就命中本分支。重复的卡片动作与长连接路径同口径写
        # duplicate denied 审计；非卡片事件重投仍按原行为忽略并回 {}。
        duplicate_parsed = parse_feishu_event(body)
        if duplicate_parsed.get("event_type") == "card_action":
            duplicate_action = _card_action_from_http_event(
                body, duplicate_parsed, str(event_id)
            )
            if duplicate_action.action and duplicate_action.hitl_id:
                await _record_duplicate_card_action(duplicate_action)
        logger.info("feishu_event duplicate event_id=%s（重投，已忽略）", event_id)
        return JSONResponse({})

    parsed = parse_feishu_event(body)
    logger.info(
        "feishu_event_parsed event_type=%s event_id=%s",
        parsed["event_type"],
        parsed.get("event_id") or event_id,
    )

    if parsed["event_type"] == "url_verification":
        return JSONResponse({"challenge": parsed["challenge"]})
    if parsed["event_type"] == "card_action":
        action_value = parsed.get("action", {})
        if not isinstance(action_value, dict):
            action_value = {}
        action = action_value.get("action", "")
        trace_id = action_value.get("trace_id", "")
        parsed_chat_id = parsed.get("chat_id", "")
        session_id = action_value.get("session_id") or parsed_chat_id
        logger.info("card_action action=%s trace_id=%s chat_id=%s", action, trace_id, session_id)

        if action in ("approve", "reject"):
            card_action = _card_action_from_http_event(body, parsed, str(event_id or ""))
            # 飞书卡片回调有 3 秒响应窗口：真正的 HITL 闭环（FSM 推进、输出
            # 送达、审计留痕）必须异步执行、响应先行——在响应前 await 飞书
            # API 发消息会撑爆窗口，客户端报 200341"出错了，请稍后重试"。
            task = asyncio.create_task(
                _process_card_action(card_action, reply_mode="feishu")
            )
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
        elif action in ("review_finding_feedback", "review_publish", "review_reject"):
            task = asyncio.create_task(
                _process_review_card_action_serialized(
                    action=action,
                    value=action_value,
                    operator_id=parsed.get("operator_id") or "",
                    session_id=session_id,
                    event_id=str(parsed.get("event_id") or body.get("event_id") or ""),
                    message_id=str(parsed.get("message_id") or ""),
                )
            )
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
        else:
            logger.warning("card_action 未知动作，已忽略 action=%r trace=%s", action, trace_id)
        # 卡片回调响应契约：HTTP 200 + 空对象即"已受理"；返回业务结构会被
        # 客户端当作卡片更新解析失败，同样触发 200341。
        # elapsed 是**服务端**受理耗时。飞书窗口是 3000ms——若这里只有几十毫秒而客户端
        # 仍报 200341，那就是网络往返（Funnel 多一跳）吃掉了窗口，不是服务端卡住；
        # 这条日志就是为了把这两种情况分开，而不是继续猜。
        logger.info(
            "card_action 已受理 action=%s elapsed_ms=%.1f（飞书窗口 3000ms）",
            action, (time.monotonic() - started) * 1000,
        )
        return JSONResponse({})
    if parsed["event_type"] not in ("event_callback", "im.message.receive_v1"):
        return JSONResponse({"msg":"ignored"})
    if not parsed["text"] or not parsed["chat_id"]:
        return JSONResponse({"msg":"no_content"})

    sid = parsed["chat_id"]
    moa_event = MoAEvent(
        trace_id=new_trace_id(), event=FsmEvent.MESSAGE_RECEIVED,
        session_id=sid, text=parsed["text"],
        context={"source": "feishu_event"},
        user_id=parsed.get("sender_id", ""),
    )
    try:
        result = await pipeline.run(moa_event, channel="feishu", target=sid, request=request)
    except Exception:  # noqa: BLE001 - 管线执行：任意失败转 error 结果并继续走回复路径
        import traceback
        traceback.print_exc()
        logger.exception("pipeline.run failed for trace_id=%s", moa_event.trace_id)
        result = PipelineResult(
            trace_id=moa_event.trace_id, state="", intent="", text="抱歉，处理消息时出错了",
            status="error", error_code=ErrorCode.INTERNAL_ERROR.value,
        )
    logger.info(
        "pipeline.run result trace_id=%s status=%s code=%s intent=%s text=%s",
        result.trace_id, result.status, result.error_code or "-", result.intent, result.text,
    )

    if result.status == "pending_review":
        reply = "输出需要人工审批"
    elif result.status == "suspended":
        reply = "已检测到敏感内容，消息已挂起"
    elif result.status == "reset":
        reply = result.text
    elif result.status == "error":
        reply = "抱歉，处理消息时出错了"
    else:
        reply = result.text

    adp = await get_adapter()
    if adp:
        await adp.send(ChannelMessage(channel="feishu", target=sid, text=reply, trace_id=result.trace_id))
    return JSONResponse({"msg":"ok"})


async def _handle_merge_approval(
    *,
    hitl_id: str,
    action: str,
    operator_id: str,
    session_id: str,
    trace_id: str,
    created_at: float = 0.0,
    verdict: GateVerdict | None = None,
    card_action: CardAction | None = None,
    notify: bool = True,
) -> JSONResponse:
    """ADR-021 合并审批回调：执行合并、写审计、**把结果回给发起人**。

    **不走** ``engine.decide_hitl()``：合并审批是独立的写操作，与聊天 FSM 的
    会话状态无关。

    ``session_id`` 是卡片回调里的 ``chat_id``（见 ``feishu_event`` 的
    ``parsed["chat_id"]``），可以直接当 ``_safe_send`` 的收件人。此前本函数收下它
    却从不发消息，成功路径只返回一个飞书不认识的 JSON——人点了"批准"，合并确实
    执行了，但**界面上什么也不会发生**（2026-10-09 实测）。
    """
    from apps.code_review_pipeline.task_audit import record_human_decision

    executor = MergeExecutor(
        merge_store,
        build_github_client(),
        run_store=delivery_run_store,
        audit=WalDeliveryAudit(),
    )
    try:
        outcome = await executor.execute(hitl_id, action, operator_id)
    except (InvalidMergeTransition, MergeNotFound) as exc:
        # 卡片已失效：CI 转红 / 别人先点了 / PR 已合并。门禁没有被绕过（状态机
        # 拒绝了动作），但用户看到的不该是"合并执行失败"的 500。这里只读状态、
        # 改卡和回话，绝不写决策审计，也不做任何状态迁移。
        return await _handle_stale_merge_approval(
            exc,
            hitl_id=hitl_id,
            session_id=session_id,
            trace_id=trace_id,
            notify=notify,
        )
    except Exception as exc:  # noqa: BLE001 - 合并执行：任意失败记录并回告用户，审批结果不能静默
        logger.exception("merge approval execution failed: %s", exc)
        if notify:
            await _safe_send(session_id, f"⚠️ 合并执行失败：{exc}", trace_id)
        return JSONResponse(
            {"error": "merge_execution_failed", "message": str(exc)},
            status_code=500,
        )

    # 写审计：谁批的、批了什么、从挂起到决定花了多久。duration 与
    # /webhook/callback 同一语义——dashboard 的"人工审批耗时分布"读的就是它。
    duration_ms = (
        round((time.time() - created_at) * 1000, 1) if created_at > 0 else 0.0
    )
    try:
        await record_human_decision(
            task_id=hitl_id,
            repo=hitl_id.split("#")[0],
            operator=operator_id,
            decision=action,
            duration_ms=duration_ms,
            run_id=str(getattr(verdict, "run_id", "") or ""),
            trace_id=trace_id,
            bundle_hash=str(getattr(verdict, "bundle_hash", "") or ""),
            identity_verified=bool(getattr(verdict, "identity_verified", False)),
            channel="feishu",
            gate=str(getattr(verdict, "gate", "merge") or "merge"),
            result="applied",
            reason="",
            approver_open_id=operator_id,
            head_sha=str(getattr(verdict, "head_sha", "") or ""),
            message_id=str(
                getattr(verdict, "message_id", "")
                or (getattr(card_action, "message_id", "") if card_action else "")
            ),
            event_id=str(getattr(card_action, "event_id", "") if card_action else ""),
            hitl_id=hitl_id,
        )
    except Exception:  # noqa: BLE001 - 人工决策审计：审计旁路任意失败只记录，不影响合并结果
        logger.exception("failed to record human decision for %s", hitl_id)

    await _resolve_merge_card(hitl_id, outcome, operator_id)

    if outcome.merged:
        logger.info("merge approval done: %s merged as %s", hitl_id, outcome.sha)
        if notify:
            await _safe_send(
                session_id,
                f"✅ 已批准，PR 已合并\n{hitl_id}\nmerge sha: {outcome.sha}",
                trace_id,
            )
        return JSONResponse({
            "trace_id": trace_id,
            "status": "merged",
            "sha": outcome.sha,
        })
    if outcome.status == "rejected":
        logger.info("merge approval done: %s rejected by %s", hitl_id, operator_id)
        if notify:
            await _safe_send(session_id, f"❌ 已拒绝，未合并\n{hitl_id}", trace_id)
    else:
        logger.warning("merge approval failed: %s status=%s", hitl_id, outcome.status)
        if notify:
            await _safe_send(
                session_id,
                f"⚠️ 合并失败：{outcome.message or outcome.status}\n{hitl_id}",
                trace_id,
            )
    return JSONResponse({
        "trace_id": trace_id,
        "status": outcome.status,
        "message": outcome.message,
    })


async def _handle_stale_merge_approval(
    exc: InvalidMergeTransition | MergeNotFound,
    *,
    hitl_id: str,
    session_id: str,
    trace_id: str,
    notify: bool = True,
) -> JSONResponse:
    """失效审批卡回调：回 409，并把卡片改成终态（展示层失败不影响结论）。

    ``InvalidMergeTransition.state`` 是状态机拒绝动作时看到的**真实状态**，文案
    优先用它；``MergeNotFound`` 没有状态，记录也读不到时用 ``missing``。
    """
    identity = _parse_merge_identity(hitl_id)
    record = None
    if identity is not None:
        try:
            record = merge_store.get(identity)
        except Exception:  # noqa: BLE001 - 读记录失败只告警，409 结论不变
            logger.warning(
                "failed to read merge record for stale callback %s",
                hitl_id,
                exc_info=True,
            )

    if isinstance(exc, InvalidMergeTransition):
        state = getattr(exc.state, "value", str(exc.state))
    elif record is not None:
        state = record.state
    else:
        state = "missing"

    already_merged = record is not None and record.state == MergeState.MERGED.value
    if already_merged:
        message = "✅ 该 PR 已合并"
        resolved, detail = "merged", record.merged_sha or record.head_sha
    else:
        message = f"⚠️ 该审批卡已失效（当前状态：{state}）"
        resolved, detail = "failed", f"审批卡已失效（当前状态：{state}）"

    if record is not None:
        try:
            await _merge_notifier().send_resolved_card(record, resolved, detail)
        except Exception:  # noqa: BLE001 - 改卡是展示层：失败只告警，不改变 409
            logger.warning(
                "failed to resolve stale merge card for %s", hitl_id, exc_info=True
            )

    if notify:
        try:
            await _safe_send(session_id, message, trace_id)
        except Exception:  # noqa: BLE001 - 回话失败只告警，不改变 409
            logger.warning(
                "failed to notify stale merge callback for %s", hitl_id, exc_info=True
            )

    logger.info("merge approval stale: %s state=%s", hitl_id, state)
    return JSONResponse({"status": "stale", "state": state}, status_code=409)


def _merge_notifier() -> MergeNotifier:
    return MergeNotifier(
        default_target=settings.code_review_merge_channel or None
    )


def _parse_merge_identity(hitl_id: str) -> tuple[str, int, str] | None:
    """Parse ``owner/repo#123@sha`` using the **last** ``@`` and ``#``."""
    head, at_sep, sha = hitl_id.rpartition("@")
    repo, hash_sep, pr_str = head.rpartition("#")
    if (
        not at_sep
        or not hash_sep
        or not repo
        or not pr_str
        or not sha
        or not pr_str.isdigit()
    ):
        logger.warning("cannot parse merge identity from hitl_id=%s", hitl_id)
        return None
    try:
        pr_number = int(pr_str)
    except ValueError:
        logger.warning("cannot parse merge identity from hitl_id=%s", hitl_id)
        return None
    return repo, pr_number, sha


async def _resolve_merge_card(
    hitl_id: str, outcome: Any, operator_id: str
) -> None:
    """Retire the approval card after the decision. Display-only, never raises."""
    identity = _parse_merge_identity(hitl_id)
    if identity is None:
        return
    try:
        record = merge_store.get(identity)
    except Exception:  # noqa: BLE001 - 改卡前的读记录失败只告警，不影响审批结果
        logger.warning(
            "failed to read merge record for %s", hitl_id, exc_info=True
        )
        return
    if record is None:
        logger.warning("no merge record for %s; skip resolved card", hitl_id)
        return

    if outcome.merged:
        resolved, detail = "merged", outcome.sha
    elif outcome.status == "rejected":
        resolved, detail = "rejected", operator_id
    else:
        resolved, detail = "failed", outcome.message

    try:
        await _merge_notifier().send_resolved_card(record, resolved, detail)
    except Exception:  # noqa: BLE001 - 改卡是展示层：异常只告警，不改变审批响应
        logger.warning(
            "failed to resolve merge card for %s", hitl_id, exc_info=True
        )


async def _dispatch_long_connection_action(action: CardAction) -> None:
    await _process_card_action(action, reply_mode="feishu")


def long_connection_status() -> dict[str, Any]:
    """Read-only status for health checks / live evidence (never exposes secrets)."""
    if _long_connection is None:
        return {
            "enabled": bool(getattr(settings, "feishu_long_connection_enabled", False)),
            "state": "disabled"
            if not getattr(settings, "feishu_long_connection_enabled", False)
            else "stopped",
            "app_id_configured": bool(str(getattr(settings, "feishu_app_id", "") or "").strip()),
            "app_secret_configured": bool(
                str(getattr(settings, "feishu_app_secret", "") or "").strip()
            ),
            "mode": "official-sdk-ws",
            "public_exposure": "none",
        }
    status = _long_connection.status()
    status.update(
        {
            "app_id_configured": bool(str(getattr(settings, "feishu_app_id", "") or "").strip()),
            "app_secret_configured": bool(
                str(getattr(settings, "feishu_app_secret", "") or "").strip()
            ),
            "mode": "official-sdk-ws",
            "public_exposure": "none",
        }
    )
    return status


async def _start_feishu_long_connection() -> None:
    global _long_connection
    if _long_connection is None or _long_connection.status().get("state") in (
        "stopped",
        "error",
        "disabled",
        "credentials_missing",
        "sdk_unavailable",
    ):
        _long_connection = FeishuLongConnection(
            app_id=settings.feishu_app_id,
            app_secret=settings.feishu_app_secret,
            enabled=bool(getattr(settings, "feishu_long_connection_enabled", False)),
            dispatch=_dispatch_long_connection_action,
        )
    _long_connection.start()
    logger.info(
        "feishu long connection startup state=%s",
        _long_connection.status().get("state"),
    )


async def _stop_feishu_long_connection() -> None:
    if _long_connection is not None:
        await _long_connection.stop()


router.add_event_handler("startup", _start_feishu_long_connection)
router.add_event_handler("shutdown", _stop_feishu_long_connection)
