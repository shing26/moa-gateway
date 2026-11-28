"""合并通道 CI 轮询器的状态转换测试。

覆盖五种核心场景：
1. watching → awaiting_approval（CI 绿，发审批卡）
2. watching → ci_failed（CI 红，发失败卡）
3. ci_failed → awaiting_approval（CI 重跑变绿，发审批卡）
4. watching + CI pending/none（未出结论，**原地不动**）
5. ci_failed + CI 仍红（重复轮询，**不重复发失败卡**）
"""

from __future__ import annotations

from typing import Any

import pytest

from apps.code_review_pipeline.merge_poller import MergePoller
from apps.code_review_pipeline.merge_state import MergeState
from apps.code_review_pipeline.merge_store import MergeRecord, MergeStore
from apps.code_review_pipeline.routing.github_client import (
    CiCheck,
    CiStatus,
    CI_SUCCESS,
    CI_FAILURE,
    CI_NONE,
    CI_PENDING,
)


class _FakeRunStore:
    def __init__(self) -> None:
        self.records: list[MergeRecord] = []

    async def sync_from_merge(self, record: MergeRecord, *, audit=None) -> None:
        self.records.append(record)


class _FakeGitHub:
    """可控 CI 结论的假 GitHub 客户端。"""

    def __init__(self, ci_status: CiStatus) -> None:
        self._ci_status = ci_status
        self.calls: list[tuple[str, str]] = []

    async def get_ci_status(self, repo, ref: str) -> CiStatus:
        self.calls.append((repo.owner, ref))
        return self._ci_status


class _ExternalGitHub:
    """可控 PR 合并/关闭状态的假 GitHub，同时记录 CI 是否被读取。"""

    def __init__(
        self,
        prs: dict[int, dict[str, Any] | Exception] | None = None,
        *,
        ci_status: CiStatus | None = None,
    ) -> None:
        self._prs = prs or {}
        self._ci_status = ci_status or CiStatus(state=CI_SUCCESS)
        self.pr_calls: list[int] = []
        self.ci_calls: list[str] = []

    async def get_pr(self, repo, pr_number: int) -> dict[str, Any]:
        self.pr_calls.append(pr_number)
        pr = self._prs.get(pr_number, {"state": "open"})
        if isinstance(pr, Exception):
            raise pr
        return pr

    async def get_ci_status(self, repo, ref: str) -> CiStatus:
        self.ci_calls.append(ref)
        return self._ci_status


def _make_record(
    state: str = MergeState.WATCHING.value,
    repo: str = "owner/repo",
    pr_number: int = 42,
    head_sha: str = "abc123",
    approver: str = "",
    merged_sha: str = "",
) -> MergeRecord:
    return MergeRecord(
        repo=repo,
        pr_number=pr_number,
        head_sha=head_sha,
        state=state,
        approver=approver,
        merged_sha=merged_sha,
    )


@pytest.mark.asyncio
async def test_watching_to_awaiting_approval_when_ci_green() -> None:
    """CI 绿：watching → awaiting_approval，返回需要发卡的记录。"""
    store = MergeStore()
    record = _make_record()
    store.save(record)

    fake_gh = _FakeGitHub(CiStatus(state=CI_SUCCESS))
    poller = MergePoller(store, fake_gh)

    result = await poller.poll_once()

    assert len(result.approvals) == 1
    assert len(result.ci_failures) == 0
    assert result.approvals[0].state == MergeState.AWAITING_APPROVAL.value
    assert result.approvals[0].ci_state == CI_SUCCESS
    # 状态确实推进了
    updated = store.get(record.identity)
    assert updated is not None
    assert updated.state == MergeState.AWAITING_APPROVAL.value


@pytest.mark.asyncio
async def test_ci_green_syncs_delivery_run_snapshot() -> None:
    """CI green advances the merge record *and* the delivery run snapshot."""
    store = MergeStore()
    record = _make_record()
    store.save(record)
    run_store = _FakeRunStore()
    poller = MergePoller(
        store,
        _FakeGitHub(CiStatus(state=CI_SUCCESS)),
        run_store=run_store,
    )

    await poller.poll_once()

    assert run_store.records[-1].state == MergeState.AWAITING_APPROVAL.value


