# B14-WD 契约：有出处的回答——检索元数据贯穿到助手气泡

> **状态：已冻结 v1.0（2026-12-13）。** §10 Q1–Q3 由 Cc 裁决（取推荐 A），Q4 由 owner 2026-12-13 裁决为「改示例措辞」；Cc 复核 + item 200 冻结声明；Implementer 按本契约实现，未经 Cc/owner 重新冻结不得改口径、路径或 AC。冻结后任何变更必须追加 §11 修订行。
> **基线（实测，2026-12-13 rebase 后）：** 冻结代码基线 = `origin/main` `85deaa96ed6b4db3306c770068a7635654079a95`。worktree `D:/orca/workspaces/moa-gateway/b14-wd` 分支 `shing26/b14-wd` 已执行 `git rebase origin/main`，本契约是该基线之上的**唯一提交**，**无冲突、无强推**，`git status --short` 为空。起草阶段 HEAD 为 `571f4a0`（落后 `85deaa9` 13 提交）；rebase 后所有 `path:line` 与计数均在该基线之上逐项重测（测量时分支 HEAD 为契约单提交 `deadc924...`，其后仅 amend 提交信息、代码树不变；最终 commit SHA 见 worker_done 报告，不写入本文件以避免自指）。本文档援引的行号**全部未变**；`app/rendering/dashboard_html.py`、`app/static/dashboard.css`、`tests/unit/test_dashboard_product_surface.py` 虽在 571f4a0..85deaa9 间有 W-P1 变更，但改动位置（导航名、新增审批测试、CSS 尾部）**不触及本文任何引用行**，内容无实质变化（§8.1 记录逐项复核）。`plans/w-p1-approval-center.md` 与 `docs/adr/adr-045-approval-operations-center.md` 现已存在于基线，仅作格式/边界参考，不在本契约 Allowed paths。
> **判定：** 必走验收链路（改内部 API 响应形状 + 前端展示 + 检索元数据链路，按高一档处理）。
> **冻结权：** Cc/owner 已冻结 §10 Q1–Q3（取 A）、Q4（owner 裁决改示例措辞）与 §3–§7 技术口径；Implementer 不得改本契约。
> **证据边界：** 本文所有「有/没有」均给出 `path:line` 或实测命令；查不到的写「未核实」。不含密钥、口令、token 或 `.env` 内容。本文的「已复核 / 已修正 / 已不存在」针对任务书 5 条审计线索，全部在当前 HEAD 逐条核对。

---

## 1. 一句话

把「有出处的回答」从**一句承诺**变成**一条可点回原文的元数据链路**：retriever 保留 chunk 的 doc_id / title / chunk 身份，工具与聊天响应把结构化 `sources` 一路带到前端，助手气泡下方渲染可点回 `/dashboard/knowledge/{doc_id}` 的来源面板；**无锚点就不装作有出处**——要么拒答，要么显式标注「未验证」，不再用「依据 N 条」冒充引用。

### 1.1 为什么是现在（证据 `path:line`）

- 对话页空状态**承诺**「给出引用出处」：`app/rendering/dashboard_html.py:669`、`app/static/chat.js:302`，并有测试钉住这句承诺 `tests/unit/test_dashboard_product_surface.py:170,176`；`plans/b6-moa-example.md:16-20` 记录了这句承诺是刻意对齐 Web Agent 能力而写入的。
- 但工具层返回的是**去元数据的纯文本拼接**：`app/agents/tools.py:67-74` 只把 `result.doc_count` 和 `result.context[:2000]` 拼成字符串；retriever 在 `app/vectordb/retriever.py:86-99` 丢弃 `doc.id` 与 `doc.metadata`（其中已有 `doc_id`/`title`/`chunk`，见 `app/knowledge.py:72-79`），`RetrievalResult` 只有 `chunks/context/doc_count` 三个字段（`app/vectordb/retriever.py:27-32`）。
- 前端按执行计划把纯文本切分展示（`app/static/chat.js:54-70` `renderAssistantHtml`），**没有来源面板**；聊天 JSON 响应只回 `session_id/trace_id/text/status/intent`（`app/routes/chat.py:96-102`），`PipelineResult`（`app/pipeline.py:35-59`）也没有 sources 字段。
- 知识库详情页已存在：`GET /dashboard/knowledge/{doc_id}`（`app/routes/dashboard.py:446-454`）、服务端渲染 `knowledge_detail()`（`app/rendering/dashboard_html.py:640-648`）、数据端点 `GET /dashboard/api/knowledge/{doc_id}`（`app/routes/dashboard.py:184-186`）、前端渲染 `app/static/dashboard.js:355-361`。**不新增数据源**。

### 1.2 审计线索逐条复核结论（任务书 5 条；全部按当前 HEAD 实测）

| # | 审计快照断言 | 当前 HEAD 复核结论 | 实测证据 |
| --- | --- | --- | --- |
| 1 | `dashboard_html.py:669` 与 `chat.js:302` 用「给出引用出处」作示例/承诺 | **已复核**（行号与内容完全一致） | `app/rendering/dashboard_html.py:669`、`app/static/chat.js:302` 均为「从知识库里找出关于报销流程的文档，并给出引用出处」；测试 `tests/unit/test_dashboard_product_surface.py:170,176` 钉住该句 |
| 2 | `agents/tools.py:67-74` 只返回文档数与去元数据的拼接片段 | **已复核** | `:72` `context = result.context[:2000]`；`:73` 只 log `doc_count`；`:74` 返回 `来源文档数: N\n\n{context}`，无 doc_id/title/version |
| 3 | `retriever.py:86-99` 丢弃 `doc_id`/`title`/chunk 身份 | **已复核** | `:97` `chunks = [doc.content for doc in docs]`；`:99` 返回 `RetrievalResult(chunks, context, doc_count)`；`RetrievalResult` 定义 `:27-32` 无元数据字段。可保留的元数据实际存在于 `app/knowledge.py:72-79` 的 chunk metadata：`source`/`doc_id`/`title`/`chunk` |
| 4 | 前端按执行计划把纯文本切分，没有来源面板 | **已复核** | `app/static/chat.js:54-70` 按 `\n**执行计划**`、`\n### 步骤` 切分；`:72-79` `bubbleHtml`、`:119-129` `replaceMessage` 均无 sources 参数；全文件无「来源面板/sources」渲染 |
| 5 | 知识库页面 `/dashboard/knowledge/{doc_id}` 已存在，不需要新数据源 | **已复核** | `app/routes/dashboard.py:446-454`、`app/rendering/dashboard_html.py:640-648`、`app/routes/dashboard.py:184-186`、`app/static/dashboard.js:355-361` |

