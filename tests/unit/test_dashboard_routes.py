import asyncio
import json
import os

from app.agents import provider
from app.deps import command_mode, knowledge_base, memory
from app.main import app
import app.routes.dashboard as dashboard_routes
from tests.support import app_client
from tests.conftest import _needs_vector_db


def test_dashboard_pages_render():
    with app_client(app) as client:
        for path in ("/dashboard", "/dashboard/overview", "/dashboard/knowledge",
                     "/dashboard/sessions", "/dashboard/test", "/dashboard/logs",
                     "/dashboard/ops", "/dashboard/experiments"):
            res = client.get(path)
            assert res.status_code == 200
            assert "moa-gateway" in res.text


def test_dashboard_static_assets_served():
    with app_client(app) as client:
        assert client.get("/dashboard/static/tokens.css").status_code == 200
        assert client.get("/dashboard/static/dashboard.css").status_code == 200
        assert client.get("/dashboard/static/dashboard.js").status_code == 200


def _header_columns(html: str, tbody_id: str) -> int:
    """取包含 tbody_id 的那张表，返回其表头列数。"""
    marker = f'<tbody id="{tbody_id}">'
    end = html.index(marker)
    start = html.rindex("<table", 0, end)
    thead = html[start:end].replace("<thead>", "").replace("</thead>", "")
    return thead.count("<th")


def test_table_headers_match_state_colspans():
    """AC3：JS 三态行的 colspan 必须与后端渲染的表头列数一致。"""
    with app_client(app) as client:
        knowledge = client.get("/dashboard/knowledge").text
        sessions = client.get("/dashboard/sessions").text
        logs = client.get("/dashboard/logs").text
        ops = client.get("/dashboard/ops").text
        js = client.get("/dashboard/static/dashboard.js").text
    assert _header_columns(knowledge, "kb-body") == 4
    assert _header_columns(sessions, "session-body") == 4
    assert _header_columns(logs, "log-body") == 8
    assert _header_columns(ops, "ops-flag-body") == 3
    for cols in (4, 8, 3):
        assert f"rowState('loading', '加载中…', {cols})" in js
        assert f"rowState('error', err.message, {cols})" in js


def test_dashboard_logs_api_returns_list():
    with app_client(app) as client:
        res = client.get("/dashboard/api/logs")
        assert res.status_code == 200
        data = res.json()
        assert isinstance(data.get("logs"), list)


@_needs_vector_db
def test_dashboard_upload_and_delete_document():
    with app_client(app) as client:
        res = client.post("/dashboard/upload", json={"title": "dashboard test", "content": "hello world"})
        assert res.status_code == 200
        doc_id = res.json()["id"]
        docs = client.get("/knowledge/list").json()["documents"]
        assert any(d["id"] == doc_id for d in docs)
        deleted = client.post("/dashboard/delete", json={"doc_id": doc_id})
        assert deleted.json()["ok"] is True


def test_dashboard_clear_session_clears_memory_and_mode():
    sid = "test-session-clear"
    memory.add(sid, "hi", "hello")
    command_mode.set(sid, "coder")
    assert memory.get_history(sid)
    assert command_mode.get(sid) == "coder"
    with app_client(app) as client:
        res = client.post(f"/dashboard/api/sessions/{sid}/clear")
        assert res.status_code == 200
        assert res.json()["ok"] is True
    assert memory.get_history(sid) == []
    assert command_mode.get(sid) is None


def test_dashboard_session_detail_and_mode():
    sid = "test-session-detail"
    memory.add(sid, "user q", "assistant a")
    try:
        with app_client(app) as client:
            detail = client.get(f"/dashboard/api/sessions/{sid}")
            assert detail.status_code == 200
            data = detail.json()
            assert data["id"] == sid
            assert any(h["role"] == "user" and h["content"] == "user q" for h in data["history"])
            page = client.get(f"/dashboard/sessions/{sid}")
            assert page.status_code == 200
            assert "会话详情" in page.text
            mode = client.post(f"/dashboard/api/sessions/{sid}/mode", json={"mode": "coder"})
            assert mode.status_code == 200
            assert mode.json()["mode"] == "coder"
            assert command_mode.get(sid) == "coder"
    finally:
        memory.clear(sid)
        command_mode.clear(sid)


