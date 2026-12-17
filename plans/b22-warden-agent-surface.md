# B22-WD 契约草案：Warden「Agent 在干活」产品面三件

> **状态：冻结 v1.0（2026-12-17）。** Owner 在 item 223 事件 e3651 书面裁决「五项全取推荐（A/A/A/A/A）」；Cc 同日记录冻结评论（含采纳的第二份勘察增量：同源文档同步、ADR 45/三写动作事实同步、顺序 1→3→2、时间线诚实性口径）。Implementer 不得改本契约；§4/§5/§6/§7 中与裁决不一致的候选以冻结评论为准。基线 HEAD `af8ab978ddc55297b333593a397b569e6cc4eddc`；远端 main `9782d191cf803f1e11c26b0da8d80c337e7acc0c`（本机 fetch 失败，需按 `gh api ...contents?ref=main` 复核涉及段落）。

## 基线与证据边界

| 项 | 实测值 / 命令 |
|---|---|
| 本工作树 HEAD | `af8ab97`（`git rev-parse HEAD` = `af8ab978ddc55297b333593a397b569e6cc4eddc`） |
| 本工作树 `origin/main` | `af8ab97`（与 HEAD 同一 merge commit，B16 merge） |
| GitHub 远端 main | `9782d191`（协调方邮件给出；本机 `git fetch github.com:443` 因代理抖动失败，`gh api` REST 可用） |
| 风险提示 | **本草案全部 `file:line` 基于本地 HEAD `af8ab978`，落后远端 main `9782d191`。** 本批三件（README 叙述、交付记录结构、产品面渲染）自 B16 后无大变，但冻结/实现轮必须用 `gh api repos/shing26/moa-gateway/contents/<path>?ref=main` 或恢复 fetch 后逐条复核引用行；不得拿本草案的行号直接当远端行号。 |
| 取证方式 | 全部为本人 `Read`/`Grep`/`Bash` 实测；未采信 `docs/acceptance/**` 与 `docs/EVIDENCE` 的自评数字。文中若引用这些材料，一律标注「自评，非证据」。 |
| 工作树状态 | 写本文件前 `git status --short` 为空；本工作树**没有 `.venv`**（`ls .venv` 无结果），§6 命令按仓库惯例写 `.venv\Scripts\python.exe`，无 venv 时改用 `uv run python` 并在证据包注明。 |

---

## 1. 一句话目标

把 Warden 从「受治理的交付 Agent」这个**静态定位**改成「给一个仓库任务 → 看它一步步读代码/改代码/跑验证/卡在人批 → 拿到带证据的 PR」这条**可讲、可演示、可点击的闭环**：先零开发改叙述，再给最薄的任务入口，最后把落盘记录渲染成过程时间线与工具调用清单。

---

## 2. 现状（全部带实测 `file:line`）

### 2.1 README 首段当前叙述：写了什么、为何不像「Agent 在干活」

- **首屏骨架**：`README.md:1-30` 是居中 hero：
  - `README.md:3` 的 SVG `alt` 是「Warden（moa-gateway）：受治理的仓库交付 Agent，交付经过验证、审批、审计三道门禁」；
  - `README.md:5` 标题 `# Warden`，`README.md:7` 粗体副标题「**受治理的仓库交付 Agent**」；
  - `README.md:9` 正文第一句：「Agent 在隔离工作区里改代码、跑验证、产出可审批的 PR；推送、CI 与合并必须留下可复核证据并经过人批准。S0 已实现，真实仓库端到端验收于 2026-10-30 完成；只读 Verifier 是预注册实验 S1，默认关闭。」
  - `README.md:11` 紧跟仓库名/停用词说明，`README.md:13,15` 两行 badge，`README.md:17` 是 `<sub>44 份 ADR · 23 条 gold set · 10 节点拓扑 · 4 条零网络演示 · 6 维离线评测 · 自动化测试门禁</sub>`。
- **为什么不像 Agent 在干活**：
  1. **顺序是「定位 → 否定 → 治理」，不是「输入 → 步骤 → 产出」**：`README.md:63-68` 的 IMPORTANT 块以「这不是网关，也不是多智能体编排演示，更不是自动合并」开头，`:68` 才给对外一句话「我让 Agent 把仓库变更做完，但推送、CI 与合并都必须留下可复核证据并经过人批准」。读者先看到的是**边界与门禁**，不是「我给它一个任务会发生什么」。
  2. **步骤被压进一个名词短语**：`:9` 只有「改代码、跑验证、产出可审批的 PR」三个并列动词，没有「输入任务描述」「读了哪些文件」「改了什么」「跑哪条验证」「卡在哪里等人批」这些具体步骤；owner 要的闭环首句在首屏并不存在。
  3. **工程量化数据抢首屏**：`:17` 一行塞了 6 个计数，`:89-100` 的「关键词与证据索引」表整表是审批/审计/评测/实验/门禁/凭证/上下文——全是可点证据，但没有一条是「任务 → 时间线」 narrative。
  4. **已有的 demo 是 dry-run 且目标硬编码**：`README.md:45-50` 推 `scripts/run_change_demo.py`；该脚本 `scripts/run_change_demo.py:1-8` 自述「模拟 agent 改代码 → 跑验证 → 产出变更包，默认 dry-run」，`:39-48` 的 `DemoAgent` 只是把 `a - b` 改成 `a + b`，`:94` goal 写死为 `"fix add()"`。它证明管线在跑，不是「输入我的任务」。
  5. **唯一像时间线的段落是历史 trace，不是产品流**：`README.md:103-120` 的「一次真实交付的完整 trace（2026-11-01）」按「发现 → 执行 → 门禁咬人 → 两层根因 → 收口」讲 dogfood issue #24 / PR #25，是治理自证故事；不是「给 Warden 一个仓库任务」的产品步骤。
