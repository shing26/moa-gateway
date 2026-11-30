"""P0-A 对账（C4–C8）：补状态、补终态、新 head、幂等、失败不拖垮。"""

from __future__ import annotations

from typing import Any

import pytest

from apps.code_review_pipeline import reconcile as governance
from apps.code_review_pipeline.merge_state import (
    InvalidMergeTransition,
    MergeAction,
    MergeState,
    initial_transition,
)
from apps.code_review_pipeline.merge_store import MergeRecord, MergeStore

REPO = "shing26/moa-gateway"


@pytest.fixture(autouse=True)
def _clear_governance_memory_claims():
    """F7：进程内 claim 备忘是模块级的，用例间必须清空避免串味。"""
    governance._reset_memory_claims()
    yield
    governance._reset_memory_claims()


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
        pr_errors: dict[tuple[str, int], Exception] | None = None,
    ) -> None:
        self._pulls = pulls or {}
        self._prs = prs or {}
        self._error = error
        self._pr_errors = pr_errors or {}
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
        error = self._pr_errors.get((name, pr_number), self._error)
        if error is not None:
            raise error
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


def _merging(pr_number: int = 184, sha: str = "sha-old") -> MergeRecord:
    """真的走状态机到 ``merging``，而不是直接写一个 state 字符串。"""
    record = _watching(pr_number, sha)
    store = MergeStore()
    store.save(record)
    store.transition(record.identity, MergeAction.CI_GREEN, at=_iso())
    store.transition(record.identity, MergeAction.APPROVE, at=_iso())
    merged = store.get(record.identity)
    assert merged is not None and merged.state == MergeState.MERGING.value
    return merged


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


# ── 修复轮 1：F1/F2/F4 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_f1_merging_record_is_skipped_and_round_continues() -> None:
    """F1：merging 记录不做任何 transition；后续仓库照常处理。"""
    store = MergeStore()
    merging = _merging(184, "sha-old")
    store.save(merging)
    other = "other/repo"
    notifier = RecordingNotifier()
    github = FakeGitHub(
        pulls={
            REPO: [_pull(184, "sha-new")],
            other: [_pull(7, "sha-7", title="other")],
        }
    )

    result = await governance.reconcile_once(
        github, store, notifier, (REPO, other), state=FakeDeliveryState()
    )

    assert store.get(merging.identity).state == MergeState.MERGING.value
    assert result.superseded == 0
    assert notifier.resolved == []
    assert [action.kind for action in result.actions].count("supersede") == 0
    new = store.get((REPO, 184, "sha-new"))
    assert new is not None and new.state == MergeState.WATCHING.value
    assert store.get((other, 7, "sha-7")) is not None
    assert result.backfilled == 2
    assert ("pulls", other, 0) in github.calls


@pytest.mark.asyncio
async def test_f1_merging_record_is_not_terminated_when_pr_leaves_open_list() -> None:
    """F1：merging 的终态结论交 poller；对账不得用 FAIL/COMPLETE 替它裁决。"""
    store = MergeStore()
    merging = _merging(184, "sha-old")
    store.save(merging)
    notifier = RecordingNotifier()
    github = FakeGitHub(
        pulls={REPO: []},
        prs={
            (REPO, 184): {
                "merged": True,
                "state": "closed",
                "merge_commit_sha": "abc123",
            }
        },
    )

    result = await governance.reconcile_once(
        github, store, notifier, (REPO,), state=FakeDeliveryState()
    )

    assert store.get(merging.identity).state == MergeState.MERGING.value
    assert result.terminated == 0
    assert result.actions == ()
    assert notifier.resolved == []
    assert ("pr", REPO, 184) not in github.calls


@pytest.mark.asyncio
async def test_f1_get_pr_failure_skips_record_and_round_continues() -> None:
    """F1：单条 get_pr 失败只跳过该记录，后续记录照常终结。"""
    store = MergeStore()
    store.save(_watching(184, "sha-a"))
    store.save(_watching(185, "sha-b"))
    notifier = RecordingNotifier()
    github = FakeGitHub(
        pulls={REPO: []},
        prs={(REPO, 185): {"merged": True, "state": "closed", "merge_commit_sha": "x"}},
        pr_errors={(REPO, 184): RuntimeError("404")},
    )

    result = await governance.reconcile_once(
        github, store, notifier, (REPO,), state=FakeDeliveryState()
    )

    assert store.get((REPO, 184, "sha-a")).state == MergeState.WATCHING.value
    assert store.get((REPO, 185, "sha-b")).state == MergeState.FAILED.value
    assert result.terminated == 1
    assert [item["task_key"] for item in notifier.resolved] == [f"{REPO}#185@sha-b"]


