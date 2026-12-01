# 契约：品牌文案 Agent Gateway → moa-gateway（本次范围 27 处，基线总数 33 处）

- 任务 id：`brand-rename-20261201`
- 起因：外壳改造（PR #189）只改了 Dashboard 展示层，全仓仍有旧品牌名。owner 裁定「全部一起改，含测试断言」。
- 基线：`origin/main` = `fc50192`。

## 0. 计数更正（两次，都在我这）

我给 owner 报过两个数，都不对：

| 我报的 | 实际 | 错在哪 |
|---|---|---|
| 「4 个代码文件 22 处」 | — | 漏了 `apps/` 下另一套飞书卡片，文件数也少数了 |
| 「6 个文件 27 处」 | `origin/main` 上是 **33 处 / 10 个文件** | 我在 PR #189 的 worktree 里数的，那里 6 处已被 #189 改掉 |

准确的基线盘点（`git grep -c "Agent Gateway" origin/main -- app tests apps scripts`，合计 33）：

| 文件 | 处数 | 本次改? |
|---|---|---|
| `app/channels/feishu_cards.py` | 13 | ✅ |
| `tests/unit/test_feishu_cards.py` | 9 | ✅ |
| `apps/code_review_pipeline/notifications/feishu_notifier.py` | 2 | ✅ |
| `apps/code_review_pipeline/delivery/feishu_approval.py` | 1 | ✅ |
| `app/main.py` | 1 | ✅ |
| `scripts/doctor.py` | 1 | ✅ |
| **小计（本次范围）** | **27** | |
| `app/rendering/dashboard_html.py` | 2 | ❌ 归 PR #189 |
| `app/static/chat.js` | 1 | ❌ 归 PR #189 |
| `app/__main__.py` | 1 | ❌ 归 PR #189 |
| `tests/unit/test_dashboard_product_surface.py` | 1 | ❌ 归 PR #189 |
| `tests/unit/test_dashboard_routes.py` | 1 | ❌ 归 PR #189 |
| **小计（#189 承接）** | **6** | |

owner 的「全部一起改」裁决不变，仍是全仓零残留；只是那 6 处**由 #189 负责**，本任务不碰（§3 已禁止回改 #189 的文件）。

## 1. 目标

把全仓剩余的 `Agent Gateway` 字面量统一改成 `moa-gateway`，保持每处的句式与分隔符不变（`moa-gateway - PR 合并审批` 而不是 `moa-gateway-PR 合并审批`）。

## 2. Allowed paths

只允许改这 7 个文件：

| 文件 | 处数 | 说明 |
|---|---|---|
| `app/channels/feishu_cards.py` | 13 | `_HITL_TITLES` 12 个卡片标题 + 1 处兜底标题 |
| `tests/unit/test_feishu_cards.py` | 9 | 卡片标题断言 |
| `apps/code_review_pipeline/notifications/feishu_notifier.py` | 2 | PR Review 写回审批 / 逐条反馈卡标题 |
| `apps/code_review_pipeline/delivery/feishu_approval.py` | 1 | 推送审批卡标题 |
| `app/main.py` | 1 | `FastAPI(title="Agent Gateway", version="0.1.0")` |
| `scripts/doctor.py` | 1 | 端口占用提示 `Agent Gateway is already running on 127.0.0.1:{port}` |
| `plans/brand-rename-20261201.md` | — | 本契约 |

## 3. 明确不做

- **不改** `docs/archive/HANDOFF.md`、`docs/archive/RESUME_V2_PLAN.md`：历史归档文档，记录的是当时的决定，改了就是篡改记录。
- **不改** `plans/` 下任何历史计划文档里的 `Agent Gateway`（除本契约自身）：同样是历史记录。
- **不改** `.venv/` 下第三方包（`litellm` 里有同名标签，与我们无关）。
- **不改** `app/rendering/dashboard_html.py`、`app/static/*`：Dashboard 展示层已在 PR #189 改完，本次不得回改。
- **不改** 任何业务逻辑、控制流、函数签名、返回结构。本次**只改字符串字面量**。
- 不动依赖、CI、README、`.github/**`。
- 不新增端点、不改鉴权。

## 4. 实现要求

