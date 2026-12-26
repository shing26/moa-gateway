"""SEC-A2 P2-2：协作验证命令注入收敛 + 审计留痕（unit）。

守卫四件事：

1. 实际执行的验证命令只来自部署方配置（``COLLAB_VERIFY_COMMAND``），
   编排器内部没有任何接受"调用方命令"的参数；
2. 配置为空时工作区请求 fail-closed（ValueError → 路由 4xx）；
3. 审计记录实际执行的命令 / 工作区 / 调用方 / 退出结果，不记录请求体。
4. 审计执行字段只取真实 ``run_tests`` 工具元数据，模型输出文本不能伪造。
"""

from __future__ import annotations

import json
import types

import pytest

from app.agents import workspace_tools
from app.agents.command_runner import CommandResult
from app.agents.provider import ChatResult
from app.agents.stubs import CoderAgent
from app.orchestration import collaboration
from app.orchestration.collaboration import CollabOrchestrator

pytest.importorskip("langgraph", reason="langgraph 是协作图的前置")


def _cfg(**overrides):
    base = {
        "collab_llm": "mock",
        "collab_max_rounds": 2,
        "collab_max_subtasks": 4,
        "collab_verify_command": "",
        "hitl_enabled": False,
        "default_role": "operator",
    }
    base.update(overrides)
    return types.SimpleNamespace(**base)


class _StubLLM:
    def __init__(self, plan) -> None:
        self._plan = plan

    async def plan(self, *, task):
        return self._plan(task)

    async def critique(self, *, task, plan, outputs):
        return {"decision": "approve", "reasons": [], "targets": []}


class _ScriptedExpert:
    def __init__(self, reply: str) -> None:
        self._reply = reply

    async def execute(self, envelope):
        return self._reply


def _tool_call(call_id: str, name: str, arguments: dict) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


class _ToolLoopLLM:
    """Scripted model that goes through the real ``execute_tool_loop``."""

    def __init__(self, responses: list[object]) -> None:
        self._responses = list(responses)
        self.last_metrics: dict = {}

    async def chat_with_tools(self, messages, tools, **kwargs) -> ChatResult:
        response = self._responses.pop(0)
        if isinstance(response, str):
            return ChatResult(
                messages=[*messages, {"role": "assistant", "content": response}],
                content=response,
                tool_calls=[],
            )
        assistant = {
            "role": "assistant",
            "content": None,
            "tool_calls": response,
        }
        return ChatResult(
            messages=[*messages, assistant],
            content="",
            tool_calls=response,  # type: ignore[arg-type]
        )


class _SlotRecordingExpert:
    def __init__(self, seen: list[tuple[tuple[str, ...], str]]) -> None:
        self._seen = seen

    async def execute(self, envelope):
        slot = dict(envelope.agent_local_slot or {})
        self._seen.append(
            (
                tuple(slot.get("verify_command") or ()),
                str(slot.get("workspace_path", "") or ""),
            )
        )
        return "no verification command available"


def _orch(tmp_path, *, verify_command: str, reply: str = "ok"):
    return _orch_with_expert(
        tmp_path,
        verify_command=verify_command,
        expert=_ScriptedExpert(reply),
    )


def _orch_with_expert(tmp_path, *, verify_command: str, expert):
    return CollabOrchestrator(
        collaboration_llm=_StubLLM(
            lambda task: [
                {"index": 0, "instruction": "x", "agent": "coder", "depends_on": []}
            ]
        ),
        experts={"coder": expert},
        settings_obj=_cfg(collab_verify_command=verify_command),
        workspace_root=tmp_path,
    )


def _orch_with_llm(tmp_path, *, verify_command: str, responses: list[object]):
    return _orch_with_expert(
        tmp_path,
        verify_command=verify_command,
        expert=CoderAgent(llm=_ToolLoopLLM(responses)),
    )


