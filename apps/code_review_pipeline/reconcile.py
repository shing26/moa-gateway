"""对账优先的仓库治理（P0-A）。

契约：``plans/repo-governance-personal-20261130.md`` §3 D1/D2/D4、§6、§8.3
（C4–C8、C10）。本模块只做三件事：

1. 本地没有记录、GitHub 却有 open PR → 补 ``watching`` 记录 + 补发进入卡；
2. 本地有 open 记录、GitHub 已 merged / closed → 终结 + 终态卡；
3. 本地记录的 head 不是 GitHub 的 head → supersede 旧记录，新 sha 补记录+卡。

**不碰 CI**：CI 结论仍由 ``MergePoller`` 负责（D1 的职责分离）。

Redis 键（§6 冻结）只在这里声明：路由、worker、CLI 都从这里取常量，避免同一
字符串写三遍后各自漂移。所有写入都是 best-effort——失败只告警，不让 webhook
返回 5xx，也不让 worker 退出。
"""

from __future__ import annotations

import json
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.config import settings
from apps.code_review_pipeline.merge_state import (
    InvalidMergeTransition,
    MergeAction,
    MergeState,
    can,
    initial_transition,
)
from apps.code_review_pipeline.merge_store import MergeRecord
from apps.code_review_pipeline.routing.github_client import GitHubRepo

logger = logging.getLogger("moa.reconcile")

# ── Redis 键（§6 冻结）───────────────────────────────────────────────────
CARD_CLAIM_PREFIX = "moa:card:pr_opened"
DELIVERY_LAST_RECEIVED_KEY = "moa:delivery:last_received"
DELIVERY_LAST_ERROR_KEY = "moa:delivery:last_error"
RECONCILE_STATE_KEY = "moa:reconcile:state"

DEFAULT_CARD_CLAIM_TTL_S = 7 * 24 * 60 * 60
DELIVERY_STATE_TTL_S = 30 * 24 * 60 * 60

# 对账开着但超过 ``3 × interval`` 没有新状态 → /healthz degraded（D5）。
RECONCILE_LAG_MULTIPLIER = 3

# §5：补发的卡必须如实写明来源，否则等于把一次通道故障藏起来。
WEBHOOK_CARD_SOURCE = "webhook"
RECONCILE_CARD_SOURCE = "对账补发（webhook 可能漏投）"

# F7：Redis 不可用时 claim fail-open，同一键每轮都会放行 → 对账持续刷屏。
# 进程中再加一道有界内存 claim 备忘（模块级：webhook 每次请求都新建
# ``DeliveryState`` 实例，挂在实例上等于没有第二道闸）。Redis 故障时退化为
# "每进程生命周期每键一张"，既不丢卡也不刷屏；不持久化、不写 Redis。
MEMORY_CLAIM_LIMIT = 4096
_memory_claims: OrderedDict[str, float] = OrderedDict()


def _reset_memory_claims() -> None:
    """测试钩子：清空进程内 claim 备忘，避免用例间串味。"""
    _memory_claims.clear()


def _memory_claim_active(key: str, now: float) -> bool:
    expiry = _memory_claims.get(key)
    if expiry is None:
        return False
    if expiry <= now:
        _memory_claims.pop(key, None)
        return False
    return True


def _remember_memory_claim(key: str, ttl_s: int, now: float) -> None:
    _memory_claims[key] = now + max(int(ttl_s), 0)
    _memory_claims.move_to_end(key)
    while len(_memory_claims) > MEMORY_CLAIM_LIMIT:
        _memory_claims.popitem(last=False)


def card_claim_key(repo: str, pr_number: int, head_sha: str) -> str:
    """D4 的幂等键：``repo + number + head_sha + kind``（kind = pr_opened）。"""
    return f"{CARD_CLAIM_PREFIX}:{repo}#{int(pr_number)}@{head_sha}"