> 补充发现（非审计线索，但影响契约口径）：chunk metadata **没有 digest/version 字段**（`app/knowledge.py:72-93` 只有 `doc_id`/`title`/`chunk`/`created_at`/`chunk_count`/`source`；`grep -n 'digest\|version\|sha256' app/knowledge.py app/vectordb/__init__.py app/vectordb/pgvector_client.py` 无命中）。§10 Q1 已裁决取 A：最低引用锚点 = `doc_id` + `chunk_id`（`doc.id`）+ `created_at`；`content_digest=null`、`unverified_reason="no_digest"` 只作辅助标记，不因缺 digest 拒答，不改 `app/knowledge.py` 与向量 schema。

---

## 2. 范围：一条端到端纵切

### 2.1 做什么

一条「知识检索 → 结构化 sources → 聊天响应 → 气泡来源面板 → 点回知识库详情」的纵切，外加一条失败路径：**检索无锚点（没有可用的 doc_id/title/身份）时，回答必须拒答或标注「未验证」，不得显示「依据 N 条」**。

1. **retriever 保元数据**：`RetrievalResult` 增加不可变 `sources`（与 `chunks` 同序），每条含 `doc_id/title/chunk/retrieved_at/verified`；`retrieve_knowledge()` 从 `doc.id`/`doc.metadata` 提取，不丢失现有 `chunks/context/doc_count`。
2. **tools 输出结构化 sources**：`knowledge_search` 的工具输出在人类可读文本之后附一段**机器可解析的 sources 块**（或等价的结构化通道），使下游无需重新检索即可拿到锚点；`来源文档数: N` 不再是唯一出处信息。
3. **聊天响应/流带 sources**：`PipelineResult` / `/dashboard/api/chat` JSON 响应与 history 条目的 assistant 消息追加 `sources` 字段（向后兼容：老消费方忽略新字段）。**不引入新 SSE 流**——当前仓库无 `text/event-stream`/`EventSource`/`StreamingResponse`（`grep -rn 'event-stream\|EventSource\|StreamingResponse' app/` 无命中）；所谓「流」是现有 JSON 请求/响应，兼容对象见 §3.3。
4. **前端来源面板**：助手气泡下方渲染「来源」区，每条可点回 `/dashboard/knowledge/{doc_id}`（用现有 `encodeURIComponent(doc.id)` 姿势，`app/static/dashboard.js:317`），无锚点时显示「未验证」警示而非引用列表。
5. **测试**：离线、确定性 fixture 断言 sources 字段与顺序、失败路径（无锚点）、协议兼容（既有字段不变）。

### 2.2 明确「不做什么」

- 不改审批中心端点与 ADR-045 边界：`/dashboard/api/product/*`、写端点 `POST /dashboard/api/product/runs/{id}/abandon`、`X-HITL-Approver-Token` 闸、`WalDeliveryAudit` 一律不动；`docs/adr/adr-045-*` 已存在于基线但不在 Allowed paths。
- **ENGINE=langgraph 不在本期范围**：`POST /dashboard/api/chat` 默认走 fsm；`ENGINE=langgraph` 时 `app/deps.py:178-198`（`_select_orchestrator`）返回 `EngineDispatcher`（`app/orchestration/dispatch.py`），LangGraph 路径由 `app/orchestration/graph.py` 实现，该文件**不在 Allowed paths**，本期不改、不为它改 `pipeline.py` 的 dispatcher 归一化层之外的任何代码。结构化 `sources` **只对默认 fsm/demo 路径保证**；`langgraph` 模式下**不得伪造 sources**——宁可 `sources=[]`/缺省，也不编造锚点。若在 `app/pipeline.py` 的 dispatcher 归一化层能统一附加 sources，可作为**实现选项**写入实现记录，但**不作为 AC**（不要求该模式产出 sources）。
- 不新增数据源：不建新表、不接新检索后端、不改 embedding/向量库；知识库详情页与 API 已存在，直接复用。
- 不新增生产依赖、前端框架、CDN、图表库；`pyproject.toml`/`uv.lock` 零改动。
- dashboard 仍是**单 Basic 账号**，不引入 RBAC/多租户/身份模型；来源面板只展示已存在于向量库 metadata 的字段，不新增权限判定。
- 不做「模型生成的引用编号」与正文逐句对齐（那是另一个量级的 NLI/校对任务）；本期「有出处」定义为**消息级**来源可追溯 + 无锚点不冒充。
- 不改 `app/agents/tools.py` 的工具注册名（`knowledge_search`/`current_time`）与 schema（ADR-018 边界），只改 handler 的输出与 `RetrievalResult`。
- 不碰 `.env`、不起长驻服务、不 push、不开 PR、不 rebase。

---

## 3. 对抗复核已解决的设计点

> 以下四组是「对抗复核发现，必须写进契约」的要点；每组给出冻结口径，Implementer 不得自行改。

### 3.1 最低引用契约（每条 source 必填字段）

结构化 `sources` 是**有序数组**，顺序 = retriever 返回顺序（即检索排名，不重排）。每条 source 至少含以下字段，缺任一即视为「无锚点」：

| 字段 | 类型 | 来源 | 缺失时 |
| --- | --- | --- | --- |
| `doc_id` | str，非空 | chunk metadata `doc_id`（`app/knowledge.py:76`） | 该条不进 sources；若全部无 doc_id → 无锚点 |
| `title` | str，非空 | chunk metadata `title`（`app/knowledge.py:76`） | 用 `(无标题)` 占位并标 `verified=false`；doc_id 仍可点 |
| `chunk_id` | str，非空 | `doc.id`（形如 `{doc_id}:chunk:{i}`，`app/knowledge.py:74`）或 metadata `chunk` 索引 | 视为无锚点 |
| `content_digest` | str，可空 | **当前无此字段**（§1.2 补充发现）；如无，写 `null` 并标 `unverified_reason="no_digest"` | 不得编造；不因缺 digest 就拒答（doc_id + chunk_id 已是稳定锚点） |
| `created_at` / `version` | str，可空 | manifest `created_at`（`app/knowledge.py:88`）作为版本代理；无则用 `null` | 不得伪装成版本 |
| `retrieved_at` | str，RFC3339 UTC，**非空** | 检索时刻，由 retriever 生成（确定性测试注入固定时钟） | 必须存在 |
| `verified` | bool | `doc_id` + `chunk_id` + `title` 三者皆可得 → `true`；否则 `false` | 无锚点时整批回答降级 |

**「无锚点」语义（已冻结，§10 Q2 裁决 A）**：检索结果为空，或所有候选都拿不到 `doc_id`/`chunk_id` 时——
- 若该回答**依赖知识库**（mock LLM 的「搜索/检索/知识库」规则命中，`app/agent_core/mock_llm.py:9-16`）：返回 `status="unverified"`（**唯一值，不再写 blocked 二选一**），`text` 含「未找到可核对的出处，无法给出有依据的回答」，**不得**输出「来源文档数: N」式摘要；前端显示「未验证」警示气泡。
- 若回答**不依赖知识库**（如 `current_time`/计算）：`sources` 为空数组 `[]`，正常回答，**不显示来源面板**（不是错误）。
- 前端**禁止**仅凭 doc_count 显示「依据 N 条」——那正是当前 `app/agents/tools.py:74` 的做法。
- §10 Q1 裁决 A 同步：`content_digest=null` 与 `unverified_reason="no_digest"` 只作辅助标记，缺 digest **不触发**无锚点降级；降级条件仅为 `doc_id`/`chunk_id` 不可得。

