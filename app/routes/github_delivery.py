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

# P0-B：issues 事件只处理这三个 action（§2 事件矩阵）。
_ISSUE_HANDLED_ACTIONS = frozenset({"opened", "reopened", "closed"})


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _issue_number(body: dict[str, Any]) -> int:
    """真实载荷里的 issue 编号：顶层 ``number`` 优先，缺失时回退 ``issue.number``。

    GitHub 只在 ``pull_request`` 事件里给顶层 ``number``；``issues`` /
    ``issue_comment`` 把编号放在 ``issue.number``。畸形值归零，由调用方按
    「缺身份」返回 400。
    """
    issue = body.get("issue")
    issue = issue if isinstance(issue, dict) else {}
    try:
        return max(0, int(body.get("number") or issue.get("number") or 0))
    except (TypeError, ValueError):
        return 0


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
    number = _issue_number(body)
    await state.write(
        governance.DELIVERY_LAST_RECEIVED_KEY,
        {
            "at": _now_iso(),
            "delivery_id": str(delivery_id or ""),
            "event": x_github_event,
            "action": str(action or ""),
            "repo": repo,
            "number": number,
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

    # 事件分流（P0-B §2）：X-GitHub-Event 是唯一判据，body.action 为二级判据。
    # 头缺失/空时保持改动前的行为（仍按 pull_request 处理），所以既有 14 条
    # 不带该头的 webhook 用例零改动通过。
    event_name = event.strip().lower() if event else "pull_request"

    if event_name == "issues":
        if action not in _ISSUE_HANDLED_ACTIONS:
            logger.info("delivery webhook: issues action %r is ignored", action)
            return JSONResponse({"status": "ignored"}, status_code=200)
        return await _handle_issue_event(
            body, action, delivery_id, background_tasks
        )

    if event_name == "issue_comment":
        if action != "created":
            logger.info(
                "delivery webhook: issue_comment action %r is ignored", action
            )
            return JSONResponse({"status": "ignored"}, status_code=200)
        return await _handle_issue_comment(body, delivery_id, background_tasks)

    # C3 护栏保持不变：check_suite / 未知事件一律 200 ignored。
    if event_name != "pull_request":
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


def _issue_identity(body: dict[str, Any]) -> tuple[str, int]:
    """issue / issue_comment 的必需身份：``repository.full_name`` + 正整数 ``number``。"""
    repository = body.get("repository")
    repo = (
        str(repository.get("full_name") or "").strip()
        if isinstance(repository, dict)
        else ""
    )
    return repo, _issue_number(body)


def _issue_event_id(
    delivery_id: str, obj: dict[str, Any], fallback_action: str, created_at: str
) -> str:
    """幂等 id：优先投递头，其次对象 id，最后 ``action:created_at``（§7）。"""
    if delivery_id:
        return delivery_id
    obj_id = obj.get("id")
    if obj_id is not None and str(obj_id):
        return str(obj_id)
    return f"{fallback_action}:{created_at}"


def _issue_timestamp(obj: dict[str, Any]) -> str:
    """对应对象的 ISO 时间原样输出；缺字段返回空串（整行省略）。"""
    return str(obj.get("created_at") or obj.get("updated_at") or "")


def _is_bot_comment(body: dict[str, Any]) -> bool:
    """§6：任一条件成立即视为 bot 自身评论。

    第三条在无 bot login 配置时退化为 GitHub App 的 ``[bot]`` 登录名约定
    （``sender.login == comment.user.login`` 且以 ``[bot]`` 结尾），不新增
    配置或依赖；普通用户登录名不会以 ``[bot]`` 结尾，不会误伤真人评论。
    """
    sender = body.get("sender")
    sender = sender if isinstance(sender, dict) else {}
    comment = body.get("comment")
    comment = comment if isinstance(comment, dict) else {}
    user = comment.get("user")
    user = user if isinstance(user, dict) else {}
    if str(sender.get("type") or "") == "Bot":
        return True
    if str(user.get("type") or "") == "Bot":
        return True
    sender_login = str(sender.get("login") or "")
    user_login = str(user.get("login") or "")
    return (
        bool(sender_login)
        and sender_login == user_login
        and sender_login.endswith("[bot]")
    )


async def _send_issue_card(
    notifier: MergeNotifier,
    state: governance.DeliveryState | None,
    claim_key: str,
    *,
    repo: str,
    number: int,
    action: str,
    title: str,
    url: str,
    actor: str,
    content: str,
    at: str,
    is_comment: bool,
) -> None:
    """后台发 issue 卡；失败释放 claim，让后续重投有机会补发（§7）。"""
    sent = False
    try:
        sent = await notifier.send_issue_event_card(
            repo=repo,
            number=number,
            action=action,
            title=title,
            url=url,
            actor=actor,
            content=content,
            at=at,
            is_comment=is_comment,
        )
    except Exception:  # noqa: BLE001 - 发卡是展示层：异常只告警，失败释放 claim 供重投
        logger.warning(
            "failed to send issue event card for %s#%s", repo, number, exc_info=True
        )
        sent = False
    if not sent and state is not None:
        await state.release(claim_key)
        logger.info(
            "released issue card claim for %s#%s (%s); redelivery may retry",
            repo,
            number,
            action,
        )


async def _handle_issue_event(
    body: dict[str, Any],
    action: str,
    delivery_id: str,
    background_tasks: BackgroundTasks,
) -> JSONResponse:
    """``issues`` 的 opened/reopened/closed：claim → 排后台发卡 → 202。

    **不碰** merge_store / MergeAction / 状态机：issue 事件没有 PR 身份，
    也不该产生 MergeRecord。
    """
    repo, number = _issue_identity(body)
    if not repo or not number:
        logger.warning(
            "delivery webhook: issues payload missing repo/number (action=%s)",
            action,
        )
        await _record_error(400, "invalid_payload: repo/number required")
        return JSONResponse(
            {"error": "invalid_payload", "message": "repo/number required"},
            status_code=400,
        )
    try:
        issue = body.get("issue")
        issue = issue if isinstance(issue, dict) else {}
        sender = body.get("sender")
        sender = sender if isinstance(sender, dict) else {}
        event_id = _issue_event_id(
            delivery_id, issue, action, str(issue.get("created_at") or "")
        )
        claim_key = governance.issue_card_claim_key(repo, number, event_id)
        state = _delivery_state()
        if state is not None:
            claimed = await state.claim(
                claim_key, int(settings.governance_card_claim_ttl_s)
            )
            if not claimed:
                logger.info(
                    "delivery webhook: issue card already claimed for %s#%s; idempotent",
                    repo,
                    number,
                )
                return JSONResponse({"status": "idempotent"}, status_code=200)
        background_tasks.add_task(
            _send_issue_card,
            _notifier(),
            state,
            claim_key,
            repo=repo,
            number=number,
            action=action,
            title=str(issue.get("title") or ""),
            url=str(issue.get("html_url") or ""),
            actor=str(sender.get("login") or ""),
            content=str(issue.get("body") or ""),
            at=_issue_timestamp(issue),
            is_comment=False,
        )
        logger.info(
            "delivery webhook: issue %s#%s action=%s (card=queued)",
            repo,
            number,
            action,
        )
        return JSONResponse({"card": "queued"}, status_code=202)
    except Exception:  # noqa: BLE001 - 硬约束：issue 事件处理异常不得变 5xx
        logger.warning(
            "delivery webhook: issue event handling failed; ignored", exc_info=True
        )
        return JSONResponse({"status": "ignored"}, status_code=200)


async def _handle_issue_comment(
    body: dict[str, Any],
    delivery_id: str,
    background_tasks: BackgroundTasks,
) -> JSONResponse:
    """``issue_comment.created``：bot 自评跳过；否则 claim → 排后台发卡 → 202。"""
    repo, number = _issue_identity(body)
    if not repo or not number:
        logger.warning("delivery webhook: issue_comment payload missing repo/number")
        await _record_error(400, "invalid_payload: repo/number required")
        return JSONResponse(
            {"error": "invalid_payload", "message": "repo/number required"},
            status_code=400,
        )
    # PR 对话区的评论也走 ``issue_comment`` 事件（``issue.pull_request`` 非空）。
    # 那不是 issue 动态，本通道不认领、不发卡——先于 bot 判定，因为问题不在
    # 「谁的评论」，而在「这条事件根本不归我们管」。
    issue = body.get("issue")
    issue = issue if isinstance(issue, dict) else {}
    if issue.get("pull_request"):
        logger.info(
            "delivery webhook: skip issue_comment on pull request repo=%s number=%s delivery=%s",
            repo,
            number,
            delivery_id,
        )
        return JSONResponse({"status": "ignored"}, status_code=200)
    if _is_bot_comment(body):
        logger.info(
            "delivery webhook: skip bot issue_comment repo=%s number=%s delivery=%s",
            repo,
            number,
            delivery_id,
        )
        return JSONResponse({"status": "ignored"}, status_code=200)
    try:
        comment = body.get("comment")
        comment = comment if isinstance(comment, dict) else {}
        issue = body.get("issue")
        issue = issue if isinstance(issue, dict) else {}
        sender = body.get("sender")
        sender = sender if isinstance(sender, dict) else {}
        event_id = _issue_event_id(
            delivery_id, comment, "created", str(comment.get("created_at") or "")
        )
        claim_key = governance.issue_card_claim_key(repo, number, event_id)
        state = _delivery_state()
        if state is not None:
            claimed = await state.claim(
                claim_key, int(settings.governance_card_claim_ttl_s)
            )
            if not claimed:
                logger.info(
                    "delivery webhook: issue comment card already claimed for %s#%s; idempotent",
                    repo,
                    number,
                )
                return JSONResponse({"status": "idempotent"}, status_code=200)
        background_tasks.add_task(
            _send_issue_card,
            _notifier(),
            state,
            claim_key,
            repo=repo,
            number=number,
            action="commented",
            title=str(issue.get("title") or ""),
            url=str(comment.get("html_url") or ""),
            actor=str(sender.get("login") or ""),
            content=str(comment.get("body") or ""),
            at=_issue_timestamp(comment),
            is_comment=True,
        )
        logger.info(
            "delivery webhook: issue_comment %s#%s (card=queued)", repo, number
        )
        return JSONResponse({"card": "queued"}, status_code=202)
    except Exception:  # noqa: BLE001 - 硬约束：issue 事件处理异常不得变 5xx
        logger.warning(
            "delivery webhook: issue_comment handling failed; ignored", exc_info=True
        )
        return JSONResponse({"status": "ignored"}, status_code=200)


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