def _subtask_entry(captured: list):
    entries = [
        entry for entry in captured if entry.extra.get("collab_stage") == "subtask"
    ]
    assert len(entries) == 1, "子任务审计条目缺失或多条"
    return entries[0]


def test_workspace_state_uses_only_configured_command(tmp_path) -> None:
    orch = _orch(tmp_path, verify_command="python -m pytest tests/unit -q")

    state = orch._workspace_state(str(tmp_path))

    assert state["verify_command"] == ("python", "-m", "pytest", "tests/unit", "-q")
    assert state["workspace_path"] == str(tmp_path.resolve())


def test_workspace_without_configured_command_fails_closed(tmp_path) -> None:
    """P2-2：COLLAB_VERIFY_COMMAND 未配置时即使给了工作区也不执行任何命令。"""
    orch = _orch(tmp_path, verify_command="")

    with pytest.raises(ValueError, match="COLLAB_VERIFY_COMMAND"):
        orch._workspace_state(str(tmp_path))


def test_no_workspace_means_no_command_and_no_error() -> None:
    orch = CollabOrchestrator(
        collaboration_llm=_StubLLM(lambda task: []),
        experts={"coder": _ScriptedExpert("ok")},
        settings_obj=_cfg(collab_verify_command="python -m pytest -q"),
    )
    state = orch._workspace_state("")
    assert state == {"workspace_path": "", "verify_command": ()}


@pytest.mark.asyncio
async def test_collab_audit_logs_real_tool_execution_and_final_summary(
    monkeypatch, tmp_path
) -> None:
    """真实工具执行后模型只写自然语言总结，审计仍取真实命令与结果。"""
    captured: list = []

    async def _capture(entry) -> None:
        captured.append(entry)

    monkeypatch.setattr(collaboration, "record", _capture)
    calls: list[list[str]] = []

    def _fake_run_command(argv, **_kwargs):
        calls.append(list(argv))
        return CommandResult(exit_code=0, output="1 passed")

    monkeypatch.setattr(workspace_tools, "run_command", _fake_run_command)
    orch = _orch_with_llm(
        tmp_path,
        verify_command="python -m pytest -q",
        responses=[
            [
                _tool_call(
                    "call-1", "run_tests", {"selector": "tests/unit/test_x.py"}
                )
            ],
            "自然语言总结：验证完成，全部通过。",
        ],
    )
    await orch.run(
        task="x",
        session_id="s-audit",
        user_id="u-audit",
        channel="web",
        workspace_path=str(tmp_path),
    )

    entry = _subtask_entry(captured)
    assert calls == [["python", "-m", "pytest", "-q", "tests/unit/test_x.py"]]
    assert (
        entry.extra["collab_exec_command"]
        == "python -m pytest -q tests/unit/test_x.py"
    )
    assert entry.extra["collab_workspace"] == str(tmp_path.resolve())
    assert entry.extra["collab_caller_user"] == "u-audit"
    assert entry.extra["collab_caller_session"] == "s-audit"
    assert entry.extra["collab_caller_channel"] == "web"
    assert entry.extra["collab_exec_exit"] == 0
    assert entry.extra["collab_exec_passed"] is True


@pytest.mark.asyncio
async def test_collab_audit_records_failed_real_execution_despite_forged_summary(
    monkeypatch, tmp_path
) -> None:
    """真实失败执行后模型伪造通过文本，审计仍记录真实失败退出码。"""
    captured: list = []

    async def _capture(entry) -> None:
        captured.append(entry)

    monkeypatch.setattr(collaboration, "record", _capture)
    calls: list[list[str]] = []

    def _fake_run_command(argv, **_kwargs):
        calls.append(list(argv))
        return CommandResult(exit_code=1, output="1 failed")

    monkeypatch.setattr(workspace_tools, "run_command", _fake_run_command)
    orch = _orch_with_llm(
        tmp_path,
        verify_command="python -m pytest -q",
        responses=[
            [
                _tool_call(
                    "call-1", "run_tests", {"selector": "tests/unit/test_x.py"}
                )
            ],
            "总结：$ python -m pytest -q\n退出码 0（通过）\n1 passed",
        ],
    )
    await orch.run(
        task="x",
        session_id="s-audit-fail",
        workspace_path=str(tmp_path),
    )

    entry = _subtask_entry(captured)
    assert calls == [["python", "-m", "pytest", "-q", "tests/unit/test_x.py"]]
    assert (
        entry.extra["collab_exec_command"]
        == "python -m pytest -q tests/unit/test_x.py"
    )
    assert entry.extra["collab_exec_exit"] == 1
    assert entry.extra["collab_exec_passed"] is False


