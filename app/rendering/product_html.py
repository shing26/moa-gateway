"""产品界面页面的服务端渲染（只读，无前端取数脚本）。

页面由路由在请求期取 ``app.services.product_surface`` 的聚合结果直接渲染：
没有外部 CDN、没有 JS 取数，空数据态就是真实数据为空时展示的文案。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import quote

from app.config import settings
from app.redact import redact, redact_value
from app.rendering.dashboard_html import esc
from app.services.audit_stats import load_audit_entries
from app.services.product_surface import STATE_LABELS

_TONE_BY_GATE = {
    "configured": "good",
    "verifiable": "good",
    "valid": "good",
    "insecure": "warn",
    "fail_closed": "bad",
    "expired": "bad",
    "not_recorded": "neutral",
}

_STATE_TONE = {
    "ready_for_push_approval": "warn",
    "awaiting_merge_approval": "info",
    "merged": "good",
    "rejected": "bad",
    "failed": "bad",
    "abandoned": "bad",
}

_APPROVAL_TONE = {"push": "warn", "merge": "info"}


def _state_label(state: str) -> str:
    return STATE_LABELS.get(state, state or "未记录")


def _run_records() -> dict[str, dict[str, Any]]:
    """只读 Run Record 快照索引：渲染层补齐真实字段，不改服务层契约。"""
    root = Path(settings.delivery_run_record_dir)
    if not root.is_dir():
        return {}
    try:
        paths = sorted(root.glob("*.json"))
    except OSError:
        return {}
    records: dict[str, dict[str, Any]] = {}
    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        run_id = str(payload.get("run_id") or "")
        if run_id and str(payload.get("state") or "").strip():
            records[run_id] = payload
    return records


def _push_sidecars() -> dict[str, dict[str, Any]]:
    """只读 .push-approvals 侧车索引（与 push_approval_registry 落盘格式一致）。"""
    try:
        from apps.code_review_pipeline.delivery.push_approval_registry import (
            list_pending,
        )

        records = list_pending(settings.delivery_run_record_dir)
    except Exception:  # noqa: BLE001 - 只读展示：侧车读不到按未记录处理
        return {}
    indexed: dict[str, dict[str, Any]] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        run_id = str(record.get("run_id") or "")
        if run_id:
            indexed[run_id] = record
    return indexed


def _payload_branch(payload: dict[str, Any]) -> str:
    request = payload.get("request")
    if isinstance(request, dict):
        return str(request.get("branch") or "")
    return ""


def _payload_verification(payload: dict[str, Any]) -> dict[str, Any] | None:
    raw = payload.get("verification")
    return redact_value(raw) if isinstance(raw, dict) else None


def _payload_has_tool_calls(payload: dict[str, Any]) -> bool:
    attempts = payload.get("attempts")
    if not isinstance(attempts, (list, tuple)):
        return False
    for attempt in attempts:
        if not isinstance(attempt, dict):
            continue
        steps = attempt.get("steps")
        if isinstance(steps, (list, tuple)) and steps:
            return True
    return False


def _payload_evidence_count(payload: dict[str, Any]) -> int:
    """可列证据项：审批记录 + verification + tool calls + merge。"""
    return (
        1
        + int(isinstance(payload.get("verification"), dict))
        + int(_payload_has_tool_calls(payload))
        + int(isinstance(payload.get("merge"), dict))
    )


def _changed_file_count(payload: dict[str, Any]) -> int | None:
    bundle = payload.get("bundle")
    if not isinstance(bundle, dict):
        return None
    files = bundle.get("files")
    if not isinstance(files, (list, tuple)):
        return None
    return len(files)


def _payload_pr_label(payload: dict[str, Any]) -> str:
    push = payload.get("push")
    if isinstance(push, dict):
        pull_request = push.get("pull_request")
        if isinstance(pull_request, dict):
            url = str(pull_request.get("url") or "")
            label = _pr_number(url) if url else ""
            if label:
                return label
            number = pull_request.get("number")
            if number not in (None, ""):
                return f"PR #{number}"
    merge = payload.get("merge")
    if isinstance(merge, dict) and merge.get("pr_number") not in (None, ""):
        return f"PR #{merge['pr_number']}"
    return ""


def _payload_checks_text(payload: dict[str, Any]) -> str:
    merge = payload.get("merge")
    if not isinstance(merge, dict):
        return ""
    ci_state = str(merge.get("ci_state") or "")
    failing = [
        item
        for item in (merge.get("ci_failing") or [])
        if isinstance(item, dict) and str(item.get("name") or "")
    ]
    if ci_state == "success":
        return "checks 全绿（ci_state=success）"
    if failing:
        suffix = f"（ci_state={ci_state}）" if ci_state else ""
        return f"ci_failing · {len(failing)} 项失败{suffix}"
    if ci_state:
        return f"ci_state={ci_state}"
    return ""


def _session_store_for_render() -> Any:
    """与后端审批写端点同源：优先 app.state.p2_session_store，其次 engine。"""
    try:
        from app.main import app as _app

        store = getattr(_app.state, "p2_session_store", None)
        if store is not None:
            return store
    except Exception:  # noqa: BLE001 - 只读展示：main 未加载时回退 engine
        pass
    try:
        from app.deps import engine

        return engine.session_store
    except Exception:  # noqa: BLE001 - 组合根不可用时不推断自审批
        return None


def _hitl_operator_login(hitl_id: str) -> str:
    """从真实 HITL 记录读取 delivery_payload.operator_login；读不到返回空串。"""
    if not hitl_id:
        return ""
    store = _session_store_for_render()
    if store is None:
        return ""
    try:
        hitl = store.get_hitl(hitl_id)
    except Exception:  # noqa: BLE001 - 只读展示：存储不可用不推断自审批
        return ""
    payload = getattr(hitl, "delivery_payload", None)
    if isinstance(payload, dict):
        return str(payload.get("operator_login") or "").strip()
    return ""


def _push_self_approval_blocked(sidecar: dict[str, Any] | None) -> bool:
    """推送自审批：审批人身份与 HITL delivery_payload.operator_login 相同。

    与后端 ``approval_execution.identity_error`` 同口径：Web 审批人需在
    ``GITHUB_APPROVER_LOGINS`` 白名单内，才可能命中 self_approval 分支。
    """
    if not isinstance(sidecar, dict):
        return False
    hitl_id = str(sidecar.get("hitl_id") or "")
    label = str(settings.hitl_web_approver_label or "").strip()
    if not hitl_id or not label:
        return False
    allowed = {
        str(item).strip().lower()
        for item in (settings.github_approver_logins or ())
        if str(item).strip()
    }
    if label.lower() not in allowed:
        return False
    operator = _hitl_operator_login(hitl_id)
    return bool(operator) and operator.lower() == label.lower()


def _is_gate_blocked_call(call: dict[str, Any]) -> bool:
    """AgentStep.outcome：ok / rejected / failed / ""；仅 rejected 是门禁拦截。"""
    return str(call.get("outcome") or "").strip().lower() == "rejected"


def _pill(label: str, tone: str = "neutral") -> str:
    return f'<span class="status-pill" data-tone="{esc(tone)}">{esc(label)}</span>'


def _state_tone(state: str, label: str) -> str:
    if state in _STATE_TONE:
        return _STATE_TONE[state]
    if "退回" in label or "失败" in label or "拒绝" in label:
        return "bad"
    if "合并" in label:
        return "good"
    if "待" in label:
        return "warn"
    return "neutral"


def _run_state_label(state: str, label: str) -> str:
    """列表/详情页状态文案对齐设计稿：rejected 显示「已退回」。"""
    if state == "rejected":
        return "已退回"
    return label


def _source(text: str) -> str:
    if not text:
        return ""
    return f'<span class="source-tag">来源: {esc(text)}</span>'


def _empty(text: str) -> str:
    return f'<p class="empty-state">{esc(text)}</p>'


def _gate_cell(gate: dict[str, Any]) -> str:
    tone = _TONE_BY_GATE.get(str(gate.get("status") or ""), "neutral")
    return _pill(str(gate.get("label") or ""), tone) + _source(str(gate.get("source") or ""))


def _run_detail_link(run_id: Any) -> str:
    """Run ID 链接到只读详情页；href 先做 URL 编码再做 HTML 转义。"""
    href = "/dashboard/product/runs/" + quote(str(run_id), safe="")
    return f'<a class="text-link" href="{esc(href)}">{esc(run_id)}</a>'


def _pr_link(url: str, label: str) -> str:
    if url.startswith("https://") or url.startswith("http://"):
        return f'<a class="text-link" href="{esc(url)}" rel="noreferrer noopener">{esc(label)}</a>'
    return esc(label) if label else "—"


def _stat(label: str, value: Any) -> str:
    return (
        '<div class="stat-card">'
        f'<span class="stat-label">{esc(label)}</span>'
        f'<strong class="stat-value">{esc(value)}</strong></div>'
    )


def _stat_tone(label: str, value: Any, tone: str = "") -> str:
    return (
        '<div class="stat-card">'
        f'<span class="stat-label">{esc(label)}</span>'
        f'<strong class="stat-value{" stat-value-" + esc(tone) if tone else ""}">{esc(value)}</strong></div>'
    )


def _pr_number(pr_url: str, fallback: str = "") -> str:
    marker = "/pull/"
    if marker in pr_url:
        number = pr_url.rsplit(marker, 1)[-1].strip("/").split("?", 1)[0]
        if number:
            return f"PR #{number}"
    return fallback


def _short_time(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return "未记录"
    if "T" in text:
        clock = text.split("T", 1)[1].split("+", 1)[0].split("Z", 1)[0]
        return clock[:5]
    return text[:16]


def _expiry_minutes(expires_at: Any, *, now: float | None = None) -> str:
    if not expires_at:
        return ""
    import time

    try:
        moment = float(expires_at)
        remaining = int((moment - (time.time() if now is None else now)) / 60)
    except (TypeError, ValueError):
        return ""
    return f"expires_at 剩余 {max(0, remaining)} 分钟" if remaining >= 0 else "expires_at 已过期"


def _evidence_button(run_id: Any) -> str:
    return (
        f'<button class="btn btn-ghost btn-sm" type="button" '
        f'data-evidence-run="{esc(run_id)}">证据</button>'
    )


def _verification_line(item: dict[str, Any]) -> str:
    verification = item.get("verification") if isinstance(item.get("verification"), dict) else None
    evidence_count = item.get("evidence_count")
    evidence_text = f"证据 {evidence_count} 项" if isinstance(evidence_count, int) else "证据项未记录"
    if not verification:
        return f"验证命令未记录 · {evidence_text}"
    command = verification.get("command") or []
    if isinstance(command, list):
        command_text = " ".join(str(part) for part in command) or "未记录"
    else:
        command_text = str(command) or "未记录"
    exit_code = verification.get("exit_code")
    exit_text = "未记录" if exit_code is None else str(exit_code)
    return f"验证命令 {command_text} · 退出码 {exit_text} · {evidence_text}"


def _allowlist_line(gate: dict[str, Any]) -> str:
    allowlist = gate.get("allowlist") if isinstance(gate.get("allowlist"), dict) else {}
    status = str(allowlist.get("status") or "")
    if status == "configured":
        return f"白名单 {allowlist.get('label') or '已配置'}"
    if status == "insecure":
        return "白名单未配置 · insecure 放行"
    if status == "fail_closed":
        return "白名单未配置 · 默认拒绝"
    return "白名单未记录"


def _approval_timeline_items(
    detail: dict[str, Any], *, sidecar: dict[str, Any] | None = None
) -> list[dict[str, str]]:
    """按 Run Record 已有字段派生审批时间线；未发生的步骤用「—」占位。"""
    state = str(detail.get("state") or "")
    state_label = str(detail.get("state_label") or "未记录")
    tool_calls = detail.get("tool_calls") or []
    merge = detail.get("merge") if isinstance(detail.get("merge"), dict) else {}
    merge_state = str(merge.get("state") or "")
    if not isinstance(sidecar, dict):
        sidecar = detail.get("sidecar") if isinstance(detail.get("sidecar"), dict) else {}
    blocked = next(
        (
            call
            for call in tool_calls
            if str(call.get("tool") or "") == "git_push"
            and _is_gate_blocked_call(call)
        ),
        None,
    )
    steps: list[dict[str, str]] = []

    if blocked is not None:
        at = str(blocked.get("at") or "")
        steps.append(
            {
                "tone": "bad",
                "label": "推送被门禁拦截",
                "detail": "git_push 未获审批，等待人工决定",
                "time": _short_time(at) if at else "未记录",
            }
        )
    elif state == "merged":
        steps.append(
            {
                "tone": "good",
                "label": "推送完成",
                "detail": "审批通过后执行 git_push，结果回写 Run Record",
                "time": _short_time(detail.get("updated_at")),
            }
        )
    else:
        steps.append(
            {
                "tone": "neutral",
                "label": "推送门禁校验",
                "detail": "未记录 git_push 门禁拦截",
                "time": "—",
            }
        )

    queued_states = {
        "ready_for_push_approval",
        "awaiting_merge_approval",
        "merged",
        "rejected",
        "failed",
        "abandoned",
    }
    if state in queued_states:
        queue_detail = f"状态 → {state_label}"
        expires_at = sidecar.get("expires_at_epoch", sidecar.get("expires_at"))
        expires = _expiry_minutes(expires_at)
        if expires:
            queue_detail += f" · {expires}"
        elif state == "awaiting_merge_approval":
            queue_detail += " · 合并审批无有效期字段"
        steps.append(
            {
                "tone": "warn",
                "label": "进入审批队列",
                "detail": queue_detail,
                "time": _short_time(detail.get("updated_at")),
            }
        )
    else:
        steps.append(
            {
                "tone": "neutral",
                "label": "进入审批队列",
                "detail": "尚未进入审批队列",
                "time": "—",
            }
        )

    transitions = merge.get("transitions") if isinstance(merge.get("transitions"), list) else []
    transition_at = ""
    if transitions and isinstance(transitions[-1], dict):
        transition_at = str(transitions[-1].get("at") or "")
    if state == "merged" or merge_state == "merged":
        steps.append(
            {
                "tone": "good",
                "label": "批准合并",
                "detail": "审批人决定后记录决定原因与令牌校验结果",
                "time": _short_time(transition_at or detail.get("updated_at")),
            }
        )
    elif state == "rejected" or merge_state == "rejected":
        steps.append(
            {
                "tone": "bad",
                "label": "审批退回 / 拒绝",
                "detail": "审批人拒绝并记录决定原因",
                "time": _short_time(detail.get("updated_at")),
            }
        )
    elif state == "awaiting_merge_approval":
        steps.append(
            {
                "tone": "neutral",
                "label": "批准合并 / 拒绝",
                "detail": "审批人决定后记录决定原因与令牌校验结果",
                "time": "—",
            }
        )
    else:
        steps.append(
            {
                "tone": "neutral",
                "label": "批准推送 / 拒绝",
                "detail": "审批人决定后记录决定原因与令牌校验结果",
                "time": "—",
            }
        )

    if state == "merged":
        steps.append(
            {
                "tone": "good",
                "label": "执行合并",
                "detail": "审批通过后执行合并，结果回写 Run Record",
                "time": _short_time(detail.get("updated_at")),
            }
        )
    elif state == "rejected":
        steps.append(
            {
                "tone": "neutral",
                "label": "未执行推送",
                "detail": "审批未通过，不执行 git_push",
                "time": "—",
            }
        )
    elif state == "awaiting_merge_approval":
        steps.append(
            {
                "tone": "neutral",
                "label": "执行合并",
                "detail": "审批通过后执行 GitHub 合并，结果回写 Run Record",
                "time": "—",
            }
        )
    else:
        steps.append(
            {
                "tone": "neutral",
                "label": "执行推送",
                "detail": "审批通过后才执行 git_push，结果回写 Run Record",
                "time": "—",
            }
        )
    return steps


def _source_note(note: str) -> str:
    if not note:
        return ""
    return f'<p class="panel-note">{esc(note)}</p>'


def approvals_page(data: dict[str, Any]) -> str:
    items = data.get("items") or []
    if items:
        rows = "\n".join(
            "<tr>"
            f'<td data-label="Run ID" class="mono mono-wrap">{_run_detail_link(item["run_id"])}</td>'
            f'<td data-label="Repo" class="mono">{esc(item["repo"])}</td>'
            f'<td data-label="状态">{_pill(item["state_label"], _state_tone(item.get("state") or "", item["state_label"]))}</td>'
            f'<td data-label="Bundle hash" class="mono mono-wrap">{esc(item["bundle_hash"])}</td>'
            f'<td data-label="审批类型">{_pill(item["approval_type_label"], "accent")}</td>'
            f'<td data-label="过期">{_gate_cell(item["gate"]["expiry"])}</td>'
            f'<td data-label="白名单">{_gate_cell(item["gate"]["allowlist"])}</td>'
            f'<td data-label="自审批">{_gate_cell(item["gate"]["self_approval"])}</td>'
            f'<td data-label="PR">{_pr_link(item["pr_url"], "PR")}</td>'
            "</tr>"
            for item in items
        )
        body = f"""
  <div class="table-wrap table-wrap-responsive">
    <table class="data-table responsive-stack">
      <thead><tr><th>Run ID</th><th>Repo</th><th>状态</th><th>Bundle hash</th>
      <th>审批类型</th><th>过期</th><th>白名单</th><th>自审批</th><th>PR</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>
  </div>"""
    else:
        body = _empty("暂无待审批运行")
    return f"""
