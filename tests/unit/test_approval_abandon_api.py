"""abandon 写端点的回归（W-P1 契约 §3.5、AC6–AC8）。

只在临时目录执行，绝不触碰真实 run。钉住六件事：
1. 鉴权矩阵（AC6）：无 Basic 401、无/错令牌 403、未配置 503、insecure 不绕过；
2. 失败请求不改变 run、不写审计、不消耗记录；
3. 幂等（AC7）：已 abandoned → 200 already=true，run 文件字节不变；
4. 状态拒绝（AC7）：merging/merged/rejected → 409 state_refused；
5. 活进程持锁 → 409 live_run；陈旧锁替换有 warning（AC7）；
6. 审计（AC8）：成功后 JSONL 出现 action=abandoned/operator/reason/route；
   审计失败 → 502 且 state_changed=true。
"""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import UTC, datetime
from pathlib import Path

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
    FailureCode,
    FailureInfo,
    PushOutcome,
)
from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore
from apps.code_review_pipeline.merge_store import MergeRecord
from tests.support import app_client, dashboard_password

TOKEN = "test-web-approver-token"


@pytest.fixture
def run_dir(tmp_path, monkeypatch):
    directory = tmp_path / "delivery-runs"
    directory.mkdir()
    monkeypatch.setattr(settings, "delivery_run_record_dir", str(directory))
    return directory


@pytest.fixture
def log_dir(tmp_path, monkeypatch):
    """把审计条目隔离到临时目录。

    WAL 单例的 ``_config.directory`` 在进程内固化（conftest 的 _TEST_LOG_DIR），
    monkeypatch ``settings.log_dir`` 改不动写路径；因此这里把
    ``app.audit.recorder.record``（WalDeliveryAudit.record 的唯一出口）替换成
    捕获替身，并把条目按审计 JSONL 的形状写进临时目录，供断言复用。
    """
    directory = tmp_path / "audit-logs"
    directory.mkdir()
    monkeypatch.setattr(settings, "log_dir", str(directory))
    captured: list[dict] = []

    import app.audit.recorder as recorder_mod
    from apps.code_review_pipeline.delivery import audit as delivery_audit_mod
    from app.audit.models import AuditEntry
    from app.audit.wal import _canonical_payload, _chain_hash

    real_record = recorder_mod.record
    assert callable(real_record)

    async def capture_and_chain(entry: AuditEntry) -> None:
        captured.append(entry)
        # 与 AsyncWal.append 相同的哈希链渲染，落盘到临时目录供断言。
        record_dict = entry.to_audit_dict()
        record_dict.pop("agent_output", None)
        record_dict["writer"] = "test"
        rows = _audit_lines(directory)
        previous = rows[-1]["entry_hash"] if rows else ""
        record_dict["prev_hash"] = previous
        record_dict["entry_hash"] = _chain_hash(previous, _canonical_payload(record_dict))
        path = directory / f"audit-{datetime.now(UTC).date().isoformat()}.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record_dict, ensure_ascii=False) + "\n")

    monkeypatch.setattr(recorder_mod, "record", capture_and_chain)
    # WalDeliveryAudit 以 ``from app.audit.recorder import record as record_audit``
    # 按值绑定；必须替换它模块里的名字才拦得住。
    monkeypatch.setattr(delivery_audit_mod, "record_audit", capture_and_chain)
    return directory


@pytest.fixture
def approver_token(monkeypatch):
    monkeypatch.setattr(settings, "hitl_web_approver_token", TOKEN)
    monkeypatch.setattr(settings, "hitl_web_approver_label", "web-approver-test")
    return TOKEN


def _basic_header() -> str:
    raw = f"admin:{dashboard_password()}"
    return "Basic " + base64.b64encode(raw.encode("utf-8")).decode("ascii")


def _abandon_headers(token: str | None = TOKEN) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["X-HITL-Approver-Token"] = token
    return headers


