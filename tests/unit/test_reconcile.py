"""P0-A 对账（C4–C8）：补状态、补终态、新 head、幂等、失败不拖垮。"""

from __future__ import annotations

from typing import Any

import pytest

from apps.code_review_pipeline import reconcile as governance
from apps.code_review_pipeline.merge_state import MergeState, initial_transition
from apps.code_review_pipeline.merge_store import MergeRecord, MergeStore

REPO = "shing26/moa-gateway"


def _iso() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat()


def _pull(number: int, sha: str, *, title: str = "T", url: str = "") -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "html_url": url or f"https://github.com/{REPO}/pull/{number}",
        "head": {"sha": sha},
    }


class FakeGitHub:
    def __init__(
        self,
        *,
        pulls: dict[str, list[dict[str, Any]]] | None = None,
        prs: dict[tuple[str, int], dict[str, Any]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self._pulls = pulls or {}
        self._prs = prs or {}
        self._error = error
        self.calls: list[tuple[str, str, int]] = []

    async def list_open_pulls(self, repo) -> list[dict[str, Any]]:
        name = f"{repo.owner}/{repo.name}"
        self.calls.append(("pulls", name, 0))
        if self._error is not None:
            raise self._error
        return list(self._pulls.get(name, []))

    async def get_pr(self, repo, pr_number: int) -> dict[str, Any]:
        name = f"{repo.owner}/{repo.name}"
        self.calls.append(("pr", name, pr_number))
        if self._error is not None:
            raise self._error
        return dict(self._prs.get((name, pr_number), {}))


class RecordingNotifier:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.opened: list[dict[str, Any]] = []
        self.resolved: list[dict[str, Any]] = []

    async def send_pr_opened_card(
        self, record: MergeRecord, *, title: str, url: str, source: str = ""
    ) -> bool:
        self.opened.append(
            {
                "task_key": record.task_key,
                "title": title,
                "url": url,
                "source": source,
            }
        )
        return not self.fail

    async def send_resolved_card(
        self, record: MergeRecord, outcome: str, detail: str = ""
    ) -> bool:
        self.resolved.append(
            {
                "task_key": record.task_key,
                "outcome": outcome,
                "detail": detail,
            }
        )
        return True


class FakeDeliveryState:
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


def _watching(pr_number: int = 184, sha: str = "sha-old") -> MergeRecord:
    return MergeRecord(
        repo=REPO,
        pr_number=pr_number,
        head_sha=sha,
        transitions=tuple(initial_transition(_iso())),
    )


@pytest.mark.asyncio
async def test_c4_backfills_missing_open_pr_with_source_label() -> None:
    """C4：本地无记录 + GitHub open PR → watching 记录 +「对账补发」卡。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = FakeDeliveryState()
    github = FakeGitHub(pulls={REPO: [_pull(185, "sha-new", title="feat: x")]})

    result = await governance.reconcile_once(
        github, store, notifier, (REPO,), state=state
    )

    record = store.get((REPO, 185, "sha-new"))
    assert record is not None
    assert record.state == MergeState.WATCHING.value
    assert result.backfilled == 1
    assert notifier.opened == [
        {
            "task_key": f"{REPO}#185@sha-new",
            "title": "feat: x",
            "url": f"https://github.com/{REPO}/pull/185",
            "source": governance.RECONCILE_CARD_SOURCE,
        }
    ]
    assert "对账补发" in notifier.opened[0]["source"]
    assert governance.card_claim_key(REPO, 185, "sha-new") in state.claimed


@pytest.mark.asyncio
async def test_c5_merged_outside_channel_becomes_failed_with_terminal_card() -> None:
    """C5：本地 open 记录 + GitHub 已 merged → failed（原因含"通道外"）+ 终态卡。"""
    store = MergeStore()
    store.save(_watching(184, "sha-old"))
    notifier = RecordingNotifier()
    github = FakeGitHub(
        pulls={REPO: []},
        prs={(REPO, 184): {"merged": True, "state": "closed", "merge_commit_sha": "abc123"}},
    )

    result = await governance.reconcile_once(
        github, store, notifier, (REPO,), state=FakeDeliveryState()
    )

    record = store.get((REPO, 184, "sha-old"))
    assert record is not None
    assert record.state == MergeState.FAILED.value
    assert "通道外" in record.failure_reason
    assert result.terminated == 1
    assert notifier.resolved == [
        {
            "task_key": f"{REPO}#184@sha-old",
            "outcome": "external_merged",
            "detail": "abc123",
        }
    ]


@pytest.mark.asyncio
async def test_c5_closed_unmerged_becomes_failed_with_failed_card() -> None:
    """C5：本地 open 记录 + GitHub 已 closed 未合并 → failed + failed 卡。"""
    store = MergeStore()
    store.save(_watching(184, "sha-old"))
    notifier = RecordingNotifier()
    github = FakeGitHub(
        pulls={REPO: []},
        prs={(REPO, 184): {"merged": False, "state": "closed"}},
    )

    await governance.reconcile_once(
        github, store, notifier, (REPO,), state=FakeDeliveryState()
    )

    record = store.get((REPO, 184, "sha-old"))
    assert record is not None and record.state == MergeState.FAILED.value
    assert notifier.resolved[0]["outcome"] == "failed"
    assert "关闭" in notifier.resolved[0]["detail"]


@pytest.mark.asyncio
async def test_c6_new_head_supersedes_old_and_backfills_new() -> None:
    """C6：本地 sha ≠ GitHub head → 旧记录 superseded，新 sha 建 watching + 卡。"""
    store = MergeStore()
    store.save(_watching(184, "sha-old"))
    notifier = RecordingNotifier()
    github = FakeGitHub(pulls={REPO: [_pull(184, "sha-new")]})

    result = await governance.reconcile_once(
        github, store, notifier, (REPO,), state=FakeDeliveryState()
    )

    old = store.get((REPO, 184, "sha-old"))
    new = store.get((REPO, 184, "sha-new"))
    assert old is not None and old.state == MergeState.SUPERSEDED.value
    assert new is not None and new.state == MergeState.WATCHING.value
    assert result.superseded == 1 and result.backfilled == 1
    assert [item["outcome"] for item in notifier.resolved] == ["superseded"]
    assert [item["task_key"] for item in notifier.opened] == [f"{REPO}#184@sha-new"]


@pytest.mark.asyncio
async def test_c7_second_run_adds_nothing_and_sends_no_card() -> None:
    """C7：连跑两次，第二次不新增记录、不发卡（claim 生效）。"""
    store = MergeStore()
    notifier = RecordingNotifier()
    state = FakeDeliveryState()
    github = FakeGitHub(pulls={REPO: [_pull(185, "sha-new")]})

    first = await governance.reconcile_once(
        github, store, notifier, (REPO,), state=state
    )
    second = await governance.reconcile_once(
        github, store, notifier, (REPO,), state=state
    )

    assert first.backfilled == 1
    assert second.backfilled == 0
    assert len(store.list_open()) == 1
    assert len(notifier.opened) == 1


@pytest.mark.asyncio
async def test_c7_card_failure_releases_claim_and_next_run_retries() -> None:
    """C7：发卡失败 → claim 被删除；下一轮重新 claim 并发卡。"""
    store = MergeStore()
    notifier = RecordingNotifier(fail=True)
    state = FakeDeliveryState()
    github = FakeGitHub(pulls={REPO: [_pull(185, "sha-new")]})
    key = governance.card_claim_key(REPO, 185, "sha-new")

    await governance.reconcile_once(github, store, notifier, (REPO,), state=state)

    assert key in state.released
    assert key not in state.claimed

    notifier.fail = False
    await governance.reconcile_once(github, store, notifier, (REPO,), state=state)

    assert len(notifier.opened) == 2
    assert key in state.claimed


@pytest.mark.asyncio
async def test_delivery_owned_records_are_not_recarded() -> None:
    """交付管线自己登记（带 bundle_hash）的记录不补"进入通道"卡。"""
    store = MergeStore()
    store.save(
        MergeRecord(
            repo=REPO,
            pr_number=184,
            head_sha="sha-owned",
            bundle_hash="bundle-1",
            transitions=tuple(initial_transition(_iso())),
        )
    )
    notifier = RecordingNotifier()
    github = FakeGitHub(pulls={REPO: [_pull(184, "sha-owned")]})

    await governance.reconcile_once(
        github, store, notifier, (REPO,), state=FakeDeliveryState()
    )

    assert notifier.opened == []
    assert len(store.list_open()) == 1


@pytest.mark.asyncio
async def test_c8_github_error_propagates_for_worker_to_record_failure() -> None:
    """C8：GitHub 抛异常原样上抛（由 worker 记 ok=false），本地记录不动。"""
    store = MergeStore()
    store.save(_watching(184, "sha-old"))
    github = FakeGitHub(error=RuntimeError("github down"))

    with pytest.raises(RuntimeError, match="github down"):
        await governance.reconcile_once(
            github, store, RecordingNotifier(), (REPO,), state=FakeDeliveryState()
        )

    assert store.get((REPO, 184, "sha-old")).state == MergeState.WATCHING.value


@pytest.mark.asyncio
async def test_c10_dry_run_writes_nothing() -> None:
    """C10：dry-run 只列清单——不写 store、不发卡、不写 claim。"""
    store = MergeStore()
    existing = _watching(184, "sha-old")
    store.save(existing)
    notifier = RecordingNotifier()
    state = FakeDeliveryState()
    github = FakeGitHub(
        pulls={REPO: [_pull(185, "sha-new")]},
        prs={(REPO, 184): {"merged": True, "state": "closed"}},
    )

    result = await governance.reconcile_once(
        github, store, notifier, (REPO,), dry_run=True, state=state
    )

    assert result.backfilled == 1
    assert result.terminated == 1
    assert {action.kind for action in result.actions} == {"backfill", "terminate"}
    assert store.list_open() == [existing]
    assert store.get((REPO, 184, "sha-old")).state == MergeState.WATCHING.value
    assert store.get((REPO, 185, "sha-new")) is None
    assert notifier.opened == [] and notifier.resolved == []
    assert state.claimed == set() and state.writes == []


@pytest.mark.asyncio
async def test_empty_repo_list_short_circuits_without_github_calls() -> None:
    github = FakeGitHub()

    result = await governance.reconcile_once(
        github, MergeStore(), RecordingNotifier(), ()
    )

    assert result.repos == ()
    assert github.calls == []


class _FakeRedisClient:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def delete(self, key: str) -> None:
        self.data.pop(key, None)


class _FakeStore:
    def __init__(self, client: _FakeRedisClient) -> None:
        self._client = client

    async def connect(self):
        return self._client

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_delivery_state_claim_is_set_nx_and_release_reopens() -> None:
    client = _FakeRedisClient()
    state = governance.DeliveryState(
        store_factory=lambda: _FakeStore(client)
    )

    assert await state.claim("k", 10) is True
    assert await state.claim("k", 10) is False
    await state.release("k")
    assert await state.claim("k", 10) is True


@pytest.mark.asyncio
async def test_delivery_state_roundtrips_json() -> None:
    client = _FakeRedisClient()
    state = governance.DeliveryState(store_factory=lambda: _FakeStore(client))

    await state.write("moa:test", {"at": "2026-11-30T00:00:00+00:00", "ok": True})

    assert await state.read("moa:test") == {
        "at": "2026-11-30T00:00:00+00:00",
        "ok": True,
    }


@pytest.mark.asyncio
async def test_delivery_state_claim_fails_open_when_store_unavailable() -> None:
    def boom():
        raise ConnectionError("redis down")

    state = governance.DeliveryState(store_factory=boom)

    assert await state.claim("k", 10) is True
