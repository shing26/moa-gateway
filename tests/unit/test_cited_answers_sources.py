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
    _strip_sources_tail,
    PipelineResult,
)
from app.vectordb import VectorDBClient, VectorDocument
from app.vectordb.retriever import ContextRetriever, RetrievalResult, RetrievalSource
from tests.unit.test_pipeline import make_event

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
async def test_retriever_sources_without_doc_id_is_filtered() -> None:
    """§3.1：doc_id/chunk_id 缺失的候选不进 sources（该条不进，缺字段不编造）。

    全部候选缺失 → sources 为空 → 工具不追加尾段 → pipeline 判定无锚点走
    unverified 降级（见 test_no_anchor_pipeline_level_with_metadata_present）。
    """
    client = VectorDBClient()
    await client.upsert(
        VectorDocument(
            id="anon:chunk:0", content="匿名片段",
            metadata={"source": "knowledge"},  # 有知识来源标记但缺 doc_id/title
        )
    )
    retriever = ContextRetriever(client)
    result = await retriever.retrieve_knowledge("匿名片段")
    assert result.doc_count == 1  # 检索命中（chunks 不受影响）
    assert result.chunks == ["匿名片段"]
    # 无锚点候选被过滤：sources 为空，不产出 doc_id="" 的假条目
    assert result.sources == ()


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


def _patch_real_task_agent(monkeypatch):
    """用真实 TaskAgent + MockTaskLLM 替换 agent 选择（含 canary stub）。"""
    import app.pipeline as pipeline_module

    from app.agent_core.mock_llm import MockTaskLLM
    from app.agent_core.task_agent import TaskAgent

    monkeypatch.setattr(
        pipeline_module, "select_canary_version",
        lambda *a, **k: (SimpleNamespace(system_prompt="sys"), "stable"),
    )
    monkeypatch.setattr(
        pipeline_module, "get_agent",
        lambda name: TaskAgent(llm=MockTaskLLM(), max_steps=2),
    )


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


# —— AC4 补充：pipeline 级无锚点（检索命中但候选无 doc_id，真实链路注入）——


@pytest.mark.asyncio
async def test_no_anchor_pipeline_level_with_metadata_present(monkeypatch) -> None:
    """§3.1/AC4：检索命中但全部候选无 doc_id → sources 被过滤 → unverified 降级。

    用真实 TaskAgent + 真实 MockTaskLLM + 真实 retriever（内存库注入无 doc_id
    的候选），覆盖 Verifier 探针指出的静默正常回答路径。
    """
    from app.vectordb.retriever import ContextRetriever

    client = VectorDBClient()
    await client.upsert(
        VectorDocument(
            id="anon:chunk:0", content="报销流程：提交发票",
            metadata={"source": "knowledge"},  # 缺 doc_id/title
        )
    )
    retriever = ContextRetriever(client)
    monkeypatch.setattr("app.knowledge_access.get_retriever", lambda: retriever)

    memory = _MemoryStub()
    p = _make_cited_pipeline(memory)
    _patch_real_task_agent(monkeypatch)
    event = make_event(text="帮我检索关于报销流程的文档，并给出引用出处", session_id="s-anon")
    result = await p.run(event, channel="web", target="s-anon")
    assert result.status == "unverified"
    assert UNVERIFIED_ANSWER_TEXT in result.text
    assert "来源文档数" not in result.text
    assert result.sources == ()
    # 拒答入历史（无 sources 冒充）
    assert memory.added and memory.added[0][2] == UNVERIFIED_ANSWER_TEXT


# —— AC11：契约点名 test_text_readable_with_sources（真实 TaskAgent + MockTaskLLM）——


