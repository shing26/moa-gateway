"""B14-WD 有出处的回答：离线确定性 fixture（契约 plans/b14-wd-cited-answers.md §5）。

覆盖 AC1（retriever 字段与顺序）、AC2（工具尾段）、AC3（聊天响应 sources +
协议兼容）、AC4（无锚点失败路径）、AC5（前端面板/警示的 JS 源断言）、
AC11（text 逐字可读）。全部不连生产向量库 / 知识库 / Redis。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.agents.tools import tool_registry
from app.pipeline import (
    UNVERIFIED_ANSWER_TEXT,
    _extract_sources_from_slot,
    PipelineResult,
)
from app.vectordb import VectorDBClient, VectorDocument
from app.vectordb.retriever import ContextRetriever, RetrievalResult

# —— AC1：retriever 保留元数据且顺序确定 ——


def _knowledge_doc(index: int, content: str) -> VectorDocument:
    return VectorDocument(
        id=f"d1:chunk:{index}",
        content=content,
        metadata={
            "source": "knowledge",
            "doc_id": "d1",
            "title": "报销流程",
            "chunk": index,
            "created_at": "2026-12-01T00:00:00Z",
        },
    )


@pytest.mark.asyncio
async def test_retriever_sources_fields_and_order() -> None:
    client = VectorDBClient()
    await client.upsert(_knowledge_doc(0, "报销流程第一步：提交发票"))
    await client.upsert(_knowledge_doc(1, "报销流程第二步：等待审批"))
    retriever = ContextRetriever(client)

    result = await retriever.retrieve_knowledge("报销")
    assert result.doc_count == 2
    assert len(result.sources) == len(result.chunks)
    ids = {s.chunk_id for s in result.sources}
    assert "d1:chunk:0" in ids and "d1:chunk:1" in ids
    for source in result.sources:
        assert source.doc_id == "d1"
        assert source.title == "报销流程"
        assert source.retrieved_at  # 非空 RFC3339 UTC
        assert source.retrieved_at.endswith("Z")
        assert source.verified is True
        assert source.content_digest is None  # Q1 裁决 A：无 digest 字段
        assert source.unverified_reason == "no_digest"

    # retrieve()（会话上下文路径）不落 sources（契约 §3.2）
    session_result = await retriever.retrieve("报销", session_id="s1")
    assert session_result.sources == ()


@pytest.mark.asyncio
async def test_retriever_sources_without_doc_id_is_unverified() -> None:
    """metadata 无 doc_id/title 的候选仍产出条目但 verified=False（不编造）。"""
    client = VectorDBClient()
    await client.upsert(
        VectorDocument(
            id="anon:chunk:0", content="匿名片段",
            metadata={"source": "knowledge"},  # 有知识来源标记但缺 doc_id/title
        )
    )
    retriever = ContextRetriever(client)
    result = await retriever.retrieve_knowledge("匿名片段")
    assert result.doc_count == 1
    source = result.sources[0]
    assert source.doc_id == ""
    assert source.verified is False


# —— AC2：工具输出人读文本 + 机读 sources 尾段 ——


@pytest.mark.asyncio
async def test_tool_output_sources_tail(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from app.vectordb.retriever import RetrievalSource

    source = RetrievalSource(
        doc_id="d1", title="报销流程", chunk_id="d1:chunk:0",
        created_at="2026-12-01T00:00:00Z", content_digest=None,
        unverified_reason="no_digest", retrieved_at="2026-12-13T00:00:00Z",
        verified=True,
    )
    fake = SimpleNamespace(
        retrieve_knowledge=AsyncMock(
            return_value=RetrievalResult(
                chunks=["chunk one"], context="chunk one", doc_count=1,
                sources=(source,),
            )
        )
    )
    monkeypatch.setattr("app.knowledge_access.get_retriever", lambda: fake)

    tool = tool_registry.get("knowledge_search")
    result = await tool.handler("报销")
    # 人读部分原样保留
    assert result.startswith("来源文档数: 1\n\nchunk one")
    # 固定格式尾段，标记之间可 json.loads
    assert "[SOURCES_JSON]" in result and result.rstrip().endswith("[/SOURCES_JSON]")
    payload = json.loads(result.split("[SOURCES_JSON]", 1)[1].rsplit("[/SOURCES_JSON]", 1)[0])
    assert payload[0]["doc_id"] == "d1"
    assert payload[0]["chunk_id"] == "d1:chunk:0"
    assert payload[0]["retrieved_at"] == "2026-12-13T00:00:00Z"
    assert payload[0]["verified"] is True


@pytest.mark.asyncio
async def test_tool_output_no_tail_when_sources_empty(monkeypatch) -> None:
    """sources 为空时不追加尾段：既有 endswith("x"*2000) 断言形态逐字保持。"""
    from unittest.mock import AsyncMock

    fake = SimpleNamespace(
        retrieve_knowledge=AsyncMock(
            return_value=RetrievalResult(
                chunks=["x" * 5000], context="x" * 5000, doc_count=1, sources=(),
            )
        )
    )
    monkeypatch.setattr("app.knowledge_access.get_retriever", lambda: fake)
    tool = tool_registry.get("knowledge_search")
    result = await tool.handler("long context")
    assert result.endswith("x" * 2000)
    assert "[SOURCES_JSON]" not in result


# —— PipelineResult slot 通道 ——


def test_extract_sources_from_slot_parses_tail() -> None:
    slot = {
        "task_results": [
            [
                {
                    "index": 0,
                    "action": "call_tool",
                    "tool": "knowledge_search",
                    "observation": "来源文档数: 1\n\nctx\n[SOURCES_JSON]"
                    + json.dumps([{"doc_id": "d1", "chunk_id": "d1:chunk:0", "title": "t"}])
                    + "[/SOURCES_JSON]",
                }
            ]
        ]
    }
    sources = _extract_sources_from_slot(slot)
    assert sources and sources[0]["doc_id"] == "d1"


def test_extract_sources_from_slot_empty_without_steps() -> None:
    assert _extract_sources_from_slot({}) == ()
    assert _extract_sources_from_slot({"task_results": [[{"tool": "current_time", "observation": "2026"}]]}) == ()


def test_pipeline_result_sources_default_tuple() -> None:
    # 既有位置参数构造不破（协议兼容）
    result = PipelineResult(trace_id="t", state="", intent="", text="x", status="ok")
    assert result.sources == ()


# —— AC3/AC4/AC11：端到端（mock agent 写 slot，走真 pipeline/guard/memory）——


class _SlotAgent:
    """模拟 TaskAgent：execute 后往 envelope.agent_local_slot 写 task_results。"""

    def __init__(self, observation: str, tool: str = "knowledge_search") -> None:
        self._observation = observation
        self._tool = tool

    async def execute(self, envelope):
        envelope.agent_local_slot["task_results"] = [
            [
                {
                    "index": 0,
                    "action": "call_tool",
                    "tool": self._tool,
                    "observation": self._observation,
                }
            ]
        ]
        return "任务完成报告：已检索知识库"


class _MemoryStub:
    def __init__(self) -> None:
        self.added = []

    def get_history(self, session_id):
        return []

    def add(self, session_id, user_msg, assistant_msg, sources=None):
        self.added.append((session_id, user_msg, assistant_msg, sources))

    def clear(self, session_id):
        pass


def _sources_json_tail(items: list[dict]) -> str:
    return "\n[SOURCES_JSON]" + json.dumps(items, ensure_ascii=False) + "[/SOURCES_JSON]"


def _anchor_item() -> dict:
    return {
        "doc_id": "d1", "title": "报销流程", "chunk_id": "d1:chunk:0",
        "created_at": "2026-12-01T00:00:00Z", "content_digest": None,
        "unverified_reason": "no_digest", "retrieved_at": "2026-12-13T00:00:00Z",
        "verified": True,
    }


def _make_cited_pipeline(memory=None):
    """与 tests/unit/test_pipeline.make_pipeline 同构，但路由固定 intent=task。"""
    from tests.unit.test_pipeline import (
        FakeCommandMode, FakeEvaluator, FakeFlagClient, FakeRetriever, FakeRouter,
    )

    from app.engine import Engine
    from app.guard.guard_service import GuardService
    from app.outbound.adapter import ResponseAdapter
    from app.pipeline import MoAPipeline

    return MoAPipeline(
        engine=Engine(),
        router=FakeRouter(intent="task"),
        memory=memory or _MemoryStub(),
        adapter=ResponseAdapter(),
        evaluator=FakeEvaluator(),
        retriever=FakeRetriever(),
        prompt_registry=object(),
        flag_client=FakeFlagClient(),
        guard_service=GuardService(),
        command_mode=FakeCommandMode(),
        card_sender=None,
    )


def _patch_agents(monkeypatch, agent):
    from tests.unit.test_pipeline import patch_agents

    patch_agents(monkeypatch, agent)


@pytest.mark.asyncio
async def test_chat_response_sources_and_compat(monkeypatch) -> None:
    """AC3：deliver 路径 PipelineResult 带 sources；text 不含尾段污染（AC11）。"""
    from tests.unit.test_pipeline import make_event

    agent = _SlotAgent("来源文档数: 1\n\nctx" + _sources_json_tail([_anchor_item()]))
    memory = _MemoryStub()
    p = _make_cited_pipeline(memory)
    _patch_agents(monkeypatch, agent)
    event = make_event(text="帮我检索关于报销流程的文档，并给出引用出处", session_id="s-cited")
    result = await p.run(event, channel="web", target="s-cited")
    assert result.status == "ok"
    assert len(result.sources) == 1
    assert result.sources[0]["doc_id"] == "d1"
    assert result.sources[0]["chunk_id"] == "d1:chunk:0"
    assert result.sources[0]["verified"] is True
    # AC11：text 与 sources 正交，尾段不进 text
    assert "[SOURCES_JSON]" not in result.text
    # history assistant 条目带 sources（Q3 裁决 A）
    assert memory.added and memory.added[0][3] and memory.added[0][3][0]["doc_id"] == "d1"


@pytest.mark.asyncio
async def test_chat_non_knowledge_has_empty_sources(monkeypatch) -> None:
    """AC4 后半：非知识型提问 sources==[]，正常回答。"""
    from tests.unit.test_pipeline import make_event

    agent = _SlotAgent("现在时间: 2026-12-13T10:00:00+08:00", tool="current_time")
    p = _make_cited_pipeline()
    _patch_agents(monkeypatch, agent)
    event = make_event(text="现在几点", session_id="s-time")
    result = await p.run(event, channel="web", target="s-time")
    assert result.status == "ok"
    assert result.sources == ()


@pytest.mark.asyncio
async def test_no_anchor_is_not_disguised(monkeypatch) -> None:
    """AC4：knowledge_search 跑了但无尾段（检索无锚点）→ status=unverified 拒答。"""
    from tests.unit.test_pipeline import make_event

    agent = _SlotAgent("来源文档数: 0\n\n（无结果）")  # 无 [SOURCES_JSON] 尾段
    memory = _MemoryStub()
    p = _make_cited_pipeline(memory)
    _patch_agents(monkeypatch, agent)
    event = make_event(text="帮我检索关于报销流程的文档，并给出引用出处", session_id="s-anchor")
    result = await p.run(event, channel="web", target="s-anchor")
    assert result.status == "unverified"
    assert UNVERIFIED_ANSWER_TEXT in result.text
    assert "来源文档数" not in result.text
    assert result.sources == ()
    # 拒答同样入历史（sources 为空），不冒充有出处
    assert memory.added and memory.added[0][2] == UNVERIFIED_ANSWER_TEXT


@pytest.mark.asyncio
async def test_unverified_does_not_bypass_guard_review(monkeypatch) -> None:
    """AC4/§3.2：REVIEW 优先，unverified 收口不得绕过 guard。"""
    from tests.unit.test_pipeline import make_event

    from app.guard.rbac import GuardianAction, GuardVerdict

    agent = _SlotAgent("来源文档数: 0\n\n（无结果）")
    p = _make_cited_pipeline()
    _patch_agents(monkeypatch, agent)
    # 输出守卫判 REVIEW → 应保持 pending_review，而不是 unverified
    calls: dict = {}

    def fake_evaluate_output(text, *, intent="assistant", role=None, hitl_enabled=True):
        calls["called"] = True
        return GuardVerdict(action=GuardianAction.REVIEW, reason="needs review"), ()

    monkeypatch.setattr(p.guard_service, "evaluate_output", fake_evaluate_output)
    event = make_event(text="帮我检索关于报销流程的文档，并给出引用出处", session_id="s-review")
    result = await p.run(event, channel="web", target="s-review")
    assert calls.get("called") is True
    assert result.status == "pending_review"
    assert result.status != "unverified"


# —— AC5：前端（JS 源断言，与 test_dashboard_static_js.py 同姿势）——


def _chat_js_source() -> str:
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "app" / "static" / "chat.js"
    return path.read_text(encoding="utf-8")


def test_chat_js_sources_panel_and_unverified_warning() -> None:
    js = _chat_js_source()
    # 可点回知识库详情页（href 拼接 + encodeURIComponent）
    assert 'href="/dashboard/knowledge/' + "' + encodeURIComponent(String(s.doc_id))" in js
    # 动态文本经 esc()
    assert "esc(s.title || '(无标题)')" in js
    # verified 状态 pill 与无锚点警示
    assert 'data-tone="' in js
    assert 'role="alert"' in js
    assert "chat-sources-unverified" in js
    assert "未找到可核对的出处，本次回答未经验证" in js
    # sources=[] 不渲染面板（sourcesHtml 空列表短路）
    assert "if (!items.length) return '';" in js
    # 实时响应与历史重建都传 sources
    assert "result.data.sources || []" in js
    assert "item.sources || []" in js


def test_chat_css_has_sources_styles() -> None:
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "app" / "static" / "dashboard.css"
    css = path.read_text(encoding="utf-8")
    assert ".chat-sources" in css
    assert ".chat-source-item" in css
    assert ".chat-sources-unverified" in css
    # 复用既有 token，不自造颜色
    assert "var(--color-warn)" in css
    assert "var(--color-success)" in css
    assert "var(--color-accent-strong)" in css