def test_dashboard_session_history_marks_pending_review(monkeypatch):
    """AC1/AC2/AC6a：待审批草稿在列表与详情里带 pending_review，普通条目不新增键。

    用真实 ``ConversationMemory`` 造一轮待审批 + 两轮正常问答，monkeypatch 到
    路由模块的 ``memory`` 上；断言投影形状、80 字截断与 message_count 计数都
    与改造前一致，只有 pending 条目多一个标记。
    """
    from app.memory import ConversationMemory

    sid = "test-session-pending-surfaces"
    long_answer = "正常回答" + "x" * 100  # 超过 80 字，验证列表预览仍截断
    mem = ConversationMemory()
    mem.add_pending(sid, "待审批问题", "待审批草稿", trace_id="trace-pending")
    mem.add(sid, "普通问题一", long_answer)
    mem.add(sid, "普通问题二", "普通回答二")
    monkeypatch.setattr(dashboard_routes, "memory", mem)

    with app_client(app) as client:
        listing = client.get("/dashboard/api/sessions")
        assert listing.status_code == 200
        session = next(s for s in listing.json()["sessions"] if s["id"] == sid)
        detail = client.get(f"/dashboard/api/sessions/{sid}")
        assert detail.status_code == 200

    full = mem.get_history(sid, limit=50)
    assert len(full) == 6
    assert len(long_answer) > 80

    # message_count 语义不变：仍按完整历史条数计。
    assert session["message_count"] == len(full)

    # 列表：pending 条目带标记，普通条目**不带**该键；content 仍按 80 字截断。
    expected_preview = []
    for entry in full[-6:]:
        view = {"role": entry["role"], "content": entry["content"][:80]}
        if entry.get("pending_review") is True:
            view["pending_review"] = True
        expected_preview.append(view)
    assert session["history"] == expected_preview
    assert session["history"][1].get("pending_review") is True
    assert "pending_review" not in session["history"][0]
    assert "pending_review" not in session["history"][3]
    assert session["history"][3]["content"] == long_answer[:80]

    # 详情：pending 条目透传标记，content 不截断，其余条目形状不变。
    detail_history = detail.json()["history"]
    assert detail_history[1] == {
        "role": "assistant",
        "content": "待审批草稿",
        "pending_review": True,
    }
    assert "pending_review" not in detail_history[0]
    assert "pending_review" not in detail_history[3]
    assert detail_history[3]["content"] == long_answer
    assert [h["content"] for h in detail_history] == [h["content"] for h in full]


@_needs_vector_db
def test_dashboard_knowledge_file_upload_detail_search():
    with app_client(app) as client:
        res = client.post(
            "/dashboard/api/knowledge/upload_file",
            files={"file": ("demo.md", b"# demo\nredis config guide", "text/markdown")},
        )
        assert res.status_code == 200
        doc_id = res.json()["id"]
        try:
            detail = client.get(f"/dashboard/api/knowledge/{doc_id}")
            assert detail.status_code == 200
            assert detail.json()["doc"]["title"] == "demo.md"
            page = client.get(f"/dashboard/knowledge/{doc_id}")
            assert page.status_code == 200
            assert "文档详情" in page.text
            search = client.post("/dashboard/api/knowledge/search", json={"query": "redis"})
            assert search.status_code == 200
            assert search.json()["doc_count"] >= 1
        finally:
            asyncio.run(knowledge_base.delete_doc(doc_id))


