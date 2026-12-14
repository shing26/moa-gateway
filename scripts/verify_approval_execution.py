"""W-P2 证据卡：审批执行面（Web 推送 / 合并决定通道，契约 §6、AC13）。

一条命令产出 report.json / report.md / summary.txt：:

    uv run python scripts/verify_approval_execution.py \
        --run-dir <DELIVERY_RUN_RECORD_DIR> --log-dir <LOG_DIR> \
        --out docs/acceptance/approval-execution-<stamp>

* fixture 段标 ``criterion-control``：全部在临时目录 + 假存储 / 假 MergeStore /
  fake GitHub 上执行，覆盖 AC1–AC9 的关键判据；
* live 段只读真实 ``--run-dir`` / ``--log-dir``，记录 pending / 侧车 / source /
  data_as_of，并对照 live 前后文件集合与 mtime，落盘前断言零写；无参数时标 skipped；
* 报告含 ``git.head`` / ``git.status_short``、已知限制与判据级 got/expected，
  不含 token、口令或 .env 内容。

stdlib + fastapi.testclient，不接生产 Redis、不调真实 GitHub、不执行真实合并。
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import base64
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

# 进程级固定 fixture 凭据：不读真实 .env，不打印，不落盘到报告。
# 进程级审计日志隔离：conftest 只在 pytest 里设 LOG_DIR；独立脚本进程若沿用默认
# "logs"，全局 WAL 会在仓库工作区落盘合并生命周期条目，污染真实目录与本机健康自检。
_VERIFY_AUDIT_DIR = tempfile.mkdtemp(prefix="w-p2-verify-audit-")
os.environ["LOG_DIR"] = _VERIFY_AUDIT_DIR
atexit.register(shutil.rmtree, _VERIFY_AUDIT_DIR, ignore_errors=True)
os.environ["WEBHOOK_AUTH_TOKEN"] = "verify-approval-execution-gateway"
os.environ["DASHBOARD_PASSWORD"] = "verify-approval-execution-dashboard"
for _name in (
    "GATEWAY_ALLOW_INSECURE",
    "CODE_REVIEW_MERGE_ENABLED",
    "CODE_REVIEW_MERGE_CHANNEL",
    "HITL_APPROVER_IDS",
    "FEISHU_PUSH_APPROVAL_ENABLED",
    "GITHUB_TOKEN",
):
    os.environ[_name] = ""

GATE_VALUE = "verify-approval-execution-approver-value"
LABEL = "approver"
HEAD_SHA = "d" * 40
MERGE_REPO = "owner/name"
PR_NUMBER = 42
TASK_KEY = f"{MERGE_REPO}#{PR_NUMBER}@{HEAD_SHA}"
PUSH_PATH = "/dashboard/api/product/runs/run-push/push-decision"
MERGE_PATH = "/dashboard/api/product/runs/run-merge/merge-decision"


def _git(*args: str) -> str:
    try:
        out = subprocess.run(
            ["git", *args],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _basic_header() -> str:
    raw = f"admin:{os.environ['DASHBOARD_PASSWORD']}"
    return "Basic " + base64.b64encode(raw.encode("utf-8")).decode("ascii")


def _client(*, basic: bool = True):
    from fastapi.testclient import TestClient

    headers: dict[str, str] = {"X-Gateway-Token": os.environ["WEBHOOK_AUTH_TOKEN"]}
    if basic:
        headers["Authorization"] = _basic_header()
    return TestClient(app_ref(), headers=headers)


def app_ref():
    from app.main import app

    return app


class Checks:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, criterion: str, ok: bool, got: Any, expected: Any) -> None:
        self.items.append(
            {
                "criterion": criterion,
                "ok": bool(ok),
                "got": got,
                "expected": expected,
            }
        )

    def safe(self, name: str, fn) -> None:
        try:
            fn(self)
        except Exception as exc:  # noqa: BLE001 - 证据脚本记录失败而不是崩掉
            self.add(f"{name}_no_exception", False, f"{type(exc).__name__}: {exc}", "no exception")


# ── settings / 审计捕获 ────────────────────────────────────────────────


@contextmanager
def _settings(**changes: Any):
    from app.config import settings

    old = {key: getattr(settings, key) for key in changes}
    for key, value in changes.items():
        setattr(settings, key, value)
    try:
        yield settings
    finally:
        for key, value in old.items():
            setattr(settings, key, value)


@contextmanager
def _capture_audit(captured: list[dict[str, Any]]):
    import app.audit.recorder as recorder_mod
    import app.middleware.request_logger as request_logger_mod
    import apps.code_review_pipeline.delivery.audit as delivery_audit_mod
    import apps.code_review_pipeline.task_audit as task_audit_mod

    old_recorder = recorder_mod.record
    old_request_logger = request_logger_mod.record_audit_entry
    old_delivery = delivery_audit_mod.record_audit
    old_task_audit = task_audit_mod.record

    async def capture(entry):
        captured.append(entry.to_audit_dict())

    recorder_mod.record = capture
    request_logger_mod.record_audit_entry = capture
    delivery_audit_mod.record_audit = capture
    task_audit_mod.record = capture
    try:
        yield
    finally:
        recorder_mod.record = old_recorder
        request_logger_mod.record_audit_entry = old_request_logger
        delivery_audit_mod.record_audit = old_delivery
        task_audit_mod.record = old_task_audit


@contextmanager
def _state_attrs(**attrs: Any):
    app = app_ref()
    sentinel = object()
    old = {key: getattr(app.state, key, sentinel) for key in attrs}
    for key, value in attrs.items():
        setattr(app.state, key, value)
    try:
        yield
    finally:
        for key, value in old.items():
            if value is sentinel:
                try:
                    delattr(app.state, key)
                except AttributeError:
                    pass
            else:
                setattr(app.state, key, value)


# ── fakes ───────────────────────────────────────────────────────────────


class FakeStorage:
    def __init__(self) -> None:
        self.using_memory = False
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


class FakeCardSender:
    async def send_card_with_id(self, card):
        return "om_card_fixture"

    async def update_card(self, message_id, card):
        return True


def _build_fake_merge_store_class():
    from apps.code_review_pipeline.merge_state import InvalidMergeTransition, MergeState
    from apps.code_review_pipeline.merge_store import PostgresMergeStore

    class FakePgMergeStoreImpl(PostgresMergeStore):
        def __init__(self, record=None) -> None:
            self._records: dict[tuple[str, int, str], Any] = {}
            if record is not None:
                self._records[record.identity] = record

        def get(self, identity):
            return self._records.get(identity)

        def transition(self, identity, action, *, at, **updates):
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
                transitions=(
                    *record.transitions,
                    {"from": record.state, "to": next_state, "action": state, "at": at},
                ),
                **updates,
            )
            self._records[identity] = updated
            return updated

    return FakePgMergeStoreImpl


class FakeGitHub:
    def __init__(
        self,
        *,
        pr: dict[str, Any] | None = None,
        outcome: Any = None,
        flaky_get_pr: bool = False,
    ) -> None:
        from apps.code_review_pipeline.routing.github_client import MergeOutcome

        self.pr = pr if pr is not None else {
            "mergeable": True,
            "mergeable_state": "clean",
            "user": {"login": "author"},
        }
        self.outcome = outcome or MergeOutcome(merged=True, status="merged", sha="f" * 40)
        self.merge_calls: list[tuple[Any, int, str]] = []
        self.flaky_get_pr = flaky_get_pr
        self._get_pr_calls = 0

    async def get_pr(self, repo, pr_number):
        self._get_pr_calls += 1
        if self.flaky_get_pr and self._get_pr_calls >= 2:
            raise RuntimeError("github down")
        return self.pr

    async def merge_pr(self, repo, pr_number, *, sha):
        self.merge_calls.append((repo, pr_number, sha))
        return self.outcome


# ── push fixture ────────────────────────────────────────────────────────


def _bundle():
    from apps.code_review_pipeline.change.bundle import ChangeBundle, FileChange

    return ChangeBundle(
        base_sha="a" * 40,
        branch="moa/fix",
        title="fix",
        body="",
        files=(
            FileChange(
                path="a.py",
                kind="modified",
                before_hash="x",
                after_hash="y",
            ),
        ),
        patch="diff",
        patch_hash="p" * 64,
        verify_command=("pytest",),
        verify_exit_code=0,
        verify_output="ok",
        model="test",
        trace_id="trace-1",
        verify_output_hash="o" * 64,
    )


def _push_run(run_id: str = "run-push"):
    from apps.code_review_pipeline.delivery.models import (
        SCHEMA_VERSION,
        DeliveryRequest,
        DeliveryRun,
        DeliveryRunState,
        DeliveryUsage,
    )

    now = datetime.now(UTC)
    return DeliveryRun(
        schema_version=SCHEMA_VERSION,
        run_id=run_id,
        trace_id="trace-1",
        request=DeliveryRequest(
            trace_id="trace-1",
            repo=MERGE_REPO,
            base_sha="a" * 40,
            base_branch="main",
            branch="moa/fix",
            goal="fix",
            title="fix",
            body="",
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


def _save_push_run(run_dir: Path, run_id: str = "run-push") -> None:
    from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore

    DeliveryRunStore(run_dir)._write(_push_run(run_id))


def _store_push_hitl(
    store,
    *,
    hitl_id: str = "hitl-1",
    bundle_hash: str | None = None,
    operator_login: str = "alice",
) -> None:
    from apps.code_review_pipeline.delivery.push_approval_registry import PUSH_APPROVAL_KIND
    from app.engine import HitlRequest

    if bundle_hash is None:
        bundle_hash = _bundle().bundle_hash
    store.store_hitl(
        hitl_id,
        HitlRequest(
            session_id="delivery:run-push",
            trace_id=hitl_id,
            agent_output="approval",
            intent=PUSH_APPROVAL_KIND,
            agent_name="delivery_push_gate",
            channel="feishu",
            target="oc_chat",
            created_at=time.time() - 10,
            hitl_kind=PUSH_APPROVAL_KIND,
            delivery_payload={
                "run_id": "run-push",
                "repo": MERGE_REPO,
                "bundle_hash": bundle_hash,
                "operator_login": operator_login,
            },
        ),
    )


@contextmanager
def _push_env(base: Path, name: str):
    from app.engine import SessionStore
    from apps.code_review_pipeline.delivery.push_approval_registry import write_pending

    root = base / name
    run_dir = root / "delivery-runs"
    log_dir = root / "audit-logs"
    run_dir.mkdir(parents=True)
    log_dir.mkdir(parents=True)
    captured: list[dict[str, Any]] = []
    storage = FakeStorage()
    store = SessionStore(storage=storage)
    _save_push_run(run_dir)
    _store_push_hitl(store)
    write_pending(
        run_dir,
        hitl_id="hitl-1",
        run_id="run-push",
        repo=MERGE_REPO,
        branch="moa/fix",
        card_message_id="om_card_1",
        target="oc_chat",
        created_at=time.time() - 10,
        expires_at=time.time() + 300,
    )
    env = SimpleNamespace(
        root=root,
        run_dir=run_dir,
        log_dir=log_dir,
        captured=captured,
        storage=storage,
        store=store,
        sidecar=run_dir / ".push-approvals" / "hitl-1.json",
        bundle=_bundle(),
    )
    with (
        _settings(
            delivery_run_record_dir=str(run_dir),
            log_dir=str(log_dir),
            hitl_web_approver_token=GATE_VALUE,
            hitl_web_approver_label=LABEL,
            github_approver_logins=(LABEL, "Alice"),
            gateway_allow_insecure="",
            feishu_push_approval_timeout_s=30,
        ),
        _capture_audit(captured),
        _state_attrs(p2_session_store=store),
    ):
        yield env


def _push_post(
    client,
    body: dict[str, Any] | None = None,
    *,
    header_value: str | None = GATE_VALUE,
    include_header: bool = True,
):
    headers = {"Content-Type": "application/json"}
    if include_header and header_value is not None:
        headers["X-HITL-Approver-Token"] = header_value
    payload = body if body is not None else {
        "hitl_id": "hitl-1",
        "decision": "approve",
        "reason": "looks good",
    }
    return client.post(PUSH_PATH, headers=headers, json=payload)


def _push_fixture(base: Path, checks: Checks) -> None:
    from apps.code_review_pipeline.delivery.feishu_approval import (
        FeishuPushApprovalPort,
        read_decision,
    )
    from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore

    def auth(c: Checks) -> None:
        with _push_env(base, "push-auth") as env:
            with _client(basic=False) as client:
                no_basic = client.post(
                    PUSH_PATH,
                    json={"hitl_id": "hitl-1", "decision": "approve", "reason": "x"},
                ).status_code
            with _client() as client:
                no_header = _push_post(client, include_header=False).status_code
                wrong = _push_post(client, header_value="wrong").status_code
                from app.config import settings

                with _settings(hitl_web_approver_token=""):
                    unset = _push_post(client).status_code
                with _settings(gateway_allow_insecure="1"):
                    insecure = _push_post(client, header_value="wrong").status_code
            c.add(
                "AC1_auth_matrix_push",
                no_basic == 401 and no_header == 403 and wrong == 403 and unset == 503 and insecure == 403,
                {"no_basic": no_basic, "no_header": no_header, "wrong": wrong, "unset": unset, "insecure_bypass": insecure},
                {"no_basic": 401, "no_header": 403, "wrong": 403, "unset": 503, "insecure_bypass": 403},
            )
            c.add(
                "AC1_auth_no_side_effects_push",
                env.storage.decision_writes == 0 and env.captured == [] and env.store.get_hitl("hitl-1") is not None,
                {"writes": env.storage.decision_writes, "audit": len(env.captured), "hitl_present": env.store.get_hitl("hitl-1") is not None},
                {"writes": 0, "audit": 0, "hitl_present": True},
            )

    def invalid(c: Checks) -> None:
        with _push_env(base, "push-invalid") as env:
            statuses = []
            with _client() as client:
                for body in (
                    {"hitl_id": "hitl-1", "decision": "maybe", "reason": "x"},
                    {"hitl_id": "hitl-1", "decision": "approve", "reason": ""},
                    {"hitl_id": "hitl-1", "decision": "approve", "reason": "x" * 501},
                    {"hitl_id": "bad/id", "decision": "approve", "reason": "x"},
                ):
                    statuses.append(_push_post(client, body=body).status_code)
            c.add(
                "AC2_push_invalid_400_no_side_effects",
                statuses == [400, 400, 400, 400]
                and env.storage.decision_writes == 0
                and env.captured == []
                and env.store.get_hitl("hitl-1") is not None,
                {"statuses": statuses, "writes": env.storage.decision_writes, "audit": len(env.captured)},
                {"statuses": [400, 400, 400, 400], "writes": 0, "audit": 0},
            )

    def approve_and_consume(c: Checks) -> None:
        with _push_env(base, "push-approve") as env:
            before = env.sidecar.read_bytes()
            with _client() as client:
                response = _push_post(client)
            body = response.json()
            expected_decision = {
                "decision": "approve",
                "approver": LABEL,
                "channel": "web",
                "identity_verified": False,
                "gate": "web_token_github_allowlist",
                "bundle_hash": env.bundle.bundle_hash,
                "reason": "looks good",
            }
            decision = read_decision(env.store, "hitl-1")
            c.add(
                "AC3_push_decision_shape_and_ttl",
                response.status_code == 200
                and body.get("decision") == "approve"
                and body.get("gate") == "web_token_github_allowlist"
                and decision == expected_decision
                and env.storage.decision_ttls == [90]
                and env.store.get_hitl("hitl-1") is None
                and env.sidecar.read_bytes() == before,
                {
                    "status": response.status_code,
                    "decision": decision,
                    "ttls": env.storage.decision_ttls,
                    "hitl_claimed": env.store.get_hitl("hitl-1") is None,
                    "sidecar_unchanged": env.sidecar.read_bytes() == before,
                },
                {
                    "status": 200,
                    "decision": expected_decision,
                    "ttls": [90],
                    "hitl_claimed": True,
                    "sidecar_unchanged": True,
                },
            )
            no_secret = GATE_VALUE not in json.dumps(env.captured, ensure_ascii=False)
            c.add(
                "AC6_push_route_audit_and_no_token",
                len(env.captured) == 1
                and env.captured[0].get("guard_action") == "push_approval_web_approve"
                and env.captured[0].get("hitl_operator") == LABEL
                and env.captured[0].get("hitl_decision") == "approve"
                and env.captured[0].get("hitl_kind") == "push_approval"
                and "looks good" in str(env.captured[0].get("agent_output") or "")
                and no_secret,
                {
                    "rows": len(env.captured),
                    "guard_action": env.captured[0].get("guard_action") if env.captured else None,
                    "token_absent": no_secret,
                },
                {
                    "rows": 1,
                    "guard_action": "push_approval_web_approve",
                    "token_absent": True,
                },
            )

            async def consume():
                async def no_sleep(_):
                    return None

                async def github_login():
                    return "alice"

                port = FeishuPushApprovalPort(
                    card_sender=FakeCardSender(),
                    session_store=env.store,
                    run_store=DeliveryRunStore(env.run_dir),
                    github=SimpleNamespace(get_authenticated_login=github_login),
                    settings_obj=SimpleNamespace(
                        feishu_push_approval_enabled=True,
                        delivery_approval_chat_id="oc_chat",
                        feishu_app_id="cli_test",
                        feishu_app_secret="fixture-secret",
                        hitl_approver_ids=("ou_approver",),
                        feishu_operator_open_id="ou_operator",
                        gateway_allow_insecure="0",
                        feishu_push_approval_timeout_s=30,
                    ),
                    poll_interval_s=0.01,
                    sleep=no_sleep,
                    clock=time.time,
                    id_factory=lambda: "hitl-1",
                    registry_dir=env.run_dir,
                )
                return await port.request(run_id="run-push", bundle=env.bundle)

            approval = asyncio.run(consume())
            c.add(
                "AC6_cli_consumes_and_known_channel_limitation",
                approval is not None
                and approval.approver == LABEL
                and approval.bundle_hash == env.bundle.bundle_hash
                and approval.channel == "feishu"
                and not env.sidecar.exists(),
                {
                    "approval_present": approval is not None,
                    "approver": getattr(approval, "approver", None),
                    "bundle_hash_matches": getattr(approval, "bundle_hash", None) == env.bundle.bundle_hash,
                    "domain_channel": getattr(approval, "channel", None),
                    "sidecar_cleared": not env.sidecar.exists(),
                },
                {
                    "approval_present": True,
                    "approver": LABEL,
                    "bundle_hash_matches": True,
                    "domain_channel": "feishu (B1-a known limitation)",
                    "sidecar_cleared": True,
                },
            )

    def bundle_mismatch(c: Checks) -> None:
        with _push_env(base, "push-bundle-mismatch") as env:
            _store_push_hitl(env.store, bundle_hash="c" * 64)
            with _client() as client:
                response = _push_post(client)
            decision = read_decision(env.store, "hitl-1")
            c.add(
                "AC3_bundle_mismatch_policy_reject_409",
                response.status_code == 409
                and response.json().get("error") == "bundle_mismatch"
                and decision is not None
                and decision.get("decision") == "reject"
                and decision.get("reason") == "bundle_mismatch"
                and decision.get("channel") == "web"
                and decision.get("identity_verified") is False
                and len(env.captured) == 1
                and env.captured[0].get("guard_action") == "push_approval_web_bundle_mismatch",
                {
                    "status": response.status_code,
                    "error": response.json().get("error"),
                    "decision": decision,
                    "guard_action": env.captured[0].get("guard_action") if env.captured else None,
                },
                {
                    "status": 409,
                    "error": "bundle_mismatch",
                    "decision": "reject/bundle_mismatch/web",
                    "guard_action": "push_approval_web_bundle_mismatch",
                },
            )

    def expired(c: Checks) -> None:
        with _push_env(base, "push-expired") as env:
            payload = json.loads(env.sidecar.read_text(encoding="utf-8"))
            payload["expires_at"] = time.time() - 1
            env.sidecar.write_text(json.dumps(payload), encoding="utf-8")
            with _client() as client:
                response = _push_post(client)
            c.add(
                "AC3_expired_410_no_claim_no_audit",
                response.status_code == 410
                and response.json().get("error") == "expired"
                and env.store.get_hitl("hitl-1") is not None
                and env.storage.decision_writes == 0
                and env.captured == [],
                {
                    "status": response.status_code,
                    "error": response.json().get("error"),
                    "hitl_present": env.store.get_hitl("hitl-1") is not None,
                    "writes": env.storage.decision_writes,
                    "audit": len(env.captured),
                },
                {"status": 410, "error": "expired", "hitl_present": True, "writes": 0, "audit": 0},
            )

    def identity(c: Checks) -> None:
        with _push_env(base, "push-identity") as env:
            from app.config import settings

            with _client() as client:
                with _settings(github_approver_logins=()):
                    not_allowed = _push_post(client)
                _store_push_hitl(env.store, operator_login=LABEL)
                with _settings(github_approver_logins=(LABEL,)):
                    self_approval = _push_post(client)
                _store_push_hitl(env.store, operator_login="")
                with _settings(github_approver_logins=(LABEL,)):
                    unverified = _push_post(client)
            c.add(
                "AC5_push_identity_gates_no_claim",
                not_allowed.status_code == 403
                and not_allowed.json().get("error") == "approver_not_allowlisted"
                and self_approval.status_code == 409
                and self_approval.json().get("error") == "self_approval"
                and unverified.status_code == 409
                and unverified.json().get("error") == "operator_unverified"
                and env.storage.decision_writes == 0
                and env.captured == []
                and env.store.get_hitl("hitl-1") is not None,
                {
                    "allowlist": [not_allowed.status_code, not_allowed.json().get("error")],
                    "self": [self_approval.status_code, self_approval.json().get("error")],
                    "operator": [unverified.status_code, unverified.json().get("error")],
                    "writes": env.storage.decision_writes,
                    "audit": len(env.captured),
                },
                {
                    "allowlist": [403, "approver_not_allowlisted"],
                    "self": [409, "self_approval"],
                    "operator": [409, "operator_unverified"],
                    "writes": 0,
                    "audit": 0,
                },
            )

    def storage_unavailable(c: Checks) -> None:
        with _push_env(base, "push-storage") as env:
            env.storage.using_memory = True
            with _client() as client:
                response = _push_post(client)
            c.add(
                "AC3_storage_unavailable_503_no_claim",
                response.status_code == 503
                and response.json().get("error") == "storage_unavailable"
                and env.store.get_hitl("hitl-1") is not None
                and env.storage.decision_writes == 0
                and env.captured == [],
                {
                    "status": response.status_code,
                    "error": response.json().get("error"),
                    "hitl_present": env.store.get_hitl("hitl-1") is not None,
                    "writes": env.storage.decision_writes,
                    "audit": len(env.captured),
                },
                {"status": 503, "error": "storage_unavailable", "hitl_present": True, "writes": 0, "audit": 0},
            )

    def idempotent(c: Checks) -> None:
        with _push_env(base, "push-idempotent") as env:
            with _client() as client:
                first = _push_post(client)
                second = _push_post(
                    client,
                    body={"hitl_id": "hitl-1", "decision": "reject", "reason": "second"},
                )
            existing = second.json().get("existing") or {}
            c.add(
                "AC4_already_decided_echo_single_write",
                first.status_code == 200
                and second.status_code == 409
                and second.json().get("error") == "already_decided"
                and existing.get("decision") == "approve"
                and existing.get("approver") == LABEL
                and existing.get("channel") == "web"
                and existing.get("gate") == "web_token_github_allowlist"
                and env.storage.decision_writes == 1
                and len(env.captured) == 1,
                {
                    "statuses": [first.status_code, second.status_code],
                    "error": second.json().get("error"),
                    "existing": existing,
                    "writes": env.storage.decision_writes,
                    "audit": len(env.captured),
                },
                {
                    "statuses": [200, 409],
                    "error": "already_decided",
                    "existing": {"decision": "approve", "approver": LABEL, "channel": "web", "gate": "web_token_github_allowlist"},
                    "writes": 1,
                    "audit": 1,
                },
            )

    def concurrent(c: Checks) -> None:
        with _push_env(base, "push-concurrent") as env:
            def send(body: dict[str, Any]) -> int:
                with _client() as client:
                    return _push_post(client, body=body).status_code

            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [
                    pool.submit(
                        send,
                        {"hitl_id": "hitl-1", "decision": "approve", "reason": "first"},
                    ),
                    pool.submit(
                        send,
                        {"hitl_id": "hitl-1", "decision": "reject", "reason": "second"},
                    ),
                ]
                statuses = sorted(future.result(timeout=15) for future in futures)
            c.add(
                "AC4_concurrent_claim_single_write",
                statuses == [200, 409]
                and env.storage.decision_writes == 1
                and len(env.captured) == 1,
                {
                    "statuses": statuses,
                    "writes": env.storage.decision_writes,
                    "audit": len(env.captured),
                },
                {"statuses": [200, 409], "writes": 1, "audit": 1},
            )

    checks.safe("push_auth", auth)
    checks.safe("push_invalid", invalid)
    checks.safe("push_approve", approve_and_consume)
    checks.safe("push_bundle_mismatch", bundle_mismatch)
    checks.safe("push_expired", expired)
    checks.safe("push_identity", identity)
    checks.safe("push_storage", storage_unavailable)
    checks.safe("push_idempotent", idempotent)
    checks.safe("push_concurrent", concurrent)


# ── merge fixture ───────────────────────────────────────────────────────


def _merge_run():
    from apps.code_review_pipeline.change.refs import PullRequestRef
    from apps.code_review_pipeline.delivery.models import (
        SCHEMA_VERSION,
        DeliveryRequest,
        DeliveryRun,
        DeliveryRunState,
        DeliveryUsage,
        PushOutcome,
    )
    from apps.code_review_pipeline.merge_store import MergeRecord

    now = datetime.now(UTC)
    return DeliveryRun(
        schema_version=SCHEMA_VERSION,
        run_id="run-merge",
        trace_id="trace-1",
        request=DeliveryRequest(
            trace_id="trace-1",
            repo=MERGE_REPO,
            base_sha="a" * 40,
            base_branch="main",
            branch="moa/fix",
            goal="fix",
            title="fix",
            body="",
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
            pull_request=PullRequestRef(
                number=PR_NUMBER,
                url=f"https://github.com/{MERGE_REPO}/pull/{PR_NUMBER}",
                head_sha=HEAD_SHA,
            ),
        ),
        merge=MergeRecord(
            repo=MERGE_REPO,
            pr_number=PR_NUMBER,
            head_sha=HEAD_SHA,
            state="awaiting_approval",
            ci_state="success",
            bundle_hash="b" * 64,
            transitions=(
                {
                    "from": "watching",
                    "to": "awaiting_approval",
                    "action": "ci_green",
                    "at": now.isoformat(),
                },
            ),
        ),
        usage=DeliveryUsage(),
        failure=None,
        started_at=now,
        updated_at=now,
    )


@contextmanager
def _merge_env(base: Path, name: str):
    from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore

    root = base / name
    run_dir = root / "delivery-runs"
    log_dir = root / "audit-logs"
    run_dir.mkdir(parents=True)
    log_dir.mkdir(parents=True)
    run = _merge_run()
    DeliveryRunStore(run_dir)._write(run)
    captured: list[dict[str, Any]] = []
    store_cls = _build_fake_merge_store_class()
    store = store_cls(run.merge)
    github = FakeGitHub()
    env = SimpleNamespace(
        root=root,
        run_dir=run_dir,
        log_dir=log_dir,
        captured=captured,
        store=store,
        github=github,
        identity=run.merge.identity,
    )
    with (
        _settings(
            delivery_run_record_dir=str(run_dir),
            log_dir=str(log_dir),
            hitl_web_approver_token=GATE_VALUE,
            hitl_web_approver_label=LABEL,
            github_approver_logins=(LABEL,),
            gateway_allow_insecure="",
        ),
        _capture_audit(captured),
        _state_attrs(p2_merge_store=store, p2_github_factory=lambda: github),
    ):
        yield env


def _merge_call_matches(calls: list[tuple[Any, int, str]]) -> bool:
    if len(calls) != 1:
        return False
    repo, pr_number, sha = calls[0]
    owner = getattr(repo, "owner", "")
    name = getattr(repo, "name", "")
    return (owner, name) == ("owner", "name") and pr_number == PR_NUMBER and sha == HEAD_SHA


def _merge_post(
    client,
    body: dict[str, Any] | None = None,
    *,
    header_value: str | None = GATE_VALUE,
    include_header: bool = True,
):
    headers = {"Content-Type": "application/json"}
    if include_header and header_value is not None:
        headers["X-HITL-Approver-Token"] = header_value
    payload = body if body is not None else {
        "decision": "approve",
        "reason": "ci green",
        "head_sha": HEAD_SHA,
    }
    return client.post(MERGE_PATH, headers=headers, json=payload)


def _merge_fixture(base: Path, checks: Checks) -> None:
    from apps.code_review_pipeline.merge_store import MergeStore
    from apps.code_review_pipeline.routing.github_client import MergeOutcome

    def auth(c: Checks) -> None:
        with _merge_env(base, "merge-auth") as env:
            with _client(basic=False) as client:
                no_basic = client.post(
                    MERGE_PATH,
                    json={"decision": "approve", "reason": "x", "head_sha": HEAD_SHA},
                ).status_code
            with _client() as client:
                no_header = _merge_post(client, include_header=False).status_code
                wrong = _merge_post(client, header_value="wrong").status_code
                with _settings(hitl_web_approver_token=""):
                    unset = _merge_post(client).status_code
                with _settings(gateway_allow_insecure="1"):
                    insecure = _merge_post(client, header_value="wrong").status_code
            c.add(
                "AC1_auth_matrix_merge",
                no_basic == 401 and no_header == 403 and wrong == 403 and unset == 503 and insecure == 403,
                {"no_basic": no_basic, "no_header": no_header, "wrong": wrong, "unset": unset, "insecure_bypass": insecure},
                {"no_basic": 401, "no_header": 403, "wrong": 403, "unset": 503, "insecure_bypass": 403},
            )
            c.add(
                "AC1_auth_no_side_effects_merge",
                env.github.merge_calls == []
                and env.captured == []
                and env.store.get(env.identity).state == "awaiting_approval",
                {
                    "merge_calls": len(env.github.merge_calls),
                    "audit": len(env.captured),
                    "state": env.store.get(env.identity).state,
                },
                {"merge_calls": 0, "audit": 0, "state": "awaiting_approval"},
            )

    def invalid(c: Checks) -> None:
        with _merge_env(base, "merge-invalid") as env:
            statuses = []
            with _client() as client:
                for body in (
                    {"decision": "approve", "reason": "", "head_sha": HEAD_SHA},
                    {"decision": "approve", "reason": "x" * 501, "head_sha": HEAD_SHA},
                    {"decision": "approve", "reason": "x", "head_sha": ""},
                    {"decision": "maybe", "reason": "x", "head_sha": HEAD_SHA},
                ):
                    statuses.append(_merge_post(client, body=body).status_code)
            c.add(
                "AC2_AC9_merge_invalid_400_no_side_effects",
                statuses == [400, 400, 400, 400]
                and env.github.merge_calls == []
                and env.captured == []
                and env.store.get(env.identity).state == "awaiting_approval",
                {
                    "statuses": statuses,
                    "merge_calls": len(env.github.merge_calls),
                    "audit": len(env.captured),
                    "state": env.store.get(env.identity).state,
                },
                {"statuses": [400, 400, 400, 400], "merge_calls": 0, "audit": 0, "state": "awaiting_approval"},
            )

    def approve(c: Checks) -> None:
        from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore

        with _merge_env(base, "merge-approve") as env:
            with _client() as client:
                response = _merge_post(client)
            body = response.json()
            record = env.store.get(env.identity)
            human = [row for row in env.captured if row.get("agent_name") == "human_decision"]
            route_rows = [
                row
                for row in env.captured
                if row.get("guard_action") == "merge_approval_web_approve"
            ]
            run_payload = json.loads(
                (env.run_dir / "run-merge.json").read_text(encoding="utf-8")
            )
            c.add(
                "AC7_merge_approve_success_and_audit",
                response.status_code == 200
                and body.get("ok") is True
                and body.get("status") == "merged"
                and body.get("merge_state") == "merged"
                and _merge_call_matches(env.github.merge_calls)
                and record.state == "merged"
                and record.approver == LABEL
                and record.merged_sha == "f" * 40
                and run_payload.get("state") == "merged"
                and len(human) == 1
                and human[0].get("task_id") == TASK_KEY
                and human[0].get("operator") == LABEL
                and human[0].get("decision") == "approve"
                and human[0].get("channel") == "web"
                and human[0].get("identity_verified") is False
                and "reason" not in human[0]
                and len(route_rows) == 1
                and "ci green" in str(route_rows[0].get("agent_output") or "")
                and GATE_VALUE not in json.dumps(env.captured, ensure_ascii=False),
                {
                    "status": response.status_code,
                    "body_status": body.get("status"),
                    "record_state": record.state,
                    "approver": record.approver,
                    "merged_sha": record.merged_sha,
                    "run_state": run_payload.get("state"),
                    "human_rows": len(human),
                    "human_channel": human[0].get("channel") if human else None,
                    "human_identity_verified": human[0].get("identity_verified") if human else None,
                    "reason_not_in_human": bool(human) and "reason" not in human[0],
                    "route_rows": len(route_rows),
                    "token_absent": GATE_VALUE not in json.dumps(env.captured, ensure_ascii=False),
                },
                {
                    "status": 200,
                    "body_status": "merged",
                    "record_state": "merged",
                    "approver": LABEL,
                    "merged_sha": "f" * 40,
                    "run_state": "merged",
                    "human_rows": 1,
                    "human_channel": "web",
                    "human_identity_verified": False,
                    "reason_not_in_human": True,
                    "route_rows": 1,
                    "token_absent": True,
                },
            )

    def reject(c: Checks) -> None:
        with _merge_env(base, "merge-reject") as env:
            with _client() as client:
                response = _merge_post(
                    client,
                    body={"decision": "reject", "reason": "not now", "head_sha": HEAD_SHA},
                )
            body = response.json()
            record = env.store.get(env.identity)
            human = [row for row in env.captured if row.get("agent_name") == "human_decision"]
            c.add(
                "AC7_merge_reject_no_merge_and_audit",
                response.status_code == 200
                and body.get("status") == "rejected"
                and body.get("merge_state") == "rejected"
                and env.github.merge_calls == []
                and record.state == "rejected"
                and record.approver == LABEL
                and len(human) == 1
                and human[0].get("decision") == "reject"
                and human[0].get("channel") == "web",
                {
                    "status": response.status_code,
                    "body_status": body.get("status"),
                    "merge_calls": len(env.github.merge_calls),
                    "record_state": record.state,
                    "human_rows": len(human),
                    "human_decision": human[0].get("decision") if human else None,
                    "human_channel": human[0].get("channel") if human else None,
                },
                {
                    "status": 200,
                    "body_status": "rejected",
                    "merge_calls": 0,
                    "record_state": "rejected",
                    "human_rows": 1,
                    "human_decision": "reject",
                    "human_channel": "web",
                },
            )

    def outcomes(c: Checks) -> None:
        for status in ("not_mergeable", "sha_mismatch", "forbidden", "refused"):
            with _merge_env(base, f"merge-outcome-{status}") as env:
                env.github.outcome = MergeOutcome(merged=False, status=status, message="failed")
                with _client() as client:
                    response = _merge_post(client)
                record = env.store.get(env.identity)
                human = [
                    row for row in env.captured if row.get("agent_name") == "human_decision"
                ]
                c.add(
                    f"AC8_AC9_merge_outcome_{status}",
                    response.status_code == 409
                    and response.json().get("error") == "merge_failed"
                    and response.json().get("status") == status
                    and record.state == "failed"
                    and len(human) == 1,
                    {
                        "status": response.status_code,
                        "error": response.json().get("error"),
                        "outcome_status": response.json().get("status"),
                        "record_state": record.state,
                        "human_rows": len(human),
                    },
                    {
                        "status": 409,
                        "error": "merge_failed",
                        "outcome_status": status,
                        "record_state": "failed",
                        "human_rows": 1,
                    },
                )

    def github_error(c: Checks) -> None:
        with _merge_env(base, "merge-github-error") as env:
            env.github.flaky_get_pr = True
            with _client() as client:
                response = _merge_post(client)
            record = env.store.get(env.identity)
            human = [row for row in env.captured if row.get("agent_name") == "human_decision"]
            c.add(
                "AC8_merge_get_pr_error_502_github_error",
                response.status_code == 502
                and response.json().get("error") == "github_error"
                and record.state == "failed"
                and env.github.merge_calls == []
                and len(human) == 1,
                {
                    "status": response.status_code,
                    "error": response.json().get("error"),
                    "record_state": record.state,
                    "merge_calls": len(env.github.merge_calls),
                    "human_rows": len(human),
                },
                {
                    "status": 502,
                    "error": "github_error",
                    "record_state": "failed",
                    "merge_calls": 0,
                    "human_rows": 1,
                },
            )

    def stale(c: Checks) -> None:
        with _merge_env(base, "merge-stale") as env:
            current = env.store.get(env.identity)
            env.store._records[env.identity] = replace(current, state="rejected")
            with _client() as client:
                response = _merge_post(client)
            c.add(
                "AC8_AC2_stale_state_409_no_audit",
                response.status_code == 409
                and response.json().get("error") == "stale"
                and response.json().get("state") == "rejected"
                and env.github.merge_calls == []
                and env.captured == [],
                {
                    "status": response.status_code,
                    "error": response.json().get("error"),
                    "state": response.json().get("state"),
                    "merge_calls": len(env.github.merge_calls),
                    "audit": len(env.captured),
                },
                {"status": 409, "error": "stale", "state": "rejected", "merge_calls": 0, "audit": 0},
            )
        with _merge_env(base, "merge-stale-sha") as env:
            with _client() as client:
                response = _merge_post(
                    client,
                    body={"decision": "approve", "reason": "x", "head_sha": "0" * 40},
                )
            c.add(
                "AC2_AC8_stale_head_sha_409_no_audit",
                response.status_code == 409
                and response.json().get("error") == "stale_head_sha"
                and env.github.merge_calls == []
                and env.captured == []
                and env.store.get(env.identity).state == "awaiting_approval",
                {
                    "status": response.status_code,
                    "error": response.json().get("error"),
                    "merge_calls": len(env.github.merge_calls),
                    "audit": len(env.captured),
                    "state": env.store.get(env.identity).state,
                },
                {
                    "status": 409,
                    "error": "stale_head_sha",
                    "merge_calls": 0,
                    "audit": 0,
                    "state": "awaiting_approval",
                },
            )

    def prechecks(c: Checks) -> None:
        with _merge_env(base, "merge-prechecks") as env:
            with _client() as client:
                with _settings():
                    # 通过 app.state 直接注入内存 MergeStore 触发 fail-closed 预检。
                    app = app_ref()
                    old_store = getattr(app.state, "p2_merge_store", None)
                    old_factory = getattr(app.state, "p2_github_factory", None)
                    try:
                        app.state.p2_merge_store = MergeStore()
                        memory_response = _merge_post(client)
                        app.state.p2_merge_store = env.store

                        def no_github():
                            raise RuntimeError("no token")

                        app.state.p2_github_factory = no_github
                        github_response = _merge_post(client)
                    finally:
                        app.state.p2_merge_store = old_store
                        app.state.p2_github_factory = old_factory
            c.add(
                "AC8_prechecks_fail_closed",
                memory_response.status_code == 503
                and memory_response.json().get("error") == "merge_store_unavailable"
                and github_response.status_code == 503
                and github_response.json().get("error") == "github_not_configured"
                and env.store.get(env.identity).state == "awaiting_approval"
                and env.github.merge_calls == []
                and env.captured == [],
                {
                    "store": [memory_response.status_code, memory_response.json().get("error")],
                    "github": [github_response.status_code, github_response.json().get("error")],
                    "state": env.store.get(env.identity).state,
                    "merge_calls": len(env.github.merge_calls),
                    "audit": len(env.captured),
                },
                {
                    "store": [503, "merge_store_unavailable"],
                    "github": [503, "github_not_configured"],
                    "state": "awaiting_approval",
                    "merge_calls": 0,
                    "audit": 0,
                },
            )

    def self_approval(c: Checks) -> None:
        with _merge_env(base, "merge-self") as env:
            env.github.pr = {"mergeable": True, "user": {"login": LABEL}}
            with _client() as client:
                response = _merge_post(client)
            c.add(
                "AC5_merge_self_approval_precheck_409",
                response.status_code == 409
                and response.json().get("error") == "self_approval"
                and env.github.merge_calls == []
                and env.store.get(env.identity).state == "awaiting_approval"
                and env.captured == [],
                {
                    "status": response.status_code,
                    "error": response.json().get("error"),
                    "merge_calls": len(env.github.merge_calls),
                    "state": env.store.get(env.identity).state,
                    "audit": len(env.captured),
                },
                {
                    "status": 409,
                    "error": "self_approval",
                    "merge_calls": 0,
                    "state": "awaiting_approval",
                    "audit": 0,
                },
            )

    def audit_failure(c: Checks) -> None:
        import apps.code_review_pipeline.task_audit as task_audit_mod

        with _merge_env(base, "merge-audit-fail") as env:
            original = task_audit_mod.record

            async def fail(_entry):
                raise RuntimeError("wal full")

            task_audit_mod.record = fail
            try:
                with _client() as client:
                    response = _merge_post(client)
            finally:
                task_audit_mod.record = original
            body = response.json()
            record = env.store.get(env.identity)
            c.add(
                "AC9_merge_audit_failure_502_state_changed",
                response.status_code == 502
                and body.get("error") == "audit_failed"
                and body.get("state_changed") is True
                and record.state == "merged"
                and _merge_call_matches(env.github.merge_calls),
                {
                    "status": response.status_code,
                    "error": body.get("error"),
                    "state_changed": body.get("state_changed"),
                    "record_state": record.state,
                    "merge_calls": len(env.github.merge_calls),
                },
                {
                    "status": 502,
                    "error": "audit_failed",
                    "state_changed": True,
                    "record_state": "merged",
                    "merge_calls": 1,
                },
            )

    checks.safe("merge_auth", auth)
    checks.safe("merge_invalid", invalid)
    checks.safe("merge_approve", approve)
    checks.safe("merge_reject", reject)
    checks.safe("merge_outcomes", outcomes)
    checks.safe("merge_github_error", github_error)
    checks.safe("merge_stale", stale)
    checks.safe("merge_prechecks", prechecks)
    checks.safe("merge_self_approval", self_approval)
    checks.safe("merge_audit_failure", audit_failure)


# ── UI / 白名单 fixture ─────────────────────────────────────────────────


def _ui_and_whitelist_fixture(base: Path, checks: Checks) -> None:
    from apps.code_review_pipeline.delivery.models import (
        SCHEMA_VERSION,
        DeliveryRequest,
        DeliveryRun,
        DeliveryRunState,
        DeliveryUsage,
        PushOutcome,
    )
    from apps.code_review_pipeline.delivery.push_approval_registry import write_pending
    from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore
    from apps.code_review_pipeline.change.refs import PullRequestRef
    from apps.code_review_pipeline.merge_store import MergeRecord

    def page_check(c: Checks) -> None:
        run_dir = base / "ui-runs"
        log_dir = base / "ui-logs"
        run_dir.mkdir()
        log_dir.mkdir()
        DeliveryRunStore(run_dir)._write(_push_run("run-push-live"))
        (run_dir / "run-push-live.heartbeat").write_text(
            datetime.now(UTC).isoformat() + "\n", encoding="utf-8"
        )
        write_pending(
            run_dir,
            hitl_id="hitl-page",
            run_id="run-push-live",
            repo=MERGE_REPO,
            branch="moa/fix",
            card_message_id="om_card_page",
            target="oc_chat",
            created_at=time.time() - 5,
            expires_at=time.time() + 300,
        )
        now = datetime.now(UTC)
        merge_run = DeliveryRun(
            schema_version=SCHEMA_VERSION,
            run_id="run-merge-page",
            trace_id="trace-1",
            request=DeliveryRequest(
                trace_id="trace-1",
                repo=MERGE_REPO,
                base_sha="a" * 40,
                base_branch="main",
                branch="moa/fix",
                goal="fix",
                title="fix",
                body="",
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
                pull_request=PullRequestRef(
                    number=PR_NUMBER,
                    url=f"https://github.com/{MERGE_REPO}/pull/{PR_NUMBER}",
                    head_sha=HEAD_SHA,
                ),
            ),
            merge=MergeRecord(
                repo=MERGE_REPO,
                pr_number=PR_NUMBER,
                head_sha=HEAD_SHA,
                state="awaiting_approval",
                ci_state="success",
                bundle_hash="b" * 64,
            ),
            usage=DeliveryUsage(),
            failure=None,
            started_at=now,
            updated_at=now,
        )
        DeliveryRunStore(run_dir)._write(merge_run)
        with _settings(
            delivery_run_record_dir=str(run_dir),
            log_dir=str(log_dir),
            gateway_allow_insecure="",
        ):
            with _client() as client:
                page = client.get("/dashboard/product/approvals")
        text = page.text
        c.add(
            "AC10_page_dialogs_buttons_and_copy",
            page.status_code == 200
            and 'id="push-dialog"' in text
            and 'id="merge-dialog"' in text
            and "data-push-approve=" in text
            and "data-push-reject=" in text
            and "data-merge-approve=" in text
            and "data-merge-reject=" in text
            and "交付生命周期审计" in text
            and "feishu" in text
            and "Web 不可代批" not in text
            and "Web 只提供" not in text
            and "cdn." not in text,
            {
                "status": page.status_code,
                "push_dialog": 'id="push-dialog"' in text,
                "merge_dialog": 'id="merge-dialog"' in text,
                "push_buttons": "data-push-approve=" in text and "data-push-reject=" in text,
                "merge_buttons": "data-merge-approve=" in text and "data-merge-reject=" in text,
                "limit_copy": "交付生命周期审计" in text and "feishu" in text,
                "old_copy_absent": "Web 不可代批" not in text and "Web 只提供" not in text,
                "no_cdn": "cdn." not in text,
            },
            {
                "status": 200,
                "push_dialog": True,
                "merge_dialog": True,
                "push_buttons": True,
                "merge_buttons": True,
                "limit_copy": True,
                "old_copy_absent": True,
                "no_cdn": True,
            },
        )

    def js_check(c: Checks) -> None:
        js_path = REPO_ROOT / "app" / "static" / "dashboard.js"
        js = js_path.read_text(encoding="utf-8")
        start = js.index("function initApprovalExecution()")
        end = js.index("document.addEventListener('DOMContentLoaded'", start)
        block = js[start:end]
        c.add(
            "AC10_js_token_memory_only_and_no_new_timer",
            "localStorage" not in block
            and "sessionStorage" not in block
            and "token.value = ''" in block
            and "mergeToken.value = ''" in block
            and block.count("finally(") >= 2
            and "push-decision" in block
            and "merge-decision" in block
            and "X-HITL-Approver-Token" in block
            and js.count("window.setInterval(") == 1,
            {
                "no_storage": "localStorage" not in block and "sessionStorage" not in block,
                "clears_tokens": "token.value = ''" in block and "mergeToken.value = ''" in block,
                "endpoints": "push-decision" in block and "merge-decision" in block,
                "setInterval_literals": js.count("window.setInterval("),
            },
            {
                "no_storage": True,
                "clears_tokens": True,
                "endpoints": True,
                "setInterval_literals": 1,
            },
        )

    def whitelist_check(c: Checks) -> None:
        paths = app_ref().openapi()["paths"]
        posts = {
            path
            for path, methods in paths.items()
            if path.startswith("/dashboard/api/product") and "post" in methods
        }
        gets = {
            path
            for path, methods in paths.items()
            if path.startswith("/dashboard/api/product") and "get" in methods
        }
        expected_posts = {
            "/dashboard/api/product/runs/{run_id}/abandon",
            "/dashboard/api/product/runs/{run_id}/push-decision",
            "/dashboard/api/product/runs/{run_id}/merge-decision",
        }
        expected_gets = {
            "/dashboard/api/product/approvals",
            "/dashboard/api/product/runs",
            "/dashboard/api/product/runs/{run_id}",
            "/dashboard/api/product/evidence",
            "/dashboard/api/product/pr-ci",
            "/dashboard/api/product/ops/summary",
            "/dashboard/api/product/ops/approvals",
        }
        c.add(
            "AC11_post_whitelist_exactly_three",
            posts == expected_posts and gets == expected_gets,
            {"posts": sorted(posts), "gets_count": len(gets)},
            {"posts": sorted(expected_posts), "gets_count": len(expected_gets)},
        )

    checks.safe("ui_page", page_check)
    checks.safe("ui_js", js_check)
    checks.safe("whitelist", whitelist_check)


def _criterion_control() -> dict[str, Any]:
    checks = Checks()
    with tempfile.TemporaryDirectory(prefix="verify-approval-execution-") as tmp:
        base = Path(tmp)
        _push_fixture(base, checks)
        _merge_fixture(base, checks)
        _ui_and_whitelist_fixture(base, checks)
    return {"section": "criterion-control", "checks": checks.items}


# ── live 段（只读、零写） ───────────────────────────────────────────────


def _snapshot_tree(directory: Path) -> dict[str, tuple[int, int]]:
    snapshot: dict[str, tuple[int, int]] = {}
    if not directory.exists():
        return snapshot
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        snapshot[str(path.relative_to(directory))] = (stat.st_size, stat.st_mtime_ns)
    return snapshot


def _live_section(run_dir_arg: str, log_dir_arg: str) -> dict[str, Any]:
    if not run_dir_arg or not log_dir_arg:
        return {
            "section": "live",
            "skipped": True,
            "note": "未提供 --run-dir/--log-dir，live 段跳过（不默认读生产数据）。",
        }
    run_dir = Path(run_dir_arg)
    log_dir = Path(log_dir_arg)
    if not run_dir.is_dir() or not log_dir.is_dir():
        return {
            "section": "live",
            "skipped": True,
            "note": "提供的 --run-dir/--log-dir 不存在或不是目录，live 段跳过。",
            "run_dir": str(run_dir),
            "log_dir": str(log_dir),
        }
    run_before = _snapshot_tree(run_dir)
    log_before = _snapshot_tree(log_dir)
    from app.services.approval_metrics import compute_ops_summary
    from app.services.product_surface import build_approval_queue
    from apps.code_review_pipeline.delivery.push_approval_registry import list_pending

    with _settings(
        delivery_run_record_dir=str(run_dir),
        log_dir=str(log_dir),
    ):
        queue = build_approval_queue()
        summary = compute_ops_summary(str(run_dir), str(log_dir), window="30d")
        sidecars = list_pending(run_dir)
    run_after = _snapshot_tree(run_dir)
    log_after = _snapshot_tree(log_dir)
    unchanged = run_before == run_after and log_before == log_after
    changed: list[str] = []
    if run_before != run_after:
        changed.append("run-dir")
    if log_before != log_after:
        changed.append("log-dir")
    checks = [
        {
            "criterion": "AC13_live_zero_writes",
            "ok": unchanged,
            "got": "unchanged" if unchanged else f"changed:{','.join(changed)}",
            "expected": "unchanged",
        }
    ]
    return {
        "section": "live",
        "skipped": False,
        "run_dir": str(run_dir),
        "log_dir": str(log_dir),
        "pending": summary.get("pending"),
        "queue": {
            "count": queue.get("count"),
            "push_count": queue.get("push_count"),
            "merge_count": queue.get("merge_count"),
        },
        "sidecar_count": len(sidecars),
        "source": summary.get("source"),
        "data_as_of": summary.get("data_as_of"),
        "files_compared": {
            "run_dir": len(run_before),
            "log_dir": len(log_before),
        },
        "checks": checks,
        "note": "live 段只读真实目录（文件集合 + size + mtime_ns 前后对照），不写 Redis、不调 GitHub、不执行任何决定/合并。",
    }


# ── 报告 ───────────────────────────────────────────────────────────────

LIMITATIONS = [
    "B1-a：Web 推送决定 payload 的 channel=web、identity_verified=false；但领域层 FeishuPushApprovalPort 返回的 ChangeApproval.channel 与交付生命周期审计仍硬编码为 feishu / identity_verified=true，本次未改交付领域文件。",
    "B1-a：Web 通道使用部署级令牌 + HITL_WEB_APPROVER_LABEL + GITHUB_APPROVER_LOGINS 白名单，无法证明自然人身份（identity_verified=false），自审批仅按 GitHub login label 比对。",
    "B3-a：合并决定的 reason 只进入路由级 log_request 审计（截断 200 字）；hash-chain 的 human_decision 行不含 reason（不改 task_audit 领域接口）。",
    "B4：合并执行要求共享 PostgresMergeStore 与可用 GitHub token；缺失时始终 503 fail-closed（merge_store_unavailable / github_not_configured）。",
    "B4：推送决定复用 CLI 侧车与共享 Redis；Web 返回 200 仅表示 decision 已写入，需 CLI 在有效期内轮询消费；无共享存储返回 503，过期侧车返回 410。",
    "B5：/dashboard/api/product/* 的 POST 白名单精确为 abandon + push-decision + merge-decision 三个；其余路径保持 405。",
    "live 部署可能当前无 pending（pending=0、侧车=0）；写路径真实验证只在临时目录 + 假存储/假 GitHub 的 fixture 段完成，不触碰生产 Redis / GitHub。",
]


def main() -> int:
    parser = argparse.ArgumentParser(description="W-P2 审批执行面证据卡")
    parser.add_argument("--run-dir", default="")
    parser.add_argument("--log-dir", default="")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    head = _git("rev-parse", "HEAD")
    status_short = _git("status", "--short")

    fixture_section = _criterion_control()
    live = _live_section(args.run_dir, args.log_dir)

    all_checks = fixture_section["checks"] + live.get("checks", [])
    passed = all(check["ok"] for check in all_checks)
    report = {
        "script": "scripts/verify_approval_execution.py",
        "generated_at": datetime.now(UTC).isoformat(),
        "git": {"head": head, "status_short": status_short},
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
        },
        "live": live,
        "criterion_control": fixture_section,
        "limitations": LIMITATIONS,
        "verdict": "pass" if passed else "fail",
    }

    # 自检：报告绝不包含 fixture 审批令牌或 Basic 口令。
    probe_serialized = json.dumps(report, ensure_ascii=False, indent=2)
    secret_leak = GATE_VALUE in probe_serialized or os.environ["DASHBOARD_PASSWORD"] in probe_serialized
    report["secret_leak_check"] = {"ok": not secret_leak, "expected": True}
    if secret_leak:
        report["verdict"] = "fail"
        passed = False
    serialized = json.dumps(report, ensure_ascii=False, indent=2)

    report_path = out_dir / "report.json"
    report_path.write_text(serialized + "\n", encoding="utf-8")

    lines = [
        "# W-P2 审批执行面 · 证据卡",
        "",
        f"- 生成时刻：{report['generated_at']}",
        f"- git.head：`{head}`",
        f"- git.status_short：`{status_short or '(clean)'}`",
        f"- 判定：**{report['verdict']}**",
        f"- 判据：{sum(1 for c in all_checks if c['ok'])}/{len(all_checks)} passed",
        f"- secret_leak_check：`{json.dumps(report['secret_leak_check'], ensure_ascii=False)}`",
        "",
        "## 判据级对照",
        "",
        "| 判据 | 段 | 结果 | got | expected |",
        "| --- | --- | --- | --- | --- |",
    ]
    live_criteria = {check["criterion"] for check in live.get("checks", [])}
    for check in all_checks:
        section = "live" if check["criterion"] in live_criteria else "criterion-control"
        lines.append(
            f"| {check['criterion']} | {section} | {'✅' if check['ok'] else '❌'} "
            f"| `{json.dumps(check['got'], ensure_ascii=False)}` "
            f"| `{json.dumps(check['expected'], ensure_ascii=False)}` |"
        )
    lines += ["", "## live 读数（只读）", ""]
    if live.get("skipped"):
        lines.append(f"- skipped：{live['note']}")
    else:
        lines += [
            f"- run_dir：`{live['run_dir']}`",
            f"- log_dir：`{live['log_dir']}`",
            f"- pending：`{json.dumps(live['pending'], ensure_ascii=False)}`",
            f"- queue：`{json.dumps(live['queue'], ensure_ascii=False)}`",
            f"- sidecar_count：`{live['sidecar_count']}`",
            f"- source：`{json.dumps(live['source'], ensure_ascii=False)}`",
            f"- data_as_of：`{live['data_as_of']}`",
            f"- files_compared：`{json.dumps(live['files_compared'], ensure_ascii=False)}`",
            f"- note：{live['note']}",
        ]
    lines += ["", "## 已知限制", ""]
    lines += [f"- {item}" for item in LIMITATIONS]
    lines += [
        "",
        "## 边界",
        "",
        "- fixture 段全部在临时目录 + 假存储 / fake PostgresMergeStore / fake GitHub 执行，标 `criterion-control`。",
        "- live 段只读真实目录并对照文件集合/size/mtime_ns，零写、不写 Redis、不调 GitHub、不执行决定或合并。",
        "- 本报告不含 token、口令或 .env 内容（已做序列化自检）。",
        "",
    ]
    (out_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")

    summary_lines = [
        f"verdict: {report['verdict']}",
        f"checks: {sum(1 for c in all_checks if c['ok'])}/{len(all_checks)} passed",
        f"git.head: {head}",
        f"live: {'skipped' if live.get('skipped') else 'read-only ok' if all(c['ok'] for c in live.get('checks', [])) else 'failed'}",
        f"secret_leak_check: {'ok' if not secret_leak else 'FAIL'}",
    ]
    (out_dir / "summary.txt").write_text("\n".join(summary_lines) + "\n", encoding="utf-8")
    print("\n".join(summary_lines))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