class _RacingStore(MergeStore):
    """指定记录上的指定动作被别的写入者抢先（``InvalidMergeTransition``）。"""

    def __init__(
        self,
        race_identity: tuple[str, int, str],
        *,
        race_action: MergeAction = MergeAction.SUPERSEDE,
    ) -> None:
        super().__init__()
        self._race_identity = race_identity
        self._race_action = race_action

    def transition(
        self, identity: tuple[str, int, str], action: MergeAction, *, at: str, **updates: Any
    ) -> MergeRecord:  # type: ignore[override]
        if identity == self._race_identity and action is self._race_action:
            raise InvalidMergeTransition(MergeState.WATCHING, action)
        return super().transition(identity, action, at=at, **updates)


@pytest.mark.asyncio
async def test_f1_invalid_transition_on_one_record_does_not_abort_round() -> None:
    """F1：can() 过期导致的 InvalidMergeTransition 只跳过该记录。"""
    store = _RacingStore((REPO, 184, "sha-old"))
    store.save(_watching(184, "sha-old"))
    other = "other/repo"
    other_record = MergeRecord(
        repo=other,
        pr_number=7,
        head_sha="sha-7",
        transitions=tuple(initial_transition(_iso())),
    )
    store.save(other_record)
    notifier = RecordingNotifier()
    github = FakeGitHub(
        pulls={
            REPO: [_pull(184, "sha-new")],
            other: [_pull(7, "sha-7b")],
        }
    )

    result = await governance.reconcile_once(
        github, store, notifier, (REPO, other), state=FakeDeliveryState()
    )

    assert store.get((REPO, 184, "sha-old")).state == MergeState.WATCHING.value
    assert store.get((other, 7, "sha-7")).state == MergeState.SUPERSEDED.value
    assert store.get((other, 7, "sha-7b")) is not None
    # 加强（修复轮 2）：竞态那条不计账，另一条成功作废照常计入。
    assert result.superseded == 1
    assert [
        (action.repo, action.pr_number, action.head_sha)
        for action in result.actions
        if action.kind == "supersede"
    ] == [(other, 7, "sha-7")]


@pytest.mark.asyncio
async def test_f5_supersede_race_does_not_report_untouched_record() -> None:
    """修复轮 2：supersede 撞竞态时，不得报告"作废了 N 条"。"""
    store = _RacingStore((REPO, 184, "sha-old"))
    store.save(_watching(184, "sha-old"))
    notifier = RecordingNotifier()
    github = FakeGitHub(pulls={REPO: [_pull(184, "sha-new")]})

    result = await governance.reconcile_once(
        github, store, notifier, (REPO,), state=FakeDeliveryState()
    )

    assert store.get((REPO, 184, "sha-old")).state == MergeState.WATCHING.value
    assert result.superseded == 0
    assert [action.kind for action in result.actions].count("supersede") == 0
    assert result.backfilled == 1
    assert notifier.resolved == []


@pytest.mark.asyncio
async def test_f5_terminate_race_does_not_report_untouched_record() -> None:
    """修复轮 2：terminate 竞态不计账，同一轮其它记录照常终结。"""
    store = _RacingStore((REPO, 184, "sha-a"), race_action=MergeAction.FAIL)
    store.save(_watching(184, "sha-a"))
    store.save(_watching(185, "sha-b"))
    notifier = RecordingNotifier()
    github = FakeGitHub(
        pulls={REPO: []},
        prs={
            (REPO, 184): {"merged": True, "state": "closed", "merge_commit_sha": "x"},
            (REPO, 185): {"merged": True, "state": "closed", "merge_commit_sha": "y"},
        },
    )

    result = await governance.reconcile_once(
        github, store, notifier, (REPO,), state=FakeDeliveryState()
    )

    assert store.get((REPO, 184, "sha-a")).state == MergeState.WATCHING.value
    assert store.get((REPO, 185, "sha-b")).state == MergeState.FAILED.value
    assert result.terminated == 1
    assert [
        action.head_sha for action in result.actions if action.kind == "terminate"
    ] == ["sha-b"]
    assert [item["task_key"] for item in notifier.resolved] == [f"{REPO}#185@sha-b"]


