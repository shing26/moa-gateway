"""交付事件 webhook（issue #26）的单测。

被测的是**路由自己的判断**：开关、签名 fail-closed、action 过滤、状态机转移。
CI 轮询与合并执行由既有模块承担，它们的语义由各自的测试盯着，这里全部打桩。
"""
from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from app.config import settings
from app.main import app
from apps.code_review_pipeline.merge_store import MergeStore
from apps.code_review_pipeline.routing.github_signature import sign_payload
from tests.support import app_client

_SECRET = "test-delivery-webhook-secret"


class RecordingNotifier:
    """替换 MergeNotifier：只记录调用，不发真飞书。"""

    def __init__(self) -> None:
        self.opened: list[dict[str, Any]] = []
        self.resolved: list[dict[str, Any]] = []

    async def send_pr_opened_card(
        self, record: Any, *, title: str, url: str, source: str = ""
    ) -> bool:
        # source 是 P0-A 新增的可选参数；既有断言只关心 title/url，保持零变化。
        self.opened.append(
            {"task_key": record.task_key, "title": title, "url": url}
        )
        return True

    async def send_resolved_card(
        self, record: Any, outcome: str, detail: str = ""
    ) -> bool:
        self.resolved.append(
            {
                "task_key": record.task_key,
                "outcome": outcome,
                "detail": detail,
                "card_message_id": record.card_message_id,
            }
        )
        return True


@pytest.fixture(autouse=True)
def _patch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "delivery_webhook_enabled", True)
    monkeypatch.setattr(settings, "github_webhook_secret", _SECRET)
    monkeypatch.setattr(settings, "gateway_allow_insecure", "")


def _wire(monkeypatch: pytest.MonkeyPatch, store: MergeStore, notifier: RecordingNotifier) -> None:
    from app.routes import github_delivery as route

    monkeypatch.setattr(route, "merge_store", store, raising=False)
    monkeypatch.setattr(route, "_notifier", lambda: notifier, raising=False)


def _post(
    client: Any,
    payload: dict[str, Any],
    *,
    secret: str | None = None,
    signed: bool = True,
    event: str | None = None,
    delivery_id: str | None = None,
) -> Any:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if signed:
        used = _SECRET if secret is None else secret
        headers["X-Hub-Signature-256"] = sign_payload(raw, used)
    if event is not None:
        headers["X-GitHub-Event"] = event
    if delivery_id is not None:
        headers["X-GitHub-Delivery"] = delivery_id
    return client.post("/webhook/github/delivery", content=raw, headers=headers)


def _pr_payload(action: str, pr_number: int, sha: str, **extra: Any) -> dict[str, Any]:
    pr: dict[str, Any] = {"number": pr_number, "head": {"sha": sha}}
    pr.update(extra)
    return {
        "action": action,
        "number": pr_number,
        "pull_request": pr,
        "repository": {"full_name": "shing26/moa-gateway"},
    }


