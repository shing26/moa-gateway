from __future__ import annotations
import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from typing import Any

from redis.asyncio import Redis

from app.fsm.state_machine import (
    Event,
    InvalidStateTransitionException,
    State,
    StateContext,
    next_state,
)
from app.memory import _SHARED_BRIDGE
from app.models.events import MoAEvent
from app.outbound.adapter import ResponseAdapter, OutboundResponse

logger = logging.getLogger("moa.engine")


@dataclass
class HitlRequest:
    session_id: str
    trace_id: str
    agent_output: str
    intent: str
    agent_name: str
    channel: str
    target: str
    created_at: float = 0.0
    # 审批来源：guard 策略判定（"review"）／评估器判定（"eval_review"）／
    # 自动处理失败后的升级（"failure_escalation"）。默认值让 Redis 里既有的
    # 挂起记录仍能反序列化（缺字段走默认），回调侧审计据此区分来源。
    hitl_kind: str = "review"
    # 审批单据的两个基本字段：**谁申请的**、**为什么**（2026-09-23 补）。
    # 申请人是触发该请求的用户（飞书侧为 sender 的 open_id）；事由是命中原因
    # （策略判定的 reason，或失败升级的原因）。
    # **刻意不加"资源/权限/期限"**：那三样是"操作审批"（IT 权限、生产变更）的字段，
    # 本项目治理的对象是**模型输出**而非操作动作，加了会把定位推向操作审批、与
    # `delivery/定位与减法清单.md` 的边界冲突。定位若变，这三个字段应连同单据模型一起重设。
    applicant: str = ""
    reason: str = ""
    # 交付链路的审批载荷（A1 推送审批）。聊天 HITL 留空；旧记录缺该字段时
    # 走默认空字典，反序列化保持兼容。
    delivery_payload: dict[str, Any] = field(default_factory=dict)


# GET+DEL 放在一个 Lua 脚本里做，保证原子（脚本执行期间不会被其它命令插入）。
# 首选原语是服务端的 GETDEL（Redis 6.2+）；老服务端退到这条。
_POP_LUA = """
local key = KEYS[1]
local value = redis.call('GET', key)
if value then
    redis.call('DEL', key)
end
return value
"""


