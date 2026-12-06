"""产品界面页面的服务端渲染（只读，无前端取数脚本）。

页面由路由在请求期取 ``app.services.product_surface`` 的聚合结果直接渲染：
没有外部 CDN、没有 JS 取数，空数据态就是真实数据为空时展示的文案。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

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


def runs_page(data: dict[str, Any]) -> str:
    runs = data.get("runs") or []
    if runs:
        rows = "\n".join(
            "<tr>"
            f'<td data-label="Run ID" class="mono mono-wrap">'
            f'<a class="text-link" href="/dashboard/product/runs/{esc(run["run_id"])}">{esc(run["run_id"])}</a></td>'
            f'<td data-label="Repo" class="mono">{esc(run["repo"])}</td>'
            f'<td data-label="标题">{esc(run["title"]) or "—"}</td>'
            f'<td data-label="状态">{_pill(run["state_label"], "info")}</td>'
            f'<td data-label="Bundle hash" class="mono mono-wrap">{esc(run["bundle_hash"])}</td>'
            f'<td data-label="更新时间" class="mono">{esc(run["updated_at"]) or "未记录"}</td>'
            f'<td data-label="PR">{_pr_link(run["pr_url"], "PR")}</td>'
            "</tr>"
            for run in runs
        )
        body = f"""
  <div class="table-wrap table-wrap-responsive">
    <table class="data-table responsive-stack">
      <thead><tr><th>Run ID</th><th>Repo</th><th>标题</th><th>状态</th>
      <th>Bundle hash</th><th>更新时间</th><th>PR</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>
  </div>"""
    else:
        body = _empty("暂无 Run Record（未采集）")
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
  {body}
  {_source_note(data.get("source_note", ""))}
</section>
"""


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
      <thead><tr><th>时间</th><th>事件</th><th>详情</th></tr></thead>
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


__all__ = [
    "approvals_page",
    "evidence_page",
    "not_found_page",
    "pr_ci_page",
    "run_detail_page",
    "runs_page",
]
