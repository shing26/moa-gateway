"""合并通道的独立 worker 进程（ADR-021）。

定期轮询所有非终态合并记录的 CI 状态，推进状态机。CI 绿时发审批卡片，
CI 红时发失败信息卡片。

**独立进程**（不是线程）：合并通道与审查任务的状态线不同，共用一个 worker
会让两者的失败域耦合。独立进程让合并通道可以独立重启、独立扩缩。

启动：``python -m app.merge_worker``
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import deps
from app.config import settings
from app.deps import delivery_run_store, merge_store
from apps.code_review_pipeline.delivery import digest
from apps.code_review_pipeline.delivery.adapters import github_ci
from apps.code_review_pipeline.delivery.audit import WalDeliveryAudit
from apps.code_review_pipeline.delivery.ci_triage import build_ci_triage_report
from apps.code_review_pipeline.delivery.push_approval_registry import (
    sweep_push_cards,
)
from apps.code_review_pipeline.merge_comment_approval import (
    build_comment_approval_poller,
)
from apps.code_review_pipeline.merge_preflight import MERGE_WORKER_HEARTBEAT_KEY
from apps.code_review_pipeline.merge_poller import MergePoller
from apps.code_review_pipeline.merge_state import MergeState
from apps.code_review_pipeline.notifications.merge_notifier import MergeNotifier
from apps.code_review_pipeline.reconcile import (
    build_delivery_state,
    reconcile_error_summary,
    reconcile_once,
    write_reconcile_state,
)
from apps.code_review_pipeline.routing.github_client import GitHubRepo
from apps.code_review_pipeline.routing.github_provider import build_github_client

logger = logging.getLogger("moa.merge_worker")

Heartbeat = Callable[[], Awaitable[None]]


def build_redis_heartbeat(
    interval_s: float, *, redis_url: str | None = None
) -> Heartbeat:
    """默认心跳：每轮写一次 Redis 键，带 TTL，供 ``/healthz`` 与启动自检读。"""
    ttl_s = max(60, math.ceil(3 * float(interval_s)))

    async def heartbeat() -> None:
        from redis.asyncio import Redis

        client = Redis.from_url(
            redis_url or settings.redis_url,
            socket_timeout=5.0,
            decode_responses=True,
            protocol=2,
        )
        try:
            payload = {
                "pid": os.getpid(),
                "interval_s": float(interval_s),
                "at": datetime.now(UTC).isoformat(),
            }
            await client.set(MERGE_WORKER_HEARTBEAT_KEY, json.dumps(payload), ex=ttl_s)
        finally:
            await client.aclose()

    return heartbeat


class MergeWorker:
    """合并通道的 worker：定期轮询 CI 状态，发审批卡片。"""

    def __init__(
        self,
        store,
        github,
        notifier: MergeNotifier,
        *,
        run_store=None,
        audit=None,
        interval_s: float = 60.0,
        comment_approval=None,
        heartbeat: Heartbeat | None = None,
        session_store=None,
        push_card_sender=None,
        push_registry_dir: str | Path | None = None,
        run_state_of: Callable[[str], Any] | None = None,
        reconcile_repos: tuple[str, ...] | None = None,
        reconcile_interval_s: float | None = None,
        delivery_state: Any | None = None,
    ) -> None:
        self._store = store
        self._github = github
        self._notifier = notifier
        self._interval_s = interval_s
        self._comment_approval = comment_approval
        self._heartbeat = heartbeat or build_redis_heartbeat(interval_s)
        # 可注入：默认在**调用时**取 ``app.deps.engine.session_store``（生产是
        # Redis），与 notifier 登记 HITL 用的是同一个存储。导入期绑定会让单测
        # 传进来的假 store 永远不生效。
        self._session_store = session_store
        self._run_store = run_store
        # 推送审批卡侧车巡检的依赖。飞书未配置时 sender 为 None，巡检直接返回。
        self._push_card_sender = push_card_sender
        self._push_registry_dir = push_registry_dir
        self._run_state_of = run_state_of or self._default_run_state
        # 对账是独立于 CI 轮询的一段（D1）。默认读 settings；空 = 对账关闭。
        self._reconcile_repos = tuple(
            reconcile_repos
            if reconcile_repos is not None
            else settings.governance_repos
        )
        self._reconcile_interval_s = float(
            reconcile_interval_s
            if reconcile_interval_s is not None
            else settings.governance_reconcile_interval_s
        )
        self._delivery_state = delivery_state
        self._last_reconcile_at: float | None = None
        self._poller = MergePoller(
            store,
            github,
            run_store=run_store,
            audit=audit,
        )

    @property
    def _hitl_store(self) -> Any:
        if self._session_store is not None:
            return self._session_store
        return deps.engine.session_store

    async def run_forever(self) -> None:
        """定期轮询，直到进程被终止。"""
        logger.info(
            "merge worker starting (interval=%.1fs, channel=%s)",
            self._interval_s,
            settings.code_review_merge_channel or "(未配置)",
        )
        while True:
            try:
                await self._run_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - worker 主循环：单轮任意失败记录后继续下一轮，进程不能退出
                logger.exception("merge worker loop iteration failed")
            await asyncio.sleep(self._interval_s)

    async def _run_once(self) -> None:
        """轮询一次：读 CI 状态，推进状态机，发卡片。"""
        result = await self._poller.poll_once()
        # 通道外合并/关闭：记录已由 poller 终结。先撤 HITL 待批登记，再就地
        # 把旧卡改成无按钮终态；两步各自失败只告警，不中断本轮，也不再发审批卡。
        for resolution in result.external_resolutions:
            record = resolution.record
            try:
                self._notifier.withdraw_pending_approval(record)
            except Exception:  # 撤登记失败只告警，改卡与轮询继续
                logger.warning(
                    "failed to withdraw pending approval for %s",
                    record.task_key,
                    exc_info=True,
                )
            try:
                await self._notifier.send_resolved_card(
                    record, resolution.outcome, resolution.detail
                )
            except Exception:  # 改卡是展示层：异常只告警，不中断轮询
                logger.warning(
                    "failed to send resolved card for %s",
                    record.task_key,
                    exc_info=True,
                )
        sent_this_round: set[tuple[str, int, str]] = set()
        for record in result.approvals:
            try:
                pr_details = await self._fetch_pr_details(record)
                delivery = await self._notifier.send_approval_card(
                    record, pr_details
                )
                message_id = str(getattr(delivery, "message_id", "") or "")
                if message_id:
                    sent_this_round.add(record.identity)
                    self._persist_card_message_id(record, message_id)
            except Exception:  # noqa: BLE001 - 审批卡片发送：任意异常记录后继续处理下一条，单卡失败不阻塞批量
                logger.exception(
                    "failed to send approval card for %s", record.task_key
                )
        # CI 红 → 失败信息卡片（失败 job 名 + 链接）。ADR-021 验收 2 要求这条路径
        # 存在；此前 notifier 有这个能力但 worker 从未调用它，于是"CI 红推失败信息"
        # 只活在一个直调 notifier 的单测里，真实运行中不会发生。
        for record in result.ci_failures:
            triage = await self._collect_ci_triage(record)
            pr_details = await self._fetch_pr_details(record)
            try:
                await self._notifier.send_ci_failure_card(
                    record, triage=triage, pr_details=pr_details
                )
            except Exception:  # noqa: BLE001 - CI 失败卡发送：任意异常记录后继续处理下一条
                logger.exception(
                    "failed to send CI failure card for %s", record.task_key
                )
        # GitHub 原生合并审批（ADR-040）。放在 CI 轮询之后：本轮刚进入
        # awaiting_approval 的记录也能在同一轮被已有评论批准。poll_once 自己
        # fail-closed，读失败不会打断 worker 循环。开关关闭时依赖为 None，
        # 连一次评论 API 都不会调用。
        if self._comment_approval is not None:
            await self._comment_approval.poll_once()
        # 审批卡自愈：卡片按钮绑定的是 HITL 登记，登记按 TTL 过期后卡片还在、
        # 点了却只会得到"已失效"。本轮刚发过卡的记录不参与巡检——它们的登记
        # 是刚刚写下的，再查一次只会重复发卡。
        await self._refresh_expired_approvals(sent_this_round)
        # 推送审批卡自愈：CLI 进程已死时卡片留在飞书里，按钮却没人消费。
        # 只按侧车时间与 run 状态判定，不读 Redis。任何异常只告警：这张卡
        # 是展示层，不能中断轮询、心跳或摘要。
        await self._sweep_push_cards()
        # 对账：只补状态/补卡/终结，不碰 CI。每轮检查一次是否到期；异常只告警并
        # 写 moa:reconcile:state(ok=false)，本轮心跳与摘要照常（C8）。
        await self._maybe_reconcile()
        # 心跳写在轮询末尾：它证明的是"这一轮真的跑完了"，而不是"进程还活着"。
        # 写失败只告警——Redis 抖动不该让合并通道停摆（下一轮会重试）。
        try:
            await self._heartbeat()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 心跳是附加信号：写失败不得中断轮询
            logger.warning("merge worker heartbeat write failed", exc_info=True)
        try:
            await self._maybe_send_digest(datetime.now(UTC).astimezone())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 摘要卡是附加信号：失败不得中断轮询
            logger.warning("digest send failed", exc_info=True)

    def _default_run_state(self, run_id: str) -> Any:
        if self._run_store is None:
            raise RuntimeError("merge worker has no delivery run store")
        return self._run_store.load(run_id).state

    @property
    def _delivery_state_obj(self) -> Any:
        if self._delivery_state is None:
            self._delivery_state = build_delivery_state()
        return self._delivery_state

    async def _maybe_reconcile(self) -> None:
        """按 ``GOVERNANCE_RECONCILE_INTERVAL_S`` 触发一轮对账（C4–C8）。"""
        if not self._reconcile_repos:
            return
        now = time.monotonic()
        if (
            self._last_reconcile_at is not None
            and now - self._last_reconcile_at < self._reconcile_interval_s
        ):
            return
        # 先记时间再跑：失败也不该让下一轮立刻重试、把日志刷屏。
        self._last_reconcile_at = now
        state = self._delivery_state_obj
        try:
            result = await reconcile_once(
                self._github,
                self._store,
                self._notifier,
                self._reconcile_repos,
                state=state,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 对账失败只告警；worker 必须继续跑完本轮
            logger.warning("governance reconcile failed: %s", exc, exc_info=True)
            await write_reconcile_state(
                state,
                ok=False,
                repos=self._reconcile_repos,
                error=reconcile_error_summary(exc),
            )
            return
        await write_reconcile_state(
            state,
            ok=True,
            repos=result.repos,
            backfilled=result.backfilled,
            terminated=result.terminated,
            superseded=result.superseded,
        )
        if result.backfilled or result.terminated or result.superseded:
            logger.info(
                "governance reconcile: backfilled=%d terminated=%d superseded=%d",
                result.backfilled,
                result.terminated,
                result.superseded,
            )

    async def _sweep_push_cards(self) -> None:
        try:
            await sweep_push_cards(
                directory=(
                    self._push_registry_dir
                    or settings.delivery_run_record_dir
                ),
                sender=self._push_card_sender,
                run_state_of=self._run_state_of,
                now=time.time(),
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 卡片巡检是附加信号：失败不得中断轮询
            logger.warning("push approval card sweep failed", exc_info=True)

    async def _collect_ci_triage(self, record):
        """Read-only CI diagnosis; failure degrades to the legacy card."""
        try:
            collector = github_ci.GitHubCiEvidenceCollector(
                github=self._github,
                max_jobs=settings.ci_triage_max_jobs,
                max_log_chars=settings.ci_triage_max_log_chars,
            )
            evidence = await collector.collect(
                repo=record.repo, head_sha=record.head_sha
            )
            return build_ci_triage_report(
                evidence,
                base_branch="",
                branch="",
                trace_id=record.trace_id or record.task_key,
            )
        except Exception as exc:  # noqa: BLE001 - 富化失败只降级卡片，失败卡照发
            logger.warning(
                "CI triage enrichment failed for %s: %s",
                record.task_key,
                exc,
            )
            return None

    async def _maybe_send_digest(self, now: datetime) -> None:
        """Send the once-per-local-day governance digest when due."""
        if not settings.digest_enabled:
            return
        target = (
            settings.digest_target
            or settings.code_review_merge_channel
            or ""
        ).strip()
        if not target:
            logger.info("no digest target configured; skipping governance digest")
            return
        path = digest.state_path(settings.digest_state_dir)
        state = digest.load_state(path)
        if not digest.should_attempt(now, hour=settings.digest_hour, state=state):
            return

        merge_records = None
        merge_error = ""
        try:
            merge_records = self._store.list_open()
        except Exception as exc:  # noqa: BLE001 - 摘要段降级为"不可用"，卡仍发送
            merge_error = digest.summarize_exception(exc)
        report = digest.build_digest_report(
            now,
            merge_records=merge_records,
            merge_error=merge_error,
            run_dir=settings.delivery_run_record_dir,
        )

        state = replace(state, last_attempt_at=now.isoformat())
        try:
            digest.save_state(path, state)
        except Exception:  # noqa: BLE001 - 状态写失败只告警；本轮仍尝试发送
            logger.warning("failed to write digest state", exc_info=True)

        try:
            message_id = await self._notifier.send_digest_card(
                report.text, target=target
            )
        except Exception:  # noqa: BLE001 - 发卡失败只告警，不中断 merge 轮询
            logger.warning("digest card send raised", exc_info=True)
            return
        if not message_id:
            logger.warning("digest card not sent; will retry after backoff")
            return
        sent = replace(
            state,
            last_sent_date=now.date().isoformat(),
            message_id=str(message_id),
        )
        try:
            digest.save_state(path, sent)
        except Exception:  # noqa: BLE001 - 已发出：状态写失败只告警，避免重复发送
            logger.warning("failed to persist digest message id", exc_info=True)

    async def _refresh_expired_approvals(
        self, just_sent: set[tuple[str, int, str]]
    ) -> None:
        """把 HITL 登记已过期的待批卡改成终态并重发一张新卡。

        过期判定只看 ``SessionStore.get_hitl``：**返回 None 才重发**。
        ``get_hitl`` 抛异常（Redis 不可达等）只告警并跳过本轮——把异常当成
        过期会在 Redis 抖动时每轮刷一张新卡。

        但 ``REDIS_ENABLE_FALLBACK=true`` 下 Redis 不可达不抛异常：
        ``RedisHitlStorage`` 会降级为进程内存，``get()`` 返回内存副本里的
        ``None``，与"登记真的过期"不可区分。所以巡检前先要求存储处于**跨进程
        权威**状态（``using_memory`` 为假）；降级时整轮跳过——这种 ``None``
        不能作为重发信号，而且降级期间新登记的 HITL 网关也认领不到。

        记录状态保持 ``awaiting_approval``：``failed`` 是终态，转过去之后 CI
        再绿也拉不回来。
        """
        hitl_store = self._hitl_store
        # 用 getattr 取默认值：没有该属性的测试替身按"权威存储"处理。
        if getattr(hitl_store, "using_memory", False):
            logger.warning(
                "HITL store degraded to in-memory; skip expired approval sweep"
            )
            return
        try:
            records = self._store.list_open()
        except Exception:  # noqa: BLE001 - 巡检读失败只跳过本轮，不能拖垮 worker 轮询
            logger.warning(
                "failed to list open merge records for expiry check", exc_info=True
            )
            return

        for record in records:
            if record.state != MergeState.AWAITING_APPROVAL.value:
                continue
            # 没有卡片 id 就无法定位旧卡；也无从判断哪张卡"点不动了"。
            if not record.card_message_id:
                continue
            if record.identity in just_sent:
                continue
            try:
                hitl = hitl_store.get_hitl(record.task_key)
            except Exception:  # noqa: BLE001 - 读失败≠过期：只告警，跳过本轮
                logger.warning(
                    "failed to read HITL entry for %s; skip expiry check",
                    record.task_key,
                    exc_info=True,
                )
                continue
            if hitl is not None:
                continue
            # RedisHitlStorage 的降级判定发生在**第一次操作时**：读之前它报告
            # 权威，读完才 fallback。这个 None 来自内存副本，不是过期——放过去
            # 就会在 Redis 刚挂掉的那一轮发一张点不动的新卡。
            if getattr(hitl_store, "using_memory", False):
                logger.warning(
                    "HITL store degraded during read; skip expired approval sweep"
                )
                return
            await self._resend_expired_approval(record)

    async def _resend_expired_approval(self, record) -> None:
        """旧卡改无按钮终态，再发一张带新登记的新卡；任一步失败只记日志。"""
        # 改卡是展示层：旧卡没改成功不影响新卡的可操作性，不能因此不发。
        try:
            await self._notifier.send_resolved_card(record, "expired")
        except Exception:  # noqa: BLE001 - 改旧卡失败只告警，新卡仍要发
            logger.warning(
                "failed to mark expired card for %s", record.task_key, exc_info=True
            )
        try:
            pr_details = await self._fetch_pr_details(record)
            delivery = await self._notifier.send_approval_card(record, pr_details)
        except Exception:  # noqa: BLE001 - 重发失败记录保持原状态，下一轮再试
            logger.warning(
                "failed to resend approval card for %s", record.task_key, exc_info=True
            )
            return
        message_id = str(getattr(delivery, "message_id", "") or "")
        if not message_id:
            logger.warning(
                "expired approval card was not resent for %s", record.task_key
            )
            return
        self._persist_card_message_id(record, message_id)
        logger.info(
            "expired approval card refreshed for %s (new card %s)",
            record.task_key,
            message_id,
        )

    async def _fetch_pr_details(
        self, record
    ) -> dict[str, Any] | None:
        """Read the PR facts used to enrich the approval card.

        Display-only: any failure or missing field returns ``None`` so the
        notifier falls back to the original three-line card. Approval delivery
        must not depend on this call succeeding.
        """
        try:
            owner, _, name = record.repo.partition("/")
            pr = await self._github.get_pr(
                GitHubRepo(owner=owner, name=name), record.pr_number
            )
        except Exception as exc:  # noqa: BLE001 - 富化失败只降级展示，不能漏发审批卡
            logger.warning(
                "get_pr failed for %s; approval card falls back to 3 lines: %s",
                record.task_key,
                exc,
            )
            return None

        if not isinstance(pr, dict):
            logger.warning(
                "get_pr returned no PR data for %s; card falls back to 3 lines",
                record.task_key,
            )
            return None

        base = pr.get("base") or {}
        user = pr.get("user") or {}
        details = {
            "title": pr.get("title"),
            "additions": pr.get("additions"),
            "deletions": pr.get("deletions"),
            "changed_files": pr.get("changed_files"),
            "base": base.get("ref") if isinstance(base, dict) else None,
            "html_url": pr.get("html_url"),
            "login": user.get("login") if isinstance(user, dict) else None,
        }
        if not self._details_complete(details):
            logger.warning(
                "get_pr returned incomplete fields for %s; card falls back to 3 lines",
                record.task_key,
            )
            return None
        return details

    @staticmethod
    def _details_complete(details: dict[str, Any]) -> bool:
        for key in ("title", "base", "html_url", "login"):
            value = details.get(key)
            if not isinstance(value, str) or not value.strip():
                return False
        for key in ("additions", "deletions", "changed_files"):
            value = details.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                return False
        return True

    def _persist_card_message_id(self, record, message_id: str) -> None:
        try:
            self._store.set_card_message_id(record.identity, message_id)
        except Exception:  # noqa: BLE001 - 写回消息 id 只为终态改卡，失败只告警
            logger.warning(
                "failed to persist card_message_id for %s",
                record.task_key,
                exc_info=True,
            )


def build_worker() -> MergeWorker:
    """装配 merge worker。"""
    from app.channels.feishu_cards import FeishuCardSender
    from app.channels.feishu_auth import FeishuAuthConfig, FeishuTokenProvider

    card_sender = None
    if settings.feishu_app_id and settings.feishu_app_secret:
        auth = FeishuTokenProvider(
            FeishuAuthConfig(
                app_id=settings.feishu_app_id,
                app_secret=settings.feishu_app_secret,
            )
        )
        card_sender = FeishuCardSender(auth)

    notifier = MergeNotifier(
        card_sender=card_sender,
        default_target=settings.code_review_merge_channel or None,
    )

    github = build_github_client()
    audit = WalDeliveryAudit()

    return MergeWorker(
        store=merge_store,
        github=github,
        notifier=notifier,
        run_store=delivery_run_store,
        audit=audit,
        interval_s=float(settings.code_review_merge_poll_interval_s),
        push_card_sender=card_sender,
        push_registry_dir=settings.delivery_run_record_dir,
        comment_approval=build_comment_approval_poller(
            store=merge_store,
            github=github,
            settings_obj=settings,
            run_store=delivery_run_store,
            audit=audit,
        ),
    )


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    # Windows 下 psycopg 拒绝 ProactorEventLoop（与 app/__main__.py 同一处理）。
    if os.name == "nt":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    worker = build_worker()
    logger.info("merge worker starting")
    try:
        asyncio.run(worker.run_forever())
    except KeyboardInterrupt:
        logger.info("merge worker interrupted; shutting down")


if __name__ == "__main__":
    main()