### 3.2 贯通链路（retriever → tools → 响应/流 → 前端）

```
VectorDocument(id, metadata{doc_id,title,chunk})   app/vectordb/__init__.py:12-17, app/knowledge.py:72-79
  └─ ContextRetriever.retrieve_knowledge()          app/vectordb/retriever.py:86-99
       └─ RetrievalResult{chunks, context, doc_count, sources}   （新增 sources，与 chunks 同序）
            ├─ pipeline.recall 注入 model context      app/pipeline.py:452,460-462
            │    （souces 不直接进 prompt 文本以外的地方；文本仍可读）
            └─ knowledge_search handler              app/agents/tools.py:67-74
                 └─ 工具输出附结构化 sources 块：人读文本 `来源文档数: N\n\n{context}` 原样保留 +
                    尾段固定为 `\n[SOURCES_JSON]{...}[/SOURCES_JSON]`（§10 Q2 裁决 A）
                      └─ ReAct observation → LLM final answer   app/agent_core/react.py:94-135
                           └─ PipelineResult.sources（新增）      app/pipeline.py:35-59
                                └─ /dashboard/api/chat JSON       app/routes/chat.py:96-102
                                     └─ chat.js 来源面板          app/static/chat.js
```

- `sources` 在 **retriever 产生一次**，后续各层只透传/序列化，不重新检索、不二次推断。
- `retrieve()`（会话上下文路径，`app/vectordb/retriever.py:59-84`）本期**不改语义**：它带 session/user 过滤，返回的是会话上下文而非知识出处；只在 `retrieve_knowledge()` 上落 sources，避免把会话片段误标成知识来源。
- `PipelineResult.sources` 的数据通道（实现口径，不改变 AC）：pipeline 在 `execute_with_retry` 后可读 `envelope.agent_local_slot["task_results"]`（`app/pipeline.py:493`、`:563-578` 既有 slot 通道；`app/agent_core/task_agent.py:131-149` 写入每步 `tool`/`observation`），从 `knowledge_search` 步骤的 `[SOURCES_JSON]` 尾段 `json.loads` 得到 sources；**不得为取 sources 二次检索**，`retrieve()` 不落 sources。
- 无锚点收口与 guard 的次序：`status="unverified"` 与拒答文本只在 guard 判定 ALLOW 的交付路径生效；REVIEW/DENY 保持 `pending_review`/`blocked`，**不得为交付 unverified 绕过 guard**。
- 工具输出保留现有 `来源文档数: N\n\n{context}` 的**人读部分原样**（兼容 `tests/unit/test_agent_tools_loop.py:64,68`、`tests/unit/test_tools.py:104-107` 的既有断言）；其后追加**固定格式** `\n[SOURCES_JSON]{...}[/SOURCES_JSON]`（§10 Q2 裁决 A，标之间内容可 `json.loads`），不得删除既有文本导致老断言失败。**仅当 `sources` 非空时追加尾段**；`sources` 为空时不追加（保持 `tests/unit/test_tools.py:120` 的 `endswith("x"*2000)` 逐字成立），pipeline 以「存在 `knowledge_search` 步骤但无尾段」判定无锚点。

### 3.3 兼容性（不破坏现有 SSE/JSON 事件序列与消费方）

- **当前无 SSE 流**：`grep -rn 'text/event-stream\|EventSource\|StreamingResponse' app/` 无命中；聊天是 `POST /dashboard/api/chat` 返回 JSON（`app/routes/chat.py:56-102`）。「流」在本期指该 JSON 响应与 history 的既有事件序列。
- 响应**只增字段不删改**：`/dashboard/api/chat` 成功响应在现有 `session_id/trace_id/text/status/intent` 之外加 `sources`（数组）；错误响应（400/500）形状不变（`app/routes/chat.py:58-63,88-95`）。history 条目（`app/memory.py:365-380`）的 `role/content/pending_review/trace_id` 不变，assistant 条目**带 `sources`**（Q3 裁决 A）。
- `PipelineResult` 新增字段用 `field(default_factory=tuple)` 或等价**默认值**，所有现有位置参数构造（如 `tests/unit/test_web_chat_api.py:45-49`）不破。
- `RetrievalResult` 新增 `sources` 带默认值，现有构造（`tests/unit/test_tools.py:94-98,114`、`tests/unit/test_retriever.py`）不破。
- 文本回答仍可读：`text` 字段保持原样，`sources` 是附加结构；前端先渲染文本再渲染来源面板（不把来源塞进 `text`）。
- history 条目（`app/memory.py:365-380`）的 assistant 消息**带 `sources`**（§10 Q3 裁决 A），刷新后来源面板可重建；`resolve_pending`（`app/memory.py:340-363`）替换文本时**清空 sources**——未审草稿的出处不得冒充已批准输出的出处。既有 `role/content/pending_review/trace_id` 字段不变。
- HITL 分支不动：`status="pending_review"` 的审批卡（`app/static/chat.js:204-219,262-295`）、`X-HITL-Approver-Token`、审计写回（`app/routes/chat.py:117-248`）完全不改。
- **ENGINE=langgraph 不保证 sources**：`app/deps.py:178-198` 在 `ENGINE=langgraph` 时返回 `EngineDispatcher`，LangGraph 路径（`app/orchestration/graph.py`）不在本期范围、不在 Allowed paths；该模式下**不得伪造 sources**（宁可 `sources=[]`/缺省）。fsm/demo 路径是唯一可判定保证范围；实现若能在 dispatcher 归一化层统一附加 sources 可作选项，但不作为 AC。

### 3.4 前端面板

- 来源面板是助手气泡的**追加区块**，类名 `chat-sources`（新样式只加在 `app/static/dashboard.css` 的 chat 块，复用 `app/static/tokens.css` 既有 token，参考 `tests/unit/test_dashboard_static_js.py:186-198` 的反假 token 约束）。
- 每条 source 一个链接 `href="/dashboard/knowledge/" + encodeURIComponent(s.doc_id)`；显示 `title`（转义走既有 `esc()`，`app/static/chat.js:9-13`）、`chunk_id` 短标、`retrieved_at` 时间、`verified` 状态 pill（复用既有 badge/`--color-warn`/`--color-danger` 语义，`app/static/tokens.css:16-19`）。
- `sources=[]` 且回答不涉及知识库 → 不渲染面板；无锚点 → 渲染「未验证」警示（带 `role="alert"` 或 `data-tone="warn"`，参照 `tests/unit/test_dashboard_static_js.py:77-90` 的可访问性约定）。
- 键盘可达、链接有可见焦点；1280 与 390 宽度无横向溢出（复用现有 chat 布局，`app/static/dashboard.css:1200-1320`）。
- 不新增前端依赖、不引入 CDN；`node --check app/static/chat.js` 必须通过。

