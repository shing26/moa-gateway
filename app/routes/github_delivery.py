"""交付事件 webhook（issue #26）：GitHub PR 生命周期 → 合并通道。

此前合并通道只有一条入口：delivery / review 管线自己注册自己的 PR。人手（或
其他 agent 会话）开的 PR 对通道**不可见**——CI 绿了没人弹卡，合并永远要人开
GitHub 网页。本路由把 ``pull_request`` 生命周期事件接进**既有** merge 状态机，
其余全部复用，不做第二套实现：

- ``opened`` / ``reopened`` → ``MergeRecord(WATCHING)`` 落 store，飞书发通知卡
  （``notification``，无按钮——此刻没有可批准的东西）；
- ``synchronize`` → ``supersede_older`` 把旧 sha 的记录置 ``SUPERSEDED``（身份
  三元组的设计本来就写着"sha 变了就是另一条记录"），新 sha 落 ``WATCHING``；
- ``closed`` → 打开的记录走 ``FAIL`` 终态，``failure_reason`` 如实记录
  "通道外已合并/已关闭"。（状态机没有"通道外完成"这个动作——加一个就是动
  治理状态机，那要自己的 ADR 和测试，不在本切片里。``FAIL`` 的语义是"终态、
  原因如实告诉人、要不要重来由人决定"，是现有动作里唯一不撒谎的。）

CI 轮询、绿了弹审批卡、批准合并、卡片作废，全部由已有的 MergePoller /
MergeNotifier / MergeExecutor 承担；worker 照常驱动 poller。

安全姿态与 ``/webhook/github/review`` 完全一致：

- ``DELIVERY_WEBHOOK_ENABLED`` 默认关闭（默认行为改变必须显式开）；
- 签名 fail-closed（``verify_signature`` 校验**原始字节**），secret 未配置时仅
  ``GATEWAY_ALLOW_INSECURE=1`` 放行。

仓库范围**不做**白名单过滤：持有 webhook secret 本身就是信任边界，而本项目
的目标使用面是所有者名下的多个仓库（ADR-033 dogfood 的跨仓库假设）。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import JSONResponse

from app.config import settings
from app.deps import logger, merge_store
from app.middleware.auth import insecure_mode_enabled
from apps.code_review_pipeline import reconcile as governance
from apps.code_review_pipeline.merge_state import MergeAction, initial_transition
from apps.code_review_pipeline.merge_store import MergeRecord
from apps.code_review_pipeline.notifications.merge_notifier import MergeNotifier
from apps.code_review_pipeline.routing.github_signature import verify_signature

router = APIRouter()

# 只翻译这四个 action，其余（labeled / edited / assigned …）显式忽略。
_HANDLED_ACTIONS = frozenset({"opened", "reopened", "synchronize", "closed"})


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _notifier() -> MergeNotifier:
    """与 ``webhook._handle_merge_approval`` 同构：请求内构造，不复用全局单例。"""
    return MergeNotifier(default_target=settings.code_review_merge_channel or None)


def _open_records_for(repo: str, pr_number: int) -> list[MergeRecord]:
    return [
        r
        for r in merge_store.list_open()
        if r.repo == repo and r.pr_number == pr_number
    ]


def _delivery_state() -> governance.DeliveryState | None:
    """投递可观测与发卡 claim 的 Redis 视图。

    只在 ``GOVERNANCE_REPOS`` 非空时返回：默认部署里这些键的**唯一读者**
    （``/healthz`` 的 delivery 段、对账 worker）都按 D5 在碰 Redis 之前短路，
    写了也没有消费者；而单测会继承宿主机真实的 Redis，写进去的 claim 会在
    后续轮次里残留，让"同一个 PR 发一次卡"的既有断言偶发变红。
    """
    if not settings.governance_repos:
        return None
    return governance.build_delivery_state()


async def _record_received(
    *, event: str, delivery_id: str, action: str, body: dict[str, Any]
) -> None:
    state = _delivery_state()
    if state is None:
        return
    repository = body.get("repository")
    repo = (
        str(repository.get("full_name", ""))
        if isinstance(repository, dict)
        else ""
    )
    x_github_event = str(event or "")
    await state.write(
        governance.DELIVERY_LAST_RECEIVED_KEY,
        {
            "at": _now_iso(),
            "delivery_id": str(delivery_id or ""),
            "event": x_github_event,
            "action": str(action or ""),
            "repo": repo,
            "number": int(body.get("number") or 0),
        },
        ttl_s=governance.DELIVERY_STATE_TTL_S,
    )


async def _record_error(status: int, reason: str) -> None:
    state = _delivery_state()
    if state is None:
        return
    await state.write(
        governance.DELIVERY_LAST_ERROR_KEY,
        {"at": _now_iso(), "status": int(status), "reason": str(reason)},
        ttl_s=governance.DELIVERY_STATE_TTL_S,
    )


def _is_storage_unavailable(exc: BaseException) -> bool:
    """``psycopg.OperationalError`` = 存储连不上（C2）。其余异常照常上抛。"""
    try:
        import psycopg
    except ImportError:  # pragma: no cover - psycopg 是硬依赖，这里只是防御
        return False
    return isinstance(exc, psycopg.OperationalError)


@router.post("/webhook/github/delivery")
async def github_delivery_webhook(
    request: Request, background_tasks: BackgroundTasks
) -> JSONResponse:
    if not settings.delivery_webhook_enabled:
        return JSONResponse({"error": "not_found"}, status_code=404)

    raw = await request.body()
    signature = request.headers.get("X-Hub-Signature-256")
    ok, reason = verify_signature(
        raw,
        signature,
        settings.github_webhook_secret,
        allow_insecure=insecure_mode_enabled(settings.gateway_allow_insecure),
    )
    if not ok:
        logger.warning("delivery webhook rejected: %s", reason)
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    body = await request.json()
    if not isinstance(body, dict):
        body = {}
    action = str(body.get("action", ""))
    delivery_id = request.headers.get("X-GitHub-Delivery", "")
    event = request.headers.get("X-GitHub-Event", "")
    await _record_received(
        event=event, delivery_id=delivery_id, action=action, body=body
    )

    # C3 最小护栏（P0-A）：存在且不是 pull_request 的事件一律 200 ignored。
    # 头缺失时保持改动前的行为（仍按 pull_request 处理），所以既有 14 条
    # 不带该头的 webhook 用例零改动通过。完整事件分流与 issue 卡片留 P0-B。
    if event and event.strip().lower() != "pull_request":
        logger.info(
            "delivery webhook: event %r is not pull_request; ignored", event
        )
        return JSONResponse({"status": "ignored"}, status_code=200)

    if action not in _HANDLED_ACTIONS:
        return JSONResponse({"status": "ignored"}, status_code=200)

    repo = str((body.get("repository") or {}).get("full_name", ""))
    pr = body.get("pull_request") or {}
    pr_number = int(body.get("number") or pr.get("number") or 0)
    head_sha = str((pr.get("head") or {}).get("sha", ""))
    if not repo or not pr_number or not head_sha:
        logger.warning(
            "delivery webhook payload missing identity fields: action=%s", action
        )
        return JSONResponse(
            {"error": "invalid_payload", "message": "repo/pr_number/head_sha required"},
            status_code=400,
        )

    try:
        if action == "opened" or action == "reopened":
            return _on_opened(repo, pr_number, head_sha, pr, background_tasks)
        if action == "synchronize":
            return _on_synchronize(repo, pr_number, head_sha, background_tasks)
        return _on_closed(repo, pr_number, pr, background_tasks)
    except Exception as exc:  # noqa: BLE001 - 只有存储不可用才转成 503，其余原样上抛
        if not _is_storage_unavailable(exc):
            raise
        logger.warning(
            "delivery webhook: storage unavailable (delivery=%s): %s",
            delivery_id,
            exc,
        )
        await _record_error(503, "storage_unavailable")
        return JSONResponse({"error": "storage_unavailable"}, status_code=503)


def _on_opened(
    repo: str,
    pr_number: int,
    head_sha: str,
    pr: dict[str, Any],
    background_tasks: BackgroundTasks,
) -> JSONResponse:
    identity = (repo, pr_number, head_sha)
    if merge_store.get(identity) is not None:
        return JSONResponse(
            {"status": "idempotent", "state": "watching", "task_key": f"{repo}#{pr_number}@{head_sha}"},
            status_code=200,
        )
    record = MergeRecord(
        repo=repo,
        pr_number=pr_number,
        head_sha=head_sha,
        transitions=tuple(initial_transition(_now_iso())),
    )
    # D3：先落库（毫秒级），再把发卡排进后台。进程在排队后崩溃，记录仍在，
    # 对账会补卡；落库失败由外层转成 503。
    merge_store.save(record)
    background_tasks.add_task(
        governance.send_entry_card,
        _notifier(),
        record,
        title=str(pr.get("title", "")),
        url=str(pr.get("html_url", "")),
        source=governance.WEBHOOK_CARD_SOURCE,
        state=_delivery_state(),
    )
    logger.info(
        "delivery webhook: watching %s#%s@%s (card=queued)",
        repo,
        pr_number,
        head_sha[:12],
    )
    return JSONResponse(
        {"status": "accepted", "state": "watching", "card": "queued"},
        status_code=202,
    )


def _on_synchronize(
    repo: str,
    pr_number: int,
    head_sha: str,
    background_tasks: BackgroundTasks,
) -> JSONResponse:
    superseded = merge_store.supersede_older(repo, pr_number, keep_sha=head_sha, at=_now_iso())
    record = MergeRecord(
        repo=repo,
        pr_number=pr_number,
        head_sha=head_sha,
        transitions=tuple(initial_transition(_now_iso())),
    )
    merge_store.save(record)
    # F3：synchronize 的进入卡按契约 §4 刻意不发；先把该 sha 的 claim 占住，
    # 否则下一轮对账会把它当成"发卡失败"补一张"来源: 对账补发"的卡（假指控）。
    background_tasks.add_task(
        governance.mark_entry_card_skipped,
        _delivery_state(),
        repo,
        pr_number,
        head_sha,
    )
    notifier = _notifier()
    for old in superseded:
        background_tasks.add_task(_notify_resolved, notifier, old, "superseded")
    logger.info(
        "delivery webhook: new head %s#%s@%s (superseded=%d)",
        repo,
        pr_number,
        head_sha[:12],
        len(superseded),
    )
    return JSONResponse(
        {
            "status": "accepted",
            "state": "watching",
            "superseded": len(superseded),
            "card": "queued",
        },
        status_code=202,
    )


def _on_closed(
    repo: str,
    pr_number: int,
    pr: dict[str, Any],
    background_tasks: BackgroundTasks,
) -> JSONResponse:
    merged = bool(pr.get("merged", False))
    closed = _open_records_for(repo, pr_number)
    notifier = _notifier()
    for record in closed:
        reason = (
            "PR 已在 GitHub 侧合并，未经本通道审批" if merged
            else "PR 已在 GitHub 侧关闭，未经本通道审批"
        )
        updated = merge_store.transition(
            record.identity,
            MergeAction.FAIL,
            at=_now_iso(),
            failure_reason=reason,
        )
        if merged:
            background_tasks.add_task(
                _notify_resolved,
                notifier,
                updated,
                "external_merged",
                detail=str(pr.get("merge_commit_sha") or ""),
            )
        else:
            background_tasks.add_task(
                _notify_resolved, notifier, updated, "failed", detail=reason
            )
    logger.info(
        "delivery webhook: closed %s#%s merged=%s terminated=%d",
        repo,
        pr_number,
        merged,
        len(closed),
    )
    return JSONResponse(
        {"status": "accepted", "terminated": len(closed), "card": "queued"}
    )


async def _notify_resolved(
    notifier: MergeNotifier,
    record: MergeRecord,
    outcome: str,
    *,
    detail: str = "",
) -> None:
    """Retire the approval card, if it has an id. Display failure must not 500."""
    try:
        await notifier.send_resolved_card(record, outcome, detail)
    except Exception:  # noqa: BLE001 - 改卡是展示层：异常只告警，不阻塞 webhook
        logger.warning(
            "failed to send resolved card for %s", record.task_key, exc_info=True
        )
