from __future__ import annotations

import hmac
import logging
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.config import settings
from app.deps import adapter, engine, memory, pipeline
from app.fsm.state_machine import Event as FsmEvent
from app.middleware.request_logger import bind_trace, log_request
from app.models.errors import ErrorCode
from app.models.events import MoAEvent, new_trace_id

logger = logging.getLogger("moa.routes.chat")
router = APIRouter()

_WEB_SESSION_PREFIX = "web:"
# Web 审批的独立令牌头。与 dashboard Basic 共享口令分离：Basic 只证明"能进面板"，
# 该令牌才证明"有权批准模型输出"。令牌不得写日志、回显或进审计。
_HITL_APPROVER_TOKEN_HEADER = "X-HITL-Approver-Token"


def _token_eq(supplied: str, expected: str) -> bool:
    """常量时间比较，避免按字符提前返回带来的时序侧信道。"""
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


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
        # 有出处的回答（B14-WD）：只增字段，既有消费方忽略新字段不受影响。
        "sources": list(result.sources or ()),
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
    **先判审批令牌闸 → 再原子认领 → 再推进 FSM → 最后按同名字段写审计**。
    顺序不可调换：没有令牌的点击不能消耗挂起记录（否则别人再也批不了）；
    重复/并发点击靠 ``pop_hitl`` 的原子认领拿不到 payload，第二个调用者 409。

    身份：dashboard 的 Basic 共享口令只证明"能进面板"，无法证明"谁在批准"。
    因此审批人身份由请求头 ``X-HITL-Approver-Token`` 的独立令牌证明，审计里的
    ``hitl_operator`` 取配置的 ``HITL_WEB_APPROVER_LABEL``。**不接受请求体里的
    user_id 作为身份**，``GATEWAY_ALLOW_INSECURE`` 也不绕过令牌闸。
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
    hitl_id = trace_id or sid
    # 决策审计与触发审批的请求共享同一 trace，人工决定因此可按 trace 回流评测。
    bind_trace(hitl_id)
    started = time.time()

    # 独立审批令牌闸。fail-closed：未配置令牌一律不可审批；令牌缺失/不匹配一律
    # 拒绝。两者都必须在 pop_hitl 之前——无权限的点击不能消耗待审批记录。
    expected_token = settings.hitl_web_approver_token
    if not expected_token:
        logger.warning("web hitl approver token not configured (hitl_id=%s)", hitl_id)
        return JSONResponse(
            {"error": "web_hitl_not_configured", "message": "Web 审批未配置"},
            status_code=503,
        )
    supplied_token = request.headers.get(_HITL_APPROVER_TOKEN_HEADER, "")
    if not supplied_token or not _token_eq(supplied_token, expected_token):
        # 不记录令牌本身：它可能是用户错输的真实令牌。
        logger.warning("web hitl approver token missing or invalid (hitl_id=%s)", hitl_id)
        return JSONResponse(
            {"error": ErrorCode.UNAUTHORIZED.value, "message": "审批令牌无效"},
            status_code=403,
        )
    # 审批人身份来自配置，不来自请求体。
    operator_id = settings.hitl_web_approver_label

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
        # 决策落定后把该轮草稿换成最终文本并摘掉 pending_review 标记：刷新后
        # 不再重建审批卡。approve 用与返回值同一份最终文本，reject 用拒绝文案
        # （被拒输出不得留成正常历史）。找不到条目时是无操作——重复决策在这
        # 之前已被 409 拦住，过期决策在上面的 expired 分支提前返回。
        try:
            memory.resolve_pending(hitl.session_id or sid, trace_id or hitl_id, text)
        except Exception:  # noqa: BLE001 - 历史写回旁路：失败只告警，审批结果已经生效
            logger.warning(
                "web hitl history write-back failed session=%s trace=%s",
                hitl.session_id or sid, hitl_id, exc_info=True,
            )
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
