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
from apps.code_review_pipeline import reconcile as governance
from apps.code_review_pipeline.merge_store import MergeStore
from apps.code_review_pipeline.routing.github_signature import sign_payload
from tests.support import app_client

_SECRET = "test-delivery-webhook-secret"


class RecordingNotifier:
    """替换 MergeNotifier：只记录调用，不发真飞书。"""

    def __init__(self) -> None:
        self.opened: list[dict[str, Any]] = []
        self.resolved: list[dict[str, Any]] = []
        self.issue_events: list[dict[str, Any]] = []
        self.fail_issue = False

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

    async def send_issue_event_card(
        self,
        *,
        repo: str,
        number: int,
        action: str,
        title: str = "",
        url: str = "",
        actor: str = "",
        content: str = "",
        at: str = "",
        is_comment: bool = False,
    ) -> bool:
        self.issue_events.append(
            {
                "repo": repo,
                "number": number,
                "action": action,
                "title": title,
                "url": url,
                "actor": actor,
                "content": content,
                "at": at,
                "is_comment": is_comment,
            }
        )
        return not self.fail_issue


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


@pytest.mark.parametrize(
    ("event", "action"),
    [
        # P0-B 起 ``issues/opened`` 是 handled 事件；``issues`` 改用被忽略的
        # ``labeled`` 继续验证同一 C3 护栏，其余两类事件保持原 action。
        ("issues", "labeled"),
        ("check_suite", "opened"),
        ("pull_request_review", "opened"),
    ],
)
def test_non_pull_request_event_is_ignored_without_store_write(
    monkeypatch: pytest.MonkeyPatch, event: str, action: str
) -> None:
    """C3：未分流事件 → 200 ignored，store 不写入（P0-B 后 issues 仅忽略其未处理 action）。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    _wire(monkeypatch, store, notifier)
    client = app_client(app)

    response = _post(
        client,
        _pr_payload(action, 26, "bee00000face"),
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


# ── P0-B：issues / issue_comment 事件分流与 issue 卡片（B1/B2/B5/B6/B7/B8）──

_ISSUE = {
    "id": 9001,
    "title": "feat: issue event card",
    "html_url": "https://github.com/shing26/moa-gateway/issues/42",
    "body": "请处理这个问题",
    "created_at": "2026-11-30T01:02:03+00:00",
    "updated_at": "2026-11-30T04:05:06+00:00",
}
_SENDER = {"login": "shing26", "type": "User"}
_COMMENT = {
    "id": 7001,
    "html_url": "https://github.com/shing26/moa-gateway/issues/42#issuecomment-7001",
    "body": "我来跟进",
    "created_at": "2026-11-30T02:03:04+00:00",
    "updated_at": "2026-11-30T02:03:04+00:00",
    "user": {"login": "shing26", "type": "User"},
}


class _RecordingDeliveryState:
    """记录 claim / write 的投递状态替身（B2/B5/B8）。"""

    def __init__(self) -> None:
        self.claimed: set[str] = set()
        self.released: list[str] = []
        self.writes: list[tuple[str, dict[str, Any]]] = []

    async def claim(self, key: str, ttl_s: int) -> bool:
        if key in self.claimed:
            return False
        self.claimed.add(key)
        return True

    async def release(self, key: str) -> None:
        self.released.append(key)
        self.claimed.discard(key)

    async def write(
        self, key: str, payload: dict[str, Any], *, ttl_s: int | None = None
    ) -> None:
        self.writes.append((key, payload))

    async def read(self, key: str) -> dict[str, Any] | None:
        for written_key, payload in reversed(self.writes):
            if written_key == key:
                return payload
        return None


def _wire_delivery_state(monkeypatch: pytest.MonkeyPatch, state: Any) -> None:
    from app.routes import github_delivery as route

    monkeypatch.setattr(settings, "governance_repos", ("shing26/moa-gateway",))
    monkeypatch.setattr(route, "_delivery_state", lambda: state)


def _issue_payload(
    action: str,
    number: int = 42,
    *,
    issue: dict[str, Any] | None = None,
    sender: dict[str, Any] | None = None,
    repo: str = "shing26/moa-gateway",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": action,
        "number": number,
        "repository": {"full_name": repo},
    }
    if issue is not None:
        payload["issue"] = issue
    if sender is not None:
        payload["sender"] = sender
    return payload


def _comment_payload(
    *,
    number: int = 42,
    comment: dict[str, Any] | None = None,
    sender: dict[str, Any] | None = None,
    issue: dict[str, Any] | None = None,
    repo: str = "shing26/moa-gateway",
    action: str = "created",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": action,
        "number": number,
        "repository": {"full_name": repo},
    }
    if comment is not None:
        payload["comment"] = comment
    if sender is not None:
        payload["sender"] = sender
    if issue is not None:
        payload["issue"] = issue
    return payload


@pytest.mark.parametrize("action", ["opened", "reopened", "closed"])
def test_b1_issues_handled_actions_queue_card(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """B1：issues 的 opened/reopened/closed → 202 card queued + 一张 issue 卡。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)

    response = _post(
        client,
        _issue_payload(action, issue=_ISSUE, sender=_SENDER),
        event="issues",
        delivery_id=f"delivery-issue-{action}",
    )

    assert response.status_code == 202
    assert response.json() == {"card": "queued"}
    assert len(notifier.issue_events) == 1
    event = notifier.issue_events[0]
    assert event["repo"] == "shing26/moa-gateway"
    assert event["number"] == 42
    assert event["action"] == action
    assert event["title"] == _ISSUE["title"]
    assert event["url"] == _ISSUE["html_url"]
    assert event["actor"] == "shing26"
    assert event["content"] == _ISSUE["body"]
    assert event["at"] == _ISSUE["created_at"]
    assert event["is_comment"] is False
    # 状态机隔离：issue 事件不产生 MergeRecord
    assert store.list_open() == []
    assert notifier.opened == []
    assert notifier.resolved == []


