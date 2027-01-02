from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

from app.channels.feishu_auth import FeishuTokenProvider

logger = logging.getLogger("moa.channels.feishu_cards")

# 卡片外观按审批来源切换。失败升级卡片里没有"待批准的输出"，只有失败详情；
# 沿用审批卡片的标题与标签会让人误以为有内容要批，所以这里显式区分。
_HITL_TITLES = {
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
_HITL_TEMPLATES = {
    "failure_escalation": "red",
    "notification": "blue",
    "merge_ci_failure": "red",
    "merge_resolved_merged": "green",
    "merge_resolved_external_merged": "orange",
    "merge_resolved_superseded": "orange",
    "merge_resolved_failed": "red",
    "push_resolved_expired": "orange",
    "push_resolved_approved": "green",
    "push_resolved_rejected": "red",
    "issue_event": "blue",
}
_HITL_OUTPUT_LABELS = {
    "failure_escalation": "失败详情",
    "notification": "详情",
    "merge_ci_failure": "失败详情",
    "merge_resolved_merged": "结果",
    "merge_resolved_external_merged": "状态",
    "merge_resolved_superseded": "状态",
    "merge_resolved_failed": "状态",
    "push_resolved_expired": "状态",
    "push_resolved_approved": "结果",
    "push_resolved_rejected": "结果",
    "issue_event": "详情",
}
# 只有真的接了审批闭环的卡片才该有按钮。"notification" 用于**没有审批落地**的链路
# （如 PR 审查报告）：那条路径从不 store_hitl，渲染审批按钮等于承诺一个点了必然
# 失效的动作（2026-09-23 修正）。"merge_ci_failure" 同理：CI 红时没有可批准的东西，
# 人只能去看日志（2026-10-09 修正——此前失败卡片也渲染了批准/拒绝）。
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

# 通知、摘要和合并终态是给人读的短文本，代码围栏会造成横向滚动；
# 审批卡与 CI 失败详情仍保留围栏，因为那里可能是日志或多行原文。
_TEXT_BODY_KINDS = frozenset(
    {
        "notification",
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


@dataclass
class ApprovalCard:
    session_id: str
    trace_id: str
    agent_name: str
    intent: str
    agent_output: str
    channel: str
    target: str
    # 审批来源：guard 策略判定（"review"）／评估器判定（"eval_review"）／
    # 自动处理失败后的升级（"failure_escalation"）。默认值让既有构造点不变。
    hitl_kind: str = "review"
    # 审批单据的两个基本字段：谁申请的、为什么（2026-09-23 补，与 HitlRequest 对齐）。
    # 为空时不渲染对应行，既有卡片外观不变。
    applicant: str = ""
    reason: str = ""
    # 摘要、PR 事件卡不需要内部代理/意图/追踪；审批与失败升级仍保留，供审计定位。
    show_meta: bool = True
    show_trace: bool = True
    # 渠道审批单据标识（WD-CHANNEL-1）。为空时按钮 value 与旧版逐字一致；
    # 非空时按钮只额外带上单据标识（hitl_id / gate），不携带决策或身份。
    hitl_id: str = ""
    gate: str = ""
    # 证据摘要（WD-CHANNEL-1 B）：合并审批卡等使用；默认空 = 旧卡片载荷逐字不变。
    evidence_lines: tuple[str, ...] = ()

    def _button_value(self, action: str) -> dict[str, Any]:
        value: dict[str, Any] = {
            "action": action,
            "session_id": self.session_id,
            "trace_id": self.trace_id,
        }
        if self.hitl_id:
            value["hitl_id"] = self.hitl_id
        if self.gate:
            value["gate"] = self.gate
        return value

    def to_card_payload(self) -> dict[str, Any]:
        output = self.agent_output[:2000]
        output = re.sub(r"`{3,}", lambda match: "\u200b".join(match.group()), output)
        elements: list[dict[str, Any]] = []
        if self.show_meta:
            elements += [
                {"tag": "markdown", "content": f"**代理**: {self.agent_name}"},
                {"tag": "markdown", "content": f"**意图**: {self.intent}"},
            ]
        if self.show_meta and self.show_trace:
            elements.append(
                {"tag": "markdown", "content": f"**追踪**: {self.trace_id}"}
            )
        if self.applicant:
            elements.append(
                {"tag": "markdown", "content": f"**申请人**: {self.applicant}"}
            )
        if self.reason:
            elements.append({"tag": "markdown", "content": f"**事由**: {self.reason}"})
        label = _HITL_OUTPUT_LABELS.get(self.hitl_kind, "详情")
        if self.hitl_kind in _TEXT_BODY_KINDS:
            body = f"**{label}**:\n{output}"
        else:
            body = f"**{label}**:\n```\n{output}\n```"
        elements += [{"tag": "hr"}, {"tag": "markdown", "content": body}]
        for line in self.evidence_lines:
            if line.strip():
                elements.append({"tag": "markdown", "content": line})
        if self.hitl_kind not in _NO_ACTION_KINDS:
            elements += [
                {"tag": "hr"},
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "批准"},
                            "value": self._button_value("approve"),
                            "type": "primary",
                        },
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "拒绝"},
                            "value": self._button_value("reject"),
                            "type": "danger",
                        },
                    ],
                },
            ]
        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": _HITL_TITLES.get(
                        self.hitl_kind, "moa-gateway - 人工审批请求"
                    ),
                },
                "template": _HITL_TEMPLATES.get(self.hitl_kind, "orange"),
            },
            "elements": elements,
        }

    def to_message_payload(self) -> dict[str, Any]:
        content = json.dumps(self.to_card_payload(), ensure_ascii=False)
        return {"receive_id": self.target, "msg_type": "interactive", "content": content}


