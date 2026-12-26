# 多 Agent 协作链路（ADR-022 / R6）

> 状态：已实现，**默认关闭**（`COLLAB_ENABLED=false`）。开启也不改变任何既有路径的行为。
> 决策记录：[adr-022](adr/adr-022-multi-agent-collaboration.md)。

## 它是什么

R6（多级 supervisor）从立项起一直被冻结。ADR-022 把它解冻，形态收敛成一件事：

**Supervisor 拆任务 → 按依赖波次 handoff 给专家并发执行 → Critic 反思 → 有界重跑 → 汇总过同一条守卫链。**

专家不是新写的 Agent，就是 `AGENT_REGISTRY` 里已有的 `coder` / `general` / `review`。
协作链路提供的是 FSM 管道**没有的能力**：分工与反思。治理原语则一条没新写——
`execute_with_retry`、`RuleEvaluator`、`_merge_guard`、`_verdict_from_eval_issues`、
`_tool_failure_issues`、guard 三级合并、审计 WAL，全部是请求路径那几份。

差异化不在"我们有多 Agent"，而在**多 Agent 仍然在治理之下**：每个专家的输出要过
评估器，整份协作结果要过 guard 三级合并，命中 REVIEW 就进人工审批，Critic 打回
重跑被打回的子任务及其下游，轮次耗尽也不把没通过的输出说成成功。

## 图结构

```mermaid
flowchart TD
    START([START]) --> plan[plan<br/>Supervisor 拆任务]
    plan --> dispatch[dispatch<br/>决定本轮派谁]
    dispatch -->|Send 只派依赖已完成的 ready 子任务| ex1[execute_expert 子任务0]
    dispatch -->|Send| ex2[execute_expert 子任务1]
    dispatch -->|Send| ex3[execute_expert 子任务N]
    ex1 --> dispatch
    ex2 --> dispatch
    ex3 --> dispatch
    dispatch -->|没有未完成子任务| critic[critic<br/>结构化裁决]
    dispatch -->|存在未完成项但无 ready 项| failed([failed<br/>循环依赖])
    critic -->|revise<br/>round+1 有界| dispatch
    critic -->|approve| summarize[summarize<br/>汇总专家输出]
    critic -->|子任务重试耗尽| hitl[prepare_hitl]
    critic -->|专家返回失败信封| hitl
    summarize --> evaluate[evaluate<br/>RuleEvaluator]
    evaluate --> guard[guard<br/>三级合并]
    guard -->|allow| deliver[deliver]
    guard -->|review| hitl
    guard -->|deny| blocked([blocked])
    hitl --> awaitH[await_human<br/>interrupt 等审批]
    awaitH -->|approve| deliver
    awaitH -->|reject| rejected([rejected])
    awaitH -->|失败升级且审批关闭| failed([failed])
    deliver --> END([END])
    blocked --> END
    rejected --> END
    failed --> END
```

三个值得单独说的点：

* **handoff 是 `Send`，不是节点里的函数调用。** `dispatch` 只决定派谁，具体派发由
   条件边返回 `[Send("execute_expert", {...}) for st in ready]` 完成。同一依赖层的
   多个 `execute_expert` 在同一 superstep 并发执行，各自的写入靠 reducer 合并
   （`outputs` 按子任务序号覆盖、成本与工具计数累加、`node_path` 追加）。
   每个 worker 完成后回到 `dispatch`，只在前置产物已写入 checkpoint 后派下一层。
   `Send` 的第二个参数是该节点的**完整输入**，所以 trace/session/round、工作区配置
   和 `collab_dependency_outputs` 必须一起带过去。
* **反思回边是有界的。** `COLLAB_MAX_ROUNDS`（默认 2）限制执行轮数，
   `COLLAB_MAX_SUBTASKS`（默认 4）限制子任务数。到上限仍不通过时
   `critique_unresolved=True`：照常交付，但文本前置「critic 未通过」标注，
   并把 `need_human_review` 置真——HITL 开着则直接转人工。
* **打回会失效目标及其全部下游。** Critic 点名的子任务和所有传递依赖它的下游
   都会把 `required_round` 推进到新轮次；无关兄弟分支保留旧产物，不跟着全链重跑。