@pytest.mark.asyncio
async def test_text_readable_with_sources(monkeypatch) -> None:
    """AC11：真实 mock 链路（observation 会被回显进 final answer）下，交付的
    text 不含 [SOURCES_JSON] 尾段；同一 fixture 有无 sources 时 text 逐字相同。
    """
    from unittest.mock import AsyncMock

    from app.agent_core.mock_llm import MockTaskLLM
    from app.agent_core.task_agent import TaskAgent

    from app.vectordb.retriever import RetrievalResult, RetrievalSource, ContextRetriever as _CR  # noqa: F401

    anchor = RetrievalSource(
        doc_id="d1", title="报销流程", chunk_id="d1:chunk:0",
        created_at="2026-12-01T00:00:00Z", content_digest=None,
        unverified_reason="no_digest", retrieved_at="2026-12-13T00:00:00Z",
        verified=True,
    )
    with_sources = RetrievalResult(
        chunks=["报销流程第一步：提交发票"], context="报销流程第一步：提交发票",
        doc_count=1, sources=(anchor,),
    )
    without_sources = RetrievalResult(
        chunks=["报销流程第一步：提交发票"], context="报销流程第一步：提交发票",
        doc_count=1, sources=(),
    )
    retriever = SimpleNamespace(
        retrieve_knowledge=AsyncMock(side_effect=[with_sources, without_sources])
    )
    monkeypatch.setattr("app.knowledge_access.get_retriever", lambda: retriever)

    memory = _MemoryStub()
    p = _make_cited_pipeline(memory)

    # 抓取 agent 原始汇总（含回显的尾段），用于逐字对比
    captured: dict = {}

    async def run_once(session_id: str):
        event = make_event(
            text="帮我检索关于报销流程的文档，并给出引用出处", session_id=session_id,
        )
        result = await p.run(event, channel="web", target=session_id)
        return result

    # 拦在 get_agent 层记录 raw_output；pipeline 对 raw_output 剥尾段后交付
    from app.agent_core.mock_llm import MockTaskLLM

    class _CapturingAgent:
        def __init__(self) -> None:
            self._inner = TaskAgent(llm=MockTaskLLM(), max_steps=2)

        async def execute(self, envelope):
            raw = await self._inner.execute(envelope)
            captured["raw"] = raw
            return raw

    import app.pipeline as pipeline_module

    monkeypatch.setattr(
        pipeline_module, "select_canary_version",
        lambda *a, **k: (SimpleNamespace(system_prompt="sys"), "stable"),
    )
    monkeypatch.setattr(pipeline_module, "get_agent", lambda name: _CapturingAgent())

    cited = await run_once("s-readable-a")

    assert cited.status == "ok"
    assert len(cited.sources) == 1 and cited.sources[0]["doc_id"] == "d1"
    # 机器尾段不泄漏进用户可见 text（Forbidden #2）
    assert "[SOURCES_JSON]" not in cited.text
    assert "[/SOURCES_JSON]" not in cited.text
    # 剥离后 text 与「原始汇总减去尾段」逐字相同（AC11：人读部分逐字保留）
    from app.pipeline import _strip_sources_tail

    assert cited.text == _strip_sources_tail(captured["raw"])
    assert captured["raw"] != cited.text  # 原始汇总确实含尾段，被剥离了
    # 人读文本仍在
    assert "报销流程第一步：提交发票" in cited.text

    # pipeline 层不因 sources 存在而改写 text：同一干净 raw_output，仅 slot 里
    # 的 sources 不同 → 两次交付 text 逐字相同（Verifier 探针级断言的管线版）。
    from tests.unit.test_pipeline import FakeCommandMode, FakeEvaluator, FakeFlagClient, FakeRetriever, FakeRouter

    from app.engine import Engine
    from app.guard.guard_service import GuardService
    from app.outbound.adapter import ResponseAdapter
    from app.pipeline import MoAPipeline

    clean_raw = "任务完成报告：已检索知识库"
    tail_obs = "来源文档数: 1\n\nctx\n[SOURCES_JSON]" + json.dumps([_anchor_item()]) + "[/SOURCES_JSON]"

    class _CleanAgent:
        def __init__(self, tool: str, obs: str) -> None:
            self._tool = tool
            self._obs = obs

        async def execute(self, envelope):
            envelope.agent_local_slot["task_results"] = [
                [{"index": 0, "action": "call_tool", "tool": self._tool,
                  "observation": self._obs}]
            ]
            return clean_raw

    text_with: dict = {}
    # 同一 raw_output（clean_raw），仅 slot 形态不同：
    #   with    → knowledge_search 步骤带尾段（sources 从 slot 提取）
    #   without → current_time 步骤（无 knowledge_search → sources 为空、不降级）
    cases = (
        ("with", _CleanAgent("knowledge_search", tail_obs), "帮我检索关于报销流程的文档"),
        ("without", _CleanAgent("current_time", "时间: 2026"), "现在几点"),
    )
    for label, agent2, question in cases:
        p2 = MoAPipeline(
            engine=Engine(),
            router=FakeRouter(intent="task"),
            memory=_MemoryStub(),
            adapter=ResponseAdapter(),
            evaluator=FakeEvaluator(),
            retriever=FakeRetriever(),
            prompt_registry=object(),
            flag_client=FakeFlagClient(),
            guard_service=GuardService(),
            command_mode=FakeCommandMode(),
            card_sender=None,
        )
        monkeypatch.setattr(
            pipeline_module, "select_canary_version",
            lambda *a, **k: (SimpleNamespace(system_prompt="sys"), "stable"),
        )
        monkeypatch.setattr(pipeline_module, "get_agent", lambda name, a=agent2: a)
        event = make_event(text=question, session_id=f"s-compat-{label}")
        r = await p2.run(event, channel="web", target="s-compat")
        text_with[label] = r.text

    # 两次交付 text 逐字相同且等于 raw_output（pipeline 不因 sources 改写 text）
    assert text_with["with"] == clean_raw
    assert text_with["without"] == clean_raw


