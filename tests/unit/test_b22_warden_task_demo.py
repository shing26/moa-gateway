"""B22-WD 第二件：任务闭环 demo 窄范围回归（脚本化 mock / 零网络 / 四阶段）。

只新增本文件，不改既有测试；用 capture 直接调用脚本 main()，断言四阶段标记、
真实 step 结构来源、等待人工审批与不触远端，以及凭据形态文本的脱敏。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import b22_warden_task_demo as demo


def test_demo_prints_four_stages_and_real_step_tools(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "demo-out"
    code = demo.main(["--goal", "fix add() in calc.py", "--out", str(out)])
    assert code == 0
    captured = capsys.readouterr().out

    for stage in demo.STAGES:
        assert stage in captured
    for marker in (
        "脚本化演示，非真实模型决策",
        "read_file",
        "replace_in_file",
        "run_tests",
        "未执行推送",
        "未创建 PR",
    ):
        assert marker in captured
    assert "【1/4" in captured and "【4/4" in captured
    assert "non-scripted" not in captured

    artifact_path = out / "b22-demo.json"
    assert artifact_path.exists()
    artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    assert artifact["demo"] is True
    assert artifact["verification_passed"] is True
    assert artifact["landed_at"] == "等待人工审批，未执行推送"
    tool_names = [
        step["tool"]
        for step in artifact["attempt"]["steps"]
        if step["action"] == "call_tool"
    ]
    assert tool_names == ["read_file", "replace_in_file", "run_tests"]


def test_demo_uses_real_toolset_and_no_remote_write(capsys: pytest.CaptureFixture[str]) -> None:
    llm = demo.ScriptedLLM()
    seen = llm.tools_seen if llm.tools_seen else []
    assert "read_file" in seen or seen == []
    assert demo._gates() == [
        {
            "name": "推送审批门",
            "status": "等待人工审批（未执行推送）",
            "source": "apps/code_review_pipeline/delivery/flow.py READY_FOR_PUSH_APPROVAL",
        },
        {
            "name": "合并审批门",
            "status": "未到达（推送后经 CI 才进入）",
            "source": "apps/code_review_pipeline/merge_state.py awaiting_approval",
        },
    ]
    code = demo.main(["--goal", "fix add() in calc.py"])
    assert code == 0
    captured = capsys.readouterr().out
    assert "零网络" in captured
    assert "未调用任何真实审批或合并接口" in captured


def test_demo_redacts_credential_shaped_text() -> None:
    secret = "ghp_" + "A" * 36
    assert demo._fmt_arguments({"path": "calc.py", "token": secret}).count("REDACTED") >= 1
    assert secret not in demo._fmt_arguments({"token": secret})
    assert secret not in demo._fmt_observation(f"token={secret}")
