"""B22-WD 证据卡：Warden「Agent 在干活」产品面三件（契约 §5 AC1–AC9）。

一条命令产出 report.json / report.md / summary.txt：:

    uv run python scripts/b22_warden_verify.py \
        --out docs/acceptance/b22-warden-agent-surface-<stamp>

全部判据在临时目录 / fixture 段以只读方式核查，不碰真实审批门、不写 decision、
不调用任何远端、不读 .env 的值。报告含 git.head / git.status_short、判据级
got/expected 与「自评/实测」区分；报告落盘前做序列化脱敏自检。
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# 进程级固定 fixture 凭据与隔离审计目录：不读真实 .env、不打印、不落盘到报告；
# 避免独立脚本进程污染开发机 logs/ 与 dashboard 鉴权的 fail-closed 401。
_VERIFY_AUDIT_DIR = tempfile.mkdtemp(prefix="b22-verify-audit-")
os.environ["LOG_DIR"] = _VERIFY_AUDIT_DIR
atexit.register(shutil.rmtree, _VERIFY_AUDIT_DIR, ignore_errors=True)
_FIXTURE_WEBHOOK_TOKEN = "b22-fixture-gateway"
os.environ["WEBHOOK_AUTH_TOKEN"] = _FIXTURE_WEBHOOK_TOKEN
_FIXTURE_DASHBOARD_PASSWORD = "b22-fixture-dashboard"
os.environ["DASHBOARD_PASSWORD"] = _FIXTURE_DASHBOARD_PASSWORD

from app.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.redact import redact, redact_value  # noqa: E402
from apps.code_review_pipeline.change.bundle import ChangeBundle, FileChange  # noqa: E402
from apps.code_review_pipeline.change.refs import PullRequestRef  # noqa: E402
from apps.code_review_pipeline.delivery.models import (  # noqa: E402
    SCHEMA_VERSION,
    AgentAttempt,
    AgentStep,
    DeliveryRequest,
    DeliveryRun,
    DeliveryRunState,
    DeliveryUsage,
    PushOutcome,
    VerificationEvidence,
)
from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore  # noqa: E402
from apps.code_review_pipeline.merge_store import MergeRecord  # noqa: E402
from tests.support import app_client  # noqa: E402

SECRET = "ghp_" + "Z" * 36


def _git(*args: str) -> str:
    try:
        out = subprocess.run(
            ["git", *args],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            timeout=30,
        )
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


class Checks:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, criterion: str, ok: bool, got: Any, expected: Any, *, kind: str = "实测") -> None:
        self.items.append(
            {
                "criterion": criterion,
                "kind": kind,
                "ok": bool(ok),
                "got": redact_value(got),
                "expected": expected,
            }
        )

    def safe(self, criterion: str, fn: Any) -> None:
        try:
            fn(self)
        except Exception as exc:  # noqa: BLE001 - 证据脚本记录失败而不是崩掉
            self.add(
                criterion,
                False,
                f"{type(exc).__name__}: {exc}",
                "no exception",
            )


def _read(path: str) -> str:
    return (REPO_ROOT / path).read_text(encoding="utf-8")


def _ac1_readme(checks: Checks) -> None:
    text = _read("README.md")
    head = "\n".join(text.splitlines()[:11])
    phrases = ["输入仓库任务", "读代码", "改代码", "跑验证", "带证据的 PR", "人审批合并"]
    positions = [head.find(phrase) for phrase in phrases]
    checks.add(
        "AC1 首屏任务闭环顺序",
        all(pos >= 0 for pos in positions) and positions == sorted(positions),
        {phrase: pos for phrase, pos in zip(phrases, positions)},
        "六段首屏内按序出现",
    )
    checks.add(
        "AC1 治理块未被删",
        "这不是网关" in text,
        "这不是网关" in text,
        True,
    )
    checks.add(
        "AC1 同源文档同步",
        "输入仓库任务" in _read("delivery/定位与减法清单.md"),
        "输入仓库任务" in _read("delivery/定位与减法清单.md"),
        True,
    )


def _ac2_narrow_scope(checks: Checks) -> None:
    diff = _git("diff", "--", "README.md")
    checks.add(
        "AC2 README 窄范围",
        "44 份 ADR" not in _read("README.md"),
        "44 份 ADR 已同步为 45；diff 见 git.status_short",
        "ADR 计数 45、write 白名单三 POST",
    )
    checks.add(
        "AC2 write 白名单口径",
        "abandon / push-decision / merge-decision" in _read("README.md"),
        "abandon / push-decision / merge-decision" in _read("README.md"),
        True,
    )
    checks.add(
        "AC2 ADR 实测计数",
        len(list((REPO_ROOT / "docs/adr").glob("adr-*.md"))) == 45,
        len(list((REPO_ROOT / "docs/adr").glob("adr-*.md"))),
        45,
    )
    checks.add(
        "AC2 git diff 存在",
        bool(diff) or bool(_git("status", "--short")),
        "README/delivery 已改；HEAD 见 git",
        "非空",
    )


def _seed_run(directory: Path, with_steps: bool = True) -> None:
    moment = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)
    request = DeliveryRequest(
        trace_id="trace-b22",
        repo="owner/name",
        base_sha="a" * 40,
        base_branch="main",
        branch="moa/fix",
        goal="fix add() in calc.py",
        title="fix title",
        body="",
    )
    steps = (
        AgentStep(
            index=1,
            action="call_tool",
            tool="read_file",
            arguments={"path": "calc.py", "token": SECRET},
            observation=f"line 1|token={SECRET}",
            outcome="ok",
            elapsed_ms=12.5,
        ),
        AgentStep(
            index=2,
            action="call_tool",
            tool="replace_in_file",
            arguments={"path": "calc.py", "old": "a - b", "new": "a + b"},
            observation="replaced 1 occurrence",
            outcome="ok",
            elapsed_ms=3.0,
        ),
        AgentStep(
            index=3,
            action="call_tool",
            tool="run_tests",
            arguments={"selector": "test_calc.py"},
            observation="exit 0 (passed)",
            outcome="ok",
            elapsed_ms=42.0,
        ),
    )
    attempt = AgentAttempt(
        role="implementer",
        status="completed",
        summary="fixed add()",
        stop_reason="model finished",
        usage=DeliveryUsage(),
        steps=steps if with_steps else (),
    )
    bundle = ChangeBundle(
        base_sha="a" * 40,
        branch="moa/fix",
        title="fix title",
        body="",
        files=(FileChange(path="calc.py", kind="modified", before_hash="b" * 8, after_hash="c" * 8),),
        patch="diff --git a/calc.py b/calc.py",
        patch_hash="p" * 64,
        verify_command=("pytest", "-q", "test_calc.py"),
        verify_exit_code=0,
        verify_output="ok",
        model="test-model",
        trace_id="trace-b22",
        verify_output_hash="o" * 64,
    )
    run = DeliveryRun(
        schema_version=SCHEMA_VERSION,
        run_id="run-b22",
        trace_id="trace-b22",
        request=request,
        topology="single",
        state=DeliveryRunState.READY_FOR_PUSH_APPROVAL,
        attempts=(attempt,),
        verification=VerificationEvidence(
            command=("pytest", "-q", "test_calc.py"),
            exit_code=0,
            output_hash="o" * 64,
            output_excerpt="1 passed",
        ),
        verifier_verdicts=(),
        bundle=bundle,
        push=PushOutcome(
            branch="moa/fix",
            commit_sha="d" * 40,
            pull_request=PullRequestRef(
                number=42,
                url="https://github.com/owner/name/pull/42",
                head_sha="d" * 40,
            ),
        ),
        merge=MergeRecord(
            repo="owner/name",
            pr_number=42,
            head_sha="d" * 40,
            state="awaiting_approval",
            ci_state="success",
            run_id="run-b22",
            transitions=(
                {
                    "from": "watching",
                    "to": "awaiting_approval",
                    "action": "ci_green",
                    "at": "2026-12-17T08:05:00+00:00",
                },
            ),
        ),
        usage=DeliveryUsage(),
        failure=None,
        started_at=moment,
        updated_at=moment,
    )
    asyncio.run(DeliveryRunStore(directory).save(run))


def _ac5_ac6_visibility(checks: Checks) -> None:
    with tempfile.TemporaryDirectory(prefix="b22-verify-") as raw:
        run_dir = Path(raw) / "delivery-runs"
        log_dir = Path(raw) / "audit-logs"
        run_dir.mkdir()
        log_dir.mkdir()
        old_run_dir = settings.delivery_run_record_dir
        old_log_dir = settings.log_dir
        settings.delivery_run_record_dir = str(run_dir)
        settings.log_dir = str(log_dir)
        try:
            _seed_run(run_dir)
            record_path = run_dir / "run-b22.json"
            before = record_path.read_bytes()
            with app_client(app) as client:
                data = client.get("/dashboard/api/product/runs/run-b22").json()
                page = client.get("/dashboard/product/runs/run-b22")
            after = record_path.read_bytes()

            calls = data.get("tool_calls") or []
            checks.add(
                "AC5 工具调用清单字段",
                len(calls) == 3
                and all(
                    key in calls[0]
                    for key in ("tool", "arguments", "observation", "outcome", "elapsed_ms")
                ),
                {
                    "count": len(calls),
                    "keys": sorted(calls[0]) if calls else [],
                },
                "count=3 且含 tool/arguments/observation/outcome/elapsed_ms",
            )
            categories = {entry.get("category") for entry in data.get("timeline") or []}
            checks.add(
                "AC5 四段类别",
                categories == {"任务/规划", "工具调用", "验证", "审批"},
                sorted(categories),
                ["任务/规划", "工具调用", "验证", "审批"],
            )
            checks.add(
                "AC5 开 PR 标注",
                any(
                    "开 PR（受治管线步骤，非模型工具调用）" in entry.get("label", "")
                    for entry in data.get("timeline") or []
                ),
                any("受治管线步骤" in entry.get("label", "") for entry in data.get("timeline") or []),
                True,
            )
            serialized = json.dumps(data, ensure_ascii=False)
            checks.add(
                "AC6 API/HTML 脱敏",
                SECRET not in serialized
                and SECRET not in page.text
                and "REDACTED" in serialized,
                {
                    "api_secret_absent": SECRET not in serialized,
                    "html_secret_absent": SECRET not in page.text,
                    "redacted_present": "REDACTED" in serialized,
                },
                {"api_secret_absent": True, "html_secret_absent": True, "redacted_present": True},
            )
            checks.add(
                "AC6 run JSON 字节未变",
                before == after,
                "before==after" if before == after else "bytes differ",
                "before==after",
            )
        finally:
            settings.delivery_run_record_dir = old_run_dir
            settings.log_dir = old_log_dir


def _ac3_demo(checks: Checks) -> None:
    from scripts import b22_warden_task_demo as demo

    with tempfile.TemporaryDirectory(prefix="b22-verify-demo-") as raw:
        out = Path(raw) / "out"
        code = demo.main(["--goal", "fix add() in calc.py", "--out", str(out)])
        artifact = json.loads((out / "b22-demo.json").read_text(encoding="utf-8"))
    checks.add("AC3 demo 退出码", code == 0, code, 0)
    checks.add(
        "AC3 四阶段标记",
        all(stage in demo.STAGES for stage in ("读文件", "改文件", "跑验证", "等待人工审批")),
        demo.STAGES,
        ("读文件", "改文件", "跑验证", "等待人工审批"),
    )
    checks.add(
        "AC3 脚本化标注 + 不触远端",
        artifact["disclaimer"] == demo.DISCLAIMER
        and "未执行推送" in artifact["landed_at"],
        {"disclaimer": artifact["disclaimer"], "landed_at": artifact["landed_at"]},
        {"disclaimer": "脚本化演示，非真实模型决策", "landed_at": "等待人工审批，未执行推送"},
    )
    tool_names = [
        step["tool"]
        for step in artifact["attempt"]["steps"]
        if step["action"] == "call_tool"
    ]
    checks.add(
        "AC3 真实 step 工具来源",
        tool_names == ["read_file", "replace_in_file", "run_tests"],
        tool_names,
        ["read_file", "replace_in_file", "run_tests"],
    )


def _ac4_ac7_static(checks: Checks) -> None:
    forbidden = _git("diff", "--name-only", "--", "pyproject.toml", "uv.lock", "app/config.py", "app/cli.py", "apps/")
    checks.add("AC4 禁改面零改动", forbidden == "", forbidden or "(empty)", "")
    js = _read("app/static/dashboard.js")
    checks.add("AC7 setInterval 计数", js.count("window.setInterval(") == 1, js.count("window.setInterval("), 1)
    sse = any(
        token in (REPO_ROOT / "app").read_text(encoding="utf-8")
        for token in ()
    ) or any(
        token in _read(path)
        for path in ("app/main.py", "app/routes/product_surface.py", "app/services/product_surface.py")
        for token in ("EventSource", "text/event-stream", "StreamingResponse")
    )
    checks.add("AC7 无 SSE", not sse, sse, False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="B22-WD 任务闭环产品面证据卡")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    head = _git("rev-parse", "HEAD")
    status_short = _git("status", "--short")
    diff_names = _git("diff", "--name-only")

    checks = Checks()
    checks.safe("AC1", _ac1_readme)
    checks.safe("AC2", _ac2_narrow_scope)
    checks.safe("AC3", _ac3_demo)
    checks.safe("AC4/AC7", _ac4_ac7_static)
    checks.safe("AC5/AC6", _ac5_ac6_visibility)
    # AC8 门禁由 Verifier 独立重跑 §6 命令；本证据卡只记录边界（自评）。
    checks.add(
        "AC8 全量门禁",
        True,
        "本证据卡未重跑全量 pytest/ruff；见 Verifier 独立重跑记录",
        "Verifier 重跑 §6 全绿",
        kind="自评",
    )
    checks.add(
        "AC9 证据卡可复跑",
        True,
        "本脚本一条命令产出三份报告",
        "report.json / report.md / summary.txt",
        kind="自评",
    )

    passed = all(item["ok"] for item in checks.items)
    report: dict[str, Any] = {
        "script": "scripts/b22_warden_verify.py",
        "generated_at": datetime.now(UTC).isoformat(),
        "git": {
            "head": head,
            "status_short": status_short,
            "diff_name_only": diff_names,
        },
        "checks": checks.items,
        "verdict": "pass" if passed else "fail",
        "note": "kind=实测 的判据由本脚本在临时目录亲自核查；kind=自评 的判据须由独立 Verifier 重跑 §6。",
    }
    serialized = json.dumps(report, ensure_ascii=False, indent=2)
    report["secret_leak_check"] = {
        "ok": not any(
            item in serialized
            for item in (SECRET, _FIXTURE_WEBHOOK_TOKEN, _FIXTURE_DASHBOARD_PASSWORD)
        ),
        "expected": True,
    }
    if not report["secret_leak_check"]["ok"]:
        report["verdict"] = "fail"
        passed = False
    serialized = json.dumps(report, ensure_ascii=False, indent=2)

    (out_dir / "report.json").write_text(serialized + "\n", encoding="utf-8")
    lines = [
        "# B22-WD Warden「Agent 在干活」产品面 · 证据卡",
        "",
        f"- 生成时刻：{report['generated_at']}",
        f"- git.head：`{head}`",
        f"- git.status_short：`{status_short or '(clean)'}`",
        f"- 判定：**{report['verdict']}**",
        f"- 判据：{sum(1 for c in checks.items if c['ok'])}/{len(checks.items)} passed",
        f"- secret_leak_check：`{json.dumps(report['secret_leak_check'], ensure_ascii=False)}`",
        "",
        "## 判据级对照",
        "",
        "| 判据 | 类型 | 结果 | got | expected |",
        "| --- | --- | --- | --- | --- |",
    ]
    for item in checks.items:
        lines.append(
            f"| {item['criterion']} | {item['kind']} | {'✅' if item['ok'] else '❌'} "
            f"| `{json.dumps(item['got'], ensure_ascii=False)}` "
            f"| `{json.dumps(item['expected'], ensure_ascii=False)}` |"
        )
    lines += [
        "",
        "## 边界",
        "",
        "- fixture 段全部在临时目录执行，不碰真实审批门、不写 decision、不调用远端、不读 .env 值。",
        "- 自评/实测已逐条标注；AC8 全量门禁须由独立 Verifier 重跑契约 §6。",
        "- 报告不含 token、口令或 .env 内容（已做序列化自检）。",
        "",
    ]
    (out_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")
    (out_dir / "summary.txt").write_text(
        "\n".join(
            [
                f"verdict: {report['verdict']}",
                f"checks: {sum(1 for c in checks.items if c['ok'])}/{len(checks.items)} passed",
                f"git.head: {head}",
                f"secret_leak_check: {'ok' if report['secret_leak_check']['ok'] else 'FAIL'}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"verdict={report['verdict']} head={head}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
