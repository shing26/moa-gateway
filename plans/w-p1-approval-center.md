# W-P1 契约草案：审批与交付运营中心（Approval & Delivery Operations Center）

> **状态：已冻结 v1.0（2026-12-10）。** owner 已确认 §10 的 Q1–Q5（全部取 A）。Implementer 按本契约实现；未经 Cc/owner 重新冻结，不得改口径、路径或 AC。
> **基线：** `D:/orca/workspaces/moa-gateway/sheepshead` @ `571f4a05742f568c864fe606fa66255080050b04`（分支 `shing26/sheepshead`，`git status --short` 为空）。
> **判定：** 必走验收链路（新增产品面、新增写端点、涉及鉴权与审计，按高一档处理）。
> **冻结权：** owner 确认产品范围、Cc 按第 10 节冻结技术口径；Implementer 不得改本契约。冻结后任何口径、路径或 AC 变更必须追加第 11 节修订行。
> **证据边界：** 本文所有「有/没有」均给出 `file:line` 或实测命令；查不到的写「未找到，需 owner 确认」。不含密钥、口令、token 或 `.env` 内容。

---

## 1. 一句话

在现有只读产品面之上，把 `/dashboard/product/approvals` 做成**审批与交付运营中心**：用真实 `DeliveryRun` 快照与审计事件，按冻结口径展示审批需求、结果、时延与交付运行台账，并提供唯一的写动作——对**无活进程持有**的可放弃运行执行 `abandon`（本地终态、不碰远端、复用既有领域服务），让「看得到」变成「处理得掉」。

> **命名说明：** 主候选原名「审批中心 + 交付队列」。勘察后确认**交付域没有队列**：`DeliveryRun` 由 CLI/Webhook 同步创建并在每仓库一把锁下同步执行（`app/cli.py:473-534`、`apps/code_review_pipeline/delivery/abandon.py:187-205`），ADR-031 明确「不新增队列」（`docs/adr/adr-031-governed-repository-delivery-agent.md` 决策 8）。因此本契约保留「审批中心」，把「交付队列」替换为真实存在的**交付运行台账**（run ledger）；不发明 enqueue/排队语义。

---

## 2. 背景与范围

### 2.1 为什么现在做

Warden 的后端与 dogfood 证据是三个项目里最强的，但管理面仍停在「只读展示」：

- 产品面已有四个真实只读页：审批队列、DeliveryRun、证据链、PR/CI（`app/routes/product_surface.py:37-129`、`app/rendering/product_html.py:70-438`）。数据来自真实的 run 快照、审计链与推送审批侧车，缺字段如实返回 `未记录/未采集`（`app/services/product_surface.py:1-12`）。
- 但它**不能处理任何事**：路由全部是 GET，服务文档明确写着「本批不含任何写审批动作」（`app/routes/product_surface.py:1-6`）；审批队列里没有批准/拒绝/关闭动作，只有详情与外部 PR 链接（`app/rendering/product_html.py:70-121`）。
- 真实数据里积压的不是「待审批卡片」，而是**已终结但无人收口**的运行：全量 242 条 run 中 **231 条**处于 `abandoned 76 / needs_human 50 / budget_exhausted 45 / rejected 38 / failed 22`（剩余 11 条 `merged`），其中 `abandoned` 76 条、`approval_timed_out` 28 条（见 §2.7；Cc 复核时重算为 231，草案 v1 的「193」为口径笔误）。看得到、关不掉，是当前最具体的运营缺口。
- 审批历史与口径散落在审计 JSONL 里：`awaiting_push_approval` 69 次、`approved` 14 次、`approval_rejected` 6 次、`stale_push_approval_expired` 28 次（全量）。这些数字没有产品面，也没有冻结口径；不同人用不同窗口会得出不同结论。

因此本期不是「再加一个图表」，而是：**把审批与交付的运营事实变成可信、可操作、可复核的产品面**。

### 2.2 技术栈、模块与部署形态

| 项 | 事实 | 证据 |
| --- | --- | --- |
| 语言/框架 | Python 3.12、FastAPI、Starlette 中间件、Uvicorn | `pyproject.toml:1-24`、`app/main.py:1-110` |
| 启动 | `python -m app --port 8081`（Windows 需 Selector 事件循环）；容器内 `uvicorn app.main:app` | `app/__main__.py:1-60`、`Dockerfile`、`README.md:300-320` |
| CLI | `python -m app.cli`，`delivery run/view/stats/resume/abandon/preflight/ci-triage/digest/reconcile` | `app/cli.py:1186-1285` |
| 存储 | Redis（HITL/flag/队列）、Postgres+pgvector（合并记录/检索）、本地 JSONL（审计、run 快照、侧车） | `docker-compose.dev.yml:1-60`、`app/config.py:313-316,467` |
| 模块边界 | `app/router` 意图路由、`app/agents` 专家、`app/orchestration` LangGraph、`app/guard` 三态裁决、`app/audit` WAL、`apps/code_review_pipeline/delivery` 交付域 | `README.md:336-362` |
| 交付出入口 | CLI 同步执行；Webhook 只处理 issue/PR 事件并发通知卡，不创建 DeliveryRun | `app/cli.py:473-534`、`app/routes/github_delivery.py:149-621` |

### 2.3 现有管理面：哪些是真数据，哪些是 mock / 设计稿

**页面与接口**

- 维护者页：概览、实验台、知识库、会话、测试台、请求日志、安全合规、运维、对话（`app/rendering/dashboard_html.py:29-39`）。
- 产品任务页：审批队列、DeliveryRun、证据链、PR/CI（`app/rendering/dashboard_html.py:41-48`），路由在 `/dashboard/product/*`（`app/routes/product_surface.py:68-129`）。
- 鉴权：`/dashboard` 前缀统一走 Basic 单账号 `admin`，口令来自 `DASHBOARD_PASSWORD`；未配置且非 insecure 时 fail-closed 401（`app/middleware/auth.py:35,120-156`、`app/config.py:430-433`）。

**真实 vs mock / 设计稿**

| 面 | 数据真实性 | 证据 |
| --- | --- | --- |
| 审批队列 | **真**：读 run 快照 + `.push-approvals` 侧车；空队列显示「暂无待审批运行」 | `app/services/product_surface.py:252-292`、`app/rendering/product_html.py:70-121` |
| DeliveryRun 列表/详情 | **真**：run 快照字段、验证命令/退出码、merge transitions 时间线 | `app/services/product_surface.py:295-457` |
| 证据链 | **真**：`verify_audit_dir` 校验审计链；无文件时「未采集」 | `app/services/product_surface.py:468-520`、`app/audit/wal.py` |
| PR/CI | **真但不实时**：只读 run 快照里的 push/merge 字段，不调用 GitHub；缺字段写「未采集/未记录」 | `app/services/product_surface.py:523-565` |
| 概览/安全/运维 | 真实读 health、审计、Redis flags；限流器诚实标记 `wired:false` | `app/routes/dashboard.py:283-301`、`app/services/audit_stats.py:138-163` |
| 测试台 | **仍是演示默认值**：`hello` / `dash-test` / `admin` | `app/rendering/dashboard_html.py:462-466`、`app/static/dashboard.js:553-554` |
| 设计稿 | `design-preview/` 的 3 视图（可信度总览/事件台/状态库）**未实现**；同目录 `ui-screenshots/` 是已实现产品面的真实截图 | `design-preview/HANDOFF.md:1-4,24-32`、`README.md:327` |