<section class="stat-band" aria-label="审批队列概览">
  {_stat("待审批总数", data.get("count", 0))}
  {_stat("待推送审批", data.get("push_count", 0))}
  {_stat_tone("待合并审批", data.get("merge_count", 0), "accent")}
  {_stat("数据来源", "Run Record")}
</section>
<section class="panel">
  <div class="panel-head">
    <h2>审批队列</h2>
    <span class="muted">仅列出状态为待推送 / 待合并的 DeliveryRun，无记录时不填充 mock</span>
  </div>
  {body}
  {_source_note(data.get("source_note", ""))}
</section>
<section class="panel">
  <div class="panel-head"><h2>门禁口径</h2></div>
  <dl class="config-list">
    <div><dt>过期</dt><dd>推送审批取 <span class="mono">.push-approvals</span> 侧车 expires_at；合并审批无有效期字段，显示未记录。</dd></div>
    <div><dt>白名单</dt><dd>读取 <span class="mono">settings.hitl_approver_ids</span>；为空时区分 insecure 放行与默认拒绝。</dd></div>
    <div><dt>自审批</dt><dd>读取 <span class="mono">settings.feishu_operator_open_id</span>；未配置时如实标注无法校验。</dd></div>
  </dl>
</section>
"""


def runs_page(data: dict[str, Any], *, filters: dict[str, Any] | None = None) -> str:
    filters = filters or {}
    runs = data.get("runs") or []
    records = _run_records()
    sidecars = _push_sidecars()
    state_counts = {
        "ready_for_push_approval": 0,
        "awaiting_merge_approval": 0,
        "merged": 0,
        "rejected": 0,
    }
    for run in runs:
        key = str(run.get("state") or "")
        if key in state_counts:
            state_counts[key] += 1
    active_state = str(filters.get("state") or "")
    filter_links = [
        ("全部", data.get("count", len(runs)), "", "" if not active_state else "not-active"),
        ("待推送审批", state_counts["ready_for_push_approval"], "ready_for_push_approval", ""),
        ("待合并审批", state_counts["awaiting_merge_approval"], "awaiting_merge_approval", ""),
        ("已合并", state_counts["merged"], "merged", ""),
        ("已退回", state_counts["rejected"], "rejected", ""),
    ]
    pills = "".join(
        f'<a class="filter-pill{(" is-active" if state and state == active_state else (" is-active" if not active_state and not state else ""))}" '
        f'href="/dashboard/product/runs{("?state=" + esc(state)) if state else ""}">'
        f'{esc(label)} {esc(count)}</a>'
        for label, count, state, _unused in filter_links
    )
    if runs:
        rows: list[str] = []
        self_blocked: list[str] = []
        for run in runs:
            state = str(run.get("state") or "")
            state_label = _run_state_label(state, str(run.get("state_label") or ""))
            run_id = str(run.get("run_id") or "")
            record = records.get(run_id) or {}
            verification = run.get("verification")
            if not isinstance(verification, dict):
                verification = _payload_verification(record) or {}
            command = verification.get("command") if isinstance(verification, dict) else None
            command_text = (
                " ".join(str(item) for item in command)
                if isinstance(command, list)
                else str(command or "未记录")
            )
            exit_code = verification.get("exit_code") if isinstance(verification, dict) else None
            exit_text = "未记录" if exit_code is None else f"退出码 {exit_code}"
            exit_class = " cmd-exit-fail" if isinstance(exit_code, int) and exit_code != 0 else ""
            evidence_count = run.get("evidence_count")
            if not isinstance(evidence_count, int):
                evidence_count = (
                    _payload_evidence_count(record)
                    if record
                    else 1 + int(bool(verification)) + int(bool(run.get("has_audit")))
                )
            branch = str(
                run.get("branch")
                or _payload_branch(record)
                or run.get("repo")
                or "未记录"
            )
            pr_label = _pr_number(str(run.get("pr_url") or "")) or _payload_pr_label(record)
            branch_cell = f'<span class="mono">{esc(branch)}</span>' + (
                f' <span class="muted mono">· {esc(pr_label)}</span>' if pr_label else ""
            )
            href = "/dashboard/product/runs/" + quote(str(run["run_id"]), safe="")
            is_self = bool(run.get("self_approval_blocked")) or (
                state == "ready_for_push_approval"
                and _push_self_approval_blocked(sidecars.get(run_id))
            )
            row_class = "queue-row is-self-blocked" if is_self else "queue-row"
            rows.append(
                f'<a class="{row_class}" href="{esc(href)}">'
                '<div class="queue-row-main">'
                f'<span class="run-link mono">{esc(run["run_id"])}</span>'
                f'{_pill(state_label, _state_tone(state, state_label))}'
                f'<span class="queue-branch">{branch_cell}</span>'
                f'<span class="queue-cmd mono{exit_class}">{esc(command_text)} · {esc(exit_text)}</span>'
                f'<span class="muted">{esc(evidence_count)} 项</span>'
                f'<span class="muted mono">{esc(_short_time(run.get("updated_at")))}</span>'
                '<span class="row-arrow" aria-hidden="true">→</span>'
                '</div>'
                + '</a>'
            )
            if is_self:
                self_blocked.append(str(run["run_id"]))
        body = '<div class="queue-rows">' + "\n".join(rows) + "</div>"
        if self_blocked:
            body += (
                '<p class="queue-footnote">'
                + esc("、".join(self_blocked))
                + " 操作者与发起者相同，自审批已拦截（见审批队列）</p>"
            )
    else:
        has_filters = bool(filters.get("state") or filters.get("failure_code") or filters.get("retry_only"))
        body = _empty("没有匹配的 Run Record" if has_filters else "暂无 Run Record（未采集）")
    return f"""