- **精确匹配的窄范围预列（冻结后只许同步数字/状态，不许夹带改叙述）**：
  - `README.md:3`（hero alt，含「三道门禁」措辞）、`README.md:17`（计数行）、`README.md:358`（「ADR-002 ~ ADR-045」）、`README.md:475`（「架构决策归档于 docs/adr/（44 份）」）。
  - **实测不一致**：`docs/adr/adr-*.md` 现有 **45** 个文件（末两个为 `docs/adr/adr-045-approval-operations-center.md`、`docs/adr/adr-046-approval-execution-channel.md`），而 `README.md:17,475` 仍写 44。此差异只作为「若 owner 选择同步数字」的候选，不自行改；实现轮若同步必须同时改这两行且给出 `ls docs/adr/adr-*.md | wc -l` 证据。
  - `tests/unit/test_audit_field_coverage.py:127`、`tests/unit/test_audit_chain.py:3`、`tests/unit/test_dashboard_static_js.py:105` 等钉的是**能力措辞/字段**，不是首段；本次未发现钉住 README 首段字面的测试，但冻结时仍须 `grep -rn "受治理的仓库交付 Agent" tests scripts` 复核，命中即扩为窄范围禁改。

### 2.2 交付/审计记录结构：素材是否够做时间线

**结论：够，且比预期丰富；但「逐步实时」还缺一个逐步骤时间戳/回调。**

- **运行记录（落盘 JSON）**：
  - `apps/code_review_pipeline/delivery/models.py:20-31` `DeliveryRequest`：`trace_id / repo / base_sha / base_branch / branch / goal / title / body / origin / source_ref` —— 一条任务描述的入口字段已经齐备。
  - `apps/code_review_pipeline/delivery/models.py:65-83` `DeliveryPolicy`：`verify_command / topology / max_revisions=1 / max_steps=40 / max_tokens=400_000`。
  - `apps/code_review_pipeline/delivery/models.py:86-105` `AgentStep`：`index / action(call_tool|finish) / tool / arguments / observation / outcome(ok|rejected|failed) / elapsed_ms` —— **这就是「工具调用清单」的现成字段**：`read_file` / `write_file` / `replace_in_file` / `list_files` / `search` / `git_diff` / `run_tests` 的注册见 `apps/code_review_pipeline/delivery/adapters/production_agent.py:53-69`，工具本体在 `app/agents/workspace_tools.py:735,761,780,806,819,834,857`；每步的构造在 `app/agents/stubs.py:28-37,374-386`。
  - `apps/code_review_pipeline/delivery/models.py:140-157` `AgentAttempt`：`role / status / summary / stop_reason / usage / steps`；`:160-171` `EvidenceRef`、`:174-193` `VerifierVerdict`；`:196-211` `PushOutcome`；`:214-227` `VerificationEvidence(command / exit_code / output_hash / output_excerpt)`。
  - `apps/code_review_pipeline/delivery/models.py:230-246` `DeliveryRunState` 16 态：`preparing → implementing → checking → (verifier_review/revising) → ready_for_push_approval → pushing → waiting_ci → awaiting_merge_approval → merging → merged`，旁支 `rejected / needs_human / budget_exhausted / failed / abandoned`；转移表唯一权威在 `apps/code_review_pipeline/delivery/state.py:8-78`。
  - `apps/code_review_pipeline/delivery/models.py:267-273` `FailureInfo(code / message)`；`:297-338` `DeliveryRun` 含 `attempts / verification / verifier_verdicts / bundle / push / merge / usage / failure / started_at / updated_at` 与 `to_dict()`。
  - 落盘位置：`app/config.py:313-316` `DELIVERY_RUN_RECORD_DIR`，默认 `data/delivery-runs`；写盘 `apps/code_review_pipeline/delivery/run_store.py:100-123`（`<dir>/<run_id>.json`，`json.dumps(indent=2)` + `os.replace` 原子写，schema_version 校验在 `:374-380`）。
  - **逐时间戳缺口**：`AgentStep` 只有 `elapsed_ms`，没有 `at`；`DeliveryRun` 只有 `started_at / updated_at`。完整「规划→工具调用→验证→审批」的时间轴需要把 run 级时间点 + 审计级时间点拼起来（见下），不能声称每步有独立时间戳。
- **状态机写入与审计**：
  - `apps/code_review_pipeline/delivery/flow.py:130-158` 建 run（`PREPARING` → 首次落盘 → 起 heartbeat → 审计 `created`）；`:200-243` 进 `IMPLEMENTING` 并把 `attempt`（含全部 steps）写回；`:282-322` 进 `CHECKING`、写 `verification`、写 `bundle`；`:355-432` `READY_FOR_PUSH_APPROVAL` 等人批，批准后才进 `PUSHING`；`:433-464` 推送后收在 `WAITING_CI`；`:466-486` `_move()` 每次状态跳转都先落盘再审计；`:500-544` 失败/终态也各写一条。
  - `apps/code_review_pipeline/delivery/audit.py:11-38` `WalDeliveryAudit.record` 写 `AuditEntry(agent_name="delivery_lifecycle", intent="delivery_lifecycle")`，`extra` 带 `run_id / from_state / to_state / action / bundle_hash`，审批行还带 `approver / channel / identity_verified / operator_login / gate`（`flow.py:421-432`）。
  - `app/audit/models.py:10-36` `AuditEntry` 字段（含 `timestamp / hitl_decision / hitl_duration_ms / prev_hash / entry_hash`），`:38-78` `to_audit_dict()` 是唯一序列化出口，`extra` 平铺且在序列化时统一 `redact()`（`:51-57`）。
  - `app/audit/recorder.py:26-39` 单例 WAL，`:42-66` `entries_for_trace(logs_dir, trace_id)` 跨文件按 trace 捞；WAL 文件 `app/audit/wal.py:185-190` 为 `logs/audit-<YYYY-MM-DD>.jsonl`，`app/config.py:467` `LOG_DIR` 默认 `logs`；链校验 `app/audit/wal.py:104 verify_chain`、`:145 verify_audit_dir`。
