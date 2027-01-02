"""钉钉渠道审批适配器（WD-CHANNEL-1 契约补充 F；**mock-only**）。

本适配器只用于 mock 回调样本验证：不发起任何真实钉钉网络请求、不申请/填写
真实钉钉凭据、不提供公网回调入口。

官方回调格式按钉钉「互动卡片 / 卡片回调」：

* 请求头 ``timestamp``（毫秒时间戳）与 ``sign``；
  签名 ``sign = base64(HMAC-SHA256(secret, f"{timestamp}\\n{secret}"))``；
* 请求体 ``type="actionCallback"``，``userId`` 为点击者，
  ``cardInstanceId`` / ``outTrackId`` 定位卡片，``spaceId`` 为会话；
  ``content`` 为 JSON 字符串（或对象），其中
  ``cardPrivateData.actionIds`` 是按钮 ``actionId`` 列表，
  ``cardPrivateData.params`` 是卡片按钮只携带的单据标识
  （hitl_id / gate / trace_id / session_id，不含决策或身份）。

验签之外还做时间戳窗口（默认 ±300s）与重放账本（同一 ``timestamp+sign`` 只受理
一次）；未配置 secret 时 fail-closed。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from typing import Any, Mapping
from urllib.parse import unquote

from app.channels.contracts import ChannelCallbackResult, ChannelIdentity
from app.channels.feishu_actions import CardAction, EventDedupLedger

logger = logging.getLogger("moa.channels.dingtalk")

DINGTALK_MAX_SKEW_S = 300.0
DINGTALK_REPLAY_LEDGER = EventDedupLedger(max_entries=4096, ttl_s=DINGTALK_MAX_SKEW_S * 2)

_TITLES: dict[str, str] = {
    "failure_escalation": "moa-gateway - 失败升级待处理",
    "notification": "moa-gateway - 通知",
    "merge_approval": "moa-gateway - PR 合并审批",
    "merge_ci_failure": "moa-gateway - CI 未通过",
    "merge_resolved_merged": "moa-gateway - PR 已合并",
    "merge_resolved_external_merged": "moa-gateway - 未经审批合并",
    "merge_resolved_superseded": "moa-gateway - 审批卡已作废",
    "merge_resolved_failed": "moa-gateway - 合并失败",
    "push_resolved_expired": "moa-gateway - 推送审批已失效",
    "push_resolved_approved": "moa-gateway - 推送已批准",
    "push_resolved_rejected": "moa-gateway - 推送被拒绝",
    "issue_event": "moa-gateway - Issue 动态",
}
_NO_ACTION_KINDS = frozenset(
    {
        "notification",
        "merge_ci_failure",
        "merge_resolved_merged",
        "merge_resolved_external_merged",
        "merge_resolved_superseded",
        "merge_resolved_failed",
        "push_resolved_expired",
        "push_resolved_approved",
        "push_resolved_rejected",
        "issue_event",
    }
)


def _default_settings() -> Any:
    from app.config import settings

    return settings


def compute_dingtalk_signature(timestamp: str, secret: str) -> str:
    """Official DingTalk callback signature: Base64(HMAC-SHA256(secret, ts + "\\n" + secret))."""
    string_to_sign = f"{timestamp}\n{secret}".encode()
    digest = hmac.new(secret.encode(), string_to_sign, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def _header(headers: Mapping[str, str] | None, name: str) -> str:
    if not headers:
        return ""
    for key, value in headers.items():
        if str(key).strip().lower() == name:
            return str(value or "").strip()
    return ""


def _parse_timestamp(raw: str) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    if value > 1e11:
        value = value / 1000.0
    return value


def _first_str(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _parse_ticket_params(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    parsed: dict[str, str] = {}
    for key in ("action", "hitl_id", "gate", "trace_id", "session_id"):
        item = value.get(key)
        if isinstance(item, str) and item.strip():
            parsed[key] = item.strip()
    return parsed


def build_dingtalk_card(card: Any) -> dict[str, Any]:
    """Build a DingTalk interactive-card payload (evidence summary + buttons)."""
    kind = str(getattr(card, "hitl_kind", "") or "review")
    gate = str(getattr(card, "gate", "") or "")
    title = _TITLES.get(kind, "moa-gateway - 人工审批请求")
    contents: list[dict[str, Any]] = []
    if bool(getattr(card, "show_meta", True)):
        contents.append(
            {"type": "markdown", "text": f"**代理**: {getattr(card, 'agent_name', '')}"}
        )
        contents.append(
            {"type": "markdown", "text": f"**意图**: {getattr(card, 'intent', '')}"}
        )
    if bool(getattr(card, "show_meta", True)) and bool(getattr(card, "show_trace", True)):
        contents.append(
            {"type": "markdown", "text": f"**追踪**: {getattr(card, 'trace_id', '')}"}
        )
    applicant = str(getattr(card, "applicant", "") or "")
    if applicant:
        contents.append({"type": "markdown", "text": f"**申请人**: {applicant}"})
    reason = str(getattr(card, "reason", "") or "")
    if reason:
        contents.append({"type": "markdown", "text": f"**事由**: {reason}"})
    agent_output = str(getattr(card, "agent_output", "") or "")[:2000]
    contents.append({"type": "markdown", "text": f"**详情**:\n{agent_output}"})
    for line in tuple(getattr(card, "evidence_lines", ()) or ()):
        if str(line).strip():
            contents.append({"type": "markdown", "text": str(line)})
    if kind not in _NO_ACTION_KINDS:
        session_id = str(getattr(card, "session_id", "") or "")
        trace_id = str(getattr(card, "trace_id", "") or "")
        hitl_id = str(getattr(card, "hitl_id", "") or "")

        def _params() -> dict[str, Any]:
            # 卡片按钮只携带单据标识，不携带决策或身份（契约 B.2）。
            params: dict[str, Any] = {"session_id": session_id, "trace_id": trace_id}
            if hitl_id:
                params["hitl_id"] = hitl_id
            if gate:
                params["gate"] = gate
            return params

        contents.append(
            {
                "type": "action",
                "actions": [
                    {
                        "type": "button",
                        "text": {"type": "text", "text": "批准"},
                        "style": "primary",
                        "actionId": "approve",
                        "params": _params(),
                    },
                    {
                        "type": "button",
                        "text": {"type": "text", "text": "拒绝"},
                        "style": "danger",
                        "actionId": "reject",
                        "params": _params(),
                    },
                ],
            }
        )
    return {
        "config": {"autoLayout": True, "enableForward": False},
        "header": {"title": {"tag": "text", "text": title}},
        "contents": contents,
    }


class DingTalkApprovalAdapter:
    """钉钉 mock-only 适配器：模板 + 回调验签/解析 + 身份映射（不发真实网络请求）。"""

    channel = "dingtalk"

    def __init__(
        self,
        *,
        secret: str = "",
        sender: Any | None = None,
        replay_ledger: EventDedupLedger | None = None,
        max_skew_s: float = DINGTALK_MAX_SKEW_S,
        outbound_enabled: bool = False,
    ) -> None:
        self._secret = secret
        self._sender = sender
        self._replay = replay_ledger or DINGTALK_REPLAY_LEDGER
        self.max_skew_s = float(max_skew_s)
        self.outbound_enabled = bool(outbound_enabled)

    def get_sender(self) -> Any:
        return self._sender

    def build_approval_card(self, card: Any) -> dict[str, Any]:
        return build_dingtalk_card(card)

    async def send_approval_card(self, card: Any) -> str:
        if self._sender is None or not self.outbound_enabled:
            logger.info("dingtalk adapter is mock-only; outbound send skipped")
            return ""
        return await self._sender.send_card_with_id(card)

    async def update_approval_card(self, message_id: str, card: Any) -> bool:
        if not message_id:
            return False
        if self._sender is None or not self.outbound_enabled:
            logger.info("dingtalk adapter is mock-only; outbound update skipped")
            return False
        return await self._sender.update_card(message_id, card)

    def parse_callback(
        self, body: Mapping[str, Any], *, source: str = "http_callback"
    ) -> CardAction | None:
        if not isinstance(body, Mapping):
            return None
        body_type = str(body.get("type") or "").strip()
        if body_type and body_type != "actionCallback":
            return None
        user_id = _first_str(body.get("userId"), body.get("user_id"), body.get("staffId"))
        card_instance_id = _first_str(
            body.get("cardInstanceId"),
            body.get("outTrackId"),
            body.get("messageId"),
            body.get("message_id"),
        )
        space_id = _first_str(body.get("spaceId"), body.get("conversationId"))
        raw_content = body.get("content")
        content: Any = raw_content
        if isinstance(raw_content, str):
            try:
                content = json.loads(raw_content)
            except ValueError:
                content = {}
        if not isinstance(content, Mapping):
            content = {}
        private = content.get("cardPrivateData")
        private = private if isinstance(private, Mapping) else {}
        action_ids = private.get("actionIds") or content.get("actionIds") or []
        if not isinstance(action_ids, (list, tuple)):
            action_ids = [action_ids]
        action_name = _first_str(*[str(item) for item in action_ids if isinstance(item, str)])
        params = private.get("params")
        if not isinstance(params, Mapping):
            params = content.get("params")
        parsed_params = _parse_ticket_params(params)
        action_name = action_name or parsed_params.get("action", "")
        hitl_id = _first_str(
            parsed_params.get("hitl_id"),
            parsed_params.get("trace_id"),
            parsed_params.get("session_id"),
        )
        if not action_name or not hitl_id:
            return None
        event_id = _first_str(body.get("eventId"), body.get("event_id"), body.get("uuid"))
        if not event_id:
            event_id = f"dingtalk:{card_instance_id}:{action_name}:{body.get('timestamp', '')}"
        return CardAction(
            action=action_name,
            hitl_id=hitl_id,
            gate=parsed_params.get("gate", ""),
            trace_id=parsed_params.get("trace_id", ""),
            session_id=parsed_params.get("session_id", ""),
            operator_id=user_id,
            message_id=card_instance_id,
            chat_id=space_id,
            event_id=event_id,
            source=source,
            value=dict(params) if isinstance(params, Mapping) else {},
            channel=self.channel,
        )

    def verify_callback(
        self,
        body: Mapping[str, Any],
        *,
        raw_body: bytes = b"",
        headers: Mapping[str, str] | None = None,
        now: float | None = None,
        settings_obj: Any = None,
    ) -> ChannelCallbackResult:
        settings_obj = settings_obj or _default_settings()
        secret = self._secret or str(
            getattr(settings_obj, "dingtalk_callback_secret", "") or ""
        )
        if not secret:
            return ChannelCallbackResult(verified=False, reason="secret_missing")
        raw_ts = _header(headers, "timestamp")
        supplied_sign = _header(headers, "sign")
        if not raw_ts or not supplied_sign:
            return ChannelCallbackResult(verified=False, reason="missing_signature")
        ts = _parse_timestamp(raw_ts)
        if ts is None:
            return ChannelCallbackResult(verified=False, reason="invalid_timestamp")
        now = time.time() if now is None else float(now)
        if abs(now - ts) > self.max_skew_s:
            return ChannelCallbackResult(verified=False, reason="timestamp_expired")
        expected = compute_dingtalk_signature(raw_ts, secret)
        matched = hmac.compare_digest(expected.encode("utf-8"), supplied_sign.encode("utf-8"))
        if not matched:
            alt = unquote(supplied_sign)
            matched = hmac.compare_digest(expected.encode("utf-8"), alt.encode("utf-8"))
        if not matched:
            return ChannelCallbackResult(verified=False, reason="bad_signature")
        action = self.parse_callback(body, source="http_callback")
        if action is None:
            return ChannelCallbackResult(verified=False, reason="invalid_payload")
        replay_key = f"dingtalk-sign:{raw_ts}:{expected}"
        if not self._replay.mark(replay_key):
            return ChannelCallbackResult(verified=False, reason="replay")
        return ChannelCallbackResult(action=action, verified=True)

    def map_identity(self, user_id: str, settings_obj: Any) -> ChannelIdentity:
        settings_obj = settings_obj or _default_settings()
        uid = str(user_id or "").strip()
        mapping = getattr(settings_obj, "dingtalk_identity_map", None) or {}
        mapped = str(mapping.get(uid, "") or "").strip()
        return ChannelIdentity(
            channel=self.channel,
            user_id=uid,
            identity=mapped or self.raw_identity(uid),
            mapped=bool(mapped),
        )

    def allowlist(self, settings_obj: Any) -> tuple[str, ...]:
        settings_obj = settings_obj or _default_settings()
        channel_ids = tuple(getattr(settings_obj, "dingtalk_approver_ids", ()) or ())
        if channel_ids:
            return channel_ids
        return tuple(getattr(settings_obj, "hitl_approver_ids", ()) or ())

    def raw_identity(self, user_id: str) -> str:
        return f"{self.channel}:{user_id}"


__all__ = [
    "DINGTALK_MAX_SKEW_S",
    "DINGTALK_REPLAY_LEDGER",
    "DingTalkApprovalAdapter",
    "build_dingtalk_card",
    "compute_dingtalk_signature",
]