1. **纯字面量替换**：`Agent Gateway` → `moa-gateway`，前后空格与分隔符原样保留。逐个文件手工核对，不要无脑全仓 `sed`（会把 `docs/archive/`、`plans/`、`.venv/` 一起改掉）。
2. **测试断言同步改**：`tests/unit/test_feishu_cards.py` 里 9 处断言跟着改成 `moa-gateway`。这是**有意改名**，不是弱化断言——每处断言的对象（卡片标题字符串）与严格程度必须保持不变，只换名字。
3. **`app/main.py`**：只改 `title=` 的值，`version`、`lifespan` 等不动。注意改完 OpenAPI 文档标题会变，这是预期。
4. **`scripts/doctor.py`**：只改提示文案，不改检查逻辑与 `CheckResult` 的 `name`/`status` 字段。
5. **`apps/code_review_pipeline/` 两处**：只改 `content` 字符串，不动卡片结构（`template`、`elements`）。

## 5. 验证命令

```bash
# 1. 目标文件单测
python -m pytest tests/unit/test_feishu_cards.py tests/unit/test_runtime_doctor.py tests/unit/test_feishu_push_approval.py tests/unit/test_delivery_flow.py -q

# 2. 全仓残留检查（本次范围）：Allowed paths 内必须零命中
git grep -n "Agent Gateway" -- app/channels/feishu_cards.py app/main.py scripts/doctor.py \
  apps/code_review_pipeline/notifications/feishu_notifier.py \
  apps/code_review_pipeline/delivery/feishu_approval.py \
  tests/unit/test_feishu_cards.py || echo "NO_CODE_HITS"

# 2b. 全仓盘点：剩下的必须恰好是 #189 承接的那 6 处，多一处即失败
git grep -c "Agent Gateway" -- app tests apps scripts | cat

# 3. 确认新名字到位
grep -rc "moa-gateway" app/channels/feishu_cards.py app/main.py scripts/doctor.py apps/code_review_pipeline/notifications/feishu_notifier.py apps/code_review_pipeline/delivery/feishu_approval.py

# 4. lint
python -m ruff check app scripts apps

# 5. 边界
git diff --check origin/main
git status --short
```

**基线**：改动前先跑第 1 条，记录 passed 数；改后不得低于基线。

**第 2 条必须输出 `NO_CODE_HITS`**——本次 Allowed paths 内一处都不该剩。

**第 2b 条剩下的必须恰好是 #189 承接的 6 处**（`app/rendering/dashboard_html.py` 2、`app/static/chat.js` 1、`app/__main__.py` 1、`tests/unit/test_dashboard_product_surface.py` 1、`tests/unit/test_dashboard_routes.py` 1）。多出一处 = 有文件被漏改，失败；少一处 = 动了 #189 的文件，越界，失败。

> 说明：契约初版把「全仓零残留」写成 `NO_CODE_HITS`，在 #189 未合并时**不可能满足**——那 6 处就在 #189 分支上。现按「本次范围零残留 + 剩余恰好 6 处归 #189」重述，不再要求字面 `NO_CODE_HITS` 覆盖全仓。

## 6. Forbidden

- 改/删/弱化任何既有断言换通过（本次改断言是 owner 签收的有意改名，但断言严格程度必须不变）。
- 跳过测试不记录。
- 关 lint/typecheck 消警。
- 自行宣布通过；通过与否由独立 Verifier 重跑判定。
- 顺手重构、顺手改名、顺手格式化无关行。
- 改 `docs/archive/` 或历史 `plans/`。

## 7. 交付

- 提交在独立 worktree 的独立分支上，**不 push、不开 PR、不合并**。
- 报告里给出：`git rev-parse HEAD`、`git status --short`、§5 每条命令的真实输出、逐文件的「原值 → 新值」对照表（27 行，一行一处）。
- 报告里单独说明：`tests/unit/test_feishu_cards.py` 的 9 处断言，每一处改前改后的完整语句，证明只换了名字。

## 8. 签收

owner 人审签收后才 push / 开 PR。注意：改完 Feishu 卡片标题后，用户实际看到的卡片标题会变——这属于对外可见变更，签收时要明确认可。