> **在途文档冲突：** `README.md:327` 仍写「仅设计稿，实现未开始」，与 2026-12-01 已实现的产品面不符。未合并分支 `docs/readme-refresh-2026-12` 的 `7506098` 已修正该段与访问入口（`git show 7506098 -- README.md`）。本契约**不改 README**，避免与在途分支冲突。

### 2.4 审批与交付域：数据模型、状态机、API、权限、审计、幂等

**数据模型与状态机**

- `DeliveryRun` 快照字段：`run_id/trace_id/request/state/attempts/verification/verifier_verdicts/bundle/push/merge/usage/failure/started_at/updated_at`（`apps/code_review_pipeline/delivery/models.py:297-338`）。
- 16 态状态机，转换表在 `apps/code_review_pipeline/delivery/state.py:5-88`；审批相关的两个挂起态是 `ready_for_push_approval` 与 `awaiting_merge_approval`（`models.py:236-239`）。
- 失败码 16 个，含 `approval_rejected`、`approval_timed_out`、`push_failed`、`ci_failed`、`merge_*`（`models.py:249-264`）；`abandoned` 既是状态也是失败码（`models.py:264`）。
- Run 快照落盘：`<DELIVERY_RUN_RECORD_DIR>/<run_id>.json`，原子写；目录默认 `data/delivery-runs`（`run_store.py:100-123`、`app/config.py:313-316`）。

**审批链路（两条，均不在 Dashboard 内）**

1. **推送审批**：`DeliveryFlow` 进入 `ready_for_push_approval` → `approval.request(run_id, bundle)`：
   - 终端通道：`TerminalPushApprovalPort`，要求 TTY、输入 `APPROVE`、approver ≠ token 主人、白名单/insecure 三态（`apps/code_review_pipeline/delivery/approval_port.py:16-113`）。
   - 飞书通道：`FeishuPushApprovalPort` 写 Redis `HitlRequest` + `.push-approvals/<hitl_id>.json` 侧车，轮询跨进程 decision key（`apps/code_review_pipeline/delivery/feishu_approval.py:193-430`、`push_approval_registry.py:26-129`）。
   - 批准后校验 `run_id/trace_id/bundle_hash` 与冻结 bundle 一致才进入 `pushing`；不一致落 `NEEDS_HUMAN`（`flow.py:385-417`）。
2. **合并审批**：PR 创建后登记 `MergeRecord`，CI 绿 → `awaiting_approval` → 飞书卡片或 GitHub 评论批准 → `MergeExecutor.execute`（`apps/code_review_pipeline/merge_state.py:20-50`、`app/routes/feishu.py:806-895`、`app/routes/webhook.py:278`）。
   - head-SHA 乐观锁；CI 变红会作废待批（`merge_state.py:57-80`）；合并结果回写 run 快照（`run_store.py:176-253`）。

**「交付队列」是否存在**

- **不存在。** 交付没有 enqueue/出队/请求排队；CLI 同步执行，每仓库一把进程锁（`app/cli.py:440-557`、`retry.py:191-215`、`abandon.py:187-205`）。
- `app/worker.py` 的 `TaskQueue` 是 PR **审查任务**的 Redis 队列（`app/worker.py:1-30,46-116`），不是交付队列。
- ADR-031 决策 8 明确「不新增队列」（`docs/adr/adr-031-governed-repository-delivery-agent.md`）。本期不推翻该决策。
- 同一决策还写「不新增 dashboard」：本期**不新增**导航项或独立页，只在既有 `/dashboard/product/*` 上扩展（见 §3.2）；ADR-045 需记录该边界，避免与 ADR-031 冲突。

**权限与审计**

- Dashboard 只有 Basic 单账号；审批人身份另有四套来源：飞书 `HITL_APPROVER_IDS`、终端 `GITHUB_APPROVER_LOGINS`、Web 对话 `HITL_WEB_APPROVER_TOKEN`（`app/routes/chat.py:117-170`）、飞书 operator `FEISHU_OPERATOR_OPEN_ID`（`app/services/product_surface.py:202-220`）。
- 审计是哈希链 WAL（`prev_hash/entry_hash`），扁平 JSONL；交付生命周期事件由 `WalDeliveryAudit` 写 `run_id/from_state/to_state/bundle_hash`（`apps/code_review_pipeline/delivery/audit.py:11-38`、`app/audit/models.py:41-80`）。
- `approved` 事件在新版本带 `approver/channel/identity_verified/operator_login/gate`；旧事件没有这些字段（实测：2026-11-19 的 `approved` 有，2026-11-04 的没有）。产品面必须显示「未记录」，不能推断。

**幂等与并发（现有资产，可直接复用）**

- 推送审批：`pop_hitl` 原子认领，重复点击/并发回调只有一个生效（`README.md:161`、`app/routes/webhook.py:88-100`）。
- 放弃运行：`abandon_run` 在每仓库锁下执行；已 `abandoned` 返回 `already=True`；`merging/merged/rejected` 拒绝；有 PR 时先 `supersede` 合并记录再写 run；审计失败不回滚记录（`abandon.py:142-322`）。

### 2.5 身份与多租户

- **无多租户。** 全仓只有 Basic 单账号 `admin`；没有租户 ID、角色或能力模型（`app/middleware/auth.py:35,148-156`）。唯一的租户字样在飞书 tenant access token（`app/channels/feishu_auth.py:22-47`），不是业务租户。
- 因此本期产品面是**部署级**，所有数字不带租户维度；契约不得声称 per-tenant。

### 2.6 证据与门禁

| 项 | 现状 | 证据 |
| --- | --- | --- |
| CI 主链 | `pytest tests/unit -v` → `ruff check .` → 防源码补丁 → bandit → eval offline → 红队 → 导入自检 | `.github/workflows/ci.yml:20-63` |
| 集成链 | 独立 job 起真 PG/Redis 跑 `tests/integration`，**不进 required checks** | `.github/workflows/ci.yml:71-110` |
| 测试规模 | 实测 `pytest --collect-only -q`：全 `tests/` **2863** collected、`tests/unit` **2809**；212 个 `test_*.py`（其中 unit 202） | 实测（2026-12-09，`D:/HermesData/moa-gateway/.venv`，Cc 复核） |
| 文档真值门禁 | **未找到**：仓库没有 `verify_doc_truth.py` / `gen_status.py` / `check_doc_links.py` / 覆盖率地板脚本 | `find`/`grep` 无命中；`scripts/` 列表 |
| 计数口径 | README 明确不固化易漂移的测试数（`README.md:173`） | 同上 |
| 发布门禁 | Docker 仅在 tag 或手动勾选时构建，不推送 | `.github/workflows/ci.yml:112-136` |

> 结论：本仓库的验收主要靠 pytest/ruff/bandit/红队与独立 Verifier，不靠文档计数门禁。契约的 Verification 必须落在这些真实门禁上，不能虚构覆盖率地板。

### 2.7 实测读数（只读勘察，2026-12-09）

**数据快照（部署主检出，不是本 worktree）**

- Run 快照目录：`D:/HermesData/moa-gateway/data/delivery-runs`，242 个 `*.json`，69.5 MB，0 个不可解析。
- 审计目录：`D:/HermesData/moa-gateway/logs`，41 个 `audit-*.jsonl`，3126 行；最后事件 `2026-11-27T19:34:22Z`。
- 最后 run 更新：`2026-11-28T16:36:29Z`。**数据已约 11 天未更新**；默认 7d 窗口读数会是 0，这是真实事实，不是故障。

