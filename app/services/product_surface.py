"""产品界面的只读聚合层：审批队列 / DeliveryRun / 证据链 / PR-CI。

本模块只读取既有落盘数据，不写任何状态、不调用 GitHub、不碰审批状态机：

* DeliveryRun 快照：``settings.delivery_run_record_dir`` 下 ``<run_id>.json``，
  与 ``DeliveryRunStore`` 写出的文件同源；
* 推送审批侧车：``<dir>/.push-approvals/<hitl_id>.json``（``push_approval_registry``）；
* 审计链：``settings.log_dir`` 下的 ``audit-*.jsonl``，校验复用
  ``app.audit.wal.verify_audit_dir``；
* 门禁状态：只读 ``settings`` 上的既有配置；唯一例外是心跳间隔
  ``DELIVERY_HEARTBEAT_S``（交付域用同名环境变量，``settings`` 未暴露）。

缺字段一律如实返回 ``未记录`` / ``未采集``，绝不补默认值或编造指标。
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.audit.wal import verify_audit_dir
from app.config import settings
from app.middleware.auth import insecure_mode_enabled
from app.redact import redact, redact_value
from app.services import approval_metrics
from app.services.audit_stats import load_audit_entries
from apps.code_review_pipeline.delivery.heartbeat import read_age_s
from apps.code_review_pipeline.delivery.push_approval_registry import list_pending

MISSING = "未记录"
UNCOLLECTED = "未采集"

#: 过程时间线四段类别（任务/规划 → 工具调用 → 验证 → 审批）。
CATEGORY_PLAN = "任务/规划"
CATEGORY_TOOL = "工具调用"
CATEGORY_VERIFY = "验证"
CATEGORY_APPROVAL = "审批"

#: Run Record 没有逐 step 的绝对时间；缺时间时沿用同一条诚实标注。
TOOL_CALL_TIME_SOURCE = "时间未记录（Run Record 无逐条工具调用时间）"

_LIFECYCLE_ACTION_LABELS: dict[str, str] = {
    "created": "运行已创建",
    "awaiting_push_approval": "推送审批门 · 等待人工审批",
    "approved": "推送审批门 · 已批准",
    "approval_rejected": "推送审批门 · 已拒绝",
    "stale_push_approval_expired": "推送审批门 · 已过期",
    "abandoned": "运行 · 已放弃",
    "done": "流程完成",
    "failure": "运行失败",
}

PENDING_STATES: dict[str, str] = {
    "ready_for_push_approval": "push",
    "awaiting_merge_approval": "merge",
}

STATE_LABELS: dict[str, str] = {
    "preparing": "准备中",
    "implementing": "实现中",
    "checking": "验证中",
    "verifier_review": "验证方复核",
    "revising": "修订中",
    "ready_for_push_approval": "待推送审批",
    "pushing": "推送中",
    "waiting_ci": "等待 CI",
    "awaiting_merge_approval": "待合并审批",
    "merging": "合并中",
    "merged": "已合并",
    "rejected": "已拒绝",
    "needs_human": "需人工处理",
    "budget_exhausted": "预算耗尽",
    "failed": "失败",
    "abandoned": "已放弃",
}

MERGE_STATE_LABELS: dict[str, str] = {
    "watching": "等待 CI",
    "ci_failed": "CI 失败",
    "awaiting_approval": "待合并审批",
    "merging": "合并中",
    "merged": "已合并",
    "rejected": "已拒绝",
    "failed": "合并失败",
    "superseded": "已被取代",
}

CI_LABELS: dict[str, str] = {
    "success": "通过",
    "failure": "失败",
    "pending": "进行中",
    "none": "无检查项",
}

_APPROVAL_TYPE_LABELS = {"push": "推送审批", "merge": "合并审批"}


def _state_label(state: str) -> str:
    return STATE_LABELS.get(state, state or "未知")


def _record_dir() -> Path:
    return Path(settings.delivery_run_record_dir)


def heartbeat_interval_s() -> float:
    """交付心跳间隔（秒）：``DELIVERY_HEARTBEAT_S``，非法/缺失回退 30s。"""
    return approval_metrics.heartbeat_interval_seconds(
        os.environ.get("DELIVERY_HEARTBEAT_S")
    )


def _load_payloads() -> tuple[list[dict[str, Any]], str]:
    """读取 run 快照；目录缺失/为空时返回 ``未采集`` 说明而不是抛错。"""
    root = _record_dir()
    if not root.is_dir():
        return [], f"{UNCOLLECTED}：Run 记录目录不存在（{root}）"
    payloads: list[dict[str, Any]] = []
    try:
        paths = sorted(root.glob("*.json"))
    except OSError as exc:  # 读取失败按未采集处理，不让页面 500
        return [], f"{UNCOLLECTED}：读取 Run 记录目录失败（{exc}）"
    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict) and str(payload.get("state") or "").strip():
            payloads.append(payload)
    if not payloads:
        return [], f"{UNCOLLECTED}：{root} 下没有可解析的 Run 记录"
    return payloads, ""


def _repo(payload: dict[str, Any]) -> str:
    request = payload.get("request")
    if isinstance(request, dict):
        return str(request.get("repo") or "")
    return ""


def _bundle_hash(payload: dict[str, Any]) -> str:
    bundle = payload.get("bundle")
    if isinstance(bundle, dict):
        value = bundle.get("bundle_hash") or bundle.get("patch_hash")
        if value:
            return str(value)
    merge = payload.get("merge")
    if isinstance(merge, dict) and merge.get("bundle_hash"):
        return str(merge["bundle_hash"])
    return ""


def _patch_hash(payload: dict[str, Any]) -> str:
    bundle = payload.get("bundle")
    if isinstance(bundle, dict) and bundle.get("patch_hash"):
        return str(bundle["patch_hash"])
    return ""


def _pull_request(payload: dict[str, Any]) -> dict[str, Any]:
    push = payload.get("push")
    if isinstance(push, dict):
        pull_request = push.get("pull_request")
        if isinstance(pull_request, dict):
            return pull_request
    return {}


def _pr_url(payload: dict[str, Any]) -> str:
    return str(_pull_request(payload).get("url") or "")


def _updated_at(payload: dict[str, Any]) -> str:
    return str(payload.get("updated_at") or "")


def _sorted_payloads() -> tuple[list[dict[str, Any]], str]:
    payloads, note = _load_payloads()
    payloads.sort(key=lambda p: _updated_at(p), reverse=True)
    return payloads, note


def _push_sidecars() -> dict[str, dict[str, Any]]:
    """按 run_id 索引推送审批侧车；读不到就是空表（页面按未记录处理）。"""
    try:
        records = list_pending(settings.delivery_run_record_dir)
    except OSError:  # 侧车目录读不动就按未记录处理，不让页面 500
        return {}
    indexed: dict[str, dict[str, Any]] = {}
    for record in records:
        run_id = str(record.get("run_id") or "")
        if run_id:
            indexed[run_id] = record
    return indexed


def _fmt_epoch(value: Any) -> str:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return ""
    try:
        return datetime.fromtimestamp(seconds, tz=UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return ""


def _allowlist_gate() -> dict[str, str]:
    insecure = insecure_mode_enabled(settings.gateway_allow_insecure)
    if settings.hitl_approver_ids:
        return {
            "status": "configured",
            "label": f"已配置（{len(settings.hitl_approver_ids)} 人）",
            "source": "settings.hitl_approver_ids（HITL_APPROVER_IDS）",
        }
    if insecure:
        return {
            "status": "insecure",
            "label": "未配置 · insecure 放行",
            "source": "settings.hitl_approver_ids 为空且 GATEWAY_ALLOW_INSECURE 开启",
        }
    return {
        "status": "fail_closed",
        "label": "未配置 · 默认拒绝",
        "source": "settings.hitl_approver_ids 为空且非 insecure",
    }


def _self_approval_gate() -> dict[str, str]:
    insecure = insecure_mode_enabled(settings.gateway_allow_insecure)
    if settings.feishu_operator_open_id:
        return {
            "status": "verifiable",
            "label": "可校验（approver ≠ operator）",
            "source": "settings.feishu_operator_open_id（FEISHU_OPERATOR_OPEN_ID）",
        }
    if insecure:
        return {
            "status": "insecure",
            "label": "无法校验 · insecure 放行",
            "source": "FEISHU_OPERATOR_OPEN_ID 未配置且 GATEWAY_ALLOW_INSECURE 开启",
        }
    return {
        "status": "fail_closed",
        "label": "无法校验 · 默认拒绝",
        "source": "FEISHU_OPERATOR_OPEN_ID 未配置且非 insecure",
    }


def _expiry_gate(
    approval_type: str,
    sidecar: dict[str, Any] | None,
    *,
    now: float,
) -> dict[str, str]:
    source = "delivery_run_store（无有效期字段）"
    if approval_type == "push" and sidecar:
        expires_at = _fmt_epoch(sidecar.get("expires_at"))
        if expires_at:
            try:
                expired = now >= float(sidecar.get("expires_at"))
            except (TypeError, ValueError):
                expired = False
            return {
                "status": "expired" if expired else "valid",
                "label": ("已过期 · " if expired else "有效至 ") + expires_at,
                "source": ".push-approvals 侧车 expires_at",
            }
        return {
            "status": "not_recorded",
            "label": f"{MISSING}（侧车缺少时间戳）",
            "source": ".push-approvals 侧车",
        }
    if approval_type == "merge":
        source = "delivery_run_store（合并审批无有效期字段）"
    return {"status": "not_recorded", "label": MISSING, "source": source}


def _merge_summary(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Run 快照中的 merge 只读摘要（缺字段为 null 或空串，不编造）。"""
    merge = payload.get("merge")
    if not isinstance(merge, dict):
        return None
    return {
        "pr_number": merge.get("pr_number"),
        "head_sha": str(merge.get("head_sha") or ""),
        "state": str(merge.get("state") or ""),
        "ci_state": str(merge.get("ci_state") or ""),
        "ci_failing": [
            {"name": str(item.get("name") or "")}
            for item in (merge.get("ci_failing") or [])
            if isinstance(item, dict)
        ],
        "bundle_hash": str(merge.get("bundle_hash") or ""),
        "approver": str(merge.get("approver") or ""),
        "merged_sha": str(merge.get("merged_sha") or ""),
        "failure_reason": str(merge.get("failure_reason") or ""),
    }


