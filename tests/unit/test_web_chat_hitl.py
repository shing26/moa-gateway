"""Web 对话 HITL 审批出口的契约测试（design-m4-web-hitl v1.1 AC5'）。

v1.1：审批人身份改为独立审批令牌（请求头 ``X-HITL-Approver-Token``），
请求体的 ``user_id`` 不再作为身份。覆盖：

1. 令牌未配置 → 503 且 ``pop_hitl`` 未被调用（记录仍在）；
2. 令牌缺失 / 错误 → 403 且 ``pop_hitl`` 未被调用；
3. 正确令牌 approve → ``decide_hitl`` 被调用、返回恢复文本、审计齐全且
   ``hitl_operator`` = 配置的 label；
4. 连点两次 → 第二次 409，审计只有一条；
5. 记录过期 → ``hitl_expired`` 语义与飞书路径一致；
6. reject 路径同样走通并正确审计；
另断言：``GATEWAY_ALLOW_INSECURE=1`` 不能绕过令牌闸；令牌不出现在日志/响应里。
"""

from __future__ import annotations

import asyncio
import time

from app.config import settings
from app.deps import engine
from app.engine import HitlRequest
from app.fsm.state_machine import Event as FsmEvent
from app.main import app
from app.models.events import MoAEvent
import app.routes.chat as chat_route
from tests.support import app_client

APPROVE_PATH = "/dashboard/api/chat/hitl/decide"
TOKEN_HEADER = "X-HITL-Approver-Token"
GOOD_TOKEN = "test-" + "approver-token"
LABEL = "web-approver-test"


class _PopSpy:
    """记录 pop_hitl 调用次数，并透传给真实实现。"""

    def __init__(self, real) -> None:
        self.calls: list[str] = []
        self._real = real

    def __call__(self, hitl_id: str):
        self.calls.append(hitl_id)
        return self._real(hitl_id)


class _DecideSpy:
    """记录 decide_hitl 的调用参数，并透传给真实实现。"""

    def __init__(self, real) -> None:
        self.calls: list[dict] = []
        self._real = real

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return await self._real(**kwargs)


class _AuditRecorder:
    """替代 log_request：只记录，不落盘。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def __call__(self, *args, **kwargs) -> None:
        self.calls.append({"args": args, **kwargs})


async def _suspend_session(session_id: str, trace_id: str) -> None:
    """把会话推进到 SUSPENDED，使 HUMAN_APPROVED/REJECTED 是合法迁移。"""
    await engine.handle_event(MoAEvent(
        trace_id=trace_id, event=FsmEvent.MESSAGE_RECEIVED,
        session_id=session_id, text="", context={},
    ))
    await engine.handle_event(MoAEvent(
        trace_id=trace_id, event=FsmEvent.NEEDS_HUMAN,
        session_id=session_id, text="", context={},
    ))


def _store_pending(
    session_id: str,
    trace_id: str,
    *,
    suspended: bool = True,
    created_at: float = 0.0,
    agent_output: str = "恢复后的输出内容",
) -> None:
    if suspended:
        asyncio.run(_suspend_session(session_id, trace_id))
    if created_at <= 0:
        created_at = time.time()
    engine.session_store.store_hitl(session_id, HitlRequest(
        session_id=session_id,
        trace_id=trace_id,
        agent_output=agent_output,
        intent="coding",
        agent_name="coder",
        channel="web",
        target=session_id,
        created_at=created_at,
    ))


def _cleanup(session_id: str, trace_id: str) -> None:
    engine.session_store.remove_hitl(trace_id)
    engine.reset_session(session_id)


def _configure_token(
    monkeypatch,
    *,
    token: str = GOOD_TOKEN,
    label: str = LABEL,
    allow_insecure: str = "",
) -> None:
    monkeypatch.setattr(settings, "hitl_web_approver_token", token)
    monkeypatch.setattr(settings, "hitl_web_approver_label", label)
    # v1.0 的白名单闸门已不参与 Web 决策；置成空/非空都不应影响结果。
    monkeypatch.setattr(settings, "hitl_approver_ids", ())
    monkeypatch.setattr(settings, "gateway_allow_insecure", allow_insecure)


def _post(client, *, session_id: str, trace_id: str, action: str, token: str | None):
    headers = {}
    if token is not None:
        headers[TOKEN_HEADER] = token
    return client.post(
        APPROVE_PATH,
        json={"session_id": session_id, "trace_id": trace_id, "action": action},
        headers=headers,
    )


def test_unconfigured_token_is_503_and_does_not_pop(monkeypatch) -> None:
    """AC5'.1：令牌未配置 → 503，且挂起记录未被消耗。"""
    _configure_token(monkeypatch, token="")
    session_id, trace_id = "web:hitl-nocfg", "trace-web-hitl-nocfg"
    _store_pending(session_id, trace_id)
    spy = _PopSpy(engine.session_store.pop_hitl)
    monkeypatch.setattr(engine.session_store, "pop_hitl", spy)
    try:
        with app_client(app) as client:
            res = _post(
                client, session_id="hitl-nocfg", trace_id=trace_id,
                action="approve", token=GOOD_TOKEN,
            )
            assert res.status_code == 503
            assert res.json()["message"] == "Web 审批未配置"
            assert spy.calls == [], "未配置令牌时不能走到 pop_hitl"
            assert engine.session_store.get_hitl(trace_id) is not None, "待审批记录必须还在"
    finally:
        _cleanup(session_id, trace_id)