**全量（242 条 run）**

| 指标 | 读数 |
| --- | --- |
| 状态 | `abandoned 76`、`needs_human 50`、`budget_exhausted 45`、`rejected 38`、`failed 22`、`merged 11`；`ready_for_push_approval` / `awaiting_merge_approval` / 在途 = **0** |
| 失败码 | `abandoned 76`、`infra_error 46`、`approval_timed_out 28`、`verify_failed 24`、`approval_rejected 10`、`push_failed 2`、`no_changes 2` |
| 链路覆盖 | 有 verification 117、有 push 24、有 merge 13、merged 11 |
| 来源/续跑 | `origin=issue 145`、`manual 97`；`source_ref=retry:*` 仅 1 条 |
| 成功率（merged / (merged+failed终态)，排除 abandoned） | `11 / 166 = 6.6%` |
| 解析成本 | 242 个 run JSON **0.63 s**；41 个审计文件 **0.03 s** |

**30d 窗口（2026-11-09 → 2026-12-09，按 run `started_at`）**

| 指标 | 读数 |
| --- | --- |
| Runs | 184；`abandoned 73`、`needs_human 44`、`rejected 30`、`budget_exhausted 23`、`failed 9`、`merged 5`；在途 0 |
| 失败码 | `infra_error 31`、`verify_failed 21`、`approval_timed_out 22`、`approval_rejected 8`、`no_changes 1`、`abandoned 73` |
| 成功率 | `5 / 111 = 4.5%` |
| 推送审批 cohort（请求时间在窗口内） | 请求 51；人工批准 5；人工拒绝 4；过期清理 22；未决 20 |
| 放行率（approved / (approved+rejected)） | `5/9 = 55.6%` |
| 过期率（expired / requests） | `22/51 = 43.1%` |
| 人工审批时延（request → approve/reject） | p50 **98.2 s**、p90 **36 273.6 s**、样本 9 |
| 合并审批 cohort（`merge.transitions` 的 `awaiting_approval` 起） | 请求 7；批准 7；拒绝 0；未决 0；时延 p50 **326.8 s**、p90 **171 803.2 s**、样本 7 |

**7d 窗口**：0 条 run、0 个审批事件。原因是数据截止 2026-11-28；不是「系统健康」。

**审计覆盖**

- 242 条 run 中 212 条至少有一条审计事件；30 条没有（`abandoned 23`、`rejected 4`、`failed 2`、`merged 1`）。
- 审计事件动作计数（全量）：`created 194`、`start 194`、`verify 134`、`failure 80`、`awaiting_push_approval 69`、`done 56`、`infra_error 46`、`request_approval 32`、`stale_push_approval_expired 28`、`verify_failed 24`、`merge_sync 17`、`approved 14`、`approval_rejected 6`。
- **注意：** `stale_push_approval_expired` 是过期巡检/批量清理的**清扫时间**，不是审批截止时间；实测一条 `approval_timed_out` 的 failure message 写着「stale push approval expired by operator bulk cleanup (age > 7d)」，`updated_at` 比 `started_at` 晚 15 天。把清扫时间当审批时延会得到「14 天」的假数（实测全量 p50 约 1 212 000 s），必须排除。

**可复现探测（只读，stdlib）**

```python
# 只读：不改任何文件。RUN_DIR / LOG_DIR 指向部署实际目录。
import glob, json, os, datetime as dt, collections
run_dir = os.environ["RUN_DIR"]; log_dir = os.environ["LOG_DIR"]
now = dt.datetime.now(dt.timezone.utc); start = now - dt.timedelta(days=30)
states = collections.Counter(); fails = collections.Counter()
for p in glob.glob(os.path.join(run_dir, "*.json")):
    d = json.load(open(p, encoding="utf-8"))
    s = dt.datetime.fromisoformat(d["started_at"])
    if s.tzinfo is None: s = s.replace(tzinfo=dt.timezone.utc)
    if s < start: continue
    states[d["state"]] += 1
    f = d.get("failure") or {}
    if f.get("code"): fails[f["code"]] += 1
print("states", dict(states)); print("fails", dict(fails))
```

### 2.8 与 ShopPilot / OpsShield 契约的一致性

- 两份已冻结契约的共同方法：先写死口径与缺失语义（`null` 不是 0）、只读优先、证据卡一条命令、Allowed paths 精确到文件、AC 可判定、Forbidden 覆盖「不弱化断言/不造假/不关门禁」、风险显式登记、最多 5 个 owner 决策。
- 本文复用该方法，但**不照抄内容**：Warden 没有租户、没有 Prometheus、没有 JVM/前端构建链；它的真实资产是 run 快照、哈希链审计、审批侧车与交付状态机。

---

## 3. 产品设计

### 3.1 用户故事

1. **owner/维护者**：打开审批中心，先看到「数据截止什么时候、来源是否齐全、窗口内有没有样本」，再看到待审批、审批请求/决定/过期/未决、审批时延与交付成功率；所有数字都能展开看定义。
2. **owner/维护者**：看到一条卡在 `needs_human/failed/abandoned/ready_for_push_approval` 的旧运行时，能在同一页**填原因并关闭它**；如果该 run 还有活进程持锁，页面明确拒绝并说明「活进程下不可终结」。
3. **复核者**：跑一条命令，得到真实读数 + 判据级对照，明确哪些是 live、哪些是 fixture；能独立复算关键数字。
4. **审批人**：看到「批准/拒绝在哪里发生」（终端/飞书/GitHub 评论），不会误以为可以在 Web 代批；需要代批时看到明确的边界说明。

### 3.2 页面落点与信息层级

**落点：扩展现有 `/dashboard/product/approvals`（导航名改为「审批中心」），不新建导航项。** DeliveryRun 台账仍在 `/dashboard/product/runs`，只加筛选与只读字段。理由：产品任务已在导航首位（`app/rendering/dashboard_html.py:41-48`），新增独立页会制造第二个入口与重复取数；设计稿的 3 视图不实现（见 §3.6）。

**首屏自上而下**

1. **数据状态条**：`generated_at`、`window`、`data_as_of`（run 最新 `updated_at` 与审计最新事件的较大者）、`run_status` / `audit_status`（`ok/partial/uncollected`）、刷新链接、数据目录（截断显示）。
2. **KPI 带（3 行，窄屏堆叠）**：
   - 第 1 行：待推送审批、待合并审批、在途（live/stale/unknown）。
   - 第 2 行：窗口内审批请求、人工批准、人工拒绝、过期清理、未决。
   - 第 3 行：放行率、审批时延 p50/p90（样本 n）、交付成功率、失败运行数、重试数。
   - 每张卡带「定义」展开：来源、窗口、样本量、缺失语义。
3. **待审批列表**：现有列（Run ID/Repo/状态/Bundle/类型/过期/白名单/自审批/PR）加「存活」列（心跳年龄/`live|stale|unknown`）与「操作」列。
   - `live`：显示「审批在终端/飞书进行，Web 不可代批」，无写按钮。
   - `stale/unknown` 且状态可放弃：显示「关闭并放弃」。
   - `merged/merging/rejected` 或其他不可放弃态：无按钮，显示原因。