### 3.5 边界声明

- 审批中心端点、ADR-045（`docs/adr/adr-045-*`）、`POST /dashboard/api/product/runs/{id}/abandon`、`X-HITL-Approver-Token` 闸、审计链：**零改动**。
- 不新增数据源与生产依赖；`pyproject.toml`/`uv.lock` 零改动；dashboard 仍是单 Basic 账号，无身份模型变更。
- `app/orchestration/graph.py`、`app/orchestration/dispatch.py`、`app/deps.py` 零改动；`ENGINE=langgraph` 不在范围（§2.2），该模式下 sources 为空/缺省不算缺陷，也不得为它扩大改动面。
- ADR-044 保护路径：`docs/acceptance/**` 与 `eval/cases/**` 是受保护证据路径（`apps/code_review_pipeline/change/gates.py:28-32`、`tests/unit/test_change_protected_paths.py:92-95`），**新增证据目录必须预先列入 §4.5 Allowed paths**，且不得借本契约之名改动既有受保护证据；CI 真值门禁强制的文档计数见 §4.6。

---

## 4. Allowed paths

> 除下列路径外不得改动。新增文件只在列出的位置；不得顺手重构、不得改无关测试、不得改 gold/阈值/分母。CI 真值门禁涉及的文档计数必须在 §4.6 预先列清。

### 4.1 契约文档

- `plans/b14-wd-cited-answers.md`（本文件；**仅 Cc/owner 维护**，Implementer 不得改）

### 4.2 后端（检索与响应链路）

- `app/vectordb/retriever.py`（`RetrievalResult` 加 `sources` 字段；`retrieve_knowledge()` 从 `doc.id`/`doc.metadata` 提取；`retrieve()` 语义不变）
- `app/agents/tools.py`（`_knowledge_search_handler` 人读文本后追加结构化 sources 尾段；工具名/schema 不变）
- `app/pipeline.py`（`PipelineResult` 加 `sources` 字段；`execute()` 在 452 行检索后把 `retrieval.sources` 传入结果；其余分支不改）
- `app/routes/chat.py`（成功响应 add `sources`；history 条目可 add `sources`；错误响应与 HITL 分支不改）
- `app/memory.py`（**无条件允许**：`add`/`add_pending` 的 assistant 条目带 `sources`，`get_history` 原样返回；`resolve_pending` 替换文本时清空 sources（Q3 裁决 A）；不改裁剪/limit 语义）

### 4.3 渲染与静态资源

- `app/static/chat.js`（来源面板渲染、链接、无锚点警示；不改 HITL 审批卡与既有文本切分逻辑）
- `app/static/dashboard.css`（仅新增 `.chat-sources` 相关样式在 chat 块；复用 tokens，不新增外部资源）
- `app/rendering/dashboard_html.py`（**Q4 裁决：改示例措辞**；仅改 `:669` 的示例句为「帮我检索关于报销流程的文档，并给出引用出处」，其余不动）

### 4.4 测试（新增，离线确定性）

- `tests/unit/test_cited_answers_sources.py`（新增；fixture 覆盖：retriever 提取字段与顺序、tools 尾段可解析、聊天响应 sources、无锚点失败路径、协议兼容默认值）
- `tests/unit/test_tools.py`（**仅扩展**：新增 sources 尾段断言；既有断言 `test_knowledge_search_handler_with_mock_retriever`/`..._truncates_context` 不得弱化）
- `tests/unit/test_retriever.py`（**仅扩展**：新增 sources 字段断言；既有断言不弱化）
- `tests/unit/test_web_chat_api.py`（**仅扩展**：新增响应 `sources` 字段断言；`test_web_session_id_prefixes`/`test_chat_requires_text_and_session` 等既有断言不弱化）
- `tests/unit/test_dashboard_static_js.py`（**仅扩展**：新增来源面板/无锚点警示断言；既有断言不弱化）
- `tests/unit/test_dashboard_product_surface.py`（**Q4 裁决：改示例措辞**；`:170,:176` 两处断言同步为新示例句；其余断言零改动）

### 4.5 证据脚本与证据目录（CI 真值门禁强制，预先列入）

- `scripts/verify_cited_answers.py`（新增；stdlib + pytest fixture，**离线确定性**，不读生产数据、不起服务；退出码 0/1）
- `docs/acceptance/cited-answers-<UTC时间戳>/`（新增证据目录：`report.json`、`report.md`、`summary.txt`；**ADR-044 保护路径**，实现期不得由管线 agent 改既有证据，仅允许新增本目录，且需人审签收后落盘；不得含 token/口令/`.env` 内容或生产语料整份副本）

### 4.6 CI 真值门禁强制的文档计数（冻结前必须核对）

> **以下均为 rebase 后冻结代码基线 `85deaa9`（契约单提交之上）实测；Implementer 实现期不得改变这些计数。**

| 项 | 冻结 HEAD 实测值 | 命令 | 门禁含义 |
| --- | --- | --- | --- |
| `docs/adr/*.md` 数量 | **44**（含 rebase 带入的 `adr-045`） | `ls docs/adr/*.md \| wc -l` | 本契约**不新增 ADR**；Implementer 后仍须为 44；若改为要写 ADR，须追加 §11 并把该 ADR 列入 §4.1 |
| `plans/*.md` 数量 | **67**（含本契约 + rebase 带入的 `w-p1-approval-center.md`） | `ls plans/*.md \| wc -l` | 冻结基线 67，Implementer 后仍须为 67；不得新增其他 plan |
| 受保护证据路径模式 | **3 条**（`docs/acceptance/dogfood-ledger.md`、`eval/cases/**`、`docs/acceptance/**`） | `grep -n 'PROTECTED_PATHS' apps/code_review_pipeline/change/gates.py` 与 `tests/unit/test_change_protected_paths.py:92-95` | 新增 §4.5 证据目录命中 `docs/acceptance/**`；CI 门禁只拦**管线 agent 的改动**，人工落盘证据须签收 |
| 空状态承诺断言数 | **2 处**（`test_dashboard_product_surface.py:170,176`） | `grep -n '给出引用出处' tests/unit/test_dashboard_product_surface.py` | Q4 裁决：四处同步为新示例句「帮我检索关于报销流程的文档，并给出引用出处」，仍为 2 处断言 |
| 既有 tools 人读断言 | **2 处**（`test_agent_tools_loop.py:64,68`；`test_tools.py:104-107`） | `grep -rn '来源文档数\|chunk one' tests/unit/test_agent_tools_loop.py tests/unit/test_tools.py` | 人读尾段必须保留，否则这些断言失败 |

### 4.7 明确不在 Allowed paths（本次不得改）