def issue_card_claim_key(
    repo: str, number: int, event_id: str, kind: str = "issue_event"
) -> str:
    """P0-B 的 issue 发卡幂等键：``repo + number + event_id + kind``。

    与 PR 的 :func:`card_claim_key`（``repo#number@sha``）刻意分开：issue 事件
    没有 head sha，用 ``X-GitHub-Delivery`` 等投递级 id 去重。沿用同一
    ``CARD_CLAIM_PREFIX``，但不复用 PR 键，避免两类事件互相误判。
    """
    return f"{CARD_CLAIM_PREFIX}:issue:{repo}#{int(number)}:{event_id}:{kind}"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class DeliveryState:
    """投递/对账信号的 Redis 视图（best-effort，D2）。

    每次操作自建一个 ``RedisStateStore`` 并关闭：进程长期运行时不缓存一个
    曾经降级到内存的实例（Redis 恢复后仍能写回真实存储）。所有异常只记 warning——
    这些键是观测面，不是业务事实源；它们失败不能让调用方返回 5xx。
    """

    def __init__(self, store_factory: Any | None = None) -> None:
        self._store_factory = store_factory or _redis_state_store

    async def claim(self, key: str, ttl_s: int) -> bool:
        """``SET NX`` 抢占；Redis 不可用时 fail-open（宁重一张卡，不漏一张）。

        先过进程内内存闸：未过期且已存在 → 直接 ``False``；否则先记入内存表再
        走 Redis。Redis 抛异常仍返回 ``True``（fail-open），但同进程的重复已被
        内存表挡住（F7）。Redis 返回 ``False`` 时内存表那条会误记，同 key 后续
        仍由 Redis 拦住，可以容忍。
        """
        now = time.monotonic()
        if _memory_claim_active(key, now):
            logger.info("card claim already held in memory for %s; skip", key)
            return False
        _remember_memory_claim(key, ttl_s, now)
        try:
            store = self._store_factory()
            client = await store.connect()
            try:
                try:
                    result = await client.set(key, "1", nx=True, ex=ttl_s)
                except TypeError:
                    # MemoryStateStore（Redis 降级）没有 nx 参数；进程内查后写
                    # 已足以覆盖单测与降级场景。真实 Redis 不会走到这里。
                    if await client.get(key) is not None:
                        return False
                    await client.set(key, "1", ex=ttl_s)
                    return True
                return bool(result)
            finally:
                await store.close()
        except Exception as exc:  # noqa: BLE001 - claim 是观测面：失败 fail-open，不能让 webhook 5xx
            logger.warning("card claim unavailable for %s: %s", key, exc)
            return True

    async def release(self, key: str) -> None:
        _memory_claims.pop(key, None)
        try:
            store = self._store_factory()
            client = await store.connect()
            try:
                await client.delete(key)
            finally:
                await store.close()
        except Exception as exc:  # noqa: BLE001 - 释放失败只告警；下一轮 claim 会更早过期前重试
            logger.warning("card claim release failed for %s: %s", key, exc)

    async def write(self, key: str, payload: dict[str, Any], *, ttl_s: int | None = None) -> None:
        try:
            store = self._store_factory()
            client = await store.connect()
            try:
                body = json.dumps(payload, ensure_ascii=False)
                if ttl_s is None:
                    await client.set(key, body)
                else:
                    await client.set(key, body, ex=ttl_s)
            finally:
                await store.close()
        except Exception as exc:  # noqa: BLE001 - 观测键写失败只告警，不影响主流程
            logger.warning("delivery state write failed for %s: %s", key, exc)

    async def read(self, key: str) -> dict[str, Any] | None:
        try:
            store = self._store_factory()
            client = await store.connect()
            try:
                raw = await client.get(key)
            finally:
                await store.close()
        except Exception as exc:  # noqa: BLE001 - 观测键读失败只告警，healthz 不能 500
            logger.warning("delivery state read failed for %s: %s", key, exc)
            return None
        if not raw:
            return None
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, dict) else None


def _redis_state_store():
    from app.redis_state.store import RedisConfig, RedisStateStore

    return RedisStateStore(RedisConfig(url=settings.redis_url))


def build_delivery_state() -> DeliveryState:
    return DeliveryState()