class RedisHitlStorage:
    KEY_PREFIX = "moa:hitl"
    DEFAULT_TTL = 3600

    def __init__(
        self,
        url: str = "redis://localhost:6379/0",
        ttl: int = DEFAULT_TTL,
        enable_fallback: bool = True,
        timeout: float = 1.0,
        client: Any | None = None,
        retry_after: float = 30.0,
    ) -> None:
        self.url = url
        self.ttl = ttl
        self._enable_fallback = enable_fallback
        self._timeout = timeout
        self._client = client
        self._injected = client is not None
        self._connected = False
        self._bridge = _SHARED_BRIDGE
        self._using_memory = False
        self._memory: dict[str, str] = {}
        self._written: set[str] = set()
        self._retry_after = retry_after
        self._last_attempt = 0.0

    @staticmethod
    def key(trace_id: str) -> str:
        return f"{RedisHitlStorage.KEY_PREFIX}:{trace_id}"

    @property
    def using_memory(self) -> bool:
        """是否已降级为进程内存实现。

        合并通道的启动自检用它回答"待批记录到底能不能被另一个进程认领"——降级之后
        就认领不到，而这件事本来只体现在一条 ``logger.critical`` 里。判定发生在
        **第一次操作时**，所以调用方要先真的读一次再问。
        """
        return self._using_memory

    def _resolve(self) -> Any:
        if not self._using_memory and self._connected:
            return self._client
        if self._using_memory and time.monotonic() - self._last_attempt < self._retry_after:
            return None
        self._last_attempt = time.monotonic()
        try:
            client = self._bridge.call(self._connect_coro())
        except Exception as exc:  # noqa: BLE001 - redis 连接解析：任意连接异常都退内存存储，HITL 不能因 Redis 故障不可用
            self._fallback(exc)
            return None
        if client is None:
            self._fallback()
            return None
        self._client = client
        self._connected = True
        self._using_memory = False
        return self._client

    async def _connect_coro(self) -> Any:
        client = self._client
        if client is None:
            client = Redis.from_url(
                self.url,
                socket_timeout=self._timeout,
                decode_responses=True,
                protocol=2,
            )
        try:
            await client.ping()
        except Exception:  # noqa: BLE001 - redis ping：任何连接异常都视为不可用并返回 None
            if self._client is None:
                await client.aclose()
            return None
        logger.info("redis hitl storage connected: %s", self.url)
        return client

    def _fallback(self, exc: Exception | None = None) -> None:
        if not self._enable_fallback:
            raise ConnectionError("redis unavailable and fallback disabled") from exc
        if self._client is not None and not self._using_memory and not self._injected:
            try:
                self._bridge.call(self._client.aclose())
            except Exception:  # noqa: BLE001 - 关闭失效连接：任意异常都忽略，清理失败不应掩盖原故障
                pass  # nosec B110
            self._client = None
        self._connected = False
        self._using_memory = True
        self._last_attempt = time.monotonic()
        logger.critical("redis hitl storage fallback to in-memory")

    def get(self, key: str) -> str | None:
        client = self._resolve()
        if client is None:
            return self._memory.get(key)
        try:
            return self._bridge.call(client.get(key))
        except Exception as exc:  # noqa: BLE001 - redis get：任意后端异常降级到内存副本
            self._fallback(exc)
            return self._memory.get(key)

    def set(self, key: str, value: str, ttl: int | None = None) -> None:
        client = self._resolve()
        if client is None:
            self._memory[key] = value
            self._written.add(key)
            return
        try:
            self._bridge.call(client.set(key, value, ex=ttl if ttl is not None else self.ttl))
            self._written.add(key)
        except Exception as exc:  # noqa: BLE001 - redis set：任意后端异常降级写内存
            self._fallback(exc)
            self._memory[key] = value
            self._written.add(key)

    def delete(self, key: str) -> None:
        client = self._resolve()
        if client is None:
            self._memory.pop(key, None)
            self._written.discard(key)
            return
        try:
            self._bridge.call(client.delete(key))
            self._written.discard(key)
        except Exception as exc:  # noqa: BLE001 - redis delete：任意后端异常降级删内存
            self._fallback(exc)
            self._memory.pop(key, None)
            self._written.discard(key)

    def pop(self, key: str) -> str | None:
        """原子取走并删除，返回旧值（不存在则 None）。

        用于"同一审批只允许一次决策"：并发的第二次点击必须拿到 None，否则会
        **重复送达 + 两条审计**（此前是"读 → 判断 → 删"三段，窗口里两个请求都能过）。
        优先 `GETDEL`（Redis 6.2+ 原语，一次往返）；老服务端退到 Lua（GET+DEL 同脚本，
        同样原子）；两者都不可用（无 Redis）走内存 pop —— 内存路径在事件循环内天然原子。
        """
        client = self._resolve()
        if client is None:
            self._written.discard(key)
            return self._memory.pop(key, None)
        try:
            value = self._bridge.call(client.getdel(key))
        except Exception:  # noqa: BLE001 - GETDEL 首次尝试：老版本 Redis 不支持等任意异常都退到 Lua
            try:
                value = self._bridge.call(client.eval(_POP_LUA, 1, key))
            except Exception as exc:  # noqa: BLE001 - Lua 回退：任意异常再退内存 pop，审批认领必须始终可用
                self._fallback(exc)
                self._written.discard(key)
                return self._memory.pop(key, None)
        self._written.discard(key)
        if isinstance(value, bytes):
            return value.decode("utf-8", "replace")
        return value if isinstance(value, str) else None

    def clear(self) -> None:
        for key in list(self._written):
            self.delete(key)
        self._written.clear()
        self._memory.clear()