def build_approval_queue(*, now: float | None = None) -> dict[str, Any]:
    """待推送 / 待合并审批队列，全部字段来自 run 快照与门禁配置。"""
    moment = time.time() if now is None else float(now)
    payloads, note = _sorted_payloads()
    sidecars = _push_sidecars()
    allowlist = _allowlist_gate()
    self_approval = _self_approval_gate()
    items: list[dict[str, Any]] = []
    for payload in payloads:
        state = str(payload.get("state") or "")
        approval_type = PENDING_STATES.get(state)
        if approval_type is None:
            continue
        run_id = str(payload.get("run_id") or "")
        items.append(
            {
                "run_id": run_id,
                "repo": _repo(payload),
                "state": state,
                "state_label": _state_label(state),
                "approval_type": approval_type,
                "approval_type_label": _APPROVAL_TYPE_LABELS[approval_type],
                "bundle_hash": _bundle_hash(payload) or MISSING,
                "pr_url": _pr_url(payload),
                "branch": _branch(payload),
                "updated_at": _updated_at(payload),
                "push_hitl_id": str(
                    (sidecars.get(run_id) or {}).get("hitl_id") or ""
                ),
                "expires_at": str(
                    (sidecars.get(run_id) or {}).get("expires_at") or ""
                ),
                "has_push_sidecar": run_id in sidecars,
                "merge": _merge_summary(payload),
                "self_approval_blocked": _self_approval_blocked(payload),
                "verification": (
                    redact_value(payload.get("verification"))
                    if isinstance(payload.get("verification"), dict)
                    else None
                ),
                "evidence_count": (
                    1
                    + int(isinstance(payload.get("verification"), dict))
                    + int(bool(_tool_calls(payload)))
                    + int(isinstance(payload.get("merge"), dict))
                ),
                "gate": {
                    "expiry": _expiry_gate(
                        approval_type, sidecars.get(run_id), now=moment
                    ),
                    "allowlist": dict(allowlist),
                    "self_approval": dict(self_approval),
                },
            }
        )
    return {
        "items": items,
        "count": len(items),
        "push_count": sum(1 for item in items if item["approval_type"] == "push"),
        "merge_count": sum(1 for item in items if item["approval_type"] == "merge"),
        "source_note": note,
    }


