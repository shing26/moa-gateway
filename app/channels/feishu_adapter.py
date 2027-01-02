"""飞书渠道审批适配器（WD-CHANNEL-1 契约补充 F）。

飞书是统一渠道接口的第一个适配器（真接 + 活体真单）：复用既有
``feishu_cards`` / ``feishu_actions`` / ``feishu_signature`` / 官方 SDK 长连接，
``channel`` 固定为 ``feishu``；核心审批/闸门/审计只通过统一接口使用它。
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

from app.channels.contracts import ChannelCallbackResult, ChannelIdentity
from app.channels.feishu_actions import card_action_from_body
from app.channels.feishu_cards import ApprovalCard, FeishuCardSender
from app.channels.feishu_signature import verify_verification_token
from app.middleware.auth import insecure_mode_enabled

logger = logging.getLogger("moa.channels.feishu_adapter")


def _default_settings() -> Any:
    from app.config import settings

    return settings


def _default_sender(settings_obj: Any) -> FeishuCardSender | None:
    from app.channels.feishu_auth import FeishuAuthConfig, FeishuTokenProvider

    app_id = str(getattr(settings_obj, "feishu_app_id", "") or "").strip()
    app_secret = str(getattr(settings_obj, "feishu_app_secret", "") or "").strip()
    if not app_id or not app_secret:
        return None
    auth = FeishuTokenProvider(FeishuAuthConfig(app_id=app_id, app_secret=app_secret))
    return FeishuCardSender(auth)


class FeishuApprovalAdapter:
    """飞书适配器：官方卡片载荷 + token 校验 + open_id 身份映射。"""

    channel = "feishu"

    def __init__(self, sender: Any | None = None) -> None:
        self._sender = sender

    def get_sender(self) -> Any:
        # 路由层对飞书仍使用 ``_feishu_card_sender()``（保留既有测试注入点）；
        # 只有显式注入或直接调用适配器发送时才在这里构造 sender。
        return self._sender

    def build_approval_card(self, card: ApprovalCard) -> dict[str, Any]:
        return card.to_card_payload()

    async def send_approval_card(self, card: ApprovalCard) -> str:
        sender = self._sender or _default_sender(_default_settings())
        if sender is None:
            return ""
        return await sender.send_card_with_id(card)

    async def update_approval_card(self, message_id: str, card: ApprovalCard) -> bool:
        if not message_id:
            return False
        sender = self._sender or _default_sender(_default_settings())
        if sender is None:
            return False
        return await sender.update_card(message_id, card)

    def parse_callback(
        self, body: Mapping[str, Any], *, source: str = "http_callback"
    ) -> Any:
        if not isinstance(body, dict):
            return None
        return card_action_from_body(body, source=source, channel=self.channel)

    def verify_callback(
        self,
        body: Mapping[str, Any],
        *,
        raw_body: bytes = b"",
        headers: Mapping[str, str] | None = None,
        now: float | None = None,
        settings_obj: Any = None,
    ) -> ChannelCallbackResult:
        if not isinstance(body, dict):
            return ChannelCallbackResult(verified=False, reason="invalid_payload")
        settings_obj = settings_obj or _default_settings()
        token = str(getattr(settings_obj, "feishu_verification_token", "") or "")
        allow_insecure = insecure_mode_enabled(
            getattr(settings_obj, "gateway_allow_insecure", "")
        )
        if not verify_verification_token(body, token, allow_insecure=allow_insecure):
            return ChannelCallbackResult(verified=False, reason="unauthorized")
        action = self.parse_callback(body, source="http_callback")
        if action is None:
            return ChannelCallbackResult(verified=False, reason="invalid_payload")
        return ChannelCallbackResult(action=action, verified=True)

    def map_identity(self, user_id: str, settings_obj: Any) -> ChannelIdentity:
        settings_obj = settings_obj or _default_settings()
        uid = str(user_id or "").strip()
        mapping = getattr(settings_obj, "feishu_identity_map", None) or {}
        mapped = str(mapping.get(uid, "") or "").strip()
        return ChannelIdentity(
            channel=self.channel,
            user_id=uid,
            identity=mapped or self.raw_identity(uid),
            mapped=bool(mapped),
        )

    def allowlist(self, settings_obj: Any) -> tuple[str, ...]:
        settings_obj = settings_obj or _default_settings()
        return tuple(getattr(settings_obj, "hitl_approver_ids", ()) or ())

    def raw_identity(self, user_id: str) -> str:
        return f"{self.channel}:{user_id}"


__all__ = ["FeishuApprovalAdapter"]