4. **审批历史**：窗口内最近 50 条事件（requested/approved/rejected/expired/abandoned），列：时间、Run ID（链接）、类型（推送/合并）、事件、操作者（或「未记录」）、门禁、来源。
5. **口径与边界**：一屏折叠说明——过期是清扫时间、旧事件无操作者、审计可能缺文件、合并记录可能滞后、7d 可能为 0。
6. **页脚**：证据命令、`scripts/verify_approval_center.py`、运行手册（本契约）。

**DeliveryRun 台账页（`/dashboard/product/runs`）增补**

- 查询参数：`state`（逗号分隔）、`failure_code`、`window`（`7d/30d/all`）、`retry_only`。
- 行字段增补：`failure_code`、`retry_of`（`source_ref` 去掉 `retry:`）、`heartbeat_age_s`、`liveness`、`has_audit`。
- 不改变现有 Run 详情页。

### 3.3 空态 / 未采集 / 错误 / 加载

服务端渲染，**没有 loading 态**（页面即为请求期结果）；不要把「加载中」做成假态。

| 产品态 | 触发 | 页面行为 |
| --- | --- | --- |
| `ok` | run/audit 目录可读，窗口内有样本 | 显示数字与样本量 |
| `no_data` | 来源可读，但窗口内 0 条 | 数字显示 **0**（0 是真实值），并写「窗口内无审批事件」；不得写「未采集」 |
| `uncollected` | 目录不存在/为空/不可读 | 数字显示 `—`，写「未采集」+ 路径；不得填 0 |
| `partial` | 部分 run 不可解析、部分 run 无审计、审计文件截止早于窗口 | 数字可显示，但必须带 `coverage` 说明与 `data_as_of` |
| `error` | 未预期异常（非 OSError/JSON 解析） | 独立错误区块：异常类型 + 脱敏消息 + 重试链接；**不得**把错误渲染成空态 |

### 3.4 指标口径（冻结候选，先写死）

所有时间用 **UTC**；窗口 `[start, end)`，`end = generated_at`；`window` 只接受 `7d|30d|all`，其他 400。所有比率分母为 0 时返回 `null`，不返回 0。

**A. 待审（瞬时）**

- `pending.push` = 当前 `state = ready_for_push_approval` 的 run 数。
- `pending.merge` = 当前 `state = awaiting_merge_approval` 的 run 数。
- `pending.total = push + merge`。
- 来源：run 快照。目录不可读 → 三项均为 `null`，`run_status=uncollected`。

**B. 审批请求 cohort（推送）**

- 一个 run 在窗口内有 `action = awaiting_push_approval` 的审计事件 → 计入 `requests`；同一 run 多次进入只计一次（取窗口内第一次）。
- 窗口按**事件时间**；`window=all` 时取全部审计文件。

**C. 审批结果（推送，按 cohort 解析，截止 `generated_at`）**

对每个请求 run，按以下**优先级**解析唯一结果：

1. `approved` 事件 → `approved`；
2. `approval_rejected` 事件 → `rejected`；
3. `stale_push_approval_expired` 事件 → `expired`；
4. run 当前 `state = abandoned` 且 `updated_at >= request_at` → `abandoned`（不是人工审批决定，单列）；
5. run 当前 `failure.code = approval_timed_out` 且无上述事件 → `expired`（历史清扫可能没写事件）；
6. 否则 → `unresolved`（截止时仍无结果；不得猜）。

- `approved + rejected + expired + abandoned + unresolved = requests`（恒等式，AC 可判定）。
- `pass_rate = approved / (approved + rejected)`；分母 0 → `null`。
- `expiry_rate = expired / requests`；分母 0 → `null`。
- **`abandoned` 与 `expired` 都不进放行率分母**；它们不是人工决定。

**D. 审批时延（推送）**

- 仅对 `approved` / `rejected` 的 run 计算：`decision_at - request_at`，单位秒。
- `request_at` = 窗口内第一条 `awaiting_push_approval` 的时间；`decision_at` = 对应 `approved/approval_rejected` 事件时间。
- **排除 `expired` / `abandoned` / `unresolved`**；过期清扫时间不是审批时延。
- 返回 `p50`、`p90`、`samples`；`samples = 0` → 三个值均为 `null`。
- 另返回 `pending_age_seconds`（当前待审从 request 到 now，仅用于待办列表，不混入 p50/p90）。

**E. 合并审批（cohort）**

- 从 run 快照的 `merge.transitions` 取：`to = awaiting_approval` 为请求；其后 `from = awaiting_approval` 且 `action = approve|reject` 为决定；`action = ci_red/supersede/fail` 为作废（单列，不算人工决定）。
- 时延 = 决定时间 − 请求时间；只统计 `approve/reject`；分母 0 → `null`。
- 若 run 没有 `merge` 字段：不参与合并 cohort（不是 0）。
- 来源滞后说明：`merge` 是 run 快照里的同步副本；Postgres 里的 MergeRecord 可能更新。P1 不读 Postgres 做读端点，避免把 Dashboard 变成数据库代理。

**F. 交付运行台账**

- `total_in_window`：`started_at` 在窗口内的 run 数。
- `by_state`：按当前 `state` 计数。
- `success_rate = merged / (merged + failed + budget_exhausted + rejected + needs_human)`；`abandoned` 与在途不进分母；分母 0 → `null`。
- `failure_codes`：窗口内 run 的 `failure.code` 计数（缺 `failure` 不计）。
- `in_flight`：非终态且非挂起态（`preparing/implementing/checking/verifier_review/revising/pushing/waiting_ci/merging`）。
  - `live`：心跳文件存在且 `age <= 3 × DELIVERY_HEARTBEAT_S`（默认 30s → 90s）。
  - `stale`：心跳存在但超时。
  - `unknown`：无心跳文件或不可解析（`read_age_s` 返回 `None`）。
  - **不得**把 `unknown` 当 `live` 或 `dead`。
- `retries.total`：`request.source_ref` 以 `retry:` 开头且 `started_at` 在窗口内；`retries.merged`：其中 `state = merged`。

**G. 审计覆盖**

- `audit_status`：`ok`（窗口内至少一个审计文件且可读）/ `partial`（部分不可读，或最后事件早于窗口结束 24h）/ `uncollected`（无文件/目录不存在）。
- `runs_without_audit`：窗口内 run 中没有匹配 `run_id` 审计事件的条数。
- `audit_last_event_at`：审计最新事件时间；无 → `null`。

### 3.5 最小 API 与写路径语义

**读端点（全部 GET，沿用 `/dashboard` Basic 鉴权）**

1. `GET /dashboard/api/product/ops/summary?window=7d`
   - 返回 §3.4 的全部聚合；字段形状见下。
   - `window` 非法 → 400；来源不可读 → 200 + `status=uncollected`（不让页面 500）。
   - `Cache-Control: no-store`。
2. `GET /dashboard/api/product/ops/approvals?window=7d&limit=50`
   - 审批历史事件列表；`limit` 1..200，默认 50；非法 → 400。
   - 每条：`at, run_id, repo, type(push|merge), event(requested|approved|rejected|expired|abandoned), operator, gate, source`。
3. 现有 `GET /dashboard/api/product/approvals`、`/runs`、`/runs/{id}`、`/evidence`、`/pr-ci` **保持不变**；台账筛选通过 `/runs` 的新增查询参数实现（向后兼容；无参数时行为不变）。

**响应形状（示例只表达形状，数值是 `null` 占位，不是实测）**

