"""B22-WD 任务闭环演示：脚本化 mock LLM 驱动真实工作区工具集（Q2=A + Q3=A）。

一条命令、零网络、零 token：

    uv run python scripts/b22_warden_task_demo.py \
        --goal "fix add() in calc.py" --out <tmpdir>

在临时 git 仓库里用**脚本化 mock LLM**（固定步骤序列）驱动真实工具集
（``app/agents/workspace_tools.py`` 的 read_file / replace_in_file / run_tests），
逐步打印「读文件 → 改文件 → 跑验证 → 等待人工审批（卡在人批）」四段；最后停在
等待人工审批处，不建真 PR、不推送、不调用任何真实审批/合并接口。

输出始终标注「脚本化演示，非真实模型决策」；本脚本不读写远端、不读/打印 .env。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.agents.provider import ChatResult  # noqa: E402
from app.redact import redact, redact_value  # noqa: E402
from apps.code_review_pipeline.delivery.adapters.production_agent import (  # noqa: E402
    ProductionImplementer,
)

DISCLAIMER = "脚本化演示，非真实模型决策"
NO_REMOTE_NOTE = "零网络、零 token；未建 PR、未推送、未调用真实审批/合并接口"
STAGES = ("读文件", "改文件", "跑验证", "等待人工审批")


def _git(args: list[str], cwd: Path) -> str:
    return subprocess.run(  # noqa: S603
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout.strip()


def build_repo(tmp: Path) -> Path:
    """临时仓库：calc.py 的 add() 误写成 a - b，test_calc.py 断言 2 + 3 == 5。"""
    repo = tmp / "repo"
    repo.mkdir()
    _git(["init", "-q"], repo)
    _git(["config", "user.email", "demo@example.invalid"], repo)
    _git(["config", "user.name", "B22 Demo"], repo)
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _git(["add", "."], repo)
    _git(["commit", "-q", "-m", "init"], repo)
    return repo


def _tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


class ScriptedLLM:
    """固定步骤序列的 mock LLM：不读/不推断任务，只按脚本发起真实工具调用。"""

    def __init__(self) -> None:
        self.last_metrics = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cost_usd": 0.0,
            "llm_latency_ms": 0.0,
        }
        self.turn = 0
        self.tools_seen: list[str] = []
        self._script: list[Any] = [
            [("read_file", {"path": "calc.py"})],
            [
                (
                    "replace_in_file",
                    {
                        "path": "calc.py",
                        "old": "return a - b",
                        "new": "return a + b",
                    },
                )
            ],
            [("run_tests", {"selector": "test_calc.py"})],
            "已修复 add()：把 a - b 改为 a + b，并通过 test_calc.py 验证。",
        ]

    async def chat_with_tools(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], **kwargs: Any
    ) -> ChatResult:
        self.tools_seen = [
            str((item.get("function") or {}).get("name", "")) for item in tools
        ]
        response = self._script[self.turn]
        self.turn += 1
        if isinstance(response, str):
            return ChatResult(
                messages=[*messages, {"role": "assistant", "content": response}],
                content=response,
                tool_calls=[],
            )
        calls = [
            _tool_call(f"scripted-{self.turn}-{index}", name, arguments)
            for index, (name, arguments) in enumerate(response, start=1)
        ]
        assistant = {"role": "assistant", "content": None, "tool_calls": calls}
        return ChatResult(
            messages=[*messages, assistant],
            content="",
            tool_calls=calls,  # type: ignore[arg-type]
        )


def _fmt_arguments(arguments: dict[str, Any]) -> str:
    safe = redact_value(arguments)
    return json.dumps(safe, ensure_ascii=False, sort_keys=True)


def _fmt_observation(observation: str, limit: int = 1200) -> str:
    text = redact(str(observation or ""))
    if len(text) > limit:
        text = text[:limit] + f"…（截断，原长 {len(text)} 字符）"
    return text


def _stage_of(step: Any) -> str | None:
    if step.action != "call_tool":
        return None
    if step.tool == "read_file":
        return STAGES[0]
    if step.tool in {"write_file", "replace_in_file"}:
        return STAGES[1]
    if step.tool == "run_tests":
        return STAGES[2]
    return "其他工具"


def _print_step(step: Any) -> None:
    print(
        f"- step #{step.index} · {step.action} · tool={step.tool} · "
        f"outcome={step.outcome or '—'} · elapsed_ms={step.elapsed_ms:.1f}"
    )
    print(f"  arguments: {_fmt_arguments(dict(step.arguments))}")
    print(f"  observation: {_fmt_observation(step.observation)}")


def _gates() -> list[dict[str, str]]:
    """只展示现有审批门名称/状态/来源；不新增、不绕过、不写任何决定。"""
    return [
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="B22-WD 任务闭环演示（脚本化 mock LLM 驱动真实工具集，零网络）"
    )
    parser.add_argument(
        "--goal", default="fix add() in calc.py", help="展示用的任务描述（不做真实模型决策）"
    )
    parser.add_argument("--out", default="", help="可选：写入演示产物 JSON 的目录")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    print(f"=== Warden 任务闭环演示 · {DISCLAIMER} ===")
    print(f"任务目标（--goal）：{redact(args.goal)}")
    print(
        "说明：脚本化 mock LLM（固定步骤序列）驱动真实工作区工具集；"
        f"固定演示场景为 calc.py 的 add() 把 a - b 改为 a + b；{NO_REMOTE_NOTE}。"
    )
    print()

    with tempfile.TemporaryDirectory(prefix="b22-warden-demo-") as raw:
        repo = build_repo(Path(raw))
        verify_command = (sys.executable, "-m", "pytest", "-q")
        llm = ScriptedLLM()
        implementer = ProductionImplementer(llm=llm, verify_command=verify_command)
        attempt = asyncio.run(
            implementer.run(
                workspace=repo,
                goal=args.goal,
                feedback="",
                max_steps=8,
                max_tokens=100_000,
            )
        )

        by_stage: dict[str, list[Any]] = {name: [] for name in STAGES}
        other_steps: list[Any] = []
        finish_steps: list[Any] = []
        for step in attempt.steps:
            stage = _stage_of(step)
            if stage is None:
                finish_steps.append(step)
            elif stage in by_stage:
                by_stage[stage].append(step)
            else:
                other_steps.append(step)

        for index, stage in enumerate(STAGES[:3], start=1):
            print(f"【{index}/4 {stage}】")
            steps = by_stage[stage]
            if not steps:
                print(f"- 未记录（脚本化步骤序列未产生 {stage} 阶段的真实 step）")
            for step in steps:
                _print_step(step)
            print()

        run_tests_steps = by_stage["跑验证"]
        verification_passed = any(
            "退出码 0" in str(step.observation) for step in run_tests_steps
        )
        if run_tests_steps:
            print(
                "验证结论："
                + ("通过（来自真实 run_tests step 的退出码 0）" if verification_passed else "未通过（见上方 observation）")
            )
            print()

        print("【4/4 等待人工审批（卡在人批）】")
        print(f"- {DISCLAIMER}：以下只展示现有审批门名称/状态/来源，不新增按钮、不写 decision、不伪造审批")
        for gate in _gates():
            print(f"- 审批门：{gate['name']} · 状态：{gate['status']} · 来源：{gate['source']}")
        print("- 本演示停在等待人工审批，未执行推送；未创建 PR、未推送、未调用任何真实审批或合并接口。")
        if finish_steps:
            finish = finish_steps[-1]
            print(f"- 模型收尾（finish step）：{_fmt_observation(finish.observation)}")
        print()

        expected_tools = {"read_file", "replace_in_file", "run_tests"}
        actual_tools = {
            step.tool for step in attempt.steps if step.action == "call_tool"
        }
        missing = sorted(expected_tools - actual_tools)
        print(f"mock LLM 看到的真实工具 schema：{', '.join(llm.tools_seen)}")
        print(f"attempt.status={attempt.status} · steps={len(attempt.steps)} · 缺失阶段工具={missing or '无'}")

        if args.out:
            out_dir = Path(args.out)
            out_dir.mkdir(parents=True, exist_ok=True)
            artifact = {
                "demo": True,
                "disclaimer": DISCLAIMER,
                "note": NO_REMOTE_NOTE,
                "goal": redact(args.goal),
                "attempt": redact_value(attempt.to_dict()),
                "stages": {
                    stage: [step.index for step in by_stage[stage]] for stage in STAGES[:3]
                },
                "verification_passed": verification_passed,
                "approval_gates": _gates(),
                "landed_at": "等待人工审批，未执行推送",
            }
            out_path = out_dir / "b22-demo.json"
            out_path.write_text(
                json.dumps(artifact, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            print(f"演示产物已写入：{out_path}")

        ok = (
            attempt.status == "completed"
            and not missing
            and verification_passed
        )
        print()
        print(f"结果：{'通过' if ok else '未通过'}（{DISCLAIMER}；{NO_REMOTE_NOTE}）")
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
