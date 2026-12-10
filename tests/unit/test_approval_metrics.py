"""审批与交付运营中心纯函数聚合层的回归（W-P1 契约 §3.4）。

钉住口径的五件事：
1. cohort 恒等式：approved + rejected + expired + abandoned + unresolved = requests（AC2）；
2. 缺失语义：目录缺失是 null（未采集），窗口内 0 条是 0；比率分母 0 → null；
3. 过期清扫时间绝不进入审批时延（AC3）；
4. unknown 心跳存活不得当作 live（AC4）；
5. runs_without_audit / audit_last_event_at / audit_status 如实返回（AC5）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.services import approval_metrics as m

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _run(
    run_id: str,
    state: str,
    *,
    started_at: datetime = NOW - timedelta(days=5),
    updated_at: datetime | None = None,
    failure: dict | None = None,
    source_ref: str = "",
    repo: str = "owner/name",
) -> dict:
    return {
        "run_id": run_id,
        "state": state,
        "started_at": _iso(started_at),
        "updated_at": _iso(updated_at or started_at),
        "failure": failure,
        "request": {"repo": repo, "source_ref": source_ref},
    }


def _event(
    run_id: str,
    action: str,
    at: datetime,
    *,
    approver: str | None = None,
    agent_name: str = "delivery_lifecycle",
) -> dict:
    entry: dict = {
        "agent_name": agent_name,
        "action": action,
        "run_id": run_id,
        "timestamp": _iso(at),
    }
    if approver is not None:
        entry["approver"] = approver
    return entry


def _write_runs(directory: Path, payloads: list[dict]) -> None:
    for payload in payloads:
        path = directory / f"{payload['run_id']}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _write_events(directory: Path, events: list[dict], name: str = "audit-2026-12-09.jsonl") -> None:
    path = directory / name
    lines = [json.dumps(event, ensure_ascii=False) for event in events]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ── 窗口解析 ─────────────────────────────────────────────────────────


def test_parse_window_rejects_invalid() -> None:
    for key in ("", "3d", "weekly", "30D"):
        with pytest.raises(ValueError):
            m.parse_window(key)
    assert m.parse_window("7d") == "7d"
    assert m.parse_window("30d") == "30d"
    assert m.parse_window("all") == "all"


def test_window_bounds_all_has_no_start() -> None:
    start, end = m.window_bounds("all", NOW)
    assert start is None
    assert end == NOW


def test_window_bounds_30d_covers_half_open() -> None:
    start, end = m.window_bounds("30d", NOW)
    assert end == NOW
    assert start == NOW - timedelta(days=30)
    # [start, end)：start 包含、end 不包含
    assert m._in_window(start, start, end)
    assert not m._in_window(end, start, end)


# ── 时延（最近秩）────────────────────────────────────────────────────


def test_nearest_rank_matches_contract_examples() -> None:
    # 9 个样本：p50 取第 5 小、p90 取第 9 小（最近秩）。
    values = [float(i) for i in range(1, 10)]
    assert m.nearest_rank(values, 0.5) == 5.0
    assert m.nearest_rank(values, 0.9) == 9.0


def test_latency_summary_empty_is_all_none() -> None:
    assert m.latency_summary([]) == {"p50": None, "p90": None, "samples": 0}


# ── run / audit 读取与缺失语义 ───────────────────────────────────────


def test_read_run_dir_missing_is_uncollected(tmp_path: Path) -> None:
    result = m.read_run_dir(tmp_path / "nope")
    assert result["status"] == "uncollected"
    assert result["payloads"] == []
    assert result["unreadable"] == 0


def test_read_run_dir_empty_dir_is_uncollected(tmp_path: Path) -> None:
    result = m.read_run_dir(tmp_path)
    assert result["status"] == "uncollected"


def test_read_run_dir_bad_json_is_partial(tmp_path: Path) -> None:
    _write_runs(tmp_path, [_run("ok-run", "merged")])
    (tmp_path / "bad.json").write_text("{broken", encoding="utf-8")
    result = m.read_run_dir(tmp_path)
    assert result["status"] == "partial"
    assert len(result["payloads"]) == 1
    assert result["unreadable"] == 1


def test_read_audit_dir_missing_is_empty(tmp_path: Path) -> None:
    result = m.read_audit_dir(tmp_path / "nope")
    assert result["entries"] == []
    assert result["file_count"] == 0
    assert result["last_event_at"] is None


def test_read_audit_dir_skips_corrupt_lines(tmp_path: Path) -> None:
    _write_events(tmp_path, [_event("r1", "approved", NOW - timedelta(hours=2))])
    path = tmp_path / "audit-2026-12-09.jsonl"
    path.write_text(path.read_text(encoding="utf-8") + "{broken\n", encoding="utf-8")
    result = m.read_audit_dir(tmp_path)
    assert len(result["entries"]) == 1
    assert result["last_event_at"] is not None


# ── 推送审批 cohort ──────────────────────────────────────────────────


def test_cohort_identity_and_rates(tmp_path: Path) -> None:
    start = NOW - timedelta(days=30)
    events = [
        # approved（有人工决定，进时延）
        _event("r-approve", "awaiting_push_approval", start + timedelta(days=1)),
        _event("r-approve", "approved", start + timedelta(days=1, seconds=100), approver="alice"),
        # rejected
        _event("r-reject", "awaiting_push_approval", start + timedelta(days=2)),
        _event("r-reject", "approval_rejected", start + timedelta(days=2, seconds=50)),
        # expired（stale 事件）
        _event("r-stale", "awaiting_push_approval", start + timedelta(days=3)),
        _event("r-stale", "stale_push_approval_expired", start + timedelta(days=20)),
        # abandoned（run 已放弃且 updated >= request）
        _event("r-abandon", "awaiting_push_approval", start + timedelta(days=4)),
        # approval_timed_out → expired（历史清扫没写事件）
        _event("r-timeout", "awaiting_push_approval", start + timedelta(days=5)),
        # unresolved
        _event("r-open", "awaiting_push_approval", start + timedelta(days=6)),
    ]
    runs = [
        _run("r-abandon", "abandoned", started_at=start + timedelta(days=4),
             updated_at=start + timedelta(days=7),
             failure={"code": "abandoned", "message": "x"}),
        _run("r-timeout", "needs_human", started_at=start + timedelta(days=5),
             failure={"code": "approval_timed_out", "message": "stale"}),
    ]
    cohort = m.push_approval_cohort(events, runs, start=start, end=NOW)
    assert cohort["requests"] == 6
    assert cohort["approved"] == 1
    assert cohort["rejected"] == 1
    assert cohort["expired"] == 2  # r-stale + r-timeout
    assert cohort["abandoned"] == 1
    assert cohort["unresolved"] == 1
    # 恒等式（AC2）
    assert cohort["approved"] + cohort["rejected"] + cohort["expired"] + cohort["abandoned"] + cohort["unresolved"] == cohort["requests"]
    assert cohort["pass_rate"] == pytest.approx(0.5)
    assert cohort["expiry_rate"] == pytest.approx(2 / 6, abs=1e-3)
    # 时延只含人工决定：100s 与 50s（AC3：过期/放弃不进）。
    # 最近秩：n=2 时 p50 取第 1 小（50s），p90 取第 2 小（100s）。
    assert cohort["latency_seconds"]["samples"] == 2
    assert cohort["latency_seconds"]["p50"] == pytest.approx(50.0)
    assert cohort["latency_seconds"]["p90"] == pytest.approx(100.0)


def test_cohort_expired_and_abandoned_do_not_enter_latency(tmp_path: Path) -> None:
    start = NOW - timedelta(days=30)
    events = [
        _event("r-a", "awaiting_push_approval", start + timedelta(days=1)),
        _event("r-a", "stale_push_approval_expired", start + timedelta(days=25)),
    ]
    cohort = m.push_approval_cohort(events, [], start=start, end=NOW)
    assert cohort["expired"] == 1
    assert cohort["latency_seconds"] == {"p50": None, "p90": None, "samples": 0}


def test_cohort_zero_requests_has_null_rates() -> None:
    cohort = m.push_approval_cohort([], [], start=NOW - timedelta(days=7), end=NOW)
    assert cohort["requests"] == 0
    assert cohort["pass_rate"] is None
    assert cohort["expiry_rate"] is None


def test_cohort_all_expired_pass_rate_is_null(tmp_path: Path) -> None:
    start = NOW - timedelta(days=30)
    events = [
        _event("r-a", "awaiting_push_approval", start),
        _event("r-a", "stale_push_approval_expired", start + timedelta(days=10)),
        _event("r-b", "awaiting_push_approval", start),
        _event("r-b", "stale_push_approval_expired", start + timedelta(days=10)),
    ]
    cohort = m.push_approval_cohort(events, [], start=start, end=NOW)
    assert cohort["requests"] == 2
    assert cohort["expired"] == 2
    assert cohort["pass_rate"] is None
    assert cohort["expiry_rate"] == pytest.approx(1.0)


def test_cohort_approved_takes_priority_over_rejected(tmp_path: Path) -> None:
    """契约 §3.4 C：结果优先级 approved > approval_rejected。"""
    start = NOW - timedelta(days=30)
    events = [
        _event("r-both", "awaiting_push_approval", start + timedelta(days=1)),
        _event("r-both", "approval_rejected", start + timedelta(days=1, seconds=10)),
        _event("r-both", "approved", start + timedelta(days=1, seconds=20), approver="alice"),
    ]
    cohort = m.push_approval_cohort(events, [], start=start, end=NOW)
    assert cohort["requests"] == 1
    assert cohort["approved"] == 1
    assert cohort["rejected"] == 0


def test_cohort_repeated_request_counts_once(tmp_path: Path) -> None:
    start = NOW - timedelta(days=7)
    events = [
        _event("r-a", "awaiting_push_approval", start + timedelta(hours=1)),
        _event("r-a", "awaiting_push_approval", start + timedelta(hours=5)),
        _event("r-a", "approved", start + timedelta(hours=6), approver="bob"),
    ]
    cohort = m.push_approval_cohort(events, [], start=start, end=NOW)
    assert cohort["requests"] == 1
    assert cohort["approved"] == 1


def test_cohort_request_outside_window_not_counted(tmp_path: Path) -> None:
    start = NOW - timedelta(days=7)
    events = [
        _event("r-old", "awaiting_push_approval", start - timedelta(days=1)),
        _event("r-old", "approved", NOW - timedelta(hours=1), approver="bob"),
    ]
    cohort = m.push_approval_cohort(events, [], start=start, end=NOW)
    assert cohort["requests"] == 0


def test_cohort_ignores_other_agents_and_missing_run_id(tmp_path: Path) -> None:
    start = NOW - timedelta(days=7)
    events = [
        _event("r-x", "awaiting_push_approval", start + timedelta(hours=1), agent_name="chat"),
        _event("", "awaiting_push_approval", start + timedelta(hours=2)),
    ]
    cohort = m.push_approval_cohort(events, [], start=start, end=NOW)
    assert cohort["requests"] == 0


def test_cohort_abandoned_before_request_stays_unresolved(tmp_path: Path) -> None:
    start = NOW - timedelta(days=30)
    events = [_event("r-a", "awaiting_push_approval", start + timedelta(days=1))]
    runs = [
        _run("r-a", "abandoned", started_at=start - timedelta(days=1),
             updated_at=start - timedelta(hours=1),
             failure={"code": "abandoned", "message": "x"}),
    ]
    cohort = m.push_approval_cohort(events, runs, start=start, end=NOW)
    # updated_at < request_at：放弃在请求之前，不能当作放弃结果
    assert cohort["abandoned"] == 0
    assert cohort["unresolved"] == 1


# ── 合并审批 cohort ──────────────────────────────────────────────────


def _merge_run(
    run_id: str,
    transitions: list[dict],
    *,
    started_at: datetime = NOW - timedelta(days=5),
) -> dict:
    payload = _run(run_id, "merged", started_at=started_at)
    payload["merge"] = {"transitions": transitions}
    return payload


def test_merge_cohort_counts_approve_and_void(tmp_path: Path) -> None:
    start = NOW - timedelta(days=30)
    base = start + timedelta(days=1)
    runs = [
        _merge_run(
            "m-approve",
            [
                {"from": None, "to": "watching", "at": _iso(base)},
                {"from": "watching", "to": "awaiting_approval", "at": _iso(base + timedelta(hours=1))},
                {"from": "awaiting_approval", "to": "merging", "action": "approve", "at": _iso(base + timedelta(hours=2))},
            ],
        ),
        _merge_run(
            "m-void",
            [
                {"from": None, "to": "watching", "at": _iso(base)},
                {"from": "watching", "to": "awaiting_approval", "at": _iso(base + timedelta(hours=1))},
                {"from": "awaiting_approval", "to": "ci_failed", "action": "ci_red", "at": _iso(base + timedelta(hours=3))},
            ],
        ),
        _run("m-none", "merged"),  # 无 merge 字段：不参与合并 cohort
    ]
    cohort = m.merge_approval_cohort(runs, start=start, end=NOW)
    assert cohort["requests"] == 2
    assert cohort["approved"] == 1
    assert cohort["voided"] == 1
    assert cohort["rejected"] == 0
    assert cohort["unresolved"] == 0
    # 时延 = 1h = 3600s
    assert cohort["latency_seconds"]["samples"] == 1
    assert cohort["latency_seconds"]["p50"] == pytest.approx(3600.0)


def test_merge_cohort_request_outside_window_excluded(tmp_path: Path) -> None:
    start = NOW - timedelta(days=7)
    runs = [
        _merge_run(
            "m-old",
            [
                {"from": None, "to": "watching", "at": _iso(start - timedelta(days=2))},
                {"from": "watching", "to": "awaiting_approval", "at": _iso(start - timedelta(days=1))},
                {"from": "awaiting_approval", "to": "merging", "action": "approve", "at": _iso(NOW)},
            ],
        ),
    ]
    cohort = m.merge_approval_cohort(runs, start=start, end=NOW)
    assert cohort["requests"] == 0


# ── 心跳存活 ─────────────────────────────────────────────────────────


def _write_heartbeat(directory: Path, run_id: str, at: datetime) -> None:
    (directory / f"{run_id}.heartbeat").write_text(_iso(at) + "\n", encoding="utf-8")


def test_heartbeat_liveness_fresh_is_live(tmp_path: Path) -> None:
    _write_heartbeat(tmp_path, "r-live", NOW - timedelta(seconds=10))
    assert m.heartbeat_liveness(tmp_path, "r-live", now=NOW) == "live"


def test_heartbeat_liveness_old_is_stale(tmp_path: Path) -> None:
    _write_heartbeat(tmp_path, "r-stale", NOW - timedelta(seconds=300))
    assert m.heartbeat_liveness(tmp_path, "r-stale", now=NOW) == "stale"


def test_heartbeat_liveness_missing_or_corrupt_is_unknown(tmp_path: Path) -> None:
    assert m.heartbeat_liveness(tmp_path, "r-none", now=NOW) == "unknown"
    (tmp_path / "r-bad.heartbeat").write_text("not-a-timestamp", encoding="utf-8")
    assert m.heartbeat_liveness(tmp_path, "r-bad", now=NOW) == "unknown"


def test_heartbeat_liveness_honours_interval(tmp_path: Path) -> None:
    """存活阈值是 3 × 心跳间隔（契约 §3.4 F 的 DELIVERY_HEARTBEAT_S）。"""
    _write_heartbeat(tmp_path, "r-45s", NOW - timedelta(seconds=45))
    # 默认 30s → 阈值 90s：45s 仍算 live
    assert m.heartbeat_liveness(tmp_path, "r-45s", now=NOW) == "live"
    # 显式 10s → 阈值 30s：45s 已 stale
    assert m.heartbeat_liveness(tmp_path, "r-45s", now=NOW, interval_s=10) == "stale"


def test_heartbeat_interval_seconds_falls_back() -> None:
    assert m.heartbeat_interval_seconds(None) == 30.0
    assert m.heartbeat_interval_seconds("") == 30.0
    assert m.heartbeat_interval_seconds("15") == 15.0
    assert m.heartbeat_interval_seconds("not-a-number") == 30.0
    assert m.heartbeat_interval_seconds("-3") == 30.0


# ── 交付运行台账 ─────────────────────────────────────────────────────


def test_run_ledger_states_success_rate_and_retries(tmp_path: Path) -> None:
    start = NOW - timedelta(days=30)
    payloads = [
        _run("r-merged", "merged", started_at=start + timedelta(days=1), source_ref="retry:r0"),
        _run("r-failed", "failed", started_at=start + timedelta(days=1),
             failure={"code": "verify_failed", "message": "x"}),
        _run("r-abandoned", "abandoned", started_at=start + timedelta(days=1)),
        _run("r-old", "merged", started_at=start - timedelta(days=1)),
        _run("r-retry-merged", "merged", started_at=start + timedelta(days=2), source_ref="retry:r1"),
    ]
    ledger = m.run_ledger(payloads, run_dir=tmp_path, start=start, end=NOW, now=NOW)
    assert ledger["total_in_window"] == 4
    assert ledger["by_state"] == {"abandoned": 1, "failed": 1, "merged": 2}
    # 分母 = merged(2) + failed(1) = 3（abandoned 与窗外 run 不进）
    assert ledger["success_rate"] == pytest.approx(2 / 3, abs=1e-3)
    assert {"code": "verify_failed", "count": 1} in ledger["failure_codes"]
    assert ledger["retries"] == {"total": 2, "merged": 2}
    # 在途为 0：无心跳 → 不计入（不在 IN_FLIGHT_STATES）
    assert ledger["in_flight"] == {"live": 0, "stale": 0, "unknown": 0, "total": 0}


def test_run_ledger_in_flight_liveness_uses_heartbeat(tmp_path: Path) -> None:
    start = NOW - timedelta(days=1)
    payloads = [
        _run("f-live", "waiting_ci", started_at=start),
        _run("f-stale", "checking", started_at=start),
        _run("f-none", "implementing", started_at=start),
    ]
    _write_heartbeat(tmp_path, "f-live", NOW - timedelta(seconds=10))
    _write_heartbeat(tmp_path, "f-stale", NOW - timedelta(seconds=600))
    ledger = m.run_ledger(payloads, run_dir=tmp_path, start=start, end=NOW, now=NOW)
    assert ledger["in_flight"] == {"live": 1, "stale": 1, "unknown": 1, "total": 3}


def test_run_ledger_zero_denominator_success_rate_is_null(tmp_path: Path) -> None:
    start = NOW - timedelta(days=1)
    payloads = [_run("r-abandoned", "abandoned", started_at=start)]
    ledger = m.run_ledger(payloads, run_dir=tmp_path, start=start, end=NOW, now=NOW)
    assert ledger["success_rate"] is None


# ── 审计覆盖 ─────────────────────────────────────────────────────────


def test_audit_coverage_counts_runs_without_audit(tmp_path: Path) -> None:
    start = NOW - timedelta(days=7)
    events = [_event("r-audited", "created", NOW - timedelta(hours=3))]
    runs = [_run("r-audited", "merged"), _run("r-silent", "abandoned")]
    coverage = m.audit_coverage(
        events, runs, audit_files=1, unreadable_files=0,
        last_event_at=_iso(NOW - timedelta(hours=3)),
        start=start, end=NOW,
    )
    assert coverage["audit_status"] == "ok"
    assert coverage["runs_without_audit"] == 1
    assert coverage["audit_last_event_at"] == _iso(NOW - timedelta(hours=3))


def test_audit_coverage_partial_when_last_event_older_than_24h() -> None:
    start = NOW - timedelta(days=7)
    coverage = m.audit_coverage(
        [], [], audit_files=1, unreadable_files=0,
        last_event_at=_iso(NOW - timedelta(hours=25)),
        start=start, end=NOW,
    )
    assert coverage["audit_status"] == "partial"


def test_audit_coverage_uncollected_without_files() -> None:
    coverage = m.audit_coverage(
        [], [], audit_files=0, unreadable_files=0, last_event_at=None,
        start=NOW - timedelta(days=7), end=NOW,
    )
    assert coverage["audit_status"] == "uncollected"
    assert coverage["audit_last_event_at"] is None


# ── 汇总形状（§3.5）──────────────────────────────────────────────────


def test_compute_ops_summary_uncollected_dirs_use_null(tmp_path: Path) -> None:
    summary = m.compute_ops_summary(
        tmp_path / "no-runs", tmp_path / "no-logs", window="7d", now=NOW
    )
    assert summary["schema"] == 1
    assert summary["source"]["run_status"] == "uncollected"
    assert summary["source"]["audit_status"] == "uncollected"
    assert summary["pending"] == {"push": None, "merge": None, "total": None}
    assert summary["approval"]["requests"] is None
    assert summary["approval"]["pass_rate"] is None
    assert summary["runs"]["total_in_window"] is None
    assert summary["runs"]["success_rate"] is None
    assert summary["runs"]["in_flight"]["live"] is None
    assert summary["merge_approval"]["requests"] is None
    assert summary["window"]["key"] == "7d"
    assert summary["window"]["timezone"] == "UTC"
    assert summary["bounds"] == {"max_records": 2000, "truncated": False}


def test_compute_ops_summary_empty_window_zero_not_uncollected(tmp_path: Path) -> None:
    (tmp_path / "runs").mkdir()
    # run 是 40 天前：7d 窗口内 0 条是真实 0，不是「未采集」。
    _write_runs(tmp_path / "runs", [_run("r-1", "merged", started_at=NOW - timedelta(days=40))])
    (tmp_path / "logs").mkdir()
    _write_events(tmp_path / "logs", [_event("r-1", "created", NOW - timedelta(days=1))])
    summary = m.compute_ops_summary(tmp_path / "runs", tmp_path / "logs", window="7d", now=NOW)
    # 来源可读 → run_status=ok（不是 uncollected），数字按窗口过滤为 0。
    assert summary["source"]["run_status"] == "ok"
    assert summary["runs"]["total_in_window"] == 0
    assert summary["pending"]["push"] == 0


def test_compute_ops_summary_identity_holds_on_summary(tmp_path: Path) -> None:
    start = NOW - timedelta(days=30)
    (tmp_path / "logs").mkdir()
    events = [
        _event("r-1", "awaiting_push_approval", start + timedelta(days=1)),
        _event("r-1", "approved", start + timedelta(days=1, seconds=10), approver="a"),
        _event("r-2", "awaiting_push_approval", start + timedelta(days=2)),
        _event("r-2", "stale_push_approval_expired", start + timedelta(days=10)),
        _event("r-3", "awaiting_push_approval", start + timedelta(days=3)),
    ]
    _write_events(tmp_path / "logs", events)
    (tmp_path / "runs").mkdir()
    runs = [_run("r-1", "merged"), _run("r-2", "needs_human"), _run("r-3", "waiting_ci")]
    _write_runs(tmp_path / "runs", runs)
    summary = m.compute_ops_summary(tmp_path / "runs", tmp_path / "logs", window="30d", now=NOW)
    approval = summary["approval"]
    assert approval["requests"] == 3
    assert approval["approved"] + approval["rejected"] + approval["expired"] + approval["abandoned"] + approval["unresolved"] == 3


# ── 审批历史 ─────────────────────────────────────────────────────────


def test_approval_history_desc_and_limit_and_missing_operator(tmp_path: Path) -> None:
    start = NOW - timedelta(days=7)
    events = [
        _event("r-1", "awaiting_push_approval", start + timedelta(hours=1)),
        _event("r-1", "approved", start + timedelta(hours=2)),  # 旧事件无 approver
        _event("r-2", "approval_rejected", start + timedelta(hours=3), approver="alice"),
    ]
    runs = [_run("r-1", "merged", repo="owner/one"), _run("r-2", "rejected", repo="owner/two")]
    rows = m.approval_history(events, runs, start=start, end=NOW, limit=2)
    assert len(rows) == 2
    # 降序：最新在前
    assert rows[0]["at"] > rows[1]["at"]
    assert rows[0]["event"] == "rejected"
    assert rows[0]["operator"] == "alice"
    # 被截断的是最旧的一条
    assert rows[1]["event"] == "approved"
    assert rows[1]["operator"] == m.MISSING  # 旧事件无操作者 → 未记录，不推断
    assert rows[1]["repo"] == "owner/one"
    assert rows[0]["type"] == "push"


def test_approval_history_includes_merge_and_abandoned(tmp_path: Path) -> None:
    start = NOW - timedelta(days=7)
    events = [_event("r-1", "abandoned", start + timedelta(hours=1))]
    merge_run = _run("r-m", "merged")
    merge_run["merge"] = {
        "approver": "bob",
        "transitions": [
            {"from": None, "to": "watching", "at": _iso(start + timedelta(hours=1))},
            {"from": "watching", "to": "awaiting_approval", "at": _iso(start + timedelta(hours=2))},
            {"from": "awaiting_approval", "to": "merging", "action": "approve", "at": _iso(start + timedelta(hours=4))},
        ],
    }
    rows = m.approval_history(events, [_run("r-1", "abandoned"), merge_run], start=start, end=NOW, limit=50)
    kinds = {(row["type"], row["event"]) for row in rows}
    assert ("push", "abandoned") in kinds
    assert ("merge", "requested") in kinds
    assert ("merge", "approved") in kinds
    approved = next(row for row in rows if row["event"] == "approved")
    assert approved["operator"] == "bob"