```json
{
  "schema": 1,
  "generated_at": "<RFC3339 UTC>",
  "data_as_of": "<RFC3339 UTC|null>",
  "window": {"key": "7d", "start": "<RFC3339 UTC|null>", "end": "<RFC3339 UTC>", "timezone": "UTC"},
  "source": {
    "run_dir": "<path>", "log_dir": "<path>",
    "run_status": "ok|partial|uncollected",
    "audit_status": "ok|partial|uncollected",
    "run_records": 0, "run_unreadable": 0, "runs_without_audit": 0,
    "audit_files": 0, "audit_last_event_at": "<RFC3339 UTC|null>"
  },
  "pending": {"push": null, "merge": null, "total": null},
  "approval": {
    "requests": null, "approved": null, "rejected": null, "expired": null,
    "abandoned": null, "unresolved": null,
    "pass_rate": null, "expiry_rate": null,
    "latency_seconds": {"p50": null, "p90": null, "samples": null},
    "definitions": {"requests": "…", "pass_rate": "…", "latency_seconds": "…"}
  },
  "runs": {
    "total_in_window": null, "by_state": {}, "failure_codes": [],
    "success_rate": null,
    "in_flight": {"live": null, "stale": null, "unknown": null, "total": null},
    "retries": {"total": null, "merged": null}
  },
  "merge_approval": {
    "requests": null, "approved": null, "rejected": null, "voided": null, "unresolved": null,
    "latency_seconds": {"p50": null, "p90": null, "samples": null}
  },
  "notes": ["…"],
  "bounds": {"max_records": 2000, "truncated": false}
}
```

**写端点（本期唯一）**

`POST /dashboard/api/product/runs/{run_id}/abandon`

请求体：`{"reason": "<1..500 字符>"}`。操作者身份**不从请求体取**。

**权限**

- 必须同时满足：`/dashboard` Basic 鉴权（中间件）+ 请求头 `X-HITL-Approver-Token` 等于 `settings.hitl_web_approver_token`。
- 令牌未配置 → **503** `web_approver_not_configured`；缺失/不匹配 → **403**，且**不得**消耗任何记录。
- `GATEWAY_ALLOW_INSECURE` **不绕过**审批人令牌闸（与 `app/routes/chat.py:153-167` 同一姿势）。
- 审计里的操作者 = `HITL_WEB_APPROVER_LABEL`（配置值）；Basic 用户名不作为审批人身份。
- 令牌只在请求头；不写日志、不回显、不入证据。

**为什么必须现在做写路径**

- 真实积压：全量 231 条非交付终态（非 `merged` 的 run）、30d 内 20 条未决审批请求、22 条过期清理；只读面能看见，却不能收口。运营中心的最低可操作性不是「再画一张图」，而是「把死掉/卡住的运行安全关掉」。
- 选 `abandon` 而不是「Web 批准」：`abandon` 是本地终态、不碰远端，已有状态机守卫、每仓库锁、合并记录 supersede、审计与幂等（`abandon.py:142-322`）；它是**最小且可回滚**的写动作。
- **不在本期做 Web 批准/拒绝**：终端通道没有跨进程 decision key（`approval_port.py:36-75`），死掉的 run 无法被「批准」，只能 `delivery resume` 重入（长任务，不适合 HTTP 请求）；飞书通道虽然有 decision key（`feishu_approval.py:42-106`），但新增 Web 第三通道需要新的认领/幂等/防重放语义，且合并批准会直接触发远端合并（`app/routes/feishu.py:806-895`）。这些留给第 10 节 Q1 由 owner 决定。

**幂等**

- Run 已是 `abandoned` → `200 {"ok": true, "already": true, "state": "abandoned"}`；不重写、不重复审计。
- 并发重复请求：每仓库锁串行化；后到者若在写后到达看到 `already`，若在写中到达得到 `409 lock_held`（带 holder pid/started_at/host；不泄露 token）。
- 重试安全：`abandon` 无远端写；重复调用不会产生第二次状态迁移。

**审计**

- 复用 `WalDeliveryAudit`，但路由注入一个 **audit adapter**，在 `detail` 中补 `action="abandoned"`、`operator`、`reason`、`route="POST /dashboard/api/product/runs/{id}/abandon"`、`merge_record`；不修改 `abandon.py` 与 `WalDeliveryAudit`。
- 审计条目进哈希链；证据链页可校验。
- 审计失败：run 已终结但审计未写 → 返回 **502** `{"ok": false, "state_changed": true, "audit": "failed", "warning": "..."}`；**不得**返回 200 假装成功；不得自动重试（重试会命中 `already`，不会补审计）。

**并发/重复审批（放弃语义）**

- 活进程持锁 → `409 live_run`（`abandon_run` 返回 exit_code 3；holder 信息来自 lockfile）。
- 陈旧锁 → `acquire` 会替换并给出 warning（`StaleLockReplaced`）；响应带 `warning`。
- `merging/merged/rejected` → `409 state_refused`，reason 原样来自领域层。
- 有 PR 的 run 需要共享 `MergeStore`；不可用 → `503 merge_store_unavailable`，**不放弃**（fail-closed）。

**失败回滚**

- 无远端副作用，不需要远端回滚。
- 有 PR 时顺序固定：先 `supersede` 合并记录，再写 `ABANDONED`（`abandon.py:207-291`）。
  - `supersede` 失败 → 整单拒绝，run 不变；重试安全。
  - 写 run 失败 → 合并记录已 `superseded`、run 仍原状态；返回 502；重试时合并记录已是终态，会记录 `terminal:superseded` 并继续写 run，因此可恢复。
  - 进程在两步之间崩溃 → 同上，可重试。

### 3.6 与既有设计稿的关系

- **不实现** `design-preview/` 的 3 视图（可信度总览/事件台/状态库）；HANDOFF 明确「设计已定稿，开发未开始」，且其路线是 C+A，与本仓已实现的审批/交付产品面不是同一信息架构（`design-preview/HANDOFF.md:15-32`）。
- **吸收**其中两条与本期一致的原则：数字带来源/窗口/样本量（可信度）；审计派生事件时间线（事件台）。
- **不吸收**其中无后端支撑的项：SLO 面板、依赖拓扑、事件认领/工单状态机（HANDOFF 自己已排除，`:20-23`）。
- 视觉沿用 `app/static/tokens.css` 与现有表格/空态/状态 pill；不引入前端框架、图表库或 CDN。

---

## 4. Allowed paths

> 除下列路径外不得改动。新增文件只在列出的位置；不得顺手重构、不得改无关测试、不得改 gold/阈值/分母。

### 4.1 契约与证据文档

- `plans/w-p1-approval-center.md`（本文件；**仅 Cc/owner 维护**，Implementer 不得改）
- `docs/adr/adr-045-approval-operations-center.md`（新增；记录「只读聚合 + abandon-only 写入口」与否决项）
- `docs/acceptance/w-p1-approval-center-live.md`（新增；证据卡 live 读数、命令、边界）
- `docs/acceptance/approval-center-*/**`（新增证据目录：`report.json`、`report.md`、`summary.txt`、截图；不得含 token/口令/`.env` 内容或生产数据整份副本）

### 4.2 后端

- `app/services/product_surface.py`（扩展现有聚合；保持只读原则）
- `app/services/approval_metrics.py`（新增；纯函数：窗口、cohort、时延、覆盖、心跳存活；不 import FastAPI）
- `app/routes/product_surface.py`（新增 2 个 GET + 1 个 POST；其余路由不变）
- `app/schemas/product_surface.py`（新增响应/请求模型；现有模型只增字段，不删不改语义）

