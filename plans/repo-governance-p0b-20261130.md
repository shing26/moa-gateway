# 冻结契约：P0-B 仓库治理事件分流（issues / issue_comment）

- **日期**：2026-11-30
- **基线**：`main` = `7d901af`（PR #186 合并后；P0-A 已部署，`delivery=ok`）
- **来源**：所有者指令「接着 P0-B 规格冻结（issues / issue_comment 事件分流与卡片）」；
  范围依据总契约 `plans/repo-governance-personal-20261130.md` §4 事件矩阵与 §7 任务分解。
- **状态**：**规格已冻结**。实现派发须另建 worktree + 单独 handoff；
  合并仍须所有者书面签收 + 全新会话 Verifier 通过。

---

## 1. 目标与非目标

**目标**

1. `issues` 的 `opened` / `reopened` / `closed` 与 `issue_comment` 的 `created`
   在 `/webhook/github/delivery` 上被正确分流，返回明确状态，不再因事件类型 400。
2. 每类事件投递一张**无按钮**、内容诚实、可去重的飞书卡（新 kind `issue_event`）。
3. 不新建表、不动合并状态机、不改变既有 PR 路径的任何行为。

**非目标（本轮明确不做）**

- `pull_request_review` / `review_requested` → P1（总契约 §4）。
- `issues` 的 `edited` / `labeled` / `assigned` / `transferred` 等 → 200 ignored。
- main 分支 CI 失败卡、仓库健康总览、重试/放弃按钮 → P1/P2。
- 对账补发 issue 卡：D1 的对账只做 PR 状态恢复，本轮不扩展到 issue。
- webhook 订阅扩容（O4）：属运维，必须 **P0-B 部署后**才做。
- 任何依赖变更、配置 schema 变更。

---

## 2. 事件分流（精确表）

以请求头 `X-GitHub-Event`（大小写不敏感、去空白）为唯一判据；`body.action` 为二级判据。

| `X-GitHub-Event` | `action` | 处理 | 响应 |
|---|---|---|---|
| 缺失/空 | 任意 | **保持改动前行为**，仍按 `pull_request` 处理 | 同现状 |
| `pull_request` | `opened` / `reopened` / `synchronize` / `closed` | 既有 P0-A 处理，零改动 | 同现状 |
| `pull_request` | 其他 | ignored | 200 `{"status":"ignored"}` |
| `issues` | `opened` / `reopened` / `closed` | 新 handler（§3–§5） | 202 `{"card":"queued"}` |
| `issues` | 其他 | ignored，**不写卡、不 claim** | 200 `{"status":"ignored"}` |
| `issue_comment` | `created` | 新 handler；bot 评论按 §6 跳过 | 202 `{"card":"queued"}` 或 200 ignored |
| `issue_comment` | 其他 | ignored，**不写卡、不 claim** | 200 `{"status":"ignored"}` |
| `check_suite` / 其他任意值 | 任意 | ignored（P0-A C3 现有护栏保持不变） | 200 `{"status":"ignored"}` |

**硬约束**：任何事件类型都**不得**因为类型本身返回 400；400 只用于「已决定处理的事件」
载荷缺少必需身份字段（§5）。

---

## 3. 卡片 kind 注册（`app/channels/feishu_cards.py`）

新增 `issue_event`，并同步补齐四张映射表：

- `_HITL_TITLES["issue_event"] = "Agent Gateway - Issue 动态"`
- `_HITL_TEMPLATES["issue_event"] = "blue"`（信息类，非成功/失败）
- `_HITL_OUTPUT_LABELS["issue_event"] = "详情"`
- `_NO_ACTION_KINDS` 加入 `issue_event`（**必须**，否则渲染审批按钮＝承诺点了必然失效的动作）
- `_TEXT_BODY_KINDS` 加入 `issue_event`（避免正文代码围栏横向滚动）

不得改动任何既有 kind 的标题/模板/标签/按钮归属。

---

## 4. 卡片内容（`apps/code_review_pipeline/notifications/merge_notifier.py`）

新增 `send_issue_event_card(...)`，与 `send_pr_opened_card` 同构：
`ApprovalCard(session_id=..., trace_id=..., agent_name="merge_gate", intent="merge_approval",
channel="feishu", target=self._default_target or "", hitl_kind="issue_event",
applicant="", reason=<事件短语>, show_meta=False, show_trace=False)`，
发卡走 `card_sender.send_card(card)`（**不是** `send_card_with_id`），无 `card_message_id` 回写。

正文行按以下固定顺序，字段名逐字冻结：

```
Issue: owner/repo#123                 （issue_comment 用 评论: owner/repo#123）
标题: <issue.title>
链接: <issue.html_url 或 comment.html_url>
动作: opened | reopened | closed | commented
发起人: <sender.login>
内容: <issue.body 或 comment.body，截断到 500 字符，超出加 …>
时间: <对应对象的 created_at / updated_at（ISO 原样）>
来源: webhook
事件通知（本卡不会更新）
```

