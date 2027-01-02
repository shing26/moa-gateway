"""渠道审批审计记录与只读回读（WD-CHANNEL-1 D；契约补充 F 起渠道无关）。

每次渠道卡片动作（生效 / 拒绝 / 过期 / 重复）都通过 ``app.audit.recorder``
写入既有哈希链；``channel`` 来自渠道适配器标识（飞书 ``feishu``、钉钉
``dingtalk`` 等，旧记录缺省兼容为 ``feishu``）。字段包含：channel、gate、decision/effective_decision、result、
reason、approver_open_id、operator、run_id、trace_id、hitl_id、bundle_hash、
head_sha、message_id、event_id、identity_verified、gate_mode、时间戳。

审计记录与证据链共用同一份审计 JSONL：既有证据链 API/页面会按
``agent_name=channel_approval`` 显示这些事件，本模块另提供按
``run_id`` / ``hitl_id`` 的精确回读（供 ``scripts/read_channel_evidence.py``
与 Verifier 复核）。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.audit.models import AuditEntry
from app.audit.recorder import record

logger = logging.getLogger("moa.audit.channel")

CHANNEL_APPROVAL_AGENT = "channel_approval"
CHANNEL_APPROVAL_INTENT = "channel_approval"


@dataclass(frozen=True)
class ChannelActionAudit:
    """一条渠道卡片动作的审计载荷（不可变，序列化由 AuditEntry 统一负责）。"""

    hitl_id: str = ""
    trace_id: str = ""
    run_id: str = ""
    session_id: str = ""
    gate: str = ""
    gate_mode: str = ""
    decision: str = ""
    effective_decision: str = ""
    result: str = "denied"
    reason: str = ""
    approver_open_id: str = ""
    operator: str = ""
    operator_kind: str = ""
    identity_verified: bool = False
    channel: str = "feishu"
    bundle_hash: str = ""
    head_sha: str = ""
    message_id: str = ""
    event_id: str = ""
    event_source: str = ""
    duration_ms: float = 0.0
    decided_at: str = ""

    def to_entry(self) -> AuditEntry:
        decided_at = self.decided_at or datetime.now(timezone.utc).isoformat()
        summary_parts = [
            f"channel={self.channel}",
            f"gate={self.gate or 'unknown'}",
            f"decision={self.decision or 'unknown'}",
            f"result={self.result}",
        ]
        if self.reason:
            summary_parts.append(f"reason={self.reason}")
        if self.gate_mode:
            summary_parts.append(f"gate_mode={self.gate_mode}")
        guard_action = f"channel_{self.result}_{self.decision or 'unknown'}"
        if self.reason:
            guard_action = f"{guard_action}_{self.reason}"
        extra: dict[str, Any] = {
            "hitl_id": self.hitl_id,
            "run_id": self.run_id,
            "channel": self.channel,
            "gate": self.gate,
            "gate_mode": self.gate_mode,
            "decision": self.decision,
            "effective_decision": self.effective_decision or self.decision,
            "result": self.result,
            "reason": self.reason,
            "approver_open_id": self.approver_open_id,
            "operator": self.operator,
            "operator_kind": self.operator_kind,
            "identity_verified": self.identity_verified,
            "bundle_hash": self.bundle_hash,
            "head_sha": self.head_sha,
            "message_id": self.message_id,
            "event_id": self.event_id,
            "event_source": self.event_source,
            "decided_at": decided_at,
        }
        return AuditEntry(
            trace_id=self.trace_id or self.hitl_id or self.run_id or "channel",
            session_id=self.session_id or self.run_id or self.hitl_id,
            agent_name=CHANNEL_APPROVAL_AGENT,
            agent_output=" ".join(summary_parts),
            intent=CHANNEL_APPROVAL_INTENT,
            guard_action=guard_action,
            guard_reason=self.reason,
            hitl_decision=self.effective_decision or self.decision,
            hitl_duration_ms=self.duration_ms,
            extra=extra,
        )


async def record_channel_action(audit: ChannelActionAudit) -> None:
    """写入哈希链审计；审计旁路失败只告警，不改变已生效决策。"""
    try:
        await record(audit.to_entry())
    except Exception:  # noqa: BLE001 - 审计旁路：任意失败只记录，不阻塞卡片动作
        logger.warning(
            "channel approval audit write failed hitl_id=%s", audit.hitl_id, exc_info=True
        )


def _iter_audit_rows(logs_dir: str | Path) -> list[dict[str, Any]]:
    directory = Path(logs_dir)
    rows: list[dict[str, Any]] = []
    if not directory.exists():
        return rows
    for path in sorted(directory.glob("audit-*.jsonl")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def _row_matches(
    row: dict[str, Any],
    *,
    run_id: str,
    hitl_id: str,
    trace_id: str,
    session_id: str = "",
) -> bool:
    if run_id and str(row.get("run_id") or "") == run_id:
        return True
    if hitl_id:
        for key in ("hitl_id", "trace_id", "task_id", "session_id"):
            if str(row.get(key) or "") == hitl_id:
                return True
    if trace_id and str(row.get("trace_id") or "") == trace_id:
        return True
    if session_id and str(row.get("session_id") or "") == session_id:
        return True
    return False


def channel_events_for(
    logs_dir: str | Path,
    *,
    run_id: str = "",
    hitl_id: str = "",
    trace_id: str = "",
    session_id: str = "",
) -> list[dict[str, Any]]:
    """按 run_id 或 hitl_id(trace_id) 捞渠道审批事件（按写入顺序）。"""
    if not any((run_id, hitl_id, trace_id, session_id)):
        return []
    return [
        row
        for row in _iter_audit_rows(logs_dir)
        if str(row.get("agent_name") or "") == CHANNEL_APPROVAL_AGENT
        and _row_matches(
            row,
            run_id=run_id,
            hitl_id=hitl_id,
            trace_id=trace_id,
            session_id=session_id,
        )
    ]


def evidence_records_for(
    logs_dir: str | Path,
    *,
    run_id: str = "",
    hitl_id: str = "",
    trace_id: str = "",
    session_id: str = "",
    limit: int = 200,
) -> list[dict[str, Any]]:
    """按同一组标识捞全部审计链记录（含渠道审批与任务/交付记录）。"""
    if not any((run_id, hitl_id, trace_id, session_id)):
        return []
    matched = [
        row
        for row in _iter_audit_rows(logs_dir)
        if _row_matches(
            row,
            run_id=run_id,
            hitl_id=hitl_id,
            trace_id=trace_id,
            session_id=session_id,
        )
    ]
    return matched[-limit:] if limit > 0 else matched


def _read_run_snapshot(run_dir: str | Path, run_id: str) -> dict[str, Any] | None:
    if not run_dir or not run_id:
        return None
    safe = "".join(char for char in run_id if char.isalnum() or char in {"-", "_", "."})
    if not safe or safe != run_id:
        return None
    path = Path(run_dir) / f"{safe}.json"
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _summarize_run(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    if payload is None:
        return None
    bundle = payload.get("bundle") if isinstance(payload.get("bundle"), dict) else {}
    push = payload.get("push") if isinstance(payload.get("push"), dict) else {}
    merge = payload.get("merge") if isinstance(payload.get("merge"), dict) else {}
    pr = push.get("pull_request") if isinstance(push.get("pull_request"), dict) else {}
    verification = (
        payload.get("verification")
        if isinstance(payload.get("verification"), dict)
        else None
    )
    verdicts = payload.get("verifier_verdicts")
    verdict_summary: list[dict[str, Any]] = []
    if isinstance(verdicts, list):
        for item in verdicts[-3:]:
            if isinstance(item, dict):
                verdict_summary.append(
                    {
                        "verdict": item.get("verdict", ""),
                        "summary": str(item.get("summary", ""))[:200],
                        "head_sha": item.get("head_sha", ""),
                    }
                )
    return {
        "run_id": payload.get("run_id", ""),
        "trace_id": payload.get("trace_id", ""),
        "repo": (
            payload.get("request", {}).get("repo", "")
            if isinstance(payload.get("request"), dict)
            else ""
        ),
        "branch": (
            payload.get("request", {}).get("branch", "")
            if isinstance(payload.get("request"), dict)
            else ""
        ),
        "state": payload.get("state", ""),
        "bundle_hash": bundle.get("bundle_hash", ""),
        "patch_hash": bundle.get("patch_hash", ""),
        "verify_exit_code": bundle.get("verify_exit_code", verification.get("exit_code") if verification else None),
        "verification": verification,
        "verifier_verdicts": verdict_summary,
        "push_pr_number": pr.get("number"),
        "push_head_sha": pr.get("head_sha", ""),
        "push_pr_url": pr.get("url", ""),
        "merge_state": merge.get("state", ""),
        "merge_head_sha": merge.get("head_sha", ""),
        "merge_bundle_hash": merge.get("bundle_hash", ""),
        "merge_approver": merge.get("approver", ""),
        "merge_merged_sha": merge.get("merged_sha", ""),
    }


def _chain_summary(logs_dir: str | Path, limit: int = 5) -> dict[str, Any]:
    try:
        from app.audit.wal import verify_audit_dir

        report = verify_audit_dir(Path(logs_dir), limit=limit)
    except Exception:  # noqa: BLE001 - 校验只是回读附加信息，失败不阻塞证据输出
        return {"files": [], "broken_files": 0, "error": "verify_failed"}
    files = [
        {"file": name, "broken_line": broken_line, "chained": chained}
        for name, (broken_line, chained) in report.items()
    ]
    return {
        "files": files,
        "broken_files": sum(1 for item in files if item["broken_line"] is not None),
    }


def readback_channel_evidence(
    logs_dir: str | Path,
    *,
    run_id: str = "",
    hitl_id: str = "",
    trace_id: str = "",
    run_dir: str | Path = "",
) -> dict[str, Any]:
    """回读「渠道审批事件 + 证据链记录 + run 快照摘要 + 审计链校验」。"""
    resolved_run_id = run_id
    channel_events = channel_events_for(
        logs_dir, run_id=run_id, hitl_id=hitl_id, trace_id=trace_id
    )
    if not resolved_run_id:
        for row in channel_events:
            if row.get("run_id"):
                resolved_run_id = str(row["run_id"])
                break
    records = evidence_records_for(
        logs_dir,
        run_id=resolved_run_id or run_id,
        hitl_id=hitl_id,
        trace_id=trace_id,
    )
    run_payload = _read_run_snapshot(run_dir, resolved_run_id)
    return {
        "query": {
            "run_id": run_id,
            "hitl_id": hitl_id,
            "trace_id": trace_id,
            "resolved_run_id": resolved_run_id,
            "logs_dir": str(logs_dir),
            "run_dir": str(run_dir) if run_dir else "",
        },
        "channel_events": channel_events,
        "channel_event_count": len(channel_events),
        "evidence_records": records,
        "evidence_record_count": len(records),
        "run": _summarize_run(run_payload),
        "audit_chain": _chain_summary(logs_dir),
    }