### 4.3 渲染与静态资源

- `app/rendering/product_html.py`（审批中心 section、台账筛选、写操作确认区）
- `app/rendering/dashboard_html.py`（仅导航标签「审批队列」→「审批中心」与该页副标题）
- `app/static/dashboard.css`（新增样式；复用 tokens）
- `app/static/dashboard.js`（仅新增写操作的 fetch/确认/令牌输入；不重构既有分发器）

### 4.4 测试

- `tests/unit/test_approval_metrics.py`（新增）
- `tests/unit/test_approval_abandon_api.py`（新增）
- `tests/unit/test_dashboard_product_surface.py`（只扩展；允许把新 POST 加入 `test_product_apis_are_get_only` 的显式例外清单，**其余路径仍必须 GET**）
- `tests/unit/test_delivery_stats.py`（仅当需要对齐 `success_rate` 口径时扩展；不减弱既有断言）

### 4.5 证据脚本

- `scripts/verify_approval_center.py`（新增；stdlib + `fastapi.testclient`，可注入真实目录；不默认读生产数据）

### 4.6 明确不在 Allowed paths（本次不得改）

`apps/code_review_pipeline/delivery/**`（状态机、flow、approval port、abandon、run_store、audit、stats、heartbeat）、`apps/code_review_pipeline/merge_*`、`app/middleware/auth.py`、`app/routes/chat.py`、`app/routes/feishu.py`、`app/routes/webhook.py`、`app/routes/github_delivery.py`、`app/cli.py`、`app/config.py`、`.github/workflows/**`、`pyproject.toml`、`uv.lock`、`.env.template`、`README.md`、`design-preview/**`、`logs/**`、`data/**`。

> README 的 dashboard 现状描述由在途分支 `docs/readme-refresh-2026-12`（`7506098`）处理；本契约不碰，避免冲突。

---

## 5. Acceptance criteria（逐条可判定）

**AC1 — 真实数据与来源状态**
- `GET /dashboard/api/product/ops/summary` 在真实 `DELIVERY_RUN_RECORD_DIR` / `LOG_DIR` 上返回 200；`source.run_records` 等于实际可解析 run 数；`source.audit_files` 等于实际审计文件数。
- 目录不存在/为空时：对应 `*_status=uncollected`，相关数字为 `null`，**不是 0**；页面显示「未采集」+ 路径。
- 来源可读但窗口内 0 条时：数字为 **0**，页面显示「窗口内无数据」，**不是「未采集」**。
- 证据：单测 fixture + live 端点 + 独立复算。

**AC2 — 审批 cohort 恒等式与口径**
- `approved + rejected + expired + abandoned + unresolved = requests`（推送 cohort）。
- `pass_rate` 分母只含 `approved + rejected`；`expiry_rate` 分母为 `requests`；分母 0 → `null`。
- `expired` / `abandoned` 不进 `latency_seconds`。
- 证据：`test_approval_metrics.py` 覆盖正常/零分母/全过期/全未决/混合。

**AC3 — 时延语义**
- `latency_seconds.samples` 等于 cohort 中有人工决定的 run 数；`p50/p90` 用最近秩（nearest-rank），单位秒，保留 1 位小数。
- 用实测数据复算：30d 推送 cohort 的 `requests=51`、`approved=5`、`rejected=4`、`expired=22`、`unresolved=20`、`pass_rate=0.556`、`expiry_rate=0.431`、`latency.samples=9`（允许因生成时刻不同而 ±1 条；若不等，证据必须解释边界）。
- 证据卡独立复算与端点一致；过期清扫事件被明确排除。

**AC4 — 台账与存活**
- `by_state` 计数与 run 快照一致；`success_rate` 分母只含 `merged + failed + budget_exhausted + rejected + needs_human`。
- `in_flight.live/stale/unknown` 由心跳年龄判定；无心跳 → `unknown`，不得算作 `live`。
- `retries.total/merged` 由 `source_ref` 前缀判定。
- 证据：fixture（含心跳文件时间戳）+ live 台账。

**AC5 — 审计历史与覆盖**
- `GET /dashboard/api/product/ops/approvals` 只返回 `delivery_lifecycle` 的审批相关事件；按时间降序；`limit` 生效。
- `operator` 缺失时返回 `未记录`，不得从 `run_id/session_id` 推断。
- `runs_without_audit` 与 `audit_last_event_at` 如实返回；审计文件截止早于窗口结束 24h 时 `audit_status=partial`。
- 证据：fixture（含无 operator 的旧事件）+ live 数据。

**AC6 — 写端点权限**
- 无 Basic → 401；Basic 正确但无 `X-HITL-Approver-Token` → 403；令牌错误 → 403；令牌未配置 → 503。
- 失败请求不得改变 run、不得写审计、不得消耗任何记录。
- `GATEWAY_ALLOW_INSECURE=1` 不能绕过令牌闸。
- 证据：`test_approval_abandon_api.py` 的鉴权矩阵。

**AC7 — 写端点幂等与并发**
- 已 `abandoned` → 200 `already=true`，run 文件字节不变（除无写）。
- 并发两次 → 一个 200，另一个 200 `already` 或 409 `lock_held`；不得出现两次状态迁移或两条 `abandoned` 审计。
- 活进程持锁 → 409 `live_run`，run 不变；陈旧锁替换有 warning。
- `merging/merged/rejected` → 409 `state_refused`，reason 来自领域层。
- 证据：fixture + 临时锁文件。

**AC8 — 写端点审计与顺序**
- 成功响应后，审计 JSONL 出现一条 `action="abandoned"`、`run_id`、`from_state`、`to_state="abandoned"`、`operator`、`reason`、`route`。
- 有 PR 的 run：merge 记录先 `superseded`，再写 run；`supersede` 失败时 run 不变。
- 审计失败：返回 502 且 `state_changed=true`；不得返回 200。
- 证据：fixture merge store + 真实审计文件片段。

**AC9 — 产品面**
- `/dashboard/product/approvals` 显示数据状态条、KPI 带（每卡有定义/来源/窗口/样本量）、待审批列表（含存活与操作）、审批历史、口径说明；`/dashboard/product/runs` 支持 `state/failure_code/window/retry_only` 筛选。
- 空/未采集/无数据/错误四态可区分；`null` 显示 `—`；错误不冒充空态。
- 写操作：确认框、原因必填、令牌输入只存内存；403/503/409 有可读提示；键盘可达；触屏目标 ≥44px；1280 与 390 无横向溢出；无外部 CDN。
- 证据：live 截图（真实数据；空态另用临时目录）+ DOM 断言。截图用本机已装的 Python Playwright（`python -c "import playwright"` 可验）或 Orca 浏览器；**不得**新增前端依赖。若环境确无可用浏览器，必须在报告里如实说明，并以完整 DOM 断言 + 渲染 HTML 片段替代截图，不得用设计稿/占位图。

**AC10 — 既有只读面不被破坏**
- 除新 POST 外，`/dashboard/api/product/*` 仍全部 GET；`test_product_apis_are_get_only` 的例外清单**只允许**新增这一个 POST，其余路径仍断言 405。
- 现有审批队列/运行列表/证据链/PR-CI 的字段与空态不回归；现有断言不减弱。
- 证据：测试文件 diff + 全量单测。

