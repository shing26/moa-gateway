"""WD-LG-1: Warden FSM vs 10-node LangGraph parity + HITL interrupt/resume demo.

One command, local deterministic profile, zero network / zero tokens / zero
external quota:

    uv run --extra langgraph python scripts/wd_lg1_warden_demo.py

Writes evidence into ``docs/acceptance/wd-lg-1-20261223/``:
  - ``parity_report.json``: field-by-field comparison (run record, audits,
    approval points) for approve, reject, and verify-failure revision branches.
  - ``restart_probe.json``: measured checkpoint persistence across processes
    for both InMemorySaver and SQLite.
  - ``demo.log``: this command's stdout.

This is a comparison/demo harness. ``DeliveryFlow`` remains the authoritative
Warden FSM; no product route, CLI, or dependency is changed.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apps.code_review_pipeline.change.bundle import ChangeBundle  # noqa: E402
from apps.code_review_pipeline.change.pipeline import ChangeApproval  # noqa: E402
from apps.code_review_pipeline.change.refs import PullRequestRef  # noqa: E402
from apps.code_review_pipeline.delivery.flow import DeliveryFlow  # noqa: E402
from apps.code_review_pipeline.delivery.langgraph_flow import (  # noqa: E402
    NODE_NAMES,
    WardenLangGraphFlow,
)
from apps.code_review_pipeline.delivery.models import (  # noqa: E402
    AgentAttempt,
    AgentStep,
    DeliveryPolicy,
    DeliveryRequest,
    DeliveryRun,
    DeliveryRunState,
    DeliveryUsage,
    PushOutcome,
    VerificationEvidence,
)
from apps.code_review_pipeline.delivery.ports import (  # noqa: E402
    ChangePreparation,
    PreparationStatus,
)
from apps.code_review_pipeline.delivery.state import assert_transition  # noqa: E402

EVIDENCE_DIR = ROOT / "docs" / "acceptance" / "wd-lg-1-20261223"
DISCLAIMER = "确定性对拍演示，非真实模型决策；零网络、零 token、不推送、不调用真实审批/合并接口"


def _clock() -> datetime:
    return datetime(2026, 12, 23, 14, 20, 0, tzinfo=UTC)


def _request(trace_id: str) -> DeliveryRequest:
    return DeliveryRequest(
        trace_id=trace_id,
        repo="owner/name",
        base_sha="a" * 40,
        base_branch="main",
        branch="moa/wd-lg-1",
        goal="fix add() in calc.py",
        title="fix: correct add",
        body="body",
    )


def _attempt() -> AgentAttempt:
    return AgentAttempt(
        role="implementer",
        status="completed",
        summary="changed calc.py: a - b -> a + b",
        stop_reason="finished",
        usage=DeliveryUsage(
            llm_calls=1,
            prompt_tokens=100,
            completion_tokens=20,
            cost_usd=0.001,
            llm_latency_ms=10.0,
        ),
        steps=(
            AgentStep(
                index=1,
                action="call_tool",
                tool="read_file",
                arguments={"path": "calc.py"},
                observation="def add(a, b): return a - b",
                outcome="ok",
                elapsed_ms=1.0,
            ),
            AgentStep(
                index=2,
                action="call_tool",
                tool="replace_in_file",
                arguments={"path": "calc.py", "old": "a - b", "new": "a + b"},
                observation="replaced",
                outcome="ok",
                elapsed_ms=2.0,
            ),
            AgentStep(
                index=3,
                action="call_tool",
                tool="run_tests",
                arguments={"selector": "test_calc.py"},
                observation="1 passed",
                outcome="ok",
                elapsed_ms=3.0,
            ),
        ),
    )


def _verification() -> VerificationEvidence:
    return VerificationEvidence(
        command=("python", "-m", "pytest", "-q", "test_calc.py"),
        exit_code=0,
        output_hash=hashlib.sha256(b"1 passed").hexdigest(),
        output_excerpt="1 passed",
    )


def _bundle(trace_id: str) -> ChangeBundle:
    patch = "diff --git a/calc.py b/calc.py\n"
    return ChangeBundle(
        base_sha="a" * 40,
        branch=f"moa/wd-lg-1-{trace_id}",
        title="fix: correct add",
        body="body",
        files=(),
        patch=patch,
        patch_hash=hashlib.sha256(patch.encode()).hexdigest(),
        verify_command=("python", "-m", "pytest", "-q", "test_calc.py"),
        verify_exit_code=0,
        verify_output="1 passed",
        model="deterministic-stub",
        trace_id=trace_id,
    )


class ScriptedImplementer:
    def __init__(self, attempts: list[AgentAttempt]) -> None:
        self._attempts = list(attempts)
        self.feedback: list[str] = []
        self.calls = 0

    async def run(
        self,
        *,
        workspace: Path,
        goal: str,
        feedback: str,
        max_steps: int,
        max_tokens: int,
    ) -> AgentAttempt:
        self.feedback.append(feedback)
        self.calls += 1
        return self._attempts.pop(0)


class ScriptedPreparer:
    def __init__(self, results: list[ChangePreparation]) -> None:
        self._results = list(results)
        self.calls = 0

    async def prepare(
        self,
        *,
        workspace: Path,
        request: DeliveryRequest,
        policy: DeliveryPolicy,
    ) -> ChangePreparation:
        self.calls += 1
        return self._results.pop(0)


class ScriptedApproval:
    def __init__(self, approval: ChangeApproval | None) -> None:
        self._approval = approval
        self.bundles: list[ChangeBundle] = []
        self.points: list[dict[str, str]] = []

    async def request(
        self,
        *,
        run_id: str,
        bundle: ChangeBundle,
    ) -> ChangeApproval | None:
        self.bundles.append(bundle)
        self.points.append(
            {
                "run_id": run_id,
                "trace_id": bundle.trace_id,
                "bundle_hash": bundle.bundle_hash,
            }
        )
        return self._approval


class ScriptedPublisher:
    def __init__(self) -> None:
        self.calls = 0

    async def publish(
        self,
        *,
        workspace: Path,
        bundle: ChangeBundle,
        approval: ChangeApproval,
    ) -> PushOutcome:
        self.calls += 1
        return PushOutcome(
            branch=bundle.branch,
            commit_sha="b" * 40,
            pull_request=PullRequestRef(
                number=9,
                url="https://example.invalid/pr/9",
                head_sha="b" * 40,
            ),
        )


class RecordingRecorder:
    def __init__(self) -> None:
        self.runs: list[DeliveryRun] = []

    async def save(self, run: DeliveryRun) -> None:
        self.runs.append(run)


class RecordingAudit:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    async def record(
        self,
        *,
        run: DeliveryRun,
        previous: DeliveryRunState | None,
        current: DeliveryRunState,
        detail: dict[str, object],
    ) -> None:
        if previous is not None and previous != current.value:
            assert_transition(
                DeliveryRunState(previous),
                current,
            )
        self.entries.append(
            {
                "previous": previous.value if previous else None,
                "current": current.value,
                "detail": dict(detail),
            }
        )


def _policy() -> DeliveryPolicy:
    return DeliveryPolicy(
        verify_command=("python", "-m", "pytest", "-q", "test_calc.py")
    )


def _approval_for(trace_id: str, bundle: ChangeBundle) -> ChangeApproval:
    return ChangeApproval(
        approver="alice",
        trace_id=trace_id,
        bundle_hash=bundle.bundle_hash,
        run_id="dlv-wd-lg-1",
        channel="terminal",
        identity_verified=False,
        operator_login="",
        gate="allowlist",
    )


def _resume_payload(approval: ChangeApproval) -> dict[str, Any]:
    return {
        "decision": "approve",
        "approver": approval.approver,
        "trace_id": approval.trace_id,
        "bundle_hash": approval.bundle_hash,
        "run_id": approval.run_id,
        "channel": approval.channel,
        "identity_verified": approval.identity_verified,
        "operator_login": approval.operator_login,
        "gate": approval.gate,
    }


def _diff(left: Any, right: Any, path: str = "$") -> list[dict[str, Any]]:
    if type(left) is not type(right):
        return [{"path": path, "fsm": left, "langgraph": right}]
    if isinstance(left, dict):
        diffs: list[dict[str, Any]] = []
        for key in sorted(set(left) | set(right)):
            diffs.extend(
                _diff(
                    left.get(key),
                    right.get(key),
                    f"{path}.{key}",
                )
            )
        return diffs
    if isinstance(left, (list, tuple)):
        if len(left) != len(right):
            return [{"path": path, "fsm": left, "langgraph": right}]
        diffs = []
        for index, (a_item, b_item) in enumerate(zip(left, right, strict=True)):
            diffs.extend(_diff(a_item, b_item, f"{path}[{index}]"))
        return diffs
    if left != right:
        return [{"path": path, "fsm": left, "langgraph": right}]
    return []


async def _scenario(
    *,
    name: str,
    trace_id: str,
    decision: str,
    with_revision: bool = False,
    checkpointer: Any = None,
) -> dict[str, Any]:
    bundle = _bundle(trace_id)
    approval = _approval_for(trace_id, bundle)
    request = _request(trace_id)
    run_id = "dlv-wd-lg-1"

    if with_revision:
        failed = ChangePreparation(
            PreparationStatus.VERIFY_FAILED,
            None,
            _verification(),
            message="verify failed (exit=1)",
        )
        preparations = [failed, ChangePreparation(PreparationStatus.READY, bundle, _verification())]
        attempts = [_attempt(), _attempt()]
    else:
        preparations = [ChangePreparation(PreparationStatus.READY, bundle, _verification())]
        attempts = [_attempt()]

    fsm_recorder, fsm_audit = RecordingRecorder(), RecordingAudit()
    fsm_approval = ScriptedApproval(approval if decision == "approve" else None)
    fsm = DeliveryFlow(
        workspace=ROOT,
        policy=_policy(),
        implementer=ScriptedImplementer(list(attempts)),
        preparer=ScriptedPreparer(list(preparations)),
        approval=fsm_approval,
        publisher=ScriptedPublisher(),
        recorder=fsm_recorder,
        audit=fsm_audit,
        clock=_clock,
        new_run_id=lambda: run_id,
    )
    graph_recorder, graph_audit = RecordingRecorder(), RecordingAudit()
    graph = WardenLangGraphFlow(
        workspace=ROOT,
        policy=_policy(),
        implementer=ScriptedImplementer(list(attempts)),
        preparer=ScriptedPreparer(list(preparations)),
        publisher=ScriptedPublisher(),
        recorder=graph_recorder,
        audit=graph_audit,
        clock=_clock,
        new_run_id=lambda: run_id,
        checkpointer=checkpointer,
    )

    fsm_start = time.perf_counter()
    fsm_run = await fsm.run(request)
    fsm_elapsed = round(time.perf_counter() - fsm_start, 4)

    graph_start = time.perf_counter()
    suspended = await graph.run(request, thread_id=trace_id)
    approval_point = await graph.apending_payload(trace_id)
    hitl_suspended = suspended.interrupted and approval_point is not None
    if not hitl_suspended:
        raise RuntimeError(f"{name}: graph did not interrupt at push approval")
    resume_value: Any = _resume_payload(approval) if decision == "approve" else "reject"
    resumed = await graph.resume(trace_id, resume_value)
    graph_elapsed = round(time.perf_counter() - graph_start, 4)

    fsm_point = fsm_approval.points[0] if fsm_approval.points else None
    graph_point = (
        {
            "run_id": approval_point.get("run_id"),
            "trace_id": approval_point.get("trace_id"),
            "bundle_hash": approval_point.get("bundle_hash"),
        }
        if approval_point is not None
        else None
    )
    fsm_payload = {
        "run": fsm_run.to_dict(),
        "audit": fsm_audit.entries,
        "approval_point": fsm_point,
    }
    graph_payload = {
        "run": resumed.run.to_dict(),
        "audit": graph_audit.entries,
        "approval_point": graph_point,
    }
    diffs = _diff(fsm_payload, graph_payload)
    return {
        "name": name,
        "decision": decision,
        "with_revision": with_revision,
        "fsm_state": fsm_run.state.value,
        "langgraph_state": resumed.run.state.value,
        "fsm_failure": fsm_run.failure.to_dict() if fsm_run.failure else None,
        "langgraph_failure": (
            resumed.run.failure.to_dict() if resumed.run.failure else None
        ),
        "approval_point": approval_point,
        "hitl_interrupted": hitl_suspended,
        "hitl_resumed": not resumed.interrupted,
        "node_path": list(resumed.node_path),
        "audit_transitions": [
            f"{item['previous'] or 'INIT'} -> {item['current']}"
            for item in graph_audit.entries
        ],
        "diff_count": len(diffs),
        "diffs": diffs,
        "elapsed_s": {"fsm": fsm_elapsed, "langgraph": graph_elapsed},
    }


_MEMORY_PROBE = """
import asyncio, json, sys
from apps.code_review_pipeline.delivery.langgraph_flow import WardenLangGraphFlow
from scripts.wd_lg1_warden_demo import _scenario
from apps.code_review_pipeline.delivery.models import DeliveryPolicy

