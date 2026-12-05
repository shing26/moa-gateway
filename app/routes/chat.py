from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.config import settings
from app.deps import adapter, engine, memory, pipeline
from app.fsm.state_machine import Event as FsmEvent
from app.middleware.auth import approver_gate_error
from app.middleware.request_logger import bind_trace, log_request
from app.models.errors import ErrorCode
from app.models.events import MoAEvent, new_trace_id

logger = logging.getLogger("moa.routes.chat")
router = APIRouter()

_WEB_SESSION_PREFIX = "web:"


def web_session_id(raw: str) -> str:
    """规范 Web 聊天会话标识：统一加前缀避免与飞书会话混淆。"""
    sid = (raw or "").strip()
    if not sid:
        return ""
    return sid if sid.startswith(_WEB_SESSION_PREFIX) else f"{_WEB_SESSION_PREFIX}{sid}"


class ChatRequest(BaseModel):
    session_id: str = ""
    text: str = ""
    user_id: str = ""


class ChatHistoryRequest(BaseModel):
    session_id: str = ""


class ChatHitlDecideRequest(BaseModel):
    session_id: str = ""
    trace_id: str = ""
    action: str = ""
    user_id: str = ""


@router.post("/dashboard/api/chat")
async def dashboard_chat(body: ChatRequest, request: Request) -> JSONResponse:
    text = body.text.strip()
    if not text:
        return JSONResponse({"error": ErrorCode.VALIDATION_ERROR.value, "message": "text required"}, status_code=400)
    sid = web_session_id(body.session_id)
    if not sid:
        return JSONResponse({"error": ErrorCode.VALIDATION_ERROR.value, "message": "session_id required"}, status_code=400)

    moa_event = MoAEvent(
        trace_id=new_trace_id(),
        event=FsmEvent.MESSAGE_RECEIVED,
        session_id=sid,
        text=text,
        context={"source": "web_chat"},
        user_id=body.user_id.strip(),
    )
    try:
        result = await pipeline.run(
            moa_event, channel="web", target=sid, request=request,
        )
    except Exception:  # noqa: BLE001 - web 聊天入口：管线任意崩溃转结构化 500，不能向客户端漏栈
        logger.exception("web chat pipeline failed session=%s", sid)
        return JSONResponse(
            {"error": "internal_error", "message": "处理消息时出错了"},
            status_code=500,
        )

    # 工具调用痕迹由 TaskAgent 内嵌在汇总文本中（Mock 的 summarize 自带步骤），
    # 此处透传 status/intent 供前端区分命令 / 重置 / 挂起等分支。
    # status=error 不再伪装成 200（旧实现前端只能显示"（空回复）"）：
    # 结构化 500 携带错误码与消息，chat.js 对非 2xx 有现成的降级展示。
    if result.status == "error":
        return JSONResponse({
            "error": result.error_code or ErrorCode.AGENT_FAILED.value,
            "message": result.text or "处理消息时出错了",
            "session_id": sid,
            "trace_id": result.trace_id,
            "status": result.status,
        }, status_code=500)
    return JSONResponse({
        "session_id": sid,
        "trace_id": result.trace_id,
        "text": result.text,
        "status": result.status,
        "intent": result.intent,
    })


@router.post("/dashboard/api/chat/history")
async def dashboard_chat_history(body: ChatHistoryRequest) -> JSONResponse:
    sid = web_session_id(body.session_id)
    if not sid:
        return JSONResponse({"error": ErrorCode.VALIDATION_ERROR.value, "message": "session_id required"}, status_code=400)
    history = memory.get_history(sid, limit=50)
    return JSONResponse({
        "session_id": sid,
        "history": history,
    })


