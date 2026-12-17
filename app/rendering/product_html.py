"""产品界面页面的服务端渲染（只读，无前端取数脚本）。

页面由路由在请求期取 ``app.services.product_surface`` 的聚合结果直接渲染：
没有外部 CDN、没有 JS 取数，空数据态就是真实数据为空时展示的文案。
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

from app.redact import redact, redact_value
from app.rendering.dashboard_html import esc

_TONE_BY_GATE = {
    "configured": "good",
    "verifiable": "good",
    "valid": "good",
    "insecure": "warn",
    "fail_closed": "bad",
    "expired": "bad",
    "not_recorded": "neutral",
}


def _pill(label: str, tone: str = "neutral") -> str:
    return f'<span class="status-pill" data-tone="{esc(tone)}">{esc(label)}</span>'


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
            f'<td data-label="状态">{_pill(item["state_label"], "info")}</td>'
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
  {_stat("待合并审批", data.get("merge_count", 0))}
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
    if runs:
        rows = "\n".join(
            "<tr>"
            f'<td data-label="Run ID" class="mono mono-wrap">'
            f'<a class="text-link" href="/dashboard/product/runs/{esc(run["run_id"])}">{esc(run["run_id"])}</a></td>'
            f'<td data-label="Repo" class="mono">{esc(run["repo"])}</td>'
            f'<td data-label="标题">{esc(run["title"]) or "—"}</td>'
            f'<td data-label="状态">{_pill(run["state_label"], "info")}</td>'
            f'<td data-label="失败码" class="mono">{esc(run["failure_code"]) or "—"}</td>'
            f'<td data-label="重试自" class="mono">{esc(run["retry_of"]) or "—"}</td>'
            f'<td data-label="Bundle hash" class="mono mono-wrap">{esc(run["bundle_hash"])}</td>'
            f'<td data-label="存活">{_liveness_cell(run)}</td>'
            f'<td data-label="审计">{"有" if run["has_audit"] else "无"}</td>'
            f'<td data-label="更新时间" class="mono">{esc(run["updated_at"]) or "未记录"}</td>'
            f'<td data-label="PR">{_pr_link(run["pr_url"], "PR")}</td>'
            "</tr>"
            for run in runs
        )
        body = f"""
  <div class="table-wrap table-wrap-responsive">
    <table class="data-table responsive-stack">
      <thead><tr><th>Run ID</th><th>Repo</th><th>标题</th><th>状态</th>
      <th>失败码</th><th>重试自</th><th>Bundle hash</th><th>存活</th><th>审计</th>
      <th>更新时间</th><th>PR</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>
  </div>"""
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
  <form class="filter-bar" method="get" action="/dashboard/product/runs">
    <label class="inline-field">状态
      <input class="input input-sm" name="state" value="{esc(filters.get("state", ""))}" placeholder="逗号分隔，如 needs_human,failed" autocomplete="off">
    </label>
    <label class="inline-field">失败码
      <input class="input input-sm" name="failure_code" value="{esc(filters.get("failure_code", ""))}" placeholder="如 approval_timed_out" autocomplete="off">
    </label>
    <label class="inline-field">窗口
      <select class="input input-sm" name="window">
        {_window_options(filters.get("window", "all"))}
      </select>
    </label>
    <label class="inline-field checkbox-field">
      <input type="checkbox" name="retry_only" value="true"{" checked" if filters.get("retry_only") else ""}>
      仅重试
    </label>
    <button class="btn btn-ghost btn-sm" type="submit">筛选</button>
  </form>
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
<a class="back-link" href="/dashboard/product/runs">← 返回 Run 列表</a>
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
    exit_code = verification.get("exit_code") if isinstance(verification, dict) else "未记录"
    failure = detail.get("failure")
    if isinstance(failure, dict):
        failure_block = (
            f'<dl class="config-list"><div><dt>失败码</dt><dd class="mono">{esc(failure.get("code") or "未记录")}</dd></div>'
            f'<div><dt>说明</dt><dd>{esc(failure.get("message") or "未记录")}</dd></div></dl>'
        )
    else:
        failure_block = _empty("无失败记录")
    sources = detail.get("sources") or {}
    source_rows = "\n".join(
        f'<div><dt class="mono">{esc(field)}</dt><dd>{esc(source)}</dd></div>'
        for field, source in sources.items()
    )
    return f"""
<a class="back-link" href="/dashboard/product/runs">← 返回 Run 列表</a>
<section class="stat-band" aria-label="Run 概览">
  {_stat("状态", detail.get("state_label", ""))}
  {_stat("Topology", detail.get("topology") or "未记录")}
  {_stat("尝试次数", len(detail.get("attempts") or []))}
  {_stat("验证退出码", exit_code)}