def test_missing_or_wrong_token_is_403_and_does_not_pop(monkeypatch, caplog) -> None:
    """AC5'.2：令牌缺失 / 错误 → 403，不消耗记录，且令牌不进日志/响应。"""
    _configure_token(monkeypatch)
    wrong_token = "wrong-" + "approver-token"
    for suffix, supplied in (("missing", None), ("wrong", wrong_token)):
        session_id = f"web:hitl-{suffix}"
        trace_id = f"trace-web-hitl-{suffix}"
        _store_pending(session_id, trace_id)
        spy = _PopSpy(engine.session_store.pop_hitl)
        monkeypatch.setattr(engine.session_store, "pop_hitl", spy)
        try:
            with caplog.at_level("DEBUG", logger="moa.routes.chat"):
                with app_client(app) as client:
                    res = _post(
                        client, session_id=f"hitl-{suffix}", trace_id=trace_id,
                        action="approve", token=supplied,
                    )
                    assert res.status_code == 403
                    assert res.json()["message"] == "审批令牌无效"
                    assert spy.calls == [], "令牌无效时不能走到 pop_hitl"
                    assert (
                        engine.session_store.get_hitl(trace_id) is not None
                    ), "待审批记录必须还在"
                assert wrong_token not in res.text, "响应不得回显令牌"
            assert wrong_token not in caplog.text, "日志不得记录令牌"
        finally:
            _cleanup(session_id, trace_id)


def test_approve_calls_decide_restores_text_and_writes_full_audit(monkeypatch) -> None:
    """AC5'.3：正确令牌批准 → decide_hitl 被调用、恢复文本、审计齐全且身份取 label。"""
    _configure_token(monkeypatch)
    session_id, trace_id = "web:hitl-approve", "trace-web-hitl-approve"
    # 挂起于 5 秒前：hitl_duration_ms 必须反映这段真实等待，而不是请求处理耗时。
    _store_pending(session_id, trace_id, created_at=time.time() - 5)
    audits = _AuditRecorder()
    decide = _DecideSpy(engine.decide_hitl)
    monkeypatch.setattr(chat_route, "log_request", audits)
    monkeypatch.setattr(engine, "decide_hitl", decide)
    try:
        with app_client(app) as client:
            res = _post(
                client, session_id="hitl-approve", trace_id=trace_id,
                action="approve", token=GOOD_TOKEN,
            )
            assert res.status_code == 200
            assert engine.session_store.get_hitl(trace_id) is None, "决策后记录已被认领"
        assert res.json() == {
            "status": "approved",
            "text": "恢复后的输出内容",
            "trace_id": trace_id,
        }
        assert GOOD_TOKEN not in res.text, "响应不得回显令牌"
        assert len(decide.calls) == 1
        assert decide.calls[0]["session_id"] == session_id
        assert decide.calls[0]["approve"] is True
        assert len(audits.calls) == 1, "一次决策只能写一条审计"
        audit = audits.calls[0]
        assert audit["guard_action"] == "hitl_approve"
        assert audit["hitl_kind"] == "review"
        assert audit["hitl_operator"] == LABEL, "审批人身份必须来自配置 label"
        assert audit["hitl_decision"] == "approve"
        assert audit["hitl_duration_ms"] >= 4000, "时延必须从挂起时刻算起"
        assert GOOD_TOKEN not in repr(audit), "审计不得记录令牌"
    finally:
        _cleanup(session_id, trace_id)


def test_reject_discards_output_and_writes_audit(monkeypatch) -> None:
    """AC5'.6：reject 路径同样闭环，且不把被拒输出返回给前端。"""
    _configure_token(monkeypatch)
    session_id, trace_id = "web:hitl-reject", "trace-web-hitl-reject"
    _store_pending(session_id, trace_id, agent_output="不该被送达的敏感输出")
    audits = _AuditRecorder()
    monkeypatch.setattr(chat_route, "log_request", audits)
    try:
        with app_client(app) as client:
            res = _post(
                client, session_id="hitl-reject", trace_id=trace_id,
                action="reject", token=GOOD_TOKEN,
            )
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "rejected"
        assert "不该被送达的敏感输出" not in data["text"]
        assert data["trace_id"] == trace_id
        assert len(audits.calls) == 1
        audit = audits.calls[0]
        assert audit["guard_action"] == "hitl_reject"
        assert audit["hitl_decision"] == "reject"
        assert audit["hitl_operator"] == LABEL
        assert audit["hitl_kind"] == "review"
        assert audit["hitl_duration_ms"] >= 0
    finally:
        _cleanup(session_id, trace_id)


