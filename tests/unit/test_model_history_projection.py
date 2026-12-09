"""AC1：``ConversationMemory.get_model_history`` 的模型视图语义。

用真实 ``ConversationMemory``（无 Redis，走进程内存）断言投影形状，而不是只看
调用记录：送进 LLM 的就是这份输出。
"""

from __future__ import annotations

from app.memory import ConversationMemory


def test_model_history_projects_only_role_and_content() -> None:
    """正常历史投影是恒等：只留 role/content，且与 get_history 逐条相等。"""
    memory = ConversationMemory()
    memory.add("s-normal", "第一问", "第一答")
    memory.add("s-normal", "第二问", "第二答")

    model = memory.get_model_history("s-normal")
    assert model == [
        {"role": "user", "content": "第一问"},
        {"role": "assistant", "content": "第一答"},
        {"role": "user", "content": "第二问"},
        {"role": "assistant", "content": "第二答"},
    ]
    assert model == memory.get_history("s-normal")


def test_model_history_drops_pending_draft_but_keeps_user_turn() -> None:
    """待审批草稿整条剔除、额外键不出现，但这轮 user 输入必须保留。

    展示视图（get_history）反过来仍原样保留标记——历史接口与前端重建审批卡
    依赖它，不能被模型视图的收口顺手改掉。
    """
    memory = ConversationMemory()
    memory.add("s-pending", "早先的问题", "早先的回答")
    memory.add_pending("s-pending", "这轮要审批的问题", "未通过审批的草稿", "trace-1")

    model = memory.get_model_history("s-pending")
    assert model == [
        {"role": "user", "content": "早先的问题"},
        {"role": "assistant", "content": "早先的回答"},
        {"role": "user", "content": "这轮要审批的问题"},
    ]
    assert all(set(entry) == {"role", "content"} for entry in model)
    assert not any(entry["content"] == "未通过审批的草稿" for entry in model)

    raw = memory.get_history("s-pending")
    pending = [entry for entry in raw if entry.get("pending_review") is True]
    assert len(pending) == 1
    assert pending[0]["trace_id"] == "trace-1"
    assert pending[0]["content"] == "未通过审批的草稿"


def test_model_history_limit_matches_get_history_window() -> None:
    """limit 语义与 get_history 一致：窗口相同，只是投影后去掉待审批条目。"""
    memory = ConversationMemory()
    for index in range(5):
        memory.add("s-limit", f"q{index}", f"a{index}")

    model = memory.get_model_history("s-limit", limit=2)
    assert model == [
        {"role": "user", "content": "q3"},
        {"role": "assistant", "content": "a3"},
        {"role": "user", "content": "q4"},
        {"role": "assistant", "content": "a4"},
    ]
    assert model == memory.get_history("s-limit", limit=2)


def test_model_history_shows_final_text_after_resolve() -> None:
    """审批落定后，该轮以最终文本回到模型视图，标记消失。"""
    memory = ConversationMemory()
    memory.add_pending("s-resolve", "要审批的问题", "待审批草稿", "trace-9")

    assert memory.get_model_history("s-resolve") == [
        {"role": "user", "content": "要审批的问题"},
    ]

    assert memory.resolve_pending("s-resolve", "trace-9", "审批后的最终文本") is True

    assert memory.get_model_history("s-resolve") == [
        {"role": "user", "content": "要审批的问题"},
        {"role": "assistant", "content": "审批后的最终文本"},
    ]
    assert memory.get_history("s-resolve") == [
        {"role": "user", "content": "要审批的问题"},
        {"role": "assistant", "content": "审批后的最终文本"},
    ]