<section class="stat-band" aria-label="Run Record 概览">
  {_stat("Run 总数", data.get("count", 0))}
  {_stat("数据来源", "Run Record")}
</section>
<section class="panel">
  <div class="panel-head">
    <h2>DeliveryRun 列表</h2>
    <span class="muted">点击 Run ID 查看验证命令、退出码与审批时间线</span>
  </div>
  <div class="filter-pills">{pills}</div>
  <div class="queue-header" aria-hidden="true">
    <span>Run ID</span><span>状态</span><span>分支 / PR</span>
    <span>验证命令 · 退出码</span><span>证据</span><span>更新</span><span></span>
  </div>
  {body}
  {_source_note(data.get("source_note", ""))}
</section>
"""


def _window_options(current: str) -> str:
    return "".join(
        f'<option value="{key}"{" selected" if key == current else ""}>{key}</option>'
        for key in ("all", "7d", "30d")
    )


def _liveness_cell(run: dict[str, Any]) -> str:
    liveness = run.get("liveness") or "unknown"
    age = run.get("heartbeat_age_s")
    age_text = f" · {age}s" if isinstance(age, (int, float)) else ""
    label = {"live": "live", "stale": "stale", "unknown": "unknown"}.get(liveness, liveness)
    return _pill(f"{label}{age_text}", {"live": "good", "stale": "warn", "unknown": "neutral"}[label])


def not_found_page(run_id: str) -> str:
    return f"""
<section class="panel">
  <div class="panel-head"><h2>未找到 Run Record</h2></div>
  {_empty(f"未找到 run_id={run_id} 的记录；可能尚未写入或已被清理。")}
</section>
"""


def _verification_block(verification: dict[str, Any] | None) -> str:
    if not verification:
        return _empty("未记录验证结果（Run Record 无 verification 字段）")
    command = verification.get("command") or []
    if isinstance(command, list):
        command_text = "\n".join(str(item) for item in command) or "未记录"
    else:
        command_text = str(command) or "未记录"
    excerpt = str(verification.get("output_excerpt") or "")
    return f"""
  <dl class="config-list">
    <div><dt>验证命令</dt><dd><pre class="code-block">{esc(command_text)}</pre>{_source("Run Record verification.command")}</dd></div>
    <div><dt>退出码</dt><dd class="mono">{esc(verification.get("exit_code"))}{_source("Run Record verification.exit_code")}</dd></div>
    <div><dt>输出哈希</dt><dd class="mono mono-wrap">{esc(verification.get("output_hash") or "未记录")}{_source("Run Record verification.output_hash")}</dd></div>
    <div><dt>输出摘要</dt><dd><pre class="code-block">{esc(excerpt) if excerpt else "未记录"}</pre>{_source("Run Record verification.output_excerpt")}</dd></div>
  </dl>
"""


def _push_merge_block(push: dict[str, Any] | None, merge: dict[str, Any] | None) -> str:
    if not push and not merge:
        return _empty("未记录推送或合并信息")
    parts: list[str] = ["<dl class=\"config-list\">"]
    if push:
        pull_request = push.get("pull_request") if isinstance(push.get("pull_request"), dict) else {}
        pr_number = pull_request.get("number", "")
        pr_label = f"#{pr_number}" if pr_number != "" else "PR"
        parts.append(
            f'<div><dt>提交</dt><dd class="mono mono-wrap">{esc(push.get("commit_sha") or "未记录")}'
            f'{_source("Run Record push.commit_sha")}</dd></div>'
        )
        parts.append(
            f'<div><dt>PR</dt><dd>{_pr_link(str(pull_request.get("url") or ""), pr_label)}'
            f'{_source("Run Record push.pull_request")}</dd></div>'
        )
    else:
        parts.append('<div><dt>推送</dt><dd>未记录</dd></div>')
    if merge:
        parts.append(
            f'<div><dt>合并状态</dt><dd>{esc(merge.get("state") or "未记录")}'
            f'{_source("MergeRecord.state")}</dd></div>'
        )
        parts.append(
            f'<div><dt>CI 结论</dt><dd>{esc(merge.get("ci_state") or "未采集")}'
            f'{_source("MergeRecord.ci_state")}</dd></div>'
        )
        parts.append(
            f'<div><dt>审批人</dt><dd>{esc(merge.get("approver") or "未记录")}'
            f'{_source("MergeRecord.approver")}</dd></div>'
        )
        parts.append(
            f'<div><dt>合并提交</dt><dd class="mono mono-wrap">{esc(merge.get("merged_sha") or "未记录")}'
            f'{_source("MergeRecord.merged_sha")}</dd></div>'
        )
    else:
        parts.append('<div><dt>合并</dt><dd>未记录</dd></div>')
    parts.append("</dl>")
    return "".join(parts)


def _timeline_block(timeline: list[dict[str, Any]]) -> str:
    if not timeline:
        return _empty("时间线未记录")
    rows = "\n".join(
        "<tr>"
        f'<td data-label="类别">{esc(entry.get("category") or "未记录")}</td>'
        f'<td data-label="时间" class="mono mono-wrap">{esc(entry.get("at") or "未记录")}'
        f'<br>{_source(str(entry.get("at_source") or ""))}</td>'
        f'<td data-label="事件">{esc(entry.get("label") or "")}</td>'
        f'<td data-label="详情" class="mono mono-wrap">{esc(entry.get("detail") or "—")}</td>'
        "</tr>"
        for entry in timeline
    )
    return f"""
  <div class="table-wrap table-wrap-responsive">
    <table class="data-table responsive-stack">
      <thead><tr><th>类别</th><th>时间</th><th>事件</th><th>详情</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>
  </div>"""


def _tool_calls_block(tool_calls: list[dict[str, Any]], note: str = "") -> str:
    """渲染 attempts[].steps 的工具调用清单；参数与观察先 redact 再 esc。"""
    if not tool_calls:
        return _empty(note or "未记录（Run Record 无逐条工具调用）")
    rows = "\n".join(
        "<tr>"
        f'<td data-label="尝试" class="mono">{esc(item.get("attempt_index", "未记录"))}</td>'
        f'<td data-label="序号" class="mono">{esc(item.get("index", "未记录"))}</td>'
        f'<td data-label="动作">{esc(item.get("action") or "—")}</td>'
        f'<td data-label="工具" class="mono">{esc(item.get("tool") or "—")}</td>'
        f'<td data-label="参数" class="mono mono-wrap">{esc(redact(json.dumps(redact_value(item.get("arguments") or {}), ensure_ascii=False, sort_keys=True)))}</td>'
        f'<td data-label="观察" class="mono mono-wrap">{esc(redact(str(item.get("observation") or "—")))}</td>'
        f'<td data-label="结果">{esc(item.get("outcome") or "—")}</td>'
        f'<td data-label="耗时 (ms)" class="mono">{esc(item.get("elapsed_ms") if item.get("elapsed_ms") is not None else "未记录")}</td>'
        f'<td data-label="时间" class="mono mono-wrap">{esc(item.get("at") or "未记录")}'
        f'<br>{_source(str(item.get("at_source") or ""))}</td>'
        "</tr>"
        for item in tool_calls
    )
    return f"""
  <div class="table-wrap table-wrap-responsive">
    <table class="data-table responsive-stack">
      <thead><tr><th>尝试</th><th>序号</th><th>动作</th><th>工具</th><th>参数</th>
      <th>观察</th><th>结果</th><th>耗时 (ms)</th><th>时间</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>
  </div>"""


def run_detail_page(detail: dict[str, Any]) -> str:
    verification = detail.get("verification")
    verification = verification if isinstance(verification, dict) else None
    exit_code = verification.get("exit_code") if verification else None
    exit_label = "未记录" if exit_code is None else f"退出码 {exit_code}"
    exit_tone = "bad" if isinstance(exit_code, int) and exit_code != 0 else "good"
    command = (verification or {}).get("command") or []
    command_text = (
        " ".join(str(item) for item in command)
        if isinstance(command, list)
        else str(command)
    ) or "未记录"
    output_excerpt = str((verification or {}).get("output_excerpt") or "")
    state = str(detail.get("state") or "")
    state_label = _run_state_label(state, str(detail.get("state_label") or "未记录"))
    tool_calls = detail.get("tool_calls") or []
    run_id = str(detail.get("run_id") or "")
    record = _run_records().get(run_id) or {}
    sidecar = _push_sidecars().get(run_id)
    changed_files = detail.get("changed_files")
    if not isinstance(changed_files, int):
        changed_files = _changed_file_count(record)
    changed_text = f"{changed_files} 文件" if isinstance(changed_files, int) else "文件数未记录"
    tool_row_parts: list[str] = []
    for item in tool_calls:
        is_blocked = _is_gate_blocked_call(item)
        outcome = str(item.get("outcome") or "").strip().lower()
        if is_blocked:
            indicator = '<span class="tool-blocked-pill">⊘ 门禁拦截</span>'
        elif outcome == "failed":
            indicator = '<span class="tool-check is-fail" aria-hidden="true">✗</span>'
        else:
            indicator = '<span class="tool-check" aria-hidden="true">✓</span>'
        tool_row_parts.append(
            '<div class="tool-row' + (" is-blocked" if is_blocked else "") + '">'
            f'<span class="muted mono">{esc(_short_time(item.get("at")))}</span>'
            f'<strong class="mono">{esc(item.get("tool") or "—")}</strong>'
            f'<span class="tool-summary mono">{esc(redact(json.dumps(redact_value(item.get("arguments") or {}), ensure_ascii=False, sort_keys=True)))}</span>'
            + indicator
            + "</div>"
        )
    tool_rows = "\n".join(tool_row_parts)
    if not tool_rows:
        tool_rows = _empty(detail.get("tool_calls_note") or "未记录（Run Record 无逐条工具调用）")

    merge = detail.get("merge") if isinstance(detail.get("merge"), dict) else {}
    pr_number = merge.get("pr_number") or _pr_number(str((detail.get("push") or {}).get("pull_request", {}).get("url") or ""))
    timeline_entries = detail.get("timeline") or []
    approval_steps = _approval_timeline_items(detail, sidecar=sidecar)
    timeline_rows = "\n".join(
        '<li class="timeline-item">'
        f'<span class="timeline-dot" data-tone="{esc(step["tone"])}"></span>'
        '<div class="timeline-body">'
        f'<div class="timeline-head"><span class="mono muted">{esc(step["time"])}</span>'
        f'<strong>{esc(step["label"])}</strong></div>'
        f'<div class="muted">{esc(step["detail"])}</div>'
        '</div></li>'
        for step in approval_steps
    )

    approval_recorded = bool(str(merge.get("approver") or "").strip()) or state in ("merged", "rejected")
    evidence_items = [
        ("验证命令与退出码", bool(verification)),
        (f"变更文件清单（{changed_text}）", isinstance(changed_files, int) and changed_files > 0),
        (f"工具调用记录（{len(tool_calls)} 次）", bool(tool_calls)),
        (
            "审批决定与原因（已记录）" if approval_recorded else "审批决定与原因（待记录）",
            approval_recorded,
        ),
    ]
    evidence_rows = "\n".join(
        f'<div class="evidence-item"><span class="evidence-mark">{"✓" if ok else "○"}</span>'
        f'<span>{esc(label)}</span></div>'
        for label, ok in evidence_items
    )
    return f"""
