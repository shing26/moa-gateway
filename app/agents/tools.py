from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

logger = logging.getLogger("moa.agents.tools")


@dataclass(frozen=True)
class AgentTool:
    name: str
    description: str
    parameters: dict
    handler: Callable[..., Awaitable[str]]


class ToolRegistry:
    def __init__(
        self,
        workspace_factory: Callable[[Path], "ToolRegistry"] | None = None,
        *,
        aliases: dict[str, str] | None = None,
    ) -> None:
        self._tools: dict[str, AgentTool] = {}
        #: 模型叫错名字时的兼容别名（别名 → 规范名）。只用于**解析**，不对外宣告：
        #: 多宣告一个名字就多一份 schema 预算，也等于承认两个名字都正式存在。
        self._aliases = dict(aliases or {})
        self._workspace_factory = workspace_factory

    def register(self, tool: AgentTool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> AgentTool | None:
        tool = self._tools.get(name)
        if tool is not None:
            return tool
        canonical = self._aliases.get(name)
        return self._tools.get(canonical) if canonical else None

    def list_schemas(self) -> list[dict]:
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            for tool in self._tools.values()
        ]

    def for_workspace(self, workspace: Path | str) -> "ToolRegistry":
        """复制同一工具定义，但把所有文件操作重新绑定到另一个工作区。

        并发 worker 不能共享闭包里的工作区根目录；该入口由 ``build_toolset``
        注入，普通注册表（例如 planner 的空工具表）调用时明确报错。
        """
        if self._workspace_factory is None:
            raise TypeError("该 ToolRegistry 不支持绑定到其他工作区")
        return self._workspace_factory(Path(workspace))


async def _knowledge_search_handler(query: str) -> str:
    # M4：经中立 port 取检索器，不再反向依赖组合根 app.deps
    from app.knowledge_access import get_retriever

    result = await get_retriever().retrieve_knowledge(query)
    context = result.context[:2000]
    logger.debug("knowledge_search: query=%s docs=%d", query[:50], result.doc_count)
    human = f"\u6765\u6e90\u6587\u6863\u6570: {result.doc_count}\n\n{context}"
    # \u53ea\u5728\u6709\u68c0\u7d22\u951a\u70b9\u65f6\u8ffd\u52a0\u673a\u8bfb\u5c3e\u6bb5\uff1a\u6ca1\u6709 sources \u65f6\u4fdd\u6301\u65e7\u8f93\u51fa\u9010\u5b57\u4e0d\u53d8
    # \uff08\u65e2\u6709 endswith(context[:2000]) \u65ad\u8a00\u9489\u4f4f\u8be5\u5f62\u6001\uff09\u3002sources \u7531 retriever
    # \u4ea7\u751f\u4e00\u6b21\uff0c\u8fd9\u91cc\u53ea\u5e8f\u5217\u5316\u3001\u4e0d\u91cd\u65b0\u68c0\u7d22\u3001\u4e0d\u63a8\u65ad\uff08\u5951\u7ea6 \u00a73.2\uff09\u3002
    sources = getattr(result, "sources", ()) or ()
    if not sources:
        return human
    payload = [s.as_dict() if hasattr(s, "as_dict") else dict(s) for s in sources]
    return f"{human}\n[SOURCES_JSON]{json.dumps(payload, ensure_ascii=False)}[/SOURCES_JSON]"


async def _current_time_handler() -> str:
    return datetime.now().astimezone().isoformat()


tool_registry = ToolRegistry()
tool_registry.register(
    AgentTool(
        name="knowledge_search",
        description="\u68c0\u7d22\u77e5\u8bc6\u5e93\u4e2d\u4e0e\u67e5\u8be2\u76f8\u5173\u7684\u6587\u6863\u7247\u6bb5",
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "\u8981\u68c0\u7d22\u77e5\u8bc6\u5e93\u7684\u67e5\u8be2\u8bed\u53e5",
                },
            },
            "required": ["query"],
        },
        handler=_knowledge_search_handler,
    )
)
tool_registry.register(
    AgentTool(
        name="current_time",
        description="\u83b7\u53d6\u5f53\u524d\u672c\u5730\u65f6\u95f4\uff08ISO 8601 \u683c\u5f0f\uff09",
        parameters={"type": "object", "properties": {}},
        handler=_current_time_handler,
    )
)

__all__ = ["AgentTool", "ToolRegistry", "tool_registry"]