**AC11 — 门禁全绿**
- `uv run pytest tests/unit -q` 全绿；`uv run ruff check app tests`、`uv run ruff check .` 全绿；`node --check app/static/dashboard.js` 通过；`git diff --check` 干净。
- 不新增依赖；`uv lock --check` 不变。
- 证据：Verifier 亲跑输出 + HEAD SHA + `git status --short`。

**AC12 — 变更面封闭**
- `git diff --name-only` 只含 Allowed paths；`apps/code_review_pipeline/delivery/**`、鉴权 middleware、Feishu/Webhook、CLI、CI、README、`.env.template` 零改动。
- 证据：`git diff --name-only` 与 `git diff --stat`。

**AC13 — 证据卡一条命令**
- `uv run python scripts/verify_approval_center.py --run-dir ... --log-dir ... --window 30d --out ...` 退出码 0；产出 `report.json/report.md/summary.txt`。
- live 段是真实读数；fixture 段标 `criterion-control`；报告含 `git.head`、`git.status_short`、独立复算、断言列表；无 token/口令/`.env` 内容。
- 证据：报告文件 + 退出码 + `git status --short` 仅新增证据目录。

---

## 6. Verification commands

> 环境前提：Python 3.12、`uv sync --all-extras --dev` 已完成；Windows 用 PowerShell；Redis/Postgres **不是**读端点的前置，只有写端点对「有 PR 的 run」需要 `MergeStore`（VECTOR_DB_DSN 或 CODE_REVIEW_DATABASE_URL）。live 证据使用部署真实目录，**不要**在真实 run 上执行写操作。

```powershell
# 0) 基线与变更面
git rev-parse HEAD
git status --short
git diff --name-only
git diff --name-only -- apps/code_review_pipeline/delivery app/middleware/auth.py app/routes/feishu.py app/routes/webhook.py app/cli.py .github README.md .env.template

# 1) 定向单测
uv run pytest `
  tests/unit/test_approval_metrics.py `
  tests/unit/test_approval_abandon_api.py `
  tests/unit/test_dashboard_product_surface.py `
  tests/unit/test_delivery_stats.py `
  -q

# 2) 全量单测与静态门禁
uv run pytest tests/unit -q
uv run ruff check app tests
uv run ruff check .
node --check app/static/dashboard.js
git diff --check

# 3) 证据卡（live 真实读数 + 判据级对照）
$stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssZ")
uv run python scripts/verify_approval_center.py `
  --run-dir $env:DELIVERY_RUN_RECORD_DIR `
  --log-dir $env:LOG_DIR `
  --window 30d `
  --out "docs/acceptance/approval-center-$stamp"

# 4) 可选：对运行中的应用做只读抽查（不启动长驻服务；若已在跑）
#    $env:DASHBOARD_PASSWORD 由部署提供，不写入仓库
curl.exe -sS -u "admin:$env:DASHBOARD_PASSWORD" `
  "http://127.0.0.1:8081/dashboard/api/product/ops/summary?window=30d"
curl.exe -sS -u "admin:$env:DASHBOARD_PASSWORD" `
  "http://127.0.0.1:8081/dashboard/api/product/ops/approvals?window=30d&limit=20"