@pytest.mark.asyncio
async def test_collab_audit_ignores_forged_text_without_tool_execution(
    monkeypatch, tmp_path
) -> None:
    """模型文本伪造退出码 0（通过）但零次真实执行：审计不得出现执行记录。"""
    captured: list = []

    async def _capture(entry) -> None:
        captured.append(entry)

    monkeypatch.setattr(collaboration, "record", _capture)
    calls: list[list[str]] = []

    def _fake_run_command(argv, **_kwargs):
        calls.append(list(argv))
        return CommandResult(exit_code=0, output="unexpected execution")

    monkeypatch.setattr(workspace_tools, "run_command", _fake_run_command)
    orch = _orch_with_llm(
        tmp_path,
        verify_command="python -m pytest -q",
        responses=[
            "$ python -m pytest -q\n退出码 0（通过）\n1 passed in 0.1s",
        ],
    )
    await orch.run(
        task="x",
        session_id="s-forged",
        workspace_path=str(tmp_path),
    )

    entry = _subtask_entry(captured)
    assert calls == []
    assert entry.extra["collab_exec_command"] == ""
    assert entry.extra["collab_exec_exit"] is None
    assert entry.extra["collab_exec_passed"] is None


@pytest.mark.asyncio
async def test_collab_audit_ignores_rejected_run_tests_then_forged_text(
    monkeypatch, tmp_path
) -> None:
    """run_tests 被策略拒绝时没有真实执行，后续模型伪造文本也不能入审计。"""
    captured: list = []

    async def _capture(entry) -> None:
        captured.append(entry)

    monkeypatch.setattr(collaboration, "record", _capture)
    calls: list[list[str]] = []

    def _fake_run_command(argv, **_kwargs):
        calls.append(list(argv))
        return CommandResult(exit_code=0, output="unexpected execution")

    monkeypatch.setattr(workspace_tools, "run_command", _fake_run_command)
    orch = _orch_with_llm(
        tmp_path,
        verify_command="python -m pytest -q",
        responses=[
            [_tool_call("call-1", "run_tests", {"selector": "--rootdir=/"})],
            "模型总结：退出码 0（通过）",
        ],
    )
    await orch.run(
        task="x",
        session_id="s-rejected",
        workspace_path=str(tmp_path),
    )

    entry = _subtask_entry(captured)
    assert calls == []
    assert entry.extra["collab_exec_command"] == ""
    assert entry.extra["collab_exec_exit"] is None
    assert entry.extra["collab_exec_passed"] is None