</section>
<section class="panel">
  <div class="panel-head"><h2 class="mono mono-wrap">{esc(detail.get("run_id", ""))}</h2></div>
  <dl class="config-list">
    <div><dt>Repo</dt><dd class="mono">{esc(detail.get("repo") or "未记录")}</dd></div>
    <div><dt>基础分支</dt><dd class="mono">{esc(detail.get("base_branch") or "未记录")}</dd></div>
    <div><dt>工作分支</dt><dd class="mono">{esc(detail.get("branch") or "未记录")}</dd></div>
    <div><dt>请求标题</dt><dd>{esc(detail.get("title") or "未记录")}</dd></div>
    <div><dt>目标</dt><dd>{esc(detail.get("goal") or "未记录")}</dd></div>
    <div><dt>Bundle hash</dt><dd class="mono mono-wrap">{esc(detail.get("bundle_hash") or "未记录")}</dd></div>
    <div><dt>Patch hash</dt><dd class="mono mono-wrap">{esc(detail.get("patch_hash") or "未记录")}</dd></div>
    <div><dt>开始时间</dt><dd class="mono">{esc(detail.get("started_at") or "未记录")}</dd></div>
    <div><dt>更新时间</dt><dd class="mono">{esc(detail.get("updated_at") or "未记录")}</dd></div>
    <div><dt>Trace ID</dt><dd class="mono mono-wrap">{esc(detail.get("trace_id") or "未记录")}</dd></div>
  </dl>
</section>
<section class="panel">
  <div class="panel-head"><h2>工具调用清单</h2></div>
  {_tool_calls_block(detail.get("tool_calls") or [], str(detail.get("tool_calls_note") or ""))}
</section>
<section class="panel">
  <div class="panel-head"><h2>验证命令与结果</h2></div>
  {_verification_block(verification if isinstance(verification, dict) else None)}
</section>
<section class="panel">
  <div class="panel-head"><h2>审批时间线</h2></div>
  {_timeline_block(detail.get("timeline") or [])}
</section>
<section class="panel">
  <div class="panel-head"><h2>推送与合并</h2></div>
  {_push_merge_block(detail.get("push"), detail.get("merge"))}
</section>
<section class="panel">
  <div class="panel-head"><h2>失败信息</h2></div>
  {failure_block}
</section>
<section class="panel">
  <div class="panel-head"><h2>字段来源</h2></div>
  <dl class="config-list">{source_rows}</dl>
</section>
"""


def evidence_page(data: dict[str, Any]) -> str:
    files = data.get("files") or []
    if files:
        file_rows = "\n".join(
            "<tr>"
            f'<td data-label="审计文件" class="mono mono-wrap">{esc(item.get("file", ""))}</td>'
            f'<td data-label="校验结果">{esc(item.get("state", ""))}</td>'
            f'<td data-label="带链行数" class="mono">{esc(item.get("chained", 0))}</td>'
            f'<td data-label="来源">{_source(str(item.get("source") or ""))}</td>'
            "</tr>"
            for item in files
        )
        file_block = f"""
  <div class="table-wrap table-wrap-responsive">
    <table class="data-table responsive-stack">
      <thead><tr><th>审计文件</th><th>校验结果</th><th>带链行数</th><th>来源</th></tr></thead>
      <tbody>{file_rows}</tbody>
    </table>
  </div>"""
    else:
        file_block = _empty("未采集审计文件（未接入 / 目录为空）")

    events = data.get("events") or []
    if events:
        event_rows = "\n".join(
            "<tr>"
            f'<td data-label="时间" class="mono mono-wrap">{esc(item.get("timestamp") or "未记录")}</td>'
            f'<td data-label="Agent" class="mono">{esc(item.get("agent_name") or "—")}</td>'
            f'<td data-label="意图">{esc(item.get("intent") or "—")}</td>'
            f'<td data-label="Guard">{esc(item.get("guard_action") or "—")}</td>'
            f'<td data-label="HITL 决策">{esc(item.get("hitl_decision") or "—")}</td>'
            "</tr>"
            for item in events
        )
        event_block = f"""
  <div class="table-wrap table-wrap-responsive">
    <table class="data-table responsive-stack">
      <thead><tr><th>时间</th><th>Agent</th><th>意图</th><th>Guard</th><th>HITL 决策</th></tr></thead>
      <tbody>{event_rows}</tbody>
    </table>
  </div>"""
    else:
        event_block = _empty("暂无审计事件（未采集）")

    runs = data.get("runs") or []
    if runs:
        run_block = '<div class="quick-links">' + "".join(
            f'<a class="quick-link" href="/dashboard/product/runs/{esc(run.get("run_id", ""))}">'
            f'<strong class="mono mono-wrap">{esc(run.get("run_id", ""))}</strong>'
            f'<span>{esc(run.get("repo") or "—")} · {esc(run.get("state_label") or "")}</span></a>'
            for run in runs
        ) + "</div>"
    else:
        run_block = _empty("暂无 Run Record")

    return f"""
