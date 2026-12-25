"""SEC-A2 P2-2：协作验证命令注入收敛 + 审计留痕（unit）。

守卫三件事：

1. 实际执行的验证命令只来自部署方配置（``COLLAB_VERIFY_COMMAND``），
   编排器内部没有任何接受"调用方命令"的参数；
2. 配置为空时工作区请求 fail-closed（ValueError → 路由 4xx）；
3. 审计记录实际执行的命令 / 工作区 / 调用方 / 退出结果，不记录请求体。
"""

from __future__ import annotations

import types
from pathlib import Path

import pytest

from app.agents import workspace_tools
from app.agents.command_runner import CommandResult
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


class _ToolCallingExpert:
    def __init__(self, seen: list[tuple[tuple[str, ...], str]]) -> None:
        self._seen = seen

    async def execute(self, envelope):
        slot = dict(envelope.agent_local_slot or {})
        workspace = str(slot.get("workspace_path", "") or "")
        command = tuple(slot.get("verify_command") or ())
        self._seen.append((command, workspace))
        if not workspace or not command:
            return "no verification command available"
        registry = workspace_tools.build_toolset(
            workspace=Path(workspace),
            verify_command=command,
            names=("run_tests",),
        )
        tool = registry.get("run_tests")
        assert tool is not None
        return await tool.handler(selector="")


def _orch(tmp_path, *, verify_command: str, reply: str = "ok"):
    return CollabOrchestrator(
        collaboration_llm=_StubLLM(
            lambda task: [
                {"index": 0, "instruction": "x", "agent": "coder", "depends_on": []}
            ]
        ),
        experts={"coder": _ScriptedExpert(reply)},
        settings_obj=_cfg(collab_verify_command=verify_command),
        workspace_root=tmp_path,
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
async def test_collab_audit_logs_the_executed_command(monkeypatch, tmp_path) -> None:
    """审计必须记录实际执行的命令、工作区、调用方与退出/结果。"""
    captured: list = []

    async def _capture(entry) -> None:
        captured.append(entry)

    monkeypatch.setattr(collaboration, "record", _capture)

    orch = _orch(
        tmp_path,
        verify_command="python -m pytest -q",
        reply="$ python -m pytest -q\n退出码 0（通过）\n1 passed in 0.1s",
    )
    await orch.run(
        task="x",
        session_id="s-audit",
        user_id="u-audit",
        channel="web",
        workspace_path=str(tmp_path),
    )

    subtask_entries = [
        entry for entry in captured if entry.extra.get("collab_stage") == "subtask"
    ]
    assert subtask_entries, "子任务审计条目缺失"
    entry = subtask_entries[0]
    assert entry.extra["collab_exec_command"] == "python -m pytest -q"
    assert entry.extra["collab_workspace"] == str(tmp_path.resolve())
    assert entry.extra["collab_caller_user"] == "u-audit"
    assert entry.extra["collab_caller_session"] == "s-audit"
    assert entry.extra["collab_caller_channel"] == "web"
    assert entry.extra["collab_exec_exit"] == 0
    assert entry.extra["collab_exec_passed"] is True


@pytest.mark.asyncio
async def test_collab_audit_records_failed_command_result(monkeypatch, tmp_path) -> None:
    captured: list = []

    async def _capture(entry) -> None:
        captured.append(entry)

    monkeypatch.setattr(collaboration, "record", _capture)

    orch = _orch(
        tmp_path,
        verify_command="python -m pytest -q",
        reply="$ python -m pytest -q\n退出码 1（未通过）\n1 failed",
    )
    await orch.run(
        task="x",
        session_id="s-audit-fail",
        workspace_path=str(tmp_path),
    )

    subtask_entries = [
        entry for entry in captured if entry.extra.get("collab_stage") == "subtask"
    ]
    entry = subtask_entries[0]
    assert entry.extra["collab_exec_exit"] == 1
    assert entry.extra["collab_exec_passed"] is False


@pytest.mark.asyncio
async def test_legacy_verify_command_is_never_executed(monkeypatch, tmp_path) -> None:
    """旧 ``run(verify_command=...)`` 调用方不能覆盖部署方命令。"""
    calls: list[list[str]] = []

    def _fake_run_command(argv, **_kwargs):
        calls.append(list(argv))
        return CommandResult(exit_code=0, output="1 passed")

    monkeypatch.setattr(workspace_tools, "run_command", _fake_run_command)
    seen: list[tuple[tuple[str, ...], str]] = []
    orch = _orch_with_expert(
        tmp_path,
        verify_command="python -m pytest -q",
        expert=_ToolCallingExpert(seen),
    )

    await orch.run(
        task="x",
        workspace_path=str(tmp_path),
        verify_command=["caller-supplied-must-never-run"],
    )

    assert seen[0][0] == ("python", "-m", "pytest", "-q")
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
        expert=_ToolCallingExpert(seen),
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
        experts={"coder": _ToolCallingExpert(seen)},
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
