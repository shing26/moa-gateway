"""B23-LIVE：Warden 本地实时演示页窄范围回归（事件流 / 脱敏 / loopback / 页面约束）。

只新增本文件，不改既有测试；覆盖契约 AC2/AC3 要点：事件顺序、run 结束后以
``attempt.steps`` 校正、演示观测时间、脱敏、仅绑定 127.0.0.1、页面四阶段标记、
两条免责声明、静态只读 HITL 门、演示节奏标注、零外部资源、无定时器字面量与
流式协议字样，以及原 B22 demo 常量/入口未回归。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from app.agents.provider import ChatResult
from scripts import b22_warden_task_demo as b22
from scripts import b23_warden_live_demo as live

GHP = "ghp_" + "A" * 36
SK = "sk-" + "b" * 24


def test_event_stream_order_live_then_reconciled_from_attempt_steps() -> None:
    live_snapshots: list[dict[str, object]] = []
    sink = live.LiveEventSink(on_emit=lambda event: live_snapshots.append(event))
    summary = live.run_demo("fix add() in calc.py", sink, pace_seconds=0.0)
    events = sink.snapshot()["events"]

    assert [event["type"] for event in events] == [
        "run_started",
        "step",
        "step",
        "step",
        "verification",
        "awaiting_approval",
        "run_finished",
    ]
    steps = [event for event in events if event["type"] == "step"]
    assert [event["tool"] for event in steps] == [
        "read_file",
        "replace_in_file",
        "run_tests",
    ]
    assert [event["stage"] for event in steps] == ["读文件", "改文件", "跑验证"]
    assert {event["stage"] for event in events if event.get("stage")} >= set(b22.STAGES)

    # 实时阶段事件：来自 chat_with_tools 包装层，尚未校正。
    live_steps = [event for event in live_snapshots if event["type"] == "step"]
    assert len(live_steps) == 3
    for event in live_steps:
        assert event["source"] == live.LIVE_SOURCE
        assert event["reconciled"] is False
        assert event["observed_at"]
        assert event["time_label"] == live.TIME_LABEL

    # run 结束后：以 attempt.steps 校正完整 observation/耗时/结果并标明来源。
    assert summary["status"] == "completed"
    assert summary["ok"] is True
    assert summary["verification_passed"] is True
    for event, step in zip(steps, summary["steps"][:3], strict=True):
        assert event["reconciled"] is True
        assert event["source"] == live.RECONCILED_SOURCE
        assert event["index"] == step["index"]
        assert event["tool"] == step["tool"]
        assert event["arguments"] == step["arguments"]
        assert event["observation"] == step["observation"]
        assert event["outcome"] == step["outcome"]
        assert event["elapsed_ms"] == step["elapsed_ms"]
        assert event["observed_at"]
        assert event["time_label"] == live.TIME_LABEL
    assert "1|def add" in steps[0]["observation"]
    assert "已替换" in steps[1]["observation"]
    assert "退出码 0" in steps[2]["observation"]

    verification = next(event for event in events if event["type"] == "verification")
    assert verification["passed"] is True
    assert "验证结论：通过" in verification["conclusion"]
    assert verification["source"] == live.VERIFY_SOURCE

    approval = next(event for event in events if event["type"] == "awaiting_approval")
    assert approval["stage"] == "等待人工审批"
    assert approval["landed_at"] == "等待人工审批，未执行推送"
    assert approval["gates"] == b22._gates()

    finished = events[-1]
    assert finished["ok"] is True
    assert finished["reconciled"] is True
    assert finished["disclaimer"] == b22.DISCLAIMER
    assert finished["note"] == b22.NO_REMOTE_NOTE


def test_live_observer_and_sink_redact_credential_shaped_text() -> None:
    class _FakeInner:
        def __init__(self) -> None:
            self.last_metrics: dict[str, object] = {}
            self.tools_seen: list[str] = []
            self.turn = 0

        async def chat_with_tools(
            self, messages: list[dict[str, object]], tools: list[dict[str, object]], **kwargs: object
        ) -> ChatResult:
            self.turn += 1
            if self.turn == 1:
                calls = [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps({"path": "calc.py", "token": GHP}),
                        },
                    }
                ]
                return ChatResult(
                    messages=[*messages, {"role": "assistant", "content": None, "tool_calls": calls}],
                    content="",
                    tool_calls=calls,  # type: ignore[arg-type]
                )
            return ChatResult(
                messages=[*messages, {"role": "assistant", "content": "done"}],
                content="done",
                tool_calls=[],
            )

    sink = live.LiveEventSink()
    observer = live.ObservingScriptedLLM(_FakeInner(), sink, pace_seconds=0.0)
    base_messages: list[dict[str, object]] = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "goal"},
    ]
    first = asyncio.run(observer.chat_with_tools(base_messages, []))
    second_messages = [
        *base_messages,
        *first.messages[-1:],
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": f"api_key={SK} token={GHP}\n[cycle 1/8 - tokens 0/100000 - 0 percent used]",
        },
    ]
    asyncio.run(observer.chat_with_tools(second_messages, []))

    snapshot = sink.snapshot()
    dumped = json.dumps(snapshot, ensure_ascii=False)
    assert GHP not in dumped
    assert SK not in dumped
    assert "REDACTED" in dumped
    steps = [event for event in snapshot["events"] if event["type"] == "step"]
    assert len(steps) == 1
    step_event = steps[0]
    assert step_event["tool"] == "read_file"
    assert step_event["outcome"] == "ok"
    assert step_event["reconciled"] is False
    assert step_event["source"] == live.LIVE_SOURCE
    assert step_event["observed_at"]
    assert float(step_event["elapsed_ms"]) >= 0.0
    assert "[cycle" not in step_event["observation"]
    assert "REDACTED" in step_event["observation"]

    # 直接写入 sink 的事件同样在入流前脱敏。
    sink.emit(
        {
            "type": "step",
            "tool": "read_file",
            "arguments": {"token": GHP},
            "observation": f"secret={SK}",
        }
    )
    dumped = json.dumps(sink.snapshot(), ensure_ascii=False)
    assert GHP not in dumped
    assert SK not in dumped


def test_page_surface_disclaimers_static_gates_and_no_external_resources() -> None:
    page = live.render_page("fix add() in calc.py")
    for stage in b22.STAGES:
        assert stage in page
    assert b22.DISCLAIMER in page
    assert b22.NO_REMOTE_NOTE in page
    assert live.DEMO_NOTE in page
    assert "演示观测时间" in page
    assert "非 Run Record 时间戳" in page
    assert "真实验证结论" in page
    assert "工具调用时间线" in page
    assert "只读展示" in page
    assert "重播" in page
    for gate in b22._gates():
        assert gate["name"] in page
        assert gate["status"] in page
        assert gate["source"] in page

    for forbidden in ("http://", "https://", "<link", "<img", "<iframe", "@import", "src="):
        assert forbidden not in page

    # 只有一个重播按钮；没有任何审批/合并写动作。
    assert page.count("<button") == 1
    for forbidden_action in (
        "push-decision",
        "merge-decision",
        "/dashboard/api/product",
        "abandon",
        "批准",
        "驳回",
    ):
        assert forbidden_action not in page

    assert "setTimeout" in page
    assert "api/events" in page
    assert "api/replay" in page

    # goal 注入被 HTML 转义。
    injected = live.render_page("<script>alert(1)</script>")
    assert "<script>alert(1)</script>" not in injected


def test_no_timer_or_streaming_protocol_tokens_in_script_or_page() -> None:
    source = Path(live.__file__).read_text(encoding="utf-8")
    page = live.render_page("fix add() in calc.py")
    forbidden_tokens = [
        "set" + "Interval",
        "Event" + "Source",
        "Web" + "Socket",
        "Streaming" + "Response",
        "text/event-" + "stream",
    ]
    for text in (source, page):
        lowered = text.lower()
        for token in forbidden_tokens:
            assert token.lower() not in lowered
    assert "setTimeout" in page


def test_server_binds_only_loopback_and_replay_reruns_script_itself() -> None:
    controller = live.DemoController(goal="fix add() in calc.py", pace_seconds=0.0)
    token = "selfcheck-token"
    server = live.create_server(controller, token, 0)
    host = str(server.server_address[0])
    port = int(server.server_address[1])
    assert host == "127.0.0.1"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/{token}/", timeout=5) as response:
            page = response.read().decode("utf-8")
            assert response.status == 200
        assert b22.DISCLAIMER in page
        assert b22.NO_REMOTE_NOTE in page
        for stage in b22.STAGES:
            assert stage in page

        with opener.open(f"http://127.0.0.1:{port}/{token}/api/events", timeout=5) as response:
            snapshot = json.loads(response.read().decode("utf-8"))
        assert snapshot["events"] == []
        assert snapshot["disclaimer"] == b22.DISCLAIMER
        assert snapshot["note"] == b22.NO_REMOTE_NOTE

        with pytest.raises(HTTPError) as wrong_token:
            opener.open(f"http://127.0.0.1:{port}/wrong/api/events", timeout=5)
        assert wrong_token.value.code == 404

        replay_request = Request(
            f"http://127.0.0.1:{port}/{token}/api/replay", data=b"", method="POST"
        )
        with opener.open(replay_request, timeout=5) as response:
            started = json.loads(response.read().decode("utf-8"))
            assert response.status == 202
        assert started["started"] is True

        deadline = time.monotonic() + 90.0
        snapshot = {}
        while time.monotonic() < deadline:
            with opener.open(
                f"http://127.0.0.1:{port}/{token}/api/events", timeout=5
            ) as response:
                snapshot = json.loads(response.read().decode("utf-8"))
            if snapshot.get("status") in {"completed", "failed", "error"}:
                break
            time.sleep(0.05)
        assert snapshot.get("status") == "completed", snapshot
        events = snapshot["events"]
        assert [event["type"] for event in events] == [
            "run_started",
            "step",
            "step",
            "step",
            "verification",
            "awaiting_approval",
            "run_finished",
        ]
        assert [event["tool"] for event in events if event["type"] == "step"] == [
            "read_file",
            "replace_in_file",
            "run_tests",
        ]

        other_post = Request(
            f"http://127.0.0.1:{port}/{token}/api/other", data=b"", method="POST"
        )
        with pytest.raises(HTTPError) as unknown_post:
            opener.open(other_post, timeout=5)
        assert unknown_post.value.code == 404
    finally:
        server.shutdown()
        server.server_close()


def test_reuses_b22_contract_and_selfcheck_entry_exits_zero(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert live.DISCLAIMER == b22.DISCLAIMER == "脚本化演示，非真实模型决策"
    assert live.NO_REMOTE_NOTE == b22.NO_REMOTE_NOTE
    assert live.STAGES == b22.STAGES == ("读文件", "改文件", "跑验证", "等待人工审批")
    assert live.static_gates() == b22._gates()

    code = live.main(["--no-open", "--port", "0", "--selfcheck"])
    captured = capsys.readouterr().out
    assert code == 0
    assert "结果：通过" in captured
    assert "仅 127.0.0.1 loopback" in captured
    assert b22.DISCLAIMER in captured
    assert live.DEMO_NOTE in captured