class SessionStore:
    """Manages HITL requests pending human approval."""

    # 持久化 FSM 会话状态的键前缀：与挂起 HITL 记录的 ``moa:hitl:<hitl_id>``
    # 分开命名空间，避免与 trace_id 相撞。值是该会话的 StateContext JSON 快照。
    SESSION_KEY_PREFIX = "moa:hitl_session"

    def __init__(self, storage: Any = None) -> None:
        self._pending_hitl: dict[str, HitlRequest] = {}
        self._storage = None
        if storage is not None:
            try:
                self._storage = storage() if callable(storage) else storage
            except Exception as exc:  # noqa: BLE001 - 存储工厂：注入的存储构造任意失败退内存，引擎必须可构建
                logger.warning("hitl storage unavailable, using in-memory: %s", exc)
                self._storage = None

    @property
    def using_memory(self) -> bool:
        """HITL 存储是否降级为**进程内存**（跨进程不可见）。

        ``_storage is None`` 是构造期就确定的内存实现；``RedisHitlStorage`` 则在
        **第一次操作时**才判定是否 fallback（见其 ``using_memory`` 注释）。合并
        通道据此决定能不能把 ``get_hitl()`` 的 ``None`` 当成"登记真的过期"——
        降级期间的 ``None`` 只是内存副本里没有，不等于跨进程权威存储里没有。
        """
        if self._storage is None:
            return True
        return bool(getattr(self._storage, "using_memory", False))

    @classmethod
    def session_key(cls, session_id: str) -> str:
        return f"{cls.SESSION_KEY_PREFIX}:{session_id}"

    def _has_durable_storage(self) -> bool:
        """是否存在跨进程权威的底层存储（无存储或已降级为进程内存时为假）。"""
        return self._storage is not None and not self.using_memory

    def store_session_state(self, session_id: str, context: StateContext) -> None:
        """Persist an FSM context snapshot while a HITL request is pending.

        **TTL 对齐**：不单独定义更短的 TTL，而是复用底层存储的默认有效期
        （``RedisHitlStorage.DEFAULT_TTL == 3600`` 秒，构造参数 ``ttl`` 可覆盖），
        与 ``store_hitl`` 写入的挂起记录一致，保证会话状态不会先于审批记录过期。

        没有持久存储、或 Redis 已降级为进程内存时跳过：进程内存中的副本不能
        跨重启存活，写进去只会伪装成"已持久化"。任何序列化/写入错误只告警，
        不阻断当前请求（审批仍可在本进程内存内完成）。
        """
        if not self._has_durable_storage():
            return
        try:
            payload = _encode_session_state(context)
        except (TypeError, ValueError, RecursionError) as exc:
            logger.warning(
                "fsm session state not persisted (unserializable) session_id=%s: %s",
                session_id, exc,
            )
            return
        key = self.session_key(session_id)
        ttl = getattr(self._storage, "ttl", None)
        try:
            self._storage.set(key, payload, ttl=ttl)
        except Exception as exc:  # noqa: BLE001 - 持久化是旁路：写入失败只告警，不能拖垮请求
            logger.warning(
                "fsm session state persist failed session_id=%s: %s", session_id, exc
            )
            return
        if self.using_memory:
            # 本次写入期间 Redis 失败并降级：数据只落在进程内存里，不能当作跨重启持久化。
            try:
                self._storage.delete(key)
            except Exception as exc:  # noqa: BLE001 - 清理内存副本失败只告警
                logger.warning(
                    "fsm session state fallback cleanup failed session_id=%s: %s",
                    session_id, exc,
                )
            return
        logger.info(
            "fsm session state persisted session_id=%s state=%s ttl=%s",
            session_id, context.state.value, ttl,
        )

    def get_session_state(self, session_id: str) -> StateContext | None:
        """Load a persisted FSM context; missing/corrupt/unavailable → ``None``."""
        if not self._has_durable_storage():
            return None
        key = self.session_key(session_id)
        try:
            raw = self._storage.get(key)
        except Exception as exc:  # noqa: BLE001 - 读失败按不可用处理，decide_hitl 会判失效
            logger.warning(
                "fsm session state read failed session_id=%s: %s", session_id, exc
            )
            return None
        if raw is None:
            return None
        if self.using_memory:
            # 读取期间发生降级：拿到的只可能是进程内存副本，不是跨进程权威数据。
            return None
        try:
            return _decode_session_state(session_id, raw)
        except (TypeError, ValueError, RecursionError) as exc:
            logger.warning(
                "fsm session state corrupt session_id=%s: %s", session_id, exc
            )
            return None

    def remove_session_state(self, session_id: str) -> None:
        """Best-effort cleanup so a stale FSM snapshot cannot be replayed."""
        if self._storage is None:
            return
        try:
            self._storage.delete(self.session_key(session_id))
        except Exception as exc:  # noqa: BLE001 - 清理失败只告警，TTL 仍会兜底
            logger.warning(
                "fsm session state cleanup failed session_id=%s: %s", session_id, exc
            )

    def store_hitl(self, session_id: str, request: HitlRequest) -> None:
        hitl_id = request.trace_id or session_id
        if self._storage is None:
            self._pending_hitl[hitl_id] = request
        else:
            payload = asdict(request)
            if not payload.get("created_at"):
                payload.pop("created_at", None)
            if not payload.get("delivery_payload"):
                # 聊天 HITL 的线上载荷保持逐字不变；只有交付审批才落这个字段。
                payload.pop("delivery_payload", None)
            self._storage.set(self._storage.key(hitl_id), json.dumps(payload))
        logger.info(
            "hitl stored hitl_id=%s session=%s intent=%s",
            hitl_id, session_id, request.intent,
        )

    def pop_hitl(self, hitl_id: str) -> HitlRequest | None:
        """**原子认领**挂起请求：取走并删除，只有第一个调用者拿得到。

        审核入口用它取代"get 之后再 remove"：那张卡片被连点两次（或两个回调并发到达）
        时，第二个调用者会拿到 None 并回"已失效或已被处理"，因此不会重复送达输出、
        也不会写两条审计。代价是认领之后若本地发送失败，该记录已被消耗（不可重试）——
        与之相比，重复送达是更坏的语义，所以取这一头。
        """
        if self._storage is None:
            request = self._pending_hitl.pop(hitl_id, None)
        else:
            raw = self._storage.pop(self._storage.key(hitl_id))
            if raw is None:
                return None
            try:
                request = HitlRequest(**json.loads(raw))
            except (TypeError, ValueError, RecursionError) as exc:
                # 载荷只经过 json.loads 与 HitlRequest：JSONDecodeError/UnicodeDecodeError
                # 与 pydantic ValidationError 都是 ValueError 子类，非 dict 载荷是
                # TypeError，深层嵌套是 RecursionError；收窄后损坏载荷仍返回 None。
                logger.warning("hitl payload corrupt hitl_id=%s: %s", hitl_id, exc)
                return None
        if request is not None:
            logger.info("hitl claimed hitl_id=%s", hitl_id)
        return request

    def get_hitl(self, hitl_id: str) -> HitlRequest | None:
        if self._storage is None:
            return self._pending_hitl.get(hitl_id)
        raw = self._storage.get(self._storage.key(hitl_id))
        if raw is None:
            return None
        try:
            return HitlRequest(**json.loads(raw))
        except (TypeError, ValueError, RecursionError) as exc:
            # 同上：损坏载荷只可能由 json/pydantic 解析抛这三个类型，收窄不漏。
            logger.warning("hitl payload corrupt hitl_id=%s: %s", hitl_id, exc)
            return None

    def remove_hitl(self, hitl_id: str) -> None:
        if self._storage is None:
            self._pending_hitl.pop(hitl_id, None)
        else:
            self._storage.delete(self._storage.key(hitl_id))
        logger.info("hitl resolved hitl_id=%s", hitl_id)

    def clear_all(self) -> None:
        if self._storage is None:
            self._pending_hitl.clear()
        else:
            self._storage.clear()