<section class="stat-band" aria-label="证据链概览">
  {_stat("审计文件", data.get("file_count", 0))}
  {_stat("断裂文件", data.get("broken_files", 0))}
  {_stat("关键事件", data.get("event_count", 0))}
  {_stat("Run Record", data.get("run_count", 0))}
</section>
<section class="panel">
  <div class="panel-head">
    <h2>审计链校验</h2>
    <span class="muted">复用 app.audit.wal.verify_audit_dir（校验最新 5 个文件）</span>
  </div>
  {file_block}
  <dl class="config-list">
    <div><dt>手工复现</dt><dd><pre class="code-block">{esc(data.get("verify_command", "python scripts/verify_audit_chain.py"))}</pre>
    {_source("scripts/verify_audit_chain.py")}</dd></div>
    <div><dt>日志目录</dt><dd class="mono mono-wrap">{esc(data.get("log_dir", ""))}</dd></div>
  </dl>
  {_source_note(data.get("source_note", ""))}
</section>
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
</section>
"""


def _pr_ci_row(item: dict[str, Any]) -> str:
    pr_number = item.get("pr_number")
    pr_label = f"#{pr_number}" if pr_number else "未记录"
    return (
        "<tr>"
        f'<td data-label="Run ID" class="mono mono-wrap">'
        f'<a class="text-link" href="/dashboard/product/runs/{esc(item["run_id"])}">{esc(item["run_id"])}</a></td>'
        f'<td data-label="Repo" class="mono">{esc(item["repo"])}</td>'
        f'<td data-label="PR">{_pr_link(item["pr_url"], pr_label)}</td>'
        f'<td data-label="Head SHA" class="mono mono-wrap">{esc(item["head_sha"]) or "未记录"}</td>'
        f'<td data-label="Checks">{esc(item["checks_label"])}</td>'
        f'<td data-label="Mergeable">{esc(item["mergeable_label"])}</td>'
        f'<td data-label="合并状态">{esc(item["merge_state_label"])}</td>'
        f'<td data-label="审批人">{esc(item["approver"])}</td>'
        "</tr>"
    )


def pr_ci_page(data: dict[str, Any]) -> str:
    items = data.get("items") or []
    if items:
        rows = "\n".join(_pr_ci_row(item) for item in items)
        body = f"""
  <div class="table-wrap table-wrap-responsive">
    <table class="data-table responsive-stack">
      <thead><tr><th>Run ID</th><th>Repo</th><th>PR</th><th>Head SHA</th>
      <th>Checks</th><th>Mergeable</th><th>合并状态</th><th>审批人</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>
  </div>"""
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
  <p class="panel-note">Mergeable 未记录：Run Record 未存储该字段；Checks 取自 MergeRecord.ci_state / ci_failing。</p>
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

    kpi_band = f"""