@pytest.mark.parametrize("action", ["edited", "labeled", "assigned", "transferred"])
def test_b1_issues_unhandled_actions_are_ignored(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """B1：issues 的其他 action → 200 ignored，不 claim、不发卡。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)

    response = _post(
        client,
        _issue_payload(action, issue=_ISSUE, sender=_SENDER),
        event="issues",
        delivery_id="delivery-issue-ignored",
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}
    assert notifier.issue_events == []
    assert state.claimed == set()


def test_b1_issue_comment_created_queues_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1：issue_comment.created → 202 card queued，卡片首行用「评论」。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)

    response = _post(
        client,
        _comment_payload(comment=_COMMENT, sender=_SENDER, issue=_ISSUE),
        event="issue_comment",
        delivery_id="delivery-comment-1",
    )

    assert response.status_code == 202
    assert response.json() == {"card": "queued"}
    assert len(notifier.issue_events) == 1
    event = notifier.issue_events[0]
    assert event["action"] == "commented"
    assert event["is_comment"] is True
    assert event["title"] == _ISSUE["title"]
    assert event["url"] == _COMMENT["html_url"]
    assert event["actor"] == "shing26"
    assert event["content"] == _COMMENT["body"]
    assert event["at"] == _COMMENT["created_at"]
    assert store.list_open() == []


@pytest.mark.parametrize("action", ["edited", "deleted"])
def test_b1_issue_comment_unhandled_actions_are_ignored(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """B1：issue_comment 的非 created → 200 ignored，不 claim、不发卡。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)

    response = _post(
        client,
        _comment_payload(
            comment=_COMMENT, sender=_SENDER, issue=_ISSUE, action=action
        ),
        event="issue_comment",
        delivery_id="delivery-comment-ignored",
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}
    assert notifier.issue_events == []
    assert state.claimed == set()