class FeishuCardSender:
    def __init__(self, auth: FeishuTokenProvider, *, timeout: float = 10.0) -> None:
        self._auth = auth
        self.timeout = timeout

    async def send_card_with_id(self, card: ApprovalCard) -> str:
        """Send an interactive card and return its message id.

        Returns ``""`` when the card was not sent (wrong channel, transport error,
        or a Feishu business error). Callers that only need success should use
        :meth:`send_card`, which keeps the historical bool contract.
        """
        # 渠道守卫（2026-10-02）。**与 FeishuChannelAdapter.send 的同名判断对齐**——
        # 那个适配器有一句 `if message.channel != "feishu": return False`，而这里
        # 没有，于是结构上就允许"把 web 渠道的卡片发去飞书"。
        #
        # 实测（scripts/probe_feishu_target_mismatch.py）：dashboard 的
        # `/dashboard/api/chat` 是 `pipeline.run(..., channel="web", target=sid)`，
        # target 是 **session id**。而这里固定用 `receive_id_type=chat_id`，于是
        # 一个 session id 被当成飞书会话 id 发出去：
        #
        #   receive_id='web:web-probe-1'  -> code=230001 invalid receive_id
        #   receive_id='oc_5e2a…'         -> code=0    success
        #
        # 也就是说，只要在 dashboard 上触发一次 HITL（REVIEW 判定走 pipeline.py:599
        # 的 card_sender.send_card），就必然产生一次飞书报错——错误码随 target 里
        # 装的是什么而变（200671 / 230001 都见过），所以之前一直对不上号。
        #
        # 这里必须**在发之前**拒绝：卡片本来就是按渠道寻址的，web 渠道的卡片没有
        # 飞书目的地，不发才是正确行为，不是"发失败"。
        if card.channel != "feishu":
            logger.info(
                "skip card for non-feishu channel: channel=%s session=%s",
                card.channel,
                card.session_id,
            )
            return ""
        try:
            token = await self._auth.get_token()
            payload = card.to_message_payload()
            url = f"{self._auth.config.base_url}/im/v1/messages"
            params = {"receive_id_type": "chat_id"}
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(
                    url,
                    json=payload,
                    params=params,
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                )
                resp.raise_for_status()
                data = resp.json()
                if data.get("code") != 0:
                    logger.error("feishu card send failed: %s", data)
                    return ""
                logger.info("feishu approval card sent session=%s", card.session_id)
                message_id = (data.get("data") or {}).get("message_id")
                return str(message_id or "")
        except httpx.HTTPStatusError as exc:
            # 飞书对畸形请求体/参数返回 HTTP 4xx，错误原因在响应体里，必须记下来才能定位
            body = exc.response.text[:500] if exc.response is not None else ""
            logger.error("feishu card send http error: %s body=%s", exc, body)
            return ""
        except Exception as exc:  # noqa: BLE001 - 发卡通知：任意传输/解析异常转 False，审批卡片失败不拖垮请求
            logger.exception("feishu card send error: %s", exc)
            return ""

    async def send_card(self, card: ApprovalCard) -> bool:
        """Backwards-compatible bool wrapper around :meth:`send_card_with_id`."""
        return bool(await self.send_card_with_id(card))

    async def update_card(self, message_id: str, card: Any) -> bool:
        """Replace an existing interactive card in place."""
        if not message_id:
            return False
        if card.channel != "feishu":
            return False
        try:
            token = await self._auth.get_token()
            url = f"{self._auth.config.base_url}/im/v1/messages/{message_id}"
            payload = {
                "content": json.dumps(card.to_card_payload(), ensure_ascii=False)
            }
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.patch(
                    url,
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                if data.get("code") != 0:
                    logger.error("feishu card update failed: %s", data)
                    return False
                return True
        except httpx.HTTPStatusError as exc:
            body = exc.response.text[:500] if exc.response is not None else ""
            logger.error("feishu card update http error: %s body=%s", exc, body)
            return False
        except Exception as exc:  # noqa: BLE001 - 更新卡片：任意传输/解析异常转 False，调用方只关心是否更新成功
            logger.exception("feishu card update error: %s", exc)
            return False


def parse_card_callback(body: dict[str, Any]) -> tuple[str, str, str] | None:
    try:
        value = body.get("action", {}).get("value", {}) or body.get("value", {})
        session_id = value.get("session_id", "")
        trace_id = value.get("trace_id", "")
        action = value.get("action", "")
        if not session_id or not action:
            return None
        return session_id, trace_id, action
    except Exception:  # noqa: BLE001 - 解析飞书回调：回调结构任意畸形都返回 None 忽略该回调，端点不能因此 500
        return None
