"""B14-WD 有出处的回答：一条命令证据脚本（契约 plans/b14-wd-cited-answers.md §4.5/AC9）。

离线确定性：只跑本契约的离线 fixture 断言（retriever 字段与顺序、工具尾段、
无锚点失败路径、协议兼容默认值），不读生产语料、不起服务、不连 Redis/Postgres。

用法::

    uv run python scripts/verify_cited_answers.py --out docs/acceptance/cited-answers-<stamp>

退出码：0 = 全部断言通过；1 = 任一失败。产出 report.json / report.md / summary.txt。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# 证据脚本只跑契约 §4.4 列出的新增测试文件（离线、确定性、不读生产数据）。
TARGET_TEST_FILE = "tests/unit/test_cited_answers_sources.py"


def _git(args: list[str]) -> str:
    return subprocess.run(
        ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, check=True,
        shell=False,
    ).stdout.strip()


def collect_git_facts() -> dict:
    return {
        "head": _git(["rev-parse", "HEAD"]),
        "branch": _git(["branch", "--show-current"]),
        "status_short": _git(["status", "--short"]),
        "diff_name_only": _git(["diff", "--name-only"]),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, help="证据输出目录（docs/acceptance/cited-answers-<stamp>）")
    args = parser.parse_args()

    out_dir = Path(args.out)
    if not out_dir.as_posix().startswith("docs/acceptance/"):
        print("证据目录必须位于 docs/acceptance/ 下（ADR-044 保护路径约定）", file=sys.stderr)
        return 1

    started = time.monotonic()
    git_facts = collect_git_facts()

    # 一条命令：pytest 跑契约新增测试文件（fixture 内含字段/顺序/无锚点断言）。
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", TARGET_TEST_FILE, "-q", "--no-header"],
        cwd=REPO_ROOT, capture_output=True, text=True, shell=False,
    )
    pytest_ok = proc.returncode == 0
    pytest_tail = "\n".join(proc.stdout.strip().splitlines()[-5:])

    # 静态门禁（契约 §6）：node --check / SSE 反查。
    node_proc = subprocess.run(
        ["node", "--check", "app/static/chat.js"],
        cwd=REPO_ROOT, capture_output=True, text=True, shell=False,
    )
    node_ok = node_proc.returncode == 0

    sse_grep = subprocess.run(
        ["grep", "-rn", r"EventSource\|text/event-stream\|StreamingResponse",
         "app/static/chat.js", "app/routes/chat.py"],
        cwd=REPO_ROOT, capture_output=True, text=True, shell=False,
    )
    # grep 语义：无命中 = exit 1 = 预期通过；有命中 = 出现新 SSE 流 = 失败。
    sse_ok = sse_grep.returncode == 1 and not sse_grep.stdout.strip()

    duration_ms = round((time.monotonic() - started) * 1000, 1)

    checks = [
        {"name": "pytest_cited_answers", "ok": pytest_ok,
         "detail": f"pytest {TARGET_TEST_FILE} exit={proc.returncode}"},
        {"name": "node_check_chat_js", "ok": node_ok,
         "detail": "node --check app/static/chat.js"},
        {"name": "no_new_sse_stream", "ok": sse_ok,
         "detail": "grep EventSource|text/event-stream|StreamingResponse 无命中（exit 1 为预期）"},
    ]
    all_ok = all(c["ok"] for c in checks)

    report = {
        "criterion-control": "plans/b14-wd-cited-answers.md (frozen v1.0.3)",
        "generated_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "duration_ms": duration_ms,
        "git": git_facts,
        "checks": checks,
        "pytest_tail": pytest_tail,
        "offline_deterministic": True,
        "reads_production_corpus": False,
        "assertions_covered": [
            "AC1 retriever sources 字段与顺序（test_retriever_sources_fields_and_order）",
            "AC2 工具输出人读文本 + [SOURCES_JSON] 尾段，sources 为空不追加"
            "（test_tool_output_sources_tail / test_tool_output_no_tail_when_sources_empty）",
            "AC3 PipelineResult slot 通道解析与默认值协议兼容"
            "（test_extract_sources_from_slot_parses_tail / test_pipeline_result_sources_default_tuple）",
            "AC3/AC11 聊天交付带 sources、text 不含尾段、history 条目带 sources"
            "（test_chat_response_sources_and_compat）",
            "AC4 无锚点 → status=unverified + 拒答文本，非知识型 sources=[]"
            "（test_no_anchor_is_not_disguised / test_chat_non_knowledge_has_empty_sources）",
            "AC4 REVIEW 优先，unverified 不绕 guard（test_unverified_does_not_bypass_guard_review）",
            "AC5 前端来源面板/警示 JS 源断言（test_chat_js_sources_panel_and_unverified_warning）",
        ],
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )

    md = [
        "# B14-WD 有出处的回答 · 验收证据",
        "",
        f"- 控制契约：`plans/b14-wd-cited-answers.md`（冻结 v1.0.3）",
        f"- 生成时间：{report['generated_at_utc']}（离线确定性，不读生产语料）",
        f"- git HEAD：`{git_facts['head']}`（分支 `{git_facts['branch']}`）",
        f"- `git status --short`：",
        "```",
        git_facts["status_short"] or "（空）",
        "```",
        "",
        "## 检查结果",
        "",
    ]
    for check in checks:
        md.append(f"- [{'PASS' if check['ok'] else 'FAIL'}] {check['name']} — {check['detail']}")
    md += ["", "## pytest 尾部输出", "", "```", pytest_tail, "```", ""]
    (out_dir / "report.md").write_text("\n".join(md), encoding="utf-8")

    summary_lines = [
        "B14-WD cited answers verification",
        f"result={'PASS' if all_ok else 'FAIL'}",
        f"head={git_facts['head']}",
        f"checks={sum(c['ok'] for c in checks)}/{len(checks)}",
    ]
    (out_dir / "summary.txt").write_text("\n".join(summary_lines) + "\n", encoding="utf-8")

    print("\n".join(summary_lines))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
