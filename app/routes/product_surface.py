"""产品界面的路由：审批中心 / DeliveryRun / 证据链 / PR-CI。

本批在既有只读面之上新增：

* 两个只读聚合端点 ``GET /dashboard/api/product/ops/summary`` 与
  ``/ops/approvals``（口径见 ``app/services/approval_metrics.py``，契约 §3.4）；
* 唯一写端点 ``POST /dashboard/api/product/runs/{run_id}/abandon``（放弃运行，
  权限/幂等/锁/审计/失败映射见契约 §3.5 与 AC6–AC8）。

其余路由保持不变；``/dashboard`` 前缀沿用 Basic 鉴权（``app/middleware/auth.py``）。
"""

from __future__ import annotations

import hmac
import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from app.config import settings
from app.redact import redact
from app.rendering.dashboard_html import render_shell
from app.rendering.product_html import (
    approval_center_page,
    approval_error_page,
    evidence_page,
    not_found_page,
    pr_ci_page,
    run_detail_page,
    runs_page,
)
from app.schemas.product_surface import (
    ApprovalQueueResponse,
    EvidenceChainResponse,
    PrCiResponse,
    RunDetailResponse,
    RunListResponse,
)
from app.services import approval_metrics, product_surface as service
from apps.code_review_pipeline.delivery.abandon import abandon_run
from apps.code_review_pipeline.delivery.audit import WalDeliveryAudit
from apps.code_review_pipeline.delivery.lockfile import read_holder
from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore
from apps.code_review_pipeline.merge_store import PostgresMergeStore, build_merge_store

router = APIRouter()

_APPROVER_TOKEN_HEADER = "X-HITL-Approver-Token"
_ABANDONABLE_STATES = frozenset({"ready_for_push_approval", "awaiting_merge_approval"})
_WINDOWS = frozenset({"7d", "30d", "all"})


def _token_eq(supplied: str, expected: str) -> bool:
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def _bad_request(message: str) -> JSONResponse:
    return JSONResponse({"error": "invalid_request", "message": message}, status_code=400)


# ── JSON API（只读）─────────────────────────────────────────────────────


@router.get("/dashboard/api/product/approvals", response_model=ApprovalQueueResponse)
async def approvals_api() -> ApprovalQueueResponse:
    return ApprovalQueueResponse(**service.build_approval_queue())


@router.get("/dashboard/api/product/runs", response_model=RunListResponse)
async def runs_api(
    state: str | None = None,
    failure_code: str | None = None,
    window: str = "all",
    retry_only: bool = False,
) -> RunListResponse:
    return RunListResponse(
        **service.build_run_list(
            state=state,
            failure_code=failure_code,
            window=window,
            retry_only=retry_only,
        )
    )


@router.get("/dashboard/api/product/runs/{run_id}", response_model=RunDetailResponse)
async def run_detail_api(run_id: str) -> RunDetailResponse:
    detail = service.build_run_detail(run_id)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"run not found: {run_id}")
    return RunDetailResponse(**detail)


@router.get("/dashboard/api/product/evidence", response_model=EvidenceChainResponse)
async def evidence_api() -> EvidenceChainResponse:
    return EvidenceChainResponse(**service.build_evidence_chain())


@router.get("/dashboard/api/product/pr-ci", response_model=PrCiResponse)
async def pr_ci_api() -> PrCiResponse:
    return PrCiResponse(**service.build_pr_ci())


@router.get("/dashboard/api/product/ops/summary")
async def ops_summary_api(window: str = "7d") -> JSONResponse:
    if window not in _WINDOWS:
        return _bad_request("window must be one of 7d|30d|all")
    data = service.build_ops_summary(window)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@router.get("/dashboard/api/product/ops/approvals")
async def ops_approvals_api(window: str = "7d", limit: str = "50") -> JSONResponse:
    if window not in _WINDOWS:
        return _bad_request("window must be one of 7d|30d|all")
    try:
        parsed_limit = int(limit)
    except ValueError:
        return _bad_request("limit must be an integer in 1..200")
    if not 1 <= parsed_limit <= 200:
        return _bad_request("limit must be in 1..200")
    data = service.build_ops_approvals(window, parsed_limit)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


# ── 写端点（本期唯一：放弃运行）───────────────────────────────────────