def test_disabled_flag_returns_404(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认关闭：没显式打开时这个端点不存在——默认行为改变必须显式开。"""
    monkeypatch.setattr(settings, "delivery_webhook_enabled", False)
    _wire(monkeypatch, MergeStore(), RecordingNotifier())
    client = app_client(app)
    response = _post(client, _pr_payload("opened", 1, "aaaa0000"))
    assert response.status_code == 404


def test_rejects_unsigned_and_bad_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """与 review webhook 同一道门：无签名 / 签错 / secret 未配都 fail-closed。"""
    _wire(monkeypatch, MergeStore(), RecordingNotifier())
    client = app_client(app)
    assert _post(client, _pr_payload("opened", 1, "aaaa0000"), signed=False).status_code == 401
    assert _post(client, _pr_payload("opened", 1, "aaaa0000"), secret="wrong").status_code == 401
    monkeypatch.setattr(settings, "github_webhook_secret", "")
    assert _post(client, _pr_payload("opened", 1, "aaaa0000")).status_code == 401


def test_unhandled_action_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """labeled / edited 这类事件 200 ignored，不产生任何记录。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    _wire(monkeypatch, store, notifier)
    client = app_client(app)
    for action in ("labeled", "edited", "assigned"):
        response = _post(client, _pr_payload(action, 7, "aaaa0000"))
        assert response.status_code == 200, action
        assert response.json().get("status") == "ignored", action
    assert store.list_open() == []
    assert notifier.opened == []


def test_opened_creates_watching_record_and_sends_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MergeStore()
    notifier = RecordingNotifier()
    _wire(monkeypatch, store, notifier)
    client = app_client(app)
    response = _post(
        client,
        _pr_payload(
            "opened",
            26,
            "bee00000face",
            title="feat: feishu delivery bridge",
            html_url="https://github.com/shing26/moa-gateway/pull/26",
        ),
    )
    assert response.status_code == 202
    assert response.json().get("state") == "watching"
    assert len(store.list_open()) == 1
    record = store.list_open()[0]
    assert record.repo == "shing26/moa-gateway"
    assert record.pr_number == 26
    assert record.head_sha == "bee00000face"
    assert record.state == "watching"
    # 通知卡无按钮（notification），但必须真的发了
    assert notifier.opened == [
        {
            "task_key": "shing26/moa-gateway#26@bee00000face",
            "title": "feat: feishu delivery bridge",
            "url": "https://github.com/shing26/moa-gateway/pull/26",
        }
    ]


def test_opened_redelivery_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一 (repo, pr, sha) 重投 → 200 idempotent，记录数与通知数都不变。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    _wire(monkeypatch, store, notifier)
    client = app_client(app)
    payload = _pr_payload("opened", 26, "bee00000face")
    assert _post(client, payload).status_code == 202
    second = _post(client, payload)
    assert second.status_code == 200
    assert second.json().get("status") == "idempotent"
    assert len(store.list_open()) == 1
    assert len(notifier.opened) == 1


def test_synchronize_supersedes_old_head(monkeypatch: pytest.MonkeyPatch) -> None:
    """新 push = 新身份：旧记录 SUPERSEDED，新记录 WATCHING。

    这是 MergeRecord 身份三元组（"sha 变了就是另一条记录"）在事件入口的兑现：
    谁也不能再批准一个已经不是 head 的 sha。
    """
    store = MergeStore()
    notifier = RecordingNotifier()
    _wire(monkeypatch, store, notifier)
    client = app_client(app)
    assert _post(client, _pr_payload("opened", 26, "bee00000face")).status_code == 202
    response = _post(client, _pr_payload("synchronize", 26, "cafe1111dead"))
    assert response.status_code == 202
    assert response.json().get("superseded") == 1
    open_records = store.list_open()
    assert [r.head_sha for r in open_records] == ["cafe1111dead"]
    old = store.get(("shing26/moa-gateway", 26, "bee00000face"))
    assert old is not None and old.state == "superseded"


def test_closed_terminates_open_records_with_honest_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 在 GitHub 侧被关/被合 → 通道记录进终态，原因如实写进 failure_reason。

    状态机没有"通道外完成"这个动作——本切片不动治理状态机，用 FAIL（终态 +
    原因如实）是现有动作里唯一不撒谎的选择。
    """
    store = MergeStore()
    notifier = RecordingNotifier()
    _wire(monkeypatch, store, notifier)
    client = app_client(app)
    _post(client, _pr_payload("opened", 26, "bee00000face"))
    response = _post(
        client,
        _pr_payload("closed", 26, "bee00000face", merged=True),
    )
    assert response.status_code == 200
    assert response.json().get("terminated") == 1
    assert store.list_open() == []
    record = store.get(("shing26/moa-gateway", 26, "bee00000face"))
    assert record is not None and record.state == "failed"
    assert "合并" in record.failure_reason


def test_closed_merged_retires_existing_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3：PR 在通道外被合并 → 审批卡改成「未经审批合并」终态。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    _wire(monkeypatch, store, notifier)
    client = app_client(app)
    _post(client, _pr_payload("opened", 26, "bee00000face"))
    record = store.get(("shing26/moa-gateway", 26, "bee00000face"))
    assert record is not None
    store.save(replace(record, card_message_id="om_merge_1"))

    response = _post(
        client,
        _pr_payload(
            "closed",
            26,
            "bee00000face",
            merged=True,
            merge_commit_sha="0123456789abcdef",
        ),
    )

    assert response.status_code == 200
    assert notifier.resolved == [
        {
            "task_key": "shing26/moa-gateway#26@bee00000face",
            "outcome": "external_merged",
            "detail": "0123456789abcdef",
            "card_message_id": "om_merge_1",
        }
    ]


def test_closed_unmerged_retires_card_as_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3：PR 被关闭 → 审批卡改成「合并失败」终态并带原因。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    _wire(monkeypatch, store, notifier)
    client = app_client(app)
    _post(client, _pr_payload("opened", 26, "bee00000face"))
    record = store.get(("shing26/moa-gateway", 26, "bee00000face"))
    assert record is not None
    store.save(replace(record, card_message_id="om_close_1"))

    _post(client, _pr_payload("closed", 26, "bee00000face", merged=False))

    assert len(notifier.resolved) == 1
    resolved = notifier.resolved[0]
    assert resolved["outcome"] == "failed"
    assert "关闭" in resolved["detail"]
    assert resolved["card_message_id"] == "om_close_1"


def test_synchronize_retires_superseded_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T3：PR head 变了 → 旧记录的审批卡改成「已作废」终态。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    _wire(monkeypatch, store, notifier)
    client = app_client(app)
    _post(client, _pr_payload("opened", 26, "bee00000face"))
    old = store.get(("shing26/moa-gateway", 26, "bee00000face"))
    assert old is not None
    store.save(replace(old, card_message_id="om_old_head"))

    response = _post(client, _pr_payload("synchronize", 26, "cafe1111dead"))

    assert response.status_code == 202
    assert notifier.resolved == [
        {
            "task_key": "shing26/moa-gateway#26@bee00000face",
            "outcome": "superseded",
            "detail": "",
            "card_message_id": "om_old_head",
        }
    ]


def test_missing_identity_fields_return_400(monkeypatch: pytest.MonkeyPatch) -> None:
    """payload 缺身份字段 → 400，不落一条没法轮询的空记录。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    _wire(monkeypatch, store, notifier)
    client = app_client(app)
    raw = json.dumps(
        {"action": "opened", "repository": {"full_name": "shing26/moa-gateway"}},
        separators=(",", ":"),
    ).encode("utf-8")
    response = client.post(
        "/webhook/github/delivery",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": sign_payload(raw, _SECRET),
        },
    )
    assert response.status_code == 400
    assert store.list_open() == []