@pytest.mark.asyncio
async def test_f2_dry_run_counts_match_actions() -> None:
    """F2/F5：dry-run 的三个计数与 ``actions`` 逐项相等，真实执行同值。"""

    async def _run(dry_run: bool) -> Any:
        store = MergeStore()
        store.save(_watching(184, "sha-old"))
        notifier = RecordingNotifier()
        github = FakeGitHub(
            pulls={REPO: [_pull(184, "sha-new"), _pull(185, "sha-185")]}
        )
        result = await governance.reconcile_once(
            github,
            store,
            notifier,
            (REPO,),
            dry_run=dry_run,
            state=FakeDeliveryState(),
        )
        kinds = [action.kind for action in result.actions]
        assert result.backfilled == kinds.count("backfill")
        assert result.terminated == kinds.count("terminate")
        assert result.superseded == kinds.count("supersede")
        return result

    dry = await _run(True)
    real = await _run(False)

    assert dry.actions == real.actions
    assert (dry.backfilled, dry.terminated, dry.superseded) == (
        real.backfilled,
        real.terminated,
        real.superseded,
    )
    assert (dry.backfilled, dry.terminated, dry.superseded) == (2, 0, 1)


@pytest.mark.asyncio
async def test_f4_health_lag_threshold_comes_from_constant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F4：/healthz 的对账滞后阈值取 ``RECONCILE_LAG_MULTIPLIER``。"""
    from datetime import UTC, datetime, timedelta

    from app.config import settings
    from app.routes import health

    old_at = (datetime.now(UTC) - timedelta(seconds=1000)).isoformat()
    state = FakeDeliveryState()
    await state.write(governance.DELIVERY_LAST_RECEIVED_KEY, {"at": old_at})
    await state.write(
        governance.RECONCILE_STATE_KEY,
        {"at": old_at, "ok": True, "backfilled": 2},
    )
    monkeypatch.setattr(governance, "build_delivery_state", lambda: state)
    monkeypatch.setattr(governance, "RECONCILE_LAG_MULTIPLIER", 37)
    monkeypatch.setattr(settings, "governance_repos", (REPO,))
    monkeypatch.setattr(settings, "governance_reconcile_interval_s", 10)

    check, fields = await health._delivery_check()

    assert check.startswith("degraded")
    assert "370s" in check
    assert fields["last_reconcile_at"] == old_at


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


@pytest.mark.asyncio
async def test_f7_memory_claim_blocks_repeats_when_redis_unavailable() -> None:
    """F7：Redis 持续抛异常时，第一次 claim 仍 fail-open，第二次被内存闸挡住。"""

    def boom():
        raise ConnectionError("redis down")

    state = governance.DeliveryState(store_factory=boom)

    assert await state.claim("k", 10) is True
    assert await state.claim("k", 10) is False


@pytest.mark.asyncio
async def test_f7_release_clears_memory_claim_and_allows_retry() -> None:
    """F7：release 同时清内存表，发卡失败后下一轮可以重新 claim。"""

    def boom():
        raise ConnectionError("redis down")

    state = governance.DeliveryState(store_factory=boom)

    assert await state.claim("k", 10) is True
    assert await state.claim("k", 10) is False
    await state.release("k")
    assert await state.claim("k", 10) is True


@pytest.mark.asyncio
async def test_f7_memory_claims_are_bounded() -> None:
    """F7：内存 claim 表有界——超过上限个不同 key 后长度不超过上限。"""

    def boom():
        raise ConnectionError("redis down")

    state = governance.DeliveryState(store_factory=boom)
    limit = governance.MEMORY_CLAIM_LIMIT

    for index in range(limit + 50):
        assert await state.claim(f"k{index}", 3600) is True

    assert len(governance._memory_claims) <= limit


def test_issue_card_claim_key_uses_prefix_issue_and_event_id() -> None:
    """§7：issue 幂等键格式为 ``<prefix>:issue:<repo>#<n>:<event_id>:<kind>``。"""
    key = governance.issue_card_claim_key("owner/repo", 7, "delivery-123")

    assert key == (
        f"{governance.CARD_CLAIM_PREFIX}:issue:owner/repo#7:delivery-123:issue_event"
    )


def test_issue_card_claim_key_coerces_number_and_honours_kind() -> None:
    key = governance.issue_card_claim_key(
        "owner/repo", "7", "event-1", kind="custom_kind"
    )

    assert key.endswith(":owner/repo#7:event-1:custom_kind")