def build_run_list(
    *,
    state: str | None = None,
    failure_code: str | None = None,
    window: str = "all",
    retry_only: bool = False,
) -> dict[str, Any]:
    payloads, note = _sorted_payloads()
    states = {item for item in (state or "").split(",") if item.strip()}
    failure_filter = (failure_code or "").strip() or None
    try:
        window_key = approval_metrics.parse_window(window)
    except ValueError:
        window_key = "all"
    start, end = approval_metrics.window_bounds(window_key, datetime.now(UTC))
    audit_run_ids = _audit_run_ids()
    runs: list[dict[str, Any]] = []
    for payload in payloads:
        run_state = str(payload.get("state") or "")
        if states and run_state not in states:
            continue
        code = _failure_code(payload)
        if failure_filter and code != failure_filter:
            continue
        started = approval_metrics.parse_datetime(payload.get("started_at"))
        if started is not None and (start is not None and (started < start or started >= end)):
            continue
        source_ref = _source_ref(payload)
        if retry_only and not source_ref.startswith("retry:"):
            continue
        run_id = str(payload.get("run_id") or "")
        heartbeat_path = _record_dir() / f"{run_id}.heartbeat"
        age = read_age_s(heartbeat_path)
        liveness = approval_metrics.heartbeat_liveness(
            settings.delivery_run_record_dir,
            run_id,
            interval_s=heartbeat_interval_s(),
        )
        runs.append(
            {
                "run_id": run_id,
                "repo": _repo(payload),
                "title": _title(payload),
                "state": run_state,
                "state_label": _state_label(run_state),
                "bundle_hash": _bundle_hash(payload) or MISSING,
                "pr_url": _pr_url(payload),
                "updated_at": _updated_at(payload),
                "failure_code": code or MISSING,
                "retry_of": source_ref[len("retry:"):] if source_ref.startswith("retry:") else "",
                "heartbeat_age_s": round(age, 1) if age is not None else None,
                "liveness": liveness,
                "has_audit": run_id in audit_run_ids,
                "branch": _branch(payload),
                "verification": redact_value(payload.get("verification"))
                if isinstance(payload.get("verification"), dict)
                else None,
                "evidence_count": (
                    1
                    + int(isinstance(payload.get("verification"), dict))
                    + int(bool(_tool_calls(payload)))
                    + int(isinstance(payload.get("merge"), dict))
                ),
                "self_approval_blocked": _self_approval_blocked(payload),
            }
        )
    return {"runs": runs, "count": len(runs), "source_note": note}


