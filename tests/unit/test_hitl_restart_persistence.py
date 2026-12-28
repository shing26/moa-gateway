"""HITL 审批状态重启持久化（item 282 / WD-HITL-1 part A）。

覆盖：NEEDS_HUMAN 持久化与 TTL 对齐、重启后批准/拒绝、真失效仍 expired、
重复决策不重复生效、降级内存不跨重启、损坏/异常载荷、清理时机，以及
webhook 路由级「重启后批准 → hitl_approve」回归。
"""

from __future__ import annotations

import json

import pytest

from app.engine import Engine, HitlRequest, RedisHitlStorage, SessionStore
from app.fsm.state_machine import Event, State
from app.models.events import MoAEvent


def _evt(
    session_id: str,
    event: Event,
    trace_id: str = "t-1",
    context: dict | None = None,
) -> MoAEvent:
    return MoAEvent(
        trace_id=trace_id,
        event=event,
        session_id=session_id,
        text="",
        context=context or {},
    )


def _hitl(session_id: str, trace_id: str) -> HitlRequest:
    return HitlRequest(
        session_id=session_id,
        trace_id=trace_id,
        agent_output="agent output",
        intent="coding",
        agent_name="coder",
        channel="feishu",
        target="chat_1",
    )


class DurableStorage:
    """与 ``RedisHitlStorage`` 调用面一致的跨进程内存替身。"""

    using_memory = False
    ttl = 3600

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.expires: dict[str, int | None] = {}

    def key(self, hitl_id: str) -> str:
        return f"moa:hitl:{hitl_id}"

    def get(self, key: str) -> str | None:
        return self.data.get(key)

    def set(self, key: str, value: str, ttl: int | None = None) -> None:
        self.data[key] = value
        self.expires[key] = ttl

    def pop(self, key: str) -> str | None:
        self.expires.pop(key, None)
        return self.data.pop(key, None)

    def delete(self, key: str) -> None:
        self.data.pop(key, None)
        self.expires.pop(key, None)

    def clear(self) -> None:
        self.data.clear()
        self.expires.clear()


class _FailingReadStorage(DurableStorage):
    def get(self, key: str) -> str | None:
        if key.startswith(SessionStore.SESSION_KEY_PREFIX):
            raise ConnectionError("session state read boom")
        return super().get(key)


class _FailingWriteStorage(DurableStorage):
    def set(self, key: str, value: str, ttl: int | None = None) -> None:
        if key.startswith(SessionStore.SESSION_KEY_PREFIX):
            raise ConnectionError("session state write boom")
        super().set(key, value, ttl)


class _FakeRedisClient:
    """最小异步 Redis 替身，记录 ``set`` 的 ``ex`` 取值。"""

    def __init__(self, *, fail_ping: bool = False) -> None:
        self.data: dict[str, str] = {}
        self.expires: dict[str, int] = {}
        self.fail_ping = fail_ping

    async def ping(self) -> bool:
        if self.fail_ping:
            raise ConnectionError("redis down")
        return True

    async def aclose(self) -> None:
        return None

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.data[key] = value
        if ex is not None:
            self.expires[key] = ex

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def delete(self, key: str) -> None:
        self.data.pop(key, None)
        self.expires.pop(key, None)

    async def getdel(self, key: str) -> str | None:
        self.expires.pop(key, None)
        return self.data.pop(key, None)


async def _push_to_human(
    engine: Engine,
    session_id: str,
    trace_id: str,
    *,
    context: dict | None = None,
) -> None:
    """模拟生产顺序：先登记挂起请求，再推进到 NEEDS_HUMAN。"""
    engine.session_store.store_hitl(session_id, _hitl(session_id, trace_id))
    await engine.handle_event(
        _evt(session_id, Event.MESSAGE_RECEIVED, trace_id, context or {})
    )
    await engine.handle_event(_evt(session_id, Event.NEEDS_HUMAN, trace_id))


