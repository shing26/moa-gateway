from __future__ import annotations

from app.channels.feishu import FeishuChannelAdapter, FeishuConfig
from app.channels.base import ChannelAdapter, ChannelMessage
from app.channels.contracts import (
    ChannelApprovalAdapter,
    ChannelCallbackResult,
    ChannelIdentity,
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
from app.channels.feishu_adapter import FeishuApprovalAdapter

__all__ = [
    "ChannelAdapter",
    "ChannelApprovalAdapter",
    "ChannelCallbackResult",
    "ChannelIdentity",
    "ChannelMessage",
    "DingTalkApprovalAdapter",
    "FeishuApprovalAdapter",
    "FeishuChannelAdapter",
    "FeishuConfig",
    "build_dingtalk_card",
    "clear_channel_adapters",
    "compute_dingtalk_signature",
    "get_channel_adapter",
    "normalize_channel",
    "register_channel_adapter",
]