<section class="stat-band kpi-band" aria-label="关键指标">
  {_kpi_card("待推送审批", _fmt_null(pending.get("push")), definition="当前 state=ready_for_push_approval 的 run 数（瞬时）", source="Run 快照", sample=f"窗口 {window}")}
  {_kpi_card("待合并审批", _fmt_null(pending.get("merge")), definition="当前 state=awaiting_merge_approval 的 run 数（瞬时）", source="Run 快照", sample=f"窗口 {window}")}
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
    items = queue.get("items") or []
    if items:
        pending_rows = "\n".join(_pending_row(item) for item in items)
        pending_body = f"""
  <div class="table-wrap table-wrap-responsive">
    <table class="data-table responsive-stack">
      <thead><tr><th>Run ID</th><th>Repo</th><th>状态</th><th>Bundle hash</th>
      <th>审批类型</th><th>过期</th><th>白名单</th><th>自审批</th><th>PR</th><th>存活</th><th>操作</th></tr></thead>
      <tbody>{pending_rows}</tbody>
    </table>
  </div>"""
    else:
        pending_body = _empty("暂无待审批运行")
    pending_section = f"""
<section class="panel">
  <div class="panel-head">
    <h2>待审批列表</h2>
    <span class="muted">Web 支持三类写动作：关闭并放弃、推送决定（需活进程心跳+侧车+共享 Redis）、合并决定（需共享 MergeStore+GitHub token，远端写不可回滚）；身份为部署级令牌+GitHub login 白名单，交付生命周期审计的 channel 仍为 feishu（领域层已知限制）</span>
  </div>
  {pending_body}
  {_source_note(queue.get("source_note", ""))}
</section>
"""

    # 审批历史
    history_items = history.get("items") or []
    if history_items:
        history_rows = "\n".join(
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
        history_body = f"""
  <div class="table-wrap table-wrap-responsive">
    <table class="data-table responsive-stack">
      <thead><tr><th>时间</th><th>Run ID</th><th>类型</th><th>事件</th><th>操作者</th><th>门禁</th><th>来源</th></tr></thead>
      <tbody>{history_rows}</tbody>
    </table>
  </div>"""
    else:
        history_body = _empty("窗口内无审批事件")
    history_section = f"""
<section class="panel">
  <div class="panel-head">
    <h2>审批历史</h2>
    <span class="muted">窗口内最近 {esc(history.get("limit", 50))} 条审批相关事件，按时间降序</span>
  </div>
  {history_body}
  {_source_note(history.get("source_note", ""))}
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

    footer = f"""
<section class="panel">
  <div class="panel-head"><h2>证据与复核</h2></div>
  <dl class="config-list">
    <div><dt>证据卡</dt><dd><pre class="code-block">{esc('uv run python scripts/verify_approval_execution.py --run-dir <dir> --log-dir <dir> --out docs/acceptance/approval-execution-<ts>')}</pre></dd></div>
    <div><dt>运行手册</dt><dd>契约 plans/w-p2-approval-execution.md；live 边界 docs/acceptance/w-p2-approval-execution-live.md</dd></div>
  </dl>
</section>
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
    <h3 id="push-title">推送决定 <span class="mono mono-wrap" id="push-run-id"></span></h3>
    <dl class="config-list">
      <div><dt>动作</dt><dd id="push-choice" class="mono"></dd></div>
      <div><dt>Repo</dt><dd id="push-repo" class="mono mono-wrap"></dd></div>
      <div><dt>审批类型</dt><dd id="push-type" class="mono"></dd></div>
      <div><dt>HITL ID</dt><dd id="push-hitl-id" class="mono mono-wrap"></dd></div>
      <div><dt>Bundle</dt><dd id="push-bundle" class="mono mono-wrap"></dd></div>
      <div><dt>有效期</dt><dd id="push-expires" class="mono mono-wrap"></dd></div>
    </dl>
    <p class="form-hint">批准仅写入决定，CLI 将在下一轮轮询消费；拒绝后运行落 REJECTED。</p>
    <label class="form-stack-label">决定原因（必填，1–500 字）
      <textarea id="push-reason" maxlength="500" rows="3" required></textarea>
    </label>
    <label class="form-stack-label">审批令牌
      <input id="push-token" type="password" autocomplete="off" required>
    </label>
    <div class="form-row">
      <button type="button" class="btn btn-ghost" id="push-cancel">取消</button>
      <button type="submit" class="btn btn-danger" id="push-confirm">确认提交</button>
    </div>
    <p class="form-hint" id="push-status" role="status"></p>
  </form>
</dialog>
<dialog id="merge-dialog" class="approval-dialog" aria-labelledby="merge-title">
  <form id="merge-form">
    <h3 id="merge-title">合并决定 <span class="mono mono-wrap" id="merge-run-id"></span></h3>
    <dl class="config-list">
      <div><dt>动作</dt><dd id="merge-choice" class="mono"></dd></div>
      <div><dt>Repo</dt><dd id="merge-repo" class="mono mono-wrap"></dd></div>
      <div><dt>PR</dt><dd id="merge-pr" class="mono mono-wrap"></dd></div>
      <div><dt>head_sha</dt><dd id="merge-head-sha" class="mono mono-wrap"></dd></div>
      <div><dt>Bundle</dt><dd id="merge-bundle" class="mono mono-wrap"></dd></div>
      <div><dt>CI</dt><dd id="merge-ci" class="mono mono-wrap"></dd></div>
      <div><dt>状态</dt><dd id="merge-state" class="mono"></dd></div>
    </dl>
    <p class="form-hint danger-hint">批准将立即调用 GitHub 合并该 PR，远端写不可回滚，且仅对上述 head_sha 生效。</p>
    <label class="form-stack-label">决定原因（必填，1–500 字）
      <textarea id="merge-reason" maxlength="500" rows="3" required></textarea>
    </label>
    <label class="form-check"><input type="checkbox" id="merge-confirm-check"> 我确认对 <span id="merge-confirm-sha" class="mono mono-wrap"></span> 执行上述动作</label>
    <label class="form-stack-label">审批令牌
      <input id="merge-token" type="password" autocomplete="off" required>
    </label>
    <div class="form-row">
      <button type="button" class="btn btn-ghost" id="merge-cancel">取消</button>
      <button type="submit" class="btn btn-danger" id="merge-confirm" disabled>确认提交</button>
    </div>
    <p class="form-hint" id="merge-status" role="status"></p>
  </form>
</dialog>
"""

    return status_bar + kpi_band + pending_section + history_section + definitions_panel + footer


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
