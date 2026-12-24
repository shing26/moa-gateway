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
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from app.config import settings
from app.middleware.request_logger import bind_trace, log_request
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
from app.services import approval_execution, approval_metrics, product_surface as service
from apps.code_review_pipeline.delivery.abandon import abandon_run
from apps.code_review_pipeline.delivery.audit import WalDeliveryAudit
from apps.code_review_pipeline.delivery.feishu_approval import (
    PUSH_APPROVAL_KIND,
    read_decision,
    shared_storage_available,
    write_decision,
)
from apps.code_review_pipeline.delivery.lockfile import read_holder
from apps.code_review_pipeline.delivery.push_approval_registry import list_pending
from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore
from apps.code_review_pipeline.merge_executor import MergeExecutor
from apps.code_review_pipeline.merge_state import InvalidMergeTransition, MergeState
from apps.code_review_pipeline.merge_store import (
    MergeNotFound,
    PostgresMergeStore,
    build_merge_store,
)
from apps.code_review_pipeline.routing.github_provider import build_github_client
from apps.code_review_pipeline import task_audit

logger = logging.getLogger("moa.routes.product_surface")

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


def _write_error(code: str, message: str, http_status: int, **extra: Any) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": code, "message": message, **extra},
        status_code=http_status,
        headers={"Cache-Control": "no-store"},
    )


def _token_gate(request: Request) -> JSONResponse | None:
    expected = settings.hitl_web_approver_token
    if not expected:
        return _write_error(
            "web_approver_not_configured", "Web 审批未配置", 503
        )
    supplied = request.headers.get(_APPROVER_TOKEN_HEADER, "")
    if not supplied or not _token_eq(supplied, expected):
        return _write_error("unauthorized", "审批令牌无效", 403)
    return None


async def _read_json_object(request: Request) -> dict | None:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - 非法 JSON 一律 400
        return None
    return body if isinstance(body, dict) else None


def _load_run_or_response(run_id: str):
    store = DeliveryRunStore(settings.delivery_run_record_dir)
    try:
        return store.load(run_id), None
    except FileNotFoundError:
        return None, _write_error("not_found", f"delivery run not found: {run_id}", 404)
    except (ValueError, KeyError) as exc:
        return None, _write_error("invalid_run", str(exc), 400)


def _sidecar_path(run_id: str, hitl_id: str) -> Path | None:
    """只读校验侧车文件名，避免 hitl_id 路径穿越。"""
    import re

    if not hitl_id or not re.fullmatch(r"[A-Za-z0-9._-]+", hitl_id):
        return None
    path = Path(settings.delivery_run_record_dir) / ".push-approvals" / f"{hitl_id}.json"
    try:
        records = list_pending(settings.delivery_run_record_dir)
    except OSError:
        return None
    if not any(str(item.get("hitl_id")) == hitl_id for item in records):
        return None
    return path if path.is_file() else None


async def _audit_push_web(
    request: Request,
    *,
    status_code: int,
    hitl: Any,
    payload: dict[str, Any] | None,
    guard_action: str,
    reason: str,
) -> None:
    bound = getattr(hitl, "trace_id", "") or ""
    if bound:
        bind_trace(bound)
    hitl_payload = dict(getattr(hitl, "delivery_payload", None) or {})
    out = dict(hitl_payload)
    if reason:
        out["reason"] = reason[:200]
    try:
        created_at = float(getattr(hitl, "created_at", 0) or 0)
        duration_ms = max(0.0, (time.time() - created_at) * 1000) if created_at else 0.0
    except (TypeError, ValueError):
        duration_ms = 0.0
    await log_request(
        request,
        status_code,
        0.0,
        session_id=getattr(hitl, "session_id", "") or "",
        agent_name=getattr(hitl, "agent_name", "") or "delivery_push_gate",
        intent=getattr(hitl, "intent", "") or "push_approval",
        guard_action=guard_action,
        input_text="",
        output_text=json.dumps(out, ensure_ascii=False)[:2000],
        hitl_decision=str((payload or {}).get("decision") or "error"),
        hitl_duration_ms=duration_ms,
        hitl_kind=getattr(hitl, "hitl_kind", "") or PUSH_APPROVAL_KIND,
        hitl_operator=settings.hitl_web_approver_label,
    )