- **产品面已有的时间线（关键发现）**：
  - `app/services/product_surface.py:429-506` `_timeline()` 已经从 `run.started_at`、`verification`（**明确标注「Run Record 无逐条验证时间」**，`:450-456`）、`merge.transitions[].at`、`.push-approvals` 侧车 `created_at/expires_at`、`run.updated_at` 拼出一条审批时间线；`:516-527` `_sources()` 逐字段标注来源；`:529-566` `build_run_detail()` 返回 `timeline` 与**原始 `attempts`**（`:559`，页面只拿来数尝试次数）。
  - `app/rendering/product_html.py:275-294` `_timeline_block()` 渲染成表；`:296-349` `run_detail_page()` 里「审批时间线」在 `:341`，而 `attempts` 只在 `:317` 显示「尝试次数」——**step/tool 明细从未渲染**，这正是第三件的缺口。
  - `app/services/approval_metrics.py:189-222` `read_audit_dir()` 与 `:264-281` `_index_events()` 已能按 `run_id` 过滤 `delivery_lifecycle` 事件并解析时间；`:722-790` `approval_history()` 把推送审批审计与 merge transitions 合成按时间降序的事件流。可直接复用，不改 P1 冻结的口径。
  - 结论：**素材足够做「规划→工具调用→验证→审批」四段式时间线 + 工具调用清单**；实现是「扩展已有 `_timeline` 与详情页」而非新建数据管道。但 `AgentStep.observation` 在 run JSON 里是原始文本（`run_store.py:119-121` 直接 `to_dict()` 落盘），而审计出口才做 `redact()`（`app/audit/models.py:51-57`）——**展示 observation 必须显式走 `app.redact`，否则会把工具回显里的密钥形态文字贴到页面**，列为 §7 硬禁令。

### 2.3 可复用的任务入口与实时输出机制

**HTTP 端点和 CLI 都已有「近亲」，但没有一个「输入自由任务描述就开 DeliveryRun」的入口。**

- **CLI（真实交付入口，但参数重、前置条件多）**：
  - `app/cli.py:1135-1280` `build_parser()`；`:1186-1203` 注册 `python -m app.cli delivery run`，必填 `--repo --base-sha --branch --title --goal`，可选 `--body --origin --source-ref --trace-id --base-branch`。
  - `app/cli.py:344-557` `cmd_delivery_run()`：`:380-386` 要求 `CHANGE_AGENT_PUSH_ENABLED=1` 否则拒绝（并指向 dry-run 脚本）；`:387-393` 只接受 `single` topology；`:394-411` 要 `CHANGE_AGENT_MODEL` 与 verify command；`:421-423` 要 `GITHUB_TOKEN`；`:425-451` 同 repo 只允许一个 delivery 进程（`.locks`）；`:488-527` 在 `tempfile.TemporaryDirectory` 里用 `GitHubWorkspaceProvisioner.materialize()` 下载 base archive 建隔离工作区（`apps/code_review_pipeline/delivery/workspace.py:33-51`），组装 `LLMClient / ChangePipeline / GitHubChangeAdapter / DeliveryFlow / DeliveryRunStore / WalDeliveryAudit / Heartbeat`；`:528` `await flow.run(request)`，`:534-541` 打印 `run_id / state / failure / pr / head_sha / record` 路径。
  - → 它是「真实任务入口」的骨架，但对演示者要手填 base_sha/branch/title、要有 GitHub 权限并开启真实推送；**不能直接当「输入任务描述，实时看每步」的最薄入口**。
  - `app/cli.py:1-14` 另有 `python -m app.cli demo review|status|approve` 三步 golden path（真实 HMAC HTTP + 手工查状态 + 审批），`demo/README.md:1-40` 给出命令与判据；那是 PR 审查底座演示，不是交付任务演示。
  - `app/cli.py:1143-1148` `python -m app.cli collab [task]`（默认 mock），`:1283-1329` 打印 `trace_id/status/rounds/plan/node_path`——多 Agent 协作已冻结（`README.md:65`），**不得复用为产品入口**。