@router.post("/dashboard/api/chat/hitl/decide")
async def dashboard_chat_hitl_decide(
    body: ChatHitlDecideRequest, request: Request
) -> JSONResponse:
    """Web 对话的 HITL 审批出口：核准 / 驳回一条挂起的输出。

    与飞书卡片回调（``app/routes/feishu.py:_process_hitl_card``）同一套闭环语义：
    **先判审批人闸门 → 再原子认领 → 再推进 FSM → 最后按同名字段写审计**。
    顺序不可调换：无权限的点击不能消耗挂起记录（否则别人再也批不了）；
    重复/并发点击靠 ``pop_hitl`` 的原子认领拿不到 payload，第二个调用者 409。
    """
    action = body.action.strip()
    if action not in ("approve", "reject"):
        return JSONResponse(
            {"error": ErrorCode.VALIDATION_ERROR.value, "message": "action must be approve or reject"},
            status_code=400,
        )
    sid = web_session_id(body.session_id)
    if not sid:
        return JSONResponse(
            {"error": ErrorCode.VALIDATION_ERROR.value, "message": "session_id required"},
            status_code=400,
        )
    trace_id = body.trace_id.strip()
    operator_id = body.user_id.strip()
    hitl_id = trace_id or sid
    # 决策审计与触发审批的请求共享同一 trace，人工决定因此可按 trace 回流评测。
    bind_trace(hitl_id)
    started = time.time()

    # 审批人闸门必须在认领之前：白名单为空时 fail-closed（除非显式 insecure）。
    gate_error = approver_gate_error(
        operator_id,
        settings.hitl_approver_ids,
        raw_insecure=settings.gateway_allow_insecure,
    )
    if gate_error is not None:
        logger.warning("web hitl rejected: %s (hitl_id=%s)", gate_error, hitl_id)
        return JSONResponse(
            {"error": ErrorCode.UNAUTHORIZED.value, "message": "没有审批该请求的权限"},
            status_code=403,
        )

    # 原子认领（取走即删除）：不存在 / 已失效 / 已被并发的另一次点击认领同一处理。
    hitl = engine.session_store.pop_hitl(hitl_id)
    if hitl is None:
        logger.warning("web hitl not available hitl_id=%s", hitl_id)
        return JSONResponse(
            {
                "error": ErrorCode.HITL_REQUEST_NOT_FOUND.value,
                "message": "该审批请求已失效或已被处理",
            },
            status_code=409,
        )

    try:
        _context, expired = await engine.decide_hitl(
            session_id=sid,
            trace_id=trace_id or hitl_id,
            approve=(action == "approve"),
        )
        # 与飞书路径同一语义：审计里的 hitl_duration_ms 是"从挂起到人工决定"的
        # 真实时延，而不是本次请求的处理耗时（后者走 duration_ms）。
        human_latency_ms = (
            round((time.time() - hitl.created_at) * 1000, 1)
            if hitl.created_at > 0
            else 0.0
        )
        duration_ms = round((time.time() - started) * 1000, 1)
        if expired:
            # 重启后挂起记录还在、FSM 会话状态已丢：不假装成功，明确要求重新发起。
            await log_request(
                request, 200, duration_ms, session_id=sid,
                agent_name=hitl.agent_name, intent=hitl.intent,
                guard_action="hitl_expired", input_text="",
                output_text=hitl.agent_output[:2000], hitl_decision=action,
                hitl_duration_ms=human_latency_ms, hitl_kind=hitl.hitl_kind,
                hitl_operator=operator_id,
            )
            return JSONResponse({
                "status": "expired",
                "text": "审批已失效，请重新发起该请求",
                "trace_id": trace_id,
            })
        if action == "approve":
            adapted = adapter.adapt(
                hitl.agent_output, channel=hitl.channel, target=hitl.target
            )
            text = adapted.text or hitl.agent_output
        else:
            text = "已拒绝，输出已按你的选择丢弃"
        await log_request(
            request, 200, duration_ms, session_id=sid,
            agent_name=hitl.agent_name, intent=hitl.intent,
            guard_action=f"hitl_{action}", input_text="",
            output_text=hitl.agent_output[:2000], hitl_decision=action,
            hitl_duration_ms=human_latency_ms, hitl_kind=hitl.hitl_kind,
            hitl_operator=operator_id,
        )
    except Exception:  # noqa: BLE001 - 审批出口：任意失败转结构化 500，不向客户端漏栈
        logger.exception("web hitl decision failed trace=%s action=%s", hitl_id, action)
        return JSONResponse(
            {"error": ErrorCode.INTERNAL_ERROR.value, "message": "处理审批时出错了，请稍后重试"},
            status_code=500,
        )
    return JSONResponse({
        "status": "approved" if action == "approve" else "rejected",
        "text": text,
        "trace_id": trace_id,
    })


__all__ = ["router", "web_session_id"]