@pytest.mark.asyncio
async def test_synonym_query_empty_result_downgrades(monkeypatch) -> None:
    """§3.1/修复 3：同义问法（查一下/查询/找找）触发 knowledge_search 但空结果
    时同样走 unverified 降级（mock 规则完整词集对齐）。"""
    retriever = ContextRetriever(VectorDBClient())  # 空库：检索结果为空
    monkeypatch.setattr("app.knowledge_access.get_retriever", lambda: retriever)

    for question in ("帮我查一下报销流程", "查询报销流程文档", "找找报销流程的文档"):
        p = _make_cited_pipeline(_MemoryStub())
        _patch_real_task_agent(monkeypatch)
        event = make_event(text=question, session_id=f"s-syn-{abs(hash(question)) % 1000}")
        result = await p.run(event, channel="web", target="s-syn")
        assert result.status == "unverified", question
        assert UNVERIFIED_ANSWER_TEXT in result.text


# —— AC11 补充：多尾段（一次任务多个 knowledge_search 步骤）——


def test_strip_sources_tail_removes_all_blocks() -> None:
    """§3.3/Forbidden #2：多个尾段必须全部剥掉，且保留块间的人读文本。"""
    raw = (
        "步骤 1\n\n第一段\n[SOURCES_JSON][{\"doc_id\": \"d1\"}][/SOURCES_JSON]\n\n"
        "步骤 2\n\n第二段\n[SOURCES_JSON][{\"doc_id\": \"d2\"}][/SOURCES_JSON]"
    )
    assert _strip_sources_tail(raw) == "步骤 1\n\n第一段\n\n步骤 2\n\n第二段"


def test_strip_sources_tail_leaves_unpaired_marker() -> None:
    """用户文本里孤立的 [SOURCES_JSON] 不构成尾段，不得误删。"""
    raw = "用户提到 [SOURCES_JSON] 但没有闭合标记"
    assert _strip_sources_tail(raw) == raw


@pytest.mark.asyncio
async def test_text_readable_with_multiple_sources_tails(monkeypatch) -> None:
    """AC11：真实 TaskAgent + MockTaskLLM 一次跑两个 knowledge_search 步骤，
    汇总会把两个带尾段的 observation 都回显；交付 text 不得残留任何机读块。"""
    from unittest.mock import AsyncMock

    anchor = RetrievalSource(
        doc_id="d1", title="报销流程", chunk_id="d1:chunk:0",
        created_at="2026-12-01T00:00:00Z", content_digest=None,
        unverified_reason="no_digest", retrieved_at="2026-12-13T00:00:00Z",
        verified=True,
    )
    retrieved = RetrievalResult(
        chunks=["报销流程第一步：提交发票"], context="报销流程第一步：提交发票",
        doc_count=1, sources=(anchor,),
    )
    retriever = SimpleNamespace(
        retrieve_knowledge=AsyncMock(side_effect=[retrieved, retrieved])
    )
    monkeypatch.setattr("app.knowledge_access.get_retriever", lambda: retriever)

    p = _make_cited_pipeline(_MemoryStub())
    _patch_real_task_agent(monkeypatch)
    event = make_event(
        text="搜索报销流程，然后检索发票要求", session_id="s-multi-tail",
    )
    result = await p.run(event, channel="web", target="s-multi-tail")

    assert result.status == "ok"
    assert "[SOURCES_JSON]" not in result.text
    assert "[/SOURCES_JSON]" not in result.text
    # 两段人读上下文都在
    assert result.text.count("报销流程第一步：提交发票") == 2
