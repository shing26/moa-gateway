"""渠道审批层统一接口（WD-CHANNEL-1 契约补充 F）。

核心审批 / 闸门 / 审计 / 证据链只依赖这里的三件事，渠道无关：

1. 发审批卡（证据摘要 + 批准/拒绝按钮 + 终态更新）；
2. 收回调/事件（官方格式解析 + 验签/可信来源 + 归一化为统一 ``CardAction``）；
3. 身份映射（渠道用户 -> 规范审批人/操作者身份，支撑 approver != operator）。

适配器：

* ``feishu``：:class:`app.channels.feishu_adapter.FeishuApprovalAdapter`（真接）；
* ``dingtalk``：:class:`app.channels.dingtalk.DingTalkApprovalAdapter`（mock-only）。

旧 record / 旧调用缺 ``channel`` 时统一按 ``feishu`` 处理（向后兼容）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol, runtime_checkable

DEFAULT_CHANNEL = "feishu"


def normalize_channel(channel: Any) -> str:
    """Normalize an adapter identifier; empty/legacy values default to feishu."""
    key = str(channel or "").strip().lower()
    return key or DEFAULT_CHANNEL


@dataclass(frozen=True)
class ChannelIdentity:
    """渠道用户到规范身份的一次显式映射结果（不猜）。"""

    channel: str
    user_id: str
    identity: str
    mapped: bool = False
    source: str = "adapter"


@dataclass
class ChannelCallbackResult:
    """回调验签 + 解析 + 重放防护后的统一结果。"""

    action: Any = None
    verified: bool = False
    reason: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.verified and self.action is not None)


@runtime_checkable
class ChannelApprovalAdapter(Protocol):
    """渠道适配器契约：发卡 / 收回调 / 身份映射。"""

    channel: str

    def build_approval_card(self, card: Any) -> dict[str, Any]:
        """Build the channel-native card payload (evidence summary + buttons)."""
        ...

    async def send_approval_card(self, card: Any) -> str:
        """Send a card and return its message id ("" when not sent)."""
        ...

    async def update_approval_card(self, message_id: str, card: Any) -> bool:
        """Best-effort terminal card update."""
        ...

    def parse_callback(
        self, body: Mapping[str, Any], *, source: str = "http_callback"
    ) -> Any:
        """Parse the official callback payload into a unified ``CardAction``."""
        ...

    def verify_callback(
        self,
        body: Mapping[str, Any],
        *,
        raw_body: bytes = b"",
        headers: Mapping[str, str] | None = None,
        now: float | None = None,
        settings_obj: Any = None,
    ) -> ChannelCallbackResult:
        """Verify trusted source/signature/replay, then parse into an action."""
        ...

    def map_identity(self, user_id: str, settings_obj: Any) -> ChannelIdentity:
        """Map a verified channel user id to a canonical approver identity."""
        ...

    def allowlist(self, settings_obj: Any) -> tuple[str, ...]:
        """Return the approver allowlist for this channel's id namespace."""
        ...

    def raw_identity(self, user_id: str) -> str:
        """Return the default canonical identity for an unmapped channel user."""
        ...

    def get_sender(self) -> Any:
        """Return an injected/lazy card sender for terminal card updates."""
        ...


_ADAPTER_REGISTRY: dict[str, ChannelApprovalAdapter] = {}


def register_channel_adapter(adapter: ChannelApprovalAdapter) -> None:
    """Register/replace an adapter instance (tests or custom deployments)."""
    _ADAPTER_REGISTRY[normalize_channel(adapter.channel)] = adapter


def unregister_channel_adapter(channel: str) -> None:
    _ADAPTER_REGISTRY.pop(normalize_channel(channel), None)


def clear_channel_adapters() -> None:
    _ADAPTER_REGISTRY.clear()


def get_channel_adapter(channel: Any) -> ChannelApprovalAdapter | None:
    """Resolve the adapter for an adapter identifier (None = unsupported)."""
    key = normalize_channel(channel)
    if key in _ADAPTER_REGISTRY:
        return _ADAPTER_REGISTRY[key]
    if key == "feishu":
        from app.channels.feishu_adapter import FeishuApprovalAdapter

        return FeishuApprovalAdapter()
    if key == "dingtalk":
        from app.channels.dingtalk import DingTalkApprovalAdapter

        return DingTalkApprovalAdapter()
    return None
