"""Web 推送决定端点回归（W-P2 契约 §3.3、AC1–AC6）。

所有写路径只用临时目录 + 假存储；不触碰真实 run/log/Redis。
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.config import settings
from app.engine import HitlRequest, SessionStore
from app.main import app
from apps.code_review_pipeline.change.bundle import ChangeBundle, FileChange
from apps.code_review_pipeline.delivery.feishu_approval import (
    PUSH_APPROVAL_KIND,
    read_decision,
)
from apps.code_review_pipeline.delivery.models import (
    SCHEMA_VERSION,
    DeliveryRequest,
    DeliveryRun,
    DeliveryRunState,
    DeliveryUsage,
)
from apps.code_review_pipeline.delivery.push_approval_registry import write_pending
from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore
from tests.support import app_client

APPROVER_VALUE = "fake-push-value"
LABEL = "approver"
PATH = "/dashboard/api/product/runs/run-push/push-decision"


class FakeStorage:
    def __init__(self, *, using_memory: bool = False) -> None:
        self.using_memory = using_memory
        self.data: dict[str, str] = {}
        self.decision_writes = 0
        self.decision_ttls: list[int | None] = []

    def key(self, hitl_id: str) -> str:
        return f"moa:hitl:{hitl_id}"

    def get(self, key: str) -> str | None:
        return self.data.get(key)

    def set(self, key: str, value: str, ttl: int | None = None) -> None:
        self.data[key] = value
        if key.startswith("moa:delivery_push_decision:"):
            self.decision_writes += 1
            self.decision_ttls.append(ttl)

    def pop(self, key: str) -> str | None:
        return self.data.pop(key, None)

    def delete(self, key: str) -> None:
        self.data.pop(key, None)

    def clear(self) -> None:
        self.data.clear()


def _bundle() -> ChangeBundle:
    return ChangeBundle(
        base_sha="a" * 40,
        branch="moa/fix",
        title="fix",
        body="",
        files=(FileChange(path="a.py", kind="modified", before_hash="x", after_hash="y"),),
        patch="diff",
        patch_hash="p" * 64,
        verify_command=("pytest",),
        verify_exit_code=0,
        verify_output="ok",
        model="test",
        trace_id="trace-1",
        verify_output_hash="o" * 64,
    )


BUNDLE_HASH = _bundle().bundle_hash


def _save_hitl(store: SessionStore, *, bundle_hash: str = BUNDLE_HASH, operator_login: str = "alice") -> None:
    store.store_hitl(
        "hitl-1",
        HitlRequest(
            session_id="delivery:run-push",
            trace_id="hitl-1",
            agent_output="approval",
            intent=PUSH_APPROVAL_KIND,
            agent_name="delivery_push_gate",
            channel="feishu",
            target="oc_chat",
            created_at=time.time() - 10,
            hitl_kind=PUSH_APPROVAL_KIND,
            delivery_payload={
                "run_id": "run-push",
                "repo": "owner/name",
                "bundle_hash": bundle_hash,
                "operator_login": operator_login,
            },
        ),
    )


def _save_run(run_dir: Path) -> None:
    now = datetime.now(UTC)
    run = DeliveryRun(
        schema_version=SCHEMA_VERSION,
        run_id="run-push",
        trace_id="trace-1",
        request=DeliveryRequest(
            trace_id="trace-1", repo="owner/name", base_sha="a" * 40,
            base_branch="main", branch="moa/fix", goal="fix", title="fix", body="",
        ),
        topology="single",
        state=DeliveryRunState.READY_FOR_PUSH_APPROVAL,
        attempts=(),
        verification=None,
        verifier_verdicts=(),
        bundle=_bundle(),
        push=None,
        merge=None,
        usage=DeliveryUsage(),
        failure=None,
        started_at=now,
        updated_at=now,
    )
    # 同步写盘：测试与异步事件循环都能用，且不牵涉真实目录。
    DeliveryRunStore(run_dir)._write(run)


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
    monkeypatch.setattr(settings, "github_approver_logins", (LABEL, "Alice"))
    monkeypatch.setattr(settings, "gateway_allow_insecure", "")
    monkeypatch.setattr(settings, "feishu_push_approval_timeout_s", 30)
    storage = FakeStorage()
    store = SessionStore(storage=storage)
    _save_hitl(store)
    write_pending(
        run_dir,
        hitl_id="hitl-1",
        run_id="run-push",
        repo="owner/name",
        branch="moa/fix",
        card_message_id="om_card_1",
        target="oc_chat",
        created_at=time.time() - 10,
        expires_at=time.time() + 300,
    )
    captured: list[dict[str, Any]] = []

    import app.audit.recorder as recorder_mod
    import app.middleware.request_logger as request_logger_mod

    async def capture(entry):
        captured.append(entry.to_audit_dict())

    monkeypatch.setattr(recorder_mod, "record", capture)
    monkeypatch.setattr(request_logger_mod, "record_audit_entry", capture)
    monkeypatch.setattr(app.state, "p2_session_store", store, raising=False)
    return run_dir, captured, storage, store


def _headers(token: str | None = APPROVER_VALUE) -> dict[str, str]:
    result = {"Content-Type": "application/json"}
    if token is not None:
        result["X-HITL-Approver-Token"] = token
    return result


def _post(client, body: dict | None = None, token=APPROVER_VALUE, path: str = PATH):
    return client.post(
        path,
        headers=_headers(token),
        json=body or {"hitl_id": "hitl-1", "decision": "approve", "reason": "looks good"},
    )


def test_auth_matrix_and_insecure_no_bypass(env, monkeypatch):
    from fastapi.testclient import TestClient

    _save_run(env[0])
    with TestClient(app) as client:
        assert client.post(PATH, json={"hitl_id": "hitl-1", "decision": "approve", "reason": "x"}).status_code == 401
    with app_client(app) as client:
        assert client.post(PATH, json={"hitl_id": "hitl-1", "decision": "approve", "reason": "x"}, headers={"Content-Type": "application/json"}).status_code == 403
        assert _post(client, token="wrong").status_code == 403
        monkeypatch.setattr(settings, "hitl_web_approver_token", "")
        assert _post(client).status_code == 503
        monkeypatch.setattr(settings, "hitl_web_approver_token", APPROVER_VALUE)
        monkeypatch.setattr(settings, "gateway_allow_insecure", "1")
        assert _post(client, token="wrong").status_code == 403
    assert env[2].decision_writes == 0
    assert env[1] == []


def test_invalid_request_has_no_side_effects(env):
    _save_run(env[0])
    with app_client(app) as client:
        for body in (
            {"hitl_id": "hitl-1", "decision": "maybe", "reason": "x"},
            {"hitl_id": "hitl-1", "decision": "approve", "reason": ""},
            {"hitl_id": "hitl-1", "decision": "approve", "reason": "x" * 501},
        ):
            assert _post(client, body=body).status_code == 400
    assert env[2].decision_writes == 0
    assert env[1] == []


def test_approve_writes_web_decision_and_route_audit(env):
    run_dir, captured, storage, store = env
    _save_run(run_dir)
    sidecar = run_dir / ".push-approvals" / "hitl-1.json"
    before = sidecar.read_bytes()
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["decision"] == "approve"
    assert body["gate"] == "web_token_github_allowlist"
    assert read_decision(store, "hitl-1") == {
        "decision": "approve",
        "approver": LABEL,
        "channel": "web",
        "identity_verified": False,
        "gate": "web_token_github_allowlist",
        "bundle_hash": BUNDLE_HASH,
        "reason": "looks good",
    }
    assert storage.decision_ttls == [90]
    assert store.get_hitl("hitl-1") is None
    assert sidecar.read_bytes() == before
    assert len(captured) == 1
    assert captured[0]["guard_action"] == "push_approval_web_approve"
    assert captured[0]["hitl_operator"] == LABEL
    assert "looks good" in captured[0]["agent_output"]


def test_bundle_mismatch_writes_reject_and_returns_409(env):
    run_dir, captured, storage, store = env
    _save_run(run_dir)
    _save_hitl(store, bundle_hash="c" * 64)
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 409, response.text
    assert response.json()["error"] == "bundle_mismatch"
    decision = read_decision(store, "hitl-1")
    assert decision["decision"] == "reject"
    assert decision["reason"] == "bundle_mismatch"
    assert len(captured) == 1
    assert captured[0]["guard_action"] == "push_approval_web_bundle_mismatch"


def test_expired_does_not_claim(env):
    run_dir, captured, storage, store = env
    _save_run(run_dir)
    sidecar = run_dir / ".push-approvals" / "hitl-1.json"
    payload = json.loads(sidecar.read_text(encoding="utf-8"))
    payload["expires_at"] = time.time() - 1
    sidecar.write_text(json.dumps(payload), encoding="utf-8")
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 410
    assert response.json()["error"] == "expired"
    assert store.get_hitl("hitl-1") is not None
    assert storage.decision_writes == 0
    assert captured == []


def test_identity_gates_do_not_claim(env, monkeypatch):
    run_dir, captured, storage, store = env
    _save_run(run_dir)
    with app_client(app) as client:
        monkeypatch.setattr(settings, "github_approver_logins", ())
        response = _post(client)
        assert response.status_code == 403
        assert response.json()["error"] == "approver_not_allowlisted"
        monkeypatch.setattr(settings, "github_approver_logins", (LABEL,))
        _save_hitl(store, operator_login=LABEL)
        response = _post(client)
        assert response.status_code == 409
        assert response.json()["error"] == "self_approval"
        _save_hitl(store, operator_login="")
        response = _post(client)
        assert response.status_code == 409
        assert response.json()["error"] == "operator_unverified"
    assert storage.decision_writes == 0
    assert captured == []


def test_storage_unavailable_does_not_claim(env):
    run_dir, captured, storage, store = env
    _save_run(run_dir)
    storage.using_memory = True
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 503
    assert response.json()["error"] == "storage_unavailable"
    assert store.get_hitl("hitl-1") is not None
    assert storage.decision_writes == 0
    assert captured == []


def test_already_decided_is_read_only_echo(env):
    run_dir, captured, storage, store = env
    _save_run(run_dir)
    with app_client(app) as client:
        first = _post(client)
        second = _post(client, body={"hitl_id": "hitl-1", "decision": "reject", "reason": "second"})
    assert first.status_code == 200
    assert second.status_code == 409
    assert second.json()["error"] == "already_decided"
    assert second.json()["existing"]["channel"] == "web"
    assert storage.decision_writes == 1
    assert len(captured) == 1


def test_concurrent_requests_write_exactly_one_decision(env):
    run_dir, captured, storage, store = env
    _save_run(run_dir)
    with app_client(app) as client:
        first = _post(client, body={"hitl_id": "hitl-1", "decision": "approve", "reason": "first"})
        second = _post(client, body={"hitl_id": "hitl-1", "decision": "reject", "reason": "second"})
    assert first.status_code == 200
    assert second.status_code == 409
    assert storage.decision_writes == 1
    assert len(captured) == 1


@pytest.mark.asyncio
async def test_cli_consumes_web_decision_with_known_channel_limitation(env):
    from apps.code_review_pipeline.delivery.feishu_approval import FeishuPushApprovalPort

    run_dir, captured, storage, store = env
    _save_run(run_dir)
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 200

    class FakeCardSender:
        async def send_card_with_id(self, card):
            return "om_card_1"

        async def update_card(self, message_id, card):
            return True

    async def no_sleep(_):
        return None

    async def _async_login():
        return "alice"

    port = FeishuPushApprovalPort(
        card_sender=FakeCardSender(),
        session_store=store,
        run_store=DeliveryRunStore(run_dir),
        github=SimpleNamespace(get_authenticated_login=_async_login),
        settings_obj=SimpleNamespace(
            feishu_push_approval_enabled=True,
            delivery_approval_chat_id="oc_chat",
            feishu_app_id="cli_test",
            feishu_app_secret="secret",
            hitl_approver_ids=("ou_approver",),
            feishu_operator_open_id="ou_operator",
            gateway_allow_insecure="0",
            feishu_push_approval_timeout_s=30,
        ),
        poll_interval_s=0.01,
        sleep=no_sleep,
        clock=time.time,
        id_factory=lambda: "hitl-1",
        registry_dir=run_dir,
    )
    approval = await port.request(run_id="run-push", bundle=_bundle())
    assert approval is not None
    assert approval.approver == LABEL
    assert approval.bundle_hash == BUNDLE_HASH
    # B1-a 已知限制：decision channel=web，但领域层硬编码使返回值 channel=feishu。
    assert approval.channel == "feishu"
    assert not (run_dir / ".push-approvals" / "hitl-1.json").exists()


def test_push_post_paths_are_whitelisted(env):
    _save_run(env[0])
    with app_client(app) as client:
        assert _post(client).status_code == 200
        assert client.post("/dashboard/api/product/runs", json={}).status_code == 405


def test_reject_writes_web_decision_and_route_audit(env):
    run_dir, captured, storage, store = env
    _save_run(run_dir)
    with app_client(app) as client:
        response = _post(
            client,
            body={"hitl_id": "hitl-1", "decision": "reject", "reason": "not now"},
        )
    assert response.status_code == 200, response.text
    assert read_decision(store, "hitl-1") == {
        "decision": "reject",
        "approver": LABEL,
        "channel": "web",
        "identity_verified": False,
        "gate": "web_token_github_allowlist",
        "bundle_hash": BUNDLE_HASH,
        "reason": "not now",
    }
    assert storage.decision_ttls == [90]
    assert len(captured) == 1
    assert captured[0]["guard_action"] == "push_approval_web_reject"
    assert captured[0]["hitl_decision"] == "reject"


def test_invalid_json_and_non_object_400(env):
    _save_run(env[0])
    with app_client(app) as client:
        headers = {"Content-Type": "application/json", "X-HITL-Approver-Token": APPROVER_VALUE}
        assert client.post(PATH, headers=headers, content="{bad").status_code == 400
        assert client.post(PATH, headers=headers, content="[]").status_code == 400
    assert env[2].decision_writes == 0
    assert env[1] == []
    assert env[3].get_hitl("hitl-1") is not None


def test_missing_run_returns_404(env):
    run_dir, captured, storage, store = env
    _save_run(run_dir)
    (run_dir / "run-push.json").unlink()
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 404
    assert response.json()["error"] == "not_found"
    assert storage.decision_writes == 0
    assert captured == []
    assert store.get_hitl("hitl-1") is not None


def test_stale_pending_cases_do_not_claim(env):
    from dataclasses import replace

    run_dir, captured, storage, store = env
    _save_run(run_dir)
    original_sidecar = env_sidecar = run_dir / ".push-approvals" / "hitl-1.json"
    sidecar_bytes = env_sidecar.read_bytes()

    def attempt():
        with app_client(app) as client:
            return _post(client)

    env_sidecar.unlink()
    missing = attempt()
    assert missing.status_code == 409 and missing.json()["error"] == "stale_pending"

    payload = json.loads(sidecar_bytes.decode("utf-8"))
    payload["run_id"] = "other-run"
    env_sidecar.write_text(json.dumps(payload), encoding="utf-8")
    wrong_run = attempt()
    assert wrong_run.status_code == 409 and wrong_run.json()["error"] == "stale_pending"

    payload = json.loads(sidecar_bytes.decode("utf-8"))
    payload["state"] = "resolved"
    env_sidecar.write_text(json.dumps(payload), encoding="utf-8")
    wrong_state = attempt()
    assert wrong_state.status_code == 409 and wrong_state.json()["error"] == "stale_pending"

    env_sidecar.write_bytes(sidecar_bytes)
    hitl = store.get_hitl("hitl-1")
    store.store_hitl("hitl-1", replace(hitl, hitl_kind="chat", intent="chat"))
    wrong_kind = attempt()
    assert wrong_kind.status_code == 409 and wrong_kind.json()["error"] == "stale_pending"

    _save_hitl(store)
    hitl = store.get_hitl("hitl-1")
    store.store_hitl(
        "hitl-1",
        replace(
            hitl,
            delivery_payload={**hitl.delivery_payload, "run_id": "other-run"},
        ),
    )
    wrong_payload = attempt()
    assert wrong_payload.status_code == 409 and wrong_payload.json()["error"] == "stale_pending"
    assert storage.decision_writes == 0
    assert captured == []
    assert store.get_hitl("hitl-1") is not None


def test_hitl_unavailable_returns_409(env):
    run_dir, captured, storage, store = env
    _save_run(run_dir)
    store.remove_hitl("hitl-1")
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 409
    assert response.json()["error"] == "hitl_unavailable"
    assert storage.decision_writes == 0
    assert captured == []


def test_write_decision_false_returns_503_claimed(env, monkeypatch):
    from app.routes import product_surface as route_mod

    run_dir, captured, storage, store = env
    _save_run(run_dir)
    monkeypatch.setattr(route_mod, "write_decision", lambda *args, **kwargs: False)
    with app_client(app) as client:
        response = _post(client)
    assert response.status_code == 503
    body = response.json()
    assert body["error"] == "decision_write_failed"
    assert body["claimed"] is True
    assert body["written"] is False
    assert store.get_hitl("hitl-1") is None
    assert storage.decision_writes == 0
    assert len(captured) == 1
    assert captured[0]["guard_action"] == "push_approval_write_failed"


def test_parallel_requests_write_exactly_one_decision(env):
    from concurrent.futures import ThreadPoolExecutor

    run_dir, captured, storage, store = env
    _save_run(run_dir)

    def send(body):
        with app_client(app) as client:
            return _post(client, body=body).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(send, {"hitl_id": "hitl-1", "decision": "approve", "reason": "first"}),
            pool.submit(send, {"hitl_id": "hitl-1", "decision": "reject", "reason": "second"}),
        ]
        statuses = sorted(future.result(timeout=15) for future in futures)
    assert statuses == [200, 409]
    assert storage.decision_writes == 1
    assert len(captured) == 1