@router.post("/dashboard/api/product/runs/{run_id}/push-decision")
async def push_decision_api(run_id: str, request: Request) -> JSONResponse:
    """Web 推送审批决定（W-P2 §3.3，Q2-B/Q3-A）。

    令牌闸在前；校验通过后用 ``pop_hitl`` 原子认领唯一入口。bundle 不符是
    唯一「认领后写 reject 再回 409」的策略性特例。
    """
    denied = _token_gate(request)
    if denied is not None:
        return denied
    body = await _read_json_object(request)
    if body is None:
        return _write_error("invalid_request", "request body must be a JSON object", 400)
    parsed_push = approval_execution.parse_push_body(body)
    if parsed_push is None:
        return _write_error(
            "invalid_request",
            "hitl_id/decision/reason are required; reason must be 1..500 characters",
            400,
        )
    hitl_id, decision, reason = parsed_push

    run, error = _load_run_or_response(run_id)
    if error is not None:
        return error

    sidecar = _sidecar_path(run_id, hitl_id)
    if sidecar is None:
        return _write_error("stale_pending", "推送审批侧车不存在或与 run 不匹配", 409)
    try:
        sidecar_data = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return _write_error("stale_pending", f"推送审批侧车不可读: {exc}", 409)
    if (
        str(sidecar_data.get("run_id") or "") != run_id
        or str(sidecar_data.get("state") or "") != "pending"
    ):
        return _write_error("stale_pending", "推送审批已失效", 409)
    try:
        expires_at = float(sidecar_data.get("expires_at") or 0)
    except (TypeError, ValueError):
        expires_at = 0.0
    if expires_at and time.time() >= expires_at:
        return _write_error("expired", "推送审批已过期", 410)

    session_store = getattr(request.app.state, "p2_session_store", None)
    if session_store is None:
        from app.deps import engine

        session_store = engine.session_store
    if not shared_storage_available(session_store):
        return _write_error("storage_unavailable", "共享审批存储不可用", 503)
    hitl = session_store.get_hitl(hitl_id)
    if hitl is None:
        existing = read_decision(session_store, hitl_id)
        if existing is not None:
            return _write_error(
                "already_decided",
                "该审批已处理",
                409,
                existing={
                    key: existing.get(key, "")
                    for key in ("decision", "approver", "channel", "gate")
                },
            )
        return _write_error("hitl_unavailable", "审批记录不存在或已处理", 409)
    if (
        getattr(hitl, "hitl_kind", "") != PUSH_APPROVAL_KIND
        or str(getattr(hitl, "trace_id", "") or "") != hitl_id
    ):
        return _write_error("stale_pending", "审批记录与侧车不匹配", 409)
    delivery = dict(getattr(hitl, "delivery_payload", None) or {})
    if str(delivery.get("run_id") or "") != run_id or not delivery.get("bundle_hash"):
        return _write_error("stale_pending", "审批载荷与 run 不匹配", 409)

    existing = read_decision(session_store, hitl_id)
    if existing is not None:
        return _write_error(
            "already_decided",
            "该审批已处理",
            409,
            existing={
                key: existing.get(key, "")
                for key in ("decision", "approver", "channel", "gate")
            },
        )

    policy_reject = ""
    current_hash = str(getattr(getattr(run, "bundle", None), "bundle_hash", "") or "")
    if current_hash != str(delivery.get("bundle_hash") or ""):
        policy_reject = "bundle_mismatch"

    label = settings.hitl_web_approver_label
    identity_code = approval_execution.identity_error(
        label,
        str(delivery.get("operator_login") or ""),
        github_approver_logins=settings.github_approver_logins,
    )
    if identity_code:
        messages = {
            "operator_unverified": "无法验证运行发起人（operator_login 缺失）",
            "approver_not_allowlisted": "Web 审批人不在 GITHUB_APPROVER_LOGINS 白名单",
            "self_approval": "不能批准自己发起的推送",
        }
        return _write_error(identity_code, messages[identity_code], 409 if identity_code != "approver_not_allowlisted" else 403)

    claimed = session_store.pop_hitl(hitl_id)
    if claimed is None:
        existing = read_decision(session_store, hitl_id)
        if existing is not None:
            return _write_error(
                "already_decided",
                "该审批已处理",
                409,
                existing={
                    key: existing.get(key, "")
                    for key in ("decision", "approver", "channel", "gate")
                },
            )
        return _write_error("already_claimed", "并发请求已认领该审批", 409)

    claimed_delivery = dict(getattr(claimed, "delivery_payload", None) or {})
    # 防御性复核：决定字段必须来自刚认领的同一对象（HITL 不可变，仅作防御）。
    if (
        str(claimed_delivery.get("run_id") or "") != run_id
        or not claimed_delivery.get("bundle_hash")
        or str(claimed_delivery.get("operator_login") or "")
        != str(delivery.get("operator_login") or "")
    ):
        return _write_error("stale_pending", "审批载荷在认领前后不一致", 409)
    if current_hash != str(claimed_delivery.get("bundle_hash") or ""):
        policy_reject = "bundle_mismatch"
    final_decision = "reject" if policy_reject else decision
    final_reason = policy_reject or reason
    payload = approval_execution.push_decision_payload(
        decision=final_decision,
        approver=label,
        bundle_hash=str(claimed_delivery.get("bundle_hash") or ""),
        reason=final_reason,
    )
    ttl_s = max(60, int(settings.feishu_push_approval_timeout_s) + 60)
    if not write_decision(session_store, hitl_id, payload, ttl_s=ttl_s):
        await _audit_push_web(
            request,
            status_code=503,
            hitl=claimed,
            payload=None,
            guard_action="push_approval_write_failed",
            reason=final_reason,
        )
        return _write_error("decision_write_failed", "审批决定写入失败", 503, claimed=True, written=False)

    if policy_reject:
        guard_action = "push_approval_web_bundle_mismatch"
        status_code = 409
    else:
        guard_action = f"push_approval_web_{decision}"
        status_code = 200
    await _audit_push_web(
        request,
        status_code=status_code,
        hitl=claimed,
        payload=payload,
        guard_action=guard_action,
        reason=final_reason,
    )
    if policy_reject:
        return _write_error("bundle_mismatch", "bundle 已变化，已写入拒绝决定", 409)
    return JSONResponse(
        {
            "ok": True,
            "decision": final_decision,
            "channel": "web",
            "gate": approval_execution.WEB_GATE,
            "run_id": run_id,
            "hitl_id": hitl_id,
        },
        status_code=200,
        headers={"Cache-Control": "no-store"},
    )