def _lock_path(directory: str, repo: str) -> Path:
    # 与 abandon.py 的 _lock_path 同一公式（apps/code_review_pipeline/delivery/abandon.py:85）。
    return Path(directory) / ".locks" / f"delivery-{repo.replace('/', '-')}.lock"


class _RouteAbandonAudit:
    """注入 abandon 审计的 route 适配器：补 action/route 来源，不修改领域 WAL。"""

    def __init__(self, route: str) -> None:
        self._route = route
        self._inner = WalDeliveryAudit()

    async def record(self, *, run, previous, current, detail) -> None:
        detail = {**detail, "action": "abandoned", "route": self._route}
        await self._inner.record(run=run, previous=previous, current=current, detail=detail)


def _build_abandon_merge_store():
    """有 PR 的 run 放弃时需要共享 MergeStore；内存实现（无 DSN）视为不可用。"""
    try:
        candidate = build_merge_store()
    except Exception:  # noqa: BLE001 - 拿不到共享存储时由 abandon_run 统一拒绝
        return None
    return candidate if isinstance(candidate, PostgresMergeStore) else None


def _abandon_response(outcome, *, holder=None, warning: str = "") -> tuple[int, dict]:
    code = outcome.exit_code
    if code == 0:
        body: dict = {"ok": True, "already": outcome.already, "state": "abandoned"}
        if outcome.run is not None:
            body["run_id"] = outcome.run.run_id
        if outcome.merge_record:
            body["merge_record"] = outcome.merge_record
        if warning:
            body["warning"] = warning
        return 200, body
    if code == 1:  # run 已终结、审计写入失败
        return 502, {
            "ok": False,
            "state_changed": True,
            "audit": "failed",
            "warning": outcome.reason,
        }
    if code == 3:  # 锁被持有：同进程并发请求 vs 外部活进程（契约 §3.5）
        same_process = (
            holder is not None
            and holder.pid is not None
            and holder.pid == os.getpid()
        )
        body = {
            "ok": False,
            "error": "lock_held" if same_process else "live_run",
            "message": outcome.reason,
        }
        if holder is not None:
            body["holder"] = {
                "pid": holder.pid,
                "started_at": holder.started_at,
                "host": holder.host,
            }
        return 409, body
    reason = outcome.reason or ""
    if reason.startswith("delivery run not found"):
        return 404, {"ok": False, "error": "not_found", "message": reason}
    if reason.startswith("run state is"):
        return 409, {"ok": False, "error": "state_refused", "message": reason}
    if "MergeStore" in reason or "共享 MergeStore" in reason:
        return 503, {"ok": False, "error": "merge_store_unavailable", "message": reason}
    if "failed to supersede" in reason:
        return 502, {"ok": False, "error": "supersede_failed", "message": reason}
    if "failed to write" in reason:
        return 502, {
            "ok": False,
            "error": "write_failed",
            "state_changed": False,
            "message": reason,
        }
    return 409, {"ok": False, "error": "refused", "message": reason}


@router.post("/dashboard/api/product/runs/{run_id}/abandon")
async def abandon_api(run_id: str, request: Request) -> JSONResponse:
    # 独立审批人令牌闸（fail-closed）：在解析请求体、读取或消耗任何记录之前。
    # GATEWAY_ALLOW_INSECURE 不绕过（与 app/routes/chat.py 同一姿势）。
    expected_token = settings.hitl_web_approver_token
    if not expected_token:
        return JSONResponse(
            {"error": "web_approver_not_configured", "message": "Web 审批未配置"},
            status_code=503,
        )
    supplied_token = request.headers.get(_APPROVER_TOKEN_HEADER, "")
    if not supplied_token or not _token_eq(supplied_token, expected_token):
        return JSONResponse(
            {"error": "unauthorized", "message": "审批令牌无效"},
            status_code=403,
        )
    operator = settings.hitl_web_approver_label

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - 非法 JSON 一律 400
        return _bad_request("request body must be JSON")
    if not isinstance(body, dict):
        return _bad_request("request body must be a JSON object")
    reason = str(body.get("reason") or "").strip()
    if not reason or len(reason) > 500:
        return _bad_request("reason is required and must be 1..500 characters")

    store = DeliveryRunStore(settings.delivery_run_record_dir)
    try:
        run = store.load(run_id)
    except FileNotFoundError:
        return JSONResponse(
            {"ok": False, "error": "not_found", "message": f"delivery run not found: {run_id}"},
            status_code=404,
        )
    except ValueError as exc:
        return JSONResponse(
            {"ok": False, "error": "invalid_run", "message": str(exc)},
            status_code=400,
        )

    lock_path = _lock_path(settings.delivery_run_record_dir, run.request.repo)
    lock_existed = lock_path.exists()
    holder = read_holder(lock_path)
    merge_store = _build_abandon_merge_store()
    audit = _RouteAbandonAudit(route=f"POST /dashboard/api/product/runs/{run_id}/abandon")
    outcome = await abandon_run(
        run_id,
        store=store,
        merge_store=merge_store,
        settings=settings,
        reason=reason,
        operator=operator,
        audit=audit,
    )
    warning = ""
    if outcome.exit_code == 0 and not outcome.already and lock_existed:
        warning = "replaced stale delivery lock"
        if holder is not None:
            warning += (
                f" (old pid={holder.pid} started_at={holder.started_at}"
                f" host={holder.host})"
            )
    status_code, payload = _abandon_response(outcome, holder=holder, warning=warning)
    return JSONResponse(payload, status_code=status_code, headers={"Cache-Control": "no-store"})