* **HITL 拆成两个节点。** `interrupt()` 被中断的节点在 resume 时会从第一行重放，
  所以"记下挂起原因"（`prepare_hitl`）和"等人"（`await_human`）必须分开，
  否则每次 resume 都会重写一遍，`pending_review` 也永远落不进 checkpoint。
* **失败信封在评审前就被拦下。** 专家把"我干不了"当答案返回时（缺凭据、整条是
  异常、我们自己的失败文案），`expert_failure_reason()` 认出来，Critic 不再
  评审，直接升级人工。识别规则见下文「失败信封短路」。

## 与 ADR-008 对照适配器的区别

这是两件不同的事，容易混：

| | `app/orchestration/graph.py`（ADR-008） | `app/orchestration/collaboration.py`（ADR-022） |
| --- | --- | --- |
| 目的 | 证明图运行时与 FSM 管道**等价** | 提供 FSM 管道**没有的能力** |
| 路径 | 单 Agent 请求路径的第二种写法 | 一条新路径 |
| 状态 | 与 `MoAPipeline` 逐字段对齐 | 自己的 `CollabState` |
| FSM | 驱动，且状态只能经 `next_state()` 得出 | **不驱动**（见下） |
| 门禁 | `test_langgraph_adapter.py` 钉住协作者表面 | 无请求路径门禁，因为它不在请求路径上 |

两者共用同一批治理原语，所以"协作绕过守卫"在结构上不可能发生——守卫只有一份定义。

## 为什么协作不驱动会话 FSM

不是懒，是两个具体原因：

1. `prepare_hitl` 若向一个从未 `MESSAGE_RECEIVED` 过的会话发 `NEEDS_HUMAN`，
   `INIT + NEEDS_HUMAN` 是迁移表里没有的一跳，直接 `InvalidStateTransitionException`。
2. 若协作与请求路径共用 `session_id`，两个写者会去抢同一个会话状态——这正是
   `Engine.handle_event` 里 per-session 锁存在的理由。

所以协作的挂起活在 LangGraph checkpoint 里，由 `CollabOrchestrator.resume()`
用 `Command(resume=...)` 放行。审计链完整（每个子任务一条 + 末尾一条聚合），
审批回路是 `POST /api/v1/collab/approve`。**飞书卡片回调不服务协作**：那条回路
驱动 FSM，对协作会话只会得到"审批已失效"，那会是一个撒谎的答案。

默认 checkpointer 是 SQLite（`COLLAB_CHECKPOINT_PATH=data/collab-checkpoints.sqlite3`），
因此进程重启后仍可读取挂起负载并继续 `resume`。临时调试可显式设为 `:memory:`；
HTTP 读取使用异步 `apending_payload()`，流式脚本使用 `afinish()`，应用退出时统一
关闭连接。

## 怎么跑

```bash
# 离线 mock：零网络零 token，打印 plan / 每轮裁决 / node_path
uv run python scripts/run_collaboration.py "写一个 Python 函数，然后审查这段代码，并且总结一下要点"

# CLI 摘要
uv run python -m app.cli collab "..."

# 活体：规划与评审换成已配置的 LLM，专家是 registry 里的真 Agent（会花钱）
uv run python scripts/run_collaboration.py --live "..."

# 可重复的本地真模型 smoke（Ollama qwen2.5:3b）
COLLAB_LIVE_SMOKE=1 uv run pytest tests/live/test_collaboration_live_smoke.py -q -s
```

HTTP（需鉴权，`/api/` 前缀本来就在受保护侧）：

```bash
curl -X POST localhost:8000/api/v1/collab -H 'X-Gateway-Token: $TOKEN' \
     -d '{"task":"...","session_id":"web:demo"}'

# 显式给专家一个工作区（路径必须落在 COLLAB_WORKSPACE_ROOT 内）。
# 验证命令只取部署方配置 COLLAB_VERIFY_COMMAND；请求体不要发送 verify_command，
# 非空值会被 400 拒绝。
curl -X POST localhost:8000/api/v1/collab -H 'X-Gateway-Token: $TOKEN' \
     -H 'Content-Type: application/json' \
     -d '{"task":"读取项目并运行验证","workspace_path":"demo-project"}'

curl localhost:8000/api/v1/collab/pending/<trace_id> -H 'X-Gateway-Token: $TOKEN'
curl -X POST localhost:8000/api/v1/collab/approve -H 'X-Gateway-Token: $TOKEN' \
     -d '{"trace_id":"...","decision":"approve"}'
```