# ── provider-verified 豁免：无 X-Gateway-Token 的签名投递（2026-11-20）──

_GATEWAY_TOKEN = "unused-gateway-token"  # nosec B105


def _isolated_client():
    """独立 app + 真实路由 + fail-closed 中间件，且不预置任何请求头。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.middleware.auth import AuthMiddleware
    from app.routes.github_delivery import router as delivery_router

    inner = FastAPI()
    inner.include_router(delivery_router)
    inner.add_middleware(
        AuthMiddleware,
        token=_GATEWAY_TOKEN,
        allow_insecure=False,
    )
    return TestClient(inner)


def test_signed_ping_passes_without_gateway_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """A1：有效 HMAC、无 X-Gateway-Token、token 非空、insecure=0 → 200 ignored。"""
    _wire(monkeypatch, MergeStore(), RecordingNotifier())
    client = _isolated_client()
    raw = json.dumps(
        {"zen": "keep it logically awesome", "hook_id": 1},
        separators=(",", ":"),
    ).encode("utf-8")
    response = client.post(
        "/webhook/github/delivery",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": sign_payload(raw, _SECRET),
        },
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}


def test_unsigned_or_bad_signature_rejected_without_gateway_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2：缺失/错误 HMAC → 401（不是 500），响应体不区分缺头与算错。"""
    _wire(monkeypatch, MergeStore(), RecordingNotifier())
    client = _isolated_client()
    raw = json.dumps({"action": "ping"}, separators=(",", ":")).encode("utf-8")

    missing = client.post(
        "/webhook/github/delivery",
        content=raw,
        headers={"Content-Type": "application/json"},
    )
    assert missing.status_code == 401
    assert missing.json() == {"error": "unauthorized"}
    assert "signature" not in missing.text.lower()

    wrong = client.post(
        "/webhook/github/delivery",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": sign_payload(raw, "wrong-secret"),
        },
    )
    assert wrong.status_code == 401
    assert wrong.json() == missing.json()
    assert "signature" not in wrong.text.lower()


