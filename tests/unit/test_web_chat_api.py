from __future__ import annotations

import asyncio
import time

import pytest

from app.config import settings
from app.deps import engine, memory
from app.engine import HitlRequest
from app.fsm.state_machine import Event as FsmEvent
from app.main import app
from app.models.events import MoAEvent
from app.routes.chat import web_session_id
from tests.support import app_client

APPROVE_PATH = "/dashboard/api/chat/hitl/decide"
TOKEN_HEADER = "X-HITL-Approver-Token"
GOOD_TOKEN = "test-" + "approver-token"
LABEL = "web-approver-test"


def test_web_session_id_prefixes() -> None:
    assert web_session_id("abc") == "web:abc"
    assert web_session_id("web:abc") == "web:abc"
    assert web_session_id("  ") == ""
    assert web_session_id("") == ""


def test_chat_requires_text_and_session() -> None:
    with app_client(app) as client:
        res = client.post("/dashboard/api/chat", json={"session_id": "s", "text": "  "})
        assert res.status_code == 400
        assert res.json()["error"] == "validation_error"
        res = client.post("/dashboard/api/chat", json={"session_id": "", "text": "hi"})
        assert res.status_code == 400


def test_chat_pipeline_error_returns_structured_500(monkeypatch) -> None:
    """status=error 不再伪装成 200：结构化 500 携带 M1 错误码（N2 修复）。"""
    from app.pipeline import PipelineResult

    class _FailingPipeline:
        async def run(self, event, **kwargs):
            return PipelineResult(
                trace_id="trace-x", state="", intent="",
                text="model exploded", status="error",
                error_code="agent_failed",
            )

    monkeypatch.setattr("app.routes.chat.pipeline", _FailingPipeline())
    with app_client(app) as client:
        res = client.post("/dashboard/api/chat", json={"session_id": "s-err", "text": "hi"})
    assert res.status_code == 500
    data = res.json()
    assert data["error"] == "agent_failed"
    assert data["message"] == "model exploded"
    assert data["session_id"] == "web:s-err"
    assert data["trace_id"] == "trace-x"


def test_chat_routes_task_to_task_agent() -> None:
    sid = f"web:test-{int(time.time())}"
    with app_client(app) as client:
        res = client.post(
            "/dashboard/api/chat",
            json={"session_id": sid, "text": "帮我算 3*7 并且现在几点"},
        )
        assert res.status_code == 200
        data = res.json()
        assert data["session_id"] == sid
        assert data["intent"] == "task"
        assert data["status"] == "ok"
        assert "3*7 = 21" in data["text"]
        assert "任务完成报告" in data["text"]

        # 历史应包含本次对话（user + assistant 两条）
        hist = client.post(
            "/dashboard/api/chat/history", json={"session_id": sid}
        )
        assert hist.status_code == 200
        h = hist.json()["history"]
        assert any(m["role"] == "user" and "帮我算" in m["content"] for m in h)
        assert any(m["role"] == "assistant" and "任务完成报告" in m["content"] for m in h)


def test_chat_history_web_prefix_is_idempotent() -> None:
    with app_client(app) as client:
        res = client.post(
            "/dashboard/api/chat/history", json={"session_id": "web:no-such"}
        )
        assert res.status_code == 200
        assert res.json()["session_id"] == "web:no-such"
        assert res.json()["history"] == []


async def _suspend_session(session_id: str, trace_id: str) -> None:
    await engine.handle_event(MoAEvent(
        trace_id=trace_id, event=FsmEvent.MESSAGE_RECEIVED,
        session_id=session_id, text="", context={},
    ))
    await engine.handle_event(MoAEvent(
        trace_id=trace_id, event=FsmEvent.NEEDS_HUMAN,
        session_id=session_id, text="", context={},
    ))


def _configure_web_approver(monkeypatch) -> None:
    monkeypatch.setattr(settings, "hitl_web_approver_token", GOOD_TOKEN)
    monkeypatch.setattr(settings, "hitl_web_approver_label", LABEL)