@pytest.mark.asyncio
async def test_watching_to_ci_failed_when_ci_red() -> None:
    """CI 红：watching → ci_failed，不返回发卡记录。"""
    store = MergeStore()
    record = _make_record()
    store.save(record)

    fake_gh = _FakeGitHub(
        CiStatus(
            state=CI_FAILURE,
            checks=(CiCheck(name="test", conclusion="failure"),),
        )
    )
    poller = MergePoller(store, fake_gh)

    result = await poller.poll_once()

    # CI 红不发审批卡，但要发失败卡（验收 2）
    assert len(result.approvals) == 0
    assert len(result.ci_failures) == 1
    updated = store.get(record.identity)
    assert updated is not None
    assert updated.state == MergeState.CI_FAILED.value
    assert updated.ci_state == CI_FAILURE
    # 失败 job 名被记录
    assert len(updated.ci_failing) == 1
    assert updated.ci_failing[0]["name"] == "test"


@pytest.mark.asyncio
async def test_ci_failed_to_awaiting_approval_when_ci_rerun_green() -> None:
    """CI 重跑变绿：ci_failed → awaiting_approval，返回需要发卡的记录。"""
    store = MergeStore()
    record = _make_record(state=MergeState.CI_FAILED.value)
    store.save(record)

    fake_gh = _FakeGitHub(CiStatus(state=CI_SUCCESS))
    poller = MergePoller(store, fake_gh)

    result = await poller.poll_once()

    assert len(result.approvals) == 1
    assert result.approvals[0].state == MergeState.AWAITING_APPROVAL.value
    updated = store.get(record.identity)
    assert updated is not None
    assert updated.state == MergeState.AWAITING_APPROVAL.value


@pytest.mark.asyncio
async def test_ci_read_failure_marks_record_as_failed() -> None:
    """读 CI 失败（网络/权限）→ FAILED（终态），不静默重试。"""
    store = MergeStore()
    record = _make_record()
    store.save(record)

    class _BrokenGitHub:
        async def get_ci_status(self, repo, ref: str) -> CiStatus:
            raise RuntimeError("network timeout")

    poller = MergePoller(store, _BrokenGitHub())

    result = await poller.poll_once()

    assert len(result.approvals) == 0
    assert len(result.ci_failures) == 0
    updated = store.get(record.identity)
    assert updated is not None
    assert updated.state == MergeState.FAILED.value
    assert "network timeout" in updated.failure_reason
    # 终态：不会再被 list_open 返回
    assert len(store.list_open()) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("ci_state", [CI_PENDING, CI_NONE])
async def test_unconcluded_ci_stays_in_watching(ci_state: str) -> None:
    """CI 未出结论（pending / none）时**原地不动**，不发任何卡片。

    回归用例（2026-10-09）：此前 ``pending`` 被当成 ``CI_RED``，于是真实的 pending
    把记录推进到 ``ci_failed`` 并推失败卡片。真实 PR #1 就卡在这里。
    """
    store = MergeStore()
    record = _make_record()
    store.save(record)

    poller = MergePoller(store, _FakeGitHub(CiStatus(state=ci_state)))
    result = await poller.poll_once()

    assert len(result.approvals) == 0
    assert len(result.ci_failures) == 0
    updated = store.get(record.identity)
    assert updated is not None
    assert updated.state == MergeState.WATCHING.value


@pytest.mark.asyncio
async def test_repeated_red_does_not_re_notify() -> None:
    """CI 持续红时，每一轮轮询不再重复发失败卡片（否则每 60s 一条消息）。"""
    store = MergeStore()
    record = _make_record(state=MergeState.CI_FAILED.value)
    store.save(record)

    poller = MergePoller(
        store,
        _FakeGitHub(
            CiStatus(
                state=CI_FAILURE,
                checks=(CiCheck(name="test", conclusion="failure"),),
            )
        ),
    )
    result = await poller.poll_once()

    assert len(result.approvals) == 0
    assert len(result.ci_failures) == 0


@pytest.mark.asyncio
async def test_awaiting_approval_green_does_not_raise_or_renotify() -> None:
    """卡片已经发过的记录再看到绿：不重发，更不该抛异常。"""
    store = MergeStore()
    record = _make_record(state=MergeState.AWAITING_APPROVAL.value)
    store.save(record)

    poller = MergePoller(store, _FakeGitHub(CiStatus(state=CI_SUCCESS)))
    result = await poller.poll_once()

    assert len(result.approvals) == 0
    assert len(result.ci_failures) == 0
    updated = store.get(record.identity)
    assert updated is not None
    assert updated.state == MergeState.AWAITING_APPROVAL.value