- **HTTP 端点（现有全部与任务入口的关系）**：
  - `POST /webhook/github/review` —— `apps/code_review_pipeline/routing/github_review_route.py:165`，GitHub HMAC 验签的 PR 审查入口。
  - `POST /webhook/github/delivery` —— `app/routes/github_delivery.py:149-229`，`app/routes/github_delivery.py:151-156` 默认 `DELIVERY_WEBHOOK_ENABLED=false` 时 404；验签 `:158-167`，事件分流 `:170-220`，issues/issue_comment 走 `_handle_issue_event` / `_handle_issue_comment`（`:338,410`），pull_request 走 `_on_opened/_on_synchronize/_on_closed`（`:494,537,581`）。**这是 issue 驱动的交付任务触发器，最接近「外部给任务」，但入参是 GitHub webhook body，不是自由文本，且要 `DELIVERY_WEBHOOK_ENABLED=1` + 真签名。**
  - `POST /api/v1/collab` —— `app/routes/collab.py:100`，自由 task 入参但属冻结实验线。
  - 只读产品 API —— `app/routes/product_surface.py:88-140`：`GET /dashboard/api/product/{approvals,runs,runs/{run_id},evidence,pr-ci,ops/summary,ops/approvals}`；页面 `:840-935`：`/dashboard/product/{approvals,runs,runs/{id},evidence,pr-ci}`。**`GET /dashboard/api/product/runs/{run_id}` 已可直接当轮询端点。**
  - 写端点 —— `app/routes/product_surface.py:234 abandon`、`:394 push-decision`、`:643 merge-decision`（W-P2 已冻结的三条，禁止本批改动）。
  - **没有** `POST` 接受自由任务描述并创建 DeliveryRun 的端点；要新增即写端点 + 鉴权 + 新契约，按高一档链路处理。
- **实时输出可行机制（仓库内先例）**：
  1. **SSE / StreamingResponse：仓库没有先例，且明确记录为「无」** —— 全仓 grep `EventSource|text/event-stream|StreamingResponse` 无命中（本轮实测；`plans/b14-wd-cited-answers.md:44,110` 也记「当前无 SSE 流」）。引入即新传输形态，建议不首选。
  2. **浏览器轮询（推荐，已有先例）**：`app/static/dashboard.js:132` overview 用 `window.setTimeout` 退避轮询（`:38` `Math.min(overviewInterval * 2, 30000)`），`:629-655` 日志页用 `window.setInterval` 3s、页面隐藏时停；**硬约束**：`tests/unit/test_dashboard_product_surface.py:258,277` 逐字钉住全文件 `window.setInterval(` 出现 **恰好 1 次**，新轮询必须用 `setTimeout` 递归，且不得改 `app/static/dashboard.js` 里既有字面量（`tests/unit/test_dashboard_static_js.py` 逐字钉住多处）。服务端渲染详情页可只靠手动刷新，连 JS 都不用改。
  3. **CLI 边跑边打印：缺回调但有两个近似先例** —— `app/agents/stubs.py:200` 只在 tool loop 开始时打一条 `logger.info`，step 在 `:223,374-386,475` 累积到返回才成 `ToolLoopResult`；`scripts/run_collaboration.py` + `scripts/termui.py:1-14` 提供 ANSI 进度/kv/rule 的终端呈现模式（无 rich 依赖）。因此「每步实时打印」只能二选一：(a) 在 tool loop 加一个可选 observer 回调（改产品核心 `app/agents/stubs.py`，需扩面 + 独立契约），或 (b) 另起只读 tailer 轮询 run JSON / heartbeat / audit JSONL，不碰核心（推荐，与第三件共用素材）。
  4. **NDJSON / JSONL：有先例** —— `app/audit/es_writer.py:58` 以 `Content-Type: application/x-ndjson` 批量写 ES；`app/audit/wal.py:185-190` 落 `audit-*.jsonl`，`app/audit/recorder.py:42-66` 按 trace 读取。可作为 tail 数据源。
  5. **存活信号**：`apps/code_review_pipeline/delivery/heartbeat.py:1-20,57-90` 每 30s 原子写 `<run_dir>/<run_id>.heartbeat`，`read_age_s()` 给年龄；`app/cli.py:425-451` 用 `.locks/delivery-<repo>.lock` 防重复启动。任务入口 demo 可复用这些做「仍在跑/已卡住」提示。

### 2.4 人审批门（现状落点，全部保留）

- **推送门**：`apps/code_review_pipeline/delivery/flow.py:355-432` 进 `READY_FOR_PUSH_APPROVAL` 后必须拿到绑定 `run_id + trace_id + bundle_hash` 的 approval 才进 `PUSHING`；`None → REJECTED`（`:385-393`），不匹配 → `NEEDS_HUMAN`（`:394-417`），批准才在审计写 `approver/channel/identity_verified/operator_login/gate`（`:421-432`）。
  - 通道 A（终端）：`apps/code_review_pipeline/delivery/approval_port.py:16-113`，`input()` 前查 `sys.stdin.isatty()`（`:52-63`），token 主人作可验证身份（`:79`），`GITHUB_APPROVER_LOGINS` 白名单 + 自审批拒绝 + 空白名单默认拒绝（`:80-103`），`identity_verified=False`（`:110`）。
  - 通道 B（飞书）：`apps/code_review_pipeline/delivery/feishu_approval.py:193-431`，发卡 + HITL + side car + 轮询 decision；回调判定在 `app/routes/feishu.py:269-406`（白名单先于 `pop_hitl` 在 `:124-168`，bundle 绑定 `:350-366`，自审批 `:368-389`）。
  - 通道 C（Web）：`app/routes/product_surface.py:394` `POST .../push-decision`，令牌闸 `:77,310`；W-P2 契约 `plans/w-p2-approval-execution.md:152-158` 已登记已知限制：decision 写 `channel=web`，但 `feishu_approval.py:419-431` 硬编码使生命周期审计仍写 `channel=feishu, identity_verified=true`（**自评契约描述；本轮只读核对了 `feishu_approval.py` 与 `flow.py` 的字段流，未重跑 W-P2 验收**）。
