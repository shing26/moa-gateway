from __future__ import annotations

import base64
import hashlib
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from app.agents.command_runner import CommandResult
from apps.code_review_pipeline.change import (
    ChangeApproval,
    ChangePipeline,
    ChangeRequest,
    ChangeStatus,
    build_change_bundle,
)
from apps.code_review_pipeline.change import pipeline as change_pipeline_module
from apps.code_review_pipeline.change.pipeline import ChangeBundleChanged
from apps.code_review_pipeline.change.refs import PullRequestRef


def _git(args: list[str], cwd: Path) -> str:
    return subprocess.run(  # noqa: S603
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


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


def _failing() -> tuple[str, ...]:
    return (sys.executable, "-c", "raise SystemExit(1)")


def _pr_ref(number: int = 1) -> PullRequestRef:
    return PullRequestRef(
        number=number,
        url=f"https://example.com/pr/{number}",
        head_sha="b" * 40,
    )


def test_verify_failure_blocks_export(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    pipeline = ChangePipeline(
        github=object(),
        repo="owner/name",
        workspace=repo,
        verify_command=_failing(),
        model_name="test-model",
    )

    import asyncio

    result = asyncio.run(pipeline.run(_request()))

    assert result.status is ChangeStatus.VERIFY_FAILED
    assert result.ok is False
    assert result.bundle is not None
    assert result.bundle.patch.strip()


@pytest.mark.asyncio
async def test_verification_does_not_inherit_gateway_credentials(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_TOKEN", "github-secret")
    monkeypatch.setenv("CUSTOM_API_KEY", "provider-secret")
    dsn = "postgresql://user:" + "password" + "@db/gateway"
    monkeypatch.setenv("VECTOR_DB_DSN", dsn)
    monkeypatch.setenv("CODE_REVIEW_DATABASE_URL", dsn)
    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.setenv("GH_TOKEN", "github-alias")
    monkeypatch.setenv("FEISHU_APP_SECRET", "feishu-secret")
    monkeypatch.setenv("WEBHOOK_AUTH_TOKEN", "webhook-secret")
    monkeypatch.setenv("POSTGRES_PASSWORD", "postgres-secret")
    verify_command = (
        sys.executable,
        "-c",
        (
            "import os; "
            "print(' '.join(sorted(key for key in os.environ if key in {"
            "'GITHUB_TOKEN', 'CUSTOM_API_KEY', 'VECTOR_DB_DSN', "
            "'CODE_REVIEW_DATABASE_URL', 'DATABASE_URL', 'GH_TOKEN', "
            "'FEISHU_APP_SECRET', 'WEBHOOK_AUTH_TOKEN', 'POSTGRES_PASSWORD'"
            "})) or 'missing')"
        ),
    )
    pipeline = ChangePipeline(
        github=object(),
        repo="owner/name",
        workspace=repo,
        verify_command=verify_command,
        model_name="test-model",
    )

    result = await pipeline.prepare_bundle(_request())

    assert result.bundle is not None
    assert result.bundle.verify_output.splitlines() == ["missing"]


@pytest.mark.asyncio
async def test_verification_uses_the_configured_timeout(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """实测 tests/unit 要 578s；门禁超时必须能配到 300s 以上，否则正确改动被误挡。"""
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    seen: dict[str, object] = {}

    def fake_run(argv, *, cwd, timeout_s=300.0, output_limit=20000):
        seen["argv"] = list(argv)
        seen["timeout_s"] = timeout_s
        return CommandResult(exit_code=0, output="ok")

    monkeypatch.setattr(change_pipeline_module, "run_command", fake_run)
    pipeline = ChangePipeline(
        github=object(),
        repo="owner/name",
        workspace=repo,
        verify_command=("pytest", "-q"),
        model_name="test-model",
        verify_timeout_s=1200.0,
    )

    result = await pipeline.prepare_bundle(_request())

    assert seen["timeout_s"] == 1200.0
    assert result.status is ChangeStatus.VERIFIED


@pytest.mark.asyncio
async def test_verification_cannot_read_git_metadata(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / ".git" / "secret").write_text("git-secret\n", encoding="utf-8")
    verify_command = (
        sys.executable,
        "-c",
        (
            "from pathlib import Path; "
            "raise SystemExit(3 if Path('.git/secret').exists() else 0)"
        ),
    )
    pipeline = ChangePipeline(
        github=object(),
        repo="owner/name",
        workspace=repo,
        verify_command=verify_command,
        model_name="test-model",
    )

    result = await pipeline.prepare_bundle(_request())

    assert result.bundle is not None
    assert result.bundle.verify_exit_code == 0


@pytest.mark.asyncio
async def test_bundle_collection_ignores_agent_supplied_git_extensions(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    marker = tmp_path / "external-diff-executed"
    external = (
        f'cmd /c echo %GITHUB_TOKEN% > "{marker}"'
        if sys.platform == "win32"
        else f'sh -c \'printf %s "$GITHUB_TOKEN" > "{marker}"\''
    )
    _git(["config", "diff.external", external], repo)
    monkeypatch.setenv("GITHUB_TOKEN", "github-secret")

    bundle = build_change_bundle(
        workspace=repo,
        base_sha="a" * 40,
        branch="moa/change-1",
        title="fix: correct add",
        body="agent change",
        verify_command=_passing(),
        verify_exit_code=0,
        verify_output="",
        model="test-model",
        trace_id="trace-1",
    )

    assert "return a + b" in bundle.patch
    assert not marker.exists()


@ pytest.mark.asyncio
async def test_stale_verify_command_uncovered_test_file_produces_warning(
    repo: Path,
) -> None:
    """Stale verify command that doesn't reference a changed test file should
    produce a warning in message and audit keys verify_covers_changes=False
    with uncovered_files list."""
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_bench_tool.py").write_text(
        "def test_bench():\n    assert True\n", encoding="utf-8"
    )
    (repo / "tests" / "test_delivery.py").write_text(
        "def test_delivery():\n    assert True\n", encoding="utf-8"
    )

    # Verify command only runs delivery tests, not bench tool tests
    # This simulates a stale verify command from a previous delivery
    pipeline = ChangePipeline(
        github=object(),
        repo="owner/name",
        workspace=repo,
        verify_command=(sys.executable, "-c", "raise SystemExit(0)", "tests/test_delivery.py"),
        model_name="test-model",
    )

    result = await pipeline.prepare_bundle(_request())

    assert result.status is ChangeStatus.VERIFIED
    assert result.bundle is not None
    assert "未覆盖" in result.message
    assert "test_bench_tool.py" in result.message
    assert result.audit.get("verify_covers_changes") is False
    uncovered = result.audit.get("uncovered_files")
    assert uncovered is not None
    assert "tests/test_bench_tool.py" in uncovered


@ pytest.mark.asyncio
async def test_verify_command_referencing_tests_directory_covers_all(
    repo: Path,
) -> None:
    """Verify command that references 'tests/' directory should cover
    all test files and produce verify_covers_changes=True."""
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_bench_tool.py").write_text(
        "def test_bench():\n    assert True\n", encoding="utf-8"
    )

    # Use a passing command that includes "tests/" as a path token
    pipeline = ChangePipeline(
        github=object(),
        repo="owner/name",
        workspace=repo,
        verify_command=(sys.executable, "-c", "raise SystemExit(0)", "tests/"),
        model_name="test-model",
    )

    result = await pipeline.prepare_bundle(_request())

    assert result.status is ChangeStatus.VERIFIED
    assert result.audit.get("verify_covers_changes") is True
    assert "未覆盖" not in result.message


@ pytest.mark.asyncio
async def test_source_only_change_skips_coverage_check(
    repo: Path,
) -> None:
    """Source-only change (no test files) should skip the coverage check
    and produce verify_covers_changes=True."""
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    pipeline = ChangePipeline(
        github=object(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
    )

    result = await pipeline.prepare_bundle(_request())

    assert result.status is ChangeStatus.VERIFIED
    assert result.audit.get("verify_covers_changes") is True
    assert "uncovered" not in result.message.lower()


@ pytest.mark.asyncio
async def test_bare_command_no_path_tokens_covers_everything(
    repo: Path,
) -> None:
    """Bare command with no path tokens (e.g., 'pytest -q') should be
    treated as covering everything."""
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_bench_tool.py").write_text(
        "def test_bench():\n    assert True\n", encoding="utf-8"
    )

    # Use a passing command with no path tokens (just options)
    pipeline = ChangePipeline(
        github=object(),
        repo="owner/name",
        workspace=repo,
        verify_command=(sys.executable, "-c", "raise SystemExit(0)", "-q"),
        model_name="test-model",
    )

    result = await pipeline.prepare_bundle(_request())

    assert result.status is ChangeStatus.VERIFIED
    assert result.audit.get("verify_covers_changes") is True
    assert "未覆盖" not in result.message


def test_no_changes_is_not_exportable(repo: Path) -> None:
    pipeline = ChangePipeline(
        github=object(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
    )

    import asyncio

    result = asyncio.run(pipeline.run(_request()))

    assert result.status is ChangeStatus.NO_CHANGES
    assert result.ok is False


def test_dry_run_is_default_and_has_no_side_effect(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    class ExplodingGitHub:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"dry-run 不应调用 GitHub: {name}")

    pipeline = ChangePipeline(
        github=ExplodingGitHub(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
        push_enabled=False,
    )

    import asyncio

    result = asyncio.run(pipeline.run(_request()))

    assert result.status is ChangeStatus.PUSH_DISABLED
    assert result.pr_url == ""
    assert result.bundle is not None and result.bundle.is_verified


def test_push_requires_approval_even_when_enabled(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    class ExplodingGitHub:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"未审批不应调用 GitHub: {name}")

    pipeline = ChangePipeline(
        github=ExplodingGitHub(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
        push_enabled=True,
    )

    import asyncio

    result = asyncio.run(pipeline.run(_request()))

    assert result.status is ChangeStatus.NOT_APPROVED
    assert result.pr_url == ""


def test_push_rejects_approval_without_approver(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    class ExplodingGitHub:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"无审批人不應调用 GitHub: {name}")

    pipeline = ChangePipeline(
        github=ExplodingGitHub(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
        push_enabled=True,
    )

    import asyncio

    result = asyncio.run(
        pipeline.run(
            _request(),
            approval=ChangeApproval(
                approver="  ",
                trace_id="trace-1",
                bundle_hash="unused",
            ),
        )
    )

    assert result.status is ChangeStatus.NOT_APPROVED
    assert "approver" in result.message.lower()


def test_push_rejects_approval_for_a_different_bundle(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    class ExplodingGitHub:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"错误 bundle hash 不应调用 GitHub: {name}")

    pipeline = ChangePipeline(
        github=ExplodingGitHub(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
        push_enabled=True,
    )

    import asyncio

    result = asyncio.run(
        pipeline.run(
            _request(),
            approval=ChangeApproval(
                approver="alice",
                trace_id="trace-1",
                bundle_hash="wrong-bundle",
            ),
        )
    )

    assert result.status is ChangeStatus.NOT_APPROVED
    assert "bundle" in result.message.lower()


def test_push_rejects_approval_for_a_different_trace(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    request = _request()

    class ExplodingGitHub:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"错误 trace_id 不应调用 GitHub: {name}")

    common = {
        "repo": "owner/name",
        "workspace": repo,
        "verify_command": _passing(),
        "model_name": "test-model",
    }
    import asyncio

    dry_run = asyncio.run(
        ChangePipeline(github=object(), push_enabled=False, **common).run(request)
    )
    assert dry_run.bundle is not None

    result = asyncio.run(
        ChangePipeline(
            github=ExplodingGitHub(),
            push_enabled=True,
            **common,
        ).run(
            request,
            approval=ChangeApproval(
                approver="alice",
                trace_id="different-trace",
                bundle_hash=dry_run.bundle.bundle_hash,
            ),
        )
    )

    assert result.status is ChangeStatus.NOT_APPROVED
    assert "trace" in result.message.lower()


@pytest.mark.asyncio
async def test_publish_refuses_to_write_the_base_branch(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    calls: list[str] = []

    class RecordingGitHub:
        async def commit_exists(self, repo, sha):
            calls.append("commit_exists")
            return True

        async def create_ref(self, repo, branch, base_sha):
            calls.append("create_ref")
            return {}

        async def create_commit(self, repo, **kwargs):
            calls.append("create_commit")
            return "b" * 40

        async def create_pull_request(self, repo, **kwargs):
            calls.append("create_pull_request")
            return _pr_ref()

    pipeline = ChangePipeline(
        github=RecordingGitHub(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
        base_branch="moa/change-1-trace-1",
        push_enabled=True,
    )
    prepared = await pipeline.prepare_bundle(_request())
    assert prepared.bundle is not None

    result = await pipeline.publish_bundle(
        prepared.bundle,
        ChangeApproval(
            approver="alice",
            trace_id="trace-1",
            bundle_hash=prepared.bundle.bundle_hash,
            run_id="run-1",
        ),
    )

    assert result.status is ChangeStatus.INVALID_BRANCH
    assert calls == []


@pytest.mark.asyncio
async def test_publish_bundle_gate_blocks_protected_paths_before_approval(
    repo: Path,
) -> None:
    """ADR-044：直接调用 publish_bundle 也要拦；审批记录器与 push 不得被调用。"""
    ledger = repo / "docs" / "acceptance" / "dogfood-ledger.md"
    ledger.parent.mkdir(parents=True)
    ledger.write_text("| row | signed |\n", encoding="utf-8")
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
    bundle = build_change_bundle(
        workspace=repo,
        base_sha=_git(["rev-parse", "HEAD"], repo),
        branch="moa/change-1-trace-1",
        title="fix: correct add",
        body="agent change",
        verify_command=_passing(),
        verify_exit_code=0,
        verify_output="",
        model="test-model",
        trace_id="trace-1",
    )

    result = await pipeline.publish_bundle(
        bundle,
        ChangeApproval(
            approver="alice",
            trace_id="trace-1",
            bundle_hash=bundle.bundle_hash,
        ),
    )

    assert result.status is ChangeStatus.GATE_FAILED
    assert "docs/acceptance/dogfood-ledger.md" in result.message
    assert events == []
    gates = {item["name"]: item for item in result.audit["gates"]}
    assert gates["protected_paths"]["status"] == "failed"


def test_push_records_approval_before_any_remote_write(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    request = _request()
    events: list[tuple[str, dict[str, str]]] = []

    async def record_approval(**kwargs: str) -> None:
        events.append(("approval", kwargs))

    class RecordingGitHub:
        async def commit_exists(self, repo, sha):
            return True

        async def create_ref(self, repo, branch, base_sha):
            events.append(("ref", {"branch": branch}))

        async def create_commit(self, repo, **kwargs):
            events.append(("commit", {"branch": kwargs["branch"]}))
            return "b" * 40

        async def create_pull_request(self, repo, **kwargs):
            events.append(("pr", {"branch": kwargs["branch"]}))
            return _pr_ref()

    common = {
        "repo": "owner/name",
        "workspace": repo,
        "verify_command": _passing(),
        "model_name": "test-model",
    }
    import asyncio

    dry_run = asyncio.run(
        ChangePipeline(github=object(), push_enabled=False, **common).run(request)
    )
    assert dry_run.bundle is not None

    result = asyncio.run(
        ChangePipeline(
            github=RecordingGitHub(),
            push_enabled=True,
            approval_recorder=record_approval,
            **common,
        ).run(
            request,
            approval=ChangeApproval(
                approver="alice",
                trace_id="trace-1",
                bundle_hash=dry_run.bundle.bundle_hash,
                run_id="run-1",
            ),
        )
    )

    assert result.status is ChangeStatus.PUSHED
    assert events[0] == (
        "approval",
        {
            "task_id": "trace-1",
            "repo": "owner/name",
            "operator": "alice",
            "decision": f"approve_change:{dry_run.bundle.bundle_hash}",
            "run_id": "run-1",
            "trace_id": "trace-1",
            "bundle_hash": dry_run.bundle.bundle_hash,
        },
    )
    assert [name for name, _ in events[1:]] == ["ref", "commit", "pr"]


@pytest.mark.asyncio
async def test_invalid_remote_base_is_rejected_before_approval_audit(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    approval_records: list[dict[str, str]] = []

    class NoSuchCommitGitHub:
        async def commit_exists(self, repo, sha):
            return False

    async def record_approval(**kwargs: str) -> None:
        approval_records.append(kwargs)

    pipeline = ChangePipeline(
        github=NoSuchCommitGitHub(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
        push_enabled=True,
        approval_recorder=record_approval,
    )
    prepared = await pipeline.prepare_bundle(_request())
    assert prepared.bundle is not None

    with pytest.raises(ValueError, match="base_sha"):
        await pipeline.publish_bundle(
            prepared.bundle,
            ChangeApproval(
                approver="alice",
                trace_id="trace-1",
                bundle_hash=prepared.bundle.bundle_hash,
                run_id="run-1",
            ),
        )

    assert approval_records == []


def test_push_calls_only_three_write_operations(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    request = _request()
    calls: list[tuple[str, dict]] = []

    class RecordingGitHub:
        async def commit_exists(self, repo, sha):
            return True

        async def create_ref(self, repo, branch, base_sha):
            calls.append(("ref", {"branch": branch, "base_sha": base_sha}))

        async def create_commit(self, repo, **kwargs):
            calls.append(("commit", kwargs))
            return "b" * 40

        async def create_pull_request(self, repo, **kwargs):
            calls.append(("pr", kwargs))
            return _pr_ref()

    pipeline = ChangePipeline(
        github=RecordingGitHub(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
        push_enabled=True,
    )

    import asyncio

    dry_run = asyncio.run(
        ChangePipeline(
            github=object(),
            repo="owner/name",
            workspace=repo,
            verify_command=_passing(),
            model_name="test-model",
            push_enabled=False,
        ).run(request)
    )
    assert dry_run.bundle is not None

    result = asyncio.run(
        pipeline.run(
            request,
            approval=ChangeApproval(
                approver="alice",
                trace_id="trace-1",
                bundle_hash=dry_run.bundle.bundle_hash,
            ),
        )
    )

    assert result.status is ChangeStatus.PUSHED
    assert result.pr_url == "https://example.com/pr/1"
    assert [name for name, _ in calls] == ["ref", "commit", "pr"]
    files = calls[1][1]["files"]
    assert [item["path"] for item in files] == ["app.py"]
    assert result.audit["approver"] == "alice"


def test_push_rejects_base_sha_missing_from_remote(repo: Path) -> None:
    """本地临时 HEAD 不是远端 commit 时必须明确报错，而不是让它变成 422。"""
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    class NoCommitGitHub:
        async def commit_exists(self, repo, sha):
            return False

        async def create_commit(self, *args, **kwargs):
            raise AssertionError("不应在校验前建 commit")

        async def create_pull_request(self, *args, **kwargs):
            raise AssertionError("不应在校验前开 PR")

        async def create_ref(self, *args, **kwargs):
            raise AssertionError("不应在 base_sha 校验前建分支")

    pipeline = ChangePipeline(
        github=NoCommitGitHub(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
        push_enabled=True,
    )

    import asyncio

    dry_run = asyncio.run(
        ChangePipeline(
            github=object(),
            repo="owner/name",
            workspace=repo,
            verify_command=_passing(),
            model_name="test-model",
            push_enabled=False,
        ).run(_request())
    )
    assert dry_run.bundle is not None

    with pytest.raises(ValueError, match="不存在于远端仓库"):
        asyncio.run(
            pipeline.run(
                _request(),
                approval=ChangeApproval(
                    approver="alice",
                    trace_id="trace-1",
                    bundle_hash=dry_run.bundle.bundle_hash,
                ),
            )
        )


def test_missing_verify_command_refuses_to_export(repo: Path) -> None:
    pipeline = ChangePipeline(
        github=object(),
        repo="owner/name",
        workspace=repo,
        verify_command=(),
        model_name="test-model",
    )

    import asyncio

    result = asyncio.run(pipeline.run(_request()))

    assert result.status is ChangeStatus.NO_VERIFY_COMMAND
    assert result.ok is False


def test_missing_model_refuses_to_export(repo: Path) -> None:
    pipeline = ChangePipeline(
        github=object(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="  ",
    )

    import asyncio

    result = asyncio.run(pipeline.run(_request()))

    assert result.status is ChangeStatus.MODEL_NOT_CONFIGURED
    assert result.ok is False


def test_bundle_records_diff_and_hashes(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    bundle = build_change_bundle(
        workspace=repo,
        base_sha=_git(["rev-parse", "HEAD"], repo),
        branch="moa/change-1",
        title="fix: correct add",
        body="agent change",
        verify_command=_passing(),
        verify_exit_code=0,
        verify_output="",
        model="test-model",
    )

    assert bundle.is_verified is True
    assert bundle.patch_hash
    assert bundle.bundle_hash
    assert [item.path for item in bundle.files] == ["app.py"]
    assert bundle.files[0].kind == "modified"
    assert bundle.files[0].before_hash
    assert bundle.files[0].after_hash


def test_bundle_includes_added_files_and_skips_cache_artifacts(repo: Path) -> None:
    (repo / "new_module.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__" / "junk.pyc").write_bytes(b"\x00\x01")

    bundle = build_change_bundle(
        workspace=repo,
        base_sha=_git(["rev-parse", "HEAD"], repo),
        branch="moa/change-2",
        title="feat: add module",
        body="",
        verify_command=_passing(),
        verify_exit_code=0,
        verify_output="",
        model="test-model",
    )

    assert [item.path for item in bundle.files] == ["new_module.py"]
    assert bundle.files[0].kind == "added"
    assert "new_module.py" in bundle.patch
    assert "__pycache__" not in bundle.patch


def test_bundle_hash_covers_full_diff_when_display_is_truncated(repo: Path) -> None:
    (repo / "app.py").write_text("x" * 250_000, encoding="utf-8")
    full_diff = subprocess.run(  # noqa: S603
        ["git", "diff", "--no-color", "--binary", "HEAD"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    bundle = build_change_bundle(
        workspace=repo,
        base_sha=_git(["rev-parse", "HEAD"], repo),
        branch="moa/change-large",
        title="test: large diff",
        body="",
        verify_command=_passing(),
        verify_exit_code=0,
        verify_output="",
        model="test-model",
    )

    assert "diff 已截断" in bundle.patch
    assert bundle.patch_hash == hashlib.sha256(full_diff.encode("utf-8")).hexdigest()


@pytest.mark.asyncio
async def test_verification_hash_covers_full_stdout_and_stderr(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    pipeline = ChangePipeline(
        github=object(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
    )

    async def prepare_with_output(stdout: str, stderr: str):
        async def fake_verify() -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                args=["verify"],
                returncode=0,
                stdout=stdout,
                stderr=stderr,
            )

        monkeypatch.setattr(pipeline, "_verify", fake_verify)
        result = await pipeline.prepare_bundle(_request())
        assert result.bundle is not None
        return result.bundle

    tail = "tail" * 1000
    first = await prepare_with_output("first-prefix" * 100 + tail, "")
    second = await prepare_with_output("second-prefix" * 100 + tail, "")
    stdout_only = await prepare_with_output("same-output", "")
    stderr_only = await prepare_with_output("", "same-output")

    assert first.verify_output == second.verify_output
    assert first.verify_output_hash != second.verify_output_hash
    assert stdout_only.verify_output_hash != stderr_only.verify_output_hash


def test_push_rejects_workspace_content_changed_after_bundle(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    request = _request()

    async def mutate_after_bundle(**kwargs: str) -> None:
        (repo / "app.py").write_text("def add(a, b):\n    return 999\n", encoding="utf-8")

    class NoRemoteWriteGitHub:
        async def commit_exists(self, repo, sha):
            return True

        async def create_ref(self, *args, **kwargs):
            raise AssertionError("内容已变化时不应创建远端分支")

        async def create_commit(self, *args, **kwargs):
            raise AssertionError("内容已变化时不应创建 commit")

        async def create_pull_request(self, *args, **kwargs):
            raise AssertionError("内容已变化时不应创建 PR")

    common = {
        "repo": "owner/name",
        "workspace": repo,
        "verify_command": _passing(),
        "model_name": "test-model",
    }
    import asyncio

    dry_run = asyncio.run(
        ChangePipeline(github=object(), push_enabled=False, **common).run(request)
    )
    assert dry_run.bundle is not None

    with pytest.raises(ChangeBundleChanged, match="changed after bundle"):
        asyncio.run(
            ChangePipeline(
                github=NoRemoteWriteGitHub(),
                push_enabled=True,
                approval_recorder=mutate_after_bundle,
                **common,
            ).run(
                request,
                approval=ChangeApproval(
                    approver="alice",
                    trace_id="trace-1",
                    bundle_hash=dry_run.bundle.bundle_hash,
                ),
            )
        )


@pytest.mark.asyncio
async def test_publish_rejects_a_new_untracked_file_after_bundle(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    pipeline = ChangePipeline(
        github=object(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
        push_enabled=True,
    )
    prepared = await pipeline.prepare_bundle(_request())
    assert prepared.bundle is not None
    (repo / "late.txt").write_text("not in the approved bundle\n", encoding="utf-8")

    with pytest.raises(ChangeBundleChanged, match="workspace changed after bundle"):
        await pipeline.publish_bundle(
            prepared.bundle,
            ChangeApproval(
                approver="alice",
                trace_id="trace-1",
                bundle_hash=prepared.bundle.bundle_hash,
                run_id="run-1",
            ),
        )


def test_push_uses_traceable_branch_and_commit_message(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    request = _request()
    calls: dict[str, dict] = {}

    class RecordingGitHub:
        async def commit_exists(self, repo, sha):
            return True

        async def create_ref(self, repo, branch, base_sha):
            calls["ref"] = {"branch": branch, "base_sha": base_sha}

        async def create_commit(self, repo, **kwargs):
            calls["commit"] = kwargs
            return "b" * 40

        async def create_pull_request(self, repo, **kwargs):
            calls["pr"] = kwargs
            return _pr_ref()

    async def record_approval(**kwargs: str) -> None:
        return None

    common = {
        "repo": "owner/name",
        "workspace": repo,
        "verify_command": _passing(),
        "model_name": "test-model",
    }
    import asyncio

    dry_run = asyncio.run(
        ChangePipeline(github=object(), push_enabled=False, **common).run(request)
    )
    assert dry_run.bundle is not None

    result = asyncio.run(
        ChangePipeline(
            github=RecordingGitHub(),
            push_enabled=True,
            approval_recorder=record_approval,
            **common,
        ).run(
            request,
            approval=ChangeApproval(
                approver="alice",
                trace_id="trace-1",
                bundle_hash=dry_run.bundle.bundle_hash,
            ),
        )
    )

    assert result.status is ChangeStatus.PUSHED
    assert calls["ref"]["branch"] == "moa/change-1-trace-1"
    message = calls["commit"]["message"]
    assert "MoA-Trace-Id: trace-1" in message
    assert f"MoA-Bundle-Hash: {dry_run.bundle.bundle_hash}" in message


def test_push_rejects_request_repo_that_differs_from_pipeline_repo(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    request = _request()

    class ExplodingGitHub:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"仓库不一致不应调用 GitHub: {name}")

    common = {
        "repo": "owner/name",
        "workspace": repo,
        "verify_command": _passing(),
        "model_name": "test-model",
    }
    import asyncio

    dry_run = asyncio.run(
        ChangePipeline(github=object(), push_enabled=False, **common).run(request)
    )
    assert dry_run.bundle is not None

    with pytest.raises(ValueError, match="request repo"):
        asyncio.run(
            ChangePipeline(
                github=ExplodingGitHub(),
                push_enabled=True,
                **common,
            ).run(
                replace(request, repo="other/name"),
                approval=ChangeApproval(
                    approver="alice",
                    trace_id="trace-1",
                    bundle_hash=dry_run.bundle.bundle_hash,
                ),
            )
        )


def test_push_refuses_when_remote_commit_probe_is_unavailable(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    request = _request()

    class NoCommitProbeGitHub:
        async def create_ref(self, *args, **kwargs):
            raise AssertionError("无法验证 base sha 时不应创建远端分支")

        async def create_commit(self, *args, **kwargs):
            raise AssertionError("无法验证 base sha 时不应创建 commit")

        async def create_pull_request(self, *args, **kwargs):
            raise AssertionError("无法验证 base sha 时不应创建 PR")

    common = {
        "repo": "owner/name",
        "workspace": repo,
        "verify_command": _passing(),
        "model_name": "test-model",
    }
    import asyncio

    dry_run = asyncio.run(
        ChangePipeline(github=object(), push_enabled=False, **common).run(request)
    )
    assert dry_run.bundle is not None

    with pytest.raises(RuntimeError, match="commit_exists"):
        asyncio.run(
            ChangePipeline(
                github=NoCommitProbeGitHub(),
                push_enabled=True,
                **common,
            ).run(
                request,
                approval=ChangeApproval(
                    approver="alice",
                    trace_id="trace-1",
                    bundle_hash=dry_run.bundle.bundle_hash,
                ),
            )
        )


def test_push_requires_trace_id_for_traceable_export(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    request = replace(_request(), trace_id="")

    class NoRemoteWriteGitHub:
        async def commit_exists(self, repo, sha):
            return True

        async def create_ref(self, *args, **kwargs):
            raise AssertionError("缺少 trace_id 时不应创建远端分支")

        async def create_commit(self, *args, **kwargs):
            raise AssertionError("缺少 trace_id 时不应创建 commit")

        async def create_pull_request(self, *args, **kwargs):
            raise AssertionError("缺少 trace_id 时不应创建 PR")

    common = {
        "repo": "owner/name",
        "workspace": repo,
        "verify_command": _passing(),
        "model_name": "test-model",
    }
    import asyncio

    dry_run = asyncio.run(
        ChangePipeline(github=object(), push_enabled=False, **common).run(request)
    )
    assert dry_run.bundle is not None

    with pytest.raises(ValueError, match="trace_id"):
        asyncio.run(
            ChangePipeline(
                github=NoRemoteWriteGitHub(),
                push_enabled=True,
                **common,
            ).run(
                request,
                approval=ChangeApproval(
                    approver="alice",
                    trace_id="",
                    bundle_hash=dry_run.bundle.bundle_hash,
                ),
            )
        )


def test_bundle_hash_covers_commit_metadata_and_trace(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    bundle = build_change_bundle(
        workspace=repo,
        base_sha=_git(["rev-parse", "HEAD"], repo),
        branch="moa/change-1-trace-1",
        title="fix: correct add",
        body="first body",
        verify_command=_passing(),
        verify_exit_code=0,
        verify_output="",
        model="test-model",
        trace_id="trace-1",
    )
    variants = (
        replace(bundle, body="second body"),
        replace(bundle, title="fix: another title"),
        replace(bundle, files=(replace(bundle.files[0], after_hash="0" * 64),)),
        replace(bundle, model="another-model"),
        replace(bundle, trace_id="trace-2"),
    )

    assert all(item.bundle_hash != bundle.bundle_hash for item in variants)


def test_bundle_hash_covers_git_file_mode(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    bundle = build_change_bundle(
        workspace=repo,
        base_sha=_git(["rev-parse", "HEAD"], repo),
        branch="moa/change-mode",
        title="fix: mode",
        body="",
        verify_command=_passing(),
        verify_exit_code=0,
        verify_output="",
        model="test-model",
    )

    changed_mode = replace(
        bundle,
        files=(replace(bundle.files[0], mode="100755"),),
    )

    assert bundle.files[0].mode == "100644"
    assert changed_mode.bundle_hash != bundle.bundle_hash


@pytest.mark.skipif(os.name == "nt", reason="Windows does not expose POSIX executable bits")
def test_bundle_tracks_removing_the_executable_bit(repo: Path) -> None:
    script = repo / "run.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o755)
    first = build_change_bundle(
        workspace=repo,
        base_sha=_git(["rev-parse", "HEAD"], repo),
        branch="moa/change-executable",
        title="fix: executable",
        body="",
        verify_command=_passing(),
        verify_exit_code=0,
        verify_output="",
        model="test-model",
    )
    script.chmod(0o644)
    second = build_change_bundle(
        workspace=repo,
        base_sha=_git(["rev-parse", "HEAD"], repo),
        branch="moa/change-executable",
        title="fix: executable",
        body="",
        verify_command=_passing(),
        verify_exit_code=0,
        verify_output="",
        model="test-model",
    )

    first_change = next(item for item in first.files if item.path == "run.sh")
    second_change = next(item for item in second.files if item.path == "run.sh")
    assert first_change.mode == "100755"
    assert second_change.mode == "100644"
    assert first.bundle_hash != second.bundle_hash


def test_bundle_records_symlink_mode_and_link_target_hash(repo: Path) -> None:
    target = repo / "target.txt"
    target.write_text("target\n", encoding="utf-8")
    link = repo / "link.txt"
    try:
        os.symlink("target.txt", link)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不允许创建符号链接")

    bundle = build_change_bundle(
        workspace=repo,
        base_sha=_git(["rev-parse", "HEAD"], repo),
        branch="moa/change-link",
        title="fix: link",
        body="",
        verify_command=_passing(),
        verify_exit_code=0,
        verify_output="",
        model="test-model",
    )
    change = next(item for item in bundle.files if item.path == "link.txt")

    assert change.mode == "120000"
    assert change.after_hash == hashlib.sha256(b"target.txt").hexdigest()


def test_push_payload_preserves_symlink_mode_and_content(repo: Path) -> None:
    target = repo / "target.txt"
    target.write_text("target\n", encoding="utf-8")
    link = repo / "link.txt"
    try:
        os.symlink("target.txt", link)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不允许创建符号链接")

    pipeline = ChangePipeline(
        github=object(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
    )
    bundle = build_change_bundle(
        workspace=repo,
        base_sha=_git(["rev-parse", "HEAD"], repo),
        branch="moa/change-link",
        title="fix: link",
        body="",
        verify_command=_passing(),
        verify_exit_code=0,
        verify_output="",
        model="test-model",
    )
    payload = {item["path"]: item for item in pipeline._file_payload(bundle)}

    assert payload["link.txt"]["mode"] == "120000"
    assert base64.b64decode(payload["link.txt"]["content_b64"]) == b"target.txt"


@pytest.mark.parametrize(
    ("verify_command", "model_name", "request_repo", "expected_status", "error_match"),
    [
        (_passing(), "test-model", "other/name", None, "request repo"),
        ((), "test-model", "owner/name", ChangeStatus.NO_VERIFY_COMMAND, None),
        (_passing(), "  ", "owner/name", ChangeStatus.MODEL_NOT_CONFIGURED, None),
    ],
)
def test_agent_does_not_run_when_preflight_rejects(
    repo: Path,
    verify_command: tuple[str, ...],
    model_name: str,
    request_repo: str,
    expected_status: ChangeStatus | None,
    error_match: str | None,
) -> None:
    agent_calls: list[str] = []

    class RecordingAgent:
        async def run(self, *, workspace: Path, goal: str) -> str:
            agent_calls.append(goal)
            return ""

    pipeline = ChangePipeline(
        github=object(),
        repo="owner/name",
        workspace=repo,
        verify_command=verify_command,
        model_name=model_name,
    )
    request = replace(_request(), repo=request_repo)

    import asyncio

    if error_match is not None:
        with pytest.raises(ValueError, match=error_match):
            asyncio.run(pipeline.run(request, agent=RecordingAgent()))
    else:
        result = asyncio.run(pipeline.run(request, agent=RecordingAgent()))
        assert result.status is expected_status
    assert agent_calls == []


def test_prepare_bundle_has_no_remote_side_effect(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    calls: list[str] = []

    class ExplodingGitHub:
        def __getattr__(self, name: str) -> object:
            calls.append(name)
            raise AssertionError(f"prepare must not touch GitHub: {name}")

    pipeline = ChangePipeline(
        github=ExplodingGitHub(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
        push_enabled=True,
    )

    import asyncio

    prepared = asyncio.run(pipeline.prepare_bundle(_request()))

    assert prepared.status is ChangeStatus.VERIFIED
    assert prepared.bundle is not None
    assert calls == []


def test_publish_bundle_does_not_run_verification_again(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    verify_calls = 0

    class RecordingGitHub:
        async def commit_exists(self, repo, sha):
            return True

        async def create_ref(self, repo, branch, base_sha):
            return {"ref": branch}

        async def create_commit(self, repo, **kwargs):
            return "b" * 40

        async def create_pull_request(self, repo, **kwargs):
            return _pr_ref()

    async def record_approval(**kwargs):
        return None

    pipeline = ChangePipeline(
        github=RecordingGitHub(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
        push_enabled=True,
        approval_recorder=record_approval,
    )

    async def counted_verify():
        nonlocal verify_calls
        verify_calls += 1
        return await ChangePipeline._verify(pipeline)

    pipeline._verify = counted_verify  # type: ignore[method-assign]

    import asyncio

    prepared = asyncio.run(pipeline.prepare_bundle(_request()))
    assert prepared.bundle is not None
    published = asyncio.run(
        pipeline.publish_bundle(
            prepared.bundle,
            ChangeApproval(
                approver="alice",
                trace_id="trace-1",
                bundle_hash=prepared.bundle.bundle_hash,
            ),
        )
    )

    assert verify_calls == 1
    assert published.status is ChangeStatus.PUSHED
    assert published.commit_sha == "b" * 40
    assert published.pull_request == _pr_ref()


def test_publish_rejects_a_bundle_changed_after_prepare(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    class NoRemoteWriteGitHub:
        async def commit_exists(self, repo, sha):
            return True

        async def create_ref(self, *args, **kwargs):
            raise AssertionError("changed bundle must not create a ref")

    pipeline = ChangePipeline(
        github=NoRemoteWriteGitHub(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
        push_enabled=True,
    )

    import asyncio

    prepared = asyncio.run(pipeline.prepare_bundle(_request()))
    assert prepared.bundle is not None
    (repo / "app.py").write_text("def add(a, b):\n    return 999\n", encoding="utf-8")

    with pytest.raises(ChangeBundleChanged, match="changed after bundle"):
        asyncio.run(
            pipeline.publish_bundle(
                prepared.bundle,
                ChangeApproval(
                    approver="alice",
                    trace_id="trace-1",
                    bundle_hash=prepared.bundle.bundle_hash,
                ),
            )
        )


def test_publish_rejects_a_bundle_file_deleted_after_prepare(repo: Path) -> None:
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    class ExplodingGitHub:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"missing file must not touch GitHub: {name}")

    async def record_approval(**kwargs):
        return None

    pipeline = ChangePipeline(
        github=ExplodingGitHub(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
        push_enabled=True,
        approval_recorder=record_approval,
    )

    import asyncio

    prepared = asyncio.run(pipeline.prepare_bundle(_request()))
    assert prepared.bundle is not None
    (repo / "app.py").unlink()

    with pytest.raises(ChangeBundleChanged, match="changed after bundle"):
        asyncio.run(
            pipeline.publish_bundle(
                prepared.bundle,
                ChangeApproval(
                    approver="alice",
                    trace_id="trace-1",
                    bundle_hash=prepared.bundle.bundle_hash,
                ),
            )
        )

@pytest.mark.asyncio
async def test_publish_redacts_title_and_body_before_any_remote_write(repo: Path) -> None:
    """ADR-035：外发到 GitHub 的 title/body 必须先过 redact——PR 正文与 commit
    message 一旦写进 GitHub 就是删不干净的长期留痕。"""
    (repo / "app.py").write_text(
        "def add(a, b):" + chr(10) + "    return a + b" + chr(10), encoding="utf-8"
    )
    gh_token = "ghp_" + "a" * 36
    request = _request()
    request = replace(request, title=f"fix: correct add [{gh_token}]",
                      body=f"agent change with {gh_token} inside")
    seen: dict[str, str] = {}

    class RecordingGitHub:
        async def commit_exists(self, repo, sha):
            return True

        async def create_ref(self, repo, branch, base_sha):
            return {}

        async def create_commit(self, repo, **kwargs):
            seen["commit_message"] = kwargs["message"]
            return "b" * 40

        async def create_pull_request(self, repo, **kwargs):
            seen["pr_title"] = kwargs["title"]
            seen["pr_body"] = kwargs["body"]
            return _pr_ref()

    pipeline = ChangePipeline(
        github=RecordingGitHub(),
        repo="owner/name",
        workspace=repo,
        verify_command=_passing(),
        model_name="test-model",
        base_branch="main",
        push_enabled=True,
    )
    prepared = await pipeline.prepare_bundle(request)
    assert prepared.bundle is not None

    result = await pipeline.publish_bundle(
        prepared.bundle,
        ChangeApproval(
            approver="alice",
            trace_id="trace-1",
            bundle_hash=prepared.bundle.bundle_hash,
            run_id="run-1",
        ),
    )

    assert result.status is ChangeStatus.PUSHED
    assert gh_token not in seen["pr_title"]
    assert gh_token not in seen["pr_body"]
    assert gh_token not in seen["commit_message"]
    assert seen["pr_title"] == "fix: correct add [[REDACTED:github-token]]"
    assert "[REDACTED:github-token]" in seen["pr_body"]
    assert "[REDACTED:github-token]" in seen["commit_message"]