@pytest.mark.asyncio
async def test_awaiting_approval_does_not_starve_other_records() -> None:
    """回归（2026-10-09）：一条待批记录曾让整轮轮询抛异常，饿死其他 PR。"""
    store = MergeStore()
    waiting = _make_record(
        pr_number=1, head_sha="aaa", state=MergeState.AWAITING_APPROVAL.value
    )
    watching = _make_record(pr_number=2, head_sha="bbb")
    store.save(waiting)
    store.save(watching)

    poller = MergePoller(store, _FakeGitHub(CiStatus(state=CI_SUCCESS)))
    result = await poller.poll_once()

    assert [r.pr_number for r in result.approvals] == [2]


_EXTERNAL_SHA = "4e2852eabcdef0123456789"
_MERGED_PR = {
    "merged": True,
    "state": "closed",
    "merge_commit_sha": _EXTERNAL_SHA,
}
_CLOSED_PR = {"merged": False, "state": "closed", "merge_commit_sha": None}
_OPEN_PR = {"merged": False, "state": "open", "merge_commit_sha": None}


@pytest.mark.asyncio
async def test_t1_awaiting_approval_external_merge_supersedes() -> None:
    """T1：待批时 PR 已在通道外合并 → superseded，不再发审批卡。"""
    store = MergeStore()
    record = _make_record(state=MergeState.AWAITING_APPROVAL.value)
    store.save(record)
    github = _ExternalGitHub({42: _MERGED_PR})

    result = await MergePoller(store, github).poll_once()

    assert result.approvals == ()
    assert result.ci_failures == ()
    assert len(result.external_resolutions) == 1
    resolution = result.external_resolutions[0]
    assert resolution.outcome == "superseded"
    assert "未经本通道审批" in resolution.detail
    assert _EXTERNAL_SHA in resolution.detail

    updated = store.get(record.identity)
    assert updated is not None
    assert updated.state == MergeState.SUPERSEDED.value
    assert "未经本通道审批" in updated.failure_reason
    assert _EXTERNAL_SHA in updated.failure_reason
    assert updated.transitions[-1]["from"] == MergeState.AWAITING_APPROVAL.value
    assert updated.transitions[-1]["action"] == "supersede"
    assert updated.transitions[-1]["to"] == MergeState.SUPERSEDED.value
    # 命中外部合并后本轮不再读 CI、不进审批集合。
    assert github.ci_calls == []
    assert store.list_open() == []


@pytest.mark.asyncio
async def test_t2_merging_external_merge_completes_with_external_sha() -> None:
    """T2：merging 期间外部合并是成功 → merged + 外部 sha + 空 approver。"""
    store = MergeStore()
    record = _make_record(state=MergeState.MERGING.value)
    store.save(record)
    github = _ExternalGitHub({42: _MERGED_PR})

    result = await MergePoller(store, github).poll_once()

    assert result.approvals == ()
    assert len(result.external_resolutions) == 1
    resolution = result.external_resolutions[0]
    assert resolution.outcome == "merged"
    assert resolution.detail == _EXTERNAL_SHA

    updated = store.get(record.identity)
    assert updated is not None
    assert updated.state == MergeState.MERGED.value
    assert updated.merged_sha == _EXTERNAL_SHA
    assert updated.approver == ""
    assert updated.failure_reason == (
        f"外部合并，未经本通道审批（sha {_EXTERNAL_SHA}）"
    )
    assert updated.transitions[-1]["from"] == MergeState.MERGING.value
    assert updated.transitions[-1]["action"] == "complete"
    assert updated.transitions[-1]["to"] == MergeState.MERGED.value
    assert github.ci_calls == []
    assert store.list_open() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "expected_state", "expected_outcome", "expected_reason"),
    [
        (
            MergeState.AWAITING_APPROVAL.value,
            MergeState.SUPERSEDED.value,
            "superseded",
            "PR 已在 GitHub 侧关闭，未经本通道审批",
        ),
        (
            MergeState.WATCHING.value,
            MergeState.FAILED.value,
            "failed",
            "PR 已在 GitHub 侧关闭，未经本通道审批",
        ),
        (
            MergeState.CI_FAILED.value,
            MergeState.FAILED.value,
            "failed",
            "PR 已在 GitHub 侧关闭，未经本通道审批",
        ),
        (
            MergeState.MERGING.value,
            MergeState.FAILED.value,
            "failed",
            "PR 已在 GitHub 侧关闭，未经本通道合并",
        ),
    ],
)
async def test_t3_closed_without_merge_maps_by_state(
    state: str,
    expected_state: str,
    expected_outcome: str,
    expected_reason: str,
) -> None:
    """T3：PR 关闭但未合并，按当前状态落 superseded / failed。"""
    store = MergeStore()
    record = _make_record(state=state)
    store.save(record)
    github = _ExternalGitHub({42: _CLOSED_PR})

    result = await MergePoller(store, github).poll_once()

    assert len(result.external_resolutions) == 1
    resolution = result.external_resolutions[0]
    assert resolution.outcome == expected_outcome
    assert resolution.detail == expected_reason
    updated = store.get(record.identity)
    assert updated is not None
    assert updated.state == expected_state
    assert updated.failure_reason == expected_reason
    assert github.ci_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state", [MergeState.WATCHING.value, MergeState.CI_FAILED.value]
)
async def test_t4_open_states_merged_go_failed_with_external_sha(
    state: str,
) -> None:
    """T4：观察/CI 失败期间被外部合并 → failed，reason 含外部 sha。"""
    store = MergeStore()
    record = _make_record(state=state)
    store.save(record)
    github = _ExternalGitHub({42: _MERGED_PR})

    result = await MergePoller(store, github).poll_once()

    assert result.approvals == ()
    assert len(result.external_resolutions) == 1
    assert result.external_resolutions[0].outcome == "failed"
    updated = store.get(record.identity)
    assert updated is not None
    assert updated.state == MergeState.FAILED.value
    assert f"外部 sha {_EXTERNAL_SHA}" in updated.failure_reason
    assert store.list_open() == []