- **合并门**：`apps/code_review_pipeline/merge_state.py:25-43` 8 态、`:46-53` 7 动作、`:57-95` 合法转移（终态无动作）；`apps/code_review_pipeline/merge_executor.py:75-160` 以 `head_sha` 作乐观锁执行合并；飞书回调 `app/routes/feishu.py:806-895`；GitHub 评论门 `apps/code_review_pipeline/merge_comment_approval.py:100-160` 要求白名单 login + 正文精确 `APPROVE <bundle_hash>` + hash 绑定（`:19-24,128-143`）；Web 合并门 `app/routes/product_surface.py:643`。
- **配置落点（只读键名，不读/不打印值）**：`app/config.py:114-127` `HITL_APPROVER_IDS` / `HITL_WEB_APPROVER_TOKEN` / `HITL_WEB_APPROVER_LABEL`；`:378-380` `FEISHU_OPERATOR_OPEN_ID`；`:422-426` `GITHUB_APPROVER_LOGINS`；`:433` `GATEWAY_ALLOW_INSECURE`；`:269` `CHANGE_AGENT_PUSH_ENABLED`。
- **面板与写端点鉴权**：`app/middleware/auth.py:25-35` provider-verified `/webhook/github/` 精确前缀、`/dashboard` Basic 前缀，`:116-146` dispatch；`:47+` `approver_gate_error()` 的三态 fail-closed（白名单非空只放行名单；空白名单无 insecure 一律拒绝）。

---

## 3. 交付物与判定

> 必走验收链路：三件中第 2、3 件会新增/扩展 API 或页面呈现，按全局规则「拿不准按高一档」处理；第 1 件单独是纯文档，但本批合并成一个契约统一裁决。

- **交付物**：冻结后的 `plans/b22-warden-agent-surface.md`（本文件由 Cc/owner 维护，Implementer 不得改）+ 按 §4 的实现 diff + 按 §6 重跑的 Verifier 证据包。
- **流程**：owner 书面回答 §10 → Cc 冻结 v1.0 → 独立 worktree 派 Implementer → 全新会话 `verifier` 按 §6 亲自重跑 → 人审四问（叙述真实性 / 任务入口边界 / 数据脱敏与审批边界 / 回退路径）→ owner 书面签收后才允许 commit/开 PR/合并。
- **实现顺序**：第一件（文档）→ 第三件（只读时间线）→ 第二件（CLI demo，复用同一套步骤展示口径）；前一件未验收不得开始后一件。

---

## 4. Allowed paths（窄范围预列，冻结时按 §10 裁决收敛）

> 除下列路径外不得改/增。新增文件只在列出的位置；不得顺手重构；不得改 gold / 阈值 / 分母 / 既有断言。「窄范围预列」意味着即使用于同步数字或状态，也只许改那一处字面量，不许夹带别的改动。

### 4.1 契约与证据文档（Cc/owner 维护）

- `plans/b22-warden-agent-surface.md`（本文件）
- `docs/acceptance/b22-warden-agent-surface-*/`（新增证据目录：`report.json` / `report.md` / `summary.txt` / 必要时截图；不得含 token、口令、`.env` 内容或生产数据整份副本）
- `scripts/b22_warden_verify.py`（新增证据卡脚本；若 owner 在 §10 裁决不要求 AC9，冻结时可从 §4 与 §5/§6 一并删除）

### 4.2 第一件：零开发改叙述

- `README.md` —— **仅首段/首屏**：`README.md:1-11`（hero alt `:3`、标题 `:5`、副标题 `:7`、第一句 `:9`、停用词说明 `:11`）。目标顺序：`输入仓库任务 → Agent 在隔离工作区读代码/改代码/跑验证 → 产出带证据的 PR → 人审批合并`；治理/审计/门禁整体降到第二段（现 `:63-68` 的 IMPORTANT 块与 `:73` 的详细定位可保留，只做位置/引语衔接）。
- `delivery/定位与减法清单.md` —— 仓库内同源硬规则（`:9`）要求与 README 同步；只改首屏一句话定位/对外一句话（`:27-46` 的相关句），保留其余减法清单不变。
- **窄范围预列，只许同步数字/状态**：`README.md:17`、`:358`、`:475`（ADR 计数与范围，45 份含 adr-046；改时必须附 `ls docs/adr/adr-*.md | wc -l` 实测），`README.md:320`、`:329`（审批中心「唯一写动作 abandon」改为三个 POST 白名单 push/merge/abandon，以 `tests/unit/test_dashboard_product_surface.py:769-778` 为准）；`README.md:3` 的 hero alt 若与新首句冲突只许替换该句。
- **明确禁止**：不改 `README.md:13,15` badge 行、`:19-28` 导航锚点、`:32-52` 上手/demo 命令段、`:87-100` 证据索引表、`:103-120` 历史 trace，以及任何测试/CI/依赖文件。简历是仓库外材料，本批不代改；owner 自行按同一口径改简历首段。

### 4.3 第二件：最薄可演示任务入口