def _merge_identity_from_snapshot(run: Any) -> tuple[tuple[str, int, str], dict[str, Any]] | None:
    merge = getattr(run, "merge", None)
    if merge is None:
        return None
    identity = (str(merge.repo), int(merge.pr_number), str(merge.head_sha))
    summary = {
        "state": str(merge.state),
        "head_sha": str(merge.head_sha),
        "approver": str(merge.approver or ""),
        "merged_sha": str(merge.merged_sha or ""),
        "failure_reason": str(merge.failure_reason or ""),
    }
    return identity, summary


def _merge_record_summary(record: Any | None) -> dict[str, str]:
    if record is None:
        return {"state": "missing"}
    return {
        "state": str(getattr(record, "state", "") or "missing"),
        "approver": str(getattr(record, "approver", "") or ""),
        "merged_sha": str(getattr(record, "merged_sha", "") or ""),
        "failure_reason": str(getattr(record, "failure_reason", "") or ""),
    }


def _awaiting_duration_ms(record: Any | None) -> float:
    for transition in reversed(list(getattr(record, "transitions", ()) or ())):
        if str(transition.get("to") or "") == MergeState.AWAITING_APPROVAL.value:
            at = str(transition.get("at") or "")
            if not at:
                break
            from datetime import datetime

            try:
                moment = datetime.fromisoformat(at)
                return max(0.0, (datetime.now(moment.tzinfo) - moment).total_seconds() * 1000)
            except (TypeError, ValueError):
                break
    return 0.0


async def _audit_merge_web(
    request: Request,
    *,
    task_key: str,
    repo: str,
    decision: str,
    reason: str,
    status_code: int,
) -> None:
    bind_trace(task_key)
    # B3-a：reason 只进路由级 log_request 审计，不进 human_decision 行。
    await log_request(
        request,
        status_code,
        0.0,
        agent_name="human_decision_web_route",
        intent="merge_approval",
        guard_action=f"merge_approval_web_{decision}",
        input_text="",
        output_text=f"task_key={task_key}; reason={reason[:200]}",
        hitl_decision=decision,
        hitl_operator=settings.hitl_web_approver_label,
    )