# ── HTML 页面（服务端渲染）────────────────────────────────────────────


def _pending_liveness(item: dict) -> str:
    return approval_metrics.heartbeat_liveness(
        settings.delivery_run_record_dir,
        item["run_id"],
        interval_s=service.heartbeat_interval_s(),
    )


@router.get("/dashboard/product/approvals", response_class=HTMLResponse)
async def approvals_html(window: str = "7d") -> HTMLResponse:
    if window not in _WINDOWS:
        window = "7d"
    try:
        summary = service.build_ops_summary(window)
        history = service.build_ops_approvals(window, 50)
        queue = service.build_approval_queue()
    except Exception as exc:  # noqa: BLE001 - 未预期异常渲染独立错误区块，不冒充空态
        return render_shell(
            "审批中心",
            "product-approvals",
            "审批需求、结果、时延与交付运行台账",
            approval_error_page(type(exc).__name__, redact(str(exc)), window=window),
            active_key="approvals",
        )
    for item in queue["items"]:
        item["liveness"] = _pending_liveness(item)
        item["abandonable"] = item["state"] in _ABANDONABLE_STATES
    return render_shell(
        "审批中心",
        "product-approvals",
        "审批需求、结果、时延与交付运行台账",
        approval_center_page(summary, history, queue, window=window),
        active_key="approvals",
    )


@router.get("/dashboard/product/runs", response_class=HTMLResponse)
async def runs_html(
    state: str | None = None,
    failure_code: str | None = None,
    window: str = "all",
    retry_only: bool = False,
) -> HTMLResponse:
    data = service.build_run_list(
        state=state,
        failure_code=failure_code,
        window=window,
        retry_only=retry_only,
    )
    filters = {
        "state": state or "",
        "failure_code": failure_code or "",
        "window": window if window in _WINDOWS else "all",
        "retry_only": retry_only,
    }
    return render_shell(
        "DeliveryRun",
        "product-runs",
        "运行详情、验证命令与审批时间线",
        runs_page(data, filters=filters),
        active_key="runs",
    )


@router.get("/dashboard/product/runs/{run_id}", response_class=HTMLResponse)
async def run_detail_html(run_id: str) -> HTMLResponse:
    detail = service.build_run_detail(run_id)
    if detail is None:
        return render_shell(
            "未找到 Run Record",
            "product-run-detail",
            f"run_id={run_id}",
            not_found_page(run_id),
            active_key="runs",
        )
    return render_shell(
        f"Run {run_id}",
        "product-run-detail",
        "验证命令、审批时间线与字段来源",
        run_detail_page(detail),
        active_key="runs",
    )


@router.get("/dashboard/product/evidence", response_class=HTMLResponse)
async def evidence_html() -> HTMLResponse:
    return render_shell(
        "证据链",
        "product-evidence",
        "审计链校验、关键事件与 Run Record 链接",
        evidence_page(service.build_evidence_chain()),
        active_key="evidence",
    )


@router.get("/dashboard/product/pr-ci", response_class=HTMLResponse)
async def pr_ci_html() -> HTMLResponse:
    return render_shell(
        "PR/CI 状态",
        "product-pr-ci",
        "PR 链接、checks 与合并就绪度",
        pr_ci_page(service.build_pr_ci()),
        active_key="pr-ci",
    )


__all__ = ["router"]