- **默认（Q2-A + Q3-A 已裁决）**：新增 `scripts/b22_warden_task_demo.py` —— 零网络/零 token 或 mock LLM 的演示入口，接受一个任务描述参数，逐步打印「读文件 / 改文件 / 跑验证 / 卡在人批」四段；使用脚本化 mock LLM 驱动**真实工具集**（`app/agents/workspace_tools.py` 的 read_file/replace_in_file/run_tests 等，参考 `tests/unit/test_delivery_production_agent.py:26-68` 的 FakeImplementerLLM），输出必须标注「脚本化演示，非真实模型决策」；数据源优先复用 `scripts/run_change_demo.py` 的临时仓库姿势（`scripts/run_change_demo.py:51-64`）与 `apps/code_review_pipeline/delivery/models.py` 的 step 结构，**不改 delivery 领域层**。
- 可新增 `tests/unit/test_b22_warden_task_demo.py`（只新增，不改既有测试文件）。
- **窄范围预列（仅当 §10 改选 CLI/HTTP 真入口时，经 owner 书面扩面才允许）**：`app/cli.py`（只加一个新子命令及其 parser，不动现有 `delivery run` / `demo` / `collab` 行为）；若选 HTTP，则另需新路由文件 + `app/main.py` 只做 router 注册 + 新 schema，并**另立契约重走写端点链路**，本草案不预列。
- **明确禁止**：`apps/code_review_pipeline/**`、`app/agents/**`、`app/config.py`、`app/main.py`（除非 Q2/Q3 扩面）、`app/routes/**`（除非 Q2 选 HTTP 且另立契约）、`.github/**`、`pyproject.toml`、`uv.lock`、`.env.template`、任何既有脚本。

### 4.4 第三件：过程可见性（复用已落盘素材）

- `app/services/product_surface.py` —— **只扩展** `_timeline()`（`:429-506`）与 `build_run_detail()`（`:529-566`）的返回字段：把 `attempts[].steps`（`tool / arguments / observation / outcome / elapsed_ms`）映射成工具调用清单，并把 `delivery_lifecycle` 审计事件（经 `app/services/approval_metrics.py` 的只读读取函数）合成「任务/规划→工具调用→验证→审批」四段；缺时间的一律沿用现有 `at_source="时间未记录（Run Record 无逐条工具调用时间）"` 语义，不编造时间戳；「开 PR」列为受治管线步骤并明确标注「非模型工具调用」。
- `app/rendering/product_html.py` —— **只扩展** `run_detail_page()`（`:296-349`）的工具调用表与 `_timeline_block()`（`:275-294`）的类别列；`example` 值一律 `app.redact` 后再 `esc`。
- `app/schemas/product_surface.py` —— 只给 `RunDetailResponse` / `TimelineEntry` 加可选字段（向后兼容），不删不改既有字段语义。
- 可新增 `tests/unit/test_b22_process_visibility.py`（只新增）。
- **窄范围预列，只许读、不许改**：`tests/unit/test_dashboard_product_surface.py`（`:258,277` 钉住 `window.setInterval(` 恰好 1 次；`:597,638,769` 钉住 GET-only 与三条 POST 白名单）、`tests/unit/test_dashboard_static_js.py`、`app/static/dashboard.js`（若必须展示实时刷新，只用 `setTimeout` 递归且**不新增 `window.setInterval(` 字面量**、不破坏逐字钉住的既有字符串）、`app/static/chat.js`。
- **明确禁止**：`app/services/approval_metrics.py`（W-P1 冻结口径）、`app/routes/product_surface.py`（W-P2 冻结三条写端点）、`apps/code_review_pipeline/**`、`app/audit/**`、`app/middleware/auth.py`、`plans/w-p1-approval-center.md`、`plans/w-p2-approval-execution.md`、`docs/adr/**`、任何既有测试断言。

---

## 5. Acceptance criteria（编号、可机器核查；冻结时按 §10 结果收敛）