`COLLAB_ENABLED=0`（默认）时三个端点返回 503，`scripts/run_collaboration.py`
的 mock 模式与 CLI **不受该开关影响**——它们是开发期工具，不是运行时入口。

## 可验证实验台入口

协作链路本身回答“它怎么执行”；实验台回答“这次执行留下了什么证据、能否受控复跑”。
两者共用同一张协作图，但实验台通过 `CollaborationExperimentAdapter` 把结果映射为
`Experiment → Trial → Run Record`：

```powershell
$verify = @("python", "-m", "pytest", "-q") | ConvertTo-Json -Compress
.\.venv\Scripts\python.exe bench/run_experiment.py collab `
  --task "读取 README.md 并总结" `
  --mode mock `
  --workspace . `
  --verify-command-json $verify `
  --out .bench-experiments/collab-check
```

完整 CLI、Run Record schema、受控复跑与适配器边界见
[multi-agent-experiment-bench.md](multi-agent-experiment-bench.md)。

## 配置

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `COLLAB_ENABLED` | `false` | 打开 HTTP 与 CLI 的活体入口 |
| `COLLAB_LLM` | `mock` | `mock` = 规则式离线；`litellm` = 用已配置的 LLM |
| `COLLAB_MAX_ROUNDS` | `2` | 执行轮数上限，到上限仍不通过则标记未决 |
| `COLLAB_MAX_SUBTASKS` | `4` | 单次协作的子任务数上限 |
| `COLLAB_WORKSPACE_ROOT` | 空 | 工作区工具的宿主边界；空值拒绝任何 `workspace_path` |
| `COLLAB_CHECKPOINT_PATH` | `data/collab-checkpoints.sqlite3` | HITL checkpoint 落盘路径；`:memory:` 为临时模式 |

## 离线确定性

`MockCollaborationLLM` 用规则做规划与评审：按连接词/断句标点切任务、按关键词分专家、
输出为空或含失败标记就打回。`ScriptedExpert` 产出确定性文本。两者都不碰网络，
所以 CI 里同一输入必然得到同一条 `node_path`（`test_collaboration.py` 有这条断言）。

## 怎么看它跑起来

```bash
uv run python scripts/run_collaboration.py                    # mock：零网络零 token
uv run python scripts/run_collaboration.py --scripted-revise  # 演示一次打回→靶向重跑→放行
uv run python scripts/run_collaboration.py --live "..."       # 真实 LLM，读 .env.local

