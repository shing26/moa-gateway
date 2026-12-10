"""审批与交付运营中心的纯函数聚合层（W-P1）。

本模块是纯函数：只接收显式的目录路径与时间参数，读取落盘数据并聚合，
**不 import FastAPI、不读环境变量、不写任何状态**。所有口径按冻结契约
``plans/w-p1-approval-center.md`` §3.4 实现：

* 窗口 ``[start, end)``，``end = generated_at``，全部 UTC；
* 缺失语义：目录/文件缺失为 ``null``（未采集），窗口内 0 条为 ``0``（真实值）；
* 比率分母为 0 一律 ``null``，不填 0；
* 过期清扫时间（``stale_push_approval_expired``）绝不进入审批时延。

调用方（``app/services/product_surface.py``）负责把 ``settings`` 里的目录路径
传给本模块；路由层负责 HTTP 形状与鉴权。
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from apps.code_review_pipeline.delivery.heartbeat import read_age_s

#: 窗口键到天数的映射；``all`` 表示不设下界。
WINDOW_DAYS: dict[str, int | None] = {"7d": 7, "30d": 30, "all": None}

#: 推送审批 cohort 关心的审计动作（全部来自 ``agent_name == delivery_lifecycle``）。
PUSH_COHORT_ACTIONS = frozenset(
    {
        "awaiting_push_approval",
        "approved",
        "approval_rejected",
        "stale_push_approval_expired",
    }
)

#: 审批历史（§3.5 /approvals）允许出现的动作。
APPROVAL_HISTORY_ACTIONS = frozenset(
    {"awaiting_push_approval", "approved", "approval_rejected",
     "stale_push_approval_expired", "abandoned"}
)

#: 交付运行台账里的在途状态（非终态且非挂起态，§3.4 F）。
IN_FLIGHT_STATES = frozenset(
    {
        "preparing",
        "implementing",
        "checking",
        "verifier_review",
        "revising",
        "pushing",
        "waiting_ci",
        "merging",
    }
)

#: 交付成功率分母（§3.4 F）。``abandoned`` 与在途态不进入分母。
SUCCESS_DENOMINATOR = frozenset(
    {"merged", "failed", "budget_exhausted", "rejected", "needs_human"}
)

#: 合并审批 cohort 里的作废动作（§3.4 E，单列，不算人工决定）。
MERGE_VOID_ACTIONS = frozenset({"ci_red", "supersede", "fail"})

RETRY_PREFIX = "retry:"
MAX_RECORDS = 2000
DEFAULT_HEARTBEAT_INTERVAL_S = 30.0
HEARTBEAT_STALE_FACTOR = 3.0

MISSING = "未记录"
UNCOLLECTED = "未采集"


# ── 时间与窗口 ─────────────────────────────────────────────────────────


def parse_window(key: str) -> str:
    """校验窗口键；非法抛 ``ValueError``（路由转 400）。"""
    if key not in WINDOW_DAYS:
        raise ValueError(f"invalid window: {key!r} (expected 7d|30d|all)")
    return key


def parse_datetime(value: Any) -> datetime | None:
    """把 ISO 字符串解析成带时区的 UTC datetime；不可解析返回 ``None``。"""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def window_bounds(key: str, now: datetime) -> tuple[datetime | None, datetime]:
    """返回 ``(start, end)``；``all`` 时 ``start`` 为 ``None``。"""
    end = now
    days = WINDOW_DAYS[key]
    start = None if days is None else end - timedelta(days=days)
    return start, end


def _in_window(value: datetime, start: datetime | None, end: datetime) -> bool:
    return value < end and (start is None or value >= start)


def nearest_rank(values: list[float], fraction: float) -> float | None:
    """最近秩（nearest-rank）百分位；空序列返回 ``None``。"""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


def latency_summary(seconds: list[float]) -> dict[str, float | int | None]:
    """p50/p90（最近秩，保留 1 位小数）与样本数；样本 0 时三值全 ``None``。"""
    if not seconds:
        return {"p50": None, "p90": None, "samples": 0}
    p50 = nearest_rank(seconds, 0.5)
    p90 = nearest_rank(seconds, 0.9)
    return {
        "p50": round(p50, 1) if p50 is not None else None,
        "p90": round(p90, 1) if p90 is not None else None,
        "samples": len(seconds),
    }


# ── 只读装载 ───────────────────────────────────────────────────────────


def read_run_dir(run_dir: str | Path) -> dict[str, Any]:
    """读取全部 run 快照（只读，不写）。

    返回：``payloads``（可解析的 dict 列表，按 ``run_id`` 去重取后写）、
    ``unreadable``（不可解析条数）、``status``（ok/partial/uncollected）、
    ``truncated``（超过 ``MAX_RECORDS`` 是否被截断）与 ``note``。
    """
    root = Path(run_dir)
    if not root.is_dir():
        return {"payloads": [], "unreadable": 0, "status": "uncollected",
                "truncated": False, "note": f"{UNCOLLECTED}：Run 记录目录不存在（{root}）"}
    try:
        paths = sorted(root.glob("*.json"))
    except OSError as exc:
        return {"payloads": [], "unreadable": 0, "status": "uncollected",
                "truncated": False, "note": f"{UNCOLLECTED}：读取 Run 记录目录失败（{exc}）"}

    truncated = len(paths) > MAX_RECORDS
    payloads: list[dict[str, Any]] = []
    unreadable = 0
    seen: set[str] = set()
    for path in paths[:MAX_RECORDS]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            unreadable += 1
            continue
        if not isinstance(payload, dict):
            unreadable += 1
            continue
        run_id = str(payload.get("run_id") or "").strip()
        if not run_id:
            unreadable += 1
            continue
        if run_id in seen:
            continue
        seen.add(run_id)
        payloads.append(payload)

    if not paths:
        status = "uncollected"
        note = f"{UNCOLLECTED}：{root} 下没有 Run 记录文件"
    elif unreadable > 0:
        status = "partial"
        note = f"部分 Run 记录不可解析（{unreadable} 条）"
    else:
        status = "ok"
        note = ""
    return {"payloads": payloads, "unreadable": unreadable, "status": status,
            "truncated": truncated, "note": note}


def read_audit_dir(log_dir: str | Path) -> dict[str, Any]:
    """读取全部审计 JSONL 条目（只读，不写）。

    返回：``entries``（dict 列表）、``file_count``、``unreadable_files``、
    ``last_event_at``（最新事件时间字符串，无则 ``None``）。
    """
    root = Path(log_dir)
    if not root.is_dir():
        return {"entries": [], "file_count": 0, "unreadable_files": 0,
                "last_event_at": None}
    try:
        paths = sorted(root.glob("audit-*.jsonl"))
    except OSError:
        return {"entries": [], "file_count": 0, "unreadable_files": 0,
                "last_event_at": None}

    entries: list[dict[str, Any]] = []
    unreadable_files = 0
    last_event_at: datetime | None = None
    for path in paths:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            unreadable_files += 1
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue
            entries.append(data)
            parsed = parse_datetime(data.get("timestamp"))
            if parsed is not None and (last_event_at is None or parsed > last_event_at):
                last_event_at = parsed
    return {
        "entries": entries,
        "file_count": len(paths),
        "unreadable_files": unreadable_files,
        "last_event_at": last_event_at.isoformat() if last_event_at else None,
    }


# ── 推送审批 cohort（§3.4 B/C/D）───────────────────────────────────────


def _run_field(payload: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in payload:
            return payload[name]
    return None


def _failure_code(payload: dict[str, Any]) -> str | None:
    failure = payload.get("failure")
    if not isinstance(failure, dict):
        return None
    code = failure.get("code")
    return code if isinstance(code, str) and code.strip() else None


def _run_state(payload: dict[str, Any]) -> str:
    state = payload.get("state")
    return state if isinstance(state, str) else ""


def _run_updated_at(payload: dict[str, Any]) -> datetime | None:
    return parse_datetime(payload.get("updated_at"))


def _index_events(entries: list[dict[str, Any]]) -> dict[str, list[tuple[datetime, str, dict]]]:
    """按 run_id 索引 ``delivery_lifecycle`` 的推送审批事件，按时间升序。"""
    indexed: dict[str, list[tuple[datetime, str, dict]]] = {}
    for entry in entries:
        if entry.get("agent_name") != "delivery_lifecycle":
            continue
        action = entry.get("action")
        if action not in PUSH_COHORT_ACTIONS:
            continue
        parsed = parse_datetime(entry.get("timestamp"))
        if parsed is None:
            continue
        run_id = entry.get("run_id")
        if not isinstance(run_id, str) or not run_id.strip():
            continue
        indexed.setdefault(run_id, []).append((parsed, action, entry))
    for events in indexed.values():
        events.sort(key=lambda item: item[0])
    return indexed


def push_approval_cohort(
    entries: list[dict[str, Any]],
    run_payloads: list[dict[str, Any]],
    *,
    start: datetime | None,
    end: datetime,
) -> dict[str, Any]:
    """按请求时间建 cohort 并解析唯一结果（§3.4 B/C/D 的优先级顺序）。

    ``requests`` 恒等于 ``approved + rejected + expired + abandoned +
    unresolved``（AC2 恒等式）。
    """
    events_by_run = _index_events(entries)
    runs_by_id = {str(p.get("run_id")): p for p in run_payloads}

    requests: dict[str, datetime] = {}
    for run_id, events in events_by_run.items():
        for parsed, action, _entry in events:
            if action == "awaiting_push_approval" and _in_window(parsed, start, end):
                requests[run_id] = parsed
                break

    approved = rejected = expired = abandoned = unresolved = 0
    latencies: list[float] = []
    for run_id, request_at in requests.items():
        events = events_by_run.get(run_id, [])
        # 契约 §3.4 C 的结果优先级：approved 先于 approval_rejected。
        # 每个动作取窗口内最早一条，避免同一 run 多次进入审批时用后一次决定。
        approved_event = next(
            ((parsed, action) for parsed, action, _entry in events if action == "approved"),
            None,
        )
        rejected_event = next(
            (
                (parsed, action)
                for parsed, action, _entry in events
                if action == "approval_rejected"
            ),
            None,
        )
        decision = approved_event or rejected_event
        has_stale = any(action == "stale_push_approval_expired" for _t, action, _e in events)
        run = runs_by_id.get(run_id)

        if decision is not None and decision[1] == "approved":
            approved += 1
            latencies.append((decision[0] - request_at).total_seconds())
        elif decision is not None and decision[1] == "approval_rejected":
            rejected += 1
            latencies.append((decision[0] - request_at).total_seconds())
        elif has_stale:
            expired += 1
        elif run is not None and _run_state(run) == "abandoned":
            updated = _run_updated_at(run)
            if updated is not None and updated >= request_at:
                abandoned += 1
            else:
                unresolved += 1
        elif run is not None and _failure_code(run) == "approval_timed_out":
            expired += 1
        else:
            unresolved += 1

    requests_count = len(requests)
    decided = approved + rejected
    pass_rate = approved / decided if decided else None
    expiry_rate = expired / requests_count if requests_count else None
    return {
        "requests": requests_count,
        "approved": approved,
        "rejected": rejected,
        "expired": expired,
        "abandoned": abandoned,
        "unresolved": unresolved,
        "pass_rate": round(pass_rate, 3) if pass_rate is not None else None,
        "expiry_rate": round(expiry_rate, 3) if expiry_rate is not None else None,
        "latency_seconds": latency_summary(latencies),
    }


# ── 合并审批 cohort（§3.4 E）───────────────────────────────────────────


def merge_approval_cohort(
    run_payloads: list[dict[str, Any]],
    *,
    start: datetime | None,
    end: datetime,
) -> dict[str, Any]:
    """从 run 快照的 ``merge.transitions`` 解析合并审批 cohort。"""
    requests = approved = rejected = voided = unresolved = 0
    latencies: list[float] = []
    for payload in run_payloads:
        merge = payload.get("merge")
        if not isinstance(merge, dict):
            continue
        transitions = merge.get("transitions")
        if not isinstance(transitions, list):
            continue
        request_at: datetime | None = None
        decision: tuple[datetime, str] | None = None
        voided_here = False
        for transition in transitions:
            if not isinstance(transition, dict):
                continue
            to = transition.get("to")
            frm = transition.get("from")
            action = transition.get("action")
            at = parse_datetime(transition.get("at"))
            if request_at is None and to == "awaiting_approval" and at is not None \
                    and _in_window(at, start, end):
                request_at = at
            if request_at is not None and frm == "awaiting_approval" and at is not None:
                if action in ("approve", "reject") and decision is None:
                    decision = (at, str(action))
                elif action in MERGE_VOID_ACTIONS:
                    voided_here = True
                    break
        if request_at is None:
            continue
        requests += 1
        if voided_here:
            voided += 1
        elif decision is None:
            unresolved += 1
        elif decision[1] == "approve":
            approved += 1
            latencies.append((decision[0] - request_at).total_seconds())
        else:
            rejected += 1
            latencies.append((decision[0] - request_at).total_seconds())
    return {
        "requests": requests,
        "approved": approved,
        "rejected": rejected,
        "voided": voided,
        "unresolved": unresolved,
        "latency_seconds": latency_summary(latencies),
    }


# ── 心跳存活（§3.4 F）──────────────────────────────────────────────────


def heartbeat_interval_seconds(raw: str | None) -> float:
    """把 ``DELIVERY_HEARTBEAT_S`` 的原始值解析成秒；非法/非正数回退默认 30s。

    与 ``apps.code_review_pipeline.delivery.heartbeat._default_interval_s`` 的
    回退语义一致，但本函数不读环境变量：调用方负责传入原始字符串。
    """
    if raw is None or not str(raw).strip():
        return DEFAULT_HEARTBEAT_INTERVAL_S
    try:
        value = float(str(raw).strip())
    except ValueError:
        return DEFAULT_HEARTBEAT_INTERVAL_S
    return value if value > 0 else DEFAULT_HEARTBEAT_INTERVAL_S


def heartbeat_liveness(
    run_dir: str | Path,
    run_id: str,
    *,
    now: datetime | None = None,
    interval_s: float = DEFAULT_HEARTBEAT_INTERVAL_S,
) -> str:
    """``live|stale|unknown``；无心跳文件或不可解析 → ``unknown``（绝不当作 live）。"""
    path = Path(run_dir) / f"{run_id}.heartbeat"
    age = read_age_s(path, now=now)
    if age is None:
        return "unknown"
    if age <= HEARTBEAT_STALE_FACTOR * interval_s:
        return "live"
    return "stale"


# ── 交付运行台账（§3.4 F）──────────────────────────────────────────────


def run_ledger(
    run_payloads: list[dict[str, Any]],
    *,
    run_dir: str | Path,
    start: datetime | None,
    end: datetime,
    now: datetime,
    heartbeat_interval_s: float = DEFAULT_HEARTBEAT_INTERVAL_S,
) -> dict[str, Any]:
    """窗口内运行台账：按状态计数、成功率、失败码、在途存活、重试。"""
    in_window: list[dict[str, Any]] = []
    for payload in run_payloads:
        started = parse_datetime(payload.get("started_at"))
        if started is None:
            continue
        if _in_window(started, start, end):
            in_window.append(payload)

    by_state: dict[str, int] = {}
    failure_codes: dict[str, int] = {}
    live = stale = unknown = 0
    retries_total = 0
    retries_merged = 0
    for payload in in_window:
        state = _run_state(payload)
        by_state[state] = by_state.get(state, 0) + 1
        code = _failure_code(payload)
        if code is not None:
            failure_codes[code] = failure_codes.get(code, 0) + 1
        if state in IN_FLIGHT_STATES:
            liveness = heartbeat_liveness(
                run_dir,
                str(payload.get("run_id")),
                now=now,
                interval_s=heartbeat_interval_s,
            )
            if liveness == "live":
                live += 1
            elif liveness == "stale":
                stale += 1
            else:
                unknown += 1
        request = payload.get("request")
        source_ref = request.get("source_ref") if isinstance(request, dict) else ""
        if isinstance(source_ref, str) and source_ref.startswith(RETRY_PREFIX):
            retries_total += 1
            if state == "merged":
                retries_merged += 1

    denominator = sum(by_state.get(s, 0) for s in SUCCESS_DENOMINATOR)
    success_rate = by_state.get("merged", 0) / denominator if denominator else None
    ordered_failures = sorted(
        failure_codes.items(), key=lambda item: (-item[1], item[0])
    )
    return {
        "total_in_window": len(in_window),
        "by_state": {state: by_state[state] for state in sorted(by_state)},
        "failure_codes": [{"code": c, "count": n} for c, n in ordered_failures],
        "success_rate": round(success_rate, 4) if success_rate is not None else None,
        "in_flight": {"live": live, "stale": stale, "unknown": unknown,
                      "total": live + stale + unknown},
        "retries": {"total": retries_total, "merged": retries_merged},
    }


# ── 审计覆盖（§3.4 G）──────────────────────────────────────────────────


def _audit_run_ids(entries: list[dict[str, Any]]) -> set[str]:
    run_ids: set[str] = set()
    for entry in entries:
        run_id = entry.get("run_id")
        if isinstance(run_id, str) and run_id.strip():
            run_ids.add(run_id)
    return run_ids


def audit_coverage(
    entries: list[dict[str, Any]],
    run_payloads: list[dict[str, Any]],
    *,
    audit_files: int,
    unreadable_files: int,
    last_event_at: str | None,
    start: datetime | None,
    end: datetime,
) -> dict[str, Any]:
    """审计来源状态与窗口内无审计的 run 条数。"""
    if audit_files == 0:
        status = "uncollected"
    elif unreadable_files > 0 or last_event_at is None:
        status = "partial"
    else:
        last_parsed = parse_datetime(last_event_at)
        stale_cutoff = end - timedelta(hours=24)
        status = "ok" if last_parsed is not None and last_parsed >= stale_cutoff else "partial"

    audit_run_ids = _audit_run_ids(entries)
    runs_without_audit = 0
    for payload in run_payloads:
        started = parse_datetime(payload.get("started_at"))
        if started is None or not _in_window(started, start, end):
            continue
        if str(payload.get("run_id")) not in audit_run_ids:
            runs_without_audit += 1
    return {
        "audit_status": status,
        "runs_without_audit": runs_without_audit,
        "audit_last_event_at": last_event_at,
    }


# ── 汇总 ───────────────────────────────────────────────────────────────


def compute_ops_summary(
    run_dir: str | Path,
    log_dir: str | Path,
    *,
    window: str,
    now: datetime | None = None,
    heartbeat_interval_s: float = DEFAULT_HEARTBEAT_INTERVAL_S,
) -> dict[str, Any]:
    """按 §3.5 的响应形状产出审批与交付运营中心的全量聚合。"""
    parse_window(window)
    moment = now or datetime.now(UTC)
    start, end = window_bounds(window, moment)

    runs_read = read_run_dir(run_dir)
    audits_read = read_audit_dir(log_dir)
    run_payloads = runs_read["payloads"]
    entries = audits_read["entries"]

    run_status = runs_read["status"]
    audit_status = audit_coverage(
        entries,
        run_payloads,
        audit_files=audits_read["file_count"],
        unreadable_files=audits_read["unreadable_files"],
        last_event_at=audits_read["last_event_at"],
        start=start,
        end=end,
    )["audit_status"]

    # data_as_of = max(最新 run updated_at, 审计最新事件)；两者都没有则 null。
    latest_run = None
    for payload in run_payloads:
        updated = _run_updated_at(payload)
        if updated is not None and (latest_run is None or updated > latest_run):
            latest_run = updated
    data_as_of = latest_run
    audit_last = parse_datetime(audits_read["last_event_at"])
    if audit_last is not None and (data_as_of is None or audit_last > data_as_of):
        data_as_of = audit_last

    # pending（瞬时，来自全部 run 快照）。
    if run_status == "uncollected":
        pending = {"push": None, "merge": None, "total": None}
    else:
        push = sum(1 for p in run_payloads if _run_state(p) == "ready_for_push_approval")
        merge = sum(1 for p in run_payloads if _run_state(p) == "awaiting_merge_approval")
        pending = {"push": push, "merge": merge, "total": push + merge}

    # approval cohort（依赖审计来源）。
    if audit_status == "uncollected":
        approval = {
            "requests": None, "approved": None, "rejected": None, "expired": None,
            "abandoned": None, "unresolved": None,
            "pass_rate": None, "expiry_rate": None,
            "latency_seconds": {"p50": None, "p90": None, "samples": None},
            "definitions": {
                "requests": "窗口内出现 awaiting_push_approval 审计事件的唯一 run 数",
                "pass_rate": "approved / (approved + rejected)；分母 0 为 null",
                "latency_seconds": "仅 approved/rejected 的 request→decision 秒数；过期与放弃不进入",
            },
        }
    else:
        cohort = push_approval_cohort(entries, run_payloads, start=start, end=end)
        approval = {
            **cohort,
            "definitions": {
                "requests": "窗口内出现 awaiting_push_approval 审计事件的唯一 run 数",
                "pass_rate": "approved / (approved + rejected)；分母 0 为 null",
                "latency_seconds": "仅 approved/rejected 的 request→decision 秒数；过期与放弃不进入",
            },
        }

    # runs ledger 与 merge cohort（依赖 run 来源）。
    if run_status == "uncollected":
        runs = {
            "total_in_window": None, "by_state": {}, "failure_codes": [],
            "success_rate": None,
            "in_flight": {"live": None, "stale": None, "unknown": None, "total": None},
            "retries": {"total": None, "merged": None},
        }
        merge_approval = {
            "requests": None, "approved": None, "rejected": None, "voided": None,
            "unresolved": None,
            "latency_seconds": {"p50": None, "p90": None, "samples": None},
        }
    else:
        runs = run_ledger(
            run_payloads,
            run_dir=run_dir,
            start=start,
            end=end,
            now=moment,
            heartbeat_interval_s=heartbeat_interval_s,
        )
        merge_approval = merge_approval_cohort(run_payloads, start=start, end=end)

    coverage = audit_coverage(
        entries,
        run_payloads,
        audit_files=audits_read["file_count"],
        unreadable_files=audits_read["unreadable_files"],
        last_event_at=audits_read["last_event_at"],
        start=start,
        end=end,
    )

    notes: list[str] = []
    if window == "7d":
        notes.append("默认 7d 窗口在数据陈旧的部署里可能为 0，属真实事实而非故障。")
    notes.append("合并审批来自 run 快照的 merge.transitions 同步副本，可能滞后于 Postgres。")
    if runs_read["truncated"]:
        notes.append(f"run 记录超过上限 {MAX_RECORDS} 条，已截断并标记 bounds.truncated。")

    return {
        "schema": 1,
        "generated_at": moment.isoformat(),
        "data_as_of": data_as_of.isoformat() if data_as_of else None,
        "window": {
            "key": window,
            "start": start.isoformat() if start else None,
            "end": end.isoformat(),
            "timezone": "UTC",
        },
        "source": {
            "run_dir": str(run_dir),
            "log_dir": str(log_dir),
            "run_status": run_status,
            "audit_status": coverage["audit_status"],
            "run_records": len(run_payloads),
            "run_unreadable": runs_read["unreadable"],
            "runs_without_audit": coverage["runs_without_audit"],
            "audit_files": audits_read["file_count"],
            "audit_last_event_at": coverage["audit_last_event_at"],
        },
        "pending": pending,
        "approval": approval,
        "runs": runs,
        "merge_approval": merge_approval,
        "notes": notes,
        "bounds": {"max_records": MAX_RECORDS, "truncated": runs_read["truncated"]},
    }


# ── 审批历史（§3.5 /approvals）─────────────────────────────────────────


def approval_history(
    entries: list[dict[str, Any]],
    run_payloads: list[dict[str, Any]],
    *,
    start: datetime | None,
    end: datetime,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """窗口内审批相关事件（推送来自审计，合并来自 merge.transitions），按时间降序。"""
    runs_by_id = {str(p.get("run_id")): p for p in run_payloads}
    events: list[dict[str, Any]] = []

    for entry in entries:
        if entry.get("agent_name") != "delivery_lifecycle":
            continue
        action = entry.get("action")
        if action not in APPROVAL_HISTORY_ACTIONS:
            continue
        parsed = parse_datetime(entry.get("timestamp"))
        if parsed is None or not _in_window(parsed, start, end):
            continue
        run_id = str(entry.get("run_id") or "")
        payload = runs_by_id.get(run_id) or {}
        repo = _repo(payload)
        event = {
            "awaiting_push_approval": "requested",
            "approved": "approved",
            "approval_rejected": "rejected",
            "stale_push_approval_expired": "expired",
            "abandoned": "abandoned",
        }[action]
        operator = str(entry.get("approver") or entry.get("operator") or "") or MISSING
        events.append(
            {
                "at": parsed.isoformat(),
                "run_id": run_id,
                "repo": repo,
                "type": "push",
                "event": event,
                "operator": operator,
                "gate": str(entry.get("gate") or "") or MISSING,
                "source": "audit delivery_lifecycle",
            }
        )

    for payload in run_payloads:
        merge = payload.get("merge")
        if not isinstance(merge, dict):
            continue
        transitions = merge.get("transitions")
        if not isinstance(transitions, list):
            continue
        run_id = str(payload.get("run_id") or "")
        repo = _repo(payload)
        approver = str(merge.get("approver") or "") or MISSING
        for transition in transitions:
            if not isinstance(transition, dict):
                continue
            to = transition.get("to")
            frm = transition.get("from")
            action = transition.get("action")
            at = parse_datetime(transition.get("at"))
            if at is None or not _in_window(at, start, end):
                continue
            if to == "awaiting_approval":
                events.append(
                    {
                        "at": at.isoformat(),
                        "run_id": run_id,
                        "repo": repo,
                        "type": "merge",
                        "event": "requested",
                        "operator": MISSING,
                        "gate": MISSING,
                        "source": "run.merge.transitions",
                    }
                )
            elif frm == "awaiting_approval" and action == "approve":
                events.append(
                    {
                        "at": at.isoformat(),
                        "run_id": run_id,
                        "repo": repo,
                        "type": "merge",
                        "event": "approved",
                        "operator": approver,
                        "gate": MISSING,
                        "source": "run.merge.transitions",
                    }
                )
            elif frm == "awaiting_approval" and action == "reject":
                events.append(
                    {
                        "at": at.isoformat(),
                        "run_id": run_id,
                        "repo": repo,
                        "type": "merge",
                        "event": "rejected",
                        "operator": approver,
                        "gate": MISSING,
                        "source": "run.merge.transitions",
                    }
                )

    events.sort(key=lambda item: item["at"], reverse=True)
    return events[:limit]


def _repo(payload: dict[str, Any]) -> str:
    request = payload.get("request")
    if isinstance(request, dict):
        return str(request.get("repo") or "")
    return ""


__all__ = [
    "APPROVAL_HISTORY_ACTIONS",
    "DEFAULT_HEARTBEAT_INTERVAL_S",
    "IN_FLIGHT_STATES",
    "MAX_RECORDS",
    "MISSING",
    "SUCCESS_DENOMINATOR",
    "UNCOLLECTED",
    "WINDOW_DAYS",
    "approval_history",
    "audit_coverage",
    "compute_ops_summary",
    "heartbeat_interval_seconds",
    "heartbeat_liveness",
    "latency_summary",
    "merge_approval_cohort",
    "nearest_rank",
    "parse_datetime",
    "parse_window",
    "push_approval_cohort",
    "read_audit_dir",
    "read_run_dir",
    "run_ledger",
    "window_bounds",
]