@pytest.mark.parametrize("event", ["check_suite", "workflow_run", "totally_unknown"])
def test_b1_other_events_stay_ignored(
    monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """B1：check_suite / 未知事件仍 200 ignored。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)

    response = _post(
        client,
        _issue_payload("opened", issue=_ISSUE, sender=_SENDER),
        event=event,
        delivery_id="delivery-other",
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}
    assert notifier.issue_events == []


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("issues", {"action": "opened", "number": 42}),
        ("issues", {"action": "opened", "repository": {"full_name": "r/x"}}),
        (
            "issues",
            {"action": "opened", "number": "abc", "repository": {"full_name": "r/x"}},
        ),
        ("issue_comment", {"action": "created", "number": 42}),
        ("issue_comment", {"action": "created", "repository": {"full_name": "r/x"}}),
    ],
)
def test_b2_handled_events_missing_identity_return_400(
    monkeypatch: pytest.MonkeyPatch, event: str, payload: dict[str, Any]
) -> None:
    """B2：handled 事件缺 repo/number（含不可转整数）→ 400 + last_error，无卡无 claim。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)

    response = _post(client, payload, event=event, delivery_id="delivery-b2")

    assert response.status_code == 400
    assert response.json() == {
        "error": "invalid_payload",
        "message": "repo/number required",
    }
    assert notifier.issue_events == []
    assert state.claimed == set()
    error_writes = [
        p for k, p in state.writes if k == governance.DELIVERY_LAST_ERROR_KEY
    ]
    assert error_writes
    assert error_writes[-1]["status"] == 400


@pytest.mark.parametrize("event", ["check_suite", "workflow_run", "unknown_event"])
def test_b2_event_type_alone_never_returns_400(
    monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """B2：仅事件类型不同绝不产生 400——空载荷也是 200 ignored。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)

    response = _post(client, {}, event=event, delivery_id="delivery-b2-type")

    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}


def test_b2_issues_ignored_action_without_identity_never_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B2：issues 的未处理 action 在缺身份字段时仍 200 ignored（先判 action）。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)

    response = _post(
        client, {"action": "labeled"}, event="issues", delivery_id="delivery-b2-ign"
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}


def test_b5_same_delivery_sends_one_card(monkeypatch: pytest.MonkeyPatch) -> None:
    """B5：同一 X-GitHub-Delivery 投递两次 → 恰好 1 张卡，第二次 200 idempotent。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)
    payload = _issue_payload("opened", issue=_ISSUE, sender=_SENDER)

    first = _post(client, payload, event="issues", delivery_id="delivery-dup")
    second = _post(client, payload, event="issues", delivery_id="delivery-dup")

    assert first.status_code == 202
    assert second.status_code == 200
    assert second.json() == {"status": "idempotent"}
    assert len(notifier.issue_events) == 1


def test_b5_different_delivery_sends_two_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B5：不同 delivery id → 2 张卡。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)
    payload = _issue_payload("opened", issue=_ISSUE, sender=_SENDER)

    first = _post(client, payload, event="issues", delivery_id="delivery-a")
    second = _post(client, payload, event="issues", delivery_id="delivery-b")

    assert first.status_code == 202
    assert second.status_code == 202
    assert len(notifier.issue_events) == 2


def test_b5_send_failure_releases_claim_for_redelivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B5：发卡失败 → release；同 delivery 重投可补发。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    notifier.fail_issue = True
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)
    payload = _issue_payload("opened", issue=_ISSUE, sender=_SENDER)

    first = _post(client, payload, event="issues", delivery_id="delivery-retry")

    assert first.status_code == 202
    assert len(notifier.issue_events) == 1  # 一次失败尝试
    assert state.claimed == set()  # claim 已释放
    assert state.released

    notifier.fail_issue = False
    second = _post(client, payload, event="issues", delivery_id="delivery-retry")

    assert second.status_code == 202
    assert len(notifier.issue_events) == 2  # 第二次补发成功
    assert state.claimed  # 成功后保留 claim