_SESSION_STATE_SCHEMA = 1


def _encode_session_state(context: StateContext) -> str:
    """Serialize a ``StateContext`` snapshot for the durable HITL session store."""
    metadata = dict(context.metadata)
    state_stack = metadata.get("state_stack", [])
    if not isinstance(state_stack, list):
        state_stack = []
    payload = {
        "schema": _SESSION_STATE_SCHEMA,
        "session_id": context.session_id,
        "trace_id": context.trace_id,
        "state": context.state.value,
        "retry_count": context.retry_count,
        "state_stack": list(state_stack),
        "metadata": metadata,
        "hitl_pending": bool(metadata.get("hitl_pending", False)),
    }
    return json.dumps(payload)


def _decode_session_state(session_id: str, raw: str) -> StateContext:
    """Decode a persisted FSM snapshot; raise on corrupt/incompatible payloads."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise TypeError("payload is not a JSON object")
    state_value = data.get("state")
    if not isinstance(state_value, str):
        raise TypeError("missing state")
    state = State(state_value)
    if state is not State.SUSPENDED:
        raise ValueError(f"state {state.value!r} is not awaiting human approval")
    if data.get("session_id") != session_id:
        raise ValueError("session_id mismatch")
    metadata = data.get("metadata", {})
    if not isinstance(metadata, dict):
        raise TypeError("metadata is not a JSON object")
    state_stack = data.get("state_stack", metadata.get("state_stack", []))
    if not isinstance(state_stack, list) or not all(
        isinstance(item, str) for item in state_stack
    ):
        raise ValueError("state_stack is not a list of strings")
    retry_count = data.get("retry_count", 0)
    if isinstance(retry_count, bool) or not isinstance(retry_count, int) or retry_count < 0:
        raise ValueError("retry_count is not a non-negative integer")
    trace_id = data.get("trace_id")
    if trace_id is not None and not isinstance(trace_id, str):
        raise ValueError("trace_id is not a string")
    hitl_pending = data.get("hitl_pending", metadata.get("hitl_pending"))
    if hitl_pending is not True:
        raise ValueError("session state is not awaiting human approval")
    restored_metadata = dict(metadata)
    restored_metadata["state_stack"] = list(state_stack)
    return StateContext(
        state=state,
        session_id=session_id,
        trace_id=trace_id,
        retry_count=retry_count,
        metadata=restored_metadata,
    )


@dataclass
class SessionState:
    session_id: str
    context: StateContext
    state_stack: list[str]

    def __post_init__(self) -> None:
        if self.state_stack is None:
            self.state_stack = []


class _ReentrantSessionLock:
    """按 asyncio task 记所有者的可重入锁。

    为什么不用裸 ``asyncio.Lock``：请求级互斥在 ``MoAPipeline.run``，而请求内部还会
    单次调用 ``Engine.handle_event``——同一个 task 要嵌套进入同一把锁。``asyncio.Lock``
    不可重入，直接嵌套会自锁。这里记 owner 与深度：同一个 task 再进只加深一层，
    别的 task 老老实实排队。
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task | None = None
        self._depth = 0

    @asynccontextmanager
    async def hold(self):
        task = asyncio.current_task()
        if self._owner is not None and self._owner is task:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        async with self._lock:
            self._owner = task
            self._depth = 1
            try:
                yield
            finally:
                self._owner = None
                self._depth = 0