def test_dashboard_ops_config_update(monkeypatch):
    # ADR-038：ops 写入默认 fail-closed；本用例钉的是"开关开时行为与修复前一致"，
    # 显式打开闸门，断言本身零改动。
    monkeypatch.setenv("DASHBOARD_OPS_WRITE", "1")
    saved = (
        os.environ.get("LLM_PROVIDER"),
        os.environ.get("LLM_MODEL"),
        os.environ.get("LLM_BASE_URL"),
        os.environ.get("LLM_API_KEY"),
    )
    try:
        with app_client(app) as client:
            res = client.post(
                "/dashboard/api/ops/config",
                json={
                    "provider": "openai_compatible",
                    "model": "test-model",
                    "base_url": "http://localhost:9/v1",
                    "api_key": "sk-test",
                },
            )
            assert res.status_code == 200
            body = res.json()["llm"]
            assert body["provider"] == "openai_compatible"
            assert body["model"] == "test-model"
            assert body["base_url"] == "http://localhost:9/v1"
            assert body["api_key_set"] is True
            cfg = client.get("/dashboard/api/ops/config").json()
            assert cfg["llm"]["provider"] == "openai_compatible"
            assert cfg["llm"]["model"] == "test-model"
            assert "sk-test" not in json.dumps(cfg)
            page = client.get("/dashboard/ops")
            assert page.status_code == 200
            assert "Provider" in page.text
    finally:
        for key, value in zip(
            ("LLM_PROVIDER", "LLM_MODEL", "LLM_BASE_URL", "LLM_API_KEY"),
            saved,
        ):
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_dashboard_ops_config_empty_api_key_keeps_runtime_key(monkeypatch):
    # 同上：闸门显式打开，被钉住的仍是"空 api_key 不覆盖运行时 key"这条不变量。
    monkeypatch.setenv("DASHBOARD_OPS_WRITE", "1")
    saved = (
        os.environ.get("LLM_PROVIDER"),
        os.environ.get("LLM_MODEL"),
        os.environ.get("LLM_BASE_URL"),
        os.environ.get("LLM_API_KEY"),
    )
    os.environ["LLM_API_KEY"] = "sk-keep-me"
    try:
        with app_client(app) as client:
            res = client.post(
                "/dashboard/api/ops/config",
                json={"model": "keep-model", "base_url": "http://localhost:9/v1", "api_key": ""},
            )
            assert res.status_code == 200
            assert res.json()["llm"]["api_key_set"] is True
            assert os.environ.get("LLM_API_KEY") == "sk-keep-me"
            cfg = client.get("/dashboard/api/ops/config").json()
            assert cfg["llm"]["api_key_set"] is True
    finally:
        for key, value in zip(
            ("LLM_PROVIDER", "LLM_MODEL", "LLM_BASE_URL", "LLM_API_KEY"),
            saved,
        ):
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_dashboard_sidebar_reflects_auth_config():
    saved = os.environ.get("DASHBOARD_PASSWORD")
    # 中间件的 dashboard 密码在 import app.main 时就已固化，客户端凭据必须用那份值；
    # 因此先建好已鉴权客户端，再改环境变量——本用例只关心侧边栏渲染时读到的环境值。
    client = app_client(app)
    os.environ["DASHBOARD_PASSWORD"] = "pw"
    try:
        with client:
            page = client.get("/dashboard")
            assert page.status_code == 200
            assert "鉴权已启用" in page.text
            assert "无鉴权" not in page.text
    finally:
        if saved is None:
            os.environ.pop("DASHBOARD_PASSWORD", None)
        else:
            os.environ["DASHBOARD_PASSWORD"] = saved


def test_dashboard_flag_set_and_delete():
    with app_client(app) as client:
        res = client.post("/dashboard/api/ops/flags/evaluator.enabled", json={"value": False})
        assert res.status_code == 200
        cfg = client.get("/dashboard/api/ops/config").json()
        flag = next(f for f in cfg["flags"] if f["name"] == "evaluator.enabled")
        assert flag["value"] is False
        deleted = client.delete("/dashboard/api/ops/flags/evaluator.enabled")
        assert deleted.status_code == 200
        cfg = client.get("/dashboard/api/ops/config").json()
        flag = next(f for f in cfg["flags"] if f["name"] == "evaluator.enabled")
        assert flag["value"] is True


def test_dashboard_ops_test_message(monkeypatch):
    async def fake_chat(self, messages, **kwargs):
        return "pong"

    monkeypatch.setattr(provider.LLMClient, "chat", fake_chat)
    with app_client(app) as client:
        res = client.post("/dashboard/api/ops/test", json={"message": "hi"})
        assert res.status_code == 200
        data = res.json()
        assert data["ok"] is True
        assert data["reply"] == "pong"


def test_dashboard_obsidian_sync_disabled_returns_clear_message(monkeypatch):
    class FakeObsidianSync:
        enabled = False

        def status(self):
            return {
                "enabled": False,
                "root": "",
                "subfolder": "",
                "docs": 0,
                "last_sync": "",
                "last_error": "",
            }

    monkeypatch.setattr(dashboard_routes, "obsidian_sync", FakeObsidianSync())
    with app_client(app) as client:
        res = client.post("/dashboard/api/ops/obsidian/sync")
    assert res.status_code == 200
    body = res.json()
    assert body["enabled"] is False
    assert body["changed"] == 0
    assert "未启用" in body["message"]


def test_dashboard_flag_rejects_non_boolean_value():
    with app_client(app) as client:
        res = client.post("/dashboard/api/ops/flags/canary.enabled", json={"value": 50})
        assert res.status_code == 400
        body = res.json()
        assert body["error"] == "invalid_flag_value"
        cfg = client.get("/dashboard/api/ops/config").json()
        flag = next(f for f in cfg["flags"] if f["name"] == "canary.enabled")
        assert flag["value"] is False


def test_ops_provider_options_come_from_registry():
    """ops 表单的下拉选项必须由供应商注册表派生，防两处清单再次漂移。"""
    from app.agents.provider_registry import visible_options

    with app_client(app) as client:
        res = client.get("/dashboard/ops")
        assert res.status_code == 200
        for spec in visible_options():
            assert f'value="{spec.value}"' in res.text, spec.value
            assert spec.label in res.text, spec.label