# 5) 写端点验证（只在临时目录，不碰真实 run）
#    由测试 fixture 覆盖；手工验证时显式设置临时 DELIVERY_RUN_RECORD_DIR，
#    并用 $env:HITL_WEB_APPROVER_TOKEN（不打印、不落盘）。
```

Linux/macOS 等价：把 `.venv\Scripts\python.exe` / PowerShell 反引号换成 `uv run ...` 与 `\`；其余命令相同。

> **Verifier 必须亲自重跑**；实现方贴的日志与自评不构成证据。证据绑定 HEAD SHA + `git status --short` + 每条读数。

---

## 7. Forbidden（任一发生即验收失败）

1. 改/删/弱化任何既有断言、阈值、超时或 CI 配置；跳测试不记录；关 lint/typecheck 消警。
2. 改 `apps/code_review_pipeline/delivery/**` 的状态机、flow、approval port、abandon、run_store、audit、stats、heartbeat；改鉴权 middleware、飞书回调、Webhook、CLI 行为。
3. 新增「Web 批准/拒绝/合并」写端点；本期唯一写动作是 `abandon`。
4. 从读端点调用 GitHub/飞书/任何外部写；读端点只读本地文件。
5. 编造数据：缺失填 0、把 mock/fixture 当 live、把清扫时间当审批时延、把 `unknown` 存活当 `live`、把旧事件缺操作者推断成某人。
6. 绕过 `X-HITL-Approver-Token`，用 Basic 用户名当审批人身份，或让 `GATEWAY_ALLOW_INSECURE` 绕过令牌闸。
7. 在真实 run 上执行写操作；在 `data/`、`logs/`、`.env` 里留下证据或密钥。
8. 新增数据库表/迁移、交付队列/enqueue、生产依赖、前端框架/CDN/图表库。
9. 改 README、`.env.template`、`design-preview/**`（README 由在途分支处理）。
10. 把 `test_product_apis_are_get_only` 的例外清单扩大到新 POST 之外；删除该测试或改成不检查。
11. Implementer 自宣通过；无独立 Verifier 证据与人审签收就提交/开 PR/合并。
12. 未追加第 11 节修订行就改本契约的口径、路径或 AC。

---

## 8. 风险与边界

**数据与环境**

- **数据陈旧是常态**：当前 run 最新 2026-11-28、审计最新 2026-11-27；默认 7d 窗口为 0。页面必须显示 `data_as_of`，证据卡用 30d；不得把 0 解释成「健康」。
- **同机同目录假设**：`DELIVERY_RUN_RECORD_DIR` 与 `LOG_DIR` 是相对路径默认（`app/config.py:313-316,467`）。若 Web 进程与 CLI 进程不在同一工作目录/主机，Dashboard 会看到空或旧数据。部署必须显式设绝对路径并挂同一卷；本契约只读该目录，不解决跨主机同步。
- **审计按天分文件**：`load_audit_entries(days)` 用本地日期过滤（`app/services/audit_stats.py:54-62`）。新聚合只用 `timestamp` 做 UTC 窗口，并报告实际读到的文件数与 `audit_last_event_at`；不依赖本地日期。
- **审计覆盖不完整**：30/242 条 run 没有任何审计事件（多为 abandoned）。`runs_without_audit` 必须如实返回；审批 cohort 的 `unresolved` 可能因此偏高。
- **过期清扫时间不等于截止时间**：`stale_push_approval_expired` 是批量清理事件的写入时间；`approval_timed_out` 的 run `updated_at` 可能晚很多天。时延只取人工决定；过期单列。
- **合并记录可能滞后**：读端点只读 run 快照里的 `merge`，不读 Postgres；若 `sync` 未发生，合并状态会旧。页面标注来源；不现场调 GitHub。
- **写端点需要 MergeStore**：有 PR 的 run 放弃时要 `supersede` 合并记录；DB 不可用则 fail-closed 503，不会「假装放弃」。
- **性能**：全量 242 条 run 解析 0.63 s、审计 0.03 s；上限 `max_records=2000`，超出返回 `bounds.truncated=true`，不静默截断。读端点不做长 TTL 缓存，避免看旧数；若未来数据量增大，另立契约。

**身份与安全**

- 单 Basic 账号、无 RBAC、无多租户；产品面是部署级。不要声称 per-tenant。
- 写端点使用独立审批令牌，但**没有 CSRF token**；依靠「自定义头 + 同源 + 无 CDN」降低风险。若未来引入第三方脚本，必须重新评审。
- 审批人令牌未写入 `.env.template`（实测缺失）；这是既有文档缺口，本契约在 `docs/acceptance` 里写清变量名，不在本期改模板。
- 审计里的 operator 来自配置 label，不是可验证的个人身份；与 Web 对话 HITL 同一限制。

**产品与口径**

- 放行率只覆盖**人工决定**；过期与放弃是运营事实，不是审批质量。页面必须分开显示，不能合并成「通过率」。
- 7d 默认窗口在演示环境可能为空；这是设计选择（运营默认看近一周），不是缺陷。证据卡用 30d 并明示。
- 合并审批时延 p90 可能很长（实测 171 803 s），因为包含等待 CI/人工；必须按「请求 → 决定」解释，不写成「审批人操作耗时」。
- 设计稿的 3 视图不实现；若 owner 要求按设计稿重做，需另立契约并重新冻结。

**未找到 / 需 owner 确认**

- 生产部署是否与 CLI 共享同一 `DELIVERY_RUN_RECORD_DIR`/`LOG_DIR`：**未找到，需 owner 确认**。
- 生产是否启用 `FEISHU_PUSH_APPROVAL_ENABLED`（决定推送审批是否有跨进程通道）：**未找到，需 owner 确认**；本契约不依赖它。
- 是否要求 Web 端也能批准/拒绝推送或合并：见第 10 节 Q1/Q5。

---

## 9. 实施顺序

1. **冻结**：owner 回答第 10 节 5 个问题；Cc 写冻结版；确定分支/worktree 与 Task ID。
2. **口径与纯函数**：`app/services/approval_metrics.py` + `tests/unit/test_approval_metrics.py`（先写死窗口、cohort、缺失语义、心跳）。
3. **读端点**：`ops/summary`、`ops/approvals` + schema + 路由；单测断言恒等式与 null 语义。
4. **产品面**：审批中心 section、台账筛选、四态、定义展开；`dashboard.css/js`；DOM/截图证据。
5. **写端点**：`abandon` 路由 + 令牌闸 + audit adapter + 幂等/锁/状态拒绝/审计失败映射；`test_approval_abandon_api.py`。
6. **证据卡**：`scripts/verify_approval_center.py`（live + criterion-control）；先跑 fixture，再跑 30d live。
7. **文档与 ADR**：ADR-045、`docs/acceptance/w-p1-approval-center-live.md`；不碰 README。
8. **验证**：第 6 节全命令；记录 HEAD + `git status --short`；交独立 Verifier 重跑；人审四问（真实数据边界/审批与鉴权边界/窄屏与可访问性/回退路径）；owner 书面签收后才提交/开 PR。

---

## 10. 决策与待决问题（最多 5 个）

> **冻结决定（2026-12-10，owner 已确认）：Q1=A、Q2=A、Q3=A、Q4=A、Q5=A。** 下列选项保留作为决策依据；冻结版以本行为准。

### Q1 本期写路径做到哪一步？

- **A（推荐）**：只做 `abandon`（关闭/放弃），不做 Web 批准/拒绝。复用既有领域服务与锁/审计/幂等；零远端副作用。
- **B**：`abandon` + 对「有活进程、飞书侧车存在」的推送审批做 Web 批准/拒绝（写 decision key）。
- **C**：完全只读，不写。

**推荐 A 的理由**：真实痛点是 193 条非交付终态与 20 条未决请求，`abandon` 正好收口；B 需要新的第三审批通道、认领/幂等/防重放语义，且只覆盖飞书模式，收益窄、风险高；C 让产品退回「只读报表」，不满足「可运营」。

### Q2 默认窗口用多少？

- **A（推荐）**：默认 `7d`，支持 `30d`/`all`；证据卡用 `30d`。
- **B**：默认 `30d`。
- **C**：默认 `all`。

**推荐 A 的理由**：运营默认看近一周；当前数据 11 天未更新，7d 会诚实地显示 0，这是重要事实而非缺陷；`all` 会让「近期是否在运转」不可见。窗口必须显式显示，读者不会误读。

### Q3 审批指标用哪种 cohort？

- **A（推荐）**：按**请求时间**建 cohort，人工决定算放行率/时延，过期与放弃单列，未决显式返回。
- **B**：按**事件时间**分别统计请求与结果（简单，但请求与结果可能不同批）。
- **C**：把过期也算进放行率分母（`approved / (approved+rejected+expired)`）。

**推荐 A 的理由**：只有 cohort 能保证 `approved+rejected+expired+abandoned+unresolved=requests` 的恒等式，并让「未决」可见；C 会把「没人处理」误读成「拒绝」，扭曲审批质量。

### Q4 页面落点？

- **A（推荐）**：扩展现有 `/dashboard/product/approvals`，台账仍用 `/dashboard/product/runs` 加筛选。
- **B**：新建 `/dashboard/product/ops` 独立页。
- **C**：按 `design-preview/` 的 3 视图重做。

**推荐 A 的理由**：产品任务已在导航首位，扩展不增加入口与重复取数；B 会制造两个审批入口；C 是无后端支撑的重设计，超出本期。

### Q5 合并审批本期做到哪一步？

- **A（推荐）**：只读展示合并审批状态/历史/时延（来自 `merge.transitions`），不做 Web 批准。
- **B**：新增 Web 合并批准（直接触发 `MergeExecutor`）。
- **C**：本期完全不展示合并审批。

**推荐 A 的理由**：合并批准会直接产生远端写，且已有飞书/GitHub 评论两条通道；Web 第三通道需要独立的高风险评审。只读展示能让 owner 看到合并瓶颈，又不扩大写面；C 会漏掉 30d 内 7 条合并审批的真实时延。

---

## 11. 契约修订记录

| 日期 | 版本 | 变更 | 依据 |
| --- | --- | --- | --- |
| 2026-12-10 | **v1.0（冻结）** | owner 确认 Q1–Q5 全部取 A：写路径只做 abandon；默认窗口 7d（证据卡 30d）；请求时间 cohort；扩展现有审批队列页；合并审批只读。冻结前补两处实现阻塞：§4.1 增列证据目录 `docs/acceptance/approval-center-*/**`（AC13/AC9 必须落盘）；AC9 明确截图工具与无浏览器时的替代证据。 | item 191 上 owner 的三项答复（2026-12-10） |
| 2026-12-09 | 草案 v1.1（Cc 复核） | 更正非交付终态条数 193 → **231**（§2.1、§3.5，按 242 条 run 实测状态重算）；补测试规模 unit 2809 / 全量 2863 的分列。其余口径与 AC 未改。 | Cc 独立复算：run 状态计数、30d cohort（requests 51 / approved 5 / rejected 4 / expired 22 / unresolved 20 / p50 98.2s / p90 36273.6s）、审计 212/242、41 文件 3126 行均与 §2.7 一致 |
| 2026-12-09 | 草案 v1 | 只读勘察完成；确认「交付队列」不存在，改为审批与交付运营中心（审批 cohort + run 台账 + abandon-only 写入口）；写死指标口径、无数据/未采集语义、最小 API、Allowed paths、13 条 AC、证据卡与 5 个 owner 决策 | 本阶段任务书；基线 `571f4a0`；实测 242 条 run / 41 个审计文件 / 2863 tests |