@router.post("/dashboard/api/product/runs/{run_id}/merge-decision")
async def merge_decision_api(run_id: str, request: Request) -> JSONResponse:
    """Web 合并审批决定（W-P2 §3.3，Q2-B/Q4-A，B4 fail-closed）。"""
    denied = _token_gate(request)
    if denied is not None:
        return denied
    body = await _read_json_object(request)
    if body is None:
        return _write_error("invalid_request", "request body must be a JSON object", 400)
    parsed = approval_execution.parse_merge_body(body)
    if parsed is None:
        return _write_error(
            "invalid_request",
            "decision/reason/head_sha are required; reason must be 1..500 characters",
            400,
        )
    decision, reason, head_sha = parsed

    run, error = _load_run_or_response(run_id)
    if error is not None:
        return error
    parsed_identity = _merge_identity_from_snapshot(run)
    if parsed_identity is None:
        return _write_error("stale", "合并记录未同步", 409, state="missing")
    identity, snapshot = parsed_identity
    if snapshot["state"] != MergeState.AWAITING_APPROVAL.value:
        return _write_error("stale", "该合并审批已失效", 409, state=snapshot["state"])
    if head_sha != snapshot["head_sha"]:
        return _write_error(
            "stale_head_sha",
            "head_sha 与当前审批记录不一致",
            409,
            head_sha=snapshot["head_sha"],
            state=snapshot["state"],
        )

    # 共享 MergeStore：内存实现（无 DSN）fail-closed，测试可注入 Postgres 替身。
    from app.deps import merge_store as default_merge_store

    store = getattr(request.app.state, "p2_merge_store", default_merge_store)
    if not isinstance(store, PostgresMergeStore):
        return _write_error(
            "merge_store_unavailable", "共享 MergeStore 不可用", 503
        )
    record = store.get(identity)
    if record is None:
        return _write_error("stale", "合并记录不存在", 409, state="missing")
    if str(record.state) != MergeState.AWAITING_APPROVAL.value:
        return _write_error("stale", "该合并审批已失效", 409, state=str(record.state))
    if str(record.head_sha) != head_sha:
        return _write_error(
            "stale_head_sha",
            "head_sha 与当前审批记录不一致",
            409,
            head_sha=str(record.head_sha),
            state=str(record.state),
        )

    # Q2-B：合并预检另外读 PR 作者，禁止自审批；只读失败 fail-closed。
    github_factory = getattr(request.app.state, "p2_github_factory", build_github_client)
    try:
        github = github_factory()
    except Exception as exc:  # noqa: BLE001 - 无 token/配置缺失必须 503，不能进 executor
        return _write_error("github_not_configured", f"GitHub 客户端未配置: {exc}", 503)
    task_key = f"{identity[0]}#{identity[1]}@{identity[2]}"
    label = settings.hitl_web_approver_label
    allowed = {item.lower() for item in settings.github_approver_logins}
    if label.strip().lower() not in allowed:
        return _write_error(
            "approver_not_allowlisted",
            "Web 审批人不在 GITHUB_APPROVER_LOGINS 白名单",
            403,
        )
    try:
        from apps.code_review_pipeline.routing.github_client import GitHubRepo

        repo_obj = GitHubRepo.from_name(identity[0]) if hasattr(GitHubRepo, "from_name") else GitHubRepo(
            owner=identity[0].split("/")[0], name=identity[0].split("/", 1)[-1]
        )
        pr_info = await github.get_pr(repo_obj, identity[1])
        author = str((pr_info or {}).get("user", {}).get("login") or "")
    except Exception as exc:  # noqa: BLE001 - 读不到作者无法证明非自审批，fail-closed
        return _write_error(
            "operator_unverified", f"无法读取 PR 作者: {exc}", 409
        )
    if not author:
        return _write_error("operator_unverified", "PR 作者缺失，无法校验自审批", 409)
    if author.lower() == label.strip().lower():
        return _write_error("self_approval", "不能批准自己发起的合并", 409)

    executor_factory = getattr(
        request.app.state,
        "p2_merge_executor_factory",
        lambda store, github: MergeExecutor(
            store,
            github,
            run_store=DeliveryRunStore(settings.delivery_run_record_dir),
            audit=WalDeliveryAudit(),
        ),
    )
    executor = executor_factory(store, github)
    try:
        outcome = await executor.execute(task_key, decision, label)
    except (InvalidMergeTransition, MergeNotFound) as exc:
        state = getattr(getattr(exc, "state", None), "value", str(getattr(exc, "state", "missing")))
        summary = _merge_record_summary(store.get(identity))
        summary["state"] = state
        return _write_error("stale", "该合并审批已失效", 409, **summary)
    except Exception as exc:  # noqa: BLE001 - 已执行的异常不自动重试，不写审计
        logger.exception("merge decision execution failed: %s", exc)
        return _write_error(
            "merge_execution_failed", str(exc), 502, state=_merge_record_summary(store.get(identity))["state"]
        )

    authoritative = store.get(identity)
    duration_ms = _awaiting_duration_ms(record)
    audit_error = ""
    try:
        await task_audit.record_human_decision(
            task_id=task_key,
            repo=identity[0],
            operator=label,
            decision=decision,
            duration_ms=duration_ms,
            run_id=str(run.run_id),
            trace_id=str(run.trace_id),
            bundle_hash=str(getattr(record, "bundle_hash", "") or ""),
            identity_verified=False,
            channel="web",
        )
        await _audit_merge_web(
            request,
            task_key=task_key,
            repo=identity[0],
            decision=decision,
            reason=reason,
            status_code=200,
        )
    except Exception as exc:  # noqa: BLE001 - 审计失败不得假装成功、不得回滚远端写
        audit_error = str(exc)
        logger.exception("merge web audit failed: %s", audit_error)

    status_code, error_code = approval_execution.merge_outcome_map(
        decision=decision,
        outcome_status=str(getattr(outcome, "status", "") or ""),
        merged=bool(getattr(outcome, "merged", False)),
    )
    try:
        refreshed = DeliveryRunStore(settings.delivery_run_record_dir).load(run_id)
        run_state = getattr(getattr(refreshed, "state", None), "value", str(getattr(refreshed, "state", "")))
    except Exception:  # noqa: BLE001 - 快照回读是展示字段，失败不改变已执行结果
        run_state = ""
    body_out: dict[str, Any] = {
        "ok": status_code == 200 and not audit_error,
        "decision": decision,
        "status": getattr(outcome, "status", ""),
        "merge_state": _merge_record_summary(authoritative)["state"],
        "run_state": run_state,
        "sha": getattr(outcome, "sha", "") or "",
        "message": getattr(outcome, "message", "") or "",
    }
    if audit_error:
        return JSONResponse(
            {
                "ok": False,
                "error": "audit_failed",
                "state_changed": True,
                "warning": audit_error,
                "outcome": body_out,
            },
            status_code=502,
            headers={"Cache-Control": "no-store"},
        )
    if error_code:
        merged_body = {
            key: value for key, value in body_out.items() if key != "message"
        }
        return _write_error(
            error_code,
            body_out["message"] or "合并未完成",
            status_code,
            **merged_body,
        )
    return JSONResponse(body_out, status_code=200, headers={"Cache-Control": "no-store"})


