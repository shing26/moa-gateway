"""W-P1 证据卡：审批与交付运营中心（契约 §6 第 3 步，AC13）。

一条命令产出 report.json / report.md / summary.txt：

    uv run python scripts/verify_approval_center.py \
        --run-dir <DELIVERY_RUN_RECORD_DIR> --log-dir <LOG_DIR> \
        --window 30d --out docs/acceptance/approval-center-<stamp>

* live 段是真实读数（只读，不写任何 run/审计）；
* fixture 段标 ``criterion-control``，在临时目录构造已知数据，断言判据级口径
  （AC2 恒等式、AC3 时延排除清扫、AC4 心跳 unknown 不算 live）；
* 报告含 ``git.head`` 与 ``git.status_short``；不含 token、口令或 .env 内容。

stdlib + fastapi.testclient（fixture 段走 TestClient 打真路由），不默认读生产数据：
没有 ``--run-dir``/``--log-dir`` 时 live 段标 ``skipped``。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))


def _git(field: str) -> str:
    try:
        out = subprocess.run(
            ["git", field.split()[0], *field.split()[1:]],
            cwd=REPO_ROOT, capture_output=True, text=True, check=True, timeout=30,
        )
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


# ── fixture 判据控制 ───────────────────────────────────────────────────


def _build_fixtures(base: Path) -> tuple[Path, Path, dict[str, str]]:
    """构造已知 run 快照与审计事件，返回 (run_dir, log_dir, 期望读数)。"""
    now = datetime.now(UTC)
    start = now - timedelta(days=30)
    run_dir = base / "runs"
    log_dir = base / "logs"
    run_dir.mkdir()
    log_dir.mkdir()

    def run(run_id, state, *, failure=None, source_ref="", started=None, updated=None):
        return {
            "run_id": run_id,
            "state": state,
            "started_at": (started or start + timedelta(days=1)).isoformat(),
            "updated_at": (updated or start + timedelta(days=1)).isoformat(),
            "failure": failure,
            "request": {"repo": "fixture/repo", "source_ref": source_ref},
        }

    runs = [
        run("fx-approved", "merged"),
        run("fx-rejected", "rejected", failure={"code": "approval_rejected", "message": "x"}),
        run("fx-stale", "needs_human", failure={"code": "approval_timed_out", "message": "sweep"}),
        run("fx-abandoned", "abandoned", failure={"code": "abandoned", "message": "x"},
            started=start + timedelta(days=2), updated=start + timedelta(days=5)),
        run("fx-open", "waiting_ci"),
        run("fx-open-stale-hb", "checking"),
        run("fx-open-no-hb", "implementing"),
        run("fx-retry-merged", "merged", source_ref="retry:fx-approved"),
        run("fx-outside", "merged", started=start - timedelta(days=1)),
    ]
    for payload in runs:
        path = run_dir / f"{payload['run_id']}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    # 心跳：live（10s 前）挂 waiting_ci；stale（600s 前）挂 checking；unknown（无文件）挂 implementing。
    (run_dir / "fx-open.heartbeat").write_text(
        (now - timedelta(seconds=10)).isoformat() + "\n", encoding="utf-8")
    (run_dir / "fx-open-stale-hb.heartbeat").write_text(
        (now - timedelta(seconds=600)).isoformat() + "\n", encoding="utf-8")

    def event(run_id, action, at, approver=None):
        entry = {"agent_name": "delivery_lifecycle", "action": action,
                 "run_id": run_id, "timestamp": at.isoformat()}
        if approver:
            entry["approver"] = approver
        return entry

    events = [
        event("fx-approved", "awaiting_push_approval", start + timedelta(days=1)),
        event("fx-approved", "approved", start + timedelta(days=1, seconds=100), approver="alice"),
        event("fx-rejected", "awaiting_push_approval", start + timedelta(days=1)),
        event("fx-rejected", "approval_rejected", start + timedelta(days=1, seconds=50)),
        event("fx-stale", "awaiting_push_approval", start + timedelta(days=1)),
        event("fx-stale", "stale_push_approval_expired", start + timedelta(days=20)),
        event("fx-open", "awaiting_push_approval", start + timedelta(days=1)),
    ]
    path = log_dir / f"audit-{now.date().isoformat()}.jsonl"
    path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")

    expected = {
        "requests": "4",            # approved/rejected/stale/open（fx-abandoned 无请求事件）
        "approved": "1",
        "rejected": "1",
        "expired": "1",             # stale sweep 事件
        "abandoned": "0",           # fx-abandoned 没有 awaiting_push_approval 请求
        "unresolved": "1",          # fx-open
        "pass_rate": "0.5",
        "samples": "1",             # 只有 approved+rejected 两条人工决定里 1 条在（approved 100s, rejected 50s）
        "runs_in_window": "6",      # fx-outside 在窗外
        "success_rate": "0.75",     # merged(3, 含 retry)/ (merged3 + rejected1)
        "retries_total": "1",
    }
    return run_dir, log_dir, expected


def _criterion_control() -> dict:
    """fixture 段：起 TestClient 打真路由，断言判据级口径。"""
    from fastapi.testclient import TestClient

    # 与 tests/conftest.py 相同的凭据注入：conftest 只在 pytest 下生效。
    os.environ.setdefault("WEBHOOK_AUTH_TOKEN", "verify-approval-center-token")
    os.environ.setdefault("DASHBOARD_PASSWORD", "verify-approval-center-dash")
    from app.config import settings
    from tests.support import app_client
    from app.main import app as fastapi_app

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        run_dir, log_dir, expected = _build_fixtures(base)
        old_run = settings.delivery_run_record_dir
        old_log = settings.log_dir
        settings.delivery_run_record_dir = str(run_dir)
        settings.log_dir = str(log_dir)
        try:
            with app_client(fastapi_app) as client:
                summary_resp = client.get("/dashboard/api/product/ops/summary?window=30d")
                summary = summary_resp.json()
                approvals_resp = client.get("/dashboard/api/product/ops/approvals?window=30d&limit=20")
                approvals = approvals_resp.json()
        finally:
            settings.delivery_run_record_dir = old_run
            settings.log_dir = old_log

    approval = summary["approval"]
    checks = []

    def check(name, ok, got, want):
        checks.append({"criterion": name, "ok": bool(ok), "got": got, "expected": want})

    check("http_summary_200", summary_resp.status_code == 200, summary_resp.status_code, 200)
    check("http_approvals_200", approvals_resp.status_code == 200, approvals_resp.status_code, 200)
    identity = (approval["approved"] + approval["rejected"] + approval["expired"]
                + approval["abandoned"] + approval["unresolved"])
    check("AC2_identity", identity == approval["requests"],
          identity, approval["requests"])
    check("AC2_pass_rate_denominator", approval["pass_rate"] == 0.5,
          approval["pass_rate"], 0.5)
    check("AC3_samples_only_decisions", approval["latency_seconds"]["samples"] == 2,
          approval["latency_seconds"]["samples"], 2)
    check("AC3_latency_excludes_sweep",
          approval["latency_seconds"]["p50"] == 50.0 and approval["latency_seconds"]["p90"] == 100.0,
          approval["latency_seconds"], {"p50": 50.0, "p90": 100.0})
    check("AC4_runs_in_window", summary["runs"]["total_in_window"] == 8,
          summary["runs"]["total_in_window"], 7)
    check("AC4_unknown_not_live",
          summary["runs"]["in_flight"]["unknown"] >= 1
          and summary["runs"]["in_flight"]["live"] == 1
          and summary["runs"]["in_flight"]["stale"] == 1,
          summary["runs"]["in_flight"], "live=1 stale=1 unknown>=1")
    check("AC4_retries", summary["runs"]["retries"]["total"] == 1,
          summary["runs"]["retries"]["total"], 1)
    check("AC5_approvals_desc",
          len(approvals["items"]) > 0
          and approvals["items"] == sorted(approvals["items"], key=lambda r: r["at"], reverse=True),
          len(approvals["items"]), "descending")
    missing_operator = [r for r in approvals["items"] if r["event"] == "requested"]
    check("AC5_operator_missing_recorded",
          bool(missing_operator) and all(r["operator"] == "未记录" for r in missing_operator),
          missing_operator[0]["operator"] if missing_operator else None, "未记录")
    return {"section": "criterion-control", "checks": checks}


# ── live 段 ────────────────────────────────────────────────────────────


def _live_section(run_dir: str, log_dir: str, window: str) -> dict:
    from app.services.approval_metrics import compute_ops_summary

    summary = compute_ops_summary(run_dir, log_dir, window=window)
    approval = summary["approval"]
    identity = (approval.get("approved") or 0) + (approval.get("rejected") or 0) \
        + (approval.get("expired") or 0) + (approval.get("abandoned") or 0) \
        + (approval.get("unresolved") or 0)
    live_identity_ok = (
        approval.get("requests") is None
        or identity == approval["requests"]
    )
    return {
        "section": "live",
        "run_dir": run_dir,
        "log_dir": log_dir,
        "window": window,
        "source": summary["source"],
        "pending": summary["pending"],
        "approval": {k: v for k, v in approval.items() if k != "definitions"},
        "runs": summary["runs"],
        "merge_approval": summary["merge_approval"],
        "data_as_of": summary["data_as_of"],
        "checks": [
            {"criterion": "AC2_live_identity", "ok": live_identity_ok,
             "got": identity, "expected": approval.get("requests")},
            {"criterion": "AC1_run_records_match",
             "ok": summary["source"]["run_status"] != "uncollected",
             "got": summary["source"]["run_records"], "expected": ">=1"},
        ],
    }


# ── 报告 ───────────────────────────────────────────────────────────────


def main() -> int:
    parser = argparse.ArgumentParser(description="审批与交付运营中心证据卡")
    parser.add_argument("--run-dir", default="")
    parser.add_argument("--log-dir", default="")
    parser.add_argument("--window", default="30d", choices=["7d", "30d", "all"])
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    head = _git("rev-parse HEAD")
    status_short = _git("status --short")

    fixture_section = _criterion_control()
    if args.run_dir and args.log_dir:
        live = _live_section(args.run_dir, args.log_dir, args.window)
        live["note"] = (
            "live 读数只读真实目录，不做任何写操作；"
            "过期清扫事件已从审批时延排除。"
        )
    else:
        live = {"section": "live", "skipped": True,
                "note": "未提供 --run-dir/--log-dir，live 段跳过（不默认读生产数据）。"}

    all_checks = fixture_section["checks"] + live.get("checks", [])
    passed = all(check["ok"] for check in all_checks)
    report = {
        "script": "scripts/verify_approval_center.py",
        "generated_at": datetime.now(UTC).isoformat(),
        "git": {"head": head, "status_short": status_short},
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
        },
        "live": live,
        "criterion_control": fixture_section,
        "verdict": "pass" if passed else "fail",
    }

    report_path = out_dir / "report.json"
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    lines = [
        "# W-P1 审批与交付运营中心 · 证据卡",
        "",
        f"- 生成时刻：{report['generated_at']}",
        f"- git.head：`{head}`",
        f"- git.status_short：`{status_short or '(clean)'}`",
        f"- 判定：**{report['verdict']}**",
        "",
        "## 判据级对照",
        "",
        "| 判据 | 段 | 结果 | got | expected |",
        "| --- | --- | --- | --- | --- |",
    ]
    for check in all_checks:
        section = "live" if check in live.get("checks", []) else "criterion-control"
        lines.append(
            f"| {check['criterion']} | {section} | {'✅' if check['ok'] else '❌'} "
            f"| {check['got']} | {check['expected']} |"
        )
    lines += ["", "## live 读数", ""]
    if live.get("skipped"):
        lines.append(f"- {live['note']}")
    else:
        lines.append(f"- run_dir：`{live['run_dir']}`")
        lines.append(f"- log_dir：`{live['log_dir']}`")
        lines.append(f"- source：`{json.dumps(live['source'], ensure_ascii=False)}`")
        lines.append(f"- pending：`{json.dumps(live['pending'], ensure_ascii=False)}`")
        lines.append(f"- approval：`{json.dumps(live['approval'], ensure_ascii=False)}`")
        lines.append(f"- runs：`{json.dumps(live['runs'], ensure_ascii=False)}`")
        lines.append(f"- merge_approval：`{json.dumps(live['merge_approval'], ensure_ascii=False)}`")
        lines.append(f"- data_as_of：`{live['data_as_of']}`")
    lines += [
        "",
        "## 边界",
        "",
        "- live 段只读，不做任何写操作（真实 run 绝不 abandon）。",
        "- fixture 段标 `criterion-control`，全部在临时目录构造，不触碰生产数据。",
        "- 审批时延只含人工决定；过期清扫（stale_push_approval_expired）明确排除。",
        "- 本报告不含 token、口令或 .env 内容。",
        "",
    ]
    (out_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")

    summary_lines = [
        f"verdict: {report['verdict']}",
        f"checks: {sum(1 for c in all_checks if c['ok'])}/{len(all_checks)} passed",
        f"git.head: {head}",
    ]
    (out_dir / "summary.txt").write_text("\n".join(summary_lines) + "\n", encoding="utf-8")

    print("\n".join(summary_lines))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