def _self_approval_blocked(payload: dict[str, Any]) -> bool:
    """只读判断运行发起者与当前配置的 Web 审批人是否相同；缺字段时如实为 False。"""
    label = str(settings.hitl_web_approver_label or "").strip().lower()
    if not label:
        return False
    request = payload.get("request") if isinstance(payload.get("request"), dict) else {}
    candidates = [
        str(payload.get("operator_login") or ""),
        str(request.get("operator_login") or ""),
    ]
    delivery = payload.get("delivery")
    if isinstance(delivery, dict):
        candidates.append(str(delivery.get("operator_login") or ""))
    return any(item.strip().lower() == label for item in candidates if item)


def _source_ref(payload: dict[str, Any]) -> str:
    request = payload.get("request")
    if isinstance(request, dict):
        value = request.get("source_ref")
        if isinstance(value, str):
            return value
    return ""


def _failure_code(payload: dict[str, Any]) -> str | None:
    failure = payload.get("failure")
    if not isinstance(failure, dict):
        return None
    code = failure.get("code")
    return code if isinstance(code, str) and code.strip() else None


def _audit_run_ids() -> set[str]:
    """所有审计条目里出现过的 run_id；用于台账页的 has_audit 标记。"""
    read = approval_metrics.read_audit_dir(settings.log_dir)
    run_ids: set[str] = set()
    for entry in read["entries"]:
        run_id = entry.get("run_id")
        if isinstance(run_id, str) and run_id.strip():
            run_ids.add(run_id)
    return run_ids


def _title(payload: dict[str, Any]) -> str:
    request = payload.get("request")
    if isinstance(request, dict):
        return str(request.get("title") or "")
    return ""


def _goal(payload: dict[str, Any]) -> str:
    request = payload.get("request")
    if isinstance(request, dict):
        return str(request.get("goal") or "")
    return ""