`app/routes/product_surface.py`、`app/services/product_surface.py`、`app/services/approval_metrics.py`、`app/routes/feishu.py`、`app/routes/webhook.py`、`app/routes/github_delivery.py`、`app/middleware/auth.py`、`app/routes/knowledge.py`、`app/knowledge.py`、`app/vectordb/__init__.py`、`app/vectordb/pgvector_client.py`、`app/vectordb/keywords.py`、`app/vectordb/rerank.py`、`app/agent_core/*`、`app/agents/contract.py`、`app/agents/tool_contract.py`、`app/orchestration/graph.py`、`app/orchestration/dispatch.py`、`app/engine.py`、`app/config.py`、`app/deps.py`、`app/cli.py`、`apps/**`、`eval/**`、`evals/**`、`bench/**`、`docs/adr/**`、`docs/acceptance/**` 中**除 §4.5 新目录外**的一切、`README.md`、`.env.template`、`pyproject.toml`、`uv.lock`、`.github/**`、`design-preview/**`、`data/**`、`logs/**`。

> 特别说明：`app/knowledge.py` 不在 Allowed paths——chunk metadata 已有 `doc_id`/`title`/`chunk`（`app/knowledge.py:72-79`），retriever 只读不写即可；**Q1 裁决 A：不新增 digest 字段**，缺 digest 只作辅助标记，不拒答。

---

## 5. Acceptance criteria（AC1..AC12，逐条可判定）

**AC1 — retriever 保留元数据且顺序确定**
- 用 fixture（两个 `VectorDocument`，`metadata={"source":"knowledge","doc_id":"d1","title":"报销流程","chunk":0}` 与 `chunk=1`，`id="d1:chunk:0"/"d1:chunk:1"`）调用 `retrieve_knowledge("报销")`：`result.sources[0].doc_id=="d1"`、`title=="报销流程"`、`chunk_id=="d1:chunk:0"`，`sources[1].chunk_id=="d1:chunk:1"`；顺序与 `result.chunks` 一一对应；每条 `retrieved_at` 非空且 RFC3339 UTC，`verified is True`。
- 既有字段 `chunks/context/doc_count` 保持不变（`tests/unit/test_retriever.py` 既有断言继续通过）。
- 证据：`tests/unit/test_cited_answers_sources.py::test_retriever_sources_fields_and_order`。

**AC2 — 工具输出人读文本 + 机读 sources 尾段**
- `knowledge_search` handler 返回文本**原样保留** `来源文档数: N\n\n{context}`（`tests/unit/test_agent_tools_loop.py:64,68`、`tests/unit/test_tools.py:104-107` 不失败）；其后追加**固定格式** `\n[SOURCES_JSON]{...}[/SOURCES_JSON]`（Q2 裁决 A；标记之间可 `json.loads`），解析后字段与 AC1 一致；非此格式的尾段视为违规。**仅当 `sources` 非空时追加**；`sources` 为空时不追加，保持 `tests/unit/test_tools.py:120` 的 `endswith("x"*2000)` 逐字成立；无锚点由「存在 `knowledge_search` 步骤但无尾段」判定。
- `context[:2000]` 截断语义不变（`tests/unit/test_tools.py:111-121` 继续通过）。
- 证据：`tests/unit/test_cited_answers_sources.py::test_tool_output_sources_tail`。

**AC3 — 聊天响应带 sources，协议向后兼容**
- `POST /dashboard/api/chat` 成功响应含 `sources` 数组；既有字段 `session_id/trace_id/text/status/intent` 逐个存在且类型不变（`tests/unit/test_web_chat_api.py` 全部既有断言继续通过）。
- 错误响应（400/500）**不含**新增 sources 字段、形状不变（`app/routes/chat.py:58-63,88-95`）；`PipelineResult`/`RetrievalResult` 的既有位置参数构造不破（默认值）。
- **无新 SSE 流**：`grep -rn 'EventSource\|text/event-stream\|StreamingResponse' app/static/chat.js app/routes/chat.py` 仍无命中。
- **ENGINE=langgraph 范围边界**：sources 可判定保证仅覆盖默认 fsm/demo 路径；`ENGINE=langgraph`（`app/deps.py:178-198` → `EngineDispatcher`）不在本期范围，该模式下 `sources=[]`/缺省不算缺陷，`app/orchestration/graph.py` 零改动；实现不得为该模式伪造锚点，也不得把 dispatcher 归一化层附加作为强制 AC。
- 证据：`tests/unit/test_cited_answers_sources.py::test_chat_response_sources_and_compat` + 全量 `test_web_chat_api.py`。

**AC4 — 无锚点失败路径（**必须**有断言）**
- fixture：检索命中但所有 `VectorDocument.metadata` 无 `doc_id`/`id` 异常（或检索结果为空）。知识依赖型提问（mock LLM 规则命中「搜索/检索/知识库」）返回 **`status="unverified"`（唯一值，非 `blocked`）**，`text` 含「未找到可核对的出处，无法给出有依据的回答」，且**不含** `来源文档数:`；前端渲染警示节点带 `role="alert"` 或 `data-tone="warn"`，不渲染来源链接。缺 `content_digest` 单独不构成无锚点（Q1 裁决 A）。
- 非知识型提问（`current_time`）`sources==[]`，正常回答，无来源面板、无警示。
- 证据：`tests/unit/test_cited_answers_sources.py::test_no_anchor_is_not_disguised`。

**AC5 — 前端来源面板可点回知识库页**
- `chat.js` 对 `sources` 非空生成链接 `href="/dashboard/knowledge/" + encodeURIComponent(s.doc_id)`；显示 `title`、chunk 短标、`retrieved_at`、`verified` 状态；所有动态文本经 `esc()`（`app/static/chat.js:9-13`）。
- `sources=[]` 不渲染面板；无锚点渲染警示（`role="alert"` 或 `data-tone="warn"`）。键盘可达、链接有可见焦点；1280 与 390 无横向溢出（DOM 断言；环境无浏览器时按 §7 说明用 DOM/渲染片段替代截图）。
- Q3 裁决 A：history 重建的 assistant 气泡也带来源面板；`resolve_pending` 替换文本后 sources 被清空，前端不再渲染旧引用。
- Q4 裁决：空状态示例句同步改为「帮我检索关于报销流程的文档，并给出引用出处」（`chat.js:302` 与 `dashboard_html.py:669` 两处），承诺保留。
- 证据：`tests/unit/test_dashboard_static_js.py` 新增断言 + `node --check app/static/chat.js`。

**AC6 — HITL 与审批边界零回归**
- `/dashboard/api/chat/hitl/decide` 的鉴权矩阵（403/503/409/expired）与 pending 历史写回逐字不变：`tests/unit/test_web_chat_api.py::test_pending_history_and_decide_write_back`、`test_reject_writes_rejection_text_into_history`、`test_expired_decision_leaves_pending_history_untouched` 全过。
- `/dashboard/api/product/*` 仍全 GET（除已冻结的 abandon POST）；`test_product_apis_are_get_only` 的例外清单不扩大。
- 证据：`test_web_chat_api.py` + `test_dashboard_product_surface.py` 全量。