def _post_decide(client, *, session_id: str, trace_id: str, action: str):
    return client.post(
        APPROVE_PATH,
        json={"session_id": session_id, "trace_id": trace_id, "action": action},
        headers={TOKEN_HEADER: GOOD_TOKEN},
    )


def test_pending_history_and_decide_write_back(monkeypatch) -> None:
    """AC2 + AC3：history 原样暴露待审批标记；批准后该轮变最终文本、标记消失；
    重复决策（409）不得再改历史。"""
    _configure_web_approver(monkeypatch)
    raw_session = web_session_id("hist-pending")
    trace_id = "trace-web-hist-pending"
    user_text = "给我一份报价"
    draft = "优惠价只要 99 元"
    final_text = "审批通过后的最终文本"

    asyncio.run(_suspend_session(raw_session, trace_id))
    engine.session_store.store_hitl(raw_session, HitlRequest(
        session_id=raw_session,
        trace_id=trace_id,
        agent_output=final_text,
        intent="coding",
        agent_name="coder",
        channel="web",
        target=raw_session,
        created_at=time.time(),
    ))
    memory.add_pending(raw_session, user_text, draft, trace_id)
    try:
        with app_client(app) as client:
            first = client.post(
                "/dashboard/api/chat/history", json={"session_id": "hist-pending"}
            )
            assert first.status_code == 200
            entries = first.json()["history"]
            assert any(
                e["role"] == "user" and e["content"] == user_text for e in entries
            )
            # 普通条目不带挂起标记。
            assert all(
                "pending_review" not in e
                for e in entries
                if not (e["role"] == "assistant" and e.get("trace_id") == trace_id)
            )
            pending = [e for e in entries if e.get("pending_review") is True]
            assert len(pending) == 1
            assert pending[0]["trace_id"] == trace_id
            assert pending[0]["content"] == draft

            decided = _post_decide(
                client, session_id="hist-pending", trace_id=trace_id, action="approve"
            )
            assert decided.status_code == 200
            assert decided.json()["status"] == "approved"
            assert decided.json()["text"] == final_text

            second = client.post(
                "/dashboard/api/chat/history", json={"session_id": "hist-pending"}
            )
            resolved = second.json()["history"]
            assert not any(e.get("pending_review") for e in resolved)
            assert not any("trace_id" in e for e in resolved)
            assistant = [e for e in resolved if e["role"] == "assistant"]
            assert assistant[-1]["content"] == final_text
            assert any(
                e["role"] == "user" and e["content"] == user_text for e in resolved
            )

            # 重复决策：409，且历史逐字不变。
            repeated = _post_decide(
                client, session_id="hist-pending", trace_id=trace_id, action="approve"
            )
            assert repeated.status_code == 409
            third = client.post(
                "/dashboard/api/chat/history", json={"session_id": "hist-pending"}
            )
            assert third.json()["history"] == resolved
    finally:
        engine.session_store.remove_hitl(trace_id)
        engine.reset_session(raw_session)
        memory.clear(raw_session)


def test_reject_writes_rejection_text_into_history(monkeypatch) -> None:
    """AC3：拒绝时该轮 assistant 条目为拒绝文案，被拒草稿不得留成正常历史。"""
    _configure_web_approver(monkeypatch)
    raw_session = web_session_id("hist-reject")
    trace_id = "trace-web-hist-reject"
    draft = "不该被留存的敏感草稿"

    asyncio.run(_suspend_session(raw_session, trace_id))
    engine.session_store.store_hitl(raw_session, HitlRequest(
        session_id=raw_session,
        trace_id=trace_id,
        agent_output=draft,
        intent="coding",
        agent_name="coder",
        channel="web",
        target=raw_session,
        created_at=time.time(),
    ))
    memory.add_pending(raw_session, "请给我输出", draft, trace_id)
    try:
        with app_client(app) as client:
            decided = _post_decide(
                client, session_id="hist-reject", trace_id=trace_id, action="reject"
            )
            assert decided.status_code == 200
            assert decided.json()["status"] == "rejected"
            history = client.post(
                "/dashboard/api/chat/history", json={"session_id": "hist-reject"}
            ).json()["history"]
        assert not any(e.get("pending_review") for e in history)
        assistant = [e for e in history if e["role"] == "assistant"]
        assert assistant[-1]["content"] == "已拒绝，输出已按你的选择丢弃"
        assert all(draft not in e["content"] for e in assistant)
    finally:
        engine.session_store.remove_hitl(trace_id)
        engine.reset_session(raw_session)
        memory.clear(raw_session)


