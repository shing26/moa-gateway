from __future__ import annotations
import asyncio
import fnmatch
import json
import logging
import threading
import time
from collections import defaultdict
from typing import Any, Awaitable

from redis.asyncio import Redis

logger = logging.getLogger("moa.memory")


class _SyncBridge:
    """Run Redis async calls from legacy synchronous storage methods.

    ``ConversationMemory`` and a few compatibility call sites still use the
    synchronous ``RedisConversationStorage`` API. The bridge keeps those calls
    working without forcing every caller to become async. It is not a timing
    primitive: async pipeline ordering is handled by awaiting Redis directly,
    so tests must not depend on this thread for sequencing guarantees.
    """

    def __init__(self, timeout: float = 1.0) -> None:
        self._timeout = timeout
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def _ensure(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(
                target=self._loop.run_forever,
                daemon=True,
                name="moa-redis-bridge",
            )
            self._thread.start()

    def call(self, awaitable: Awaitable[Any]) -> Any:
        self._ensure()
        future = asyncio.run_coroutine_threadsafe(awaitable, self._loop)
        return future.result(self._timeout)


_SHARED_BRIDGE = _SyncBridge(timeout=1.0)


class RedisConversationStorage:
    KEY_PREFIX = "moa:mem"
    DEFAULT_TTL = 86400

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
        self._memory: dict[str, list[str]] = {}
        self._retry_after = retry_after
        self._last_attempt = 0.0

    @staticmethod
    def key(session_id: str) -> str:
        return f"{RedisConversationStorage.KEY_PREFIX}:{session_id}"

    def _resolve(self) -> Any:
        if not self._using_memory and self._connected:
            return self._client
        if self._using_memory and time.monotonic() - self._last_attempt < self._retry_after:
            return None
        self._last_attempt = time.monotonic()
        try:
            client = self._bridge.call(self._connect_coro())
        except Exception as exc:  # noqa: BLE001 - redis 连接解析：任意连接异常都退内存存储，会话记忆不能因 Redis 故障不可用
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
        logger.info("redis conversation storage connected: %s", self.url)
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
        logger.critical("redis conversation storage fallback to in-memory")

    def rpush(self, key: str, value: str) -> None:
        client = self._resolve()
        if client is None:
            self._memory.setdefault(key, []).append(value)
            return
        try:
            self._bridge.call(client.rpush(key, value))
        except Exception as exc:  # noqa: BLE001 - redis rpush：任意后端异常降级写内存
            self._fallback(exc)
            self._memory.setdefault(key, []).append(value)

    def lrange(self, key: str, start: int, end: int) -> list[str]:
        client = self._resolve()
        if client is None:
            return self._slice(self._memory.get(key, []), start, end)
        try:
            return list(self._bridge.call(client.lrange(key, start, end)))
        except Exception as exc:  # noqa: BLE001 - redis lrange：任意后端异常降级读内存
            self._fallback(exc)
            return self._slice(self._memory.get(key, []), start, end)

    def ltrim(self, key: str, start: int, end: int) -> None:
        client = self._resolve()
        if client is None:
            self._memory[key] = self._slice(self._memory.get(key, []), start, end)
            return
        try:
            self._bridge.call(client.ltrim(key, start, end))
        except Exception as exc:  # noqa: BLE001 - redis ltrim：任意后端异常降级裁剪内存
            self._fallback(exc)
            self._memory[key] = self._slice(self._memory.get(key, []), start, end)

    def lset(self, key: str, index: int, value: str) -> None:
        """覆盖列表中的一个元素（原地改写，不动其它条目与 TTL）。

        待审批条目在会话历史里是普通列表元素；审批完成后要把它原地换成最终
        文本，而不是删了重写整段历史——后者在并发追加时会丢条目。
        """
        client = self._resolve()
        if client is None:
            items = self._memory.get(key, [])
            if -len(items) <= index < len(items):
                items[index] = value
            return
        try:
            self._bridge.call(client.lset(key, index, value))
        except Exception as exc:  # noqa: BLE001 - redis lset：任意后端异常降级改内存副本
            self._fallback(exc)
            items = self._memory.get(key, [])
            if -len(items) <= index < len(items):
                items[index] = value

    def expire(self, key: str, ttl: int) -> None:
        client = self._resolve()
        if client is None:
            return
        try:
            self._bridge.call(client.expire(key, ttl))
        except Exception as exc:  # noqa: BLE001 - redis expire：任意后端异常降级并标记内存模式
            self._fallback(exc)

    def delete(self, key: str) -> None:
        client = self._resolve()
        if client is None:
            self._memory.pop(key, None)
            return
        try:
            self._bridge.call(client.delete(key))
        except Exception as exc:  # noqa: BLE001 - redis delete：任意后端异常降级删内存
            self._fallback(exc)
            self._memory.pop(key, None)

    def scan_keys(self, prefix: str | None = None) -> list[str]:
        pattern = f"{self.KEY_PREFIX}:*" if prefix is None else prefix
        client = self._resolve()
        if client is None:
            return [k for k in self._memory if fnmatch.fnmatchcase(k, pattern)]
        try:
            keys = self._bridge.call(client.keys(pattern))
        except Exception as exc:  # noqa: BLE001 - redis keys：任意后端异常降级扫描内存
            self._fallback(exc)
            return [k for k in self._memory if fnmatch.fnmatchcase(k, pattern)]
        return list(keys)

    @staticmethod
    def _slice(items: list[str], start: int, end: int) -> list[str]:
        if not items:
            return []
        n = len(items)
        s = start if start >= 0 else max(0, n + start)
        e = n - 1 if end == -1 else (end if end >= 0 else n + end)
        return items[s : e + 1]


def _is_pending_review_entry(entry: Any, trace_id: str) -> bool:
    """这个历史条目是不是某一轮的「待审批输出」占位。

    标记只在管线 REVIEW 分支写入（见 ``ConversationMemory.add_pending``）；
    普通成功 / 拒绝条目不带 ``pending_review``，因此永远不像审批卡。
    """
    return (
        isinstance(entry, dict)
        and entry.get("role") == "assistant"
        and entry.get("pending_review") is True
        and str(entry.get("trace_id") or "") == str(trace_id)
    )


def _find_pending_index(raw_items: list[Any], trace_id: str) -> int | None:
    """在已序列化的历史列表里找待审批条目的下标（从最新往回找）。"""
    for index in range(len(raw_items) - 1, -1, -1):
        item = raw_items[index]
        try:
            entry = json.loads(item) if isinstance(item, (str, bytes, bytearray)) else item
        except (TypeError, ValueError, RecursionError):
            continue
        if _is_pending_review_entry(entry, trace_id):
            return index
    return None


def _replace_pending_entry(
    history: list[dict[str, Any]], trace_id: str, replacement: dict[str, str]
) -> bool:
    """把内存历史里的待审批条目原地换成最终条目（标记随之消失）。"""
    for index in range(len(history) - 1, -1, -1):
        if _is_pending_review_entry(history[index], trace_id):
            history[index] = replacement
            return True
    return False


class ConversationMemory:
    def __init__(self, max_turns: int = 10, storage: Any = None) -> None:
        self._max = max_turns
        self._store: dict[str, list[dict[str, str]]] = defaultdict(list)
        self._storage = None
        if storage is not None:
            try:
                self._storage = storage() if callable(storage) else storage
            except Exception as exc:  # noqa: BLE001 - 会话存储工厂：注入的存储构造任意失败退内存，记忆组件必须可构建
                logger.warning("conversation storage unavailable, using in-memory: %s", exc)
                self._storage = None

    def add(
        self,
        session_id: str,
        user_msg: str,
        assistant_msg: str,
        sources: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
    ) -> None:
        assistant_entry: dict[str, Any] = {"role": "assistant", "content": assistant_msg}
        if sources:
            # 有出处的回答（B14-WD）：assistant 条目带 sources，刷新后前端来源
            # 面板可重建。模型视图（get_model_history）只投影 role/content，
            # 附加键不会进入 LLM 请求体。
            assistant_entry["sources"] = list(sources)
        if self._storage is None:
            history = self._store[session_id]
            history.append({"role": "user", "content": user_msg})
            history.append(assistant_entry)
            while len(history) > self._max * 2:
                history.pop(0)
                history.pop(0)
            return
        key = self._storage.key(session_id)
        self._storage.rpush(key, json.dumps({"role": "user", "content": user_msg}))
        self._storage.rpush(key, json.dumps(assistant_entry))
        self._storage.ltrim(key, -(self._max * 2), -1)
        self._storage.expire(key, self._storage.ttl)
        history = self._store[session_id]
        history.append({"role": "user", "content": user_msg})
        history.append(assistant_entry)
        while len(history) > self._max * 2:
            history.pop(0)
            history.pop(0)

    def add_pending(
        self,
        session_id: str,
        user_msg: str,
        assistant_msg: str,
        trace_id: str = "",
    ) -> None:
        """记下一轮「用户输入 + 待审批草稿 + trace_id」，草稿带挂起标记。

        与 ``add`` 同样是 user + assistant 两条，但 assistant 条目额外带
        ``pending_review: true`` 与 ``trace_id``：历史接口据此原样返回，前端
        刷新时能把审批卡重建出来（而不是当成已通过的普通回复）。审批决定落定
        后由 ``resolve_pending`` 把这一条换成最终文本并摘掉标记。
        """
        user_entry = {"role": "user", "content": user_msg}
        assistant_entry = {
            "role": "assistant",
            "content": assistant_msg,
            "pending_review": True,
            "trace_id": trace_id,
        }
        if self._storage is None:
            history = self._store[session_id]
            history.append(user_entry)
            history.append(assistant_entry)
            while len(history) > self._max * 2:
                history.pop(0)
                history.pop(0)
            return
        key = self._storage.key(session_id)
        self._storage.rpush(key, json.dumps(user_entry))
        self._storage.rpush(key, json.dumps(assistant_entry))
        self._storage.ltrim(key, -(self._max * 2), -1)
        self._storage.expire(key, self._storage.ttl)
        history = self._store[session_id]
        history.append(user_entry)
        history.append(assistant_entry)
        while len(history) > self._max * 2:
            history.pop(0)
            history.pop(0)

    def resolve_pending(
        self, session_id: str, trace_id: str, assistant_msg: str
    ) -> bool:
        """审批落定后把该轮草稿原地换成最终文本，并摘掉挂起标记。

        返回是否真的找到了待审批条目。找不到（记录已被裁剪、过期或本就不属于
        本会话）时**什么都不改**——重复 / 过期决策因此不会污染历史。
        """
        # Q3 裁决 A：替换条目不带 sources——未审草稿的出处不得冒充已批准
        # 输出的出处，审批落定后前端不再渲染旧引用。
        replacement: dict[str, Any] = {"role": "assistant", "content": assistant_msg}
        if self._storage is None:
            return _replace_pending_entry(
                self._store.get(session_id, []), trace_id, replacement
            )
        key = self._storage.key(session_id)
        raw = self._storage.lrange(key, 0, -1)
        replaced = False
        index = _find_pending_index(raw, trace_id)
        if index is not None:
            self._storage.lset(key, index, json.dumps(replacement))
            replaced = True
        mirror = self._store.get(session_id)
        if mirror is not None:
            replaced = _replace_pending_entry(mirror, trace_id, replacement) or replaced
        return replaced

    def get_history(self, session_id: str, limit: int = 10) -> list[dict[str, str]]:
        if self._storage is None:
            return self._store.get(session_id, [])[-(limit * 2):]
        raw = self._storage.lrange(self._storage.key(session_id), -(limit * 2), -1)
        history: list[dict[str, str]] = []
        for item in raw:
            try:
                history.append(json.loads(item))
            except (TypeError, ValueError, RecursionError):
                # 历史项只经过 json.loads：JSONDecodeError/UnicodeDecodeError 都是
                # ValueError 子类，非 str/bytes 是 TypeError，深层嵌套是 RecursionError；
                # 收窄后损坏项跳过的语义不变。
                continue  # nosec B112
        if history and session_id not in self._store:
            self._store[session_id] = list(history)
        return history

    def get_model_history(
        self, session_id: str, limit: int = 10
    ) -> list[dict[str, str]]:
        """LLM 上下文的「模型视图」：只留 ``role`` / ``content``，且不含待审批草稿。

        与 ``get_history`` 的分工是刻意分开的：

        * ``get_history`` 是**展示/恢复视图**，原样返回库里的条目（含
          ``pending_review`` / ``trace_id``），历史接口与前端刷新据此重建审批卡，
          返回形状不能变；
        * 本方法只给模型用。未通过审批的草稿不是「助手已经说过的话」，把它原样
          塞进 messages 会让模型把被拦截的输出当成既定事实；附加的
          ``pending_review`` / ``trace_id`` 也不是 OpenAI 兼容端点认识的字段。
          待审批条目整条剔除，但同一轮的 **user 条目保留**——用户确实问过，
          连问题一起丢会让会话语义断裂。

        正常历史（不含待审批条目）投影后与 ``get_history`` 逐条相等（只留
        ``role`` / ``content``，附加键如 ``sources`` 不会进入模型上下文）；顺序和
        ``limit`` 语义都沿用 ``get_history``。
        """
        history = self.get_history(session_id, limit=limit)
        projected: list[dict[str, str]] = []
        for entry in history:
            if not isinstance(entry, dict) or entry.get("pending_review") is True:
                continue
            projected.append(
                {"role": entry.get("role", ""), "content": entry.get("content", "")}
            )
        return projected

    def list_sessions(self) -> list[str]:
        sessions = set(self._store.keys())
        if self._storage is not None:
            prefix = f"{self._storage.KEY_PREFIX}:"
            for key in self._storage.scan_keys():
                if key.startswith(prefix):
                    sessions.add(key[len(prefix):])
        return list(sessions)

    def clear(self, session_id: str) -> None:
        if self._storage is None:
            self._store.pop(session_id, None)
            return
        self._storage.delete(self._storage.key(session_id))
        self._store.pop(session_id, None)