def test_b5_redis_failure_fails_open_but_memory_gate_blocks_repeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B5：Redis 异常时 fail-open 仍发卡；同进程重复被 F7 内存闸挡住。"""
    from app.routes import github_delivery as route

    governance._reset_memory_claims()

    def boom():
        raise ConnectionError("redis down")

    state = governance.DeliveryState(store_factory=boom)
    store = MergeStore()
    notifier = RecordingNotifier()
    _wire(monkeypatch, store, notifier)
    monkeypatch.setattr(settings, "governance_repos", ("shing26/moa-gateway",))
    monkeypatch.setattr(route, "_delivery_state", lambda: state)
    client = app_client(app)
    payload = _issue_payload("opened", issue=_ISSUE, sender=_SENDER)

    try:
        first = _post(client, payload, event="issues", delivery_id="delivery-redis")
        second = _post(client, payload, event="issues", delivery_id="delivery-redis")
    finally:
        governance._reset_memory_claims()

    assert first.status_code == 202
    assert second.status_code == 200
    assert second.json() == {"status": "idempotent"}
    assert len(notifier.issue_events) == 1


@pytest.mark.parametrize(
    ("sender", "user", "sender_login"),
    [
        # 条件一：sender.type == "Bot"
        ({"login": "moa-bot", "type": "Bot"}, {"login": "alice", "type": "User"}, None),
        # 条件二：comment.user.type == "Bot"
        ({"login": "alice", "type": "User"}, {"login": "moa-bot", "type": "Bot"}, None),
        # 条件三：sender.login == comment.user.login 且是 GitHub App bot（[bot]）
        (
            {"login": "moa-gateway[bot]", "type": "User"},
            {"login": "moa-gateway[bot]", "type": "User"},
            "moa-gateway[bot]",
        ),
    ],
)
def test_b6_bot_comments_are_ignored_without_claim(
    monkeypatch: pytest.MonkeyPatch,
    sender: dict[str, Any],
    user: dict[str, Any],
    sender_login: str | None,
) -> None:
    """B6：三种 bot 判定 → 200 ignored，不 claim、不发卡。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)
    comment = dict(_COMMENT)
    comment["user"] = user
    sender_obj = dict(sender)
    if sender_login is not None:
        sender_obj["login"] = sender_login

    response = _post(
        client,
        _comment_payload(comment=comment, sender=sender_obj, issue=_ISSUE),
        event="issue_comment",
        delivery_id="delivery-bot",
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}
    assert notifier.issue_events == []
    assert state.claimed == set()