def test_missing_secret_fails_closed_without_gateway_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A3：GITHUB_WEBHOOK_SECRET 为空且 insecure=0 → 路由 401，豁免不变成开门。"""
    _wire(monkeypatch, MergeStore(), RecordingNotifier())
    monkeypatch.setattr(settings, "github_webhook_secret", "")
    monkeypatch.setattr(settings, "gateway_allow_insecure", "")
    client = _isolated_client()
    raw = json.dumps({"action": "ping"}, separators=(",", ":")).encode("utf-8")

    unsigned = client.post(
        "/webhook/github/delivery",
        content=raw,
        headers={"Content-Type": "application/json"},
    )
    assert unsigned.status_code == 401
    assert unsigned.json() == {"error": "unauthorized"}

    signed_with_empty_secret = client.post(
        "/webhook/github/delivery",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": sign_payload(raw, ""),
        },
    )
    assert signed_with_empty_secret.status_code == 401
    assert signed_with_empty_secret.json() == {"error": "unauthorized"}


# ── P0-A：快回执 / 落库失败 503 / 事件头护栏 / 发卡 claim ───────────────


class _StoreCheckingNotifier(RecordingNotifier):
    """C1：发卡时 store 里必须已有记录（证明"先落库、后发卡"的顺序）。"""

    def __init__(self, store: MergeStore) -> None:
        super().__init__()
        self._store = store
        self.sources: list[str] = []

    async def send_pr_opened_card(
        self, record: Any, *, title: str, url: str, source: str = ""
    ) -> bool:
        assert self._store.get(record.identity) is not None
        self.sources.append(source)
        return await super().send_pr_opened_card(
            record, title=title, url=url, source=source
        )


def test_opened_returns_202_with_queued_card_and_stores_before_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C1：202 + card=queued；后台发卡时记录已落库（顺序，不是墙钟）。"""
    store = MergeStore()
    notifier = _StoreCheckingNotifier(store)
    _wire(monkeypatch, store, notifier)
    client = app_client(app)

    response = _post(
        client,
        _pr_payload(
            "opened",
            26,
            "bee00000face",
            title="feat: queued card",
            html_url="https://github.com/shing26/moa-gateway/pull/26",
        ),
    )

    assert response.status_code == 202
    assert response.json().get("card") == "queued"
    assert len(notifier.opened) == 1
    assert notifier.sources == ["webhook"]


class _OperationalStore(MergeStore):
    """store 读/写抛 ``psycopg.OperationalError`` 的替身（C2）。"""

    def __init__(self, *, fail_on: str) -> None:
        super().__init__()
        self._fail_on = fail_on

    def get(self, identity: tuple[str, int, str]):
        if self._fail_on == "read":
            import psycopg

            raise psycopg.OperationalError("consuming input failed: connection abort")
        return super().get(identity)

    def save(self, record: Any) -> None:
        if self._fail_on == "write":
            import psycopg

            raise psycopg.OperationalError("consuming input failed: connection abort")
        super().save(record)


@pytest.mark.parametrize("fail_on", ["read", "write"])
def test_storage_failure_returns_503_and_logs_delivery_id(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fail_on: str
) -> None:
    """C2：落库读/写失败 → 503 storage_unavailable，日志含 X-GitHub-Delivery。"""
    store = _OperationalStore(fail_on=fail_on)
    _wire(monkeypatch, store, RecordingNotifier())
    client = app_client(app)

    with caplog.at_level("WARNING"):
        response = _post(
            client,
            _pr_payload("opened", 26, "bee00000face"),
            delivery_id="delivery-c2-123",
        )

    assert response.status_code == 503
    assert response.json() == {"error": "storage_unavailable"}
    assert "delivery-c2-123" in caplog.text


