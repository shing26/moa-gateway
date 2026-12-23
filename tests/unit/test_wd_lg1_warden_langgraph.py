"""WD-LG-1 parity and HITL tests for the 10-node Warden delivery graph.

The self-built ``DeliveryFlow`` FSM remains authoritative. These tests run the
same deterministic collaborators through both engines and compare run records,
audit transitions, and approval points field by field.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
import types
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from apps.code_review_pipeline.change.bundle import ChangeBundle
from apps.code_review_pipeline.change.pipeline import ChangeApproval
from apps.code_review_pipeline.change.refs import PullRequestRef
from apps.code_review_pipeline.delivery.flow import DeliveryFlow
from apps.code_review_pipeline.delivery.langgraph_flow import (
    NODE_NAMES,
    WardenLangGraphFlow,
    make_checkpoint_serde,
)
from apps.code_review_pipeline.delivery.models import (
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
from apps.code_review_pipeline.delivery.ports import (
    ChangePreparation,
    PreparationStatus,
)

langgraph = pytest.importorskip(
    "langgraph", reason="optional extra: uv sync --extra langgraph"
)

ROOT = Path(__file__).resolve().parents[2]


def _clock() -> datetime:
    return datetime(2026, 12, 23, 14, 20, 0, tzinfo=UTC)


def _request(trace_id: str = "trace-wd-lg-1") -> DeliveryRequest:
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
        summary="changed calc.py",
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
                tool="replace_in_file",
                arguments={"path": "calc.py"},
                observation="ok",
                outcome="ok",
                elapsed_ms=2.0,
            ),
        ),
    )


def _bundle(trace_id: str = "trace-wd-lg-1") -> ChangeBundle:
    patch = "diff --git a/calc.py b/calc.py\n"
    return ChangeBundle(
        base_sha="a" * 40,
        branch="moa/wd-lg-1-trace-wd-lg-1",
        title="fix: correct add",
        body="body",
        files=(),
        patch=patch,
        patch_hash=hashlib.sha256(patch.encode()).hexdigest(),
        verify_command=("python", "-m", "pytest", "-q"),
        verify_exit_code=0,
        verify_output="1 passed",
        model="test-model",
        trace_id=trace_id,
    )


def _verification() -> VerificationEvidence:
    return VerificationEvidence(
        command=("python", "-m", "pytest", "-q"),
        exit_code=0,
        output_hash=hashlib.sha256(b"1 passed").hexdigest(),
        output_excerpt="1 passed",
    )


class ScriptedImplementer:
    def __init__(self, attempts: list[AgentAttempt] | None = None) -> None:
        self._attempts = list(attempts or [_attempt()])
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

    async def request(
        self,
        *,
        run_id: str,
        bundle: ChangeBundle,
    ) -> ChangeApproval | None:
        self.bundles.append(bundle)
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
        self.entries: list[dict[str, object]] = []

    async def record(
        self,
        *,
        run: DeliveryRun,
        previous: DeliveryRunState | None,
        current: DeliveryRunState,
        detail: dict[str, object],
    ) -> None:
        self.entries.append(
            {
                "previous": previous.value if previous else None,
                "current": current.value,
                "detail": dict(detail),
            }
        )


def _graph_flow(
    tmp_path: Path,
    *,
    implementer: ScriptedImplementer,
    preparer: ScriptedPreparer,
    publisher: ScriptedPublisher,
    recorder: RecordingRecorder,
    audit: RecordingAudit,
    checkpointer: object = None,
    run_id: str = "dlv-fixed",
) -> WardenLangGraphFlow:
    return WardenLangGraphFlow(
        workspace=tmp_path,
        policy=DeliveryPolicy(verify_command=("python", "-m", "pytest", "-q")),
        implementer=implementer,
        preparer=preparer,
        publisher=publisher,
        recorder=recorder,
        audit=audit,
        clock=_clock,
        new_run_id=lambda: run_id,
        checkpointer=checkpointer,
    )


def _fsm_flow(
    tmp_path: Path,
    *,
    implementer: ScriptedImplementer,
    preparer: ScriptedPreparer,
    approval: ScriptedApproval,
    publisher: ScriptedPublisher,
    recorder: RecordingRecorder,
    audit: RecordingAudit,
    run_id: str = "dlv-fixed",
) -> DeliveryFlow:
    return DeliveryFlow(
        workspace=tmp_path,
        policy=DeliveryPolicy(verify_command=("python", "-m", "pytest", "-q")),
        implementer=implementer,
        preparer=preparer,
        approval=approval,
        publisher=publisher,
        recorder=recorder,
        audit=audit,
        clock=_clock,
        new_run_id=lambda: run_id,
    )


def _approval(trace_id: str, bundle_hash: str, run_id: str) -> ChangeApproval:
    return ChangeApproval(
        approver="alice",
        trace_id=trace_id,
        bundle_hash=bundle_hash,
        run_id=run_id,
        channel="terminal",
        identity_verified=False,
        operator_login="",
        gate="allowlist",
    )


def test_ten_node_graph_matches_declared_topology(tmp_path: Path) -> None:
    flow = _graph_flow(
        tmp_path,
        implementer=ScriptedImplementer(),
        preparer=ScriptedPreparer([ChangePreparation(PreparationStatus.READY, _bundle(), _verification())]),
        publisher=ScriptedPublisher(),
        recorder=RecordingRecorder(),
        audit=RecordingAudit(),
    )
    assert set(flow.node_names()) == set(NODE_NAMES)
    assert len(NODE_NAMES) == 10


@pytest.mark.asyncio
async def test_approve_branch_field_parity(tmp_path: Path) -> None:
    request = _request()
    bundle = _bundle()
    approval = _approval(request.trace_id, bundle.bundle_hash, "dlv-fixed")
    fsm_recorder, fsm_audit = RecordingRecorder(), RecordingAudit()
    graph_recorder, graph_audit = RecordingRecorder(), RecordingAudit()
    fsm = _fsm_flow(
        tmp_path,
        implementer=ScriptedImplementer(),
        preparer=ScriptedPreparer([ChangePreparation(PreparationStatus.READY, bundle, _verification())]),
        approval=ScriptedApproval(approval),
        publisher=ScriptedPublisher(),
        recorder=fsm_recorder,
        audit=fsm_audit,
    )
    graph = _graph_flow(
        tmp_path,
        implementer=ScriptedImplementer(),
        preparer=ScriptedPreparer([ChangePreparation(PreparationStatus.READY, bundle, _verification())]),
        publisher=ScriptedPublisher(),
        recorder=graph_recorder,
        audit=graph_audit,
    )

    fsm_run = await fsm.run(request)
    suspended = await graph.run(request)
    assert suspended.interrupted
    payload = graph.pending_payload(request.trace_id)
    assert payload is not None
    assert payload["bundle_hash"] == bundle.bundle_hash
    resumed = await graph.resume(
        request.trace_id,
        {
            "decision": "approve",
            "approver": approval.approver,
            "trace_id": approval.trace_id,
            "bundle_hash": approval.bundle_hash,
            "run_id": approval.run_id,
            "channel": approval.channel,
            "identity_verified": approval.identity_verified,
            "operator_login": approval.operator_login,
            "gate": approval.gate,
        },
    )
    assert not resumed.interrupted
    assert resumed.run.to_dict() == fsm_run.to_dict()
    assert graph_audit.entries == fsm_audit.entries


@pytest.mark.asyncio
async def test_reject_branch_field_parity(tmp_path: Path) -> None:
    request = _request()
    bundle = _bundle()
    fsm_recorder, fsm_audit = RecordingRecorder(), RecordingAudit()
    graph_recorder, graph_audit = RecordingRecorder(), RecordingAudit()
    fsm = _fsm_flow(
        tmp_path,
        implementer=ScriptedImplementer(),
        preparer=ScriptedPreparer([ChangePreparation(PreparationStatus.READY, bundle, _verification())]),
        approval=ScriptedApproval(None),
        publisher=ScriptedPublisher(),
        recorder=fsm_recorder,
        audit=fsm_audit,
    )
    graph = _graph_flow(
        tmp_path,
        implementer=ScriptedImplementer(),
        preparer=ScriptedPreparer([ChangePreparation(PreparationStatus.READY, bundle, _verification())]),
        publisher=ScriptedPublisher(),
        recorder=graph_recorder,
        audit=graph_audit,
    )

    fsm_run = await fsm.run(request)
    suspended = await graph.run(request)
    assert suspended.interrupted
    resumed = await graph.resume(request.trace_id, "reject")
    assert resumed.run.to_dict() == fsm_run.to_dict()
    assert graph_audit.entries == fsm_audit.entries


@pytest.mark.asyncio
async def test_revision_branch_field_parity(tmp_path: Path) -> None:
    request = _request()
    bundle = _bundle()
    failed = ChangePreparation(
        PreparationStatus.VERIFY_FAILED,
        None,
        _verification(),
        message="verify failed (exit=1)",
    )
    ready = ChangePreparation(PreparationStatus.READY, bundle, _verification())
    approval = _approval(request.trace_id, bundle.bundle_hash, "dlv-fixed")
    fsm_recorder, fsm_audit = RecordingRecorder(), RecordingAudit()
    graph_recorder, graph_audit = RecordingRecorder(), RecordingAudit()
    fsm = _fsm_flow(
        tmp_path,
        implementer=ScriptedImplementer([_attempt(), _attempt()]),
        preparer=ScriptedPreparer([failed, ready]),
        approval=ScriptedApproval(approval),
        publisher=ScriptedPublisher(),
        recorder=fsm_recorder,
        audit=fsm_audit,
    )
    graph = _graph_flow(
        tmp_path,
        implementer=ScriptedImplementer([_attempt(), _attempt()]),
        preparer=ScriptedPreparer([failed, ready]),
        publisher=ScriptedPublisher(),
        recorder=graph_recorder,
        audit=graph_audit,
    )

    fsm_run = await fsm.run(request)
    suspended = await graph.run(request)
    assert suspended.interrupted
    resumed = await graph.resume(
        request.trace_id,
        {
            "decision": "approve",
            "approver": approval.approver,
            "trace_id": approval.trace_id,
            "bundle_hash": approval.bundle_hash,
            "run_id": approval.run_id,
            "channel": approval.channel,
            "identity_verified": approval.identity_verified,
            "operator_login": approval.operator_login,
            "gate": approval.gate,
        },
    )
    assert resumed.run.to_dict() == fsm_run.to_dict()
    assert graph_audit.entries == fsm_audit.entries


def test_approval_timeout_records_failure_in_place(tmp_path: Path) -> None:
    bundle = _bundle()
    recorder, audit = RecordingRecorder(), RecordingAudit()
    graph = _graph_flow(
        tmp_path,
        implementer=ScriptedImplementer(),
        preparer=ScriptedPreparer([ChangePreparation(PreparationStatus.READY, bundle, _verification())]),
        publisher=ScriptedPublisher(),
        recorder=recorder,
        audit=audit,
    )
    request = _request()

    async def scenario() -> DeliveryRun:
        suspended = await graph.run(request)
        assert suspended.interrupted
        assert suspended.run.state is DeliveryRunState.READY_FOR_PUSH_APPROVAL
        result = await graph.resume(request.trace_id, "timeout")
        return result.run

    final = asyncio.run(scenario())
    assert final.state is DeliveryRunState.READY_FOR_PUSH_APPROVAL
    assert final.failure is not None
    assert final.failure.code.value == "approval_timed_out"


_CROSS_PROCESS_SCRIPT = """
import asyncio, json, sys, types
from pathlib import Path
import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from apps.code_review_pipeline.delivery.models import DeliveryPolicy
from apps.code_review_pipeline.delivery.ports import ChangePreparation, PreparationStatus
from apps.code_review_pipeline.delivery.langgraph_flow import (
    WardenLangGraphFlow,
    make_checkpoint_serde,
)
from tests.unit.test_wd_lg1_warden_langgraph import (
    ScriptedImplementer, ScriptedPreparer, ScriptedPublisher,
    RecordingRecorder, RecordingAudit, _request, _bundle, _verification,
)


