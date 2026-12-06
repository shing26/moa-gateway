"""B4：Web 对话发送失败不丢输入、busy 不锁死（源码级契约断言）。

仓库没有 JS 运行时测试，这里按 chat.js 的实际源码片段逐条对应 AC 行为：
AC1 失败回填 + 重试、AC2 AbortController/超时/停止、AC3 不重复发送。
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def _chat_js() -> str:
    with TestClient(app) as client:
        return client.get("/dashboard/static/chat.js").text


def test_send_uses_abort_controller_with_120s_timeout() -> None:
    """AC2：请求带 AbortController + 120 秒超时，超时后 abort 并清理定时器。"""
    js = _chat_js()
    assert "var CHAT_TIMEOUT_MS = 120000;" in js
    assert "new AbortController()" in js
    assert "signal: controller.signal" in js
    assert "controller.abort()" in js
    assert "window.clearTimeout(activeTimer);" in js


def test_failure_restores_original_text_without_overwriting_draft() -> None:
    """AC1：请求前记住原文；非 2xx 与网络异常两条路径都只在输入框为空时回填。"""
    js = _chat_js()
    assert "function restoreDraft(text)" in js
    assert "if (input && !input.value.trim()) input.value = text;" in js
    # 非 2xx 与网络异常各调用一次，且都在渲染错误前回填
    assert js.count("restoreDraft(text);") == 2
    assert "replaceMessageWithError(pending, '请求失败: ' + err.message, text)" in js


def test_busy_is_released_in_finally() -> None:
    """AC2/AC3：无论成功、失败、超时还是停止，busy 只在 finally 里统一释放。"""
    js = _chat_js()
    assert "setSendBusy(false);" in js
    finally_block = js.split(".finally(function () {", 1)[1].split("});", 1)[0]
    assert "setSendBusy(false);" in finally_block
    assert "window.clearTimeout(activeTimer);" in finally_block
    assert "activeController = null;" in finally_block


def test_retry_resends_original_message_only_once() -> None:
    """AC1/AC3：错误气泡的「重试」只发一次，点击即禁用且不自动重发。"""
    js = _chat_js()
    assert 'class="btn btn-ghost btn-sm chat-retry-btn chat-error-retry"' in js
    retry_block = js.split("function bindRetry", 1)[1].split(
        "function setRetryButtonsDisabled", 1
    )[0]
    assert "btn.setAttribute('data-consumed', '1');" in retry_block
    assert "btn.disabled = true;" in retry_block
    assert retry_block.count("sendMessage(retryText);") == 1
    # 发送开始时禁用所有未消费的重试按钮（在途禁用）
    assert "setRetryButtonsDisabled(true);" in js


def test_stop_waiting_is_explicit_and_never_renders_success() -> None:
    """AC2/AC3：超时/停止提示服务端可能仍在执行，且不进入成功渲染分支。"""
    js = _chat_js()
    assert "停止等待" in js
    assert "chat-stop-btn" in js
    assert "已停止等待；服务端可能仍在执行" in js
    assert "请求超时（超过 120 秒），已停止等待；服务端可能仍在执行。" in js
    stopped_block = js.split("function replaceMessageWithStopped", 1)[1].split(
        "function stopNotice", 1
    )[0]
    assert "replaceMessageWithError(bubble, text);" in stopped_block
    assert "replaceMessage(bubble, text);" not in stopped_block
    # 停止与超时两条分支都在成功渲染之前 return
    assert js.count("replaceMessageWithStopped(pending, stopNotice());") == 2


def test_stop_aborts_active_request() -> None:
    """AC2：点「停止等待」会 abort 当前请求，并由 finally 释放 busy。"""
    js = _chat_js()
    stop_block = js.split("function requestStop", 1)[1].split("function sendMessage", 1)[0]
    assert "stopReason = 'stop';" in stop_block
    assert "activeController.abort();" in stop_block