def test_b9_issue_comment_on_pull_request_is_ignored_without_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 对话区的评论（``issue.pull_request`` 非空）→ 200 ignored，不 claim、不发卡。

    ``issue_comment`` 同时覆盖 issue 与 PR；扩订阅后 PR 评论不该再出现在
    「Issue 动态」卡里。判据是 GitHub 在 PR 评论事件里给 ``issue`` 挂的
    ``pull_request`` 字段。
    """
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)

    pr_issue = dict(_ISSUE)
    pr_issue["pull_request"] = {
        "url": "https://api.github.com/repos/shing26/moa-gateway/pulls/42"
    }

    response = _post(
        client,
        _comment_payload(comment=_COMMENT, sender=_SENDER, issue=pr_issue),
        event="issue_comment",
        delivery_id="delivery-pr-comment",
    )

    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}
    assert notifier.issue_events == []
    assert state.claimed == set()


def test_b9_issue_comment_without_issue_object_still_queues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``issue`` 缺失/非 dict 不得抛异常：按原路径 202 发卡。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)

    response = _post(
        client,
        _comment_payload(comment=_COMMENT, sender=_SENDER),  # 无 issue
        event="issue_comment",
        delivery_id="delivery-no-issue",
    )

    assert response.status_code == 202
    assert response.json() == {"card": "queued"}
    assert len(notifier.issue_events) == 1


class _MergeStoreForbidden:
    """任何属性访问即视为 issue 路径误触 merge_store。"""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"issue path touched merge_store.{name}")


class _MergeActionForbidden:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"issue path touched MergeAction.{name}")


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("issues", _issue_payload("opened", issue=_ISSUE, sender=_SENDER)),
        (
            "issue_comment",
            _comment_payload(comment=_COMMENT, sender=_SENDER, issue=_ISSUE),
        ),
    ],
)
def test_b7_issue_path_does_not_touch_merge_state(
    monkeypatch: pytest.MonkeyPatch, event: str, payload: dict[str, Any]
) -> None:
    """B7：issue 事件路径零调用 merge_store / MergeAction / transition。"""
    from app.routes import github_delivery as route

    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, MergeStore(), notifier)
    _wire_delivery_state(monkeypatch, state)
    monkeypatch.setattr(route, "merge_store", _MergeStoreForbidden())
    monkeypatch.setattr(route, "MergeAction", _MergeActionForbidden())
    client = app_client(app)

    response = _post(client, payload, event=event, delivery_id="delivery-b7")

    assert response.status_code == 202
    assert response.json() == {"card": "queued"}


@pytest.mark.parametrize(
    ("event", "payload", "delivery_id"),
    [
        (
            "issues",
            _issue_payload("opened", issue=_ISSUE, sender=_SENDER),
            "delivery-b8-handled",
        ),
        (
            "issues",
            _issue_payload("labeled", issue=_ISSUE, sender=_SENDER),
            "delivery-b8-ignored",
        ),
        (
            "check_suite",
            {
                "action": "completed",
                "number": 7,
                "repository": {"full_name": "shing26/moa-gateway"},
            },
            "delivery-b8-check",
        ),
    ],
)
def test_b8_observation_written_for_ignored_and_handled(
    monkeypatch: pytest.MonkeyPatch,
    event: str,
    payload: dict[str, Any],
    delivery_id: str,
) -> None:
    """B8：ignored 与 handled 都写 DELIVERY_LAST_RECEIVED_KEY，字段与 §5 一致。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)

    _post(client, payload, event=event, delivery_id=delivery_id)

    received = [
        p for k, p in state.writes if k == governance.DELIVERY_LAST_RECEIVED_KEY
    ]
    assert received
    last = received[-1]
    assert last["event"] == event
    assert last["action"] == payload.get("action", "")
    assert last["repo"] == "shing26/moa-gateway"
    assert last["number"] == payload.get("number", 0)
    assert last["delivery_id"] == delivery_id


# ── 真实载荷形状（2026-12-01）：issues / issue_comment 无顶层 ``number`` ──
#
# GitHub 的 ``issues`` 与 ``issue_comment`` 事件把编号放在 ``issue.number``，
# 顶层只有 action / issue / comment / repository / sender。旧单测用的是合成
# 载荷 ``{"action": ..., "number": 42}``，所以真实投递 100% 400 而用例全绿。
# 下面这些用例的载荷形状照抄真实事件，**不带**顶层 ``number``。


