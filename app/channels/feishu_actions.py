"""飞书卡片动作的共用解析、幂等与审批闸门（WD-CHANNEL-1 A/C）。

HTTP 回调（``/feishu/event``、``/webhook/callback``）与官方 SDK 长连接收到的
卡片动作都先归一成 :class:`CardAction`，再走 :func:`evaluate_card_action`
这同一套闸门：

* 来源必须可信（验签回调 / SDK 长连接事件）；
* 操作者必须在 ``HITL_APPROVER_IDS`` 白名单内（身份缺失 fail-closed）；
* 卡片回传的 ``gate`` 必须与单据类型一致（push / merge / chat）；
* 单据过期 -> ``expired``；
* push / merge 必须能证明 ``approver != operator``（``self_approval`` /
  ``operator_unverified``）；
* push 绑定 run/bundle（及 head），merge 绑定记录/run 的 head 与 bundle。

闸门只**读**单据、不消费单据；通过后才由调用方用 ``pop_hitl`` 原子认领，
因此无权限/自批/错配的点击不会把待批单据点没。
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from app.channels.contracts import get_channel_adapter, normalize_channel
from app.middleware.auth import approver_gate_error, insecure_mode_enabled

logger = logging.getLogger("moa.channels.feishu_actions")

TRUSTED_SOURCES = frozenset({"http_callback", "long_connection"})
CARD_ACTIONS = frozenset({"approve", "reject"})


@dataclass
class CardAction:
    """归一化后的渠道卡片动作（渠道无关；``channel`` 来自适配器）。身份/决策永远不取自卡片回传值。"""

    action: str = ""
    hitl_id: str = ""
    gate: str = ""
    trace_id: str = ""
    session_id: str = ""
    operator_id: str = ""
    message_id: str = ""
    chat_id: str = ""
    event_id: str = ""
    source: str = "http_callback"
    value: dict[str, Any] = field(default_factory=dict)
    received_at: float = field(default_factory=time.time)
    channel: str = "feishu"


def _first_str(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def parse_card_action_value(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    parsed: dict[str, str] = {}
    for key in ("action", "hitl_id", "gate", "trace_id", "session_id"):
        item = value.get(key)
        if isinstance(item, str) and item.strip():
            parsed[key] = item.strip()
    return parsed


def card_action_from_body(
    body: Any, *, source: str = "http_callback", channel: str = "feishu"
) -> CardAction | None:
    """Parse v1/v2 Feishu card callback JSON into a :class:`CardAction`."""
    if not isinstance(body, dict):
        return None
    event = body.get("event") if isinstance(body.get("event"), dict) else {}
    header = body.get("header") if isinstance(body.get("header"), dict) else {}
    action_obj = body.get("action") if isinstance(body.get("action"), dict) else {}
    if not action_obj and isinstance(event.get("action"), dict):
        action_obj = event["action"]
    value = action_obj.get("value") if isinstance(action_obj.get("value"), dict) else {}
    if not value and isinstance(body.get("value"), dict):
        value = body["value"]
    parsed_value = parse_card_action_value(value)
    if not parsed_value:
        return None
    operator = event.get("operator") if isinstance(event.get("operator"), dict) else {}
    context = event.get("context") if isinstance(event.get("context"), dict) else {}
    operator_id = _first_str(
        body.get("open_id"),
        body.get("user_id"),
        operator.get("open_id"),
        operator.get("user_id"),
    )
    message_id = _first_str(
        context.get("open_message_id"),
        body.get("open_message_id"),
        body.get("message_id"),
    )
    chat_id = _first_str(
        context.get("open_chat_id"),
        body.get("open_chat_id"),
        body.get("chat_id"),
    )
    event_id = _first_str(header.get("event_id"), body.get("event_id"), body.get("uuid"))
    hitl_id = _first_str(
        parsed_value.get("hitl_id"),
        parsed_value.get("trace_id"),
        parsed_value.get("session_id"),
    )
    action_name = parsed_value.get("action", "")
    if not action_name or not hitl_id:
        return None
    return CardAction(
        action=action_name,
        hitl_id=hitl_id,
        gate=parsed_value.get("gate", ""),
        trace_id=parsed_value.get("trace_id", ""),
        session_id=parsed_value.get("session_id", ""),
        operator_id=operator_id,
        message_id=message_id,
        chat_id=chat_id,
        event_id=event_id,
        source=source,
        value=dict(value),
        channel=channel,
    )


def card_action_from_sdk_event(data: Any) -> CardAction | None:
    """Convert an SDK ``P2CardActionTrigger`` object without importing the SDK."""
    header = getattr(data, "header", None)
    event = getattr(data, "event", None)
    operator = getattr(event, "operator", None)
    action_obj = getattr(event, "action", None)
    context = getattr(event, "context", None)
    raw_value = getattr(action_obj, "value", None)
    value = dict(raw_value) if isinstance(raw_value, dict) else {}
    parsed_value = parse_card_action_value(value)
    if not parsed_value:
        return None
    hitl_id = _first_str(
        parsed_value.get("hitl_id"),
        parsed_value.get("trace_id"),
        parsed_value.get("session_id"),
    )
    action_name = parsed_value.get("action", "")
    if not action_name or not hitl_id:
        return None
    return CardAction(
        action=action_name,
        hitl_id=hitl_id,
        gate=parsed_value.get("gate", ""),
        trace_id=parsed_value.get("trace_id", ""),
        session_id=parsed_value.get("session_id", ""),
        operator_id=_first_str(
            getattr(operator, "open_id", None),
            getattr(operator, "user_id", None),
        ),
        message_id=_first_str(
            getattr(context, "open_message_id", None),
            getattr(data, "open_message_id", None),
        ),
        chat_id=_first_str(
            getattr(context, "open_chat_id", None),
            getattr(data, "open_chat_id", None),
        ),
        event_id=_first_str(
            getattr(header, "event_id", None),
            getattr(data, "uuid", None),
        ),
        source="long_connection",
        value=value,
        channel="feishu",
    )


class EventDedupLedger:
    """Tiny bounded TTL ledger for duplicate event deliveries / clicks.

    Card clicks are additionally guarded by the atomic ``pop_hitl`` claim, so
    this ledger only needs to suppress exact re-deliveries (same ``event_id``)
    and repeated clicks without an event id (same card + action + operator).
    """

    def __init__(self, max_entries: int = 2048, ttl_s: float = 600.0) -> None:
        self.max_entries = max_entries
        self.ttl_s = ttl_s
        self.seen: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        while self.seen:
            key, ts = next(iter(self.seen.items()))
            if now - ts <= self.ttl_s and len(self.seen) <= self.max_entries:
                break
            self.seen.pop(key, None)

    def mark(self, key: str, *, now: float | None = None) -> bool:
        """Return True when the key is new; False for a duplicate."""
        if not key:
            return True
        now = time.time() if now is None else float(now)
        with self._lock:
            self._prune(now)
            if key in self.seen:
                if now - self.seen[key] <= self.ttl_s:
                    return False
                del self.seen[key]
            self.seen[key] = now
            self.seen.move_to_end(key)
            return True

    def mark_action(self, action: CardAction, *, now: float | None = None) -> bool:
        if action.event_id:
            key = f"event:{action.event_id}"
        else:
            key = (
                f"card:{action.message_id or action.hitl_id}:"
                f"{action.action}:{action.operator_id}"
            )
        return self.mark(key, now=now)

    def clear(self) -> None:
        with self._lock:
            self.seen.clear()


EVENT_LEDGER = EventDedupLedger()


@dataclass(frozen=True)
class OperatorIdentity:
    identity: str
    kind: str = "human"
    feishu_open_id: str = ""
    github_login: str = ""
    source: str = "ticket"
    channel: str = ""
    channel_user_id: str = ""


@dataclass
class GateVerdict:
    allowed: bool
    reason: str = ""
    gate: str = "chat"
    gate_mode: str = "allowlist"
    operator: str = ""
    operator_kind: str = ""
    identity_verified: bool = False
    hitl: Any = None
    hitl_id: str = ""
    trace_id: str = ""
    run_id: str = ""
    bundle_hash: str = ""
    head_sha: str = ""
    message_id: str = ""
    target: str = ""
    consume_for_denial: bool = False
    expired: bool = False
    effective_decision: str = ""
    channel: str = "feishu"


def hitl_payload(hitl: Any) -> dict[str, Any]:
    raw = getattr(hitl, "delivery_payload", None)
    return dict(raw) if isinstance(raw, dict) else {}


def ticket_gate(hitl: Any) -> str:
    payload = hitl_payload(hitl)
    gate = str(payload.get("gate") or "").strip().lower()
    if gate in ("push", "merge"):
        return gate
    kind = str(getattr(hitl, "hitl_kind", "") or "")
    if kind == "push_approval":
        return "push"
    if kind == "merge_approval":
        return "merge"
    return "chat"


def ticket_expires_at(hitl: Any, payload: dict[str, Any] | None = None) -> float | None:
    payload = hitl_payload(hitl) if payload is None else payload
    raw = payload.get("expires_at")
    if raw is None or raw == "":
        kind = str(getattr(hitl, "hitl_kind", "") or "")
        if kind == "push_approval":
            timeout = payload.get("timeout_s")
            created = float(getattr(hitl, "created_at", 0.0) or 0.0)
            if timeout and created:
                try:
                    return created + float(timeout)
                except (TypeError, ValueError):
                    return None
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        from datetime import timezone as _tz

        parsed = parsed.replace(tzinfo=_tz.utc)
    return parsed.timestamp()


def parse_merge_identity(hitl_id: str) -> tuple[str, int, str] | None:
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
        return None
    try:
        pr_number = int(pr_str)
    except ValueError:
        return None
    return repo, pr_number, sha


def resolve_ticket_operator(
    hitl: Any, settings_obj: Any
) -> OperatorIdentity | None:
    """Resolve the server-side operator declared on the ticket record.

    Never reads anything from the card click value. ``FEISHU_OPERATOR_OPEN_ID``
    is the legacy explicit declaration of the push operator's own Feishu
    identity (single-operator deployments); new multi-person mappings belong in
    ``FEISHU_IDENTITY_MAP``.
    """
    payload = hitl_payload(hitl)
    raw_op = payload.get("operator")
    identity = ""
    kind = ""
    if isinstance(raw_op, dict):
        identity = str(raw_op.get("identity") or raw_op.get("id") or "").strip()
        kind = str(raw_op.get("kind") or "").strip()
    elif isinstance(raw_op, str):
        identity = raw_op.strip()
    explicit = bool(identity or payload.get("operator_identity"))
    identity = identity or str(payload.get("operator_identity") or "").strip()
    kind = kind or str(payload.get("operator_kind") or "").strip()
    operator_login = str(payload.get("operator_login") or "").strip()
    operator_open_id = str(payload.get("operator_open_id") or "").strip()
    operator_user_id = str(payload.get("operator_user_id") or "").strip()
    applicant = str(getattr(hitl, "applicant", "") or "").strip()
    config_open_id = str(getattr(settings_obj, "feishu_operator_open_id", "") or "").strip()

    source = "ticket"
    if not identity and operator_login:
        identity = f"github:{operator_login}"
    if not identity and operator_open_id:
        identity = f"feishu:{operator_open_id}"
    if not identity and applicant:
        identity = f"feishu:{applicant}"
    if not identity and config_open_id:
        identity = f"feishu:{config_open_id}"
        operator_open_id = config_open_id
        source = "config_fallback"
    if not identity:
        return None
    if not kind:
        kind = "agent" if identity.startswith("agent:") else "human"
    if not operator_open_id and identity.startswith("feishu:"):
        operator_open_id = identity[len("feishu:") :]
    if not operator_login and identity.startswith("github:"):
        operator_login = identity[len("github:") :]
    if kind == "agent":
        # Agent 没有飞书个人身份；不能把配置里的操作者 open_id 当作 Agent 本人。
        operator_open_id = ""
        operator_user_id = ""
    if not operator_open_id and config_open_id and not explicit and kind == "human":
        # 旧口径：FEISHU_OPERATOR_OPEN_ID 是 push 操作者本人的飞书身份声明。
        operator_open_id = config_open_id
    channel = ""
    channel_user_id = ""
    if operator_open_id:
        channel = "feishu"
        channel_user_id = operator_open_id
    elif operator_user_id:
        channel = "dingtalk"
        channel_user_id = operator_user_id
    elif identity.startswith("feishu:"):
        channel = "feishu"
        channel_user_id = identity[len("feishu:") :]
    elif identity.startswith("dingtalk:"):
        channel = "dingtalk"
        channel_user_id = identity[len("dingtalk:") :]
    elif operator_login or identity.startswith("github:"):
        channel = "github"
    return OperatorIdentity(
        identity=identity,
        kind=kind,
        feishu_open_id=operator_open_id,
        github_login=operator_login,
        source=source,
        channel=channel,
        channel_user_id=channel_user_id,
    )


def _run_head_sha(run: Any) -> str:
    push = getattr(run, "push", None)
    pr = getattr(push, "pull_request", None) if push is not None else None
    if pr is not None:
        sha = str(getattr(pr, "head_sha", "") or "")
        if sha:
            return sha
    merge = getattr(run, "merge", None)
    if merge is not None:
        return str(getattr(merge, "head_sha", "") or "")
    return ""


def _safe_run(run_lookup: Callable[[str], Any] | None, run_id: str) -> Any:
    if run_lookup is None or not run_id:
        return None
    try:
        return run_lookup(run_id)
    except Exception:  # noqa: BLE001 - missing/corrupt run => binding check fails closed
        logger.exception("channel approval run lookup failed run_id=%s", run_id)
        return None


def _safe_merge(merge_lookup: Callable[[str], Any] | None, hitl_id: str) -> Any:
    if merge_lookup is None or not hitl_id:
        return None
    try:
        return merge_lookup(hitl_id)
    except Exception:  # noqa: BLE001 - missing/corrupt merge record => binding check fails closed
        logger.exception("channel approval merge lookup failed hitl_id=%s", hitl_id)
        return None


def _deny(
    verdict: GateVerdict,
    reason: str,
    *,
    consume_for_denial: bool = False,
    effective_decision: str = "",
) -> GateVerdict:
    verdict.allowed = False
    verdict.reason = reason
    verdict.consume_for_denial = consume_for_denial
    verdict.effective_decision = effective_decision
    return verdict


def evaluate_card_action(
    action: CardAction,
    *,
    settings_obj: Any,
    get_hitl: Callable[[str], Any] | None,
    run_lookup: Callable[[str], Any] | None = None,
    merge_lookup: Callable[[str], Any] | None = None,
    decision_exists: Callable[[str], bool] | None = None,
    now: float | None = None,
    adapter: Any | None = None,
) -> GateVerdict:
    """Evaluate all approval gates without consuming the ticket.

    The gate is channel-agnostic: allowlist and approver identity mapping come
    from the channel adapter (``feishu`` by default for old records).
    """
    now = time.time() if now is None else float(now)
    ref_gate = (action.gate or "").strip().lower()
    hitl_id = action.hitl_id or action.trace_id or action.session_id
    channel = normalize_channel(getattr(action, "channel", ""))
    verdict = GateVerdict(
        allowed=False,
        gate=ref_gate or "chat",
        hitl_id=hitl_id,
        trace_id=action.trace_id or hitl_id,
        message_id=action.message_id,
        channel=channel,
    )
    if action.source not in TRUSTED_SOURCES:
        return _deny(verdict, "untrusted_source")
    if action.action not in CARD_ACTIONS:
        return _deny(verdict, "unknown_action")
    if not hitl_id:
        return _deny(verdict, "invalid_ticket")
    resolved_adapter = adapter if adapter is not None else get_channel_adapter(channel)
    if resolved_adapter is None:
        return _deny(verdict, "unsupported_channel")

    hitl = get_hitl(hitl_id) if get_hitl is not None else None
    if hitl is None:
        already = False
        if decision_exists is not None:
            try:
                already = bool(decision_exists(hitl_id))
            except Exception:  # noqa: BLE001 - 查已决标记失败按未决处理，仍不消费
                already = False
        return _deny(verdict, "already_decided" if already else "already_claimed")

    payload = hitl_payload(hitl)
    gate = ticket_gate(hitl)
    verdict.gate = gate
    verdict.hitl = hitl
    verdict.hitl_id = hitl_id
    verdict.run_id = str(payload.get("run_id") or "")
    verdict.trace_id = str(getattr(hitl, "trace_id", "") or action.trace_id or hitl_id)
    verdict.bundle_hash = str(payload.get("bundle_hash") or "")
    verdict.head_sha = str(payload.get("head_sha") or "")
    verdict.message_id = str(
        payload.get("message_id") or action.message_id or ""
    )
    verdict.target = str(getattr(hitl, "target", "") or "")

    # 卡片回传的 gate 只用于与单据真实类型比对；它不是可信决策来源。
    if ref_gate and ref_gate != gate:
        return _deny(verdict, "wrong_gate")

    allowlist_fn = getattr(resolved_adapter, "allowlist", None)
    if callable(allowlist_fn):
        allowlist = tuple(allowlist_fn(settings_obj) or ())
    else:
        allowlist = tuple(getattr(settings_obj, "hitl_approver_ids", ()) or ())
    raw_insecure = str(getattr(settings_obj, "gateway_allow_insecure", "") or "")
    gate_error = approver_gate_error(
        action.operator_id, allowlist, raw_insecure=raw_insecure
    )
    if gate_error is not None:
        verdict.gate_mode = "allowlist" if allowlist else "fail_closed"
        return _deny(verdict, "not_allowlisted")

    insecure = insecure_mode_enabled(raw_insecure)
    verdict.gate_mode = (
        "allowlist"
        if allowlist
        else ("insecure_allowlist_empty" if insecure else "fail_closed")
    )

    expires_at = ticket_expires_at(hitl, payload)
    if expires_at is not None and now >= expires_at:
        verdict.expired = True
        return _deny(
            verdict,
            "expired",
            consume_for_denial=True,
            effective_decision="reject",
        )

    if gate in ("push", "merge"):
        operator = resolve_ticket_operator(hitl, settings_obj)
        approver = resolved_adapter.map_identity(action.operator_id, settings_obj)
        approver_canonical = approver.identity
        mapped_approver = approver.identity if approver.mapped else ""
        raw_identity = resolved_adapter.raw_identity(action.operator_id)

        def _self_approval() -> GateVerdict:
            if insecure:
                verdict.gate_mode = "insecure_self_approval"
                return GateVerdict(
                    allowed=True,
                    gate=verdict.gate,
                    gate_mode=verdict.gate_mode,
                    operator=verdict.operator,
                    operator_kind=verdict.operator_kind,
                    identity_verified=False,
                    hitl=verdict.hitl,
                    hitl_id=verdict.hitl_id,
                    trace_id=verdict.trace_id,
                    run_id=verdict.run_id,
                    bundle_hash=verdict.bundle_hash,
                    head_sha=verdict.head_sha,
                    message_id=verdict.message_id,
                    target=verdict.target,
                    channel=verdict.channel,
                )
            return _deny(
                verdict,
                "self_approval",
                consume_for_denial=gate == "push",
                effective_decision="reject" if gate == "push" else "",
            )

        def _unverified() -> GateVerdict:
            if insecure:
                verdict.gate_mode = "insecure_operator_unverified"
                return GateVerdict(
                    allowed=True,
                    gate=verdict.gate,
                    gate_mode=verdict.gate_mode,
                    operator=verdict.operator,
                    operator_kind=verdict.operator_kind,
                    identity_verified=False,
                    hitl=verdict.hitl,
                    hitl_id=verdict.hitl_id,
                    trace_id=verdict.trace_id,
                    run_id=verdict.run_id,
                    bundle_hash=verdict.bundle_hash,
                    head_sha=verdict.head_sha,
                    message_id=verdict.message_id,
                    target=verdict.target,
                    channel=verdict.channel,
                )
            return _deny(
                verdict,
                "operator_unverified",
                consume_for_denial=gate == "push",
                effective_decision="reject" if gate == "push" else "",
            )

        if operator is None:
            return _unverified()

        verdict.operator = operator.identity
        verdict.operator_kind = operator.kind

        same_person = False
        if operator.identity in (approver_canonical, raw_identity):
            same_person = True
        if (
            channel == "feishu"
            and operator.feishu_open_id
            and operator.feishu_open_id == action.operator_id
        ):
            same_person = True
        if (
            operator.channel_user_id
            and operator.channel == channel
            and operator.channel_user_id == action.operator_id
        ):
            same_person = True
        if operator.github_login and mapped_approver.startswith("github:"):
            if mapped_approver[7:].lower() == operator.github_login.lower():
                same_person = True
        if same_person:
            denied = _self_approval()
            if not denied.allowed:
                return denied
            verdict = denied
        else:
            verified = False
            if operator.kind == "agent":
                verified = True
            if (
                channel == "feishu"
                and operator.feishu_open_id
                and operator.feishu_open_id != action.operator_id
            ):
                verified = True
            if (
                operator.channel_user_id
                and operator.channel == channel
                and operator.channel_user_id != action.operator_id
            ):
                verified = True
            if mapped_approver and mapped_approver != operator.identity:
                verified = True
            if (
                operator.identity
                and operator.identity != approver_canonical
                and operator.identity != raw_identity
                and (
                    mapped_approver
                    or (channel == "feishu" and operator.feishu_open_id)
                    or (operator.channel == channel and operator.channel_user_id)
                )
            ):
                verified = True
            if not verified:
                denied = _unverified()
                if not denied.allowed:
                    return denied
                verdict = denied
            else:
                verdict.identity_verified = True

    if gate == "push":
        run = _safe_run(run_lookup, verdict.run_id)
        current_hash = ""
        current_head = ""
        if run is not None:
            bundle = getattr(run, "bundle", None)
            if bundle is not None:
                current_hash = str(getattr(bundle, "bundle_hash", "") or "")
            current_head = _run_head_sha(run)
        if not verdict.run_id or not verdict.bundle_hash or current_hash != verdict.bundle_hash:
            return _deny(
                verdict,
                "bundle_mismatch",
                consume_for_denial=True,
                effective_decision="reject",
            )
        if verdict.head_sha and current_head and verdict.head_sha != current_head:
            return _deny(
                verdict,
                "head_mismatch",
                consume_for_denial=True,
                effective_decision="reject",
            )

    if gate == "merge":
        record = _safe_merge(merge_lookup, hitl_id)
        expected_head = verdict.head_sha
        if not expected_head:
            identity = parse_merge_identity(hitl_id)
            if identity is not None:
                expected_head = identity[2]
        ticket_bundle = verdict.bundle_hash
        if record is not None:
            record_head = str(getattr(record, "head_sha", "") or "")
            record_bundle = str(getattr(record, "bundle_hash", "") or "")
            if expected_head and record_head and expected_head != record_head:
                return _deny(verdict, "head_mismatch")
            if ticket_bundle and record_bundle and ticket_bundle != record_bundle:
                return _deny(verdict, "bundle_mismatch")
            if not expected_head:
                expected_head = record_head
            if not ticket_bundle:
                ticket_bundle = record_bundle
            if not verdict.run_id:
                verdict.run_id = str(getattr(record, "run_id", "") or "")
        verdict.head_sha = expected_head
        verdict.bundle_hash = ticket_bundle
        run = _safe_run(run_lookup, verdict.run_id)
        if run is not None:
            run_head = _run_head_sha(run)
            if expected_head and run_head and expected_head != run_head:
                return _deny(verdict, "head_mismatch")
            bundle = getattr(run, "bundle", None)
            run_bundle = (
                str(getattr(bundle, "bundle_hash", "") or "")
                if bundle is not None
                else ""
            )
            if ticket_bundle and run_bundle and ticket_bundle != run_bundle:
                return _deny(verdict, "bundle_mismatch")

    verdict.allowed = True
    return verdict