<section class="stat-band detail-stats" aria-label="Run 概览">
  {_stat_tone("状态", state_label, _state_tone(state, state_label))}
  {_stat("分支", detail.get("branch") or "未记录")}
  {_stat_tone("验证命令 · 退出码", f"{command_text} · {exit_label}", exit_tone)}
  {_stat("证据 / 变更", f"{len(evidence_items)} 项 · {changed_text}")}
</section>
<div class="detail-grid">
  <div class="detail-stack">
    <section class="panel">
      <div class="panel-head"><h2>工具调用</h2><span class="visually-hidden">工具调用清单</span><span class="muted">按执行顺序记录，含被门禁拦截的调用</span></div>
      <div class="tool-list">{tool_rows}</div>
    </section>
    <section class="panel">
      <div class="panel-head"><h2>验证命令</h2>{_pill(exit_label, exit_tone)}</div>
      <p class="visually-hidden">验证命令与结果</p>
      <div class="dark-command"><span class="muted">$</span> {esc(command_text)}</div>
      <div class="verify-output">{esc(output_excerpt or "未记录输出摘要")}</div>
      <p class="panel-note">验证在推送审批前执行；退出码非 0 时不进入审批队列。</p>
    </section>
  </div>
  <div class="detail-stack">
    <section class="panel">
      <div class="panel-head"><h2>审批时间线</h2></div>
      <ol class="timeline-list">{timeline_rows}</ol>
    </section>
    <section class="panel">
      <div class="panel-head"><h2>证据项</h2><span class="muted">{len(evidence_items)} 项 · 随 Run Record 保存</span></div>
      <div class="evidence-list">{evidence_rows}</div>
    </section>
  </div>
</div>
<details class="fold-panel detail-extra">
  <summary>完整过程时间线与字段来源（展开查看）</summary>
  <div class="panel">
    <h3>完整过程时间线</h3>
    {_timeline_block(timeline_entries)}
    <dl class="config-list">
      <div><dt>字段来源</dt><dd>Run Record · 审计派生</dd></div>
      <div><dt>Repo</dt><dd class="mono">{esc(detail.get("repo") or "未记录")}</dd></div>
      <div><dt>Trace ID</dt><dd class="mono mono-wrap">{esc(detail.get("trace_id") or "未记录")}</dd></div>
      <div><dt>Bundle hash</dt><dd class="mono mono-wrap">{esc(detail.get("bundle_hash") or "未记录")}</dd></div>
      <div><dt>Patch hash</dt><dd class="mono mono-wrap">{esc(detail.get("patch_hash") or "未记录")}</dd></div>
      <div><dt>PR</dt><dd>{esc(_pr_number("", str(pr_number))) if pr_number else "未记录"}</dd></div>
      <div><dt>开始时间</dt><dd class="mono">{esc(detail.get("started_at") or "未记录")}</dd></div>
      <div><dt>更新时间</dt><dd class="mono">{esc(detail.get("updated_at") or "未记录")}</dd></div>
    </dl>
    {_push_merge_block(detail.get("push"), detail.get("merge"))}
    <dl class="config-list">
      {''.join(f'<div><dt class="mono">{esc(field)}</dt><dd>{esc(source)}</dd></div>' for field, source in (detail.get("sources") or {}).items())}
    </dl>
  </div>
</details>
"""


def evidence_page(data: dict[str, Any]) -> str:
    files = data.get("files") or []
    broken_files = int(data.get("broken_files") or 0)
    chain_ok = broken_files == 0 and bool(files)
    records = _run_records()
    if files:
        file_rows = "\n".join(
            '<div class="chain-file">'
            f'<span class="chain-dot" data-tone="{"bad" if item.get("broken_line") is not None else "good"}"></span>'
            f'<span class="mono">{esc(item.get("file", ""))}</span>'
            f'<span class="muted">{esc(item.get("chained", 0))} 条 · {esc("哈希链断裂" if item.get("broken_line") is not None else "哈希链连续")}</span>'
            f'<span class="chain-check" data-tone="{"bad" if item.get("broken_line") is not None else "good"}">'
            f'{"✗" if item.get("broken_line") is not None else "✓"}</span>'
            '</div>'
            for item in files
        )
        file_block = f'<div class="chain-list">{file_rows}</div>'
    else:
        file_block = _empty("未采集审计文件（未接入 / 目录为空）")

    events = data.get("events") or []
    try:
        raw_events = load_audit_entries(7)[:20]
    except OSError:
        raw_events = []
    event_source = raw_events or events
    if events:
        event_rows = "\n".join(
            '<li class="timeline-item">'
            f'<span class="timeline-dot" data-tone="{esc(_event_tone(item))}"></span>'
            '<div class="timeline-body">'
            f'<div class="timeline-head"><span class="mono muted">{esc(_short_time(item.get("timestamp")))}</span>'
            f'<strong>{esc(_event_label(item))}</strong></div>'
            f'<div class="muted mono">{esc(_event_detail(item, records.get(str(item.get("run_id") or "")) or {}))}</div>'
            '</div></li>'
            for item in event_source
        )
        event_block = f'<ol class="timeline-list">{event_rows}</ol>'
    else:
        event_block = _empty("暂无审计事件（未采集）")

    runs = data.get("runs") or []
    pr_ci_items = data.get("pr_ci_items") or _pr_ci_items_from_records(records)
    visible_runs = runs[:3]
    if visible_runs:
        run_block = '<div class="evidence-run-list">' + "".join(
            _evidence_run_row(run, records) for run in visible_runs
        ) + "</div>"
        if len(runs) > len(visible_runs):
            run_block += (
                f'<p class="panel-note"><a class="text-link" href="/dashboard/product/runs">'
                f"查看全部 {len(runs)} 条 Run Record →</a></p>"
            )
    else:
        run_block = _empty("暂无 Run Record")
    active_prs = [item for item in pr_ci_items if item.get("merge_state") != "merged"][:3]
    if not active_prs:
        active_prs = pr_ci_items[:3]
    pr_rows = "".join(
        '<div class="evidence-pr-row">'
        f'<span class="chain-dot" data-tone="{"good" if item.get("ci_state") == "success" else "bad"}"></span>'
        f'<strong class="mono">{esc(_pr_number(str(item.get("pr_url") or ""), "PR"))}</strong>'
        f'<span class="muted">{esc(item.get("pr_ci_label") or "")}</span></div>'
        for item in active_prs
    )
    pr_section = (
        '<div class="evidence-pr-section"><h3>PR / CI 状态</h3>'
        + (pr_rows or '<p class="muted">暂无 PR/CI 记录</p>')
        + '<p class="panel-note">只展示 Run Record 已有字段；不发起 GitHub 实时调用。</p></div>'
    )

    return f"""
<section class="stat-band" aria-label="证据链概览">
  {_stat("审计文件", data.get("file_count", 0))}
  {_stat_tone("断裂文件", broken_files, "good" if broken_files == 0 else "bad")}
  {_stat("关键事件", data.get("event_count", 0))}
  {_stat("Run Record", data.get("run_count", 0))}
</section>
<section class="panel">
  <div class="panel-head">
    <h2>审计链校验</h2>
    {_pill("✓ 链完整" if chain_ok else "✗ 链异常", "good" if chain_ok else "bad")}
    <span class="muted">复用 app.audit.wal.verify_audit_dir（校验最新 5 个文件）</span>
  </div>
  {file_block}
  <div class="manual-verify"><span class="muted">手工复现</span>
    <code class="mono">{esc(data.get("verify_command", "python scripts/verify_audit_chain.py"))}</code></div>
  {_source_note(data.get("source_note", ""))}
</section>
<div class="evidence-grid">
  <section class="panel">
    <div class="panel-head">
      <h2>关键事件</h2>
      <span class="muted">最近 20 条审计记录，自动派生，非人工标注</span>
    </div>
    {event_block}
  </section>
  <section class="panel">
    <div class="panel-head"><h2>Run Record 链接</h2></div>
    {run_block}
    {pr_section}
  </section>