class Engine:
    def __init__(
        self,
        router: Any = None,
        adapter: ResponseAdapter | None = None,
        session_store: SessionStore | None = None,
    ) -> None:
        self.router = router
        self.adapter = adapter or ResponseAdapter()
        self.session_store = session_store or SessionStore()
        self._session_states: dict[str, StateContext] = {}
        # 每会话一把可重入锁，见 session_lock 的说明（探索性验收 D4）。
        self._session_locks: dict[str, _ReentrantSessionLock] = {}

    @asynccontextmanager
    async def session_lock(self, session_id: str):
        """独占一个会话，直到 ``async with`` 块结束（探索性验收 D4）。

        **必须在请求入口（``MoAPipeline.run``）整段持有，不能只包单次
        ``handle_event``。** 一次请求要推进多个 FSM 事件、中间夹着 LLM 与检索的
        await；只锁单次调用的话，同会话两条并发消息会各自读到对方的中间状态——
        后一条在第一条的 EXECUTING 上再发 TASK_STARTED，直接 500
        ``invalid_state_transition``。2026-10-19 实测（3 并发 × 5 轮）：
        每轮挂 2 条，10/15 失败；把锁挪到请求入口后全部通过。

        语义是"先到先处理"，不是排队丢弃；跨会话完全并行。

        已知边界一：锁字典**不随会话回收**（reset_session 也不摘锁——摘掉正在用的锁
        会让后来的协程新建一把，等于两个协程同时进临界区）。一次会话一个 Lock 对象，
        量级可接受；真到长跑多会话再引入 LRU，此处如实记下而不是假装没有。

        已知边界二：这条锁只覆盖走 ``MoAPipeline`` 的请求。ADR-008 的 LangGraph
        适配器直接调 ``handle_event``，它拿到的仍是**单次调用**级的互斥，并发投喂
        同一会话仍可能撞非法迁移；那条路是可选对照引擎，不在生产路由上。
        """
        lock = self._session_locks.setdefault(session_id, _ReentrantSessionLock())
        async with lock.hold():
            yield

    async def handle_event(self, event: MoAEvent) -> SessionState:
        """推进一次 FSM 事件（"读 `_session_states` → 算下一状态 → 写回"）。

        临界区里目前没有 await，所以在单事件循环里本来就跑完才让出；这里仍然取锁，
        是为了"以后谁在临界区里加了 await 也不会被插队"。真正的**请求级**互斥在
        ``MoAPipeline.run``，见 ``session_lock`` 的说明。
        """
        async with self.session_lock(event.session_id):
            return await self._handle_event_locked(event)

    async def _handle_event_locked(self, event: MoAEvent) -> SessionState:
        previous = self._session_states.get(event.session_id)
        metadata = dict(previous.metadata) if previous else dict(event.context)
        ctx = StateContext(
            state=previous.state if previous else State.INIT,
            session_id=event.session_id,
            trace_id=event.trace_id,
            # 必须显式携带：StateContext 每次都是新建的，不带上就等于每次事件
            # 都把重试计数清零（此前该字段从未被读出，所以这个缺口没暴露过）。
            retry_count=previous.retry_count if previous else 0,
            metadata=metadata,
        )
        current = ctx.state
        logger.info("incoming=%s trace=%s text=%r", event.event.value, event.trace_id, event.text)
        state_stack = list(metadata.get("state_stack", []))
        try:
            current = next_state(current, event.event)
        except Exception as exc:  # noqa: BLE001 - 状态机转换：记录后原样上抛，非法转换不能被吞
            logger.exception("invalid transition: %s", exc)
            raise
        ctx.state = current
        if event.event == Event.TASK_FAILED:
            ctx.retry_count += 1
        elif event.event in (Event.MESSAGE_RECEIVED, Event.RESET, Event.CANCEL):
            # 重试预算是"每个请求"的，不是"每个会话"的：新请求或重置即归零。
            ctx.retry_count = 0
        if event.event in (Event.RESET, Event.CANCEL):
            state_stack = []
            ctx.metadata["hitl_pending"] = False
            ctx.metadata["sensitive_pending"] = False
        if event.event == Event.SENSITIVE_DETECTED:
            state_stack = list(state_stack) + [current.value]
            ctx.metadata["sensitive_pending"] = True
        elif event.event == Event.NEEDS_HUMAN:
            state_stack = list(state_stack) + [current.value]
            ctx.metadata["hitl_pending"] = True
        elif event.event == Event.HUMAN_APPROVED:
            ctx.metadata["hitl_pending"] = False
            if state_stack:
                state_stack = state_stack[:-1]
        elif event.event == Event.HUMAN_REJECTED:
            ctx.metadata["hitl_pending"] = False
            if state_stack:
                state_stack = state_stack[:-1]
        ctx.metadata["state_stack"] = state_stack
        self._session_states[event.session_id] = ctx
        if event.event == Event.NEEDS_HUMAN:
            # 挂起审批时把 FSM 上下文落到持久存储：进程重启后 decide_hitl 才能恢复。
            self.session_store.store_session_state(event.session_id, ctx)
        elif event.event in (
            Event.HUMAN_APPROVED, Event.HUMAN_REJECTED, Event.RESET, Event.CANCEL
        ):
            # 审批已落定或会话被重置/取消：清掉持久化快照，避免陈旧状态重放。
            self.session_store.remove_session_state(event.session_id)
        return SessionState(session_id=event.session_id, context=ctx, state_stack=state_stack)

    def reset_session(self, session_id: str) -> None:
        self._session_states.pop(session_id, None)
        self.session_store.remove_session_state(session_id)

    async def decide_hitl(
        self, *, session_id: str, trace_id: str, approve: bool
    ) -> tuple[StateContext | None, bool]:
        """把人工审批决定推进到 FSM，返回 ``(新状态, 是否已失效)``。

        为什么需要这个入口：``HitlRequest`` 落在 Redis（带 TTL），而 FSM 的会话状态
        只在**进程内**（``_session_states``）。服务重启后挂起记录还在、状态已经没了，
        此时 ``INIT + HUMAN_APPROVED`` 是非法迁移——此前表现为 webhook 路径 500、
        飞书路径"处理审批时出错了"，而用户再点一次仍然失败，卡片变成点一次错一次的砖。

        为避免重启后审批失效，会话到达 ``NEEDS_HUMAN`` 时 FSM 上下文已随挂起记录
        写入同一持久存储（``SessionStore.store_session_state``）。本函数在内存状态
        缺失时先恢复该快照，再推进 ``HUMAN_APPROVED`` / ``HUMAN_REJECTED``；成功
        后清理持久化快照，保证同一审批的第二次决策不会重复生效。

        仍无状态（从未持久化、TTL 过期、存储降级/异常、载荷损坏）时保持原语义：
        这套审批已失效——调用方据此**消耗掉**挂起记录、明确告知用户重新发起，并写
        ``guard_action="hitl_expired"`` 审计。两个回调入口（飞书 / webhook）共用本
        函数，避免两边语义漂移。
        """
        event = Event.HUMAN_APPROVED if approve else Event.HUMAN_REJECTED
        async with self.session_lock(session_id):
            if session_id not in self._session_states:
                restored = self.session_store.get_session_state(session_id)
                if restored is not None:
                    self._session_states[session_id] = restored
                    logger.info(
                        "hitl decision restored persisted session state "
                        "session=%s trace=%s state=%s",
                        session_id, trace_id, restored.state.value,
                    )
            try:
                result = await self.handle_event(MoAEvent(
                    trace_id=trace_id, event=event, session_id=session_id, text="",
                    context={"source": "hitl_callback"},
                ))
            except InvalidStateTransitionException:
                logger.warning(
                    "hitl decision cannot be applied (session state lost) session=%s trace=%s",
                    session_id, trace_id,
                )
                # 走到这里说明该会话当前并不在等待人工审批（如已重置或已处理过），
                # 残留的持久化快照不能再被后续决策恢复出来。
                self.session_store.remove_session_state(session_id)
                return None, True
            return result.context, False

    def peek(self, session_id: str) -> StateContext | None:
        """Read-only view of a session's FSM context.

        Exists so callers that only need to *inspect* a session (the engine
        dispatcher deciding which engine handles a request) do not have to call
        ``handle_event``, which advances the state machine as a side effect.
        """
        return self._session_states.get(session_id)

    async def respond(self, session_state: SessionState, text: str, *, channel: str, target: str) -> OutboundResponse:
        return self.adapter.adapt(text, channel=channel, target=target)