**AC7 — 门禁全绿**
- `uv run pytest tests/unit -q` 全绿；`uv run ruff check app tests`、`uv run ruff check .` 全绿；`node --check app/static/chat.js` 通过；`git diff --check` 干净；`uv lock --check` 不变（无依赖变更）。
- 证据：Verifier 亲跑输出 + HEAD SHA + `git status --short`。

**AC8 — 变更面封闭**
- `git diff --name-only` 只含 §4 列出的文件；`app/knowledge.py`、`app/vectordb/pgvector_client.py`、`app/middleware/auth.py`、`app/routes/feishu.py`、`app/routes/product_surface.py`、`apps/**`、`pyproject.toml`、`uv.lock`、`.github/**`、`README.md` 零改动。
- 证据：`git diff --name-only` 与 `git diff --stat`。

**AC9 — 证据脚本一条命令**
- `uv run python scripts/verify_cited_answers.py --out docs/acceptance/cited-answers-<stamp>` 退出码 0，产出 `report.json/report.md/summary.txt`；报告含 `git.head`、`git.status_short`、fixture 断言列表（字段、顺序、无锚点），标 `criterion-control`，**不读生产语料**、不含密钥。
- 证据：报告文件 + 退出码 + `git status --short` 仅新增 §4.5 证据目录。

**AC10 — 文档计数与承诺一致性**
- §4.6 的表格值已在冻结代码基线 `85deaa9` 之上由 Cc 重测确认（ADR 44、plan 67、承诺 2 处、tools 人读 2 处）；Implementer 不得新增 ADR/plan。
- Q4 裁决：空状态示例句四处（`dashboard_html.py:669`、`chat.js:302`、`test_dashboard_product_surface.py:170,176`）同步为「帮我检索关于报销流程的文档，并给出引用出处」；承诺保留，四处逐字一致。
- 证据：`ls docs/adr/*.md | wc -l`、`ls plans/*.md | wc -l`、`grep -rn '给出引用出处' app tests`。

**AC11 — 文本仍可读**
- 带 sources 的回答：`text` 字段与无 sources 时逐字相同（同一 fixture 两次调用，仅 sources 不同），前端先渲染 `<pre class="chat-text">` 再渲染来源面板（`app/static/chat.js:67,72-79` 既有结构不破）。
- 证据：`tests/unit/test_cited_answers_sources.py::test_text_readable_with_sources`。

**AC12 — 人审四问与签收**
- 合并前按验收链路规范完成人审四问（意图/影响面/证据充分性/残余风险）并书面签收；Implementer 不自宣通过；Verifier 独立重跑 §6 全命令。低风险判定不得用于绕过本契约的中风险定位。
- 证据：PR/合并记录中的签收行 + Verifier 报告路径。

---

## 6. Verification commands

> 环境前提：Python 3.12、`uv sync --all-extras --dev` 已完成；Windows 用 PowerShell（反引号续行）；Redis/Postgres **不是**本契约的前置（全部离线 fixture）。**起草/冻结阶段实测**：`uv sync --all-extras --dev --offline` 成功；定向 37 例已过（见 §8.1）；全量 `uv run pytest tests/unit -q` 在起草时启动但未在截稿前完成，**不声称结果**。

```powershell
# 0) 基线与变更面
git rev-parse origin/main             # 期望冻结代码基线 = 85deaa96ed6b4db3306c770068a7635654079a95（HEAD 应只多本契约一个提交）
git status --short                   # 期望只有本契约/实现允许路径
git diff --name-only
git diff --name-only -- apps/code_review_pipeline app/knowledge.py app/vectordb/pgvector_client.py app/middleware/auth.py app/routes/feishu.py app/routes/product_surface.py pyproject.toml uv.lock .github README.md

# 1) 定向单测（新增 + 受影响的既有文件）
uv run pytest `
  tests/unit/test_cited_answers_sources.py `
  tests/unit/test_tools.py `
  tests/unit/test_retriever.py `
  tests/unit/test_web_chat_api.py `
  tests/unit/test_dashboard_static_js.py `
  tests/unit/test_dashboard_product_surface.py `
  -q                                  # 期望 exit 0，全绿

# 2) 全量单测与静态门禁
uv run pytest tests/unit -q            # 期望 exit 0，全绿
uv run ruff check app tests            # 期望 exit 0
uv run ruff check .                    # 期望 exit 0
node --check app/static/chat.js        # 期望 exit 0
git diff --check                       # 期望 exit 0，无输出
uv lock --check                        # 期望 exit 0，依赖未变

# 3) 协议兼容反查（期望无新 SSE 流）
grep -rn "EventSource\|text/event-stream\|StreamingResponse" app/static/chat.js app/routes/chat.py
# 期望：无命中（exit 1 在 grep 语义下是"没找到"，脚本中按此判定）