@pytest.mark.parametrize("event", ["issues", "check_suite", "pull_request_review"])
def test_non_pull_request_event_is_ignored_without_store_write(
    monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """C3：X-GitHub-Event 存在且非 pull_request → 200 ignored，store 不写入。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    _wire(monkeypatch, store, notifier)
    client = app_client(app)

    response = _post(
        client,
        _pr_payload("opened", 26, "bee00000face"),
        event=event,
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}
    assert store.list_open() == []
    assert notifier.opened == []


def test_pull_request_event_header_keeps_normal_behavior(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C3：显式 ``X-GitHub-Event: pull_request`` 与缺头完全同一条路径。"""
    store = MergeStore()
    _wire(monkeypatch, store, RecordingNotifier())
    client = app_client(app)

    response = _post(
        client,
        _pr_payload("opened", 26, "bee00000face"),
        event="pull_request",
    )

    assert response.status_code == 202
    assert len(store.list_open()) == 1


class _FakeDeliveryState:
    """进程内 claim：只为单测证明"已 claim → 不再发卡"。"""

    def __init__(self, claimed: set[str] | None = None) -> None:
        self.claimed = set(claimed or ())
        self.released: list[str] = []
        self.writes: list[str] = []

    async def claim(self, key: str, ttl_s: int) -> bool:
        if key in self.claimed:
            return False
        self.claimed.add(key)
        return True

    async def release(self, key: str) -> None:
        self.released.append(key)
        self.claimed.discard(key)

    async def write(self, key: str, payload: dict, *, ttl_s: int | None = None) -> None:
        self.writes.append(key)

    async def read(self, key: str) -> dict | None:
        return None


def test_opened_skips_card_when_claim_already_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D4：同 (repo, number, sha, kind) 已 claim → 记录落库但不重复发卡。"""
    from apps.code_review_pipeline import reconcile as governance
    from app.routes import github_delivery as route

    store = MergeStore()
    notifier = RecordingNotifier()
    state = _FakeDeliveryState(
        claimed={
            governance.card_claim_key("shing26/moa-gateway", 26, "bee00000face")
        }
    )
    _wire(monkeypatch, store, notifier)
    monkeypatch.setattr(settings, "governance_repos", ("shing26/moa-gateway",))
    monkeypatch.setattr(route, "_delivery_state", lambda: state)
    client = app_client(app)

    response = _post(client, _pr_payload("opened", 26, "bee00000face"))

    assert response.status_code == 202
    assert len(store.list_open()) == 1
    assert notifier.opened == []


def test_opened_sends_card_and_holds_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.routes import github_delivery as route

    store = MergeStore()
    notifier = RecordingNotifier()
    state = _FakeDeliveryState()
    _wire(monkeypatch, store, notifier)
    monkeypatch.setattr(settings, "governance_repos", ("shing26/moa-gateway",))
    monkeypatch.setattr(route, "_delivery_state", lambda: state)
    client = app_client(app)

    response = _post(client, _pr_payload("opened", 26, "bee00000face"))

    assert response.status_code == 202
    assert len(notifier.opened) == 1
    assert state.claimed
    assert state.released == []


def test_f3_synchronize_claims_entry_card_so_reconcile_keeps_quiet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F3：synchronize 刻意不发进入卡 → 对账不得把它标成"对账补发"。"""
    import asyncio

    from app.routes import github_delivery as route
    from apps.code_review_pipeline import reconcile as governance

    class _OpenGitHub:
        async def list_open_pulls(self, repo: Any) -> list[dict[str, Any]]:
            return [
                {
                    "number": 26,
                    "title": "T",
                    "html_url": "u",
                    "head": {"sha": "cafe1111dead"},
                }
            ]

    store = MergeStore()
    notifier = RecordingNotifier()
    state = _FakeDeliveryState()
    _wire(monkeypatch, store, notifier)
    monkeypatch.setattr(settings, "governance_repos", ("shing26/moa-gateway",))
    monkeypatch.setattr(route, "_delivery_state", lambda: state)
    client = app_client(app)

    response = _post(client, _pr_payload("synchronize", 26, "cafe1111dead"))

    assert response.status_code == 202
    assert notifier.opened == []
    key = governance.card_claim_key("shing26/moa-gateway", 26, "cafe1111dead")
    assert key in state.claimed

    result = asyncio.run(
        governance.reconcile_once(
            _OpenGitHub(),
            store,
            notifier,
            ("shing26/moa-gateway",),
            state=state,
        )
    )

    assert result.backfilled == 0
    assert notifier.opened == []
    assert state.claimed == {key}
