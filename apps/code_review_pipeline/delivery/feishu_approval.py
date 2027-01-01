"""飞书远程推送审批（A1）。

推送审批此前只有终端端口
（``apps.code_review_pipeline.delivery.approval_port.TerminalPushApprovalPort``）：
非 TTY、服务器或 CI 上一律拒绝，第三个人无法在终端外批准。本模块把同一条
``PushApprovalPort`` 协议接到飞书上，但**不改变交付流程语义**：

* CLI 仍在 ``READY_FOR_PUSH_APPROVAL`` 等待；
* 批准 → 返回 ``ChangeApproval``，由 CLI 用操作者 PAT 推送；
* 拒绝 → 返回 ``None``，既有 flow 落 ``REJECTED``；
* 等待窗口到期 → 抛 ``PushApprovalTimedOut``，超时不是人的决定。

跨进程靠 Redis：CLI 写 pending 记录并发卡，飞书回调原子认领后写 decision，
CLI 轮询 decision。Redis 降级为进程内存时拒绝启用——跨进程看不见的审批
等于没有审批。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from app.engine import HitlRequest
from app.channels.feishu_cards import ApprovalCard
from app.middleware.auth import insecure_mode_enabled
from apps.code_review_pipeline.delivery.ports import PushApprovalTimedOut
from apps.code_review_pipeline.delivery.push_approval_registry import (
    clear_pending,
    write_pending,
)

logger = logging.getLogger("moa.delivery.feishu_approval")

PUSH_APPROVAL_KIND = "push_approval"
DECISION_KEY_PREFIX = "moa:delivery_push_decision"
_PROBE_SUFFIX = "__probe__"


class PushApprovalUnavailable(RuntimeError):
    """配置或共享存储不满足远程审批条件（flow 映射为 INFRA_ERROR）。"""


def decision_key(hitl_id: str) -> str:
    return f"{DECISION_KEY_PREFIX}:{hitl_id}"


def _storage_of(session_store: Any) -> Any | None:
    return getattr(session_store, "_storage", None)


def shared_storage_available(session_store: Any) -> bool:
    """探测 HITL 存储是否真的跨进程可用。

    ``RedisHitlStorage.using_memory`` 只在第一次真实操作后才会反映连通性
    （见 ``app/engine.py`` 的同名注释），所以这里先触发一次读再判断。
    """
    storage = _storage_of(session_store)
    if storage is None:
        return False
    try:
        storage.get(f"{DECISION_KEY_PREFIX}:{_PROBE_SUFFIX}")
    except Exception:  # noqa: BLE001 - 探测失败等价于不可用，审批必须 fail-closed
        logger.exception("delivery push approval storage probe failed")
        return False
    return not bool(getattr(storage, "using_memory", False))


def write_decision(
    session_store: Any,
    hitl_id: str,
    decision: dict[str, Any],
    *,
    ttl_s: int,
) -> bool:
    """把审批决定写进共享存储；存储不可跨进程时返回 ``False``。"""
    storage = _storage_of(session_store)
    if storage is None:
        return False
    if not shared_storage_available(session_store):
        return False
    storage.set(
        decision_key(hitl_id),
        json.dumps(decision, ensure_ascii=False),
        ttl=max(60, int(ttl_s)),
    )
    return True


def read_decision(session_store: Any, hitl_id: str) -> dict[str, Any] | None:
    storage = _storage_of(session_store)
    if storage is None:
        return None
    raw = storage.get(decision_key(hitl_id))
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("delivery push approval decision corrupt hitl_id=%s", hitl_id)
        return None
    return payload if isinstance(payload, dict) else None


@dataclass
class PushApprovalCard:
    """飞书审批卡。鸭子类型满足 ``FeishuCardSender.send_card`` 的调用面。"""

    session_id: str
    trace_id: str
    target: str
    run_id: str
    repo: str
    branch: str
    bundle_hash: str
    patch_hash: str
    verify_exit_code: int
    file_count: int
    expires_at: str
    applicant: str = ""
    channel: str = "feishu"
    head_sha: str = ""
    operator: str = ""
    verifier_conclusion: str = ""
    test_summary: str = ""
    gate: str = "push"
    hitl_id: str = ""

    def _button_value(self, action: str) -> dict[str, Any]:
        value: dict[str, Any] = {
            "action": action,
            "hitl_id": self.hitl_id or self.trace_id,
            "gate": self.gate,
            "trace_id": self.trace_id,
        }
        return value

    def _lines(self) -> list[str]:
        lines = [
            f"**Run**: {self.run_id}",
            f"**仓库**: {self.repo}",
            f"**分支**: {self.branch}",
            f"**HEAD SHA**: `{self.head_sha or '未记录'}`",
            f"**Bundle**: `{self.bundle_hash}`",
            f"**Patch**: `{self.patch_hash}`",
            f"**验证退出码**: {self.verify_exit_code}",
            f"**验证结论**: {self.verifier_conclusion or '未记录'}",
            f"**测试摘要**: {self.test_summary or '未记录'}",
            f"**变更文件**: {self.file_count}",
            f"**过期**: {self.expires_at}",
        ]
        operator = self.operator or self.applicant
        if operator:
            lines.append(f"**发起方/操作者**: {operator}")
        if self.applicant and self.applicant != operator:
            lines.append(f"**申请人**: {self.applicant}")
        return lines

    def to_card_payload(self) -> dict[str, Any]:
        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": "moa-gateway - 推送审批",
                },
                "template": "orange",
            },
            "elements": [
                {"tag": "markdown", "content": "\n".join(self._lines())},
                {"tag": "hr"},
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "批准推送"},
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
            ],
        }

    def to_message_payload(self) -> dict[str, Any]:
        return {
            "receive_id": self.target,
            "msg_type": "interactive",
            "content": json.dumps(self.to_card_payload(), ensure_ascii=False),
        }


class FeishuPushApprovalPort:
    """``PushApprovalPort`` 的飞书实现（阻塞等待 + 跨进程 decision key）。"""

    def __init__(
        self,
        *,
        card_sender: Any,
        session_store: Any,
        run_store: Any,
        github: Any,
        settings_obj: Any,
        poll_interval_s: float = 2.0,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] | None = None,
        id_factory: Callable[[], str] | None = None,
        registry_dir: str | Path | None = None,
    ) -> None:
        self._card_sender = card_sender
        self._session_store = session_store
        self._run_store = run_store
        self._github = github
        self._settings = settings_obj
        self._poll_interval_s = max(0.01, float(poll_interval_s))
        self._sleep = sleep or asyncio.sleep
        self._clock = clock or time.time
        self._id_factory = id_factory or (lambda: uuid.uuid4().hex)
        # 侧车与运行记录同目录（``<run_dir>/.push-approvals/``）。允许显式注入，
        # 单测不必碰生产目录。
        self._registry_dir = (
            Path(registry_dir)
            if registry_dir is not None
            else getattr(run_store, "_directory", None)
        )

    async def request(
        self,
        *,
        run_id: str,
        bundle: Any,
        operator_identity: str = "",
        operator_kind: str = "",
        head_sha: str = "",
        verifier_conclusion: str = "",
        test_summary: str = "",
    ) -> Any:
        cfg = self._settings
        if not bool(getattr(cfg, "feishu_push_approval_enabled", False)):
            raise PushApprovalUnavailable(
                "FEISHU_PUSH_APPROVAL_ENABLED=0；飞书推送审批端口不应被启用"
            )
        target = str(getattr(cfg, "delivery_approval_chat_id", "") or "").strip()
        if not target:
            raise PushApprovalUnavailable(
                "DELIVERY_APPROVAL_CHAT_ID（或 CODE_REVIEW_MERGE_CHANNEL）未配置"
            )
        if not (
            str(getattr(cfg, "feishu_app_id", "") or "").strip()
            and str(getattr(cfg, "feishu_app_secret", "") or "").strip()
        ):
            raise PushApprovalUnavailable(
                "FEISHU_APP_ID/FEISHU_APP_SECRET 未配置，无法发送审批卡"
            )
        insecure = insecure_mode_enabled(
            str(getattr(cfg, "gateway_allow_insecure", "") or "")
        )
        if not tuple(getattr(cfg, "hitl_approver_ids", ()) or ()) and not insecure:
            raise PushApprovalUnavailable(
                "HITL_APPROVER_IDS 未配置，且未显式 GATEWAY_ALLOW_INSECURE=1；"
                "拒绝启用飞书推送审批"
            )
        operator_login = str(await self._github.get_authenticated_login())
        ticket_operator = str(operator_identity or "").strip()
        ticket_kind = str(operator_kind or "").strip()
        if not ticket_operator:
            ticket_operator = f"github:{operator_login}"
        if not ticket_kind:
            ticket_kind = "agent" if ticket_operator.startswith("agent:") else "human"
        identity_map = getattr(cfg, "feishu_identity_map", None) or {}
        operator_open_id = str(getattr(cfg, "feishu_operator_open_id", "") or "").strip()
        if ticket_kind == "agent":
            # 显式 Agent operator 不是某个飞书用户：不能让旧的
            # FEISHU_OPERATOR_OPEN_ID 回退把它误认成审批人本人。
            operator_open_id = ""
        if (
            ticket_kind != "agent"
            and not operator_open_id
            and not identity_map
            and not insecure
        ):
            raise PushApprovalUnavailable(
                "FEISHU_OPERATOR_OPEN_ID 未配置，无法验证 approver ≠ operator"
            )
        if not shared_storage_available(self._session_store):
            raise PushApprovalUnavailable(
                "HITL 存储未连接共享 Redis（进程内存降级）；"
                "飞书推送审批需要 CLI 与回调服务共享同一份存储"
            )

        try:
            run = self._run_store.load(run_id)
        except Exception as exc:  # noqa: BLE001 - 读不到 run 是基础设施错误，不能伪造一条审批
            raise PushApprovalUnavailable(
                f"无法读取 DeliveryRun {run_id!r}: {type(exc).__name__}: {exc}"
            ) from exc
        repo = str(getattr(getattr(run, "request", None), "repo", "") or "")
        resolved_head_sha = str(head_sha or "").strip()
        if not resolved_head_sha:
            push_outcome = getattr(run, "push", None)
            pr = getattr(push_outcome, "pull_request", None) if push_outcome else None
            if pr is not None:
                resolved_head_sha = str(getattr(pr, "head_sha", "") or "")
        if not resolved_head_sha:
            merge_outcome = getattr(run, "merge", None)
            if merge_outcome is not None:
                resolved_head_sha = str(getattr(merge_outcome, "head_sha", "") or "")
        if not resolved_head_sha:
            resolved_head_sha = str(getattr(bundle, "base_sha", "") or "")
        resolved_verifier = str(verifier_conclusion or "").strip()
        if not resolved_verifier:
            verdicts = getattr(run, "verifier_verdicts", None) or ()
            if verdicts:
                last = verdicts[-1]
                decision_text = str(getattr(last, "decision", "") or "")
                reason_text = str(getattr(last, "reason", "") or "")[:120]
                resolved_verifier = (
                    f"{decision_text}: {reason_text}" if reason_text else decision_text
                )
        resolved_tests = str(test_summary or "").strip()
        if not resolved_tests:
            verification = getattr(run, "verification", None)
            if verification is not None:
                resolved_tests = (
                    f"exit={getattr(verification, 'exit_code', -1)} "
                    f"cmd={' '.join(str(x) for x in getattr(verification, 'command', ()) or ())[:120]}"
                )
            else:
                resolved_tests = f"verify_exit_code={int(getattr(bundle, 'verify_exit_code', -1))}"

        timeout_s = max(1, int(getattr(cfg, "feishu_push_approval_timeout_s", 1800)))
        hitl_id = str(self._id_factory())
        created_at = float(self._clock())
        expires_at = datetime.fromtimestamp(
            created_at + timeout_s, tz=timezone.utc
        ).isoformat()
        payload = {
            "run_id": run_id,
            "repo": repo,
            "branch": str(getattr(bundle, "branch", "")),
            "bundle_hash": str(getattr(bundle, "bundle_hash", "")),
            "patch_hash": str(getattr(bundle, "patch_hash", "")),
            "verify_exit_code": int(getattr(bundle, "verify_exit_code", -1)),
            "file_count": len(getattr(bundle, "files", ()) or ()),
            "operator_login": operator_login,
            "operator_identity": ticket_operator,
            "operator_kind": ticket_kind,
            "operator_open_id": operator_open_id,
            "gate": "push",
            "hitl_id": hitl_id,
            "head_sha": resolved_head_sha,
            "verifier_conclusion": resolved_verifier,
            "test_summary": resolved_tests,
            "expires_at": expires_at,
            "timeout_s": timeout_s,
        }
        card = PushApprovalCard(
            session_id=f"delivery:{run_id}",
            # 卡片按钮回传的 trace_id 就是 pending 记录的 key：回调靠它
            # ``pop_hitl`` 认领，所以这里是 hitl_id，不是 bundle.trace_id。
            trace_id=hitl_id,
            hitl_id=hitl_id,
            gate="push",
            target=target,
            run_id=run_id,
            repo=repo,
            branch=payload["branch"],
            bundle_hash=payload["bundle_hash"],
            patch_hash=payload["patch_hash"],
            verify_exit_code=payload["verify_exit_code"],
            file_count=payload["file_count"],
            expires_at=expires_at,
            applicant=operator_login,
            head_sha=resolved_head_sha,
            operator=ticket_operator,
            verifier_conclusion=resolved_verifier,
            test_summary=resolved_tests,
        )
        hitl = HitlRequest(
            session_id=f"delivery:{run_id}",
            trace_id=hitl_id,
            agent_output="\n".join(card._lines()),
            intent=PUSH_APPROVAL_KIND,
            agent_name="delivery_push_gate",
            channel="feishu",
            target=target,
            created_at=created_at,
            hitl_kind=PUSH_APPROVAL_KIND,
            applicant=operator_login,
            reason="推送前人工审批",
            delivery_payload=payload,
        )
        # 先登记再发卡：卡片一到用户就可能点，登记晚一步那次点击会落空。
        self._session_store.store_hitl(hitl_id, hitl)
        send_with_id = getattr(self._card_sender, "send_card_with_id", None)
        if callable(send_with_id):
            message_id = str(await send_with_id(card) or "")
            sent = bool(message_id)
        else:
            # 旧 sender 只有 bool 契约：没有 message id 就改不了卡，也就没有
            # 侧车可写；流程与改造前一致。
            message_id = ""
            sent = bool(await self._card_sender.send_card(card))
        if not sent:
            self._session_store.remove_hitl(hitl_id)
            raise PushApprovalUnavailable("飞书推送审批卡发送失败")
        if message_id:
            # 卡片 id 落进单据，网关侧在过期/拒绝时也能尽力改卡。
            hitl.delivery_payload["message_id"] = message_id
            self._session_store.store_hitl(hitl_id, hitl)
        self._register_pending(
            hitl_id=hitl_id,
            run_id=run_id,
            repo=repo,
            branch=payload["branch"],
            message_id=message_id,
            target=target,
            created_at=created_at,
            expires_at=created_at + timeout_s,
        )

        deadline = created_at + timeout_s
        decision: dict[str, Any] | None = None
        while float(self._clock()) < deadline:
            decision = read_decision(self._session_store, hitl_id)
            if decision is not None:
                break
            await self._sleep(self._poll_interval_s)
        if decision is None:
            await self._resolve_card(
                message_id,
                kind="push_resolved_expired",
                hitl_id=hitl_id,
                run_id=run_id,
                target=target,
            )
            self._clear_pending(hitl_id)
            self._session_store.remove_hitl(hitl_id)
            logger.warning(
                "feishu push approval timed out run_id=%s hitl_id=%s", run_id, hitl_id
            )
            raise PushApprovalTimedOut(
                f"feishu push approval timed out after {timeout_s}s "
                f"run_id={run_id} hitl_id={hitl_id}"
            )

        # 回调已原子认领 pending；这里再清一次是幂等的（超时路径也走同一句）。
        self._session_store.remove_hitl(hitl_id)
        if str(decision.get("decision", "")) != "approve":
            await self._resolve_card(
                message_id,
                kind="push_resolved_rejected",
                hitl_id=hitl_id,
                run_id=run_id,
                target=target,
                approver=str(decision.get("approver", "")),
            )
            self._clear_pending(hitl_id)
            logger.info(
                "feishu push approval rejected run_id=%s reason=%s",
                run_id,
                decision.get("reason", ""),
            )
            return None
        if str(decision.get("bundle_hash", "")) != str(
            getattr(bundle, "bundle_hash", "")
        ):
            await self._resolve_card(
                message_id,
                kind="push_resolved_rejected",
                hitl_id=hitl_id,
                run_id=run_id,
                target=target,
                approver=str(decision.get("approver", "")),
            )
            self._clear_pending(hitl_id)
            logger.warning(
                "feishu push approval bundle mismatch run_id=%s pending=%s current=%s",
                run_id,
                decision.get("bundle_hash", ""),
                getattr(bundle, "bundle_hash", ""),
            )
            return None

        await self._resolve_card(
            message_id,
            kind="push_resolved_approved",
            hitl_id=hitl_id,
            run_id=run_id,
            target=target,
            approver=str(decision.get("approver", "")),
        )
        self._clear_pending(hitl_id)

        from apps.code_review_pipeline.change.pipeline import ChangeApproval

        return ChangeApproval(
            approver=str(decision.get("approver", "")),
            # DeliveryFlow / ChangePublisher 都以 approval.trace_id ==
            # bundle.trace_id 作为进入推送的绑定条件；hitl_id 只用于
            # pending 记录与 decision key 的关联（修正案 1）。
            trace_id=str(getattr(bundle, "trace_id", "")),
            bundle_hash=str(getattr(bundle, "bundle_hash", "")),
            run_id=run_id,
            channel="feishu",
            identity_verified=True,
            operator_login=operator_login,
            gate=str(decision.get("gate", "")),
        )

    def _register_pending(
        self,
        *,
        hitl_id: str,
        run_id: str,
        repo: str,
        branch: str,
        message_id: str,
        target: str,
        created_at: float,
        expires_at: float,
    ) -> None:
        """侧车是展示层：写失败只告警，审批照常进行。"""
        if not message_id or self._registry_dir is None:
            return
        try:
            write_pending(
                self._registry_dir,
                hitl_id=hitl_id,
                run_id=run_id,
                repo=repo,
                branch=branch,
                card_message_id=message_id,
                target=target,
                created_at=created_at,
                expires_at=expires_at,
            )
        except Exception:  # noqa: BLE001 - 侧车写失败不能把审批变成不可用
            logger.warning(
                "failed to write push approval sidecar run_id=%s hitl_id=%s",
                run_id,
                hitl_id,
                exc_info=True,
            )

    def _clear_pending(self, hitl_id: str) -> None:
        if self._registry_dir is None:
            return
        try:
            clear_pending(self._registry_dir, hitl_id)
        except Exception:  # noqa: BLE001 - 清侧车失败只告警，下一轮巡检会再清
            logger.warning(
                "failed to clear push approval sidecar hitl_id=%s",
                hitl_id,
                exc_info=True,
            )

    async def _resolve_card(
        self,
        message_id: str,
        *,
        kind: str,
        hitl_id: str,
        run_id: str,
        target: str,
        approver: str = "",
    ) -> None:
        """把审批卡改成终态；任何展示层异常都吞掉并记录。"""
        if not message_id:
            return
        update_card = getattr(self._card_sender, "update_card", None)
        if not callable(update_card):
            return
        if kind == "push_resolved_approved":
            text = f"✅ 已批准推送（审批人 {approver}）"
        elif kind == "push_resolved_rejected":
            text = f"🚫 已拒绝推送（审批人 {approver}）"
        else:
            text = (
                "⏰ 审批已失效，未推送；"
                f"需要继续请重新 delivery resume --run-id {run_id}"
            )
        card = ApprovalCard(
            session_id=f"delivery:{run_id}",
            trace_id=hitl_id,
            agent_name="delivery_push_gate",
            intent=PUSH_APPROVAL_KIND,
            agent_output=text,
            channel="feishu",
            target=target,
            hitl_kind=kind,
        )
        try:
            await update_card(message_id, card)
        except Exception:  # noqa: BLE001 - 改卡失败不能改变审批结论
            logger.warning(
                "failed to resolve push approval card hitl_id=%s kind=%s",
                hitl_id,
                kind,
                exc_info=True,
            )
