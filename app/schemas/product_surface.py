"""产品界面只读端点的响应模型。

字段形状与 ``app/services/product_surface.py`` 的聚合结果一一对应；缺失数据
统一是字符串 ``未记录`` / ``未采集``，不做可空数值填充。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class GateState(BaseModel):
    status: str
    label: str
    source: str


class GateSet(BaseModel):
    expiry: GateState
    allowlist: GateState
    self_approval: GateState


class MergeApprovalSummary(BaseModel):
    pr_number: int | None = None
    head_sha: str = ""
    state: str = ""
    ci_state: str = ""
    ci_failing: list[dict[str, Any]] = []
    bundle_hash: str = ""
    approver: str = ""
    merged_sha: str = ""
    failure_reason: str = ""


class ApprovalItem(BaseModel):
    run_id: str
    repo: str = ""
    state: str
    state_label: str
    approval_type: str
    approval_type_label: str
    bundle_hash: str
    pr_url: str = ""
    updated_at: str = ""
    push_hitl_id: str = ""
    expires_at: str = ""
    has_push_sidecar: bool = False
    merge: MergeApprovalSummary | None = None
    gate: GateSet


class ApprovalQueueResponse(BaseModel):
    items: list[ApprovalItem]
    count: int
    push_count: int = 0
    merge_count: int = 0
    source_note: str = ""


class RunSummary(BaseModel):
    run_id: str
    repo: str = ""
    title: str = ""
    state: str
    state_label: str
    bundle_hash: str = ""
    pr_url: str = ""
    updated_at: str = ""
    failure_code: str = ""
    retry_of: str = ""
    heartbeat_age_s: float | None = None
    liveness: str = "unknown"
    has_audit: bool = False


class RunListResponse(BaseModel):
    runs: list[RunSummary]
    count: int
    source_note: str = ""


class TimelineEntry(BaseModel):
    at: str = ""
    at_source: str = ""
    category: str = ""
    label: str
    detail: str = ""


class RunDetailResponse(BaseModel):
    run_id: str
    trace_id: str = ""
    repo: str = ""
    base_branch: str = ""
    branch: str = ""
    goal: str = ""
    title: str = ""
    state: str
    state_label: str
    topology: str = ""
    started_at: str = ""
    updated_at: str = ""
    bundle_hash: str = ""
    patch_hash: str = ""
    verification: dict[str, Any] | None = None
    push: dict[str, Any] | None = None
    merge: dict[str, Any] | None = None
    failure: dict[str, Any] | None = None
    usage: dict[str, Any] = {}
    attempts: list[dict[str, Any]] = []
    verifier_verdicts: list[dict[str, Any]] = []
    tool_calls: list[dict[str, Any]] = []
    tool_calls_note: str = ""
    timeline: list[TimelineEntry] = []
    sources: dict[str, str] = {}
    source_note: str = ""


class EvidenceFile(BaseModel):
    file: str
    state: str
    broken_line: int | None = None
    chained: int = 0
    source: str = ""


class EvidenceEvent(BaseModel):
    timestamp: str = ""
    agent_name: str = ""
    intent: str = ""
    guard_action: str = ""
    hitl_decision: str = ""
    channel: str = ""
    gate: str = ""
    decision: str = ""
    reason: str = ""
    approver: str = ""
    operator: str = ""
    message_id: str = ""
    event_id: str = ""
    bundle_hash: str = ""
    head_sha: str = ""


class EvidenceRunLink(BaseModel):
    run_id: str
    repo: str = ""
    state_label: str = ""


class EvidenceChainResponse(BaseModel):
    files: list[EvidenceFile] = []
    file_count: int = 0
    broken_files: int = 0
    events: list[EvidenceEvent] = []
    event_count: int = 0
    runs: list[EvidenceRunLink] = []
    run_count: int = 0
    verify_command: str = ""
    script: str = ""
    log_dir: str = ""
    source_note: str = ""


class PrCiItem(BaseModel):
    run_id: str
    repo: str = ""
    pr_number: int | None = None
    pr_url: str = ""
    head_sha: str = ""
    ci_state: str = ""
    ci_label: str = ""
    failing_checks: list[str] = []
    checks_label: str = ""
    merge_state: str = ""
    merge_state_label: str = ""
    approver: str = ""
    merged_sha: str = ""
    mergeable_label: str = ""
    state_label: str = ""
    source: str = ""


class PrCiResponse(BaseModel):
    items: list[PrCiItem] = []
    count: int = 0
    source_note: str = ""


class OpsSummaryResponse(BaseModel):
    """审批与交付运营中心聚合（§3.5）。嵌套结构以 dict 承载，缺失语义用 null。"""

    # ``schema`` 是契约字段名；用别名避免与 BaseModel.schema 同名触发 Pydantic 警告。
    model_config = {"populate_by_name": True}

    schema_version: int = Field(1, alias="schema")
    generated_at: str
    data_as_of: str | None = None
    window: dict[str, Any]
    source: dict[str, Any]
    pending: dict[str, Any]
    approval: dict[str, Any]
    runs: dict[str, Any]
    merge_approval: dict[str, Any]
    notes: list[str] = []
    bounds: dict[str, Any]


class OpsApprovalsResponse(BaseModel):
    """窗口内审批历史事件列表（§3.5 /approvals）。"""

    items: list[dict[str, Any]]
    count: int
    limit: int
    window: dict[str, Any]
    source_note: str = ""


class AbandonRequest(BaseModel):
    """放弃运行的请求体。操作者身份从请求头取，绝不从请求体取。"""

    reason: str


class AbandonResponse(BaseModel):
    """放弃运行的响应；不同 HTTP 状态对应不同字段组合。"""

    ok: bool
    already: bool = False
    state: str = ""
    run_id: str = ""
    merge_record: str = ""
    error: str = ""
    warning: str = ""
    message: str = ""


__all__ = [
    "AbandonRequest",
    "AbandonResponse",
    "ApprovalItem",
    "MergeApprovalSummary",
    "ApprovalQueueResponse",
    "EvidenceChainResponse",
    "EvidenceEvent",
    "EvidenceFile",
    "EvidenceRunLink",
    "GateSet",
    "GateState",
    "OpsApprovalsResponse",
    "OpsSummaryResponse",
    "PrCiItem",
    "PrCiResponse",
    "RunDetailResponse",
    "RunListResponse",
    "RunSummary",
    "TimelineEntry",
]
