# 冻结契约 · moa-gateway 真正产品界面

Task ID：`moa-product-surface-20261130`
Worktree：`D:/orca/workspaces/moa-gateway/real-product-surface`（分支 `feat/real-product-surface`，从 `7d901af` 起）
状态：**已冻结，待 owner 签收后派独立 Implementer**。本文件在签收后不可由 Implementer 修改；如需变更契约必须回到 owner 重新确认。

## 1. 交付物

在现有 dashboard 之外（或之内）形成真正体现 README 产品主流程的界面，包含四块：

1. 审批队列：列出真实 DeliveryRun 的待推送/待合并审批，依据现有 store/audit 数据，不造数据。
2. DeliveryRun 详情：run_id、repo、commit、请求、bundle hash、验证命令与结果、审批时间线。
3. 证据链：审计链校验结果、关键事件、Run Record 链接；缺数据时明确写“未采集/未接入”。
4. PR/CI 状态：PR 链接、checks、mergeable；字段缺失时写“未记录”，不现场编造。

实现可以分阶段，但最终验收必须满足本节全部四块。

## 2. Allowed paths

仅允许在新 worktree 内改/增：

- `plans/moa-product-surface-20261130.md`（本文件，只由 Cc 维护）
- `app/routes/dashboard.py` 或新增 `app/routes/product_surface.py`；若新增，允许改 `app/main.py` 只做 router 注册
- `app/schemas/` 下新增 schema 文件
- `app/services/` 下新增只读聚合服务文件
- `app/rendering/` 下新增或改页面模板文件（含 `dashboard_html.py`）
- `app/static/dashboard.css`、`app/static/dashboard.js`
- `tests/unit/test_dashboard_product_surface.py` 等**新增**测试文件
- `design-preview/ui-screenshots/` 下新增截图

## 3. Acceptance criteria

1. 新页面从 dashboard 导航可达；产品任务优先，维护者入口保持折叠且仍可达。
2. 审批队列的每条记录都要给出：run_id、repo、状态、bundle hash、审批类型、过期/白名单/自审批门禁状态；无记录时显示“暂无待审批运行”，不得用 mock 填充。
3. DeliveryRun 详情字段必须来自已有 `delivery_run_store` / audit 数据；验证结果写明命令与来源，不能把示例 dry-run 当真实交付。
4. 证据链页面引用现有 `scripts/verify_audit_chain.py` 或既有校验模块；若无法接入，显示“未采集/未接入”及手工复现命令，不得伪造校验通过。
5. PR/CI 状态只展示 run 数据中已有字段；缺失写“未记录”，不新增未约定的 GitHub 实时调用。
6. 所有新增后端端点均为 GET 只读，沿用 dashboard 既有鉴权；若未来需要写审批动作，必须重新冻结契约，本批不做。
7. 新增测试覆盖新端点、空数据态、字段来源标注；现有测试断言/阈值/超时/CI 配置一个都不改。
8. 1280px 与 390/400px 下无横向溢出；触屏目标 >= 44px；键盘可达；无外部 CDN。
9. 截图来自真实运行的应用，同一视口给出改前/改后对照；没有的数据不截图冒充。
10. 不触碰业务逻辑、状态机、鉴权 middleware、飞书回调、CLI 命令、README/证据口径与生产依赖。

## 4. Verification commands（Verifier 亲自重跑）

在 worktree 根目录执行，使用 `.venv\Scripts\python.exe`：

```powershell
.venv\Scripts\python.exe -m pytest `
  tests/unit/test_dashboard_routes.py `
  tests/unit/test_dashboard_static_js.py `
  tests/unit/test_dashboard_ops_gate.py `
  tests/unit/test_web_chat_api.py `
  tests/unit/test_config_consistency.py `
  tests/unit/test_delivery_store.py `
  tests/unit/test_feishu_push_approval.py `
  tests/unit/test_merge_approval_feedback.py `
  tests/unit/test_task_audit_and_approval.py `
  tests/unit/test_dashboard_product_surface.py -q

.venv\Scripts\python.exe -m ruff check app/routes app/rendering app/schemas app/services app/main.py
node --check app/static/dashboard.js
git diff --check
```

补充人工检查（Verifier 记录输出/截图）：
- 启动应用，访问 `/dashboard`，逐页打开新增产品页面，确认空数据态不造假。
- 1280 与 390/400 视口截图；键盘 Tab 可达新增控件；console 0 error。
- `git status --short` 与 HEAD SHA 必须写入证据包。

## 5. Forbidden

- 改/删/弱化任何现有断言、阈值、超时或 CI 配置。
- 关 lint/typecheck 消警，跳测试不记录。
- 改 delivery 状态机、审批判定、鉴权 middleware、飞书回调或既有 CLI 行为。
- 编造指标、审批记录、PR/checks 状态或截图。
- 在 `product-intro-moa-gateway` 或主工作区写代码；旧展示层改动不并入本批。
- Implementer 自宣通过；无独立 Verifier 证据与人审签收就提交/开 PR/合并。
- 新增生产依赖或外部 CDN（会触发更高档链路）。

## 6. 流程

1. owner 签收本契约。
2. 派独立 Implementer 在新 worktree 实现；实现方不得改本契约。
3. 完成后由全新会话的 Verifier 按第 4 节重跑，产出 HEAD SHA + `git status --short` + 截图证据。
4. 人审四问：真实数据边界 / 审批与鉴权边界 / 窄屏与可访问性 / 回退路径。
5. owner 书面签收后才提交、开 PR 或合并；任一硬性禁令发生即验收失败。