</div>
"""


def _evidence_run_row(run: dict[str, Any], records: dict[str, dict[str, Any]]) -> str:
    run_id = str(run.get("run_id") or "")
    record = records.get(run_id) or {}
    state = str(record.get("state") or "")
    state_label = _run_state_label(
        state,
        str(run.get("state_label") or STATE_LABELS.get(state, "")),
    )
    pr_label = _pr_number(str(run.get("pr_url") or "")) or _payload_pr_label(record)
    return (
        f'<a class="evidence-run-row" href="/dashboard/product/runs/{quote(run_id, safe="")}">'
        f'<strong class="mono">{esc(run_id)}</strong>'
        f'<span class="muted">{esc(state_label)}'
        + (f' · {esc(pr_label)}' if pr_label else "")
        + '</span><span class="row-arrow" aria-hidden="true">→</span></a>'
    )


def _pr_ci_items_from_records(records: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for run_id, payload in records.items():
        push = payload.get("push") if isinstance(payload.get("push"), dict) else {}
        pull_request = (
            push.get("pull_request")
            if isinstance(push.get("pull_request"), dict)
            else {}
        )
        pr_url = str(pull_request.get("url") or "")
        if not pr_url:
            continue
        merge = payload.get("merge") if isinstance(payload.get("merge"), dict) else {}
        ci_state = str(merge.get("ci_state") or "")
        failing = [
            item
            for item in (merge.get("ci_failing") or [])
            if isinstance(item, dict) and str(item.get("name") or "")
        ]
        if ci_state == "success":
            label = "checks 全绿 · 可合并"
        elif failing:
            label = f"ci_failing · {len(failing)} 项失败"
        elif ci_state in ("failure", "failed"):
            label = "ci_failing"
        elif ci_state:
            label = f"ci_state={ci_state}"
        else:
            label = "checks 未采集"
        items.append(
            {
                "run_id": run_id,
                "pr_url": pr_url,
                "pr_number": pull_request.get("number"),
                "ci_state": ci_state,
                "merge_state": str(merge.get("state") or ""),
                "pr_ci_label": label,
            }
        )
    items.sort(
        key=lambda item: (
            1 if item.get("merge_state") == "merged" else 0,
            0 if item.get("ci_state") == "success" else 1,
            str(item.get("run_id") or ""),
        )
    )
    return items


def _event_label(item: dict[str, Any]) -> str:
    guard_action = str(item.get("guard_action") or "").strip().lower()
    decision = str(item.get("hitl_decision") or item.get("decision") or "").strip().lower()
    intent = str(item.get("intent") or "")
    lifecycle_action = str(item.get("action") or "").strip().lower()
    to_state = str(item.get("to_state") or "").strip().lower()
    merge_state = str(item.get("merge_state") or "").strip().lower()
    if decision in ("approved", "approve") or lifecycle_action == "approved":
        return "审批通过"
    if decision in ("rejected", "reject") or lifecycle_action in (
        "approval_rejected",
        "rejected",
    ):
        return "审批退回"
    if lifecycle_action == "merge_sync":
        if merge_state == "merged" or to_state == "merged":
            return "合并完成"
        if merge_state == "ci_failed":
            return "CI 失败"
        if merge_state == "failed":
            return "合并失败"
        if merge_state == "rejected":
            return "审批退回"
        if merge_state == "awaiting_approval" or to_state == "awaiting_merge_approval":
            return "进入合并审批"
    if lifecycle_action == "done":
        if to_state == "merged":
            return "合并完成"
        if to_state in ("waiting_ci", "awaiting_merge_approval"):
            return "推送完成"
    if lifecycle_action == "awaiting_push_approval":
        return "进入审批队列"
    if lifecycle_action == "stale_push_approval_expired":
        return "推送审批过期"
    if lifecycle_action == "created":
        return "运行已创建"
    if lifecycle_action == "abandoned":
        return "运行已放弃"
    if lifecycle_action == "failure":
        return "运行失败"
    if lifecycle_action == "preflight_blocked":
        return "预检拦截"
    if lifecycle_action in ("merged", "push_merged") or to_state == "merged":
        return "合并完成"
    if lifecycle_action in ("pushed", "push_done") or (
        guard_action in ("allow", "pass") and to_state == "waiting_ci"
    ):
        return "推送完成"
    if guard_action in ("allow", "pass") and "merge" in intent.lower():
        return "合并完成"
    if guard_action in ("allow", "pass") and "push" in intent.lower():
        return "推送完成"
    if guard_action in ("allow", "pass") and "ci" in intent.lower():
        return "CI 通过"
    if lifecycle_action in ("ci_success", "ci_passed"):
        return "CI 通过"
    if guard_action in ("deny", "block", "reject"):
        return "门禁拦截"
    if guard_action:
        return guard_action
    return intent or lifecycle_action or "审计事件"


def _event_tone(item: dict[str, Any]) -> str:
    label = _event_label(item)
    if "退回" in label or "拒绝" in label or "拦截" in label or "失败" in label or "过期" in label:
        return "bad"
    if "通过" in label or "完成" in label or "成功" in label:
        return "good"
    return "info"


def _event_detail(item: dict[str, Any], payload: dict[str, Any] | None = None) -> str:
    payload = payload or {}
    run_id = str(item.get("run_id") or "")
    parts: list[str] = [run_id or "run 未记录"]
    label = _event_label(item)
    pr_label = _payload_pr_label(payload) if payload else ""
    state = str(payload.get("state") or "") if payload else ""
    state_label = (
        _run_state_label(state, STATE_LABELS.get(state, state))
        if payload and state
        else ""
    )
    verification = (
        payload.get("verification")
        if isinstance(payload.get("verification"), dict)
        else {}
    )
    exit_code = verification.get("exit_code")
    operator = str(item.get("operator") or item.get("approver") or "")
    gate = str(item.get("gate") or "")
    if payload and label == "合并完成":
        if pr_label:
            parts.append(pr_label)
        if state_label:
            parts.append(state_label)
        parts.append(f"证据 {_payload_evidence_count(payload)} 项")
        checks = _payload_checks_text(payload)
        if checks:
            parts.append(checks)
    elif payload and label == "CI 通过":
        checks = _payload_checks_text(payload)
        if checks:
            parts.append(checks)
        elif state_label:
            parts.append(state_label)
    elif payload and label == "推送完成":
        if pr_label:
            parts.append(pr_label)
        if exit_code is not None:
            parts.append(f"退出码 {exit_code}")
        elif state_label:
            parts.append(state_label)
        parts.append(f"证据 {_payload_evidence_count(payload)} 项")
    elif payload and label == "审批通过":
        if state_label:
            parts.append(state_label)
        if operator:
            parts.append(f"审批人 {operator}")
        if gate:
            parts.append(gate)
    elif payload and label == "审批退回":
        if pr_label:
            parts.append(pr_label)
        if exit_code is not None:
            parts.append(f"验证命令退出码 {exit_code}")
        if state_label:
            parts.append(state_label)
        if operator:
            parts.append(f"审批人 {operator}")
    else:
        for value in (pr_label, state_label):
            if value:
                parts.append(value)
        for key in (
            "operator",
            "approver",
            "gate",
            "decision",
            "hitl_decision",
            "guard_action",
        ):
            value = str(item.get(key) or "")
            if value:
                parts.append(value)
    if len(parts) == 1:
        for key in ("intent", "agent_name"):
            value = str(item.get(key) or "")
            if value:
                parts.append(value)
    return " · ".join(parts) or "—"


def _pr_ci_row(item: dict[str, Any]) -> str:
    pr_label = _pr_number(str(item.get("pr_url") or ""), f"#{item.get('pr_number')}" if item.get("pr_number") else "未记录")
    ci_state = str(item.get("ci_state") or "")
    merge_state = str(item.get("merge_state") or "")
    failing = [str(name) for name in (item.get("failing_checks") or []) if name]
    if merge_state == "merged":
        pill, pill_tone = "已合并", "neutral"
    elif ci_state == "success":
        pill, pill_tone = "ci_state = success", "good"
    elif ci_state in ("failure", "failed") or failing:
        pill, pill_tone = f"ci_failing · {len(failing)} 项失败" if failing else "ci_failing", "bad"
    else:
        pill, pill_tone = item.get("checks_label") or "未采集", "neutral"
    if merge_state == "merged":
        evidence_count = item.get("evidence_count")
        ready = (
            f"合并审批已通过 · 证据 {evidence_count} 项"
            if isinstance(evidence_count, int)
            else "合并审批已通过"
        )
        ready_class = "muted"
    elif ci_state == "success":
        ready, ready_class = "checks 全绿 · 待合并审批（批准合并后执行）", "ready-info"
    else:
        ready, ready_class = "未就绪 · checks 未全绿，不进入合并审批", "ready-danger"
    check_names = ("ci / test", "ci / lint", "ci / audit-chain")
    failing_names = set(failing)
    checks: list[tuple[str, str]] = []
    for name in check_names:
        if ci_state == "success":
            checks.append((name, "pass"))
        elif failing_names:
            checks.append((name, "fail" if name in failing_names else "pass"))
        elif ci_state:
            checks.append((name, "fail" if name == "ci / test" else "unknown"))
        else:
            checks.append((name, "unknown"))
    marks = {"pass": "✓", "fail": "✗", "unknown": "–"}
    results = {"pass": "通过", "fail": "失败", "unknown": "未采集"}
    check_cells = "".join(
        f'<div class="check-cell{" is-fail" if status == "fail" else (" is-unknown" if status == "unknown" else "")}">'
        f'<span class="check-mark">{marks[status]}</span>'
        f'<span class="mono">{esc(name)}</span>'
        f'<span class="muted">{results[status]}</span></div>'
        for name, status in checks
    )
    external = (
        f'<a class="external-link" href="{esc(item["pr_url"])}" rel="noreferrer noopener" aria-label="打开 PR">↗</a>'
        if str(item.get("pr_url") or "").startswith(("http://", "https://"))
        else '<span class="external-link muted" aria-hidden="true">↗</span>'
    )
    meta = " · ".join(part for part in (str(item.get("branch") or ""), str(item.get("run_id") or "")) if part)
    return (
        '<div class="pr-card">'
        '<div class="pr-card-head">'
        f'<strong class="pr-title">{esc(pr_label)}</strong>'
        f'<span class="muted mono">{esc(meta or item.get("repo") or "")}</span>'
        + _pill(pill, pill_tone)
        + external
        + '</div>'
        f'<p class="pr-ready {ready_class}">{esc(ready)}</p>'
        f'<div class="pr-checks">{check_cells}</div>'
        '</div>'
    )


def pr_ci_page(data: dict[str, Any]) -> str:
    items = data.get("items") or []
    records = _run_records()
    enriched: list[dict[str, Any]] = []
    for item in items:
        view = dict(item)
        record = records.get(str(item.get("run_id") or "")) or {}
        if not view.get("branch"):
            view["branch"] = _payload_branch(record)
        if not isinstance(view.get("evidence_count"), int):
            view["evidence_count"] = _payload_evidence_count(record) if record else None
        enriched.append(view)
    ordered = sorted(
        enriched,
        key=lambda item: (
            2
            if str(item.get("merge_state") or "") == "merged"
            else (0 if str(item.get("ci_state") or "") == "success" else 1)
        ),
    )
    if ordered:
        body = '<div class="pr-list">' + "\n".join(_pr_ci_row(item) for item in ordered) + "</div>"
    else:
        body = _empty("暂无 PR/CI 记录（未采集）")
    return f"""