async def main(mode):
    if mode == 'run':
        result = await _scenario(name='memory', trace_id='probe-memory', decision='approve')
        print(json.dumps({
            'suspended': result['hitl_interrupted'],
            'resumed': result['hitl_resumed'],
        }))
        return
    graph = WardenLangGraphFlow(
        workspace='.',
        policy=DeliveryPolicy(verify_command=('python', '-m', 'pytest', '-q')),
        implementer=None, preparer=None, publisher=None, recorder=None, audit=None,
    )
    print(json.dumps({'graph_has_checkpoint': graph.has_checkpoint('probe-memory')}))

asyncio.run(main(sys.argv[1]))
"""


_SQLITE_PROBE = """
import asyncio, json, sys
from pathlib import Path
import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from apps.code_review_pipeline.delivery.langgraph_flow import (
    WardenLangGraphFlow,
    make_checkpoint_serde,
)
from scripts.wd_lg1_warden_demo import (
    _approval_for,
    _bundle,
    _policy,
    _request,
    _resume_payload,
    RecordingAudit,
    RecordingRecorder,
    ScriptedImplementer,
    ScriptedPreparer,
    ScriptedPublisher,
    _attempt,
    _verification,
)
from apps.code_review_pipeline.delivery.ports import ChangePreparation, PreparationStatus