# ── 持久化与 TTL 对齐 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_needs_human_persists_context_with_ttl_aligned_to_hitl() -> None:
    fake = _FakeRedisClient()
    storage = RedisHitlStorage(client=fake)
    engine = Engine(session_store=SessionStore(storage=storage))

    await _push_to_human(engine, "s-ttl", "t-ttl", context={"source": "unit"})

    hitl_key = "moa:hitl:t-ttl"
    state_key = SessionStore.session_key("s-ttl")
    assert state_key == "moa:hitl_session:s-ttl"
    assert hitl_key in fake.data
    assert state_key in fake.data
    assert fake.expires[hitl_key] == RedisHitlStorage.DEFAULT_TTL == 3600
    assert fake.expires[state_key] == fake.expires[hitl_key]

    payload = json.loads(fake.data[state_key])
    assert payload["session_id"] == "s-ttl"
    assert payload["state"] == "SUSPENDED"
    assert payload["state_stack"] == ["SUSPENDED"]
    assert payload["metadata"]["hitl_pending"] is True
    assert payload["metadata"]["source"] == "unit"


@pytest.mark.asyncio
async def test_session_state_ttl_follows_configured_storage_ttl() -> None:
    fake = _FakeRedisClient()
    storage = RedisHitlStorage(client=fake, ttl=120)
    engine = Engine(session_store=SessionStore(storage=storage))

    await _push_to_human(engine, "s-ttl2", "t-ttl2")

    assert fake.expires["moa:hitl:t-ttl2"] == 120
    assert fake.expires[SessionStore.session_key("s-ttl2")] == 120


# ── 重启恢复：批准 / 拒绝 ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_restart_approve_restores_state_stack_metadata_and_retry_count() -> None:
    storage = DurableStorage()
    engine1 = Engine(session_store=SessionStore(storage=storage))
    engine1.session_store.store_hitl("s-approve", _hitl("s-approve", "t-approve"))
    await engine1.handle_event(
        _evt("s-approve", Event.MESSAGE_RECEIVED, "t-approve", {"custom": "keep"})
    )
    await engine1.handle_event(_evt("s-approve", Event.TASK_STARTED, "t-approve"))
    await engine1.handle_event(_evt("s-approve", Event.TASK_FAILED, "t-approve"))
    await engine1.handle_event(_evt("s-approve", Event.TASK_FAILED, "t-approve"))
    await engine1.handle_event(_evt("s-approve", Event.NEEDS_HUMAN, "t-approve"))
    assert engine1.peek("s-approve") is not None
    assert engine1.peek("s-approve").state is State.SUSPENDED
    assert SessionStore.session_key("s-approve") in storage.data

    # 模拟进程重启：全新 Engine + 全新 SessionStore，共享同一持久存储。
    engine2 = Engine(session_store=SessionStore(storage=storage))
    assert engine2.peek("s-approve") is None

    ctx, expired = await engine2.decide_hitl(
        session_id="s-approve", trace_id="t-approve", approve=True
    )

    assert expired is False
    assert ctx is not None
    assert ctx.state is State.EXECUTING
    assert ctx.retry_count == 2
    assert ctx.metadata["custom"] == "keep"
    assert ctx.metadata["hitl_pending"] is False
    assert ctx.metadata["state_stack"] == []
    assert SessionStore.session_key("s-approve") not in storage.data


@pytest.mark.asyncio
async def test_restart_reject_restores_state_and_metadata() -> None:
    storage = DurableStorage()
    engine1 = Engine(session_store=SessionStore(storage=storage))
    await _push_to_human(
        engine1, "s-reject", "t-reject", context={"custom": "keep"}
    )

    engine2 = Engine(session_store=SessionStore(storage=storage))
    ctx, expired = await engine2.decide_hitl(
        session_id="s-reject", trace_id="t-reject", approve=False
    )

    assert expired is False
    assert ctx is not None
    assert ctx.state is State.REJECTED
    assert ctx.metadata["custom"] == "keep"
    assert ctx.metadata["hitl_pending"] is False
    assert ctx.metadata["state_stack"] == []
    assert SessionStore.session_key("s-reject") not in storage.data