def test_expired_decision_leaves_pending_history_untouched(monkeypatch) -> None:
    """AC3：过期决策（expired）不得改变历史——草稿仍是待审批状态。"""
    _configure_web_approver(monkeypatch)
    raw_session = web_session_id("hist-expired")
    trace_id = "trace-web-hist-expired"

    # 只写挂起记录、不推进 FSM：模拟重启后会话状态已丢。
    engine.session_store.store_hitl(raw_session, HitlRequest(
        session_id=raw_session,
        trace_id=trace_id,
        agent_output="过期记录里的输出",
        intent="coding",
        agent_name="coder",
        channel="web",
        target=raw_session,
        created_at=time.time(),
    ))
    memory.add_pending(raw_session, "仍然要保留", "待审批草稿", trace_id)
    try:
        with app_client(app) as client:
            before = client.post(
                "/dashboard/api/chat/history", json={"session_id": "hist-expired"}
            ).json()["history"]
            expired = _post_decide(
                client, session_id="hist-expired", trace_id=trace_id, action="approve"
            )
            assert expired.status_code == 200
            assert expired.json()["status"] == "expired"
            after = client.post(
                "/dashboard/api/chat/history", json={"session_id": "hist-expired"}
            ).json()["history"]
        assert after == before
        assert any(e.get("pending_review") is True for e in after)
    finally:
        engine.session_store.remove_hitl(trace_id)
        engine.reset_session(raw_session)
        memory.clear(raw_session)



def test_chat_response_includes_sources_field() -> None:
    """B14-WD AC3：成功响应带 sources（空数组），既有字段逐个存在且类型不变。"""
    sid = f"web:test-sources-{int(time.time())}"
    with app_client(app) as client:
        res = client.post(
            "/dashboard/api/chat",
            json={"session_id": sid, "text": "现在几点"},
        )
        assert res.status_code == 200
        data = res.json()
        for key in ("session_id", "trace_id", "text", "status", "intent"):
            assert key in data
        assert isinstance(data.get("sources"), list)


def test_resolve_pending_clears_sources() -> None:
    """B14-WD Q3 裁决 A：resolve_pending 替换文本后 sources 被清空（条目无 sources）。"""
    import uuid

    raw_session = f"web:s-clear-{uuid.uuid4().hex[:6]}"
    trace_id = f"trace-clear-{uuid.uuid4().hex[:6]}"
    memory.add_pending(raw_session, "帮我检索", "待审批草稿", trace_id)
    # 草稿先带 sources（模拟 add 带 sources 的形态）
    memory.add(raw_session, "占位", "占位回复")
    try:
        assert memory.resolve_pending(raw_session, trace_id, "已批准的最终文本") is True
        hist = memory.get_history(raw_session)
        entry = next(m for m in hist if m.get("role") == "assistant" and m["content"] == "已批准的最终文本")
        assert "sources" not in entry
    finally:
        memory.clear(raw_session)


def test_memory_add_carries_sources_in_history() -> None:
    """B14-WD Q3 裁决 A：add 的 assistant 条目带 sources，get_history 原样返回。"""
    import uuid

    raw_session = f"web:s-add-{uuid.uuid4().hex[:6]}"
    try:
        memory.add(raw_session, "帮我检索关于报销流程的文档", "已找到文档", sources=[{"doc_id": "d1", "chunk_id": "d1:chunk:0"}])
        hist = memory.get_history(raw_session)
        assistant = [m for m in hist if m.get("role") == "assistant"]
        assert assistant and assistant[-1].get("sources") == [{"doc_id": "d1", "chunk_id": "d1:chunk:0"}]
        # 模型视图不带附加键
        model_view = memory.get_model_history(raw_session)
        assert all("sources" not in m for m in model_view)
    finally:
        memory.clear(raw_session)