<section class="stat-band" aria-label="PR/CI 概览">
  {_stat("PR 记录", data.get("count", 0))}
  {_stat("数据来源", "Run Record")}
</section>
<section class="panel">
  <div class="panel-head">
    <h2>PR / CI 状态</h2>
    <span class="muted">只展示 Run Record 已有字段；不发起 GitHub 实时调用</span>
  </div>
  {body}
  {_source_note(data.get("source_note", ""))}
  <div class="prci-notes">
    <p class="panel-note">Mergeable 未记录：Run Record 未存储该字段；Checks 取自 MergeRecord.ci_state / ci_failing。</p>
    <p class="panel-note">合并执行仍须走审批队列的「批准合并」+ dialog 决定原因 / 审批令牌。本页只读展示，不在本页直接合并。</p>
  </div>
</section>
"""


def _fmt_null(value: Any) -> str:
    return "—" if value is None else str(value)


def _fmt_rate(value: Any) -> str:
    return "—" if value is None else f"{float(value) * 100:.1f}%"


def _fmt_seconds(value: Any) -> str:
    return "—" if value is None else f"{float(value):.1f} s"


def _kpi_card(label: str, value: Any, *, definition: str, source: str, sample: str) -> str:
    return (
        '<details class="kpi-card"><summary>'
        f'<span class="stat-label">{esc(label)}</span>'
        f'<strong class="stat-value">{esc(value)}</strong></summary>'
        '<div class="kpi-def">'
        f'<p>{esc(definition)}</p>'
        f'<p class="muted">来源：{esc(source)}</p>'
        f'<p class="muted">样本：{esc(sample)}</p>'
        "</div></details>"
    )


def approval_center_page(
    summary: dict[str, Any],
    history: dict[str, Any],
    queue: dict[str, Any],
    *,
    window: str = "7d",
) -> str:
    """审批与交付运营中心：数据状态条 + KPI 带 + 待审批列表 + 审批历史 + 口径。"""
    source = summary.get("source") or {}
    approval = summary.get("approval") or {}
    runs = summary.get("runs") or {}
    merge_approval = summary.get("merge_approval") or {}
    definitions = approval.get("definitions") or {}

    run_status = source.get("run_status") or "uncollected"
    audit_status = source.get("audit_status") or "uncollected"
    run_status_label = {"ok": "正常", "partial": "部分", "uncollected": "未采集"}.get(run_status, run_status)
    audit_status_label = {"ok": "正常", "partial": "部分", "uncollected": "未采集"}.get(audit_status, audit_status)
    status_tone = {"ok": "good", "partial": "warn", "uncollected": "neutral"}.get(audit_status, "neutral")

    status_bar = f"""
<section class="panel panel-status" aria-label="数据状态">
  <div class="panel-head"><h2>数据状态</h2></div>
  <dl class="config-list">
    <div><dt>生成时刻</dt><dd class="mono">{esc(summary.get("generated_at") or "—")}</dd></div>
    <div><dt>窗口</dt><dd class="mono">{esc(summary.get("window", {}).get("key", "—"))}（{esc(summary.get("window", {}).get("start") or "∞")} → {esc(summary.get("window", {}).get("end") or "—")}，UTC）</dd></div>
    <div><dt>数据截止</dt><dd class="mono">{esc(summary.get("data_as_of") or "未采集")}</dd></div>
    <div><dt>Run 来源</dt><dd>{_pill(f"{run_status_label}（{source.get('run_records', '—')} 条）", "good" if run_status == "ok" else ("warn" if run_status == "partial" else "neutral"))}</dd></div>
    <div><dt>审计来源</dt><dd>{_pill(f"{audit_status_label}（{source.get('audit_files', '—')} 文件）", status_tone)}</dd></div>
    <div><dt>数据目录</dt><dd class="mono mono-wrap">{esc(str(source.get("run_dir") or ""))}<br>{esc(str(source.get("log_dir") or ""))}</dd></div>
  </dl>
  <p class="panel-note">刷新链接：<a class="text-link" href="/dashboard/product/approvals?window={esc(window)}">重新读取</a> · 窗口切换：<a class="text-link" href="/dashboard/product/approvals?window=7d">7d</a> / <a class="text-link" href="/dashboard/product/approvals?window=30d">30d</a> / <a class="text-link" href="/dashboard/product/approvals?window=all">all</a></p>
</section>
"""

    pending = summary.get("pending") or {}
    latency = approval.get("latency_seconds") or {}
    merge_latency = merge_approval.get("latency_seconds") or {}
    in_flight = runs.get("in_flight") or {}
    retries = runs.get("retries") or {}

    items = queue.get("items") or []
    records = _run_records()
    sidecars = _push_sidecars()
    enriched_items: list[dict[str, Any]] = []
    for item in items:
        view = dict(item)
        run_id = str(view.get("run_id") or "")
        record = records.get(run_id) or {}
        if not view.get("branch"):
            view["branch"] = _payload_branch(record)
        if not isinstance(view.get("verification"), dict):
            view["verification"] = _payload_verification(record)
        if not isinstance(view.get("evidence_count"), int):
            view["evidence_count"] = _payload_evidence_count(record) if record else None
        if "self_approval_blocked" in view:
            blocked = bool(view["self_approval_blocked"])
        else:
            blocked = view.get("approval_type") == "push" and _push_self_approval_blocked(
                sidecars.get(run_id)
            )
        view["self_approval_blocked"] = blocked
        enriched_items.append(view)
    items = enriched_items
    queue_total = queue.get("count")
    if not isinstance(queue_total, int):
        queue_total = len(items)
    push_count = queue.get("push_count")
    if not isinstance(push_count, int):
        push_count = sum(1 for item in items if item.get("approval_type") == "push")
    merge_count = queue.get("merge_count")
    if not isinstance(merge_count, int):
        merge_count = sum(1 for item in items if item.get("approval_type") == "merge")

    kpi_band = f"""
<section class="stat-band" aria-label="审批队列概览">
  {_stat("待审批总数", queue_total)}
  {_stat("待推送审批", push_count)}
  {_stat_tone("待合并审批", merge_count, "accent")}
  {_stat("数据来源", "Run Record")}
</section>
"""

    detail_kpi_band = f"""
<section class="stat-band kpi-band" aria-label="关键指标">
  {_kpi_card("在途 live/stale/unknown", f"{_fmt_null(in_flight.get('live'))}/{_fmt_null(in_flight.get('stale'))}/{_fmt_null(in_flight.get('unknown'))}", definition="非终态且非挂起态的 run 按心跳年龄判定存活", source="心跳文件 <run_id>.heartbeat", sample=f"窗口 {window}")}
  {_kpi_card("窗口内审批请求", _fmt_null(approval.get("requests")), definition=str(definitions.get("requests", "")), source="审计 delivery_lifecycle", sample=f"窗口 {window}")}
  {_kpi_card("人工批准 / 拒绝", f"{_fmt_null(approval.get('approved'))} / {_fmt_null(approval.get('rejected'))}", definition="推送审批的人工决定（approved / approval_rejected）", source="审计 delivery_lifecycle", sample=f"窗口 {window}")}
  {_kpi_card("过期清理 / 未决", f"{_fmt_null(approval.get('expired'))} / {_fmt_null(approval.get('unresolved'))}", definition="过期清理为清扫事件或 approval_timed_out；未决为截止时仍无结果", source="审计 + Run 快照", sample=f"窗口 {window}")}
  {_kpi_card("放行率", _fmt_rate(approval.get("pass_rate")), definition=str(definitions.get("pass_rate", "")), source="approved/(approved+rejected)", sample=f"{_fmt_null(approval.get('approved'))}+{_fmt_null(approval.get('rejected'))} 条人工决定")}
  {_kpi_card("审批时延 p50/p90", f"{_fmt_seconds(latency.get('p50'))} / {_fmt_seconds(latency.get('p90'))}", definition=str(definitions.get("latency_seconds", "")), source="request→decision（仅人工决定）", sample=f"样本 {_fmt_null(latency.get('samples'))}")}
  {_kpi_card("交付成功率", _fmt_rate(runs.get("success_rate")), definition="merged/(merged+failed+budget_exhausted+rejected+needs_human)；abandoned 与在途不进分母", source="Run 快照", sample=f"窗口 {window}")}
  {_kpi_card("失败运行 / 重试", f"{_fmt_null(runs.get('by_state', {}).get('failed'))} / {_fmt_null(retries.get('total'))}", definition="失败运行数与 retry: 前缀重试数", source="Run 快照 request.source_ref", sample=f"窗口 {window}")}
</section>
"""

    # 待审批列表
    if items:
        ordered_items = sorted(items, key=lambda item: bool(item.get("self_approval_blocked")))
        pending_rows = "\n".join(_queue_card(item) for item in ordered_items)
        pending_body = f"""
  <div class="queue-rows">{pending_rows}</div>"""
    else:
        pending_body = _empty("暂无待审批运行")
    pending_section = f"""
<section class="panel">
  <div class="panel-head">
    <h2>审批队列</h2>
    <span class="muted">仅列出状态为待推送 / 待合并的 DeliveryRun，无记录时不填充 mock</span>
  </div>
  {pending_body}
  {_source_note(queue.get("source_note", ""))}
</section>
"""

    notes = "".join(f"<li>{esc(note)}</li>" for note in (summary.get("notes") or []))
    definitions_panel = f"""
<details class="fold-panel">
  <summary>口径与边界（展开查看定义）</summary>
  <div class="panel">
    <ul class="demo-steps">
      <li>过期（expired）是过期巡检/批量清理的清扫时间或 approval_timed_out，不是审批截止时间，绝不进入审批时延。</li>
      <li>旧审计事件可能没有操作者（approver/operator 缺失），如实显示「未记录」，不从 run_id/session_id 推断。</li>
      <li>审计可能缺文件；合并审批来自 run 快照的 merge.transitions 同步副本，可能滞后于 Postgres。</li>
      <li>默认 7d 窗口在数据陈旧的部署里可能为 0，这是真实事实而非故障。</li>
      <li>Web 写动作有三类：关闭并放弃、推送决定（决定写入后由 CLI 异步消费）、合并决定（直接触发 GitHub 合并，不可回滚）；Web 身份是部署级令牌 + label，自审批按 GitHub login 白名单比对；交付生命周期审计 channel 因领域层硬编码仍为 feishu。</li>
      {notes}
    </ul>
  </div>