def _run(
    run_id: str,
    state: DeliveryRunState,
    *,
    push: PushOutcome | None = None,
    merge: MergeRecord | None = None,
    failure: FailureInfo | None = None,
) -> DeliveryRun:
    request = DeliveryRequest(
        trace_id="trace-1",
        repo="owner/name",
        base_sha="a" * 40,
        base_branch="main",
        branch="moa/fix",
        goal="fix the bug",
        title="fix title",
        body="",
    )
    moment = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    return DeliveryRun(
        schema_version=SCHEMA_VERSION,
        run_id=run_id,
        trace_id="trace-1",
        request=request,
        topology="single",
        state=state,
        attempts=(),
        verification=None,
        verifier_verdicts=(),
        bundle=None,
        push=push,
        merge=merge,
        usage=DeliveryUsage(),
        failure=failure,
        started_at=moment,
        updated_at=moment,
    )


def _push(number: int = 42) -> PushOutcome:
    return PushOutcome(
        branch="moa/fix",
        commit_sha="d" * 40,
        pull_request=PullRequestRef(
            number=number,
            url=f"https://github.com/owner/name/pull/{number}",
            head_sha="d" * 40,
        ),
    )


def _save(directory: Path, run: DeliveryRun) -> None:
    asyncio.run(DeliveryRunStore(directory).save(run))