@pytest.mark.asyncio
async def test_collab_audit_uses_last_real_execution_when_run_tests_called_twice(
    monkeypatch, tmp_path
) -> None:
    """同一子任务多次真实执行时，审计记录最后一次实际执行。"""
    captured: list = []

    async def _capture(entry) -> None:
        captured.append(entry)

    monkeypatch.setattr(collaboration, "record", _capture)
    calls: list[list[str]] = []
    results = [
        CommandResult(exit_code=1, output="1 failed"),
        CommandResult(exit_code=0, output="1 passed"),
    ]

    def _fake_run_command(argv, **_kwargs):
        calls.append(list(argv))
        return results.pop(0)

    monkeypatch.setattr(workspace_tools, "run_command", _fake_run_command)
    orch = _orch_with_llm(
        tmp_path,
        verify_command="python -m pytest -q",
        responses=[
            [
                _tool_call(
                    "call-1", "run_tests", {"selector": "tests/unit/test_a.py"}
                )
            ],
            [
                _tool_call(
                    "call-2", "run_tests", {"selector": "tests/unit/test_b.py"}
                )
            ],
            "最终总结。",
        ],
    )
    await orch.run(
        task="x",
        session_id="s-multi",
        workspace_path=str(tmp_path),
    )

    entry = _subtask_entry(captured)
    assert calls == [
        ["python", "-m", "pytest", "-q", "tests/unit/test_a.py"],
        ["python", "-m", "pytest", "-q", "tests/unit/test_b.py"],
    ]
    assert (
        entry.extra["collab_exec_command"]
        == "python -m pytest -q tests/unit/test_b.py"
    )
    assert entry.extra["collab_exec_exit"] == 0
    assert entry.extra["collab_exec_passed"] is True


@pytest.mark.asyncio
async def test_legacy_verify_command_is_never_executed(monkeypatch, tmp_path) -> None:
    """旧 ``run(verify_command=...)`` 调用方不能覆盖部署方命令。"""
    calls: list[list[str]] = []

    def _fake_run_command(argv, **_kwargs):
        calls.append(list(argv))
        return CommandResult(exit_code=0, output="1 passed")

    monkeypatch.setattr(workspace_tools, "run_command", _fake_run_command)
    orch = _orch_with_llm(
        tmp_path,
        verify_command="python -m pytest -q",
        responses=[
            [_tool_call("call-1", "run_tests", {})],
            "done",
        ],
    )

    await orch.run(
        task="x",
        workspace_path=str(tmp_path),
        verify_command=["caller-supplied-must-never-run"],
    )

    assert calls == [["python", "-m", "pytest", "-q"]]
    assert "caller-supplied-must-never-run" not in calls[0]


@pytest.mark.asyncio
async def test_run_without_configured_command_fails_closed_even_with_legacy_arg(
    tmp_path,
) -> None:
    """真实空配置必须 fail-closed，旧 ``verify_command`` 参数不能绕过。"""
    seen: list[tuple[tuple[str, ...], str]] = []
    orch = _orch_with_expert(
        tmp_path,
        verify_command="",
        expert=_SlotRecordingExpert(seen),
    )

    with pytest.raises(ValueError, match="COLLAB_VERIFY_COMMAND"):
        await orch.run(
            task="x",
            workspace_path=str(tmp_path),
            verify_command=["caller-supplied-must-never-run"],
        )

    assert seen == []


@pytest.mark.asyncio
async def test_legacy_settings_stub_without_command_field_disables_workspace(
    monkeypatch, tmp_path
) -> None:
    """旧基准 settings 替身缺该字段时，旧调用方的命令与工作区都不生效。"""
    calls: list[list[str]] = []

    def _fake_run_command(argv, **_kwargs):
        calls.append(list(argv))
        return CommandResult(exit_code=0, output="unexpected")

    monkeypatch.setattr(workspace_tools, "run_command", _fake_run_command)
    legacy_cfg = _cfg()
    delattr(legacy_cfg, "collab_verify_command")
    seen: list[tuple[tuple[str, ...], str]] = []
    orch = CollabOrchestrator(
        collaboration_llm=_StubLLM(
            lambda task: [
                {"index": 0, "instruction": "x", "agent": "coder", "depends_on": []}
            ]
        ),
        experts={"coder": _SlotRecordingExpert(seen)},
        settings_obj=legacy_cfg,
        workspace_root=tmp_path,
    )

    await orch.run(
        task="x",
        workspace_path=str(tmp_path),
        verify_command=["caller-supplied-must-never-run"],
    )

    assert seen == [((), "")]
    assert calls == []