@pytest.mark.asyncio
async def test_t5_get_pr_error_only_warns_and_ci_still_runs(caplog) -> None:
    """T5：读 PR 失败只告警、状态不变，CI 逻辑与其他记录照跑。"""
    store = MergeStore()
    broken = _make_record(pr_number=1, head_sha="sha1")
    merged = _make_record(pr_number=2, head_sha="sha2")
    store.save(broken)
    store.save(merged)
    github = _ExternalGitHub(
        {1: RuntimeError("404 not found"), 2: _MERGED_PR}
    )

    with caplog.at_level("WARNING", logger="moa.merge_poller"):
        result = await MergePoller(store, github).poll_once()

    assert "PR read failed" in caplog.text
    # 读失败的那条按 CI 原逻辑推进（CI 绿 → awaiting_approval）。
    broken_updated = store.get(broken.identity)
    assert broken_updated is not None
    assert broken_updated.state == MergeState.AWAITING_APPROVAL.value
    assert [r.pr_number for r in result.approvals] == [1]
    # 另一条记录仍被复查并终结。
    merged_updated = store.get(merged.identity)
    assert merged_updated is not None
    assert merged_updated.state == MergeState.FAILED.value
    assert [r.record.pr_number for r in result.external_resolutions] == [2]
    assert github.ci_calls == ["sha1"]
    assert github.pr_calls == [1, 2]


@pytest.mark.asyncio
async def test_t6_double_without_get_pr_does_not_raise() -> None:
    """T6：只实现 get_ci_status 的旧替身不触发 AttributeError。"""
    store = MergeStore()
    record = _make_record()
    store.save(record)
    github = _FakeGitHub(CiStatus(state=CI_SUCCESS))
    assert not hasattr(github, "get_pr")

    result = await MergePoller(store, github).poll_once()

    assert result.external_resolutions == ()
    assert [r.pr_number for r in result.approvals] == [42]
    assert store.get(record.identity).state == (
        MergeState.AWAITING_APPROVAL.value
    )


@pytest.mark.asyncio
async def test_same_pr_is_reviewed_at_most_once_per_round() -> None:
    """R4：同一 PR 每轮最多复查一次 get_pr（多条记录共用结果）。"""
    store = MergeStore()
    store.save(_make_record(head_sha="sha-old"))
    store.save(_make_record(head_sha="sha-new"))
    github = _ExternalGitHub({42: _OPEN_PR})

    result = await MergePoller(store, github).poll_once()

    assert github.pr_calls == [42]
    assert {r.head_sha for r in result.approvals} == {"sha-old", "sha-new"}


@pytest.mark.asyncio
async def test_external_merge_with_empty_sha_omits_sha_segment() -> None:
    """外部 sha 为空时写空、reason 省略 sha 段，不伪造。"""
    store = MergeStore()
    record = _make_record(state=MergeState.AWAITING_APPROVAL.value)
    store.save(record)
    github = _ExternalGitHub(
        {42: {"merged": True, "state": "closed", "merge_commit_sha": None}}
    )

    result = await MergePoller(store, github).poll_once()

    assert result.external_resolutions[0].detail == (
        "PR 已在 GitHub 侧合并，未经本通道审批"
    )
    updated = store.get(record.identity)
    assert updated is not None
    assert updated.failure_reason == (
        "PR 已在 GitHub 侧合并，未经本通道审批"
    )