# ── HTML 页面（服务端渲染）────────────────────────────────────────────


def _pending_liveness(item: dict) -> str:
    return approval_metrics.heartbeat_liveness(
        settings.delivery_run_record_dir,
        item["run_id"],
        interval_s=service.heartbeat_interval_s(),
    )


def _sidebar_pending_count() -> int | None:
    """侧栏审批角标：只读复用审批队列计数，失败时不影响主页面。"""
    try:
        return int(service.build_approval_queue().get("count", 0))
    except Exception:  # noqa: BLE001 - 角标是附属信息，不阻断页面
        return None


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
            "审批队列",
            "product-approvals",
            "待推送 / 待合并审批与门禁状态",
            approval_error_page(type(exc).__name__, redact(str(exc)), window=window),
            active_key="approvals",
        )
    for item in queue["items"]:
        item["liveness"] = _pending_liveness(item)
        item["abandonable"] = item["state"] in _ABANDONABLE_STATES
    queue["nav_pending_count"] = queue["count"]
    return render_shell(
        "审批队列",
        "product-approvals",
        "待推送 / 待合并审批与门禁状态",
        approval_center_page(summary, history, queue, window=window),
        active_key="approvals",
        nav_pending_count=queue["count"],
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
        nav_pending_count=_sidebar_pending_count(),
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
            back_link='<a class="btn btn-ghost btn-sm back-to-list" href="/dashboard/product/runs">← 返回列表</a>',
            nav_pending_count=_sidebar_pending_count(),
        )
    return render_shell(
        "DeliveryRun 详情",
        "product-run-detail",
        f"{run_id} · 运行详情、验证命令与审批时间线",
        run_detail_page(detail),
        active_key="runs",
        back_link='<a class="btn btn-ghost btn-sm back-to-list" href="/dashboard/product/runs">← 返回列表</a>',
        nav_pending_count=_sidebar_pending_count(),
    )


@router.get("/dashboard/product/evidence", response_class=HTMLResponse)
async def evidence_html() -> HTMLResponse:
    return render_shell(
        "证据链",
        "product-evidence",
        "审计链校验、关键事件与 Run Record 链接",
        evidence_page(service.build_evidence_chain()),
        active_key="evidence",
        nav_pending_count=_sidebar_pending_count(),
    )


@router.get("/dashboard/product/pr-ci", response_class=HTMLResponse)
async def pr_ci_html() -> HTMLResponse:
    return render_shell(
        "PR/CI 状态",
        "product-pr-ci",
        "PR 链接、checks 与合并就绪度",
        pr_ci_page(service.build_pr_ci()),
        active_key="pr-ci",
        nav_pending_count=_sidebar_pending_count(),
    )


__all__ = ["router"]