def _claim_ttl_s(ttl_s: int | None) -> int:
    if ttl_s is not None:
        return int(ttl_s)
    return int(settings.governance_card_claim_ttl_s)


async def claim_card(
    state: DeliveryState | None,
    repo: str,
    pr_number: int,
    head_sha: str,
    *,
    ttl_s: int | None = None,
) -> bool:
    """发卡 claim（D4）：webhook 与对账共用，``None`` state = 不做去重。"""
    if state is None:
        return True
    return await state.claim(
        card_claim_key(repo, pr_number, head_sha), _claim_ttl_s(ttl_s)
    )


async def release_card(
    state: DeliveryState | None,
    repo: str,
    pr_number: int,
    head_sha: str,
) -> None:
    if state is None:
        return
    await state.release(card_claim_key(repo, pr_number, head_sha))


async def mark_entry_card_skipped(
    state: DeliveryState | None,
    repo: str,
    pr_number: int,
    head_sha: str,
    *,
    ttl_s: int | None = None,
) -> None:
    """占住发卡 claim 但不发卡（F3）：``synchronize`` 的进入卡是刻意不发的。

    不占住 claim 的话，下一轮对账会把这条 ``watching`` 记录当成"发卡失败"，
    给它补一张写着"来源: 对账补发（webhook 可能漏投）"的卡——那是假指控。
    ``claim_card`` 本身已 fail-open，这里只兜住自定义 state 的异常并告警。
    """
    if state is None:
        return
    try:
        await claim_card(state, repo, pr_number, head_sha, ttl_s=ttl_s)
    except Exception:  # noqa: BLE001 - 占位失败只告警；下一轮最坏是多一张补发卡
        logger.warning(
            "failed to mark entry card skipped for %s#%s@%s",
            repo,
            pr_number,
            head_sha,
            exc_info=True,
        )


async def send_entry_card(
    notifier: Any,
    record: MergeRecord,
    *,
    title: str,
    url: str,
    source: str,
    state: DeliveryState | None,
    ttl_s: int | None = None,
) -> bool:
    """claim → 发卡 → 失败释放 claim 的唯一实现（D4）。"""
    claimed = await claim_card(
        state, record.repo, record.pr_number, record.head_sha, ttl_s=ttl_s
    )
    if not claimed:
        logger.info("entry card already claimed for %s; skip", record.task_key)
        return False
    try:
        sent = await notifier.send_pr_opened_card(
            record, title=title, url=url, source=source
        )
    except Exception:  # noqa: BLE001 - 发卡是展示层：失败释放 claim，下一轮重试
        logger.warning("failed to send entry card for %s", record.task_key, exc_info=True)
        sent = False
    if not sent:
        await release_card(state, record.repo, record.pr_number, record.head_sha)
        logger.info("released card claim for %s; next reconcile retries", record.task_key)
    return bool(sent)


@dataclass(frozen=True)
class ReconcileAction:
    """一条将对账执行（或 dry-run 时"将会执行"）的动作。"""

    kind: str  # backfill | supersede | terminate
    repo: str
    pr_number: int
    head_sha: str
    state: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "repo": self.repo,
            "pr_number": self.pr_number,
            "head_sha": self.head_sha,
            "state": self.state,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ReconcileResult:
    repos: tuple[str, ...] = ()
    backfilled: int = 0
    terminated: int = 0
    superseded: int = 0
    actions: tuple[ReconcileAction, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "repos": list(self.repos),
            "backfilled": self.backfilled,
            "terminated": self.terminated,
            "superseded": self.superseded,
            "actions": [action.to_dict() for action in self.actions],
        }