- 空字段直接省略该行，不得输出 `None` / `空` / 内部键名。
- 正文不得出现 `代理` / `意图` / `追踪` / JSON 围栏（`show_meta=False, show_trace=False` +
  `_TEXT_BODY_KINDS` 保证）。
- 没有 `CODE_REVIEW_MERGE_CHANNEL` 时打印 info 并返回 `False`；sender 未初始化时
  warning + `False`，不抛异常、不阻塞 webhook。
- `reason` 短语：`opened` → `Issue 新建`；`reopened` → `Issue 重新打开`；
  `closed` → `Issue 已关闭`；`commented` → `Issue 新评论`。

---

## 5. 身份校验与响应码

- 必需字段：`repository.full_name`（非空字符串）、`number`（可转正整数）。
  二者缺失 → 400 `{"error":"invalid_payload","message":"repo/number required"}`；
  写 delivery log 的 last_error，**不 claim、不发卡**。
- `issue` / `comment` 对象本身允许缺字段：标题、链接、正文、时间、登录名缺失时
  省略对应行，不因此 400（GitHub webhook 载荷差异大，宁可少一行也不要 5xx）。
- 每个请求（含 ignored）继续走既有 `_record_received`，把 `event` / `action` /
  `repo` / `number` / `delivery_id` 写入现有 Redis 观测键；不改键名、不改 TTL。
- 签名校验、404 开关、503 存储降级全部沿用 P0-A 现状，本轮不动。

---

## 6. Bot 评论跳过

`issue_comment.created` 满足任一条件即视为 bot 自身评论：

- `sender.type == "Bot"`
- `comment.user.type == "Bot"`
- `sender.login` 等于 `comment.user.login` 且该 login 是本飞书应用绑定的 GitHub bot
  （若配置不可用，仅前两条即可；**不得**为此新增配置或依赖）

跳过时：打 info 日志（含 repo/number/delivery_id）、返回 200 `{"status":"ignored"}`、
不 claim、不发卡。目标：阻断机器人自问自答造成的刷屏回路。

---

## 7. 幂等键（D4 扩展，只加一个新 helper）

在 `apps/code_review_pipeline/reconcile.py` **仅新增** helper，不改既有 claim 逻辑：

```python
def issue_card_claim_key(repo: str, number: int, event_id: str, kind: str = "issue_event") -> str:
    return f"{CARD_CLAIM_PREFIX}:issue:{repo}#{int(number)}:{event_id}:{kind}"
```

- `event_id` 优先取请求头 `X-GitHub-Delivery`（GitHub 每次投递唯一）；
  头缺失时回退到 `issue.id` / `comment.id` 字符串；两者都无则回退到
  `f"{action}:{created_at}"`。
- 用既有 `DeliveryState.claim(key, ttl_s=settings.governance_card_claim_ttl_s)`，
  TTL 默认 7 天；F7 的模块级内存闸与 Redis fail-open 语义**保持不变**。
- claim 返回 `False` → 跳过发卡，返回 200 `{"status":"idempotent"}`。
- claim 成功后发卡；发卡失败 → `release(key)`，让后续重投有机会补发。
- **不得**复用 PR 的 `card_claim_key`（那是 `repo#number@sha`），也不得给 issue
  建 `MergeRecord` 或调用 merge 状态机任何方法。

---

## 8. 允许路径与禁止项

**允许修改**

```
app/routes/github_delivery.py
app/channels/feishu_cards.py
apps/code_review_pipeline/notifications/merge_notifier.py
apps/code_review_pipeline/reconcile.py        ← 只允许新增 §7 的 helper
tests/unit/test_github_delivery_webhook.py
tests/unit/test_feishu_cards.py
tests/unit/test_merge_notifier.py
tests/unit/test_reconcile.py                  ← 只允许新增 §7 helper 的测试
plans/repo-governance-p0b-20261130.handoff.md（实现方交接卡）
```

**禁止**（任一发生即验收失败）

- 碰 `merge_state.py` / `merge_store.py` / `merge_poller.py` / `schema.sql` /
  `app/merge_worker.py` / `app/routes/feishu.py` / `app/config.py` / `app/cli.py` /
  `.env.template` / 依赖文件。
- 改/删/弱化任何既有断言；新增 skip/xfail；关 lint/typecheck；新增依赖。
- `except Exception: pass` 吞异常（展示层告警降级除外，且必须 `logger.warning`）。
- 修改 P0-A 的 PR 路径行为、C1–C11 既有语义、F6/F7/F8 已验逻辑。

---

## 9. 验收标准（B1–B9）

- **B1 分流**：§2 表中每一行都有用例；`check_suite` 与未知事件仍 200 ignored；
  **缺 `X-GitHub-Event` 的既有 14 条用例零改动通过**。
- **B2 校验**：handled 事件缺 repo/number → 400 + last_error 有记录 + 无卡无 claim；
  仅事件类型不同绝不产生 400。
- **B3 kind 注册**：`issue_event` 出现在五处映射中，`_NO_ACTION_KINDS` 含它；
  生成的卡片 `to_card_payload()` 无 `tag == "action"` 元素。