</details>
"""

    queue_gate = (items[0].get("gate") if items else {}) or {}
    allowlist_gate = queue_gate.get("allowlist") if isinstance(queue_gate.get("allowlist"), dict) else {}
    self_approval_gate = queue_gate.get("self_approval") if isinstance(queue_gate.get("self_approval"), dict) else {}
    allowlist_now = str(allowlist_gate.get("label") or "未记录")
    allowlist_source = str(allowlist_gate.get("source") or "")
    self_now = str(self_approval_gate.get("label") or "未记录")
    self_source = str(self_approval_gate.get("source") or "")

    footer = f"""
<section class="panel approval-gates-panel">
  <div class="panel-head"><h2>门禁口径</h2></div>
  <dl class="config-list">
    <div><dt>过期</dt><dd>推送审批取 <span class="mono">.push-approvals</span> 侧车 expires_at；合并审批无有效期字段，显示未记录。</dd></div>
    <div><dt>白名单</dt><dd title="{esc(allowlist_source)}">读取 <span class="mono">settings.hitl_approver_ids</span>；为空时区分 insecure 放行与默认拒绝。当前：{esc(allowlist_now)}</dd></div>
    <div><dt>自审批</dt><dd title="{esc(self_source)}">读取 <span class="mono">settings.feishu_operator_open_id</span>；未配置时如实标注无法校验。当前：{esc(self_now)}</dd></div>
  </dl>
</section>
<details class="fold-panel approval-history-fold">
  <summary>证据与复核（展开查看运行手册）</summary>
  <div class="panel">
    <dl class="config-list">
      <div><dt>证据卡</dt><dd><pre class="code-block">{esc('uv run python scripts/verify_approval_execution.py --run-dir <dir> --log-dir <dir> --out docs/acceptance/approval-execution-<ts>')}</pre></dd></div>
      <div><dt>运行手册</dt><dd>契约 plans/w-p2-approval-execution.md；live 边界 docs/acceptance/w-p2-approval-execution-live.md</dd></div>
    </dl>
  </div>
</details>
<details class="fold-panel approval-history-fold">
  <summary>审批历史与证据复核（展开查看原始字段与运行手册）</summary>
  <div class="panel">
    {_ops_history_block(history)}
    <dl class="config-list">
      <div><dt>证据卡</dt><dd><pre class="code-block">{esc('uv run python scripts/verify_approval_execution.py --run-dir <dir> --log-dir <dir> --out docs/acceptance/approval-execution-<ts>')}</pre></dd></div>
      <div><dt>运行手册</dt><dd>契约 plans/w-p2-approval-execution.md；live 边界 docs/acceptance/w-p2-approval-execution-live.md</dd></div>
      <div><dt>写动作口径</dt><dd>Web 支持三类写动作：关闭并放弃、推送决定（需活进程心跳+侧车+共享 Redis）、合并决定（需共享 MergeStore+GitHub token，远端写不可回滚）；身份为部署级令牌+GitHub login 白名单，交付生命周期审计的 channel 仍为 feishu（领域层已知限制）。</dd></div>
    </dl>
  </div>
</details>
<dialog id="abandon-dialog" class="abandon-dialog" aria-labelledby="abandon-title">
  <form id="abandon-form">
    <h3 id="abandon-title">关闭并放弃运行 <span class="mono mono-wrap" id="abandon-run-id"></span></h3>
    <label class="form-stack-label">放弃原因（必填，1–500 字）
      <textarea id="abandon-reason" maxlength="500" rows="3" required></textarea>
    </label>
    <label class="form-stack-label">审批令牌 <span class="muted">（仅本次请求使用，不落盘）</span>
      <input id="abandon-token" type="password" autocomplete="off" required>
    </label>
    <div class="form-row">
      <button type="button" class="btn btn-ghost" id="abandon-cancel">取消</button>
      <button type="submit" class="btn btn-danger" id="abandon-confirm">确认放弃</button>
    </div>
    <p class="form-hint" id="abandon-status" role="status"></p>
  </form>
</dialog>
<dialog id="push-dialog" class="approval-dialog" aria-labelledby="push-title">
  <form id="push-form">
    <h3 id="push-title"><span id="push-action-label">批准推送</span> · <span class="mono mono-wrap" id="push-run-id"></span></h3>
    <p class="dialog-context" id="push-context"></p>
    <span class="visually-hidden" id="push-repo"></span>
    <span class="visually-hidden" id="push-type"></span>
    <span class="visually-hidden" id="push-hitl-id"></span>
    <span class="visually-hidden" id="push-bundle"></span>
    <span class="visually-hidden" id="push-expires"></span>
    <label class="form-stack-label">决定原因 *
      <textarea id="push-reason" maxlength="500" rows="3" required placeholder="填写本次决定的原因，将随审批记录保存"></textarea>
    </label>
    <label class="form-stack-label">审批令牌 *
      <input id="push-token" type="password" autocomplete="off" required>
    </label>
    <div class="form-row dialog-actions">
      <button type="button" class="btn btn-ghost" id="push-cancel">取消</button>
      <button type="submit" class="btn btn-primary" id="push-confirm">确认批准推送</button>
    </div>
    <p class="form-hint danger-hint">批准将立即调用 GitHub 合并该 PR，远端写不可回滚，且仅对上述 head_sha 生效。</p>
    <p class="form-hint" id="push-status" role="status"></p>
  </form>
</dialog>
<dialog id="merge-dialog" class="approval-dialog" aria-labelledby="merge-title">
  <form id="merge-form">
    <h3 id="merge-title"><span id="merge-action-label">批准合并</span> · <span class="mono mono-wrap" id="merge-run-id"></span></h3>
    <p class="dialog-context" id="merge-context"></p>
    <span class="visually-hidden" id="merge-repo"></span>
    <span class="visually-hidden" id="merge-pr"></span>
    <span class="visually-hidden" id="merge-head-sha"></span>
    <span class="visually-hidden" id="merge-confirm-sha"></span>
    <span class="visually-hidden" id="merge-bundle"></span>
    <span class="visually-hidden" id="merge-ci"></span>
    <span class="visually-hidden" id="merge-state"></span>
    <label class="form-stack-label">决定原因 *
      <textarea id="merge-reason" maxlength="500" rows="3" required placeholder="填写本次决定的原因，将随审批记录保存"></textarea>
    </label>
    <label class="form-stack-label">审批令牌 *
      <input id="merge-token" type="password" autocomplete="off" required>
    </label>
    <label class="form-check"><input type="checkbox" id="merge-confirm-check"> 确认合并：我已核对证据与 checks，同意执行合并</label>
    <div class="form-row dialog-actions">
      <button type="button" class="btn btn-ghost" id="merge-cancel">取消</button>
      <button type="submit" class="btn btn-primary" id="merge-confirm" disabled>确认批准合并</button>
    </div>
    <p class="form-hint" id="merge-status" role="status"></p>
  </form>
</dialog>
"""

    metrics_fold = f"""
<details class="fold-panel approval-history-fold">
  <summary>数据状态与窗口指标（展开查看）</summary>
  <div class="panel">
    {status_bar}
    {detail_kpi_band}
  </div>
