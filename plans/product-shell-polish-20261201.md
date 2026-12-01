# 契约：moa-gateway 外壳叙事与降噪挑拣重挂

- 任务 id：`product-shell-polish-20261201`
- 基线：`origin/main` = `fc50192`（含 PR #187 产品面与 PR #188 P0-B）
- 来源：`product-intro-moa-gateway` worktree 的 7 文件未提交改动（+466/−78），按 owner 2026-12-01 裁决挑拣重挂
- 裁决记录：A 部分（已进 main 的四个产品页）**接受**；B 部分**挑拣重挂：品牌 + hero + 折叠 + 聊天折叠**；`Agent Gateway` 断言**改成 moa-gateway，owner 已签收**

## §1 目标（用户视角）

main 现在有真实产品能力（四个只读产品页）但外壳仍是「Agent Gateway / 管理后台」的旧叙事，首屏是维护者控制台。本次只做**外壳叙事与降噪**，不碰能力面。

## §2 Allowed paths

```
app/__main__.py
app/cli.py
app/rendering/dashboard_html.py
app/routes/dashboard.py
app/static/chat.js
app/static/dashboard.css
app/static/dashboard.js
tests/unit/test_dashboard_routes.py          # 仅第 8 条允许的那一处断言
tests/unit/test_dashboard_product_surface.py # 仅第 8 条允许的那一处断言
plans/product-shell-polish-20261201.md       # 本契约
```

## §3 明确不做（不得引入）

- **不得**恢复 `PAGES` 重命名/重排，**不得**引入 `PRODUCT_KEYS`、`MAINTAINER_KEYS`、`nav-maintainer`、`nav-summary`、`nav-legacy` 这一套导航实现。导航保持 PR #187 的 `PRODUCT_PAGES` + `<details class="nav-group">`。
- **不得**改 `app/services/product_surface.py`、`app/schemas/product_surface.py`、`app/routes/product_surface.py`、`app/rendering/product_html.py`、`app/main.py`——那是 PR #187 的能力面，本次不动。
- **不得**改业务逻辑、状态机、鉴权 middleware、飞书回调、CLI 行为、README、生产依赖、CI 配置、`.github/**`。
- **不得**新增任何写端点。

## §4 验收标准

1. 导航结构仍是 `PRODUCT_PAGES`（审批队列 / DeliveryRun / 证据链 / PR/CI 状态）+ 折叠的「维护者工具」；全仓 `grep -r "nav-maintainer\|PRODUCT_KEYS\|MAINTAINER_KEYS"` 无命中。
2. `PAGES` 仍是 PR #187 的 9 个原名（概览 / 实验台 / 知识库 / 会话 / 测试台 / 请求日志 / 安全合规 / 运维 / 对话），未重命名。
3. 侧栏品牌与页面标题显示 `moa-gateway`，副标题「受治理的仓库交付 Agent」；页脚不再是「本地模式 · 无鉴权」。
4. 概览页首屏：hero（标题 + 两句说明 + 两个按钮）+ 三步开始卡 + 四个**默认折叠**面板（依赖检查 / 运行配置 / 最近请求 / 工程验证入口）。四个产品页的导航与内容不受影响。
5. 聊天页：助手回复按 `**执行计划**` / `### 步骤` 拆成「结论 + 查看处理过程」，折叠区里原文完整保留，不丢内容。
6. 会话详情 / 文档详情 ID 折叠；测试台原始响应折叠；运维页 Provider 配置与运行状态折叠；安全页高风险会话折叠。**折叠只改容器（`section.panel` → `details.fold-panel`）与可见摘要文案，面板原有的可见文字必须保留**——例如高风险会话折叠后的摘要仍须含「高风险会话 Top10」，因为 `top_risky_sessions` 的 `top_n=10` 没变，删掉 `Top10` 既不准确也会让既有断言失效。
7. 本次新增的可点元素高度 ≥44px；与 PR #187 已有的 44px 定义不重复。
8. **仅**这两处断言从 `"Agent Gateway"` 改为 `"moa-gateway"`：`tests/unit/test_dashboard_routes.py` 第 20 行、`tests/unit/test_dashboard_product_surface.py` 第 147 行。其余断言一字不动。
9. CSS 里不残留已无引用的 `.nav-maintainer` / `.nav-summary` / `.nav-legacy` 块。
10. 相对 `origin/main` 净 diff 落在 +374..+429 / −66 量级；超出要在报告里解释。

## §5 Verification commands（Verifier 必须亲自重跑）

```powershell
# 0. 全量回归（本次新增：§5 原先只跑 10 个文件，漏掉 test_security_stats.py，正是它没抓到 §4.6 的回归）
.venv\Scripts\python.exe -m pytest tests/unit -q
.venv\Scripts\python.exe -m pytest tests/unit/test_dashboard_routes.py tests/unit/test_dashboard_static_js.py tests/unit/test_dashboard_ops_gate.py tests/unit/test_web_chat_api.py tests/unit/test_config_consistency.py tests/unit/test_delivery_store.py tests/unit/test_feishu_push_approval.py tests/unit/test_merge_approval_feedback.py tests/unit/test_task_audit_and_approval.py tests/unit/test_dashboard_product_surface.py tests/unit/test_security_stats.py -q
.venv\Scripts\python.exe -m ruff check app/routes app/rendering app/schemas app/services app/main.py
node --check app/static/dashboard.js
node --check app/static/chat.js
git diff --check origin/main
git status --short
```

外加路由冒烟：`/dashboard`、`/dashboard/product/{approvals,runs,evidence,pr-ci}`、`/dashboard/api/product/{approvals,runs,evidence,pr-ci}` 共 9 条全部 200。

## §6 Forbidden（任一发生即验收失败）

- 除第 8 条外，改 / 删 / 弱化任何断言。
- 跳过测试且不记录。
- 关 lint / typecheck 消警。
- Implementer 自宣通过。
- 越出 §2 Allowed paths。
- 引入 §3 的任何一项。

## §7 签收

1. Implementer 在独立 worktree 实现并提交，报告须绑定 HEAD SHA + `git status --short`。
2. 独立 Verifier（全新会话，只读，亲自重跑 §5）出证据包。
3. owner 人审后书面签收，才可开 PR；**签收前不 push、不开 PR**。