- **B4 内容**：§4 的字段名逐字匹配；正文 ≥500 字符时被截断且以 `…` 结尾；
  不含 `代理` / `意图` / `追踪` / ```。
- **B5 幂等**：同一 `X-GitHub-Delivery` 投递两次 → 恰好 1 张卡；不同 delivery → 2 张；
  发卡失败后 `release` 可重投补发；Redis 异常时 fail-open 仍发卡，但同进程重复被
  F7 内存闸挡住。
- **B6 bot 评论**：三种 bot 判定各一条用例，均 200 ignored 且无卡无 claim。
- **B7 状态机隔离**：issue 事件路径不调用 `merge_store` / `MergeAction` / `transition`
  （用替身 spy 断言零调用）。
- **B8 观测**：ignored 与 handled 都写 `DELIVERY_LAST_RECEIVED_KEY`，字段与 §5 一致。
- **B9 零回归**：V2 全量基线 **2617 passed / 6 skipped**（`7d901af`），只许涨不许跌，
  skipped 必须仍为 6。

---

## 10. 验证命令（Verifier 亲自重跑，原样贴输出）

```powershell
$py = 'D:\HermesData\moa-gateway\.venv\Scripts\python.exe'
$env:PYTHONPATH='.'

# V1 定向
& $py -m pytest tests/unit/test_github_delivery_webhook.py `
    tests/unit/test_feishu_cards.py tests/unit/test_merge_notifier.py `
    tests/unit/test_reconcile.py -q

# V2 全量（基线 2617 passed / 6 skipped）
& $py -m pytest tests/unit -q

# V3 lint
& $py -m ruff check .

# V4 死代码（仓库 ruff 忽略 F401/F841，必须 --isolated 单独查）
& $py -m ruff check --isolated --select F401,F841 `
    app/routes/github_delivery.py app/channels/feishu_cards.py `
    apps/code_review_pipeline/notifications/merge_notifier.py `
    apps/code_review_pipeline/reconcile.py
```

**部署后验证（不计入 Verifier 通过条件）**：P0-B 合并部署后执行 O4——
`gh api -X PATCH repos/shing26/moa-gateway/hooks/714345144` 增加 `issues` 与
`issue_comment` 事件；随后创建一个真实 issue 与一条评论，核对飞书卡片和
`/healthz` 的 `last_delivery_at`。**不得**在部署前改 hook。

---

## 11. 流程约束

1. 实现方在新 worktree（如 `.worktrees/repo-governance-p0b-20261130`）工作，
   单独 handoff 卡写清 Allowed paths / B1–B9 / 验证命令 / 禁止项。
2. 生成与裁决分离：本会话只冻结规格与审计，不兼任实现方。
3. 合并前必须：全新会话 `verifier` 子代理独立重跑 V1–V4 并判 PASS；
   证据绑定 HEAD SHA + `git status --short`；所有者书面签收。
4. 硬性禁令同总契约：改断言换通过 / 跳测试不记录 / 关 lint / 实现方自宣通过 /
   低风险绕人审 / 无签收合并 / 告警不回滚 / 复盘不回灌。

---

## 12. 签收

- **规格冻结**：2026-11-30，所有者指令发起（本文件）。
- **实现派发**：2026-11-30，所有者明确「派发 P0-B 给 Codex（独立 worktree +
  handoff 卡）」后执行。首次派发被宿主 1 小时时限中断（改动保留、V2 结果作废），
  以 `codex exec resume` 续接同一会话完成。
- **合并签收**：待 Verifier PASS 后另行书面签收。

## 13. 独立验收记录（2026-11-30）

Verifier（全新会话）对 `0485e3b5c29f0d137c38ae11c7c48edb27cae427`
（`feat(governance): route issues/issue_comment events to issue cards (P0-B)`，
基线 `7d901af`）判 **PASS**：

- V1 定向 **172 passed**；V2 全量 **2660 passed / 6 skipped**（基线 2617 + 43 条
  新用例，skip 持平）；V3 `ruff check .` 全绿；V4 `--isolated --select F401,F841`
  全绿；四条命令 EXIT 均为 0。
- 范围恰好 8 个允许文件（4 源码 + 4 测试），工作区仅 2 个 plan 文件；禁止路径零命中。
- **既有断言审查**：删除行中 `assert` 命中 0；唯一既有测试变更是
  `test_non_pull_request_event_is_ignored_without_store_write` 的**输入适配**
  （`issues/opened` → `issues/labeled`，因规格把 opened 重分类为 handled），
  四条断言逐字相同；无新增 skip/xfail、`assert True` 占位。
- B1–B9 均有代码+测试证据；`issue_event` 五处映射齐全且无按钮；claim helper 只
  新增不改既有；issue 路径零触碰 merge 状态机；bot 三条件覆盖；webhook 订阅未改。
- 实现方自报过一次 `test_digest.py` 的偶发 MemoryError（单跑通过），Verifier
  独立重跑未复现，全量一次跑绿。
- 证据绑定 HEAD SHA + `git status --short`；O4 与真实 issue/评论验证按 §10 属
  部署后动作，未执行、也不计入本次通过。