# 4) 文档计数真值门禁（冻结时由 Cc 在 85deaa9 基线之上重测；Implementation 不得新增）
(Get-ChildItem docs/adr/*.md).Count    # 冻结基线 44；Implementer 后仍 44
(Get-ChildItem plans/*.md).Count       # 冻结基线 67（含本契约）；Implementer 后仍 67
Select-String -Path tests/unit/test_dashboard_product_surface.py -Pattern "给出引用出处" | Measure-Object | Select-Object -ExpandProperty Count   # 2（Q4 裁决：四处同步为新示例句）

# 5) 证据卡（离线；不读生产数据、不起服务）
$stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssZ")
uv run python scripts/verify_cited_answers.py --out "docs/acceptance/cited-answers-$stamp"
# 期望 exit 0，产出 report.json / report.md / summary.txt

# 6) 手工演示（在临时 fixture 上跑 pytest，不连生产向量库/知识库）
uv run pytest tests/unit/test_cited_answers_sources.py -q -s
```

Linux/macOS 等价：把 PowerShell 反引号换成 `\`，`(Get-ChildItem ...).Count` 换成 `ls ... | wc -l`；其余相同。

> **Verifier 必须亲自重跑**；实现方贴的日志与自评不构成证据。证据绑定 HEAD SHA + `git status --short` + 每条读数。grep「无命中」场景的 exit code 1 不算门禁失败，Verifier 需明确记「预期无命中」。

---

## 7. Forbidden（任一发生即验收失败）

1. 改/删/弱化任何既有断言、阈值、gold/分母；跳测试不记录；关 lint/typecheck/SAST 消警。特别是 `tests/unit/test_agent_tools_loop.py:64,68`、`tests/unit/test_tools.py:104-107,111-121`、`tests/unit/test_retriever.py`、`tests/unit/test_web_chat_api.py`、`tests/unit/test_dashboard_static_js.py`、`tests/unit/test_dashboard_product_surface.py` 的既有断言。
2. 把 sources 塞进 `text` 字段冒充「文本仍可读」；或用「来源文档数: N」充当引用面板（那正是要修的缺陷）。
3. 无锚点时仍显示「依据 N 条」/正常引用列表；或编造 `doc_id`/`title`/`content_digest`/`retrieved_at`（缺失字段必须 `null` 或标未验证）。
4. 改审批中心端点、ADR-045 边界、`X-HITL-Approver-Token` 闸、审计链、`app/routes/product_surface.py`、`app/services/product_surface.py`；改 `app/knowledge.py` 或向量库 schema 来「补 digest」（§10 Q1 另立契约前禁止）。
5. 新增 SSE 流/`EventSource`/`StreamingResponse`，或改变既有 JSON 事件序列的字段类型/顺序。
6. 新增数据源、数据库表/迁移、生产依赖、前端框架/CDN/图表库；改 `pyproject.toml`/`uv.lock`/`.github/**`。
7. 引入 RBAC/多租户/第二个 dashboard 身份；把单 Basic 账号模型扩大。
8. 在 `data/`、`logs/`、`.env` 里留证据或密钥；把生产语料整份复制到证据目录。
9. Implementer 自宣通过；无独立 Verifier 证据与书面签收就提交/开 PR/合并。
10. 未追加 §11 修订行就改本契约的口径、路径或 AC。

---

## 8. 证据清单（起草阶段实测 + 实现期待补）

### 8.1 起草与冻结阶段（只读勘察 + rebase 后逐项重测）

**起草阶段（HEAD `571f4a0`）：**
- `git rev-parse HEAD` = `571f4a05742f568c864fe606fa66255080050b04`；`git branch --show-current` = `shing26/b14-wd`；`git status --short` = 空。
- `git fetch origin main` 成功；`git rev-parse origin/main` = `85deaa96ed6b4db3306c770068a7635654079a95`；`git merge-base --is-ancestor HEAD origin/main` = 0（起草 HEAD 落后 13 提交）。
- `uv sync --all-extras --dev --offline` 成功（exit 0；本机 uv 0.11.32，缓存命中）。
- 定向测试：`uv run pytest tests/unit/test_retriever.py tests/unit/test_tools.py tests/unit/test_web_chat_api.py tests/unit/test_dashboard_static_js.py -q` → **37 passed in 11.04s**（非验收证据）。
- 全量 `uv run pytest tests/unit -q`：起草时启动但**未在截稿前完成**，结果**未核实**，不写入任何通过声明。
- 审计线索逐条复核：§1.2 表格 5 条全部「已复核」，无「已修正 / 已不存在」；补充发现 1 条（无 digest/version 字段）。

**冻结阶段（rebase 后，冻结代码基线 `85deaa9`）：**
- `git fetch origin main` → origin/main SHA 仍为 `85deaa96ed6b4db3306c770068a7635654079a95`（rebase 前后相同）。
- `git rebase origin/main` 成功、无冲突、无强推；rebase 前 HEAD `57e9995`（含草案 v1 单提交），rebase 后分支 HEAD `deadc924...`（测量时含契约单提交；其后仅 amend 提交信息、代码树不变，最终 commit SHA 见 worker_done 报告，不写入本文件以避免自指）；`git status --short` = 空；`git log --oneline -3` 显示本契约提交直接落在 `85deaa9` 之上。
- **逐项重测结果（冻结基线之上）：** §1.1/§1.2/§3.2/§3.3/§3.4/§4.2/§4.4/§4.6/§5 中所有 `path:line` 引用**行号全部未变**（例：`dashboard_html.py:669`、`chat.js:302`、`tools.py:67-74`、`retriever.py:86-99`、`chat.py:96-102`、`pipeline.py:36,452,718`、`memory.py:278,299,340,365`、`deps.py:178-198`、`gates.py:28`、`test_change_protected_paths.py:92`、`test_dashboard_product_surface.py:170,176`、`test_agent_tools_loop.py:64,68`、`test_tools.py:104-107,111-121`、`tokens.css:16-19`、`dashboard.css:1200`、`mock_llm.py:9-16`、`dashboard.js:317`、`routes/dashboard.py:184,446`、`knowledge.py:72-93`）。`git diff 571f4a0 85deaa9` 显示 `app/rendering/dashboard_html.py`/`app/static/dashboard.css`/`tests/unit/test_dashboard_product_surface.py` 有 W-P1 变更，但改动位置为导航名（`:44`）、CSS 尾部（`:1740+`）、审批测试（`:315+`/`:582+`），**均不触及本文引用行，引用内容无实质变化**。
- **计数重测：** `docs/adr/*.md` = **44**（旧 43，rebase 带入 ADR-045）；`plans/*.md` = **67**（旧 65，rebase 带入 w-p1 契约 + 本契约）；受保护路径模式 **3 条**；空状态承诺断言 **2 处**；tools 人读断言 **2 处**。
- 所有计数与行号已按 rebase 后事实更新到 §1 基线注、§4.6、§6、§11。

### 8.2 实现期必须补齐（Verifier 独立重跑）

- 第 6 节全命令的**退出码 + 关键输出**（全部 exit 0；grep「无命中」按预期处理）。
- 绑定 HEAD SHA + `git status --short` + `git diff --name-only`。
- `scripts/verify_cited_answers.py` 产出的 `report.json/report.md/summary.txt`（离线 fixture；含字段/顺序/无锚点断言列表）。
- 演示步骤（§9）的 DOM 断言/截图（真实浏览器或 DOM/渲染片段替代，按 AC5）。
- 人审四问留痕与 owner 书面签收。

---

## 9. 演示脚本（3 分钟，含失败/降级路径）

**前置**：临时 fixture（不连生产向量库），Python 3.12 + uv 环境。

1. **0:00–0:30 有出处的正常路径**：fixture 注入两个知识 chunk（doc_id `d1`/`d2`，title「报销流程」「差旅标准」，各带 chunk 索引）。调用 `POST /dashboard/api/chat`，提问「从知识库里找出关于报销流程的文档」。展示响应 JSON 的 `text`（可读）与 `sources[0]` 的 `doc_id/title/chunk_id/retrieved_at/verified=true`。
2. **0:30–1:20 前端来源面板**：打开 `/dashboard/chat`，发送同一问题；气泡下方出现「来源」区，两条链接分别指向 `/dashboard/knowledge/d1`、`/dashboard/knowledge/d2`；点击第一条跳到已存在的详情页（`app/routes/dashboard.py:446-454`），标题与 fixture 一致。
3. **1:20–2:00 兼容路径**：展示 `current_time` 提问 → `sources=[]`、无来源面板、文本正常；展示既有测试 `test_web_chat_api.py` 全过（协议字段未变）。
4. **2:00–2:40 失败/降级路径（必须演示）**：fixture 改为检索命中但无 `doc_id`/`chunk_id`，问同一知识问题 → 响应 **`status="unverified"`（唯一值）**、`text` 含「未找到可核对的出处，无法给出有依据的回答」，前端显示「未验证」警示，**不显示**「依据 N 条」、不显示可点链接；另演示缺 `content_digest` 但 doc_id/chunk_id 齐全时**正常显示来源**（不因缺 digest 降级，Q1 裁决 A）。
5. **2:40–3:00 门禁回放**：`node --check app/static/chat.js`、`git diff --check`、`uv run pytest tests/unit/test_cited_answers_sources.py -q` 各一次，退出码全 0。

> 环境的浏览器可用性：优先用本机已装 Playwright（`python -c "import playwright"` 可验）或 Orca 浏览器截真实 DOM；若确无可用浏览器，按 AC5 用完整 DOM 断言 + 渲染 HTML 片段替代，并在证据里如实注明，**不得**用设计稿/占位图冒充。

---

## 10. 决策记录（已裁决，全部取 A）

> **冻结决定（2026-12-13）：Q1=A、Q2=A、Q3=A（Cc 裁决）；Q4 由 owner 裁决改为「改示例措辞」。** 下列选项保留作为决策依据；Implementer 不得自行改口径。

### Q1 版本/digest 字段怎么处理？→ **裁决 A**

- **A（已裁决）**：不新增字段；最低引用锚点 = `doc_id` + `chunk_id`（`doc.id`，`app/knowledge.py:74`）+ `created_at`（`app/knowledge.py:88`）；`content_digest=null`、`unverified_reason="no_digest"` 只作辅助标记，**不因缺 digest 拒答**；不改 `app/knowledge.py` 与向量 schema。
- B（加 content SHA-256，需回填）不采纳：超窄范围、动知识库写入路径。C（完全不展示）不采纳：削弱最低引用契约。

### Q2 无锚点的错误字面量与 sources 尾段格式？→ **裁决 A**

- **A（已裁决）**：无锚点且问题依赖知识库时 `status="unverified"`（**唯一值，不再写 blocked 二选一**），text 含「未找到可核对的出处，无法给出有依据的回答」；工具输出尾段固定为 `\n[SOURCES_JSON]{...}[/SOURCES_JSON]`，人读文本 `来源文档数: N\n\n{context}` 原样保留。
- B（`blocked` + 裸 JSON 尾段）不采纳；C（Implementer 自选）不采纳：失去可判定性。

### Q3 history 条目是否带 sources？→ **裁决 A**

- **A（已裁决）**：带。history 的 assistant 条目加 `sources`，刷新后来源面板可重建；`resolve_pending`（`app/memory.py:340-363`）替换文本时**清空 sources**——未审草稿的出处不得冒充已批准输出的出处。
- B（不带）不采纳：刷新丢信息。C（审批后保留）不采纳：会冒充出处。

### Q4 空状态承诺句是否改？→ **owner 裁决：改示例措辞**

- **已裁决（owner 2026-12-13）**：保留「给出引用出处」承诺，把示例句改为会走 task 的措辞「帮我检索关于报销流程的文档，并给出引用出处」（已实测：`IntentRouter` 路由 `task`，`MockTaskLLM` 调用 `knowledge_search`）。四处同步：`dashboard_html.py:669`、`chat.js:302`、`test_dashboard_product_surface.py:170,176`。
- 原 A（不改）作废：实测默认路由把原示例「从知识库里找出…」送到 `assistant/general`，不调用 `knowledge_search`，该示例在本轮不会产生来源面板；B（去掉承诺）不采纳。

---

## 11. 契约修订记录

| 日期 | 版本 | 变更 | 依据 |
| --- | --- | --- | --- |
| 2026-12-13 | v1.0.3（owner 裁决） | Q4 由「不改」改为「改示例措辞」：四处同步为「帮我检索关于报销流程的文档，并给出引用出处」；`dashboard_html.py` 与 `test_dashboard_product_surface.py` 相应进入 Allowed paths；其余 AC/路径不变 | owner 2026-12-13 item 200 快速回复「改示例措辞（推荐）」；实测原示例路由 assistant/general 不调工具，新示例路由 task 并调用 knowledge_search |
| 2026-12-13 | v1.0.2（冻结后澄清） | §3.2/AC2 明确 `[SOURCES_JSON]` 尾段**仅在 `sources` 非空时追加**：保持 `tests/unit/test_tools.py:120` 的 `endswith("x"*2000)` 逐字成立，无锚点由「存在 `knowledge_search` 步骤但无尾段」判定 | 实现 worker 提问（`ctx_fae4b17c1d0a`）；Cc 复核既有断言与契约 §3.2/AC2；口径/路径不变 |
| 2026-12-13 | v1.0.1（冻结后澄清） | §3.2 增加 `PipelineResult.sources` 数据通道：从 `envelope.agent_local_slot["task_results"]` 的 `knowledge_search` observation 尾段透传（`app/pipeline.py:493`、`:563-578`；`app/agent_core/task_agent.py:131-149`），`retrieve()` 不落 sources、不二次检索；无锚点 `unverified` 仅在 guard ALLOW 交付路径生效，REVIEW/DENY 优先、不得绕过 | 实现 worker 提问（`ctx_fae4b17c1d0a`）；Cc 复核代码与契约 §3.2；口径/路径/AC 不变 |
| 2026-12-13 | **v1.0（冻结）** | Cc 复核 + item 200 冻结声明：Q1–Q4 全部取 A 并入 §3/§4/§5/§10；§10 改为「决策记录（已裁决）」；新增 `ENGINE=langgraph` 范围边界（§2.2/§3.3/§3.5，graph.py 不在 Allowed paths）；冻结基线 rebase 至 `origin/main` `85deaa9`，行号全部复核未变、计数更新为 ADR 44 / plans 67；§4.3/§4.4 的 Q4 条件项改为「不改、不动」 | Cc 2026-12-13 裁决 + item 200 冻结声明 |
| 2026-12-13 | 草案 v2（Cc 复核） | 在 `shing26/b14-wd` 上 `git rebase origin/main`（无冲突、无强推），落到冻结代码基线 `85deaa9`；逐项重测所有 `path:line`（全部未变）与计数（ADR 43→44、plans 65→67）；修正 §4.6/§6 plans 计数自相矛盾表述；写入 Q1–Q4 全部取 A 的裁决依据与 langgraph 范围边界 | Cc 2026-12-13 冻结前复核 |
| 2026-12-13 | 草案 v1 | 只读勘察完成：5 条审计线索全部「已复核」；补 1 条补充发现（无 digest/version 字段）；确认起草 HEAD `571f4a0` 落后 origin/main `85deaa9` 13 提交，全部计数按起草 HEAD 实测；写明最低引用契约、贯通链路、协议兼容、前端面板、无锚点语义、Allowed paths、12 条 AC、证据命令、演示脚本、4 个待决问题 | 本阶段任务书；基线 `571f4a0`；定向 37 例通过、全量未核实 |