def test_double_click_second_call_is_409_with_single_audit(monkeypatch) -> None:
    """AC5'.4：连点两次 → 第二次 409，且只产生一条决策审计。"""
    _configure_token(monkeypatch)
    session_id, trace_id = "web:hitl-double", "trace-web-hitl-double"
    _store_pending(session_id, trace_id)
    audits = _AuditRecorder()
    monkeypatch.setattr(chat_route, "log_request", audits)
    try:
        with app_client(app) as client:
            first = _post(
                client, session_id="hitl-double", trace_id=trace_id,
                action="approve", token=GOOD_TOKEN,
            )
            second = _post(
                client, session_id="hitl-double", trace_id=trace_id,
                action="approve", token=GOOD_TOKEN,
            )
        assert first.status_code == 200
        assert second.status_code == 409
        assert second.json()["message"] == "该审批请求已失效或已被处理"
        assert len(audits.calls) == 1, "第二次点击不能重复写审计"
    finally:
        _cleanup(session_id, trace_id)


def test_expired_session_records_hitl_expired_and_asks_to_retry(monkeypatch) -> None:
    """AC5'.5：记录残留但 FSM 状态已丢 → hitl_expired，明确告知重新发起。"""
    _configure_token(monkeypatch)
    session_id, trace_id = "web:hitl-expired", "trace-web-hitl-expired"
    # 只写挂起记录，不推进 FSM：模拟服务重启后 _session_states 已清空。
    _store_pending(session_id, trace_id, suspended=False)
    audits = _AuditRecorder()
    monkeypatch.setattr(chat_route, "log_request", audits)
    try:
        with app_client(app) as client:
            res = _post(
                client, session_id="hitl-expired", trace_id=trace_id,
                action="approve", token=GOOD_TOKEN,
            )
            assert res.status_code == 200
            assert engine.session_store.get_hitl(trace_id) is None, "过期记录同样被认领消耗"
        data = res.json()
        assert data["status"] == "expired"
        assert "审批已失效" in data["text"]
        assert data["trace_id"] == trace_id
        assert len(audits.calls) == 1
        audit = audits.calls[0]
        assert audit["guard_action"] == "hitl_expired"
        assert audit["hitl_decision"] == "approve"
        assert audit["hitl_operator"] == LABEL
        assert audit["hitl_kind"] == "review"
    finally:
        _cleanup(session_id, trace_id)


def test_insecure_mode_cannot_bypass_token_gate(monkeypatch) -> None:
    """AC5' 附加：GATEWAY_ALLOW_INSECURE=1 也不能绕过令牌闸。"""
    # 未配置令牌 + insecure → 仍然 503。
    _configure_token(monkeypatch, token="", allow_insecure="1")
    session_id, trace_id = "web:hitl-insecure-nocfg", "trace-web-hitl-insecure-nocfg"
    _store_pending(session_id, trace_id)
    spy = _PopSpy(engine.session_store.pop_hitl)
    monkeypatch.setattr(engine.session_store, "pop_hitl", spy)
    try:
        with app_client(app) as client:
            res = _post(
                client, session_id="hitl-insecure-nocfg", trace_id=trace_id,
                action="approve", token=GOOD_TOKEN,
            )
            assert res.status_code == 503, "insecure 不能把未配置令牌放行"
            assert spy.calls == []
            assert engine.session_store.get_hitl(trace_id) is not None
    finally:
        _cleanup(session_id, trace_id)

    # 已配置令牌 + insecure + 缺失令牌 → 仍然 403。
    _configure_token(monkeypatch, allow_insecure="1")
    session_id, trace_id = "web:hitl-insecure-missing", "trace-web-hitl-insecure-missing"
    _store_pending(session_id, trace_id)
    spy = _PopSpy(engine.session_store.pop_hitl)
    monkeypatch.setattr(engine.session_store, "pop_hitl", spy)
    try:
        with app_client(app) as client:
            res = _post(
                client, session_id="hitl-insecure-missing", trace_id=trace_id,
                action="approve", token=None,
            )
            assert res.status_code == 403, "insecure 不能绕过已配置的令牌闸"
            assert spy.calls == []
            assert engine.session_store.get_hitl(trace_id) is not None
    finally:
        _cleanup(session_id, trace_id)