@pytest.mark.asyncio
async def test_persisted_state_is_scoped_per_session() -> None:
    storage = DurableStorage()
    engine1 = Engine(session_store=SessionStore(storage=storage))
    await _push_to_human(engine1, "s-a", "t-a", context={"who": "a"})
    await _push_to_human(engine1, "s-b", "t-b", context={"who": "b"})

    engine_a = Engine(session_store=SessionStore(storage=storage))
    ctx_a, expired_a = await engine_a.decide_hitl(
        session_id="s-a", trace_id="t-a", approve=True
    )
    assert expired_a is False and ctx_a is not None
    assert ctx_a.state is State.EXECUTING
    assert ctx_a.metadata["who"] == "a"

    engine_b = Engine(session_store=SessionStore(storage=storage))
    ctx_b, expired_b = await engine_b.decide_hitl(
        session_id="s-b", trace_id="t-b", approve=True
    )
    assert expired_b is False and ctx_b is not None
    assert ctx_b.state is State.EXECUTING
    assert ctx_b.metadata["who"] == "b"


# ── 真失效与重复决策 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_truly_missing_session_state_still_expires() -> None:
    storage = DurableStorage()
    engine = Engine(session_store=SessionStore(storage=storage))

    ctx, expired = await engine.decide_hitl(
        session_id="ghost", trace_id="t-ghost", approve=True
    )

    assert expired is True
    assert ctx is None


@pytest.mark.asyncio
async def test_ttl_expired_session_state_still_expires() -> None:
    fake = _FakeRedisClient()
    engine1 = Engine(session_store=SessionStore(storage=RedisHitlStorage(client=fake)))
    await _push_to_human(engine1, "s-exp", "t-exp")

    # 模拟会话状态键 TTL 到期被 Redis 淘汰，而挂起 HITL 记录还在。
    fake.data.pop(SessionStore.session_key("s-exp"), None)
    fake.expires.pop(SessionStore.session_key("s-exp"), None)
    assert "moa:hitl:t-exp" in fake.data

    engine2 = Engine(
        session_store=SessionStore(storage=RedisHitlStorage(client=fake))
    )
    ctx, expired = await engine2.decide_hitl(
        session_id="s-exp", trace_id="t-exp", approve=True
    )

    assert expired is True
    assert ctx is None


@pytest.mark.asyncio
async def test_repeat_decision_does_not_double_apply() -> None:
    storage = DurableStorage()
    engine1 = Engine(session_store=SessionStore(storage=storage))
    await _push_to_human(engine1, "s-repeat", "t-repeat")

    engine2 = Engine(session_store=SessionStore(storage=storage))
    ctx, expired = await engine2.decide_hitl(
        session_id="s-repeat", trace_id="t-repeat", approve=True
    )
    assert expired is False
    assert ctx is not None and ctx.state is State.EXECUTING

    # 同一进程第二次决策：不得再次生效。
    ctx2, expired2 = await engine2.decide_hitl(
        session_id="s-repeat", trace_id="t-repeat", approve=False
    )
    assert expired2 is True
    assert ctx2 is None
    assert engine2.peek("s-repeat").state is State.EXECUTING

    # 再模拟一次重启：持久化快照已被清理，不能重放。
    engine3 = Engine(session_store=SessionStore(storage=storage))
    ctx3, expired3 = await engine3.decide_hitl(
        session_id="s-repeat", trace_id="t-repeat", approve=False
    )
    assert expired3 is True
    assert ctx3 is None


# ── 降级内存不跨重启 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_degraded_redis_fallback_does_not_survive_restart() -> None:
    degraded = RedisHitlStorage(
        client=_FakeRedisClient(fail_ping=True), enable_fallback=True
    )
    engine1 = Engine(session_store=SessionStore(storage=degraded))
    await _push_to_human(engine1, "s-degraded", "t-degraded")

    assert degraded.using_memory is True
    assert degraded.get(SessionStore.session_key("s-degraded")) is None

    # 模拟重启（全新存储实例，Redis 仍不可用）：不能恢复出会话状态。
    engine2 = Engine(
        session_store=SessionStore(
            storage=RedisHitlStorage(
                client=_FakeRedisClient(fail_ping=True), enable_fallback=True
            )
        )
    )
    ctx, expired = await engine2.decide_hitl(
        session_id="s-degraded", trace_id="t-degraded", approve=True
    )

    assert expired is True
    assert ctx is None


