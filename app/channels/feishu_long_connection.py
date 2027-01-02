"""飞书官方 SDK 长连接客户端（WD-CHANNEL-1 A）。

形态：出站 WSS（``lark_oapi.ws.Client``），零公网回调地址/端口/隧道；心跳、
重连与连接管理由官方 SDK 承担，本模块不自实现心跳或重连循环。

* 显式开关：``FEISHU_LONG_CONNECTION_ENABLED``（默认关）。
* 缺 ``FEISHU_APP_ID`` / ``FEISHU_APP_SECRET`` 或 SDK 不可用 -> fail-closed：
  ``state`` 为 ``credentials_missing`` / ``sdk_unavailable``，不假装在线。
* 日志不含 app secret / token；只记录事件种类、event_id、message_id 等定位字段。
* 收到的卡片动作归一成 :class:`CardAction` 后投递到网关主事件循环，与 HTTP
  回调走同一套 ``_process``/闸门（由 ``app.routes.feishu`` 注入 ``dispatch``）。
* SDK 1.12.0（及上游 main）的 ``ws.Client._handle_data_frame`` 对
  ``MessageType.CARD`` 直接 ``return``：``register_p2_card_action_trigger`` 注册的
  回调永不触发、也不回写 ack，飞书客户端点击约 3 秒后报 200671/200340（上游
  larksuite/oapi-sdk-python issue #126）。本模块继承官方客户端仅补齐 CARD 帧的
  派发与响应帧（与 EVENT 同路径），连接/心跳/重连仍完全由 SDK 承担。
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from app.channels.feishu_actions import CardAction, card_action_from_sdk_event

logger = logging.getLogger("moa.channels.feishu_long_connection")

ActionDispatcher = Callable[[CardAction], Awaitable[Any]]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


_CARD_AWARE_WS_CLIENT_CLS: Any = None


def _card_aware_ws_client_class() -> Any:
    """Build (once) an official SDK WS client that also dispatches card frames.

    Mirrors the SDK's own EVENT branch for ``message_type == card`` so
    ``card.action.trigger`` payloads reach the registered callback and a
    ``Response`` frame is written back within the 3-second callback window.
    Everything else (connect URL, heartbeat, reconnect, frame combining) stays
    in ``lark_oapi.ws.Client``.
    """
    global _CARD_AWARE_WS_CLIENT_CLS
    if _CARD_AWARE_WS_CLIENT_CLS is not None:
        return _CARD_AWARE_WS_CLIENT_CLS

    import base64
    import http
    import json
    import time

    from lark_oapi.core.const import UTF_8
    from lark_oapi.core.json import JSON
    from lark_oapi.core.log import logger as sdk_logger
    from lark_oapi.ws.client import Client as WsClient
    from lark_oapi.ws.client import _get_by_key
    from lark_oapi.ws.const import (
        HEADER_BIZ_RT,
        HEADER_MESSAGE_ID,
        HEADER_SEQ,
        HEADER_SUM,
        HEADER_TRACE_ID,
        HEADER_TYPE,
    )
    from lark_oapi.ws.enum import MessageType
    from lark_oapi.ws.model import Response

    def _frame_event_meta(payload: bytes) -> tuple[str, str]:
        """Extract only header.event_type/event_id; never log payload bodies or tokens."""
        try:
            data = json.loads(payload.decode("utf-8"))
        except Exception:  # noqa: BLE001 - 日志辅助：坏载荷只返回空元数据
            return "", ""
        if not isinstance(data, dict):
            return "", ""
        header = data.get("header")
        if not isinstance(header, dict):
            return "", ""
        event_type = header.get("event_type")
        event_id = header.get("event_id")
        return (
            event_type if isinstance(event_type, str) else "",
            event_id if isinstance(event_id, str) else "",
        )

    class _CardAwareWsClient(WsClient):
        async def _handle_data_frame(self, frame: Any) -> None:
            hs = frame.headers
            frame_type = _get_by_key(hs, HEADER_TYPE)
            msg_id = _get_by_key(hs, HEADER_MESSAGE_ID)
            trace_id = _get_by_key(hs, HEADER_TRACE_ID)
            sum_ = _get_by_key(hs, HEADER_SUM)
            seq = _get_by_key(hs, HEADER_SEQ)
            pl = frame.payload
            if frame_type != MessageType.CARD.value:
                event_type = ""
                event_id = ""
                try:
                    if int(sum_) <= 1:
                        event_type, event_id = _frame_event_meta(pl)
                except (TypeError, ValueError):
                    pass
                logger.info(
                    "feishu long connection frame received frame_type=%s event_type=%s "
                    "event_id=%s message_id=%s trace_id=%s",
                    frame_type,
                    event_type,
                    event_id,
                    msg_id,
                    trace_id,
                )
                await super()._handle_data_frame(frame)
                return
            if int(sum_) > 1:
                pl = self._combine(msg_id, int(sum_), int(seq), pl)
                if pl is None:
                    return
            event_type, event_id = _frame_event_meta(pl)
            logger.info(
                "feishu long connection card frame received frame_type=%s event_type=%s "
                "event_id=%s message_id=%s trace_id=%s",
                frame_type,
                event_type,
                event_id,
                msg_id,
                trace_id,
            )
            resp = Response(code=http.HTTPStatus.OK)
            try:
                start = round(time.time() * 1000)
                result = self._event_handler._do_without_validation(pl)
                end = round(time.time() * 1000)
                header = hs.add()
                header.key = HEADER_BIZ_RT
                header.value = str(end - start)
                if result is not None:
                    resp.data = base64.b64encode(JSON.marshal(result).encode(UTF_8))
            except Exception as exc:  # noqa: BLE001 - 与 SDK 一致：回 500 ack，不让连接线程崩
                sdk_logger.error(
                    "feishu long connection card frame dispatch failed message_id=%s "
                    "trace_id=%s err=%s: %s",
                    msg_id,
                    trace_id,
                    type(exc).__name__,
                    str(exc)[:200],
                )
                resp = Response(code=http.HTTPStatus.INTERNAL_SERVER_ERROR)
            frame.payload = JSON.marshal(resp).encode(UTF_8)
            logger.info(
                "feishu long connection card frame ack message_id=%s event_id=%s ack_code=%s",
                msg_id,
                event_id,
                resp.code,
            )
            await self._write_message(frame.SerializeToString())

    _CARD_AWARE_WS_CLIENT_CLS = _CardAwareWsClient
    return _CARD_AWARE_WS_CLIENT_CLS


@dataclass
class LongConnectionStatus:
    enabled: bool = False
    state: str = "disabled"
    started_at: str = ""
    last_event_at: str = ""
    events_received: int = 0
    reconnect_count: int = 0
    last_error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "state": self.state,
            "started_at": self.started_at,
            "last_event_at": self.last_event_at,
            "events_received": self.events_received,
            "reconnect_count": self.reconnect_count,
            "last_error": self.last_error,
        }


class FeishuLongConnection:
    """Owns the official SDK WS client thread and forwards card actions."""

    def __init__(
        self,
        *,
        app_id: str,
        app_secret: str,
        enabled: bool,
        dispatch: ActionDispatcher,
    ) -> None:
        self._app_id = str(app_id or "").strip()
        self._app_secret = str(app_secret or "").strip()
        self._enabled = bool(enabled)
        self._dispatch = dispatch
        self._main_loop: asyncio.AbstractEventLoop | None = None
        self._sdk_loop: asyncio.AbstractEventLoop | None = None
        self._sdk_client: Any = None
        self._thread: threading.Thread | None = None
        self._status = LongConnectionStatus(enabled=self._enabled)
        self._lock = threading.Lock()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status.as_dict()

    def redacted_config(self) -> dict[str, Any]:
        return {
            "enabled": self._enabled,
            "app_id_configured": bool(self._app_id),
            "app_secret_configured": bool(self._app_secret),
            "mode": "official-sdk-ws",
            "public_exposure": "none",
            "state": self.status()["state"],
        }

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> dict[str, Any]:
        with self._lock:
            if self._status.state in ("starting", "running", "reconnecting"):
                return self._status.as_dict()
            self._status.enabled = self._enabled
            if not self._enabled:
                self._status.state = "disabled"
                logger.info("feishu long connection disabled (FEISHU_LONG_CONNECTION_ENABLED not set)")
                return self._status.as_dict()
            if not self._app_id or not self._app_secret:
                self._status.state = "credentials_missing"
                self._status.last_error = "FEISHU_APP_ID/FEISHU_APP_SECRET missing"
                logger.warning(
                    "feishu long connection not started: FEISHU_APP_ID/FEISHU_APP_SECRET 未配置（fail-closed）"
                )
                return self._status.as_dict()
            if importlib.util.find_spec("lark_oapi") is None:
                self._status.state = "sdk_unavailable"
                self._status.last_error = "lark-oapi not installed"
                logger.error(
                    "feishu long connection not started: lark-oapi 未安装（fail-closed）"
                )
                return self._status.as_dict()
            self._main_loop = loop or asyncio.get_running_loop()
            self._status.state = "starting"
            self._status.started_at = _utc_now_iso()
            self._status.last_error = ""
            thread = threading.Thread(
                target=self._run,
                name="feishu-long-connection",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return self._status.as_dict()

    def _run(self) -> None:
        try:
            sdk_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(sdk_loop)
            self._sdk_loop = sdk_loop
            # Lazy import: keep gateway startup/tests free of the SDK's import cost.
            from lark_oapi.core.enum import LogLevel
            from lark_oapi.event.callback.model.p2_card_action_trigger import (
                CallBackToast,
                P2CardActionTriggerResponse,
            )
            from lark_oapi.event.dispatcher_handler import EventDispatcherHandler
            import lark_oapi.ws.client as sdk_ws_client

            def _on_card_action(data: Any) -> Any:
                self._handle_sdk_event(data)
                response = P2CardActionTriggerResponse()
                toast = CallBackToast()
                toast.type = "info"
                toast.content = "已受理，正在处理"
                response.toast = toast
                return response

            handler = (
                EventDispatcherHandler.builder("", "")
                .register_p2_card_action_trigger(_on_card_action)
                .build()
            )
            # The official SDK keeps its event loop in a module global. Bind it
            # to this thread's loop before constructing/starting the client.
            sdk_ws_client.loop = sdk_loop
            ws_client_cls = _card_aware_ws_client_class()
            client = ws_client_cls(
                self._app_id,
                self._app_secret,
                event_handler=handler,
                log_level=LogLevel.WARNING,
            )
            client.on_reconnecting = self._on_reconnecting
            client.on_reconnected = self._on_reconnected
            self._sdk_client = client
            with self._lock:
                self._status.state = "running"
            logger.info(
                "feishu long connection started (official SDK, outbound WSS, no public callback)"
            )
            client.start()
        except Exception as exc:  # noqa: BLE001 - 长连接线程：任意异常记录状态，进程必须继续
            with self._lock:
                self._status.state = "error"
                self._status.last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
            logger.error(
                "feishu long connection exited with error: %s: %s",
                type(exc).__name__,
                str(exc)[:200],
            )

    def _on_reconnecting(self) -> None:
        with self._lock:
            self._status.state = "reconnecting"
            self._status.reconnect_count += 1
        logger.warning("feishu long connection reconnecting (attempt=%d)", self.status()["reconnect_count"])

    def _on_reconnected(self) -> None:
        with self._lock:
            self._status.state = "running"
        logger.info("feishu long connection reconnected")

    def _handle_sdk_event(self, data: Any) -> None:
        action = card_action_from_sdk_event(data)
        with self._lock:
            now = _utc_now_iso()
            self._status.events_received += 1
            self._status.last_event_at = now
        if action is None:
            logger.info("feishu long connection ignored unparsable card event")
            return
        logger.info(
            "feishu long connection card_action event_id=%s action=%s message_id=%s",
            action.event_id,
            action.action,
            action.message_id,
        )
        loop = self._main_loop
        if loop is None or loop.is_closed():
            logger.error("feishu long connection has no running main loop; dropping event")
            return

        def _on_done(future: Any) -> None:
            try:
                future.result()
            except Exception:  # noqa: BLE001 - 后台任务异常只记录，不能拖垮长连接线程
                logger.exception(
                    "feishu long connection dispatch failed event_id=%s",
                    action.event_id,
                )

        try:
            future = asyncio.run_coroutine_threadsafe(self._dispatch(action), loop)
            future.add_done_callback(_on_done)
        except Exception:  # noqa: BLE001 - 提交失败只记录
            logger.exception("feishu long connection submit failed")

    async def stop(self) -> None:
        thread = self._thread
        client = self._sdk_client
        sdk_loop = self._sdk_loop
        if client is not None and sdk_loop is not None and sdk_loop.is_running():
            try:
                disconnect = getattr(client, "_disconnect", None)
                if callable(disconnect):
                    fut = asyncio.run_coroutine_threadsafe(disconnect(), sdk_loop)
                    fut.result(timeout=3)
            except Exception:  # noqa: BLE001 - 关闭尽力而为
                logger.debug("feishu long connection disconnect failed", exc_info=True)
            try:
                sdk_loop.call_soon_threadsafe(sdk_loop.stop)
            except Exception:  # noqa: BLE001 - 关闭尽力而为
                pass
        if thread is not None and thread.is_alive():
            await asyncio.to_thread(thread.join, 3)
        with self._lock:
            if self._status.state not in ("disabled", "credentials_missing", "sdk_unavailable"):
                self._status.state = "stopped"
        logger.info("feishu long connection stopped")
