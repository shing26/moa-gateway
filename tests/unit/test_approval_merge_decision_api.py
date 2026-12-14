"""Web 合并决定端点回归（W-P2 契约 §3.3、AC7–AC9）。

所有远端写都用 fake GitHub / fake PostgresMergeStore；不触碰真实 PR、真实 DSN
或真实 run/log 目录。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.config import settings
from app.main import app
from apps.code_review_pipeline.change.refs import PullRequestRef
from apps.code_review_pipeline.delivery.models import (
    SCHEMA_VERSION,
    DeliveryRequest,
    DeliveryRun,
    DeliveryRunState,
    DeliveryUsage,
    PushOutcome,
)
from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore
from apps.code_review_pipeline.merge_state import InvalidMergeTransition, MergeState
from apps.code_review_pipeline.merge_store import MergeRecord, MergeStore, PostgresMergeStore
from apps.code_review_pipeline.routing.github_client import MergeOutcome
from tests.support import app_client

APPROVER_VALUE = "fake-merge-value"
LABEL = "approver"
PATH = "/dashboard/api/product/runs/run-merge/merge-decision"
HEAD_SHA = "d" * 40
IDENTITY = ("owner/name", 42, HEAD_SHA)
TASK_KEY = f"owner/name#42@{HEAD_SHA}"


class FakePgMergeStore(PostgresMergeStore):
    def __init__(self, record: MergeRecord | None = None) -> None:
        self._records: dict[tuple[str, int, str], MergeRecord] = {}
        if record is not None:
            self._records[record.identity] = record

    def get(self, identity):
        return self._records.get(identity)

    def transition(self, identity, action, *, at, **updates):
        from dataclasses import replace

        record = self._records.get(identity)
        if record is None:
            raise KeyError(identity)
        state = getattr(action, "value", str(action))
        next_state = {
            ("awaiting_approval", "approve"): "merging",
            ("awaiting_approval", "reject"): "rejected",
            ("merging", "complete"): "merged",
            ("merging", "fail"): "failed",
        }.get((record.state, state))
        if next_state is None:
            raise InvalidMergeTransition(MergeState(record.state), action)
        updated = replace(
            record,
            state=next_state,
            transitions=(*record.transitions, {"from": record.state, "to": next_state, "action": state, "at": at}),
            **updates,
        )
        self._records[identity] = updated
        return updated


class FakeGitHub:
    def __init__(self, *, pr: dict | None = None, get_pr_error: Exception | None = None, outcome: MergeOutcome | None = None) -> None:
        self.pr = pr if pr is not None else {"mergeable": True, "mergeable_state": "clean", "user": {"login": "author"}}
        self.get_pr_error = get_pr_error
        self.outcome = outcome or MergeOutcome(merged=True, status="merged", sha="f" * 40)
        self.merge_calls: list[tuple[Any, int, str]] = []

    async def get_pr(self, repo, pr_number):
        if self.get_pr_error is not None:
            raise self.get_pr_error
        return self.pr

    async def merge_pr(self, repo, pr_number, *, sha):
        self.merge_calls.append((repo, pr_number, sha))
        return self.outcome


def _run() -> DeliveryRun:
    now = datetime.now(UTC)
    return DeliveryRun(
        schema_version=SCHEMA_VERSION,
        run_id="run-merge",
        trace_id="trace-1",
        request=DeliveryRequest(
            trace_id="trace-1", repo="owner/name", base_sha="a" * 40,
            base_branch="main", branch="moa/fix", goal="fix", title="fix", body="",
        ),
        topology="single",
        state=DeliveryRunState.AWAITING_MERGE_APPROVAL,
        attempts=(),
        verification=None,
        verifier_verdicts=(),
        bundle=None,
        push=PushOutcome(
            branch="moa/fix",
            commit_sha=HEAD_SHA,
            pull_request=PullRequestRef(number=42, url="https://github.com/owner/name/pull/42", head_sha=HEAD_SHA),
        ),
        merge=MergeRecord(
            repo="owner/name", pr_number=42, head_sha=HEAD_SHA,
            state="awaiting_approval", ci_state="success", bundle_hash="b" * 64,
            transitions=({"from": "watching", "to": "awaiting_approval", "action": "ci_green", "at": (now).isoformat()},),
        ),
        usage=DeliveryUsage(),
        failure=None,
        started_at=now,
        updated_at=now,
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    run_dir = tmp_path / "delivery-runs"
    run_dir.mkdir()
    log_dir = tmp_path / "audit-logs"
    log_dir.mkdir()
    monkeypatch.setattr(settings, "delivery_run_record_dir", str(run_dir))
    monkeypatch.setattr(settings, "log_dir", str(log_dir))
    monkeypatch.setattr(settings, "hitl_web_approver_token", APPROVER_VALUE)
    monkeypatch.setattr(settings, "hitl_web_approver_label", LABEL)
    monkeypatch.setattr(settings, "github_approver_logins", (LABEL,))
    DeliveryRunStore(run_dir)._write(_run())
    captured: list[dict[str, Any]] = []
    import app.audit.recorder as recorder_mod
    import app.middleware.request_logger as request_logger_mod
    import apps.code_review_pipeline.delivery.audit as delivery_audit_mod
    import apps.code_review_pipeline.task_audit as task_audit_mod

    async def capture(entry):
        captured.append(entry.to_audit_dict())

    monkeypatch.setattr(recorder_mod, "record", capture)
    monkeypatch.setattr(task_audit_mod, "record", capture)
    monkeypatch.setattr(request_logger_mod, "record_audit_entry", capture)
    monkeypatch.setattr(delivery_audit_mod, "record_audit", capture)
    store = FakePgMergeStore(_run().merge)
    github = FakeGitHub()
    monkeypatch.setattr(app.state, "p2_merge_store", store, raising=False)
    monkeypatch.setattr(app.state, "p2_github_factory", lambda: github, raising=False)
    return run_dir, captured, store, github


def _headers(token: str | None = APPROVER_VALUE) -> dict[str, str]:
    result = {"Content-Type": "application/json"}
    if token is not None:
        result["X-HITL-Approver-Token"] = token
    return result


def _post(client, body: dict | None = None, token=APPROVER_VALUE, path: str = PATH):
    return client.post(
        path,
        headers=_headers(token),
        json=body or {"decision": "approve", "reason": "ci green", "head_sha": HEAD_SHA},
    )


def test_auth_matrix(env, monkeypatch):
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        assert client.post(PATH, json={"decision": "approve", "reason": "x", "head_sha": HEAD_SHA}).status_code == 401
    with app_client(app) as client:
        assert client.post(PATH, json={"decision": "approve", "reason": "x", "head_sha": HEAD_SHA}, headers={"Content-Type": "application/json"}).status_code == 403
        assert _post(client, token="wrong").status_code == 403
        monkeypatch.setattr(settings, "hitl_web_approver_token", "")
        assert _post(client).status_code == 503
        monkeypatch.setattr(settings, "hitl_web_approver_token", APPROVER_VALUE)
        monkeypatch.setattr(settings, "gateway_allow_insecure", "1")
        assert _post(client, token="wrong").status_code == 403
    assert env[3].merge_calls == []
    assert env[1] == []


def test_invalid_request_and_stale_head_sha(env):
    run_dir, captured, store, github = env
    with app_client(app) as client:
        assert _post(client, body={"decision": "approve", "reason": "", "head_sha": HEAD_SHA}).status_code == 400
        assert _post(client, body={"decision": "approve", "reason": "x" * 501, "head_sha": HEAD_SHA}).status_code == 400
        response = _post(client, body={"decision": "approve", "reason": "x", "head_sha": "0" * 40})
    assert response.status_code == 409
    assert response.json()["error"] == "stale_head_sha"
    assert github.merge_calls == []
    assert store.get(IDENTITY).state == "awaiting_approval"
    assert captured == []


def test_approve_merges_and_writes_audit(env):
    run_dir, captured, store, github = env
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "merged"
    assert body["merge_state"] == "merged"
    assert github.merge_calls == [(github.merge_calls[0][0], 42, HEAD_SHA)]
    record = store.get(IDENTITY)
    assert record.state == "merged"
    assert record.approver == LABEL
    assert record.merged_sha == "f" * 40
    human = [row for row in captured if row.get("agent_name") == "human_decision"]
    assert len(human) == 1
    assert human[0]["channel"] == "web"
    assert human[0]["identity_verified"] is False
    assert "reason" not in human[0]
    route_rows = [row for row in captured if row.get("guard_action") == "merge_approval_web_approve"]
    assert len(route_rows) == 1
    assert "ci green" in route_rows[0]["agent_output"]


def test_reject_does_not_merge(env):
    run_dir, captured, store, github = env
    with app_client(app) as client:
        response = _post(client, body={"decision": "reject", "reason": "no", "head_sha": HEAD_SHA})
    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    assert github.merge_calls == []
    assert store.get(IDENTITY).state == "rejected"
    assert len([row for row in captured if row.get("agent_name") == "human_decision"]) == 1


@pytest.mark.parametrize("status", ["not_mergeable", "sha_mismatch", "forbidden", "refused"])
def test_merge_failure_statuses_map_409(env, status):
    run_dir, captured, store, github = env
    github.outcome = MergeOutcome(merged=False, status=status, message="failed")
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 409
    assert response.json()["error"] == "merge_failed"
    assert response.json()["status"] == status
    assert store.get(IDENTITY).state == "failed"
    assert len([row for row in captured if row.get("agent_name") == "human_decision"]) == 1


def test_get_pr_error_maps_502_and_fails_record(env):
    run_dir, captured, store, github = env
    real_get_pr = github.get_pr
    calls = {"n": 0}

    async def flaky_get_pr(repo, number):
        calls["n"] += 1
        if calls["n"] == 1:
            return await real_get_pr(repo, number)
        raise RuntimeError("github down")

    github.get_pr = flaky_get_pr
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 502
    assert response.json()["error"] == "github_error"
    assert store.get(IDENTITY).state == "failed"
    assert github.merge_calls == []
    assert len([row for row in captured if row.get("agent_name") == "human_decision"]) == 1


def test_stale_state_returns_409_without_audit(env):
    run_dir, captured, store, github = env
    current = store.get(IDENTITY)
    from dataclasses import replace

    store._records[IDENTITY] = replace(current, state="rejected")
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 409
    assert response.json()["error"] == "stale"
    assert github.merge_calls == []
    assert captured == []


def test_prechecks_fail_closed_without_mutation(env, monkeypatch):
    run_dir, captured, store, github = env
    with app_client(app) as client:
        monkeypatch.setattr(app.state, "p2_merge_store", MergeStore())
        response = _post(client)
        assert response.status_code == 503
        assert response.json()["error"] == "merge_store_unavailable"
        monkeypatch.setattr(app.state, "p2_merge_store", store)
        monkeypatch.setattr(app.state, "p2_github_factory", lambda: (_ for _ in ()).throw(RuntimeError("no token")))
        response = _post(client)
        assert response.status_code == 503
        assert response.json()["error"] == "github_not_configured"
    assert store.get(IDENTITY).state == "awaiting_approval"
    assert github.merge_calls == []
    assert captured == []


def test_self_approval_precheck_does_not_execute(env, monkeypatch):
    run_dir, captured, store, github = env
    monkeypatch.setattr(settings, "github_approver_logins", (LABEL,))
    github.pr = {"mergeable": True, "user": {"login": LABEL}}
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 409
    assert response.json()["error"] == "self_approval"
    assert github.merge_calls == []
    assert store.get(IDENTITY).state == "awaiting_approval"
    assert captured == []


def test_audit_failure_returns_502_state_changed(env, monkeypatch):
    run_dir, captured, store, github = env
    import apps.code_review_pipeline.task_audit as task_audit_mod

    async def fail(entry):
        raise RuntimeError("wal full")

    monkeypatch.setattr(task_audit_mod, "record", fail)
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 502
    body = response.json()
    assert body["error"] == "audit_failed"
    assert body["state_changed"] is True
    assert store.get(IDENTITY).state == "merging" or store.get(IDENTITY).state == "merged"


def test_missing_run_returns_404(env):
    run_dir, captured, store, github = env
    (run_dir / "run-merge.json").unlink()
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 404
    assert response.json()["error"] == "not_found"
    assert github.merge_calls == []
    assert captured == []


def test_missing_record_and_missing_snapshot_are_stale(env):
    run_dir, captured, store, github = env
    store._records.clear()
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 409
    assert response.json()["error"] == "stale"
    assert response.json()["state"] == "missing"
    assert github.merge_calls == []
    assert captured == []

    from dataclasses import replace

    from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore

    run = DeliveryRunStore(run_dir).load("run-merge")
    DeliveryRunStore(run_dir)._write(replace(run, merge=None))
    with app_client(app) as client:
        snapshot = _post(client)
    assert snapshot.status_code == 409
    assert snapshot.json()["error"] == "stale"
    assert snapshot.json()["state"] == "missing"
    assert captured == []


def test_approve_syncs_run_snapshot(env):
    run_dir, captured, store, github = env
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 200
    payload = json.loads((run_dir / "run-merge.json").read_text(encoding="utf-8"))
    assert payload["state"] == "merged"
    assert payload["merge"]["state"] == "merged"


def test_repeat_request_after_merge_is_stale_no_duplicate(env):
    run_dir, captured, store, github = env
    with app_client(app) as client:
        first = _post(client)
        second = _post(client)
    assert first.status_code == 200
    assert second.status_code == 409
    assert second.json()["error"] == "stale"
    assert len(github.merge_calls) == 1
    assert store.get(IDENTITY).state == "merged"
    human = [row for row in captured if row.get("agent_name") == "human_decision"]
    assert len(human) == 1


def test_executor_invalid_transition_maps_stale_without_audit(env, monkeypatch):
    from apps.code_review_pipeline.merge_executor import MergeNotFound
    from apps.code_review_pipeline.merge_state import InvalidMergeTransition, MergeAction, MergeState

    run_dir, captured, store, github = env
    from app.config import settings as settings_mod

    monkeypatch.setattr(
        settings_mod,
        "github_approver_logins",
        (LABEL,),
    )

    class FailingExecutor:
        def __init__(self, store_obj, github_obj) -> None:
            pass

        async def execute(self, task_key, decision, approver):
            raise InvalidMergeTransition(MergeState.MERGED, MergeAction.APPROVE)

    monkeypatch.setattr(app.state, "p2_merge_executor_factory", lambda s, g: FailingExecutor(s, g), raising=False)
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 409
    assert response.json()["error"] == "stale"
    assert response.json()["state"] == "merged"
    assert github.merge_calls == []
    assert captured == []

    class MissingExecutor:
        def __init__(self, store_obj, github_obj) -> None:
            pass

        async def execute(self, task_key, decision, approver):
            raise MergeNotFound("gone")

    monkeypatch.setattr(app.state, "p2_merge_executor_factory", lambda s, g: MissingExecutor(s, g), raising=False)
    with app_client(app) as client:
        second = _post(client)
    assert second.status_code == 409
    assert second.json()["error"] == "stale"
    assert second.json()["state"] == "missing"
    assert captured == []