def reconcile_error_summary(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {str(exc)[:200]}"


async def write_reconcile_state(
    state: DeliveryState | None,
    *,
    ok: bool,
    repos: tuple[str, ...],
    backfilled: int = 0,
    terminated: int = 0,
    superseded: int = 0,
    error: str = "",
) -> None:
    if state is None:
        return
    await state.write(
        RECONCILE_STATE_KEY,
        {
            "at": _now_iso(),
            "ok": bool(ok),
            "repos": list(repos),
            "backfilled": int(backfilled),
            "terminated": int(terminated),
            "superseded": int(superseded),
            "error": error,
        },
    )


async def _safe_resolved(
    notifier: Any, record: MergeRecord, outcome: str, detail: str = ""
) -> None:
    try:
        await notifier.send_resolved_card(record, outcome, detail)
    except Exception:  # noqa: BLE001 - 改卡是展示层：异常只告警，不阻断对账
        logger.warning(
            "failed to send resolved card for %s", record.task_key, exc_info=True
        )


def _pr_head_sha(pull: dict[str, Any]) -> str:
    head = pull.get("head")
    if not isinstance(head, dict):
        return ""
    return str(head.get("sha") or "")


def _pr_number(pull: dict[str, Any]) -> int:
    try:
        return int(pull.get("number") or 0)
    except (TypeError, ValueError):
        return 0


async def reconcile_once(
    github: Any,
    store: Any,
    notifier: Any,
    repos: tuple[str, ...] | list[str],
    *,
    dry_run: bool = False,
    state: DeliveryState | None = None,
) -> ReconcileResult:
    """跑一轮对账。GitHub 异常原样上抛，由调用方记 ``ok=false``（C8）。"""
    repo_specs = tuple(str(item).strip() for item in repos if str(item).strip())
    actions: list[ReconcileAction] = []
    backfilled = 0
    terminated = 0
    superseded = 0
    if not repo_specs:
        return ReconcileResult(repos=())

    local_open = list(store.list_open())
    at = _now_iso()

    for repo_spec in repo_specs:
        owner, sep, name = repo_spec.partition("/")
        if not sep or not owner or not name:
            logger.warning("ignoring malformed GOVERNANCE_REPOS entry %r", repo_spec)
            continue
        repo = GitHubRepo(owner=owner, name=name)
        pulls = await github.list_open_pulls(repo)
        open_by_number: dict[int, dict[str, Any]] = {}
        for pull in pulls:
            number = _pr_number(pull)
            if number > 0:
                open_by_number[number] = pull
        records = [r for r in local_open if r.repo == repo_spec]

        for number in sorted(open_by_number):
            pull = open_by_number[number]
            head_sha = _pr_head_sha(pull)
            if not head_sha:
                logger.warning("open PR %s#%s has no head sha; skip", repo_spec, number)
                continue
            title = str(pull.get("title") or "")
            url = str(pull.get("html_url") or "")
            same_pr = [r for r in records if r.pr_number == number]
            same_identity = next(
                (r for r in same_pr if r.head_sha == head_sha), None
            )

            if same_identity is None:
                # C6：head 变了 → 旧记录 supersede，再按新 sha 建记录。
                for old in same_pr:
                    current = MergeState(old.state)
                    if current is MergeState.MERGING:
                        # F1：merging 的结论由 poller 的外部复查决定，对账不发明
                        # 合并/作废结论（MERGING 也不接受 SUPERSEDE）。
                        logger.info(
                            "reconcile: %s is merging; leave it to poller",
                            old.task_key,
                        )
                        continue
                    if not can(current, MergeAction.SUPERSEDE):
                        logger.info(
                            "reconcile: %s cannot be superseded from %s; skip",
                            old.task_key,
                            current.value,
                        )
                        continue
                    action = ReconcileAction(
                        kind="supersede",
                        repo=repo_spec,
                        pr_number=number,
                        head_sha=old.head_sha,
                        state=MergeState.SUPERSEDED.value,
                    )
                    if dry_run:
                        # dry-run 无事务：清单即"将会做"的事实。
                        actions.append(action)
                        superseded += 1
                        continue
                    try:
                        updated = store.transition(
                            old.identity, MergeAction.SUPERSEDE, at=at
                        )
                    except InvalidMergeTransition:
                        # can() 判的是快照：别的写入者可能已抢先迁移该记录。
                        # 单条记录失败不影响本轮其它记录（F1）；那条记录一动
                        # 没动，所以也不得进 actions、不得计数（F5）。
                        logger.warning(
                            "reconcile: supersede raced for %s; skip",
                            old.task_key,
                            exc_info=True,
                        )
                        continue
                    actions.append(action)
                    superseded += 1
                    await _safe_resolved(notifier, updated, "superseded")

                record = MergeRecord(
                    repo=repo_spec,
                    pr_number=number,
                    head_sha=head_sha,
                    transitions=tuple(initial_transition(at)),
                )
                actions.append(
                    ReconcileAction(
                        kind="backfill",
                        repo=repo_spec,
                        pr_number=number,
                        head_sha=head_sha,
                        state=MergeState.WATCHING.value,
                        detail=title,
                    )
                )
                backfilled += 1
                if dry_run:
                    continue
                store.save(record)
                await send_entry_card(
                    notifier,
                    record,
                    title=title,
                    url=url,
                    source=RECONCILE_CARD_SOURCE,
                    state=state,
                )
                continue

            # 记录已存在：C7 的"发卡失败重试"——claim 缺失即视为进入卡没发成功。
            if same_identity.state != MergeState.WATCHING.value or dry_run:
                continue
            if (
                same_identity.run_id
                or same_identity.bundle_hash
                or same_identity.trace_id
            ):
                # 交付管线自己登记的记录另有审批/通知链路；对账不替它补
                # "PR 进入通道"卡，否则每个 delivery run 都会多一张噪声卡。
                continue
            await send_entry_card(
                notifier,
                same_identity,
                title=title,
                url=url,
                source=RECONCILE_CARD_SOURCE,
                state=state,
            )

        # C5：本地 open 记录对应的 PR 已不在 open 列表 → 查最终状态并终结。
        for record in records:
            if record.pr_number in open_by_number:
                continue
            if MergeState(record.state) is MergeState.MERGING:
                # F1：merging → COMPLETE / FAIL 的语义归 merge_poller
                # （_external_resolution），对账重复实现会写出与它矛盾的结论。
                logger.info(
                    "reconcile: %s is merging; leave it to poller",
                    record.task_key,
                )
                continue
            try:
                pr = await github.get_pr(repo, record.pr_number)
            except Exception:  # noqa: BLE001 - 读 PR 失败≠合并/关闭：只告警跳过该记录
                logger.warning(
                    "reconcile: PR read failed for %s; skip",
                    record.task_key,
                    exc_info=True,
                )
                continue
            merged = bool(pr.get("merged"))
            pr_state = str(pr.get("state") or "").lower()
            if merged:
                reason = "PR 已在 GitHub 侧合并（通道外，对账发现）"
                outcome = "external_merged"
                detail = str(pr.get("merge_commit_sha") or "")
            elif pr_state == "closed":
                reason = "PR 已在 GitHub 侧关闭，未经本通道审批（对账发现）"
                outcome = "failed"
                detail = reason
            else:
                # 竞态：列表之后刚被打开/还没同步。下一轮再看。
                continue
            current = MergeState(record.state)
            if not can(current, MergeAction.FAIL):
                logger.info(
                    "reconcile: %s cannot fail from %s; skip",
                    record.task_key,
                    current.value,
                )
                continue
            action = ReconcileAction(
                kind="terminate",
                repo=repo_spec,
                pr_number=record.pr_number,
                head_sha=record.head_sha,
                state=MergeState.FAILED.value,
                detail=reason,
            )
            if dry_run:
                # dry-run 无事务：清单即"将会做"的事实。
                actions.append(action)
                terminated += 1
                continue
            try:
                updated = store.transition(
                    record.identity, MergeAction.FAIL, at=at, failure_reason=reason
                )
            except InvalidMergeTransition:
                # 竞态时那条记录一动没动：不得进 actions、不得计数（F5）。
                logger.warning(
                    "reconcile: terminate raced for %s; skip",
                    record.task_key,
                    exc_info=True,
                )
                continue
            actions.append(action)
            terminated += 1
            await _safe_resolved(notifier, updated, outcome, detail)

    return ReconcileResult(
        repos=repo_specs,
        backfilled=backfilled,
        terminated=terminated,
        superseded=superseded,
        actions=tuple(actions),
    )