def _audit_lines(log_dir: Path) -> list[dict]:
    rows: list[dict] = []
    for path in sorted(log_dir.glob("audit-*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


# ── 鉴权矩阵（AC6）───────────────────────────────────────────────────


def _seed_abandonable(run_dir: Path) -> None:
    _save(run_dir, _run("run-open", DeliveryRunState.NEEDS_HUMAN))


def test_unauthenticated_returns_401_and_writes_nothing(run_dir, log_dir, approver_token):
    _seed_abandonable(run_dir)
    # 不带 Basic 凭据的原始客户端（app_client 会自动注入，这里必须显式裸连）。
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        response = client.post(
            "/dashboard/api/product/runs/run-open/abandon",
            json={"reason": "cleanup"},
        )
    assert response.status_code == 401
    assert _audit_lines(log_dir) == []
    # run 未变
    run = DeliveryRunStore(run_dir).load("run-open")
    assert run.state is DeliveryRunState.NEEDS_HUMAN


def test_basic_without_token_returns_403(run_dir, log_dir, approver_token):
    _seed_abandonable(run_dir)
    with app_client(app) as client:
        response = client.post(
            "/dashboard/api/product/runs/run-open/abandon",
            json={"reason": "cleanup"},
        )
    assert response.status_code == 403
    assert response.json()["error"] == "unauthorized"
    assert _audit_lines(log_dir) == []
    assert DeliveryRunStore(run_dir).load("run-open").state is DeliveryRunState.NEEDS_HUMAN


def test_wrong_token_returns_403(run_dir, log_dir, approver_token):
    _seed_abandonable(run_dir)
    with app_client(app) as client:
        response = client.post(
            "/dashboard/api/product/runs/run-open/abandon",
            headers=_abandon_headers("wrong-token"),
            json={"reason": "cleanup"},
        )
    assert response.status_code == 403
    assert _audit_lines(log_dir) == []


def test_token_unconfigured_returns_503(run_dir, log_dir, monkeypatch):
    monkeypatch.setattr(settings, "hitl_web_approver_token", "")
    _seed_abandonable(run_dir)
    with app_client(app) as client:
        response = client.post(
            "/dashboard/api/product/runs/run-open/abandon",
            headers=_abandon_headers(),
            json={"reason": "cleanup"},
        )
    assert response.status_code == 503
    assert response.json()["error"] == "web_approver_not_configured"
    assert _audit_lines(log_dir) == []
    assert DeliveryRunStore(run_dir).load("run-open").state is DeliveryRunState.NEEDS_HUMAN


def test_insecure_does_not_bypass_token_gate(run_dir, log_dir, monkeypatch, approver_token):
    monkeypatch.setattr(settings, "gateway_allow_insecure", "1")
    _seed_abandonable(run_dir)
    with app_client(app) as client:
        response = client.post(
            "/dashboard/api/product/runs/run-open/abandon",
            headers=_abandon_headers("wrong-token"),
            json={"reason": "cleanup"},
        )
    assert response.status_code == 403
    assert _audit_lines(log_dir) == []


def test_invalid_reason_rejected_before_side_effects(run_dir, log_dir, approver_token):
    _seed_abandonable(run_dir)
    with app_client(app) as client:
        missing = client.post(
            "/dashboard/api/product/runs/run-open/abandon",
            headers=_abandon_headers(),
            json={"reason": "   "},
        )
        too_long = client.post(
            "/dashboard/api/product/runs/run-open/abandon",
            headers=_abandon_headers(),
            json={"reason": "x" * 501},
        )
    assert missing.status_code == 400
    assert too_long.status_code == 400
    assert _audit_lines(log_dir) == []


def test_unknown_run_returns_404(run_dir, log_dir, approver_token):
    with app_client(app) as client:
        response = client.post(
            "/dashboard/api/product/runs/no-such-run/abandon",
            headers=_abandon_headers(),
            json={"reason": "cleanup"},
        )
    assert response.status_code == 404
    assert _audit_lines(log_dir) == []


# ── 成功路径与审计（AC8）─────────────────────────────────────────────


def test_abandon_success_writes_audit_with_route(run_dir, log_dir, approver_token):
    _save(run_dir, _run("run-open", DeliveryRunState.NEEDS_HUMAN))
    before = (run_dir / "run-open.json").read_bytes()
    with app_client(app) as client:
        response = client.post(
            "/dashboard/api/product/runs/run-open/abandon",
            headers=_abandon_headers(),
            json={"reason": "stale backlog cleanup"},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["already"] is False
    assert body["state"] == "abandoned"
    # run 文件已更新为 abandoned
    run = DeliveryRunStore(run_dir).load("run-open")
    assert run.state is DeliveryRunState.ABANDONED
    assert run.failure is not None and run.failure.code.value == "abandoned"
    # 审计条目（AC8）
    rows = [row for row in _audit_lines(log_dir) if row.get("action") == "abandoned"]
    assert len(rows) == 1
    row = rows[0]
    assert row["run_id"] == "run-open"
    assert row["from_state"] == "needs_human"
    assert row["to_state"] == "abandoned"
    assert row["operator"] == "web-approver-test"
    assert row["reason"] == "stale backlog cleanup"
    assert row["route"] == "POST /dashboard/api/product/runs/run-open/abandon"
    assert row["entry_hash"]  # 进哈希链


def test_abandon_already_is_idempotent_bytes_unchanged(run_dir, log_dir, approver_token):
    _save(run_dir, _run("run-done", DeliveryRunState.ABANDONED,
                        failure=FailureInfo(FailureCode.ABANDONED, "prior")))
    path = run_dir / "run-done.json"
    before = path.read_bytes()
    with app_client(app) as client:
        response = client.post(
            "/dashboard/api/product/runs/run-done/abandon",
            headers=_abandon_headers(),
            json={"reason": "repeat"},
        )
    assert response.status_code == 200
    assert response.json()["already"] is True
    assert path.read_bytes() == before
    # 不重复审计
    rows = [row for row in _audit_lines(log_dir) if row.get("action") == "abandoned"]
    assert rows == []


# ── 状态拒绝（AC7）───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("state", "push", "merge"),
    [
        (DeliveryRunState.MERGING, _push(), None),
        (DeliveryRunState.MERGED, _push(), None),
        (DeliveryRunState.REJECTED, None, None),
    ],
)
def test_abandon_refused_states(run_dir, log_dir, approver_token, state, push, merge):
    _save(run_dir, _run(f"run-{state.value}", state, push=push, merge=merge))
    with app_client(app) as client:
        response = client.post(
            f"/dashboard/api/product/runs/run-{state.value}/abandon",
            headers=_abandon_headers(),
            json={"reason": "cleanup"},
        )
    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "state_refused"
    assert "reason" in body["message"].lower() or "state" in body["message"].lower()
    # run 未变
    assert DeliveryRunStore(run_dir).load(f"run-{state.value}").state is state
    assert _audit_lines(log_dir) == []


# ── 活进程持锁与陈旧锁（AC7）────────────────────────────────────────


def _write_lock(run_dir: Path, repo: str, *, pid: int, alive: bool) -> Path:
    lock_dir = run_dir / ".locks"
    lock_dir.mkdir(exist_ok=True)
    lock_path = lock_dir / f"delivery-{repo.replace('/', '-')}.lock"
    lock_path.write_text(
        json.dumps({"pid": pid, "started_at": datetime.now(UTC).isoformat(), "host": "test-host"}) + "\n",
        encoding="utf-8",
    )
    return lock_path


def test_abandon_live_run_lock_returns_409(run_dir, log_dir, approver_token, monkeypatch):
    _save(run_dir, _run("run-locked", DeliveryRunState.NEEDS_HUMAN))
    _write_lock(run_dir, "owner/name", pid=999999, alive=True)
    # abandon.py 以 ``from ... import acquire`` 按值绑定：替换它模块里的 acquire，
    # 让「活进程持锁」路径可判定（不依赖真实 pid 998999 是否存在）。
    from apps.code_review_pipeline.delivery import abandon as abandon_mod

    def refuse_acquire(path, **kwargs):
        return None  # None = 活持有者拒绝

    monkeypatch.setattr(abandon_mod, "acquire", refuse_acquire)
    with app_client(app) as client:
        response = client.post(
            "/dashboard/api/product/runs/run-locked/abandon",
            headers=_abandon_headers(),
            json={"reason": "cleanup"},
        )
    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "live_run"
    assert body["holder"]["pid"] == 999999
    assert body["holder"]["host"] == "test-host"
    # run 不变、无审计
    assert DeliveryRunStore(run_dir).load("run-locked").state is DeliveryRunState.NEEDS_HUMAN
    assert _audit_lines(log_dir) == []


def test_abandon_replaces_stale_lock_with_warning(run_dir, log_dir, approver_token, monkeypatch):
    _save(run_dir, _run("run-stale", DeliveryRunState.NEEDS_HUMAN))
    _write_lock(run_dir, "owner/name", pid=999999, alive=False)
    # acquire 默认用真实 _pid_alive：999999 不是活进程（若真有该 pid，测试改 pid）
    with app_client(app) as client:
        response = client.post(
            "/dashboard/api/product/runs/run-stale/abandon",
            headers=_abandon_headers(),
            json={"reason": "cleanup"},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    # AC7：陈旧锁替换要在响应里给出 warning（不能只打到 stderr）
    assert "replaced stale delivery lock" in body["warning"]
    assert "pid=999999" in body["warning"]
    assert DeliveryRunStore(run_dir).load("run-stale").state is DeliveryRunState.ABANDONED
    # 锁文件已被释放（finally release）
    assert not (run_dir / ".locks" / "delivery-owner-name.lock").exists()


def test_abandon_in_process_lock_reports_lock_held(run_dir, log_dir, approver_token, monkeypatch):
    """同进程内的并发请求（锁 pid == 当前进程）→ 409 lock_held（契约 §3.5）。"""
    import os

    _save(run_dir, _run("run-busy", DeliveryRunState.NEEDS_HUMAN))
    _write_lock(run_dir, "owner/name", pid=os.getpid(), alive=True)
    from apps.code_review_pipeline.delivery import abandon as abandon_mod

    monkeypatch.setattr(abandon_mod, "acquire", lambda path, **kwargs: None)
    with app_client(app) as client:
        response = client.post(
            "/dashboard/api/product/runs/run-busy/abandon",
            headers=_abandon_headers(),
            json={"reason": "cleanup"},
        )
    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "lock_held"
    assert body["holder"]["pid"] == os.getpid()
    assert DeliveryRunStore(run_dir).load("run-busy").state is DeliveryRunState.NEEDS_HUMAN
    assert _audit_lines(log_dir) == []


def test_token_gate_runs_before_body_validation(run_dir, log_dir, approver_token):
    """AC6：无令牌时即使请求体非法也先 403，不泄露后续校验行为。"""
    _seed_abandonable(run_dir)
    with app_client(app) as client:
        response = client.post(
            "/dashboard/api/product/runs/run-open/abandon",
            content=b"{not-json",
            headers={"Content-Type": "application/json"},
        )
    assert response.status_code == 403
    assert _audit_lines(log_dir) == []


# ── 有 PR 的 run：MergeStore 语义（AC7/AC8）──────────────────────────


def test_abandon_with_pr_without_pg_merge_store_fails_closed(run_dir, log_dir, approver_token, monkeypatch):
    """内存 MergeStore 不可用 → 503 merge_store_unavailable，不放弃（fail-closed）。"""
    from apps.code_review_pipeline.merge_store import build_merge_store

    monkeypatch.setattr(
        "app.routes.product_surface.build_merge_store", build_merge_store
    )
    _save(run_dir, _run("run-pr", DeliveryRunState.NEEDS_HUMAN, push=_push()))
    with app_client(app) as client:
        response = client.post(
            "/dashboard/api/product/runs/run-pr/abandon",
            headers=_abandon_headers(),
            json={"reason": "cleanup"},
        )
    assert response.status_code == 503
    body = response.json()
    assert body["error"] == "merge_store_unavailable"
    assert DeliveryRunStore(run_dir).load("run-pr").state is DeliveryRunState.NEEDS_HUMAN
    assert _audit_lines(log_dir) == []


def test_abandon_with_pr_supersedes_then_writes_run(run_dir, log_dir, approver_token, monkeypatch):
    """Postgres MergeStore 替身：先 supersede，再写 run，顺序符合 AC8。"""
    from apps.code_review_pipeline.merge_store import PostgresMergeStore

    class FakePgMergeStore(PostgresMergeStore):
        """继承以通过 isinstance 检查；实际用内存字典。"""

        def __init__(self) -> None:  # noqa: D107 - 测试替身不调用父类连接
            self._records = {}

        def get(self, identity):
            return self._records.get(identity)

        def transition(self, identity, action, *, at, **updates):
            from apps.code_review_pipeline.merge_state import MergeAction, MergeState, next_state

            record = self._records[identity]
            target = next_state(MergeState(record.state), action)
            entry = {"from": record.state, "to": target.value, "action": action.value, "at": at}
            updated = MergeRecord(
                **{**{f: getattr(record, f) for f in (
                    "repo", "pr_number", "head_sha", "state", "ci_state",
                    "approver", "merged_sha", "failure_reason", "run_id",
                    "trace_id", "bundle_hash")},
                    "state": target.value,
                    "transitions": (*record.transitions, entry)},
            )
            self._records[identity] = updated
            self.transition_calls = getattr(self, "transition_calls", 0) + 1
            return updated

    store_impl = FakePgMergeStore()
    store_impl._records = {}
    identity = ("owner/name", 42, "d" * 40)
    store_impl._records[identity] = MergeRecord(
        repo="owner/name", pr_number=42, head_sha="d" * 40, state="awaiting_approval"
    )
    monkeypatch.setattr(
        "app.routes.product_surface.build_merge_store", lambda: store_impl
    )
    _save(run_dir, _run("run-pr", DeliveryRunState.AWAITING_MERGE_APPROVAL, push=_push()))
    with app_client(app) as client:
        response = client.post(
            "/dashboard/api/product/runs/run-pr/abandon",
            headers=_abandon_headers(),
            json={"reason": "cleanup with pr"},
        )
    assert response.status_code == 200
    assert response.json()["merge_record"] == "superseded"
    # 合并记录先 superseded
    record = store_impl.get(identity)
    assert record.state == "superseded"
    # run 后写 abandoned
    run = DeliveryRunStore(run_dir).load("run-pr")
    assert run.state is DeliveryRunState.ABANDONED
    # 审计带 merge_record 字段
    rows = [row for row in _audit_lines(log_dir) if row.get("action") == "abandoned"]
    assert len(rows) == 1
    assert rows[0]["merge_record"] == "superseded"


def test_abandon_with_pr_supersede_failure_leaves_run_unchanged(
    run_dir, log_dir, approver_token, monkeypatch
):
    from apps.code_review_pipeline.merge_store import PostgresMergeStore

    class FailingPgMergeStore(PostgresMergeStore):
        def __init__(self) -> None:  # noqa: D107 - 测试替身
            pass

        def get(self, identity):
            return MergeRecord(
                repo="owner/name", pr_number=42, head_sha="d" * 40,
                state="awaiting_approval",
            )

        def transition(self, identity, action, *, at, **updates):
            raise RuntimeError("database down")

    failing = FailingPgMergeStore()
    monkeypatch.setattr(
        "app.routes.product_surface.build_merge_store", lambda: failing
    )
    _save(run_dir, _run("run-pr-fail", DeliveryRunState.AWAITING_MERGE_APPROVAL, push=_push()))
    with app_client(app) as client:
        response = client.post(
            "/dashboard/api/product/runs/run-pr-fail/abandon",
            headers=_abandon_headers(),
            json={"reason": "cleanup"},
        )
    assert response.status_code == 502
    body = response.json()
    assert body["ok"] is False
    assert body["error"] == "supersede_failed"
    # run 不变（整单拒绝）
    assert DeliveryRunStore(run_dir).load("run-pr-fail").state is DeliveryRunState.AWAITING_MERGE_APPROVAL
    assert _audit_lines(log_dir) == []


def test_abandon_audit_failure_returns_502_with_state_changed(
    run_dir, log_dir, approver_token, monkeypatch
):
    """审计替身抛错：run 已终结但审计未写 → 502，state_changed=true，不得 200。"""
    _save(run_dir, _run("run-audit-fail", DeliveryRunState.NEEDS_HUMAN))
    import app.routes.product_surface as route_mod

    class FailingAdapter:
        def __init__(self, route: str) -> None:
            pass

        async def record(self, *, run, previous, current, detail) -> None:
            raise RuntimeError("wal disk full")

    monkeypatch.setattr(route_mod, "_RouteAbandonAudit", FailingAdapter)
    with app_client(app) as client:
        response = client.post(
            "/dashboard/api/product/runs/run-audit-fail/abandon",
            headers=_abandon_headers(),
            json={"reason": "cleanup"},
        )
    assert response.status_code == 502
    body = response.json()
    assert body["ok"] is False
    assert body["state_changed"] is True
    assert body["audit"] == "failed"
    # run 已终结（审计失败不回滚）
    assert DeliveryRunStore(run_dir).load("run-audit-fail").state is DeliveryRunState.ABANDONED


# ── 并发重复（AC7）───────────────────────────────────────────────────


def test_concurrent_abandon_yields_single_migration(run_dir, log_dir, approver_token):
    """两次串行调用：一次成功迁移、第二次 already=true，不出现两条 abandoned 审计。"""
    _save(run_dir, _run("run-twice", DeliveryRunState.NEEDS_HUMAN))
    with app_client(app) as client:
        first = client.post(
            "/dashboard/api/product/runs/run-twice/abandon",
            headers=_abandon_headers(),
            json={"reason": "first"},
        )
        second = client.post(
            "/dashboard/api/product/runs/run-twice/abandon",
            headers=_abandon_headers(),
            json={"reason": "second"},
        )
    assert first.status_code == 200
    assert first.json()["already"] is False
    assert second.status_code == 200
    assert second.json()["already"] is True
    rows = [row for row in _audit_lines(log_dir) if row.get("action") == "abandoned"]
    assert len(rows) == 1
