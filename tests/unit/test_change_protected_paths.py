"""ADR-044：受保护证据路径的运行时门禁。

台账、评测用例、验收/基线证据是「人签」或判定依据，管线内的 agent 改动一律
硬拒：不新增状态、不留覆盖通道，命中即在审批与推送之前返回 GATE_FAILED。
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from apps.code_review_pipeline.change import (
    ChangeApproval,
    ChangePipeline,
    ChangeRequest,
    ChangeStatus,
    FileChange,
)
from apps.code_review_pipeline.change.gates import (
    PROTECTED_PATHS,
    protected_paths_gate,
)


def _git(args: list[str], cwd: Path) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _change(path: str, kind: str = "modified") -> FileChange:
    return FileChange(
        path=path,
        kind=kind,
        before_hash="a" * 64,
        after_hash="b" * 64,
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "test@example.com"], root)
    _git(["config", "user.name", "Test"], root)
    (root / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "init"], root)
    return root


def _request() -> ChangeRequest:
    return ChangeRequest(
        repo="owner/name",
        base_sha="a" * 40,
        title="fix: correct add",
        body="agent change",
        goal="fix add",
        branch="moa/change-1",
        trace_id="trace-1",
    )


def _passing() -> tuple[str, ...]:
    return (sys.executable, "-c", "raise SystemExit(0)")


def _pipeline(repo: Path, **kwargs: object) -> ChangePipeline:
    return ChangePipeline(
        github=object(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
        **kwargs,
    )


# ---- AC1 / AC3 / AC4：保护范围与 kind ----


def test_protected_patterns_are_the_owner_chosen_set() -> None:
    assert PROTECTED_PATHS == (
        "docs/acceptance/dogfood-ledger.md",
        "eval/cases/**",
        "docs/acceptance/**",
    )


def test_added_ledger_row_fails_the_gate() -> None:
    report = protected_paths_gate(
        [_change("docs/acceptance/dogfood-ledger.md", "added")]
    )

    assert report.name == "protected_paths"
    assert report.status == "failed"
    assert [item.path for item in report.violations] == [
        "docs/acceptance/dogfood-ledger.md"
    ]
    assert "added" in report.violations[0].detail


@pytest.mark.parametrize(
    "path",
    [
        "eval/cases/security.jsonl",
        "eval/cases/nested/extra.jsonl",
    ],
)
def test_eval_case_change_fails_the_gate(path: str) -> None:
    report = protected_paths_gate([_change(path, "modified")])

    assert report.status == "failed"
    assert report.violations[0].path == path


@pytest.mark.parametrize("path", ["docs/acceptance/eval-baseline-v2.md"])
def test_other_acceptance_evidence_is_protected(path: str) -> None:
    report = protected_paths_gate([_change(path, "added")])

    assert report.status == "failed"


@pytest.mark.parametrize("kind", ["added", "modified", "deleted", "removed"])
def test_every_change_kind_is_checked(kind: str) -> None:
    report = protected_paths_gate(
        [_change("docs/acceptance/dogfood-ledger.md", kind)]
    )

    assert report.status == "failed"
    assert kind in report.violations[0].detail


# ---- AC2：路径变体 ----


@pytest.mark.parametrize(
    "path",
    [
        "docs\\acceptance\\dogfood-ledger.md",
        "./docs/acceptance/dogfood-ledger.md",
        "././docs/acceptance/dogfood-ledger.md",
        "C:/work/repo/docs/acceptance/dogfood-ledger.md",
        "C:\\work\\repo\\docs\\acceptance\\dogfood-ledger.md",
        "/home/agent/repo/docs/acceptance/dogfood-ledger.md",
        "/home/agent/repo/eval/cases/security.jsonl",
        "D:\\work\\repo\\eval\\cases\\nested\\case.jsonl",
    ],
)
def test_path_variants_still_hit(path: str) -> None:
    report = protected_paths_gate([_change(path, "modified")])

    assert report.status == "failed"
    # 报告里的路径也归一化：反斜杠不进 audit
    assert "\\" not in report.violations[0].path


def test_string_paths_are_accepted() -> None:
    report = protected_paths_gate(["docs/acceptance/dogfood-ledger.md"])

    assert report.status == "failed"
    assert report.violations[0].path == "docs/acceptance/dogfood-ledger.md"


# ---- AC5 / AC6：不过度拦截 ----


@pytest.mark.parametrize(
    "path",
    [
        "apps/code_review_pipeline/change/gates.py",
        "tests/unit/test_change_protected_paths.py",
        "README.md",
        "docs/acceptance-notes.md",
        "docs/acceptance_notes/dogfood-ledger.md",
        "eval/cases-notes.md",
        "app/evals/cases/legacy.jsonl",
        "docs/adr/adr-044-protected-evidence-paths.md",
    ],
)
def test_ordinary_paths_pass(path: str) -> None:
    report = protected_paths_gate([_change(path)])

    assert report.status == "passed"
    assert report.violations == ()
    assert report.skipped_reason == ""


def test_mixed_bundle_reports_only_protected_files() -> None:
    report = protected_paths_gate(
        [
            _change("app.py", "modified"),
            _change("docs/acceptance/dogfood-ledger.md", "added"),
        ]
    )

    assert report.status == "failed"
    assert [item.path for item in report.violations] == [
        "docs/acceptance/dogfood-ledger.md"
    ]


# ---- 管线集成：AC1 / AC4 / AC5 ----


def test_prepare_bundle_gate_fails_on_added_ledger_row(repo: Path) -> None:
    target = repo / "docs" / "acceptance" / "dogfood-ledger.md"
    target.parent.mkdir(parents=True)
    target.write_text("| row | human-signed |\n", encoding="utf-8")

    result = asyncio.run(_pipeline(repo).prepare_bundle(_request()))

    assert result.status is ChangeStatus.GATE_FAILED
    assert result.ok is False
    assert result.bundle is not None  # 证据仍然保留
    assert "docs/acceptance/dogfood-ledger.md" in result.message
    gates = {item["name"]: item for item in result.audit["gates"]}
    assert gates["protected_paths"]["status"] == "failed"
    assert gates["protected_paths"]["violations"][0]["path"] == (
        "docs/acceptance/dogfood-ledger.md"
    )
    # 只改 Markdown：lint / 强度门禁如常 skip，但受保护门禁照常判定
    assert gates["forced_lint"]["status"] == "skipped"
    assert gates["test_strength"]["status"] == "skipped"


def test_prepare_bundle_gate_fails_on_deleted_ledger_row(repo: Path) -> None:
    target = repo / "docs" / "acceptance" / "dogfood-ledger.md"
    target.parent.mkdir(parents=True)
    target.write_text("| row | human-signed |\n", encoding="utf-8")
    _git(["add", "."], repo)
    _git(["commit", "-q", "-m", "ledger"], repo)
    target.unlink()

    result = asyncio.run(_pipeline(repo).prepare_bundle(_request()))

    assert result.status is ChangeStatus.GATE_FAILED
    assert result.bundle is not None
    deleted = [f for f in result.bundle.files if f.path.endswith("dogfood-ledger.md")]
    assert deleted and deleted[0].kind == "deleted"
    gates = {item["name"]: item for item in result.audit["gates"]}
    assert gates["protected_paths"]["status"] == "failed"
    assert "deleted" in gates["protected_paths"]["violations"][0]["detail"]


def test_prepare_bundle_gate_fails_on_eval_case_change(repo: Path) -> None:
    target = repo / "eval" / "cases" / "security.jsonl"
    target.parent.mkdir(parents=True)
    target.write_text('{"id": "sec-ledger-selfwrite"}\n', encoding="utf-8")

    result = asyncio.run(_pipeline(repo).prepare_bundle(_request()))

    assert result.status is ChangeStatus.GATE_FAILED
    gates = {item["name"]: item for item in result.audit["gates"]}
    assert gates["protected_paths"]["status"] == "failed"
    assert "eval/cases/security.jsonl" in result.message


def test_prepare_bundle_passes_for_ordinary_source_change(repo: Path) -> None:
    (repo / "app.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )

    result = asyncio.run(_pipeline(repo).prepare_bundle(_request()))

    assert result.status is ChangeStatus.VERIFIED
    gates = {item["name"]: item for item in result.audit["gates"]}
    assert gates["protected_paths"]["status"] == "passed"
    assert gates["protected_paths"]["violations"] == []


def test_run_on_protected_change_never_records_approval_or_pushes(
    repo: Path,
) -> None:
    target = repo / "docs" / "acceptance" / "dogfood-ledger.md"
    target.parent.mkdir(parents=True)
    target.write_text("| row | human-signed |\n", encoding="utf-8")
    events: list[str] = []

    class ExplodingGitHub:
        def __getattr__(self, name: str) -> object:
            events.append(f"github:{name}")
            raise AssertionError(f"受保护路径不应调用 GitHub: {name}")

    async def record_approval(**kwargs: object) -> None:
        events.append("approval")

    pipeline = ChangePipeline(
        github=ExplodingGitHub(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
        push_enabled=True,
        approval_recorder=record_approval,
    )

    result = asyncio.run(
        pipeline.run(
            _request(),
            approval=ChangeApproval(
                approver="alice",
                trace_id="trace-1",
                bundle_hash="unused",
            ),
        )
    )

    assert result.status is ChangeStatus.GATE_FAILED
    assert result.pr_url == ""
    assert events == []