# 第四个模式演示失败信封短路：专家返回"需要配置 GITHUB_TOKEN"，Critic 不评审、直接升级
uv run python scripts/run_collaboration.py --scripted-failure
```

三条命令共用一套流式渲染：`run_streamed()` 用 `graph.astream(stream_mode="updates")`
逐个 superstep yield 事件，终端因此能**当场**看到派发、打回与放行，而不是对着一份
跑完才出现的 JSON。`--scripted-revise` 的存在是因为本地 7B 模型很可能第一轮就
approve，"Critic 打回"这条链路就永远看不见；它的评审台词是预设的，脚本标题会写明
这一点，但裁决结构、靶向重跑、回边与轮次计数仍是图在跑。

## 已知边界

这些是**没做**，不是忘了：

* **协作不进意图路由。** 本轮刻意不碰 `INTENT_AGENT_MAP` / `_AGENT_KEYS` 自检与
  路由测试面。它是显式入口，不是请求主路径的一站。
* **默认持久化是单机 SQLite。** 可注入其它 checkpointer，但 Redis/Postgres
  多节点共享仍是部署期扩展，不在本轮伪称已实现。
* **专家池固定为三人。** 新增专家要同时改 `EXPERT_KEYS` 与 `AGENT_REGISTRY`，
  协作链路自己不含 Agent 实现。
* **并发写采用隔离副本与显式冲突证据。** 同一依赖层的专家不直接写共享工作区；
  同路径不同内容会保留原文件并记录冲突，不再静默后写覆盖先写（ADR-027）。
* **没有 task-LLM 降级转换。** 协作不走 ReAct 那条降级路径（专家池里没有 `task`），
  所以 `_task_degradation_issues` 在这个图里没有输入可用。

## 活体跑过之后才知道的事

以下是用本地 Ollama（`qwen2.5:7b`，`.env.local`）跑 `--live` 的实际观察，
不是推测：

* **Supervisor 的专家归属不可靠。** 同一个任务（"审查这段异步代码并修复缺陷"）跑了两
  次，一次拆成 3 个子任务、一次拆成 1 个，两次都把子任务判给了 `review`——而 `review`
  是要 `GITHUB_TOKEN` 的 PR 审查器，于是一次真代码都没跑。把三个专家的分工写进
  `_PLAN_PROMPT` 之后仍然如此。`agent not in EXPERT_KEYS` 只挡住了**非法**的归属，
  挡不住**语义错**的归属。
* **Critic 的反思是真的。** 同一输入下 Critic 第一轮给出 revise（ reasons 里确实点了
  `ClientSession` 未关闭、缺少错误处理、`counter` 未定义），第二轮换了一批理由继续
  revise，触顶后走 `need_human_review` 并通过 `【critic 未通过】` 标注交付——没有
  伪装成功。这条链路的形状是对的。
* **但 Critic 也会放行非答案。** 另一轮里专家返回的是"PR 审查需要配置 GITHUB_TOKEN"，
   Critic 判了 approve，于是这句失败应答以 `need_human_review=False` 交付。专家"我干
  不了"与"我干完了"在协议上都是 `execute() -> str`，协作层区分不出来（同"已知边界"
  最后一条：没有降级信号可读）。**这条已经修掉，见下节。**

### 失败信封短路

`SubAgent` 协议至今是 `execute() -> str`，类型上分不出"这活我干不了"和"我干完了"。
此前只有**抛异常**的路径会被识别，把失败当答案返回的会流进 Critic 评审——上面那条
就是实例。现在 `expert_failure_reason()` 在专家调用外层识别三类形状：

| 形状 | 例子 |
| --- | --- |
| 我们自己的失败文案 | `自动处理失败，已转人工处理` / `决策失败: ...` |
| 整条输出就是一条异常 | 首行是 `Traceback...` 或 `SomeError:` |
| 缺凭据 + 叫你去配 | `需要配置 GITHUB_TOKEN`、`... is not set` |

**规则刻意收得很窄**，因为误杀一条正常回答（提前送进人工、链路提前结束）的代价
远高于漏认（Critic 多评审一次）。所以异常名只在**首行**才算——讨论代码的正常回答
里提到 `ValueError` 是家常便饭；泛泛的"未配置"也不认，`RERANK_ENABLED 未配置时退回
NoopReranker` 这样的正常回答里太常见。`tests/unit/test_collaboration.py` 对正反两类
都有参数化钉子。

命中的子任务走 `pending_review`（审批开）/ `error` + `agent_failed`（审批关），
不新增 `status` 值：那两个已在 `_ESCALATED_STATUSES` 里，Critic 与审批腿都依它们
短路，而 `status` 是对外契约，给同一件事发第二张身份证只会让消费方多判一种情况。

**并发写是这个改动的暗坑。** `execute_expert` 是 `Send` 扇出的并发节点，两个 worker
在同一 superstep 返回，而 `status` / `retry_reason` / `raw_output` 都是 LastValue
通道，并发写直接 `InvalidUpdateError`。所以 worker 只记带 reducer 的
`failure_reasons` / `failure_envelopes`，把"要不要升级、升成什么"留给单个节点
`_node_critic` 决定；`raw_output` 由 `prepare_hitl` 补（只在空的时候写，否则会把
"待审批的正常输出"改成失败文案）。第一版就是在这儿崩的，
`test_two_subtasks_failing_together_does_not_break_the_graph` 盯住它。
  Critic 判了 approve，于是这句失败应答以 `need_human_review=False` 交付。专家"我干
  不了"与"我干完了"在协议上都是 `execute() -> str`，协作层区分不出来（同"已知边界"
  最后一条：没有降级信号可读）。
* **协作层自己的 token 一度不计价。** `cost_usd` 只累计专家侧 `llm_metrics`，plan 与
  每轮 critique 的开销恒为 0，跑两轮反思和一轮放行在成本上毫无差别。已修：
  `LiteLLMCollaborationLLM` 现在读 `LLMClient.last_metrics` 累计并暴露
  `take_metrics()`，编排层在 `plan`/`critic` 两个节点取走并入。本地模型
  `cost_usd` 仍是 0（Ollama 不计费），但 `llm_latency_ms` 从 0 变成 9~20 秒，可观测。