| AC | 判据 | 证据出处 | 证据命令 |
|---|---|---|---|
| AC1 | README 首屏按「输入任务 → 隔离工作区读/改/验证 → 带证据 PR → 人审批合并」顺序成句；此前的定位/治理措辞整体移到第二段；hero alt 与新首句不矛盾。 | `README.md:1-11`；本文件 §2.1 | `python -c "from pathlib import Path; t=Path('README.md').read_text(encoding='utf-8'); ..."`：断言四段关键短语均在前 30 行内且按序出现（`index` 递增），且 `README.md:63-68` 的「这不是网关」块仍在文件中（未被删除）。 |
| AC2 | badge 行 `:13,15` 逐字不变；导航锚点 `:19-28` 逐字不变；`:17,358,475` 若同步数字必须与 `ls docs/adr/adr-*.md \| wc -l` 一致；未同步则三行逐字不变。 | `README.md:13,15,17,19-28,358,475` | `git diff -- README.md` 人工逐行核对 + `ls docs/adr/adr-*.md \| wc -l`；冻结时把该数字写死进断言。 |
| AC3 | 任务入口 demo 一条命令可跑；使用脚本化 mock LLM 驱动真实工具集；输出含四个阶段标记与「脚本化演示，非真实模型决策」，`读文件`/`改文件`两类工具名与 `run_tests` 验证结果来自真实 step 结构；人批阶段打印「等待人工审批，未执行推送」类提示且不触碰远端。 | `scripts/b22_warden_task_demo.py`（新增）；`apps/code_review_pipeline/delivery/models.py:86-105,140-157`；`app/agents/workspace_tools.py:735-883`；`tests/unit/test_delivery_production_agent.py:26-68` | `uv run python scripts/b22_warden_task_demo.py --goal "..." --out <tmpdir>` 退出码 0；`grep -E "read_file|write_file|replace_in_file|run_tests|等待人工审批|脚本化演示"` 命中全部；断言无网络/无 GitHub 写（脚本内注入 fake client）。 |
| AC4 | demo 不引入新生产依赖；`pyproject.toml`、`uv.lock` 零改动；不改 delivery 状态机、审批门、CLI 既有命令。 | `git diff --name-only` | `git diff --name-only -- pyproject.toml uv.lock apps/code_review_pipeline app/cli.py app/config.py` 输出为空。 |
| AC5 | `GET /dashboard/api/product/runs/{run_id}` 对含 `attempts[].steps` 的 fixture 返回：时间线含四段类别、工具调用清单含 `tool/arguments/observation/outcome/elapsed_ms` 映射字段；无 step 时返回空清单 + 现有「未记录/未采集」语义，不造数据。 | `app/services/product_surface.py:429-506,529-566`；`app/rendering/product_html.py:275-294,296-349`；`app/schemas/product_surface.py:112-114` | `uv run python -m pytest tests/unit/test_b22_process_visibility.py -q`（新增测试用 `tests/unit/test_dashboard_product_surface.py:47-55` 的 `run_dir` fixture 姿势种子化 run JSON）。 |
| AC6 | 展示层对 observation 走 `app.redact`：包含 token 形态字符串的 step 在 API/HTML 中不可见原文；既有审计链与 run JSON 文件字节未被修改。 | `app/audit/models.py:51-57`（唯一序列化出口的 redact 语义）；`apps/code_review_pipeline/delivery/run_store.py:119-121`（原始落盘） | 新增测试注入形如凭据的字符串并断言输出不含该串；`git status --short` / fixture 目录前后哈希一致。 |
| AC7 | 如实现刷新交互：`app/static/dashboard.js` 中 `window.setInterval(` 计数仍为 1；未引入 SSE/`EventSource`/`StreamingResponse`；无外部 CDN。 | `tests/unit/test_dashboard_product_surface.py:258,277`；`plans/b14-wd-cited-answers.md:44,110` | `python -c "from pathlib import Path; ...count('window.setInterval(')"` = 1；`grep -rniE 'text/event-stream\|EventSource\|StreamingResponse' app/` 无命中（不新增）。 |
| AC8 | 全量回归零失败；新增/改动仅限 §4；证据包绑定 HEAD SHA + `git status --short`。 | §6 | `uv run python -m pytest tests/unit -q`、`uv run python -m ruff check app tests`、`node --check app/static/dashboard.js`、`git diff --check` 全绿；`git rev-parse HEAD` 与 `git status --short` 写入报告。 |
| AC9 | 一份证据卡可复跑，含三件各自的判据级 got/expected 与「自评/实测」区分；`docs/acceptance/**` 的历史自评数字不得直接当本批证据。 | `scripts/verify_approval_execution.py:1-16,93-129`（证据卡模式先例） | `uv run python scripts/b22_warden_verify.py --out docs/acceptance/b22-warden-agent-surface-<stamp>` 退出 0（新脚本需列入 §4.1 的可新增清单，冻结时确认）。 |

---

## 6. Verification commands（冻结后由 Verifier 亲自重跑）

```powershell
# 0) 基线与变更面
git rev-parse HEAD
git rev-parse origin/main
git status --short
git diff --name-only
git diff --name-only -- pyproject.toml uv.lock app/config.py app/cli.py apps/ app/routes/ app/audit/ app/middleware/ tests/

# 1) 第一件：README 措辞/顺序与窄范围
python -c "from pathlib import Path; t=Path('README.md').read_text(encoding='utf-8'); print(t[:600])"
# 冻结时替换为逐字断言脚本（四段顺序 + badge/nav 逐字不变）
ls docs/adr/adr-*.md | wc -l

# 2) 第二件：任务入口冒烟（零网络、临时目录）
uv run python scripts/b22_warden_task_demo.py --goal "fix add() in calc.py" --out "$env:TEMP\b22-demo"
# 断言输出含 read_file / write_file|replace_in_file / run_tests / 等待人工审批

# 3) 第三件：数据面与时间线断言
uv run python -m pytest tests/unit/test_b22_process_visibility.py -q
uv run python -m pytest tests/unit/test_dashboard_product_surface.py tests/unit/test_dashboard_static_js.py -q
python -c "from pathlib import Path; js=Path('app/static/dashboard.js').read_text(encoding='utf-8'); assert js.count('window.setInterval(')==1"
grep -rniE 'text/event-stream|EventSource|StreamingResponse' app/

# 4) 全量门禁与证据卡
uv run python -m pytest tests/unit -q
uv run python -m ruff check app tests
node --check app/static/dashboard.js
node --check app/static/chat.js
git diff --check
uv lock --check
uv run python scripts/b22_warden_verify.py --out "docs/acceptance/b22-warden-agent-surface-$(Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ')"
```

> 若远端 main 已前进到 `9782d191`，冻结前还需：`gh api repos/shing26/moa-gateway/contents/README.md?ref=main` 与本地 `README.md` 对比三件涉及段落；否则不得声明「基于最新 main」。

---

## 7. Forbidden（任一发生即验收失败）

1. 改/删/弱化任何既有测试断言、阈值、分母、超时、CI 配置、lint/typecheck 设置；`window.setInterval(` 计数从 1 变成其他值。
2. 改既有 ADR 结论、gold set、评测阈值，或把 `docs/acceptance/**` 的自评数字当实测证据。
3. 改 delivery 状态机（`apps/code_review_pipeline/delivery/state.py`）、审批判定（`approval_port.py` / `feishu_approval.py` / `app/routes/feishu.py` / `merge_executor.py` / `merge_comment_approval.py`）、鉴权 middleware、W-P1/W-P2 的冻结口径与三条 POST 白名单。
4. 把 `AgentStep.observation` 原文（可能含凭据形态文本）直接渲染到页面/日志/证据卡；不读/不写/不打印 `.env` 的值（可列键名）。
5. 编造任务执行步骤、工具调用、验证结果、审批记录、时间戳或截图；无数据时必须写「未记录/未采集」。
6. Implementer 自宣通过；无独立 Verifier 重跑 §6、无人审四问与 owner 书面签收就 commit/push/开 PR/合并。
7. 新增生产依赖、外部 CDN、SSE 传输，或把冻结实验线（`collab` / `bench`）当产品入口。
8. 本批只读勘察阶段改任何既有文件、commit、push、merge、停起 infra（已完成：未发生）。

