"""产品界面（审批队列 / DeliveryRun / 证据链 / PR-CI）只读端点回归。

钉住四件事：
1. 空数据态显示 "暂无/未记录/未采集"，不编造记录；
2. 审批队列字段来自 Run Record 与门禁配置，门禁状态如实标注；
3. 每条记录带字段来源，PR/CI 缺失字段写 "未记录"；
4. 新端点全部 GET 只读，沿用 dashboard 鉴权（客户端已带凭据）。
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.audit.wal import _canonical_payload, _chain_hash
from app.config import settings
from app.main import app
from app.rendering.product_html import approvals_page
from apps.code_review_pipeline.change.bundle import ChangeBundle, FileChange
from apps.code_review_pipeline.change.refs import PullRequestRef
from apps.code_review_pipeline.delivery.models import (
    SCHEMA_VERSION,
    DeliveryRequest,
    DeliveryRun,
    DeliveryRunState,
    DeliveryUsage,
    PushOutcome,
    VerificationEvidence,
)
from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore
from apps.code_review_pipeline.merge_store import MergeRecord
from tests.support import app_client


@pytest.fixture
def run_dir(tmp_path, monkeypatch):
    directory = tmp_path / "delivery-runs"
    directory.mkdir()
    monkeypatch.setattr(settings, "delivery_run_record_dir", str(directory))
    return directory


@pytest.fixture
def log_dir(tmp_path, monkeypatch):
    directory = tmp_path / "audit-logs"
    directory.mkdir()
    monkeypatch.setattr(settings, "log_dir", str(directory))
    return directory


def _bundle() -> ChangeBundle:
    return ChangeBundle(
        base_sha="a" * 40,
        branch="moa/fix",
        title="fix title",
        body="",
        files=(FileChange(path="app/x.py", kind="modified", before_hash="b" * 8, after_hash="c" * 8),),
        patch="diff --git a/app/x.py b/app/x.py",
        patch_hash="p" * 64,
        verify_command=("pytest", "-q", "tests/unit/test_x.py"),
        verify_exit_code=0,
        verify_output="ok",
        model="test-model",
        trace_id="trace-1",
        verify_output_hash="o" * 64,
    )


def _run(
    run_id: str,
    state: DeliveryRunState,
    *,
    push: PushOutcome | None = None,
    merge: MergeRecord | None = None,
    verification: VerificationEvidence | None = None,
    bundle: ChangeBundle | None = None,
) -> DeliveryRun:
    request = DeliveryRequest(
        trace_id="trace-1",
        repo="owner/name",
        base_sha="a" * 40,
        base_branch="main",
        branch="moa/fix",
        goal="fix the bug",
        title="fix title",
        body="",
    )
    moment = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
    return DeliveryRun(
        schema_version=SCHEMA_VERSION,
        run_id=run_id,
        trace_id="trace-1",
        request=request,
        topology="single",
        state=state,
        attempts=(),
        verification=verification,
        verifier_verdicts=(),
        bundle=bundle,
        push=push,
        merge=merge,
        usage=DeliveryUsage(),
        failure=None,
        started_at=moment,
        updated_at=moment,
    )


def _push() -> PushOutcome:
    return PushOutcome(
        branch="moa/fix",
        commit_sha="d" * 40,
        pull_request=PullRequestRef(
            number=42,
            url="https://github.com/owner/name/pull/42",
            head_sha="d" * 40,
        ),
    )


def _save(directory: Path, run: DeliveryRun) -> None:
    asyncio.run(DeliveryRunStore(directory).save(run))


def _write_chain(path: Path, rows: list[dict[str, str]]) -> None:
    previous = ""
    lines: list[str] = []
    for row in rows:
        record = {**row, "prev_hash": previous}
        entry_hash = _chain_hash(previous, _canonical_payload(record))
        record["entry_hash"] = entry_hash
        lines.append(json.dumps(record, ensure_ascii=False))
        previous = entry_hash
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ── 空数据态 ─────────────────────────────────────────────────────────


def test_product_pages_render_empty_states(run_dir, log_dir):
    with app_client(app) as client:
        approvals = client.get("/dashboard/product/approvals")
        assert approvals.status_code == 200
        assert "moa-gateway" in approvals.text
        assert "暂无待审批运行" in approvals.text

        runs = client.get("/dashboard/product/runs")
        assert runs.status_code == 200
        assert "暂无 Run Record（未采集）" in runs.text

        evidence = client.get("/dashboard/product/evidence")
        assert evidence.status_code == 200
        assert "未采集审计文件" in evidence.text
        assert "暂无审计事件（未采集）" in evidence.text
        assert "scripts/verify_audit_chain.py" in evidence.text

        pr_ci = client.get("/dashboard/product/pr-ci")
        assert pr_ci.status_code == 200
        assert "暂无 PR/CI 记录（未采集）" in pr_ci.text

        # 对话页空状态示例只承诺 Web Agent 真能完成的任务（knowledge_search /
        # current_time），不再承诺仓库/测试能力。
        chat = client.get("/dashboard/chat")
        assert chat.status_code == 200
        assert "检查当前仓库" not in chat.text
        assert "帮我检索关于报销流程的文档，并给出引用出处" in chat.text

    chat_js = (
        Path(__file__).resolve().parents[2] / "app" / "static" / "chat.js"
    ).read_text(encoding="utf-8")
    assert "检查当前仓库" not in chat_js
    assert "帮我检索关于报销流程的文档，并给出引用出处" in chat_js

    # 删除接口对不存在的文档返回 200 + {"ok": false}；两个删除入口都必须
    # 先读 ok，失败时如实提示，不能无条件提示「已删除文档」。
    dashboard_js = (
        Path(__file__).resolve().parents[2] / "app" / "static" / "dashboard.js"
    ).read_text(encoding="utf-8")
    assert dashboard_js.count("文档不存在或已被删除") == 2
    assert dashboard_js.count("data.ok !== true") == 2
    for success_toast in (
        "toast('已删除文档')",
        "sessionStorage.setItem('moaToast', '已删除文档')",
    ):
        index = dashboard_js.find(success_toast)
        assert index != -1
        guard = dashboard_js.rfind("data.ok !== true", 0, index)
        assert guard != -1, success_toast + " 前缺少 ok 判定"
        # 同一删除处理函数内：ok 判定之后、成功提示之前必须有失败分支
        assert "文档不存在或已被删除" in dashboard_js[guard:index]

    # ── B8-D：日志轮询保留展开记录 ────────────────────────────────────
    # 先断言行为标记存在（旧实现缺失，这里会直接断言失败），再做结构检查。
    assert "function logKey(" in dashboard_js
    assert "expandedLogKeys" in dashboard_js
    assert "if (!logsLoadingShown)" in dashboard_js
    assert "document.addEventListener('visibilitychange', onLogsVisibility)" in dashboard_js
    assert "if (logsTimer !== null) return" in dashboard_js
    assert "window.clearInterval(logsTimer)" in dashboard_js
    assert "box.setAttribute('role', 'status')" in dashboard_js

    # AC1：加载态只写一次，且受首载标记保护；后台轮询不清表体。
    logs_fn = dashboard_js[
        dashboard_js.index("function loadLogs(") : dashboard_js.index("function logsErrorBox(")
    ]
    assert logs_fn.count("rowState('loading', '加载中…', 8)") == 1
    loading_at = logs_fn.index("rowState('loading', '加载中…', 8)")
    assert logs_fn.rfind("if (!logsLoadingShown)", 0, loading_at) != -1
    assert logs_fn.index("logsLoadingShown = true") < loading_at
    assert "logsLoaded = true" in logs_fn

    # AC5：已有数据时失败只提示，不覆盖表体、不清展开。
    assert "showLogsError('日志刷新失败：' + err.message)" in logs_fn
    assert logs_fn.index("if (logsLoaded)") < logs_fn.index("showLogsError(")
    assert logs_fn.index("if (logsLoaded)") < logs_fn.index(
        "rowState('error', err.message, 8)"
    )

    # AC2：稳定行 key = timestamp + session_id + intent（+ trace_id）。
    key_fn = dashboard_js[
        dashboard_js.index("function logKey(") : dashboard_js.index("function initLogs(")
    ]
    for field in ("entry.timestamp", "entry.session_id", "entry.intent"):
        assert field in key_fn
    assert "expandedLogKeys = Object.create(null)" in dashboard_js

    # AC2/AC3：展开只由 key 表决定，筛选重绘不重置它（清空筛选即恢复）。
    render_fn = dashboard_js[
        dashboard_js.index("function renderLogs(") : dashboard_js.index(
            "function toggleLogDetail("
        )
    ]
    assert "expandedLogKeys[key] ? logDetailRow(entry) : ''" in render_fn
    assert "expandedLogKeys =" not in render_fn
    assert "delete expandedLogKeys" not in render_fn
    toggle_fn = dashboard_js[
        dashboard_js.index("function toggleLogDetail(") : dashboard_js.index("function initOps(")
    ]
    assert "expandedLogKeys[key] = true" in toggle_fn
    assert "delete expandedLogKeys[key]" in toggle_fn
    init_logs_fn = dashboard_js[
        dashboard_js.index("function initLogs(") : dashboard_js.index(
            "function startLogsPolling("
        )
    ]
    assert "filter.addEventListener('input', renderLogs)" in init_logs_fn

    # AC4：document.hidden 暂停；可见时立即拉一次；全文件只有一个 interval。
    poll_fn = dashboard_js[
        dashboard_js.index("function startLogsPolling(") : dashboard_js.index(
            "function stopLogsPolling("
        )
    ]
    assert poll_fn.count("window.setInterval(") == 1
    assert "}, 3000)" in poll_fn
    assert "document.hidden" in poll_fn
    assert "if (logsTimer !== null) return" in poll_fn
    stop_fn = dashboard_js[
        dashboard_js.index("function stopLogsPolling(") : dashboard_js.index(
            "function onLogsVisibility("
        )
    ]
    assert "window.clearInterval(logsTimer)" in stop_fn
    assert "logsTimer = null" in stop_fn
    vis_fn = dashboard_js[
        dashboard_js.index("function onLogsVisibility(") : dashboard_js.index(
            "function loadLogs("
        )
    ]
    assert "document.hidden" in vis_fn
    assert "stopLogsPolling()" in vis_fn
    assert vis_fn.index("startLogsPolling()") < vis_fn.index("loadLogs()")
    assert dashboard_js.count("window.setInterval(") == 1


def test_product_apis_return_empty_shapes(run_dir, log_dir):
    with app_client(app) as client:
        queue = client.get("/dashboard/api/product/approvals").json()
        assert queue["items"] == []
        assert queue["count"] == 0
        assert "未采集" in queue["source_note"]

        runs = client.get("/dashboard/api/product/runs").json()
        assert runs["runs"] == []
        assert runs["count"] == 0

        evidence = client.get("/dashboard/api/product/evidence").json()
        assert evidence["files"] == []
        assert evidence["events"] == []
        assert evidence["verify_command"] == "python scripts/verify_audit_chain.py"

        pr_ci = client.get("/dashboard/api/product/pr-ci").json()
        assert pr_ci["items"] == []
        assert pr_ci["count"] == 0


# ── 导航 ─────────────────────────────────────────────────────────────


def test_product_nav_is_first_and_maintainer_tools_folded(run_dir, log_dir):
    with app_client(app) as client:
        page = client.get("/dashboard/overview")
        assert page.status_code == 200
        text = page.text
        assert 'href="/dashboard/product/approvals"' in text
        assert 'href="/dashboard/product/runs"' in text
        assert 'href="/dashboard/product/evidence"' in text
        assert 'href="/dashboard/product/pr-ci"' in text
        # 维护者入口折叠但仍可达
        assert '<details class="nav-group"' in text
        assert "维护者工具" in text
        assert 'href="/dashboard/ops"' in text
        # 产品任务排在维护者分组之前（Warden-视觉对齐：导航名改为「审批队列」）
        assert text.index("审批队列") < text.index("维护者工具")


# ── 审批队列 ─────────────────────────────────────────────────────────


def test_approval_queue_lists_real_pending_runs_with_gates(run_dir, monkeypatch):
    monkeypatch.setattr(settings, "hitl_approver_ids", ("ou_approver",))
    monkeypatch.setattr(settings, "gateway_allow_insecure", "")
    monkeypatch.setattr(settings, "feishu_operator_open_id", "ou_operator")
    _save(
        run_dir,
        _run(
            "run-push",
            DeliveryRunState.READY_FOR_PUSH_APPROVAL,
            bundle=_bundle(),
        ),
    )
    _save(
        run_dir,
        _run(
            "run-merge",
            DeliveryRunState.AWAITING_MERGE_APPROVAL,
            push=_push(),
            merge=MergeRecord(
                repo="owner/name",
                pr_number=42,
                head_sha="d" * 40,
                state="awaiting_approval",
                ci_state="success",
            ),
        ),
    )
    _save(run_dir, _run("run-done", DeliveryRunState.MERGED, push=_push()))

    with app_client(app) as client:
        data = client.get("/dashboard/api/product/approvals").json()

    assert data["count"] == 2
    assert data["push_count"] == 1
    assert data["merge_count"] == 1
    by_id = {item["run_id"]: item for item in data["items"]}
    assert set(by_id) == {"run-push", "run-merge"}

    push_item = by_id["run-push"]
    assert push_item["repo"] == "owner/name"
    assert push_item["approval_type"] == "push"
    assert push_item["state"] == "ready_for_push_approval"
    assert push_item["bundle_hash"] == _bundle().bundle_hash
    assert push_item["gate"]["expiry"]["status"] == "not_recorded"
    assert "已配置" in push_item["gate"]["allowlist"]["label"]
    assert "可校验" in push_item["gate"]["self_approval"]["label"]
    for gate_name in ("expiry", "allowlist", "self_approval"):
        assert push_item["gate"][gate_name]["source"]

    merge_item = by_id["run-merge"]
    assert merge_item["approval_type"] == "merge"
    assert merge_item["gate"]["expiry"]["label"] == "未记录"


def test_approval_page_shows_gate_labels(run_dir, monkeypatch):
    monkeypatch.setattr(settings, "hitl_approver_ids", ())
    monkeypatch.setattr(settings, "gateway_allow_insecure", "1")
    monkeypatch.setattr(settings, "feishu_operator_open_id", "")
    _save(
        run_dir,
        _run("run-push", DeliveryRunState.READY_FOR_PUSH_APPROVAL, bundle=_bundle()),
    )
    with app_client(app) as client:
        page = client.get("/dashboard/product/approvals")
    assert page.status_code == 200
    assert "run-push" in page.text
    assert "未配置 · insecure 放行" in page.text
    assert "无法校验 · insecure 放行" in page.text


def test_approval_page_links_run_id_to_detail_page(run_dir, monkeypatch):
    monkeypatch.setattr(settings, "hitl_approver_ids", ("ou_approver",))
    monkeypatch.setattr(settings, "gateway_allow_insecure", "")
    monkeypatch.setattr(settings, "feishu_operator_open_id", "ou_operator")
    _save(
        run_dir,
        _run(
            "run-push",
            DeliveryRunState.READY_FOR_PUSH_APPROVAL,
            bundle=_bundle(),
            push=_push(),
        ),
    )
    with app_client(app) as client:
        page = client.get("/dashboard/product/approvals")
        detail = client.get("/dashboard/product/runs/run-push")
    assert page.status_code == 200
    assert (
        '<a class="text-link" href="/dashboard/product/runs/run-push">run-push</a>'
        in page.text
    )
    # 外部 PR 链接保留
    assert 'href="https://github.com/owner/name/pull/42"' in page.text
    # 链接目标就是现有只读详情页
    assert detail.status_code == 200
    assert "验证命令与结果" in detail.text


def _approval_item(run_id: str) -> dict:
    return {
        "run_id": run_id,
        "repo": "owner/name",
        "state_label": "待推送审批",
        "bundle_hash": "b" * 64,
        "approval_type_label": "推送",
        "gate": {
            "expiry": {"status": "not_recorded", "label": "未记录", "source": "x"},
            "allowlist": {"status": "configured", "label": "已配置", "source": "x"},
            "self_approval": {"status": "verifiable", "label": "可校验", "source": "x"},
        },
        "pr_url": "https://github.com/owner/name/pull/42",
    }


def test_approval_run_id_link_encodes_special_characters():
    html = approvals_page({"items": [_approval_item("run 1/a&b")], "count": 1})
    # href 按 URL 安全编码后再 HTML 转义
    assert 'href="/dashboard/product/runs/run%201%2Fa%26b"' in html
    # 显示文案保持原样并做 HTML 转义，不破结构
    assert ">run 1/a&amp;b</a>" in html
    assert "https://github.com/owner/name/pull/42" in html


# ── DeliveryRun 详情 ─────────────────────────────────────────────────


def test_run_detail_uses_run_record_fields(run_dir):
    verification = VerificationEvidence(
        command=("pytest", "-q", "tests/unit/test_x.py"),
        exit_code=0,
        output_hash="o" * 64,
        output_excerpt="3 passed",
    )
    _save(
        run_dir,
        _run(
            "run-detail",
            DeliveryRunState.READY_FOR_PUSH_APPROVAL,
            bundle=_bundle(),
            verification=verification,
        ),
    )
    with app_client(app) as client:
        data = client.get("/dashboard/api/product/runs/run-detail").json()
        page = client.get("/dashboard/product/runs/run-detail")

    assert data["run_id"] == "run-detail"
    assert data["repo"] == "owner/name"
    assert data["bundle_hash"] == _bundle().bundle_hash
    assert data["verification"]["exit_code"] == 0
    assert data["verification"]["command"] == ["pytest", "-q", "tests/unit/test_x.py"]
    assert any(entry["label"] == "开始" for entry in data["timeline"])
    assert "verification" in data["sources"]
    assert page.status_code == 200
    assert "验证命令与结果" in page.text
    assert "字段来源" in page.text


def test_run_detail_unknown_returns_not_found(run_dir):
    with app_client(app) as client:
        api = client.get("/dashboard/api/product/runs/missing-run")
        page = client.get("/dashboard/product/runs/missing-run")
    assert api.status_code == 404
    assert page.status_code == 200
    assert "未找到 Run Record" in page.text


# ── 证据链 ───────────────────────────────────────────────────────────


def test_evidence_chain_reports_valid_chain(log_dir, run_dir):
    # 夹具日期必须落在 load_audit_entries 的最近 7 天窗口内；固定 2026-11-30
    # 会随运行日期推移失效（base 既有缺陷），这里改为运行期当天。
    audit_date = datetime.now(UTC).date().isoformat()
    _write_chain(
        log_dir / f"audit-{audit_date}.jsonl",
        [
            {"timestamp": f"{audit_date}T10:00:00+00:00", "agent_name": "a", "intent": "delivery"},
            {"timestamp": f"{audit_date}T10:00:05+00:00", "agent_name": "b", "intent": "merge"},
        ],
    )
    _save(run_dir, _run("run-link", DeliveryRunState.MERGED))
    with app_client(app) as client:
        data = client.get("/dashboard/api/product/evidence").json()
    assert data["file_count"] == 1
    assert data["files"][0]["state"].startswith("完整")
    assert data["files"][0]["broken_line"] is None
    assert data["broken_files"] == 0
    assert data["event_count"] == 2
    assert data["run_count"] == 1
    assert data["runs"][0]["run_id"] == "run-link"


def test_evidence_chain_reports_broken_chain(log_dir, run_dir):
    path = log_dir / "audit-2026-11-30.jsonl"
    _write_chain(
        path,
        [{"timestamp": "2026-11-30T10:00:00+00:00", "agent_name": "a"}],
    )
    # 篡改第二行：追加一条 prev_hash 对不上的记录
    lines = path.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[0])
    tampered["prev_hash"] = "d" * 64
    tampered["entry_hash"] = "e" * 64
    path.write_text(lines[0] + "\n" + json.dumps(tampered) + "\n", encoding="utf-8")
    with app_client(app) as client:
        data = client.get("/dashboard/api/product/evidence").json()
    assert data["broken_files"] == 1
    assert "第 2 行起无法证明连续" in data["files"][0]["state"]


def test_evidence_chain_projects_channel_fields_and_filters(log_dir, run_dir):
    audit_date = datetime.now(UTC).date().isoformat()
    bundle_hash = "b" * 64
    head_sha = "c" * 40
    _write_chain(
        log_dir / f"audit-{audit_date}.jsonl",
        [
            {
                "timestamp": f"{audit_date}T10:00:00+00:00",
                "agent_name": "legacy",
                "intent": "delivery",
                "run_id": "run-channel-a",
            },
            {
                "timestamp": f"{audit_date}T10:00:05+00:00",
                "agent_name": "channel_approval",
                "intent": "channel_approval",
                "guard_action": "channel_applied_approve",
                "hitl_decision": "approve",
                "run_id": "run-channel-a",
                "hitl_id": "hitl-a",
                "trace_id": "hitl-a",
                "channel": "feishu",
                "gate": "push",
                "decision": "approve",
                "reason": "",
                "approver_open_id": "ou_approver",
                "operator": "operator-1",
                "message_id": "om_1",
                "event_id": "ev_1",
                "bundle_hash": bundle_hash,
                "head_sha": head_sha,
            },
            {
                "timestamp": f"{audit_date}T10:00:08+00:00",
                "agent_name": "channel_approval",
                "intent": "channel_approval",
                "run_id": "run-channel-b",
                "hitl_id": "hitl-b",
                "trace_id": "hitl-b",
                "channel": "feishu",
                "gate": "merge",
                "decision": "reject",
                "reason": "self_approval",
                "approver_open_id": "ou_same",
                "operator": "ou_same",
            },
            {
                "timestamp": f"{audit_date}T10:00:03+00:00",
                "agent_name": "human_decision",
                "intent": "human_decision",
                "task_id": "hitl-legacy",
                "trace_id": "hitl-legacy",
                "run_id": "run-channel-a",
                "decision": "approve",
                "operator": "legacy-approver",
            },
        ],
    )
    _save(run_dir, _run("run-channel-a", DeliveryRunState.MERGED))
    _save(run_dir, _run("run-channel-b", DeliveryRunState.MERGED))

    with app_client(app) as client:
        by_run = client.get(
            "/dashboard/api/product/evidence", params={"run_id": "run-channel-a"}
        ).json()
        by_hitl = client.get(
            "/dashboard/api/product/evidence", params={"hitl_id": "hitl-a"}
        ).json()
        legacy_hitl = client.get(
            "/dashboard/api/product/evidence", params={"hitl_id": "hitl-legacy"}
        ).json()
        unfiltered = client.get("/dashboard/api/product/evidence").json()

    assert by_run["event_count"] == 3
    assert [event["agent_name"] for event in by_run["events"]] == [
        "channel_approval",
        "human_decision",
        "legacy",
    ]
    channel = by_run["events"][0]
    assert channel["channel"] == "feishu"
    assert channel["gate"] == "push"
    assert channel["decision"] == "approve"
    assert channel["reason"] == ""
    assert channel["approver"] == "ou_approver"
    assert channel["operator"] == "operator-1"
    assert channel["message_id"] == "om_1"
    assert channel["event_id"] == "ev_1"
    assert channel["bundle_hash"] == bundle_hash
    assert channel["head_sha"] == head_sha
    legacy = by_run["events"][-1]
    assert legacy["channel"] == ""
    assert legacy["gate"] == ""
    assert legacy["decision"] == ""
    assert legacy["bundle_hash"] == ""
    assert by_run["run_count"] == 1
    assert by_run["runs"][0]["run_id"] == "run-channel-a"

    assert by_hitl["event_count"] == 1
    assert by_hitl["events"][0]["event_id"] == "ev_1"
    assert by_hitl["runs"][0]["run_id"] == "run-channel-a"

    assert legacy_hitl["event_count"] == 1
    assert legacy_hitl["events"][0]["operator"] == "legacy-approver"
    assert legacy_hitl["events"][0]["channel"] == ""

    assert unfiltered["event_count"] == 4
    assert {event["agent_name"] for event in unfiltered["events"]} == {
        "channel_approval",
        "human_decision",
        "legacy",
    }


# ── PR / CI 状态 ─────────────────────────────────────────────────────


def test_pr_ci_shows_existing_fields_and_missing_labels(run_dir):
    _save(
        run_dir,
        _run(
            "run-ci",
            DeliveryRunState.AWAITING_MERGE_APPROVAL,
            push=_push(),
            merge=MergeRecord(
                repo="owner/name",
                pr_number=42,
                head_sha="d" * 40,
                state="awaiting_approval",
                ci_state="success",
                approver="alice",
            ),
        ),
    )
    _save(run_dir, _run("run-no-pr", DeliveryRunState.MERGED))
    with app_client(app) as client:
        data = client.get("/dashboard/api/product/pr-ci").json()
    assert data["count"] == 1
    item = data["items"][0]
    assert item["run_id"] == "run-ci"
    assert item["pr_number"] == 42
    assert item["pr_url"] == "https://github.com/owner/name/pull/42"
    assert item["ci_label"] == "通过"
    assert item["mergeable_label"] == "未记录"
    assert item["approver"] == "alice"
    assert "未调用 GitHub" in item["source"]


def test_pr_ci_marks_uncollected_checks_without_merge_record(run_dir):
    _save(run_dir, _run("run-pushed", DeliveryRunState.WAITING_CI, push=_push()))
    with app_client(app) as client:
        data = client.get("/dashboard/api/product/pr-ci").json()
    item = data["items"][0]
    assert item["ci_state"] == ""
    assert "未采集" in item["checks_label"]
    assert item["mergeable_label"] == "未记录"


# ── 只读约束 ─────────────────────────────────────────────────────────

# W-P1 唯一写端点：放弃运行（契约 §3.5）。这是 test_product_apis_are_get_only
# 例外清单里唯一允许的 POST；其余 /dashboard/api/product/* 路径仍必须 405。
_ABANDON_PATH = "/dashboard/api/product/runs/run-get-only/abandon"


@pytest.mark.parametrize(
    "path",
    [
        "/dashboard/api/product/approvals",
        "/dashboard/api/product/runs",
        "/dashboard/api/product/evidence",
        "/dashboard/api/product/pr-ci",
        "/dashboard/api/product/ops/summary",
        "/dashboard/api/product/ops/approvals",
    ],
)
def test_product_apis_are_get_only(path, run_dir, log_dir):
    with app_client(app) as client:
        assert client.get(path).status_code == 200
        assert client.post(path, json={}).status_code == 405


def test_approval_center_error_state_is_not_empty_state(run_dir, log_dir, monkeypatch):
    """AC9 / 契约 §3.3：未预期异常渲染独立错误区块，不冒充「未采集」。"""
    from app.routes import product_surface as route_mod

    def boom(window):
        raise RuntimeError("aggregate exploded")

    monkeypatch.setattr(route_mod.service, "build_ops_summary", boom)
    with app_client(app) as client:
        page = client.get("/dashboard/product/approvals")
    assert page.status_code == 200
    assert "读取失败" in page.text
    assert "RuntimeError" in page.text
    assert "aggregate exploded" in page.text
    assert "暂无待审批运行" not in page.text
    assert "这不是「未采集」或「窗口内无数据」" in page.text


def test_run_list_liveness_honours_heartbeat_env(run_dir, monkeypatch):
    """AC4：存活阈值 = 3 × DELIVERY_HEARTBEAT_S，不是写死 90s。"""
    from datetime import timedelta

    monkeypatch.setenv("DELIVERY_HEARTBEAT_S", "10")
    _save(run_dir, _run("run-heartbeat", DeliveryRunState.WAITING_CI))
    (run_dir / "run-heartbeat.heartbeat").write_text(
        (datetime.now(UTC) - timedelta(seconds=45)).isoformat() + "\n",
        encoding="utf-8",
    )
    with app_client(app) as client:
        data = client.get("/dashboard/api/product/runs").json()
    run = next(item for item in data["runs"] if item["run_id"] == "run-heartbeat")
    # 45s > 3 × 10s → stale；若误用默认 30s（阈值 90s）会变成 live。
    assert run["liveness"] == "stale"


def test_abandon_is_the_only_allowed_post(run_dir, log_dir, monkeypatch):
    """新 POST 存在且受令牌闸保护：无令牌 403、无 run 404；它不放宽其他路径。"""
    monkeypatch.setattr(settings, "hitl_web_approver_token", "tok-get-only")
    with app_client(app) as client:
        # 例外清单里的这个 POST 不再是 405：
        assert client.post(_ABANDON_PATH, json={"reason": "x"}).status_code == 403
        # 其他既有路径仍是 405（例如 runs 列表本身）：
        assert client.post("/dashboard/api/product/runs", json={}).status_code == 405
        # abort 邻近路径也不被意外放行：
        assert client.post(
            "/dashboard/api/product/runs/other-run/abandon", json={"reason": "x"}
        ).status_code == 403


# ── W-P2 审批执行面：队列扩展字段、页面按钮与 POST 白名单 ─────────────


def test_approval_queue_includes_sidecar_and_merge_summary(run_dir, monkeypatch):
    import time

    from apps.code_review_pipeline.delivery.push_approval_registry import write_pending

    _save(
        run_dir,
        _run("run-push", DeliveryRunState.READY_FOR_PUSH_APPROVAL, bundle=_bundle()),
    )
    write_pending(
        run_dir,
        hitl_id="hitl-side",
        run_id="run-push",
        repo="owner/name",
        branch="moa/fix",
        card_message_id="om_card_1",
        target="oc_chat",
        created_at=time.time() - 10,
        expires_at=time.time() + 300,
    )
    _save(
        run_dir,
        _run(
            "run-merge",
            DeliveryRunState.AWAITING_MERGE_APPROVAL,
            push=_push(),
            merge=MergeRecord(
                repo="owner/name",
                pr_number=42,
                head_sha="d" * 40,
                state="awaiting_approval",
                ci_state="failure",
                ci_failing=({"name": "unit", "url": "https://example.test/1"},),
                approver="alice",
                bundle_hash="b" * 64,
            ),
        ),
    )

    with app_client(app) as client:
        data = client.get("/dashboard/api/product/approvals").json()
    by_id = {item["run_id"]: item for item in data["items"]}
    push_item = by_id["run-push"]
    assert push_item["push_hitl_id"] == "hitl-side"
    assert push_item["has_push_sidecar"] is True
    assert push_item["expires_at"]
    assert push_item["merge"] is None

    merge_item = by_id["run-merge"]
    assert merge_item["has_push_sidecar"] is False
    assert merge_item["push_hitl_id"] == ""
    summary = merge_item["merge"]
    assert summary["pr_number"] == 42
    assert summary["head_sha"] == "d" * 40
    assert summary["state"] == "awaiting_approval"
    assert summary["ci_state"] == "failure"
    assert summary["ci_failing"] == [{"name": "unit"}]
    assert summary["bundle_hash"] == "b" * 64
    assert summary["approver"] == "alice"
    assert summary["merged_sha"] == ""
    assert summary["failure_reason"] == ""


def test_approval_page_renders_push_and_merge_action_buttons(run_dir, log_dir, monkeypatch):
    import time

    from apps.code_review_pipeline.delivery.push_approval_registry import write_pending

    monkeypatch.setattr(settings, "gateway_allow_insecure", "")
    _save(
        run_dir,
        _run("run-push-live", DeliveryRunState.READY_FOR_PUSH_APPROVAL, bundle=_bundle()),
    )
    (run_dir / "run-push-live.heartbeat").write_text(
        datetime.now(UTC).isoformat() + "\n", encoding="utf-8"
    )
    write_pending(
        run_dir,
        hitl_id="hitl-page",
        run_id="run-push-live",
        repo="owner/name",
        branch="moa/fix",
        card_message_id="om_card_2",
        target="oc_chat",
        created_at=time.time() - 5,
        expires_at=time.time() + 300,
    )
    _save(
        run_dir,
        _run(
            "run-merge-await",
            DeliveryRunState.AWAITING_MERGE_APPROVAL,
            push=_push(),
            merge=MergeRecord(
                repo="owner/name",
                pr_number=42,
                head_sha="e" * 40,
                state="awaiting_approval",
                ci_state="success",
            ),
        ),
    )
    with app_client(app) as client:
        page = client.get("/dashboard/product/approvals")
    assert page.status_code == 200
    text = page.text
    assert 'id="push-dialog"' in text
    assert 'id="merge-dialog"' in text
    assert "data-push-approve=" in text and "data-push-reject=" in text
    assert 'data-push-hitl="hitl-page"' in text
    assert "data-merge-approve=" in text and "data-merge-reject=" in text
    assert "e" * 40 in text


def test_product_post_whitelist_is_exactly_three():
    paths = app.openapi()["paths"]
    posts = {
        path
        for path, methods in paths.items()
        if path.startswith("/dashboard/api/product") and "post" in methods
    }
    assert posts == {
        "/dashboard/api/product/runs/{run_id}/abandon",
        "/dashboard/api/product/runs/{run_id}/push-decision",
        "/dashboard/api/product/runs/{run_id}/merge-decision",
    }