async def main(path, mode, trace_id):
    async with aiosqlite.connect(path) as conn:
        saver = AsyncSqliteSaver(conn, serde=make_checkpoint_serde())
        graph = WardenLangGraphFlow(
            workspace=Path('.'),
            policy=DeliveryPolicy(verify_command=('python', '-m', 'pytest', '-q')),
            implementer=ScriptedImplementer(),
            preparer=ScriptedPreparer([
                ChangePreparation(
                    PreparationStatus.READY, _bundle(trace_id), _verification()
                )
            ]),
            publisher=ScriptedPublisher(),
            recorder=RecordingRecorder(),
            audit=RecordingAudit(),
            checkpointer=saver,
            new_run_id=lambda: 'dlv-fixed',
        )
        if mode == 'suspend':
            result = await graph.run(_request(trace_id), thread_id=trace_id)
            print(json.dumps({'interrupted': result.interrupted, 'state': result.run.state.value}))
        else:
            pending = await graph.apending_payload(trace_id)
            point = pending or {}
            result = await graph.resume(trace_id, {
                'decision': 'approve',
                'approver': 'alice',
                'trace_id': point.get('trace_id', ''),
                'bundle_hash': point.get('bundle_hash', ''),
                'run_id': point.get('run_id', ''),
                'channel': 'terminal',
                'identity_verified': False,
                'operator_login': '',
                'gate': 'allowlist',
            })
            print(json.dumps({'pending': pending is not None, 'interrupted': result.interrupted, 'state': result.run.state.value}))


asyncio.run(main(*sys.argv[1:]))
"""


def test_sqlite_checkpoint_survives_separate_processes(tmp_path: Path) -> None:
    pytest.importorskip(
        "langgraph.checkpoint.sqlite.aio",
        reason="langgraph-checkpoint-sqlite is an optional extra",
    )
    checkpoint = str(tmp_path / "checkpoint.sqlite3")
    trace_id = "t-wd-lg-1-cross-process"
    env = None
    if sys.platform == "win32":
        env = {**__import__("os").environ, "PYTHONPATH": str(ROOT)}
    suspended = subprocess.run(
        [sys.executable, "-c", _CROSS_PROCESS_SCRIPT, checkpoint, "suspend", trace_id],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert json.loads(suspended.stdout)["interrupted"] is True
    resumed = subprocess.run(
        [sys.executable, "-c", _CROSS_PROCESS_SCRIPT, checkpoint, "resume", trace_id],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    payload = json.loads(resumed.stdout)
    assert payload["pending"] is True
    assert payload["interrupted"] is False
    assert payload["state"] in {"pushing", "waiting_ci"}