</details>
"""

    return kpi_band + pending_section + footer + metrics_fold + definitions_panel


def _ops_history_block(history: dict[str, Any]) -> str:
    history_items = history.get("items") or []
    if not history_items:
        return _empty("窗口内无审批事件")
    rows = "\n".join(
        "<tr>"
        f'<td data-label="时间" class="mono mono-wrap">{esc(item.get("at") or "未记录")}</td>'
        f'<td data-label="Run ID" class="mono mono-wrap">{_run_detail_link(item.get("run_id"))}</td>'
        f'<td data-label="类型">{_pill(item.get("type") or "", "accent")}</td>'
        f'<td data-label="事件">{_pill(item.get("event") or "", "info")}</td>'
        f'<td data-label="操作者">{esc(item.get("operator") or "未记录")}</td>'
        f'<td data-label="门禁">{esc(item.get("gate") or "未记录")}</td>'
        f'<td data-label="来源">{esc(item.get("source") or "")}</td>'
        "</tr>"
        for item in history_items
    )
    return f"""
  <p class="panel-note">审批历史 · 窗口内最近 {esc(history.get("limit", 50))} 条审批相关事件，按时间降序</p>
  <div class="table-wrap table-wrap-responsive">
    <table class="data-table responsive-stack">
      <thead><tr><th>时间</th><th>Run ID</th><th>类型</th><th>事件</th><th>操作者</th><th>门禁</th><th>来源</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>
  </div>"""


def _queue_card(item: dict[str, Any]) -> str:
    approval_type = str(item.get("approval_type") or "")
    state = str(item.get("state") or "")
    state_label = str(item.get("state_label") or "")
    run_id = str(item.get("run_id") or "")
    pr_url = str(item.get("pr_url") or "")
    pr_label = _pr_number(pr_url)
    merge = item.get("merge") if isinstance(item.get("merge"), dict) else {}
    merge_state = str(merge.get("state") or "")
    liveness = str(item.get("liveness") or "unknown")
    self_blocked = bool(item.get("self_approval_blocked"))
    expiry_status = str((item.get("gate", {}).get("expiry") or {}).get("status") or "")
    can_push = (
        approval_type == "push"
        and liveness == "live"
        and bool(item.get("has_push_sidecar"))
        and bool(item.get("push_hitl_id"))
        and expiry_status != "expired"
        and not self_blocked
    )
    can_merge = (
        approval_type == "merge"
        and merge_state == "awaiting_approval"
        and not self_blocked
    )
    buttons: list[str] = []
    no_sidecar_note = ""
    if approval_type == "push" and can_push:
        run_attr = esc(run_id)
        push_attrs = (
            f'data-push-hitl="{esc(item.get("push_hitl_id") or "")}"'
            f' data-push-repo="{esc(item.get("repo") or "")}"'
            f' data-push-type="{esc(item.get("approval_type_label") or "")}"'
            f' data-push-branch="{esc(item.get("branch") or "")}"'
            f' data-push-bundle="{esc(item.get("bundle_hash") or "")}"'
            f' data-push-expires="{esc(str(item.get("expires_at") or ""))}"'
        )
        buttons.append(
            f'<button class="btn btn-primary btn-sm" type="button" data-push-approve="{run_attr}"'
            f' data-push-kind="approve" {push_attrs}>批准推送</button>'
        )
        buttons.append(
            f'<button class="btn btn-ghost btn-sm" type="button" data-push-reject="{run_attr}"'
            f' data-push-kind="reject" {push_attrs}>拒绝</button>'
        )
    elif approval_type == "merge" and can_merge:
        run_attr = esc(run_id)
        ci_state = str(merge.get("ci_state") or "") or "未记录"
        failing = ", ".join(
            str(check.get("name") or "")
            for check in (merge.get("ci_failing") or [])
            if isinstance(check, dict) and check.get("name")
        )
        ci_text = ci_state + (f"（失败：{failing}）" if failing else "")
        merge_attrs = (
            f'data-merge-kind="approve" data-merge-repo="{esc(item.get("repo") or "")}"'
            f' data-merge-branch="{esc(item.get("branch") or "")}"'
            f' data-merge-pr="{esc(pr_url)}" data-merge-sha="{esc(str(merge.get("head_sha") or ""))}"'
            f' data-merge-bundle="{esc(item.get("bundle_hash") or "")}"'
            f' data-merge-ci="{esc(ci_text)}" data-merge-state="awaiting_approval"'
        )
        buttons.append(
            f'<button class="btn btn-primary btn-sm" type="button" data-merge-approve="{run_attr}"'
            f' {merge_attrs}>批准合并</button>'
        )
        buttons.append(
            f'<button class="btn btn-ghost btn-sm" type="button" data-merge-reject="{run_attr}"'
            f' data-merge-kind="reject" {merge_attrs}>拒绝</button>'
        )
    else:
        if approval_type == "push" and not item.get("has_push_sidecar") and liveness == "live":
            no_sidecar_note = '<span class="muted">无活进程侧车，Web 不能代批推送</span>'
        if not self_blocked and item.get("abandonable"):
            buttons.append(
                f'<button class="btn btn-ghost btn-sm" type="button" '
                f'data-abandon-run="{esc(run_id)}">关闭并放弃</button>'
            )
    if no_sidecar_note:
        buttons.append(no_sidecar_note)
    buttons.append(_evidence_button(run_id))
    branch = str(item.get("branch") or "")
    if approval_type == "push":
        title = (
            f'推送 {esc(branch)}'
            if branch
            else f'推送 {esc(item.get("repo") or "")}'
        )
        expiry_text = _expiry_minutes(item.get("expires_at")) or "有效期未记录"
        gate_line = f"{esc(expiry_text)} · {esc(_allowlist_line(item.get('gate') or {}))}"
    else:
        title = f'合并 {esc(pr_label or "PR")}' + (f" {esc(branch)}" if branch else "")
        gate_line = f"合并审批无有效期字段 · {esc(_allowlist_line(item.get('gate') or {}))}"
    pr_link = ""
    if str(pr_url).startswith(("http://", "https://")):
        pr_link = (
            '<a class="text-link" href="' + esc(pr_url) + '" rel="noreferrer noopener">PR</a>'
        )
    if self_blocked:
        buttons = [
            (
                f'<button class="btn btn-ghost btn-sm" type="button" disabled>'
                f'{"批准推送" if approval_type == "push" else "批准合并"}</button>'
            ),
            '<button class="btn btn-ghost btn-sm" type="button" disabled>拒绝</button>',
            _evidence_button(run_id),
        ]
    chip_label = state_label
    if approval_type == "push" and state == "ready_for_push_approval":
        chip_label = "待推送"
    elif approval_type == "merge" and state == "awaiting_merge_approval":
        chip_label = "待合并"
    meta_tail = (
        '<span class="queue-self-note">操作者与发起者相同 · 自审批已拦截，等待人工核验后处理</span>'
        if self_blocked
        else f'<span>{gate_line}{(" " + pr_link) if pr_link else ""}</span>'
    )
    return (
        '<div class="approval-row'
        + (" is-self-blocked" if self_blocked else "")
        + '">'
        '<div class="approval-row-main">'
        f'<div class="approval-line">{_pill(chip_label, _APPROVAL_TONE.get(approval_type, "info"))}'
        f'{_run_detail_link(run_id)} · {title}'
        '<div class="approval-actions">' + "".join(buttons) + '</div></div>'
        f'<div class="approval-meta"><span>{esc(_verification_line(item))}</span>'
        + meta_tail
        + '</div>'
        + '</div></div>'
    )


def approval_error_page(error_type: str, message: str, *, window: str = "7d") -> str:
    """未预期异常态（契约 §3.3）：独立错误区块，绝不渲染成空态。"""
    return f"""
<section class="panel panel-status" role="alert" aria-label="审批中心读取失败">
  <div class="panel-head"><h2>读取失败</h2></div>
  <p class="panel-note">审批中心聚合读取时发生未预期异常；本页不展示任何指标，这不是「未采集」或「窗口内无数据」。</p>
  <dl class="config-list">
    <div><dt>异常类型</dt><dd class="mono">{esc(error_type)}</dd></div>
    <div><dt>消息</dt><dd class="mono mono-wrap">{esc(message)}</dd></div>
  </dl>
  <p class="panel-note"><a class="text-link" href="/dashboard/product/approvals?window={esc(window)}">重试</a></p>
</section>
"""


def _pending_row(item: dict[str, Any]) -> str:
    liveness = item.get("liveness") or "unknown"
    liveness_label = {"live": "live", "stale": "stale", "unknown": "unknown"}.get(liveness, liveness)
    liveness_tone = {"live": "good", "stale": "warn", "unknown": "neutral"}[liveness_label]
    approval_type = item.get("approval_type") or ""
    actions: list[str] = []
    if approval_type == "push":
        expiry_status = str((item.get("gate", {}).get("expiry") or {}).get("status") or "")
        can_push = (
            liveness == "live"
            and bool(item.get("has_push_sidecar"))
            and bool(item.get("push_hitl_id"))
            and expiry_status != "expired"
        )
        if can_push:
            hitl_id = str(item.get("push_hitl_id") or "")
            run_id = esc(item["run_id"])
            bundle = esc(item.get("bundle_hash") or "")
            expires = esc(str(item.get("expires_at") or ""))
            actions.append(
                f'<button class="btn btn-success btn-sm" type="button" data-push-approve="{run_id}"'
                f' data-push-hitl="{esc(hitl_id)}" data-push-kind="approve"'
                f' data-push-repo="{esc(item.get("repo") or "")}"'
                f' data-push-type="{esc(item.get("approval_type_label") or "")}"'
                f' data-push-bundle="{bundle}" data-push-expires="{expires}">批准推送</button>'
            )
            actions.append(
                f'<button class="btn btn-danger btn-sm" type="button" data-push-reject="{run_id}"'
                f' data-push-hitl="{esc(hitl_id)}" data-push-kind="reject"'
                f' data-push-repo="{esc(item.get("repo") or "")}"'
                f' data-push-type="{esc(item.get("approval_type_label") or "")}"'
                f' data-push-bundle="{bundle}" data-push-expires="{expires}">拒绝</button>'
            )
        else:
            if liveness == "live" and not item.get("has_push_sidecar"):
                actions.append('<span class="muted">无活进程侧车，Web 不能代批推送</span>')
            if item.get("abandonable"):
                actions.append(
                    f'<button class="btn btn-danger btn-sm" type="button" '
                    f'data-abandon-run="{esc(item["run_id"])}">关闭并放弃</button>'
                )
    elif approval_type == "merge":
        merge = item.get("merge") or {}
        if str(merge.get("state") or "") == "awaiting_approval":
            run_id = esc(item["run_id"])
            pr_url = esc(item.get("pr_url") or "")
            bundle = esc(item.get("bundle_hash") or "")
            ci_state = esc(merge.get("ci_state") or "") or "未记录"
            failing = ", ".join(
                str(check.get("name") or "") for check in (merge.get("ci_failing") or [])
                if isinstance(check, dict) and check.get("name")
            )
            ci_text = ci_state + (f"（失败：{failing}）" if failing else "")
            head_sha = esc(str(merge.get("head_sha") or ""))
            actions.append(
                f'<button class="btn btn-success btn-sm" type="button" data-merge-approve="{run_id}"'
                f' data-merge-kind="approve" data-merge-repo="{esc(item.get("repo") or "")}"'
                f' data-merge-pr="{pr_url}" data-merge-sha="{head_sha}"'
                f' data-merge-bundle="{bundle}" data-merge-ci="{ci_text}"'
                f' data-merge-state="awaiting_approval">批准合并</button>'
            )
            actions.append(
                f'<button class="btn btn-danger btn-sm" type="button" data-merge-reject="{run_id}"'
                f' data-merge-kind="reject" data-merge-repo="{esc(item.get("repo") or "")}"'
                f' data-merge-pr="{pr_url}" data-merge-sha="{head_sha}"'
                f' data-merge-bundle="{bundle}" data-merge-ci="{ci_text}"'
                f' data-merge-state="awaiting_approval">拒绝</button>'
            )
        else:
            merge_state = str(merge.get("state") or "")
            label = {
                "merged": "已合并",
                "rejected": "已拒绝",
                "failed": "合并失败",
                "superseded": "已被取代",
            }.get(merge_state, "合并记录未同步")
            actions.append(f'<span class="muted">{esc(label)}</span>')
    if not actions and item.get("abandonable"):
        actions.append(
            f'<button class="btn btn-danger btn-sm" type="button" data-abandon-run="{esc(item["run_id"])}">'
            "关闭并放弃</button>"
        )
    action = " ".join(actions) if actions else '<span class="muted">该状态不可放弃</span>'
    merge_note = ""
    if approval_type == "merge":
        merge = item.get("merge") or {}
        merge_state = str(merge.get("state") or "未记录")
        ci_state = str(merge.get("ci_state") or "未记录")
        head_sha = str(merge.get("head_sha") or "未记录")
        merge_note = (
            f'<div class="muted mono mono-wrap">merge {esc(merge_state)} · CI {esc(ci_state)}'
            f' · {esc(head_sha)}</div>'
        )
    return (
        "<tr>"
        f'<td data-label="Run ID" class="mono mono-wrap">{_run_detail_link(item["run_id"])}</td>'
        f'<td data-label="Repo" class="mono">{esc(item["repo"])}</td>'
        f'<td data-label="状态">{_pill(item["state_label"], "info")}{merge_note}</td>'
        f'<td data-label="Bundle hash" class="mono mono-wrap">{esc(item["bundle_hash"])}</td>'
        f'<td data-label="审批类型">{_pill(item["approval_type_label"], "accent")}</td>'
        f'<td data-label="过期">{_gate_cell(item["gate"]["expiry"])}</td>'
        f'<td data-label="白名单">{_gate_cell(item["gate"]["allowlist"])}</td>'
        f'<td data-label="自审批">{_gate_cell(item["gate"]["self_approval"])}</td>'
        f'<td data-label="PR">{_pr_link(item["pr_url"], "PR")}</td>'
        f'<td data-label="存活">{_pill(liveness_label, liveness_tone)}</td>'
        f'<td data-label="操作">{action}</td>'
        "</tr>"
    )


__all__ = [
    "approval_center_page",
    "approval_error_page",
    "approvals_page",
    "evidence_page",
    "not_found_page",
    "pr_ci_page",
    "run_detail_page",
    "runs_page",
]
