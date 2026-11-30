"""产品界面的只读路由：审批队列 / DeliveryRun / 证据链 / PR-CI。

全部为 GET；路径都在 ``/dashboard`` 前缀下，沿用 dashboard 既有 Basic 鉴权
（``app/middleware/auth.py`` 的 ``_DASH_PROTECTED_PREFIXES``）。本批不含任何
写审批动作——需要时重新冻结契约。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse

from app.rendering.dashboard_html import render_shell
from app.rendering.product_html import (
    approvals_page,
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
from app.services import product_surface as service

router = APIRouter()


# ── JSON API（只读）─────────────────────────────────────────────────────


@router.get("/dashboard/api/product/approvals", response_model=ApprovalQueueResponse)
async def approvals_api() -> ApprovalQueueResponse:
    return ApprovalQueueResponse(**service.build_approval_queue())


@router.get("/dashboard/api/product/runs", response_model=RunListResponse)
async def runs_api() -> RunListResponse:
    return RunListResponse(**service.build_run_list())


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


# ── HTML 页面（服务端渲染）────────────────────────────────────────────


@router.get("/dashboard/product/approvals", response_class=HTMLResponse)
async def approvals_html() -> HTMLResponse:
    return render_shell(
        "审批队列",
        "product-approvals",
        "待推送 / 待合并审批与门禁状态",
        approvals_page(service.build_approval_queue()),
        active_key="approvals",
    )


@router.get("/dashboard/product/runs", response_class=HTMLResponse)
async def runs_html() -> HTMLResponse:
    return render_shell(
        "DeliveryRun",
        "product-runs",
        "运行详情、验证命令与审批时间线",
        runs_page(service.build_run_list()),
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
