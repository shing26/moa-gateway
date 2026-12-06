"""内置测试台的安全转发契约（P1：常规配置下测试台必然 401）。

浏览器直连 `/webhook/feishu` 在常规鉴权配置下必然 401：中间件要求
`X-Gateway-Token`，而该令牌不能下发到前端 JS。本组用例钉住新的服务端代理端点
`POST /dashboard/api/test/webhook` 的关键语义：

1. 鉴权通过且令牌已配置 → 转发请求带 `X-Gateway-Token`，返回上游结果；
2. 无/错 dashboard 凭据 → 401，且根本不转发；
3. 上游 401 → 如实透传，不吞；
4. 令牌不出现在响应体、日志与前端资源里；
5. 限流（429）与转发失败（502）都有明确状态。
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.routes.dashboard as dashboard_routes
import app.routes.webhook as webhook_routes
from app.main import app
from app.middleware.auth import AuthMiddleware
from tests.support import app_client, basic_auth_header, dashboard_password, gateway_token

_ENDPOINT = "/dashboard/api/test/webhook"


class _RecordingClient:
    """替换 `httpx.AsyncClient`：记录转发请求，返回预置响应或抛预置异常。"""

    instances: list[_RecordingClient] = []
    response: httpx.Response | None = None
    error: Exception | None = None

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.posts: list[dict[str, object]] = []
        _RecordingClient.instances.append(self)

    async def __aenter__(self) -> _RecordingClient:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False

    async def post(self, url: str, **kwargs: object) -> httpx.Response:
        self.posts.append({"url": url, **kwargs})
        if _RecordingClient.error is not None:
            raise _RecordingClient.error
        assert _RecordingClient.response is not None
        return _RecordingClient.response


@pytest.fixture()
def recording_client(monkeypatch: pytest.MonkeyPatch) -> type[_RecordingClient]:
    _RecordingClient.instances = []
    _RecordingClient.response = httpx.Response(200, json={"status": "ok", "text": "hi"})
    _RecordingClient.error = None
    fake_httpx = SimpleNamespace(
        AsyncClient=_RecordingClient,
        ASGITransport=httpx.ASGITransport,
        TimeoutException=httpx.TimeoutException,
        HTTPError=httpx.HTTPError,
    )
    monkeypatch.setattr(dashboard_routes, "httpx", fake_httpx)
    return _RecordingClient


def _post(client: TestClient, channel: str = "feishu", payload: dict | None = None):
    return client.post(_ENDPOINT, json={"channel": channel, "payload": payload or {}})


# AC4.1：鉴权通过 + 令牌已配置 → 转发请求带 X-Gateway-Token，并返回上游结果。
def test_forward_injects_gateway_token_and_returns_upstream(recording_client) -> None:
    token = gateway_token()
    assert token, "测试环境必须配置 WEBHOOK_AUTH_TOKEN（见 tests/conftest.py）"
    recording_client.response = httpx.Response(200, json={"status": "ok", "text": "hi"})
    payload = {"session_id": "s-proxy-1", "user_id": "admin", "text": "hello"}

    with app_client(app) as client:
        res = _post(client, payload=payload)

    assert res.status_code == 200
    assert res.json() == {"status": "ok", "text": "hi"}
    assert len(recording_client.instances) == 1
    (call,) = recording_client.instances[0].posts
    assert call["url"] == "/webhook/feishu"
    assert call["headers"]["X-Gateway-Token"] == token  # type: ignore[index]
    assert call["json"] == payload


# AC4.2：无/错 dashboard 凭据 → 401，且不转发。
def test_missing_or_wrong_dashboard_credentials_401_without_forward(recording_client) -> None:
    with TestClient(app) as anonymous:
        assert _post(anonymous).status_code == 401
    wrong = basic_auth_header(password="definitely-wrong")
    with TestClient(app, headers={"Authorization": wrong}) as client:
        assert _post(client).status_code == 401
    assert recording_client.instances == []


# AC4.3：上游 401 如实返回，不被吞成 200/502。
def test_upstream_401_is_passed_through_unchanged(recording_client) -> None:
    recording_client.response = httpx.Response(401, json={"error": "unauthorized"})

    with app_client(app) as client:
        res = _post(client, payload={"session_id": "s-proxy-2"})

    assert res.status_code == 401
    assert res.json() == {"error": "unauthorized"}


# AC4.4：令牌不出现在响应体、日志与前端资源中。
def test_token_never_leaks_to_response_logs_or_frontend(
    recording_client, caplog: pytest.LogCaptureFixture
) -> None:
    token = gateway_token()
    assert token
    recording_client.response = httpx.Response(200, json={"status": "ok"})
    caplog.set_level(logging.DEBUG)

    with app_client(app) as client:
        res = _post(client, payload={"session_id": "s-proxy-3", "text": "hi"})
        js = client.get("/dashboard/static/dashboard.js").text
        html = client.get("/dashboard/test").text

    assert token not in res.text
    assert token not in caplog.text
    assert token not in js
    assert token not in html
    # 转发成功有可审计日志，但只带渠道与状态，不带请求头/令牌。
    assert "dashboard test webhook forwarded channel=feishu status=200" in caplog.text


# AC4.5：上游限流（429）原样透传。
def test_upstream_rate_limit_is_passed_through(recording_client) -> None:
    recording_client.response = httpx.Response(429, json={"error": "rate_limited"})

    with app_client(app) as client:
        res = _post(client, payload={"session_id": "s-proxy-4"})

    assert res.status_code == 429
    assert res.json() == {"error": "rate_limited"}


# AC4.5：转发层失败有明确状态（502），且不泄漏令牌。
def test_forward_failure_returns_explicit_bad_gateway(recording_client) -> None:
    recording_client.error = httpx.ConnectError("upstream unreachable")

    with app_client(app) as client:
        res = _post(client, payload={"session_id": "s-proxy-5"})

    assert res.status_code == 502
    body = res.json()
    assert body["error"] == "forward_failed"
    assert gateway_token() not in res.text


# AC2：channel 只允许安全字符，不能借它把网关变成任意路径代理。
@pytest.mark.parametrize(
    "channel",
    ["../health", "feishu/../../health", "feishu\nx", "", "a" * 65, "飞书"],
)
def test_invalid_channel_rejected_without_forward(recording_client, channel: str) -> None:
    with app_client(app) as client:
        res = _post(client, channel=channel)

    assert res.status_code == 400
    assert res.json()["error"] == "invalid_channel"
    assert recording_client.instances == []


class _StubPipeline:
    def __init__(self) -> None:
        self.events: list[object] = []

    async def run(self, event, **kwargs):
        self.events.append(event)
        return SimpleNamespace(
            status="ok",
            text="pong",
            state="idle",
            intent="chat",
            trace_id="trace-proxy",
            error_code=None,
            need_human_review=False,
        )


# AC2：常规配置（insecure=0、WEBHOOK_AUTH_TOKEN 与 DASHBOARD_PASSWORD 均已设置）
# 下测试台可用。客户端只带 dashboard Basic、不带 X-Gateway-Token：能打通就证明
# 令牌确实是服务端注入的，而不是靠 insecure 放行或浏览器携带。
def test_proxy_works_under_strict_auth_through_real_webhook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = gateway_token()
    password = dashboard_password()
    assert token and password
    stub = _StubPipeline()
    monkeypatch.setattr(webhook_routes, "pipeline", stub)

    strict_app = FastAPI()
    strict_app.include_router(dashboard_routes.router)
    strict_app.include_router(webhook_routes.webhook_router)
    strict_app.add_middleware(
        AuthMiddleware,
        token=token,
        dashboard_password=password,
        feishu_verification_token="",
        allow_insecure=False,
    )

    with TestClient(strict_app, headers={"Authorization": basic_auth_header()}) as client:
        res = client.post(
            _ENDPOINT,
            json={
                "channel": "feishu",
                "payload": {"session_id": "s-proxy-strict", "user_id": "u1", "text": "ping"},
            },
        )

    assert res.status_code == 200, res.text
    assert res.json()["status"] == "ok"
    assert token not in res.text
    assert stub.events and stub.events[0].text == "ping"