async def main(path, mode):
    async with aiosqlite.connect(path) as conn:
        saver = AsyncSqliteSaver(conn, serde=make_checkpoint_serde())
        trace_id = 'probe-sqlite'
        graph = WardenLangGraphFlow(
            workspace=Path('.'),
            policy=_policy(),
            implementer=ScriptedImplementer([_attempt()]),
            preparer=ScriptedPreparer([
                ChangePreparation(PreparationStatus.READY, _bundle(trace_id), _verification())
            ]),
            publisher=ScriptedPublisher(),
            recorder=RecordingRecorder(),
            audit=RecordingAudit(),
            checkpointer=saver,
            new_run_id=lambda: 'dlv-wd-lg-1',
        )
        approval = _approval_for(trace_id, _bundle(trace_id))
        if mode == 'suspend':
            suspended = await graph.run(_request(trace_id), thread_id=trace_id)
            print(json.dumps({
                'suspended': suspended.interrupted,
                'state': suspended.run.state.value,
            }))
        else:
            pending = await graph.apending_payload(trace_id)
            resumed = await graph.resume(trace_id, _resume_payload(approval))
            print(json.dumps({
                'pending': pending is not None,
                'resumed': not resumed.interrupted,
                'state': resumed.run.state.value,
            }))

asyncio.run(main(*sys.argv[1:]))
"""


def _restart_probe() -> dict[str, Any]:
    """Measure persistence honestly: in-memory saver cannot cross a process."""
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    memory_run = subprocess.run(
        [sys.executable, "-c", _MEMORY_PROBE, "run"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    memory_check = subprocess.run(
        [sys.executable, "-c", _MEMORY_PROBE, "check"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    memory_run_result = json.loads(memory_run.stdout)
    memory_check_result = json.loads(memory_check.stdout)

    with tempfile.TemporaryDirectory(prefix="wd-lg-1-checkpoint-") as tmp:
        sqlite_path = str(Path(tmp) / "checkpoint.sqlite3")
        suspend_proc = subprocess.run(
            [sys.executable, "-c", _SQLITE_PROBE, sqlite_path, "suspend"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        resume_proc = subprocess.run(
            [sys.executable, "-c", _SQLITE_PROBE, sqlite_path, "resume"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        sqlite_suspend = json.loads(suspend_proc.stdout)
        sqlite_resume = json.loads(resume_proc.stdout)

    return {
        "measured_at": datetime.now(UTC).isoformat(),
        "in_memory_saver": {
            "process_1_run": memory_run_result,
            "process_2_check": memory_check_result,
            "restart_survives": False,
            "evidence": "InMemorySaver lives in process memory only; a new process has no thread snapshot for the same thread_id.",
        },
        "sqlite_saver": {
            "process_1_interrupt": sqlite_suspend,
            "process_2_resume": sqlite_resume,
            "restart_survives": bool(
                sqlite_suspend["suspended"]
                and sqlite_resume["pending"]
                and sqlite_resume["resumed"]
                and sqlite_resume["state"] == "waiting_ci"
            ),
            "evidence": "AsyncSqliteSaver writes LangGraph checkpoints to a temporary SQLite file; process 2 reads the pending interrupt and resumes via Command(resume=...).",
        },
        "fsm_run_record_boundary": (
            "DeliveryRun JSON (RunRecorderPort) is the cross-process source of truth; "
            "the in-memory LangGraph checkpoint is not. The graph harness uses in-memory "
            "recorders so it never writes data/ or logs/."
        ),
    }


async def main(write_evidence: bool) -> int:
    started = time.perf_counter()
    print(f"WD-LG-1 Warden LangGraph 对拍与 HITL 演示 | {DISCLAIMER}")
    try:
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver  # noqa: F401
    except ImportError:
        print("缺少可选依赖：uv sync --extra langgraph")
        return 2

    scenarios = [
        await _scenario(name="approve", trace_id="wd-lg-1-approve", decision="approve"),
        await _scenario(name="reject", trace_id="wd-lg-1-reject", decision="reject"),
        await _scenario(
            name="verify_failure_revision",
            trace_id="wd-lg-1-revision",
            decision="approve",
            with_revision=True,
        ),
    ]
    for item in scenarios:
        print(
            f"  [{item['name']}] FSM={item['fsm_state']} "
            f"Graph={item['langgraph_state']} "
            f"HITL interrupt/resume={item['hitl_interrupted']}/{item['hitl_resumed']} "
            f"diffs={item['diff_count']}"
        )
        print(f"    approval_point={json.dumps(item['approval_point'], ensure_ascii=False)}")
        print(f"    audits={item['audit_transitions']}")

    restart_probe = _restart_probe()
    print(
        "  [checkpoint] InMemorySaver restart_survives="
        f"{restart_probe['in_memory_saver']['restart_survives']}; "
        "SQLite restart_survives="
        f"{restart_probe['sqlite_saver']['restart_survives']}"
    )

    total_diffs = sum(item["diff_count"] for item in scenarios)
    parity_report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "disclaimer": DISCLAIMER,
        "engine_authority": "apps/code_review_pipeline/delivery/flow.py (self-built FSM)",
        "graph_nodes": list(NODE_NAMES),
        "graph_node_count": len(NODE_NAMES),
        "scenarios": scenarios,
        "diff_count": total_diffs,
        "approval_points_consistent": all(
            item["approval_point"] is not None and item["hitl_interrupted"]
            for item in scenarios
        ),
    }

    if write_evidence:
        EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
        (EVIDENCE_DIR / "parity_report.json").write_text(
            json.dumps(parity_report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (EVIDENCE_DIR / "restart_probe.json").write_text(
            json.dumps(restart_probe, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    elapsed = round(time.perf_counter() - started, 3)
    print(
        f"结论：diff_count={total_diffs}, "
        f"scenarios={len(scenarios)}, elapsed={elapsed}s; "
        f"evidence={EVIDENCE_DIR if write_evidence else '(dry-run)'}"
    )
    return 0 if total_diffs == 0 else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--no-evidence",
        action="store_true",
        help="run demo without writing evidence files",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(write_evidence=not args.no_evidence)))