---

## 8. 证据与自评边界

- 本草案的 `file:line` 是勘察 worker 在 HEAD `af8ab978` 上亲自读取的结果；行号可能随远端 `9782d191` 漂移，冻结前必须复核。
- `plans/w-p2-approval-execution.md` 对 Web 审批 channel 硬编码的描述属于**该契约的自评口径**，本轮只核对了 `feishu_approval.py:419-431` 与 `flow.py:421-432` 的字段流，没有重跑 W-P2 验收；不得把其证据卡数字当本批实测。
- `README.md:9,17` 的「S0 已实现 / 44 份 ADR」是仓库自述，ADR 计数经 `ls docs/adr/adr-*.md | wc -l` 实测为 45（见 §2.1）；其余数字（23 gold / 10 节点 / 4 演示 / 6 维）本轮**未重算**，冻结时若写入 README 须先给复现命令。

---

## 9. 人审四问（冻结后由 owner 回答并留痕）

1. 叙述真实性：新首句的四步是否每一步都能在 §2.2 的记录结构里找到对应字段？
2. 任务入口边界：demo 是否零网络、零远端写，且不会让人误以为已完成真实交付？
3. 数据边界：工具 observation 的脱敏与人审批门是否被保持，页面是否如实标注「未记录」？
4. 回退路径：若叙事/演示/时间线任一件验收失败，能否单独回滚该文件组而不影响其余两件？

---

## 10. Owner 决策问题（≤5，每个 ≥2 候选 + 推荐 + 理由；不得代答）

**Q1 — 文案落点**：第一件的首段改在哪里？
- A（推荐）：只改 `README.md:1-11` 首屏，治理内容整体降到第二段；简历由 owner 按同一口径自行改（仓库外，不由本批代改）。
- B：README 之外新建 `DEMO.md` 专讲任务闭环，README 首屏只加一行链接。
- 推荐理由：owner 原话是「README/简历首段改成任务闭环」，首屏是最短路径；新建文档会变成「又一个要维护的入口」，且面试者通常只读 README 首屏。

**Q2 — 入口形态**：第二件的「最薄入口」是什么？
- A（推荐）：新增 CLI 演示脚本 `scripts/b22_warden_task_demo.py`，接 `--goal`，零网络/mock，逐步打印四段。
- B：新增 HTTP `POST /api/v1/...` 接受任务描述并由后台启动 DeliveryRun（写端点 + 鉴权 + 新契约，高一档链路）。
- C：只复用现有 `python -m app.cli delivery run`，不改代码，补一份「怎么填参数」的说明。
- 推荐理由：A 最薄、无远端写、能稳定演示；B 要新增写端点与身份模型且会碰 W-P2 冻结面；C 不满足「输入任务描述」和「实时每步」的体验。

**Q3 — 本批是否真的实现入口**：第二件做到哪一层？
- A（推荐）：只做可运行 demo（临时仓库 + mock step），打印真实 step 结构，但不创建真实 PR/不推送。
- B：接真实 `CHANGE_AGENT_PUSH_ENABLED=1` + GitHub token 跑一单完整交付，产出真 PR。
- 推荐理由：A 零依赖、可复跑、可写进简历而不暴露凭据；B 需要真人审批与生产权限，演示风险与成本都高，且与「最薄可演示」不符。若选 B，必须另立契约并扩 §4。

**Q4 — 时间线渲染方式**：第三件怎么呈现？
- A（推荐）：扩展现有 `/dashboard/product/runs/{run_id}` 服务端渲染，从 run JSON + 审计按只读方式拼四段与工具清单，不改 JS。
- B：新增独立 `/dashboard/product/timeline` 页面。
- C：运行时 SSE/前端轮询实现「真·实时」逐秒刷新。
- 推荐理由：A 复用 `_timeline()` 与 `run_detail_page()`，素材已齐，零新增传输与零 pinned JS 风险；B 多一个导航与空态；C 仓库无 SSE 先例、且 `window.setInterval` 被测试钉死，代价最高。

**Q5 — 审批门口径**：演示里的「卡在哪等人批」如何呈现？
- A（推荐）：只展示现有门（推送审批 + 合并审批）的名称/状态/来源，演示在等待处停下并写明「未执行推送/合并」，不新增或绕过任何门。
- B：demo 内嵌一个假审批按钮，点击后继续后续步骤（仅在临时数据上模拟）。
- C：调用现有 Web 审批端点真写 decision（W-P2 通道）。
- 推荐理由：A 与 §2.4 的真实门一一对应、演示不越权；B 容易让观众误以为审批已生效；C 会把只读演示变成写路径，必须另立契约。

> **owner 书面答复后冻结 v1.0。** 冻结时把 §4 的候选路径收敛为唯一集合、把 §5 的 AC 按 Q1–Q5 的裁决改写为无歧义判据，并在文首记录裁决日期与 owner 消息出处；在此之前本文件只是草案，Implementer 不得依据它动工。
