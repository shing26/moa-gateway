"""审批执行面的纯校验/适配层（W-P2 契约 §3.3）。

这里只做三件事：

* 解析与校验两个 Web 写端点的请求体；
* 构造推送 decision payload / 合并响应映射；
* 计算 Q2-B 身份闸（复用 ``GITHUB_APPROVER_LOGINS``）。

所有副作用（读写 run 快照、Redis HITL、MergeStore、GitHub、审计）都在路由层
显式完成，本模块不 import FastAPI、不触碰领域层文件。
"""

from __future__ import annotations

from typing import Any

WEB_GATE = "web_token_github_allowlist"
WEB_CHANNEL = "web"
DECISION_VALUES = frozenset({"approve", "reject"})


def clean_reason(value: Any) -> str:
    """reason 统一 trim；返回空串表示 1..500 校验失败。"""
    if not isinstance(value, str):
        return ""
    return value.strip()


def valid_reason(reason: str) -> bool:
    return bool(reason) and len(reason) <= 500


def parse_push_body(body: Any) -> tuple[str, str, str] | None:
    """(hitl_id, decision, reason)；非法请求返回 None。"""
    if not isinstance(body, dict):
        return None
    hitl_id = body.get("hitl_id")
    decision = body.get("decision")
    reason = clean_reason(body.get("reason"))
    if not isinstance(hitl_id, str) or not hitl_id:
        return None
    # 允许 HITL key 中常见的 uuid hex / 安全字符，禁止路径穿越与分隔符。
    if not all(char.isascii() and (char.isalnum() or char in {"-", "_"}) for char in hitl_id):
        return None
    if decision not in ("approve", "reject") or not valid_reason(reason):
        return None
    return hitl_id, decision, reason


def parse_merge_body(body: Any) -> tuple[str, str, str] | None:
    """(decision, reason, head_sha)；非法请求返回 None。"""
    if not isinstance(body, dict):
        return None
    decision = body.get("decision")
    head_sha = body.get("head_sha")
    reason = body.get("reason")
    if decision not in ("approve", "reject") or not isinstance(head_sha, str) or not head_sha.strip():
        return None
    if not isinstance(reason, str):
        return None
    reason = reason.strip()
    if not valid_reason(reason):
        return None
    return decision, reason, head_sha.strip()


def identity_error(
    label: str,
    operator_login: str,
    *,
    github_approver_logins: tuple[str, ...],
) -> str:
    """Q2-B 身份闸：返回错误码，空串表示通过。

    ``operator_login`` 为空时无法证明 approver 不是运行发起人，fail-closed。
    """
    allowed = {item.lower() for item in github_approver_logins}
    if label.strip().lower() not in allowed:
        return "approver_not_allowlisted"
    login = (operator_login or "").strip()
    if not login:
        return "operator_unverified"
    if label.strip().lower() == login.lower():
        return "self_approval"
    return ""


def push_decision_payload(
    *,
    decision: str,
    approver: str,
    bundle_hash: str,
    reason: str,
) -> dict[str, object]:
    """与飞书回调同形状的 decision payload，channel 改 web（Q2-B）。"""
    return {
        "decision": decision,
        "approver": approver,
        "channel": "web",
        "identity_verified": False,
        "gate": WEB_GATE,
        "bundle_hash": bundle_hash,
        "reason": reason,
    }


def merge_outcome_map(
    *, decision: str, outcome_status: str, merged: bool
) -> tuple[int, str]:
    """Q4-A：把 MergeOutcome 映射为 (HTTP, error)。error 空串表示 200。"""
    if merged or outcome_status == "merged":
        return 200, ""
    if decision == "reject" and outcome_status == "rejected":
        return 200, ""
    if outcome_status in {"not_mergeable", "sha_mismatch", "forbidden", "refused"}:
        return 409, "merge_failed"
    return 502, "github_error"


__all__ = [
    "DECISION_VALUES",
    "WEB_CHANNEL",
    "WEB_GATE",
    "identity_error",
    "merge_outcome_map",
    "parse_merge_body",
    "parse_push_body",
    "push_decision_payload",
    "valid_reason",
]
