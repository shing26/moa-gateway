"""B22-WD 第三件：过程可见性（工具调用清单 + 四段时间线 + 脱敏）窄范围回归。

只新增本文件，不改既有测试；夹具沿用 ``test_dashboard_product_surface.py`` 的
run_dir / log_dir 姿势，在临时目录种子化真实 Run Record 与审计 JSONL。
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.audit.wal import _canonical_payload, _chain_hash
from app.config import settings
from app.main import app
from app.redact import redact
from apps.code_review_pipeline.change.bundle import ChangeBundle, FileChange
from apps.code_review_pipeline.change.refs import PullRequestRef
from apps.code_review_pipeline.delivery.models import (
    SCHEMA_VERSION,
    AgentAttempt,
    AgentStep,
    DeliveryRequest,
    DeliveryRun,
    DeliveryRunState,
    DeliveryUsage,
    PushOutcome,
    VerificationEvidence,
)
from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore
from apps.code_review_pipeline.merge_store import MergeRecord
from tests.support import app_client

SECRET = "ghp_" + "A" * 36
SECRET_ALT = "sk-" + "b" * 24


@pytest.fixture
def run_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "delivery-runs"
    directory.mkdir()
    monkeypatch.setattr(settings, "delivery_run_record_dir", str(directory))
    return directory


@pytest.fixture
def log_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "audit-logs"
    directory.mkdir()
    monkeypatch.setattr(settings, "log_dir", str(directory))
    return directory


def _bundle() -> ChangeBundle:
    return ChangeBundle(
        base_sha="a" * 40,
        branch="moa/fix",
        title="fix title",
        body="",
        files=(FileChange(path="calc.py", kind="modified", before_hash="b" * 8, after_hash="c" * 8),),
        patch="diff --git a/calc.py b/calc.py",
        patch_hash="p" * 64,
        verify_command=("pytest", "-q", "test_calc.py"),
        verify_exit_code=0,
        verify_output="ok",
        model="test-model",
        trace_id="trace-b22",
        verify_output_hash="o" * 64,
    )


def _attempt() -> AgentAttempt:
    steps = (
        AgentStep(
            index=1,
            action="call_tool",
            tool="read_file",
            arguments={"path": "calc.py", "secret": SECRET},
            observation=f"line 1|token={SECRET}",
            outcome="ok",
            elapsed_ms=12.5,
        ),
        AgentStep(
            index=2,
            action="call_tool",
            tool="replace_in_file",
            arguments={"path": "calc.py", "old": "a - b", "new": "a + b"},
            observation="replaced 1 occurrence",
            outcome="ok",
            elapsed_ms=3.0,
        ),
        AgentStep(
            index=3,
            action="call_tool",
            tool="run_tests",
            arguments={"selector": "test_calc.py"},
            observation=f"exit 0 · {SECRET_ALT}",
            outcome="ok",
            elapsed_ms=42.0,
        ),
        AgentStep(
            index=4,
            action="finish",
            tool="",
            arguments={},
            observation="done",
            outcome="",
            elapsed_ms=0.0,
        ),
    )
    return AgentAttempt(
        role="implementer",
        status="completed",
        summary="fixed add()",
        stop_reason="model finished",
        usage=DeliveryUsage(),
        steps=steps,
    )


def _run(state: DeliveryRunState = DeliveryRunState.READY_FOR_PUSH_APPROVAL) -> DeliveryRun:
    moment = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
    request = DeliveryRequest(
        trace_id="trace-b22",
        repo="owner/name",
        base_sha="a" * 40,
        base_branch="main",
        branch="moa/fix",
        goal="fix add() in calc.py",
        title="fix title",
        body="",
    )
    return DeliveryRun(
        schema_version=SCHEMA_VERSION,
        run_id="run-b22",
        trace_id="trace-b22",
        request=request,
        topology="single",
        state=state,
        attempts=(_attempt(),),
        verification=VerificationEvidence(
            command=("pytest", "-q", "test_calc.py"),
            exit_code=0,
            output_hash="o" * 64,
            output_excerpt="1 passed",
        ),
        verifier_verdicts=(),
        bundle=_bundle(),
        push=PushOutcome(
            branch="moa/fix",
            commit_sha="d" * 40,
            pull_request=PullRequestRef(
                number=42,
                url="https://github.com/owner/name/pull/42",
                head_sha="d" * 40,
            ),
        ),
        merge=MergeRecord(
            repo="owner/name",
            pr_number=42,
            head_sha="d" * 40,
            state="awaiting_approval",
            ci_state="success",
            run_id="run-b22",
            transitions=(
                {
                    "from": "watching",
                    "to": "awaiting_approval",
                    "action": "ci_green",
                    "at": "2026-12-17T08:05:00+00:00",
                },
            ),
        ),
        usage=DeliveryUsage(),
        failure=None,
        started_at=moment,
        updated_at=moment,
    )


def _save(directory: Path, run: DeliveryRun) -> None:
    asyncio.run(DeliveryRunStore(directory).save(run))


def _write_audit(path: Path, rows: list[dict[str, object]]) -> None:
    previous = ""
    lines: list[str] = []
    for row in rows:
        record = {**row, "prev_hash": previous}
        record["entry_hash"] = _chain_hash(previous, _canonical_payload(record))
        lines.append(json.dumps(record, ensure_ascii=False))
        previous = record["entry_hash"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_run_detail_maps_tool_calls_and_four_categories(run_dir: Path, log_dir: Path) -> None:
    _save(run_dir, _run())
    _write_audit(
        log_dir / "audit-2026-12-17.jsonl",
        [
            {
                "timestamp": "2026-12-17T08:01:00+00:00",
                "agent_name": "delivery_lifecycle",
                "intent": "delivery_lifecycle",
                "run_id": "run-b22",
                "action": "awaiting_push_approval",
                "from_state": "checking",
                "to_state": "ready_for_push_approval",
            },
            {
                "timestamp": "2026-12-17T08:06:00+00:00",
                "agent_name": "delivery_lifecycle",
                "intent": "delivery_lifecycle",
                "run_id": "run-b22",
                "action": "approved",
                "from_state": "ready_for_push_approval",
                "to_state": "pushing",
                "approver": "alice",
                "gate": "push",
            },
        ],
    )
    with app_client(app) as client:
        data = client.get("/dashboard/api/product/runs/run-b22").json()

    calls = data["tool_calls"]
    assert len(calls) == 4
    first = calls[0]
    for key in (
        "tool",
        "arguments",
        "observation",
        "outcome",
        "elapsed_ms",
        "index",
        "at",
        "at_source",
    ):
        assert key in first
    assert first["tool"] == "read_file"
    assert first["elapsed_ms"] == 12.5
    assert first["at"] == ""
    assert first["at_source"] == "时间未记录（Run Record 无逐条工具调用时间）"
    assert [call["tool"] for call in calls[:3]] == [
        "read_file",
        "replace_in_file",
        "run_tests",
    ]

    categories = [entry["category"] for entry in data["timeline"]]
    for category in ("任务/规划", "工具调用", "验证", "审批"):
        assert category in categories
    # 四段顺序单调不回头
    order = {name: index for index, name in enumerate(("任务/规划", "工具调用", "验证", "审批"))}
    positions = [order[category] for category in categories if category in order]
    assert positions == sorted(positions)
    assert any("工具调用 · 共" in entry["label"] for entry in data["timeline"])
    assert any("开 PR（受治管线步骤，非模型工具调用）" in entry["label"] for entry in data["timeline"])
    assert any("推送审批门" in entry["label"] for entry in data["timeline"])


def test_run_detail_redacts_tool_observation_and_keeps_run_json_bytes(
    run_dir: Path, log_dir: Path
) -> None:
    _save(run_dir, _run())
    record_path = run_dir / "run-b22.json"
    before = record_path.read_bytes()
    with app_client(app) as client:
        data = client.get("/dashboard/api/product/runs/run-b22").json()
        page = client.get("/dashboard/product/runs/run-b22")
    assert record_path.read_bytes() == before

    serialized = json.dumps(data, ensure_ascii=False)
    assert SECRET not in serialized
    assert SECRET_ALT not in serialized
    assert "REDACTED" in serialized
    assert SECRET not in page.text
    assert SECRET_ALT not in page.text
    assert "工具调用清单" in page.text
    assert "审批时间线" in page.text


def test_run_detail_without_steps_reports_unrecorded(run_dir: Path, log_dir: Path) -> None:
    run = _run()
    run = run.__class__(**{**run.__dict__, "attempts": ()})
    _save(run_dir, run)
    with app_client(app) as client:
        data = client.get("/dashboard/api/product/runs/run-b22").json()
        page = client.get("/dashboard/product/runs/run-b22")
    assert data["tool_calls"] == []
    assert "未记录" in data["tool_calls_note"]
    assert "未记录（Run Record 无逐条工具调用）" in page.text
    categories = {entry["category"] for entry in data["timeline"]}
    assert categories == {"任务/规划", "验证", "审批"}
