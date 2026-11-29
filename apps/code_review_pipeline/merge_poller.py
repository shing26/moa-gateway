"""合并通道的 CI 轮询器（ADR-021）。

独立进程运行，定期读所有非终态合并记录的 CI 结论，推进状态机。
返回"刚得出结论、需要通知人"的记录，由调用方（worker）发卡片：

* CI 绿 → 审批卡片；
* CI 红 → 失败信息卡片（失败 job 名 + 链接，ADR-021 验收 2）。
* PR 已在通道外合并/关闭 → 终结记录，由 worker 撤 HITL 登记并改旧卡。

**CI 还没出结论（pending / none）时不动状态**：把 pending 当红是一个已修的缺陷
（2026-10-09），它让真实的 pending 永久停在 ``ci_failed`` 并推失败卡片。

读 CI 失败（网络/权限）→ ``MergeAction.FAIL``，**不静默重试**：
失败是终态，原因如实告诉人，要不要重来由人决定。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from apps.code_review_pipeline.merge_state import (
    MergeAction,
    MergeState,
    can,
    should_notify_approval,
    should_notify_ci_failure,
)
from apps.code_review_pipeline.merge_store import MergeRecord, MergeStore
from apps.code_review_pipeline.routing.github_client import (
    CI_FAILURE,
    CI_SUCCESS,
    GitHubRepo,
)

logger = logging.getLogger("moa.merge_poller")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _repo_from_name(repo: str) -> GitHubRepo:
    """``owner/repo`` → ``GitHubRepo``。"""
    owner, _, name = repo.partition("/")
    return GitHubRepo(owner=owner, name=name)


_EXTERNAL_MERGED_REASON = "PR 已在 GitHub 侧合并，未经本通道审批"
_EXTERNAL_CLOSED_REASON = "PR 已在 GitHub 侧关闭，未经本通道审批"
_EXTERNAL_CLOSED_MERGING_REASON = "PR 已在 GitHub 侧关闭，未经本通道合并"
_EXTERNAL_MERGING_MERGED_REASON = "外部合并，未经本通道审批"


def _external_merged_reason(sha: str, *, merging: bool) -> str:
    """外部合并的原因；sha 为空时省略 sha 段，不伪造。"""
    base = (
        _EXTERNAL_MERGING_MERGED_REASON if merging else _EXTERNAL_MERGED_REASON
    )
    if not sha:
        return base
    label = "sha" if merging else "外部 sha"
    return f"{base}（{label} {sha}）"


@dataclass(frozen=True)
class ExternalResolution:
    """通道外合并/关闭的终结结果，交给 worker 撤登记并就地改旧卡。"""

    record: MergeRecord
    outcome: str
    detail: str = ""


@dataclass(frozen=True)
class PollResult:
    """一轮轮询的产物：刚得出结论、需要通知人的记录。

    ``approvals`` / ``ci_failures`` 是既有的两类卡片；``external_resolutions``
    记录 PR 在通道外被合并/关闭、需要撤登记并改旧卡为终态的记录。
    分成多个字段而不是一个 ``list``，因为"发审批卡片"和"发失败卡片"是两种不同
    的通知，调用方必须能分辨——一个 ``list`` 会让调用方靠 ``state`` 反推，而
    ``ci_failed`` 也可能是历史状态，反推就会重复发。
    """

    approvals: tuple[MergeRecord, ...] = ()
    ci_failures: tuple[MergeRecord, ...] = ()
    external_resolutions: tuple[ExternalResolution, ...] = ()


class MergePoller:
    """轮询合并通道里所有非终态记录的 CI 状态。"""

    def __init__(
        self,
        store: MergeStore,
        github: Any,
        *,
        run_store: Any = None,
        audit: Any = None,
    ) -> None:
        self._store = store
        self._github = github
        self._run_store = run_store
        self._audit = audit

    async def _sync(self, record: MergeRecord) -> None:
        """Mirror CI/merge progress into the delivery run snapshot.

        A missing or unwritable run snapshot must not stop the poller from
        advancing other merge records.
        """
        if self._run_store is None:
            return
        try:
            await self._run_store.sync_from_merge(record, audit=self._audit)
        except Exception:  # noqa: BLE001 - 合并状态已落 MergeStore，run-store 派生视图回写失败不影响轮询
            logger.exception(
                "failed to write merge state back for %s", record.task_key
            )

    async def _external_resolution(
        self,
        record: MergeRecord,
        pr_cache: dict[tuple[str, int], dict[str, Any] | None],
    ) -> ExternalResolution | None:
        """PR 已在通道外合并/关闭时终结记录；否则返回 ``None``。

        读取失败（404 / 网络 / 限流）只告警并跳过复查：记录状态不因读失败而
        改变，CI 原逻辑照跑。同一 PR 每轮最多读一次，结果（含失败）进缓存。
        """
        get_pr = getattr(self._github, "get_pr", None)
        if get_pr is None:
            return None

        key = (record.repo, record.pr_number)
        if key not in pr_cache:
            try:
                pr = await get_pr(
                    repo=_repo_from_name(record.repo),
                    pr_number=record.pr_number,
                )
            except Exception:  # 读 PR 失败≠合并/关闭：只告警跳过，状态不变
                logger.warning(
                    "PR read failed for %s", record.task_key, exc_info=True
                )
                pr = None
            pr_cache[key] = pr if isinstance(pr, dict) else None
        pr = pr_cache[key]
        if pr is None:
            return None

        merged = bool(pr.get("merged"))
        closed = str(pr.get("state") or "").lower() == "closed"
        if not merged and not closed:
            return None
        sha = str(pr.get("merge_commit_sha") or "") if merged else ""

        current = MergeState(record.state)
        updates: dict[str, Any] = {}
        if current in (MergeState.WATCHING, MergeState.CI_FAILED):
            action = MergeAction.FAIL
            outcome = "failed"
            reason = (
                _external_merged_reason(sha, merging=False)
                if merged
                else _EXTERNAL_CLOSED_REASON
            )
        elif current is MergeState.AWAITING_APPROVAL:
            action = MergeAction.SUPERSEDE
            outcome = "superseded"
            reason = (
                _external_merged_reason(sha, merging=False)
                if merged
                else _EXTERNAL_CLOSED_REASON
            )
        elif current is MergeState.MERGING:
            # merging 期间外部合并是成功，不是作废：走 COMPLETE 并如实标注外部
            # sha。MergeState.MERGING 不接受 SUPERSEDE，本契约也不改状态机。
            if merged:
                action = MergeAction.COMPLETE
                outcome = "merged"
                updates["merged_sha"] = sha
            else:
                action = MergeAction.FAIL
                outcome = "failed"
            reason = (
                _external_merged_reason(sha, merging=True)
                if merged
                else _EXTERNAL_CLOSED_MERGING_REASON
            )
        else:
            return None
        if not can(current, action):
            return None

        updates["failure_reason"] = reason
        updated = self._store.transition(
            record.identity, action, at=_now_iso(), **updates
        )
        await self._sync(updated)
        logger.info(
            "PR for %s %s outside the merge channel; record -> %s",
            record.task_key,
            "merged" if merged else "closed",
            updated.state,
        )
        # 卡片 detail：merged 用外部 sha；其余用 reason（终态卡直接展示原因）。
        detail = sha if outcome == "merged" else reason
        return ExternalResolution(record=updated, outcome=outcome, detail=detail)

    async def poll_once(self) -> PollResult:
        """轮询一次，返回刚得出结论、需要通知人的记录。

        每条记录先复查 PR 是否已在通道外合并/关闭；命中即终结并跳过 CI。
        读 CI 失败的记录直接推进到 ``FAILED``（终态），不静默重试。
        CI 未出结论（pending / none）的记录**原地不动**，等下一轮。
        """
        approvals: list[MergeRecord] = []
        ci_failures: list[MergeRecord] = []
        external_resolutions: list[ExternalResolution] = []
        pr_cache: dict[tuple[str, int], dict[str, Any] | None] = {}
        for record in self._store.list_open():
            resolution = await self._external_resolution(record, pr_cache)
            if resolution is not None:
                external_resolutions.append(resolution)
                continue
            try:
                ci = await self._github.get_ci_status(
                    repo=_repo_from_name(record.repo),
                    ref=record.head_sha,
                )
            except Exception as exc:  # noqa: BLE001 - CI 读取失败即把该记录转 FAIL 并继续下一条，失败记录不会进入合并
                logger.warning(
                    "CI read failed for %s: %s", record.task_key, exc
                )
                updated = self._store.transition(
                    record.identity,
                    MergeAction.FAIL,
                    at=_now_iso(),
                    failure_reason=f"CI read failed: {exc}",
                )
                await self._sync(updated)
                continue

            # 只有确定的结论才推进状态。pending / none 不是结论：
            # 前者是"还在跑"，后者是"这仓库压根没配 CI"。两者都**不该**被当成红——
            # 那会让记录停在 ci_failed 并给人推一条假的失败通知。
            if ci.state == CI_SUCCESS:
                action = MergeAction.CI_GREEN
            elif ci.state == CI_FAILURE:
                action = MergeAction.CI_RED
            else:
                logger.info(
                    "CI not concluded for %s (%s); staying in %s",
                    record.task_key,
                    ci.state,
                    record.state,
                )
                continue

            current_state = MergeState(record.state)
            if not can(current_state, action):
                # 这个状态已经不需要（或不接受）这个结论：
                #   awaiting_approval + 绿 → 卡片早就发过了，重发是打扰；
                #   merging + 绿/红 → 合并请求已经交给 GitHub，此刻由它决定。
                # **不能直接 transition**：非法转移会抛异常，而它在 poll_once 的
                # try 之外——一条待批记录就会中断整轮轮询，把所有其他 PR 一起饿死
                # （2026-10-09 实测：worker 每 60s 打一次 traceback，别的记录不再推进）。
                logger.info(
                    "CI %s for %s in state %s: no action needed",
                    ci.state,
                    record.task_key,
                    record.state,
                )
                continue
            notify_approval = should_notify_approval(current_state, action)
            notify_failure = should_notify_ci_failure(current_state, action)

            updated = self._store.transition(
                record.identity,
                action,
                at=_now_iso(),
                ci_state=ci.state,
                ci_failing=tuple(
                    {"name": c.name, "url": c.url} for c in ci.failing
                ),
            )
            await self._sync(updated)
            if notify_approval:
                approvals.append(updated)
                logger.info("CI green for %s, approval card needed", record.task_key)
            if notify_failure:
                ci_failures.append(updated)
                logger.info("CI red for %s, failure card needed", record.task_key)

        return PollResult(
            approvals=tuple(approvals),
            ci_failures=tuple(ci_failures),
            external_resolutions=tuple(external_resolutions),
        )