@pytest.mark.asyncio
async def test_in_memory_session_store_does_not_survive_restart() -> None:
    engine1 = Engine()
    await _push_to_human(engine1, "s-mem", "t-mem")

    engine2 = Engine()
    ctx, expired = await engine2.decide_hitl(
        session_id="s-mem", trace_id="t-mem", approve=True
    )

    assert expired is True
    assert ctx is None


# ── 损坏 / 异常载荷 ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw",
    [
        "{not json",
        "[]",
        json.dumps({"session_id": "s-corrupt", "state": "NOPE"}),
        json.dumps({"session_id": "s-corrupt", "state": "INIT", "hitl_pending": True}),
        json.dumps({"session_id": "s-corrupt", "state": "SUSPENDED", "hitl_pending": False}),
        json.dumps({"session_id": "other", "state": "SUSPENDED", "hitl_pending": True}),
        json.dumps(
            {
                "session_id": "s-corrupt",
                "state": "SUSPENDED",
                "hitl_pending": True,
                "state_stack": "not-a-list",
            }
        ),
        json.dumps(
            {
                "session_id": "s-corrupt",
                "state": "SUSPENDED",
                "hitl_pending": True,
                "metadata": [],
            }
        ),
        json.dumps(
            {
                "session_id": "s-corrupt",
                "state": "SUSPENDED",
                "hitl_pending": True,
                "retry_count": -1,
            }
        ),
    ],
)
@pytest.mark.asyncio
async def test_corrupt_session_state_logs_warning_and_expires(
    raw: str, caplog
) -> None:
    storage = DurableStorage()
    storage.data[SessionStore.session_key("s-corrupt")] = raw
    engine = Engine(session_store=SessionStore(storage=storage))

    with caplog.at_level("WARNING", logger="moa.engine"):
        ctx, expired = await engine.decide_hitl(
            session_id="s-corrupt", trace_id="t-corrupt", approve=True
        )

    assert expired is True
    assert ctx is None
    assert "fsm session state corrupt" in caplog.text


@pytest.mark.asyncio
async def test_session_state_read_error_logs_warning_and_expires(caplog) -> None:
    storage = _FailingReadStorage()
    engine1 = Engine(session_store=SessionStore(storage=storage))
    await _push_to_human(engine1, "s-readerr", "t-readerr")

    engine2 = Engine(session_store=SessionStore(storage=storage))
    with caplog.at_level("WARNING", logger="moa.engine"):
        ctx, expired = await engine2.decide_hitl(
            session_id="s-readerr", trace_id="t-readerr", approve=True
        )

    assert expired is True
    assert ctx is None
    assert "fsm session state read failed" in caplog.text


@pytest.mark.asyncio
async def test_session_state_write_error_does_not_crash(caplog) -> None:
    storage = _FailingWriteStorage()
    engine1 = Engine(session_store=SessionStore(storage=storage))

    with caplog.at_level("WARNING", logger="moa.engine"):
        await _push_to_human(engine1, "s-writeerr", "t-writeerr")
    assert "fsm session state persist failed" in caplog.text

    # 单进程内审批仍可基于内存状态完成。
    ctx, expired = await engine1.decide_hitl(
        session_id="s-writeerr", trace_id="t-writeerr", approve=True
    )
    assert expired is False
    assert ctx is not None and ctx.state is State.EXECUTING

    # 重启后没有持久化快照 → 失效。
    engine2 = Engine(session_store=SessionStore(storage=storage))
    ctx2, expired2 = await engine2.decide_hitl(
        session_id="s-writeerr", trace_id="t-writeerr", approve=True
    )
    assert expired2 is True
    assert ctx2 is None


# ── 清理时机与旧记录兼容 ───────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("event", [Event.RESET, Event.CANCEL])
async def test_reset_and_cancel_clean_up_persisted_state(event: Event) -> None:
    storage = DurableStorage()
    engine = Engine(session_store=SessionStore(storage=storage))
    await _push_to_human(engine, "s-reset", "t-reset")
    assert SessionStore.session_key("s-reset") in storage.data

    await engine.handle_event(_evt("s-reset", event, "t-reset"))
    assert SessionStore.session_key("s-reset") not in storage.data

    engine2 = Engine(session_store=SessionStore(storage=storage))
    ctx, expired = await engine2.decide_hitl(
        session_id="s-reset", trace_id="t-reset", approve=True
    )
    assert expired is True
    assert ctx is None