def _tool_calls(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """把 ``attempts[].steps`` 映射成工具调用清单；展示前先经 ``app.redact``。"""
    calls: list[dict[str, Any]] = []
    attempts = payload.get("attempts")
    if not isinstance(attempts, (list, tuple)):
        return calls
    for attempt_no, attempt in enumerate(attempts, start=1):
        if not isinstance(attempt, dict):
            continue
        steps = attempt.get("steps")
        if not isinstance(steps, (list, tuple)):
            continue
        for step in steps:
            if not isinstance(step, dict):
                continue
            raw_arguments = step.get("arguments")
            arguments = (
                redact_value(raw_arguments)
                if isinstance(raw_arguments, dict)
                else {}
            )
            raw_observation = step.get("observation")
            observation = redact(
                raw_observation
                if isinstance(raw_observation, str)
                else ("" if raw_observation is None else str(raw_observation))
            )
            calls.append(
                {
                    "attempt_index": attempt_no,
                    "attempt_role": str(attempt.get("role") or ""),
                    "index": step.get("index"),
                    "action": str(step.get("action") or ""),
                    "tool": str(step.get("tool") or ""),
                    "arguments": arguments,
                    "observation": observation,
                    "outcome": str(step.get("outcome") or ""),
                    "elapsed_ms": step.get("elapsed_ms"),
                    "at": "",
                    "at_source": TOOL_CALL_TIME_SOURCE,
                }
            )
    return calls


def _lifecycle_events(run_id: str) -> list[dict[str, Any]]:
    """只读读取该 run 的 ``delivery_lifecycle`` 审计事件（经 W-P1 只读函数）。"""
    if not run_id:
        return []
    read = approval_metrics.read_audit_dir(settings.log_dir)
    events: list[dict[str, Any]] = []
    for entry in read.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("agent_name") != "delivery_lifecycle":
            continue
        if str(entry.get("run_id") or "") != run_id:
            continue
        events.append(entry)
    events.sort(key=lambda item: str(item.get("timestamp") or ""))
    return events


def _lifecycle_category(action: str, to_state: str) -> str:
    if action == "created" or to_state == "preparing":
        return CATEGORY_PLAN
    if to_state in {"implementing", "revising"}:
        return CATEGORY_TOOL
    if to_state in {"checking", "verifier_review"}:
        return CATEGORY_VERIFY
    return CATEGORY_APPROVAL


def _lifecycle_entry(entry: dict[str, Any]) -> dict[str, str]:
    action = str(entry.get("action") or "")
    to_state = str(entry.get("to_state") or "")
    from_state = str(entry.get("from_state") or "")
    label = _LIFECYCLE_ACTION_LABELS.get(action, f"审计 · {action or '未记录'}")
    parts: list[str] = []
    if from_state or to_state:
        parts.append(f"{from_state or '—'} → {to_state or '—'}")
    for key in (
        "approver",
        "channel",
        "identity_verified",
        "operator_login",
        "operator",
        "gate",
        "message",
        "code",
    ):
        value = entry.get(key)
        if value not in (None, ""):
            parts.append(f"{key}={value}")
    at = str(entry.get("timestamp") or "")
    return {
        "at": at,
        "at_source": (
            "audit delivery_lifecycle.timestamp"
            if at
            else "时间未记录（audit delivery_lifecycle 无时间戳）"
        ),
        "category": _lifecycle_category(action, to_state),
        "label": redact(label),
        "detail": redact(" · ".join(parts)),
    }


def _timeline(
    payload: dict[str, Any],
    sidecar: dict[str, Any] | None,
    state: str,
    *,
    tool_calls: list[dict[str, Any]] | None = None,
    audit_events: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """按已知时间点重建四段过程时间线；缺时间的条目如实标注来源。

    四段顺序固定为 任务/规划 → 工具调用 → 验证 → 审批。``attempts[].steps``
    没有逐 step 绝对时间，只能写顺序/elapsed_ms；审批事件来自 Run Record 既有
    字段与 ``delivery_lifecycle`` 审计（时间戳以审计记录为准）。
    """
    calls = tool_calls if tool_calls is not None else _tool_calls(payload)
    events = (
        audit_events
        if audit_events is not None
        else _lifecycle_events(str(payload.get("run_id") or ""))
    )
    by_category: dict[str, list[dict[str, str]]] = {
        CATEGORY_PLAN: [],
        CATEGORY_TOOL: [],
        CATEGORY_VERIFY: [],
        CATEGORY_APPROVAL: [],
    }
    for event in events:
        if not isinstance(event, dict):
            continue
        entry = _lifecycle_entry(event)
        by_category.setdefault(entry["category"], []).append(entry)

    timeline: list[dict[str, str]] = []
    # ── 任务/规划 ───────────────────────────────────────────────────
    started = str(payload.get("started_at") or "")
    timeline.append(
        {
            "at": started,
            "at_source": "run.started_at" if started else "时间未记录",
            "category": CATEGORY_PLAN,
            "label": "开始",
            "detail": f"{_repo(payload)} · {_branch(payload)}",
        }
    )
    goal = _goal(payload)
    if goal:
        timeline.append(
            {
                "at": "",
                "at_source": "时间未记录（Run Record 无任务提交时间）",
                "category": CATEGORY_PLAN,
                "label": "任务目标",
                "detail": redact(goal),
            }
        )
    attempts = payload.get("attempts")
    if isinstance(attempts, (list, tuple)):
        for attempt_no, attempt in enumerate(attempts, start=1):
            if not isinstance(attempt, dict):
                continue
            status = str(attempt.get("status") or "") or "未记录"
            detail = " · ".join(
                part
                for part in (
                    str(attempt.get("role") or ""),
                    str(attempt.get("summary") or ""),
                    str(attempt.get("stop_reason") or ""),
                )
                if part
            )
            timeline.append(
                {
                    "at": "",
                    "at_source": "时间未记录（Run Record 无逐次尝试时间）",
                    "category": CATEGORY_PLAN,
                    "label": f"实现尝试 #{attempt_no} · {status}",
                    "detail": redact(detail),
                }
            )
    timeline.extend(by_category[CATEGORY_PLAN])

    # ── 工具调用 ───────────────────────────────────────────────────
    if calls:
        tool_names = [
            str(call.get("tool") or "")
            for call in calls
            if call.get("action") == "call_tool" and call.get("tool")
        ]
        timeline.append(
            {
                "at": "",
                "at_source": TOOL_CALL_TIME_SOURCE,
                "category": CATEGORY_TOOL,
                "label": f"工具调用 · 共 {len(tool_names)} 步",
                "detail": redact(" → ".join(tool_names)) if tool_names else "未记录",
            }
        )
    timeline.extend(by_category[CATEGORY_TOOL])

    # ── 验证 ───────────────────────────────────────────────────────
    verification = payload.get("verification")
    if isinstance(verification, dict):
        exit_code = verification.get("exit_code")
        command = verification.get("command") or []
        command_text = " ".join(str(item) for item in command) if isinstance(command, list) else str(command)
        timeline.append(
            {
                "at": "",
                "at_source": "时间未记录（Run Record 无逐条验证时间）",
                "category": CATEGORY_VERIFY,
                "label": f"验证完成 · exit {exit_code}",
                "detail": redact(command_text),
            }
        )
    verdicts = payload.get("verifier_verdicts")
    if isinstance(verdicts, (list, tuple)):
        for verdict_no, verdict in enumerate(verdicts, start=1):
            if not isinstance(verdict, dict):
                continue
            decision = str(verdict.get("decision") or "") or "未记录"
            timeline.append(
                {
                    "at": "",
                    "at_source": "时间未记录（Run Record 无逐条验证时间）",
                    "category": CATEGORY_VERIFY,
                    "label": f"验证方判决 #{verdict_no} · {decision}",
                    "detail": redact(str(verdict.get("reason") or "")),
                }
            )
    timeline.extend(by_category[CATEGORY_VERIFY])

    # ── 审批 ───────────────────────────────────────────────────────
    merge = payload.get("merge")
    if isinstance(merge, dict):
        for transition in merge.get("transitions") or []:
            if not isinstance(transition, dict):
                continue
            at = str(transition.get("at") or "")
            timeline.append(
                {
                    "at": at,
                    "at_source": "merge.transitions[].at" if at else "时间未记录",
                    "category": CATEGORY_APPROVAL,
                    "label": f"合并通道 {transition.get('from', '')} → {transition.get('to', '')}",
                    "detail": redact(str(transition.get("action") or "")),
                }
            )
    if sidecar:
        created = _fmt_epoch(sidecar.get("created_at"))
        expires = _fmt_epoch(sidecar.get("expires_at"))
        if created:
            timeline.append(
                {
                    "at": created,
                    "at_source": ".push-approvals created_at",
                    "category": CATEGORY_APPROVAL,
                    "label": "推送审批卡已发出",
                    "detail": redact(str(sidecar.get("target") or "")),
                }
            )
        if expires:
            timeline.append(
                {
                    "at": expires,
                    "at_source": ".push-approvals expires_at",
                    "category": CATEGORY_APPROVAL,
                    "label": "推送审批有效期截止",
                    "detail": "",
                }
            )
    push = payload.get("push")
    if isinstance(push, dict):
        pull_request = push.get("pull_request")
        pr = pull_request if isinstance(pull_request, dict) else {}
        pr_parts: list[str] = []
        if pr.get("number") not in (None, ""):
            pr_parts.append(f"PR #{pr.get('number')}")
        if pr.get("url"):
            pr_parts.append(str(pr.get("url")))
        if push.get("branch"):
            pr_parts.append(f"branch={push.get('branch')}")
        if push.get("commit_sha"):
            pr_parts.append(f"commit={push.get('commit_sha')}")
        timeline.append(
            {
                "at": "",
                "at_source": "时间未记录（Run Record 无逐条推送时间）",
                "category": CATEGORY_APPROVAL,
                "label": "开 PR（受治管线步骤，非模型工具调用）",
                "detail": redact(" · ".join(pr_parts)) if pr_parts else "未记录",
            }
        )
    timeline.extend(by_category[CATEGORY_APPROVAL])
    updated = str(payload.get("updated_at") or "")
    failure = payload.get("failure")
    failure_text = ""
    if isinstance(failure, dict):
        failure_text = str(failure.get("message") or "")
    timeline.append(
        {
            "at": updated,
            "at_source": "run.updated_at" if updated else "时间未记录",
            "category": CATEGORY_APPROVAL,
            "label": f"当前状态 · {_state_label(state)}",
            "detail": redact(failure_text),
        }
    )
    return timeline


def _branch(payload: dict[str, Any]) -> str:
    request = payload.get("request")
    if isinstance(request, dict):
        return str(request.get("branch") or "")
    return ""


def _changed_file_count(payload: dict[str, Any]) -> int | None:
    """ChangeBundle.files 的条目数；bundle 或 files 缺失时返回 None（不编造）。"""
    bundle = payload.get("bundle")
    if not isinstance(bundle, dict):
        return None
    files = bundle.get("files")
    if not isinstance(files, (list, tuple)):
        return None
    return len(files)


def _sources() -> dict[str, str]:
    return {
        "run_id/state/goal/title": "delivery_run_store 快照（settings.delivery_run_record_dir）",
        "bundle_hash": "ChangeBundle.bundle_hash（Run Record）",
        "patch_hash": "ChangeBundle.patch_hash（Run Record）",
        "verification": "Run Record 的 verification 字段（命令、退出码、输出哈希）",
        "push": "Run Record 的 push 字段（commit_sha、pull_request）",
        "merge": "MergeRecord（ci_state、approver、merged_sha、transitions）",
        "tool_calls": "Run Record 的 attempts[].steps（tool/arguments/observation/outcome/elapsed_ms；展示前经 app.redact）",
        "timeline": "run.started_at / run.updated_at / attempts / verification / merge.transitions / .push-approvals 侧车 / audit delivery_lifecycle",
        "usage/failure": "Run Record 的 usage / failure 字段",
    }


def build_run_detail(run_id: str) -> dict[str, Any] | None:
    payloads, _note = _load_payloads()
    payload = next(
        (p for p in payloads if str(p.get("run_id") or "") == run_id), None
    )
    if payload is None:
        return None
    state = str(payload.get("state") or "")
    request = payload.get("request") if isinstance(payload.get("request"), dict) else {}
    sidecar = _push_sidecars().get(run_id)
    tool_calls = _tool_calls(payload)
    audit_events = _lifecycle_events(run_id)
    raw_verification = payload.get("verification")
    raw_push = payload.get("push")
    raw_merge = payload.get("merge")
    raw_failure = payload.get("failure")
    raw_attempts = payload.get("attempts")
    raw_verdicts = payload.get("verifier_verdicts")
    return {
        "run_id": run_id,
        "trace_id": str(payload.get("trace_id") or ""),
        "repo": _repo(payload),
        "base_branch": str(request.get("base_branch") or ""),
        "branch": str(request.get("branch") or ""),
        "goal": str(request.get("goal") or ""),
        "title": _title(payload),
        "state": state,
        "state_label": _state_label(state),
        "topology": str(payload.get("topology") or ""),
        "started_at": str(payload.get("started_at") or ""),
        "updated_at": _updated_at(payload),
        "bundle_hash": _bundle_hash(payload) or MISSING,
        "patch_hash": _patch_hash(payload) or MISSING,
        "changed_files": _changed_file_count(payload),
        "verification": redact_value(raw_verification) if isinstance(raw_verification, dict) else None,
        "push": redact_value(raw_push) if isinstance(raw_push, dict) else None,
        "merge": redact_value(raw_merge) if isinstance(raw_merge, dict) else None,
        "failure": redact_value(raw_failure) if isinstance(raw_failure, dict) else None,
        "usage": payload.get("usage") if isinstance(payload.get("usage"), dict) else {},
        "attempts": redact_value(
            [item for item in (raw_attempts if isinstance(raw_attempts, (list, tuple)) else []) if isinstance(item, dict)]
        ),
        "verifier_verdicts": redact_value(
            [item for item in (raw_verdicts if isinstance(raw_verdicts, (list, tuple)) else []) if isinstance(item, dict)]
        ),
        "tool_calls": tool_calls,
        "tool_calls_note": "" if tool_calls else "未记录（Run Record 无逐条工具调用）",
        "sidecar": (
            {
                "hitl_id": str(sidecar.get("hitl_id") or ""),
                "created_at": _fmt_epoch(sidecar.get("created_at")),
                "expires_at": _fmt_epoch(sidecar.get("expires_at")),
                "expires_at_epoch": sidecar.get("expires_at"),
            }
            if sidecar
            else None
        ),
        "timeline": _timeline(
            payload,
            sidecar,
            state,
            tool_calls=tool_calls,
            audit_events=audit_events,
        ),
        "sources": _sources(),
        "source_note": "",
    }


def _describe_chain(broken_line: int | None, chained: int) -> str:
    if chained == 0:
        return "无链可校验（历史前缀，未带哈希字段）"
    if broken_line is None:
        return f"完整（{chained} 行带链）"
    return f"第 {broken_line} 行起无法证明连续"


def build_evidence_chain() -> dict[str, Any]:
    """审计链校验结果 + 最近审计事件 + Run Record 链接。"""
    log_dir = Path(settings.log_dir)
    try:
        report = verify_audit_dir(log_dir, limit=5)
    except OSError as exc:  # 校验失败按未采集处理
        report = {}
        note = f"{UNCOLLECTED}：审计链校验失败（{exc}）"
    else:
        note = "" if report else f"{UNCOLLECTED}：{log_dir} 下没有审计文件"
    files = [
        {
            "file": name,
            "state": _describe_chain(broken_line, chained),
            "broken_line": broken_line,
            "chained": chained,
            "source": "app.audit.wal.verify_audit_dir",
        }
        for name, (broken_line, chained) in report.items()
    ]
    broken_files = sum(1 for item in files if item["broken_line"] is not None)
    events = [
        {
            "timestamp": str(entry.get("timestamp") or ""),
            "agent_name": str(entry.get("agent_name") or ""),
            "intent": str(entry.get("intent") or ""),
            "guard_action": str(entry.get("guard_action") or ""),
            "hitl_decision": str(entry.get("hitl_decision") or ""),
        }
        for entry in load_audit_entries(7)[:20]
    ]
    payloads, _run_note = _sorted_payloads()
    runs = [
        {
            "run_id": str(payload.get("run_id") or ""),
            "repo": _repo(payload),
            "state_label": _state_label(str(payload.get("state") or "")),
            "pr_url": _pr_url(payload),
        }
        for payload in payloads[:20]
    ]
    pr_ci = build_pr_ci()
    pr_ci_items = [
        {
            "pr_url": item["pr_url"],
            "ci_state": item["ci_state"],
            "merge_state": item["merge_state"],
            "pr_ci_label": (
                "checks 全绿 · 可合并"
                if item["ci_state"] == "success"
                else (
                    f"{item['ci_state']} · {len(item['failing_checks'])} 项失败"
                    if item["failing_checks"]
                    else item["checks_label"]
                )
            ),
        }
        for item in pr_ci["items"][:20]
    ]
    return {
        "files": files,
        "file_count": len(files),
        "broken_files": broken_files,
        "events": events,
        "event_count": len(events),
        "runs": runs,
        "run_count": len(runs),
        "pr_ci_items": pr_ci_items,
        "verify_command": "python scripts/verify_audit_chain.py",
        "script": "scripts/verify_audit_chain.py",
        "log_dir": str(log_dir),
        "source_note": note,
    }


def build_pr_ci() -> dict[str, Any]:
    """只展示 run 快照里已有的 PR / CI 字段；不发起任何 GitHub 实时调用。"""
    payloads, note = _sorted_payloads()
    items: list[dict[str, Any]] = []
    for payload in payloads:
        pull_request = _pull_request(payload)
        if not pull_request:
            continue
        merge = payload.get("merge") if isinstance(payload.get("merge"), dict) else None
        ci_state = str((merge or {}).get("ci_state") or "")
        ci_label = CI_LABELS.get(ci_state, ci_state) if ci_state else f"{UNCOLLECTED}（无 CI 字段）"
        failing: list[str] = []
        if merge:
            for check in merge.get("ci_failing") or []:
                if isinstance(check, dict):
                    name = str(check.get("name") or "")
                    if name:
                        failing.append(name)
        checks_label = ci_label
        if failing:
            checks_label = f"{ci_label} · 失败 {len(failing)} 项"
        merge_state = str((merge or {}).get("state") or "")
        items.append(
            {
                "run_id": str(payload.get("run_id") or ""),
                "repo": _repo(payload),
                "pr_number": pull_request.get("number"),
                "pr_url": str(pull_request.get("url") or ""),
                "head_sha": str(pull_request.get("head_sha") or ""),
                "branch": _branch(payload),
                "ci_state": ci_state,
                "ci_label": ci_label,
                "failing_checks": failing,
                "checks_label": checks_label,
                "merge_state": merge_state,
                "merge_state_label": MERGE_STATE_LABELS.get(merge_state, merge_state or MISSING),
                "approver": str((merge or {}).get("approver") or "") or MISSING,
                "merged_sha": str((merge or {}).get("merged_sha") or "") or MISSING,
                "mergeable_label": MISSING,
                "state_label": _state_label(str(payload.get("state") or "")),
                "evidence_count": (
                    1
                    + int(isinstance(payload.get("verification"), dict))
                    + int(bool(_tool_calls(payload)))
                    + int(bool(merge))
                ),
                "source": "Run Record push/merge 字段（未调用 GitHub）",
            }
        )
    return {"items": items, "count": len(items), "source_note": note}


def build_ops_summary(window: str) -> dict[str, Any]:
    """审批与交付运营中心聚合（只读）：§3.4 全部口径，纯函数层产出。"""
    return approval_metrics.compute_ops_summary(
        settings.delivery_run_record_dir,
        settings.log_dir,
        window=window,
        heartbeat_interval_s=heartbeat_interval_s(),
    )


def build_ops_approvals(window: str, limit: int = 50) -> dict[str, Any]:
    """窗口内审批历史事件（只读）：推送来自审计、合并来自 merge.transitions。"""
    key = approval_metrics.parse_window(window)
    runs_read = approval_metrics.read_run_dir(settings.delivery_run_record_dir)
    audits_read = approval_metrics.read_audit_dir(settings.log_dir)
    start, end = approval_metrics.window_bounds(key, datetime.now(UTC))
    events = approval_metrics.approval_history(
        audits_read["entries"],
        runs_read["payloads"],
        start=start,
        end=end,
        limit=limit,
    )
    note = runs_read["note"]
    return {
        "items": events,
        "count": len(events),
        "limit": limit,
        "window": {
            "key": key,
            "start": start.isoformat() if start else None,
            "end": end.isoformat(),
            "timezone": "UTC",
        },
        "source_note": note,
    }


__all__ = [
    "CI_LABELS",
    "MERGE_STATE_LABELS",
    "MISSING",
    "PENDING_STATES",
    "STATE_LABELS",
    "UNCOLLECTED",
    "build_approval_queue",
    "build_evidence_chain",
    "build_ops_approvals",
    "build_ops_summary",
    "build_pr_ci",
    "build_run_detail",
    "build_run_list",
    "heartbeat_interval_s",
]