def _real_issue_payload(
    action: str,
    number: int = 42,
    *,
    issue_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    issue: dict[str, Any] = dict(_ISSUE)
    issue["number"] = number
    if issue_extra is not None:
        issue.update(issue_extra)
    return {
        "action": action,
        "issue": issue,
        "repository": {"full_name": "shing26/moa-gateway"},
        "sender": dict(_SENDER),
    }


def _real_comment_payload(
    number: int = 42,
    *,
    issue_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    issue: dict[str, Any] = dict(_ISSUE)
    issue["number"] = number
    if issue_extra is not None:
        issue.update(issue_extra)
    return {
        "action": "created",
        "issue": issue,
        "comment": dict(_COMMENT),
        "repository": {"full_name": "shing26/moa-gateway"},
        "sender": dict(_SENDER),
    }


def test_a1_real_issues_opened_queues_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A1：真实形状 issues/opened（无顶层 number）→ 202 card queued，编号取自 issue.number。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)

    payload = _real_issue_payload("opened")
    assert "number" not in payload

    response = _post(
        client, payload, event="issues", delivery_id="delivery-real-opened"
    )

    assert response.status_code == 202
    assert response.json() == {"card": "queued"}
    assert len(notifier.issue_events) == 1
    assert notifier.issue_events[0]["number"] == 42


def test_a2_real_issues_closed_queues_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2：真实形状 issues/closed（无顶层 number）→ 202。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)

    response = _post(
        client,
        _real_issue_payload("closed"),
        event="issues",
        delivery_id="delivery-real-closed",
    )

    assert response.status_code == 202
    assert response.json() == {"card": "queued"}
    assert notifier.issue_events[0]["number"] == 42


def test_a3_real_issue_comment_created_queues_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A3：真实形状 issue_comment.created（issue 上，无顶层 number）→ 202。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)

    payload = _real_comment_payload()
    assert "number" not in payload

    response = _post(
        client, payload, event="issue_comment", delivery_id="delivery-real-comment"
    )

    assert response.status_code == 202
    assert response.json() == {"card": "queued"}
    assert len(notifier.issue_events) == 1
    assert notifier.issue_events[0]["number"] == 42
    assert notifier.issue_events[0]["is_comment"] is True


def test_a4_real_issue_comment_on_pull_request_is_ignored(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A4：真实形状的 PR 评论（issue.pull_request 非空、无顶层 number）→ 200 ignored。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)

    payload = _real_comment_payload(
        issue_extra={
            "pull_request": {
                "url": "https://api.github.com/repos/shing26/moa-gateway/pulls/42"
            }
        }
    )
    assert "number" not in payload

    with caplog.at_level("INFO"):
        response = _post(
            client,
            payload,
            event="issue_comment",
            delivery_id="delivery-real-pr-comment",
        )

    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}
    assert notifier.issue_events == []
    assert state.claimed == set()
    assert "skip issue_comment on pull request" in caplog.text


@pytest.mark.parametrize(
    "issue_extra",
    [{}, {"number": "abc"}],
    ids=["missing-issue-number", "non-numeric-issue-number"],
)
def test_a5_real_shape_malformed_number_still_400(
    monkeypatch: pytest.MonkeyPatch, issue_extra: dict[str, Any]
) -> None:
    """A5：无顶层 number 且 issue.number 缺失/畸形 → 仍 400，与改前一致。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)

    payload = {
        "action": "opened",
        "issue": dict(_ISSUE, **issue_extra),
        "repository": {"full_name": "shing26/moa-gateway"},
        "sender": dict(_SENDER),
    }
    assert "number" not in payload

    response = _post(
        client, payload, event="issues", delivery_id="delivery-real-malformed"
    )

    assert response.status_code == 400
    assert response.json() == {
        "error": "invalid_payload",
        "message": "repo/number required",
    }
    assert notifier.issue_events == []
    assert state.claimed == set()


def test_a6_record_received_uses_issue_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A6：真实形状下 DELIVERY_LAST_RECEIVED_KEY 记录 issue.number，不再是 0。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = _RecordingDeliveryState()
    _wire(monkeypatch, store, notifier)
    _wire_delivery_state(monkeypatch, state)
    client = app_client(app)

    payload = _real_issue_payload("opened", number=77)
    assert "number" not in payload

    response = _post(
        client, payload, event="issues", delivery_id="delivery-real-received"
    )

    assert response.status_code == 202
    received = [
        p for k, p in state.writes if k == governance.DELIVERY_LAST_RECEIVED_KEY
    ]
    assert received
    assert received[-1]["number"] == 77
    assert received[-1]["event"] == "issues"