@pytest.mark.asyncio
async def test_reset_session_cleans_up_persisted_state() -> None:
    storage = DurableStorage()
    engine = Engine(session_store=SessionStore(storage=storage))
    await _push_to_human(engine, "s-reset-api", "t-reset-api")
    assert SessionStore.session_key("s-reset-api") in storage.data

    engine.reset_session("s-reset-api")
    assert SessionStore.session_key("s-reset-api") not in storage.data

    engine2 = Engine(session_store=SessionStore(storage=storage))
    ctx, expired = await engine2.decide_hitl(
        session_id="s-reset-api", trace_id="t-reset-api", approve=True
    )
    assert expired is True
    assert ctx is None


def test_legacy_hitl_request_without_new_fields_still_deserializes() -> None:
    storage = DurableStorage()
    storage.data["moa:hitl:t-legacy"] = json.dumps(
        {
            "session_id": "s-legacy",
            "trace_id": "t-legacy",
            "agent_output": "out",
            "intent": "coding",
            "agent_name": "coder",
            "channel": "feishu",
            "target": "chat_1",
            "created_at": 123.0,
        }
    )

    got = SessionStore(storage=storage).get_hitl("t-legacy")

    assert got is not None
    assert got.session_id == "s-legacy"
    assert got.hitl_kind == "review"
    assert got.applicant == ""
    assert got.reason == ""
    assert got.delivery_payload == {}


# ── 路由级回归：重启后批准 → hitl_approve（而非 hitl_expired）────────


class _JsonRequest:
    method = "POST"
    url = "http://test/webhook/callback"

    def __init__(self, body: dict) -> None:
        self._body = body

    async def json(self) -> dict:
        return self._body


@pytest.mark.asyncio
async def test_webhook_post_restart_approve_logs_hitl_approve(monkeypatch) -> None:
    import app.routes.webhook as webhook_route

    storage = DurableStorage()
    before = Engine(session_store=SessionStore(storage=storage))
    await _push_to_human(before, "route-sess", "route-trace")

    # 模拟重启：路由绑定到全新 Engine，但共享同一持久存储。
    after = Engine(session_store=SessionStore(storage=storage))
    monkeypatch.setattr(webhook_route, "engine", after)
    calls: list[tuple[tuple, dict]] = []

    async def fake_log(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(webhook_route, "log_request", fake_log)

    body = {
        "action": {
            "value": {
                "session_id": "route-sess",
                "trace_id": "route-trace",
                "action": "approve",
            }
        }
    }
    resp = await webhook_route.webhook_callback(_JsonRequest(body))

    assert resp.status_code == 200
    data = json.loads(resp.body)
    assert data["status"] == "approved"
    assert data["state"] == "EXECUTING"
    assert calls and calls[0][1]["guard_action"] == "hitl_approve"
    assert all(call[1].get("guard_action") != "hitl_expired" for call in calls)
    assert after.session_store.get_hitl("route-trace") is None
    assert SessionStore.session_key("route-sess") not in storage.data


@pytest.mark.asyncio
async def test_webhook_truly_expired_post_restart_still_logs_hitl_expired(
    monkeypatch,
) -> None:
    import app.routes.webhook as webhook_route

    storage = DurableStorage()
    after = Engine(session_store=SessionStore(storage=storage))
    after.session_store.store_hitl("gone-sess", _hitl("gone-sess", "gone-trace"))
    monkeypatch.setattr(webhook_route, "engine", after)
    calls: list[tuple[tuple, dict]] = []

    async def fake_log(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(webhook_route, "log_request", fake_log)

    body = {
        "action": {
            "value": {
                "session_id": "gone-sess",
                "trace_id": "gone-trace",
                "action": "approve",
            }
        }
    }
    resp = await webhook_route.webhook_callback(_JsonRequest(body))

    assert resp.status_code == 200
    assert json.loads(resp.body)["status"] == "expired"
    assert calls and calls[0][1]["guard_action"] == "hitl_expired"
    assert after.session_store.get_hitl("gone-trace") is None
