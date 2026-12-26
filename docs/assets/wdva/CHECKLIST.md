# Warden 五页视觉对齐 · 逐项核对表（item 270）

- 实现分支：`shing26/wdva-five-pages`（基于 `moa-gateway` `main` `a6823c9`，独立 worktree `wdva-impl`）
- 样板证据分支：`evidence/warden-five-samples-20261224`（commit `275dd001bcfeef1b02a09ee520ad9dd087922581`，`docs/design-samples/` 五张 PNG 字节数/SHA-256/raw 回读均已校验一致）
- 签收门：**未经 Shing 看五页并排图批准（落 item 270）不合并、不发布、不部署**；演示数据不进生产
- 截图环境：1280×800 视口；隔离演示数据目录（临时目录，未入仓）含 6 条 Run Record、3 个有效审计 WAL 文件、3 条 PR 记录；页脚「演示数据」标注保留
- 复验轮次：2026-12-24 第 1 轮 P1 整改（5 项）+ 第 2 轮 P1 整改（P1-R 390px 溢出、P1-E 截图与 HEAD 同步）；本表与全部截图已按第 2 轮整改后的当前 HEAD 重拍/重测

## 证据索引（`docs/assets/wdva/`）

| 页面 | 样板 vs 实现并排图（1280×800） | 实现原图 |
| --- | --- | --- |
| 审批队列（含 dialog 展开态） | `approvals-side-by-side.png` | `impl-approvals-dialog.png`（dialog 展开）、`impl-approvals-no-dialog.png`（无弹窗态） |
| — 自审批置灰行证据 | — | `approvals-self-blocked-row.png` |
| DeliveryRun 列表 | `runs-side-by-side.png` | `impl-runs.png` |
| Run 详情 | `run-detail-side-by-side.png` | `impl-run-detail.png` |
| 证据链 | `evidence-side-by-side.png` | `impl-evidence.png` |
| PR/CI 状态 | `pr-ci-side-by-side.png` | `impl-pr-ci.png` |
| 移动档 390×844（P1-R 证据） | （非并排，390×844 视口） | `mobile-390-approvals.png`、`mobile-390-runs.png`、`mobile-390-run-detail.png`、`mobile-390-evidence.png`、`mobile-390-pr-ci.png` |

## P1 整改对照（验证退回 5 项）

| P1 | 问题 | 整改结果 | 证据 |
| --- | --- | --- | --- |
| P1-1 | 超出 allowed paths（routes/services/既有测试） | 已回退 `app/routes/product_surface.py` 与 `app/services/product_surface.py` 到 `main` 基线（相对 `main` 无 diff）；聚合全部移入 `app/rendering/*_html.py`。既有测试仅更新 1 行导航标签断言（契约由「审批中心」改为「审批队列」），并新增渲染层回归测试（P1-2 要求）；生产代码只改呈现层 | `git diff main --stat`；`tests/unit/test_dashboard_product_surface.py`；`tests/unit/test_warden_render_regressions.py` |
| P1-2 | `git_push/ok` 被误渲染为门禁拦截 | 拦截判定改为仅 `AgentStep.outcome == "rejected"`；`ok` 渲染 ✓、`failed` 渲染 ✗、`rejected` 才显示红底「⊘ 门禁拦截」 | `app/rendering/product_html.py` `_is_gate_blocked_call`；`test_git_push_ok_renders_success_not_gate_blocked` / `test_git_push_rejected_renders_gate_blocked` |
| P1-3 | 自审批置灰依赖 Run Record 不存在的字段 | 渲染层改为与后端审批闸同源：读取 `app.state.p2_session_store` 的 HITL `delivery_payload.operator_login`，与 `settings.hitl_web_approver_label` 比较且校验 `GITHUB_APPROVER_LOGINS` 白名单；Run JSON 不注入 fake 字段。演示环境 `run-1043` 以真实 HITL 记录（operator_login=alice == Web approver alice）复现置灰行 | `_push_self_approval_blocked` / `_hitl_operator_login`；`test_push_self_approval_reads_hitl_delivery_payload`；`approvals-self-blocked-row.png` |
| P1-4 | 证据链关键事件缺 run id / PR / 证据数 / checks 详情 | 证据页直接读取原始审计行（最近 20 条），结合真实 Run Record 渲染详情：`run-xxxx · PR #… · 已合并 · 证据 N 项 · checks 全绿（ci_state=success）` 等；无字段不编造 | `evidence-side-by-side.png` / `impl-evidence.png`；`test_evidence_event_detail_carries_run_pr_checks_and_evidence` |
| P1-5 | 「门禁口径」卡超出 1280×800 首屏 | 自审批置灰行的红字注记并入行内第二行（与样板一致，不再额外增加一行），并压缩卡片纵向间距；DOM 实测 `.approval-gates-panel` top=617.33 / bottom=767.83，三行末行 bottom=754.83，均落在 800px 内 | `impl-approvals-no-dialog.png`；`approvals-side-by-side.png`；下方 DOM 实测 |

## P1 第 2 轮整改对照（复验退回 2 项）

| P1 | 问题 | 整改结果 | 证据 |
| --- | --- | --- | --- |
| P1-R | 390px 移动档五页横向溢出（本 PR 回归：Warden 追加的 `.app-shell` 216px 双列规则无条件生效，覆盖 `@media (max-width: 960px)` 单列布局） | 将 Warden 的 `.app-shell`（`216px minmax(0, 1fr)`）与 `.sidebar` 桌面间距规则收进 `@media (min-width: 961px)`；移动端恢复原有单列布局，1280×800 桌面布局不变。修复后 390×844 五页实测 `bodyScrollWidth == clientWidth == 390` | `app/static/dashboard.css`；`mobile-390-*.png`；下方 390 实测 |
| P1-E | 仓库截图与当前 HEAD 不一致 / 需按 HEAD 重拍 | 在 P1-R 修复后的当前 HEAD 上重启隔离演示服务（心跳 60s 窗口内）重拍五页 1280×800 并排图与实现原图（含审批 dialog 展开态、无弹窗态、自审批置灰行），并新增 5 张 390×844 移动档证据图。DOM 实测审批页 `details.nav-group.open=true`、9 个维护者入口，截图侧栏展开可见；其余四页 `open=false` | `docs/assets/wdva/*.png`（已按本轮 HEAD 重拍）；下方 DOM 实测 |

## 共性问题（五页）

| # | 规格 | 结果 | 证据 / 说明 |
| --- | --- | --- | --- |
| C1 | 服务端渲染 Dashboard（`product_html.py`/`dashboard_html.py` + 原生 JS/CSS），不引入 SPA/框架 | 通过 | 生产代码仅改 `app/rendering/*_html.py`、`app/static/dashboard.css`/`dashboard.js`；`app/routes`、`app/services` 相对 `main` 无 diff；聚合与补齐逻辑均在 rendering 层内完成 |
| C2 | 外壳：深青绿 M 方标 + `Agent Gateway / v0.1.0 · 管理后台`；产品任务四项（审批队列带待审计数角标 / DeliveryRun / 证据链 / PR/CI 状态）；浅青绿当前页高亮；分隔线下「维护者工具」9 项折叠组；栏底「本地模式 · 鉴权已启用 · 数据仅本机可见」 | 通过 | 六张截图左侧栏一致；角标 `#nav-pending-count`=3（DOM 实测），四产品页 `nav_pending_count` 均由审批队列只读计数注入；维护者工具为 `<details class="nav-group">`，审批页展开、其余四页收起（与样板一致） |
| C3 | 顶栏：大标题 + 副标题；右「系统健康」绿 pill +「刷新」；Run 详情另带「← 返回列表」在 pill 左 | 通过 | 各并排图顶栏；DOM 实测 `back="← 返回列表"` |
| C4 | 数字口径：只上屏 Run Record/审计链已有真实字段，无记录不填 mock；页脚「演示数据」保留 | 通过 | 空态文案与「无记录时不填充 mock」注记保留；计数来自 `build_run_list`/`build_evidence_chain`/`build_pr_ci` |
| C5 | 状态色只承载状态含义（待推送黄/待合并蓝/已合并、通过绿/已退回、失败、自审批拦截红/门禁拦截红底）；等宽字体用于 id/命令/分支/哈希 | 通过 | `dashboard.css` 状态 pill 配色 + `.mono` 字段；见并排图 |
| C6 | 390px 移动档不破坏响应式；1280×800 并排为准 | 通过（五页实测） | P1-R 修复后 390×844 逐页实测 `bodyScrollWidth == clientWidth == 390`（审批 / DeliveryRun / Run 详情 / 证据链 / PR-CI 全部 390/390）；单列布局与响应式断点（960/640）恢复；证据图 `mobile-390-*.png` |

## 1. 审批队列（`sample-warden-approvals.png`，含 dialog 展开态）

| # | 规格 | 结果 | 证据 / 说明 |
| --- | --- | --- | --- |
| A1 | 标题「审批队列」+ 副标题「待推送 / 待合并审批与门禁状态」 | 通过 | `approvals-side-by-side.png` 右图 |
| A2 | 指标条四格：待审批总数 / 待推送审批 / 待合并审批 / 数据来源 Run Record | 通过 | 四格实测 3 / 2 / 1 / Run Record（隔离演示数据真实计数） |
| A3 | 队列卡标题 + 右注记「仅列出状态为待推送 / 待合并的 DeliveryRun，无记录时不填充 mock」 | 通过 | 并排图 |
| A4 | 行卡：待推送/待合并 chip + run id · 动作标题（推送 branch、合并 PR # · branch）→ 验证命令 · 退出码 · 证据项 → expires_at 剩余分钟/无有效期字段 + 真实白名单门禁状态；右侧「批准推送」或「批准合并」（深青绿主按钮，按状态二选一）+「拒绝」+「证据」 | 通过 | 并排图；`_queue_card` 按 `approval_type` 条件渲染；按钮为「批准推送/批准合并 + 拒绝 + 证据」，无「批准/退回」双按钮 |
| A5 | 自审批行红底置灰：操作者与发起者相同 → 批准/拒绝禁用（仅「证据」可点），红字注记；不隐藏该行 | 通过 | `approvals-self-blocked-row.png`；DOM 实测 `selfRows=1, disabledBtns=2`，按钮状态 `批准推送:disabled / 拒绝:disabled / 证据:enabled`；真实 HITL (`delivery_payload.operator_login=alice` == Web approver `alice`) 复现；`approvals-side-by-side.png` 右图第三行 |
| A6 | 点击批准/拒绝先弹 dialog：标题「批准合并/批准推送/拒绝 · run id」+ 上下文行 + 决定原因必填 textarea + 审批令牌必填 password + 合并勾选确认「确认合并：我已核对证据与 checks，同意执行合并」+ 取消/确认按钮；原因、令牌未填或合并未勾选不得提交 | 通过 | `approvals-side-by-side.png`（样板与实现均为 dialog 展开同构图）；DOM 实测 `open=true, title=批准合并 · run-1039, context=合并 PR #128 fix/evidence-chain · checks 全绿, confirmDisabled=true, reasonRequired=true, tokenType=password, tokenRequired=true`；`tests/unit/test_approval_execution_ui.py` 通过 |
| A7 | 下区「门禁口径」三行：过期 / 白名单 / 自审批，左项名右口径；口径文案以原版实现为准、不编造 | 通过 | 并排图底部完整三行；DOM 实测卡 top=617.33 / bottom=767.83，三行 bottom=689.83 / 722.83 / 754.83（<800）；演示环境配置 `HITL_APPROVER_IDS` 与 `FEISHU_OPERATOR_OPEN_ID`，显示 `已配置（1 人）` / `可校验（approver ≠ operator）` |

## 2. DeliveryRun 列表（`sample-warden-runs.png`）

| # | 规格 | 结果 | 证据 / 说明 |
| --- | --- | --- | --- |
| R1 | 标题「DeliveryRun」+ 副标题「运行详情、验证命令与审批时间线」 | 通过 | `runs-side-by-side.png` |
| R2 | 指标条两格（铺满）：Run 总数 / 数据来源 Run Record | 通过 | 并排图；`.stat-band` auto-fit 两格等宽铺满 |
| R3 | 列表卡标题 + 右注记；筛选 pill 行：全部 / 待推送审批 / 待合并审批 / 已合并 / 已退回（真实计数、点击筛选保留） | 通过 | DOM 实测 pills=全部 6 / 待推送审批 2 / 待合并审批 1 / 已合并 2 / 已退回 1；`?state=` 筛选链接保留 |
| R4 | 表头 Run ID / 状态 / 分支 · PR / 验证命令 · 退出码 / 证据 / 更新；行卡含状态 chip、非 0 退出码红字、证据项、更新时间、右箭头，整行可达详情 | 通过 | 并排图；`test_dashboard_product_surface.py` 链接与退出码断言通过 |
| R5 | 自审批拦截行红底高亮 + 卡底红字注记「run-… 操作者与发起者相同，自审批已拦截（见审批队列）」 | 通过 | 并排图：run-1043 行红底，卡底红字注记在同一张 1280×800 首屏内 |

## 3. Run 详情（`sample-warden-run-detail.png`）

| # | 规格 | 结果 | 证据 / 说明 |
| --- | --- | --- | --- |
| D1 | 标题「DeliveryRun 详情」+ 副标题「run id · 运行详情、验证命令与审批时间线」；顶栏「← 返回列表」+ 系统健康 + 刷新 | 通过 | `run-detail-side-by-side.png`；DOM 实测 `back=← 返回列表` |
| D2 | 指标条四格：状态（状态色）/ 分支 / 验证命令 · 退出码（绿/红）/ 证据 · 变更（N 项 · N 文件） | 通过 | 并排图：待推送审批 / feature/approval-gate / pytest -q · 退出码 0 / 4 项 · 14 文件（真实字段派生） |
| D3 | 左宽「工具调用」卡（时间 + 工具名 + 参数/摘要 + ✓；git_push 被拦截行红底红「门禁拦截」）；右「审批时间线」四节点（门禁拦截红点 → 进入审批队列橙点 → 批准/拒绝灰点 → 执行灰点）；未发生以「—」占位，不伪造时间 | 通过 | 并排图；DOM 实测 `tools=5, blockedTools=1, timeline=4`；仅 `outcome=rejected` 的 `git_push` 行红底，`outcome=ok` 渲染 ✓（回归测试覆盖）；未发生节点时间为「—」 |
| D4 | 下区左「验证命令」卡（退出码 chip + 深色命令条 + 输出摘要 + 注记）；右「证据项」卡（✓/○ 清单，末项「审批决定与原因（待记录）」○） | 通过 | 并排图；DOM 实测 `evidence=4`；完整过程时间线保留在折叠区「完整过程时间线与字段来源」 |

## 4. 证据链（`sample-warden-evidence.png`）

| # | 规格 | 结果 | 证据 / 说明 |
| --- | --- | --- | --- |
| E1 | 标题「证据链」+ 副标题「审计链校验、关键事件与 Run Record 链接」 | 通过 | `evidence-side-by-side.png` |
| E2 | 指标条四格：审计文件 / 断裂文件（0 绿）/ 关键事件 / Run Record | 通过 | 并排图：3 / 0 / 15 / 6（隔离演示数据真实聚合） |
| E3 | 「审计链校验」卡：✓ 链完整 / ✗ 链异常 pill + 右注记复用 `app.audit.wal.verify_audit_dir`（最新 5 个）；文件行（绿/红点 + audit-*.jsonl + 条数 · 哈希链连续 + ✓/✗）；卡底「手工复现」+ `python scripts/verify_audit_chain.py` | 通过 | 并排图；断裂态如实红标（复用 `broken_line`，不假绿）；本地 `verify_audit_dir` 返回 3 文件 `(None, 4/5/6)` |
| E4 | 下区左「关键事件」（最近 20 条审计记录，自动派生 + 竖线节点；每行含时间 + 事件名 + `run id · PR/证据/checks` 详情）；右「Run Record 链接」+「PR / CI 状态」小节 + 注记「只展示 Run Record 已有字段；不发起 GitHub 实时调用」 | 通过 | 并排图；DOM 实测 `files=3, events=15, prRows=2`；事件行示例 `run-1036 · PR #126 · 已合并 · 证据 4 项 · checks 全绿（ci_state=success）`、`run-1039 · PR #128 · 退出码 0 · 证据 4 项`、`run-1035 · PR #129 · 验证命令退出码 1 · 已退回 · 审批人 bob`；PR 行 `PR #128 checks 全绿 · 可合并` / `PR #129 ci_failing · 2 项失败` |

## 5. PR/CI 状态（`sample-warden-prci.png`）

| # | 规格 | 结果 | 证据 / 说明 |
| --- | --- | --- | --- |
| P1 | 标题「PR/CI 状态」+ 副标题「PR 链接、checks 与合并就绪度」 | 通过 | `pr-ci-side-by-side.png` |
| P2 | 指标条两格（铺满）：PR 记录 / 数据来源 Run Record | 通过 | 并排图：PR 记录 3 / Run Record |
| P3 | 状态卡：PR #（深青绿）+ 分支 · run id + 右状态 pill（`ci_state = success` 绿 / `ci_failing · N 项失败` 红 / 已合并灰）+ ↗ 外链；就绪度行（蓝待合并审批 / 红未就绪 / 灰合并审批已通过）；checks 三列 ✓/✗ + 通过/失败（失败红字） | 通过 | 并排图三卡：PR#128 success 待合并蓝字、PR#129 ci_failing 2 项红字（ci/test、ci/audit-chain 失败，lint 通过）、PR#126 已合并灰字；DOM 实测 `cards=3, checks=9, notes=2` |
| P4 | 卡底两行口径注记（Mergeable 未记录 / Checks 取自 MergeRecord.ci_state / ci_failing；合并执行仍须走审批队列「批准合并」+ dialog；本页只读展示） | 通过 | 并排图底部两行 |

## 边界与冻结项确认

- 后端 API、数据模型、Run Record/审计 WAL、审批闸（条件按钮、dialog 原因/token 必填、合并勾选确认、自审批拦截、白名单/过期口径）、FSM/guard、Basic Auth 鉴权**未改动**。
- 生产代码仅改呈现层（`app/rendering/*_html.py`、`app/static/dashboard.css`/`dashboard.js`）；`app/routes/product_surface.py`、`app/services/product_surface.py` 相对 `main` 无 diff（已回退）。测试仅：既有导航标签断言 1 行按新契约更新为「审批队列」、新增 `tests/unit/test_warden_render_regressions.py`（P1-2/P1-3/P1-4 回归），无生产行为扩展。
- 原版 17 模块入口全部保留可达：维护者折叠组 9 项（概览/实验台/知识库/会话/测试台/请求日志/安全合规/运维/对话）+ 产品组 4 + 详情页（实验台批次详情、Run Record、知识库文档详情、会话详情）。
- **未新造**审计/设置/登录独立页、三列看板、侧栏五项平铺、「新建任务」按钮、批准/退回双按钮。
- 演示数据只存在于截图用临时目录（`%TEMP%\wdva-demo-data`），**未入仓、未进生产**；页脚「演示数据」标注保留。
- **未合并、未发布、未部署**；等 Shing 看五页并排图批准落 item 270。

## 本地验证记录

- `python -m ruff check app tests/unit/test_warden_render_regressions.py tests/unit/test_dashboard_product_surface.py` → All checks passed。
- 相关回归（16 个测试文件，覆盖新增渲染回归、审批执行 UI、审批队列/详情/证据/PR-CI、路由、静态 JS/CSS、概览诚实性、鉴权、配置一致性、审计链/字段覆盖、推送审批登记与飞书推送审批）：**288 passed, 2 skipped**（12.42s）。
- 新增渲染回归（`tests/unit/test_warden_render_regressions.py`，5 条）：`git_push/ok` 渲染 ✓ 不显示门禁拦截、`git_push/rejected` 红底门禁拦截、`git_push/failed` 渲染 ✗、HITL `delivery_payload.operator_login` 自审批判定、自审批行按钮禁用、证据事件详情含 run id/PR/证据/checks。
- 五页 DOM 校验（无头 Chrome CDP，1280×800，隔离演示数据）：角标 3；审批页 `queueRows=3, selfRows=1, disabledBtns=2`；`.approval-gates-panel` top=617.33 / bottom=767.83，三行 bottom=689.83 / 722.83 / 754.83（均 <800）；dialog `open=true`、标题「批准合并 · run-1039」、上下文「合并 PR #128 fix/evidence-chain · checks 全绿」、`confirmDisabled=true`、`reasonRequired=true`、`tokenRequired=true`；runs pills 6/2/1/2/1、行 6、自审批行 1；详情 `tools=5, blockedTools=1, timeline=4, evidence=4, back=← 返回列表`；证据链 `files=3, events=15, prRows=2`；PR-CI `cards=3, checks=9, notes=2`。
- 第 2 轮整改后复跑：`python -m ruff check app tests/unit/test_warden_render_regressions.py tests/unit/test_dashboard_product_surface.py` → All checks passed；`pytest` 6 个相关测试文件（渲染回归、product surface、路由、静态 JS/CSS、审批执行 UI、概览诚实性）→ **78 passed, 2 skipped**（5.82s）。
- P1-R 390×844 DOM 实测（无头 Chrome CDP，隔离演示数据）：`approvals bodyScrollWidth/clientWidth=390/390`、`runs 390/390`、`run-detail 390/390`、`evidence 390/390`、`pr-ci 390/390`（修复前为 460/600/523/527/564）。
- P1-E 1280×800 重拍 DOM 实测：审批页 `details.nav-group.open=true`、`maintainerLinks=9`（概览/实验台/知识库/会话/测试台/请求日志/安全合规/运维/对话）；其余四页 `open=false`；队列行按钮 `[批准推送/拒绝/证据, 批准合并/拒绝/证据, 批准推送/拒绝/证据]`，自审批行 `批准推送:disabled / 拒绝:disabled / 证据:enabled`；`.approval-gates-panel` top=617.33 / bottom=767.83（三行 bottom 689.83 / 722.83 / 754.83）；dialog `open=true / 批准合并 · run-1039 / confirmDisabled=true`。
- 审批写动作只在隔离演示数据上验证，未触发真实推送/合并；全量 `pytest tests/unit` 与 CI 结果以 PR 检查页为准（本表不预判 CI 结论）。

## 已披露偏差（均为数据/口径差异，非版式偏离）

1. **演示计数不同**：隔离种子为 6 条 Run（待推送 2 / 待合并 1 / 已合并 2 / 已退回 1）、3 个审计文件（4/5/6 条）、3 条 PR 记录（128/129/126）；样板为 12/5/3。计数是真实聚合值，未按样板填 mock。
2. **证据项计数**：队列/详情按实际可列证据项显示 3–4 项，样板为 6/9 项。
3. **白名单行文案**：样板写「白名单命中」；实现按原版门禁口径显示真实配置状态，演示环境配置 `HITL_APPROVER_IDS=ou_approver_demo`，行内显示「白名单 已配置（1 人）」，门禁口径卡显示「已配置（1 人）」。
4. **工具调用时间列**：Run Record `attempts[].steps` 不记录逐 step 绝对时间，服务层如实置空，页面显示「未记录」；样板为演示时间 21:36:02 等。未伪造时间。
5. **审批时间线首节点时间**：同上，`git_push` 拦截节点时间为「未记录」；未发生节点以「—」占位。
6. **PR/CI 的「合并审批已通过 · 证据 N 项」**：N 由 Run Record 字段派生（验证命令 + 工具调用 + merge 可列证据项），演示数据为 4 项，样板为固定 9 项；`ci / lint` 在 `ci_failing` 有明细时按明细显示通过/失败，无明细时非 `ci_state=success` 显示「未采集」。
7. **审批队列排序**：自审批拦截行置底（与样板一致），其余按 `updated_at` 降序。
8. **维护者工具展开态**：审批页默认展开、其余四页默认收起以对齐样板，仍为可折叠 `<details>`。
9. **合并确认按钮禁用态**：未勾选「确认合并」时确认按钮置灰禁用（契约强制），样板视觉为可点深色。
10. **保留的原版折叠区**：审批页底部保留「数据状态与窗口指标」「口径与边界」「证据与复核」「审批历史与证据复核」折叠区，Run 详情保留「完整过程时间线与字段来源」，均默认收起，不改变首屏构图。
11. **自审批判定边界**：推送自审批以真实 HITL `delivery_payload.operator_login` 与 Web approver label 比较（与 `approval_execution.identity_error` 同口径），可离线复现；合并自审批的后端口径是提交时实时读取 GitHub PR author，页面只读且不发起 GitHub 调用，因此不在渲染期预判/置灰合并行，仍由后端 POST 闸门返回 `self_approval` 409 拦截。未向 Run JSON 注入任何不存在字段。
12. **审批队列口径注记**：为满足 1280×800 首屏完整显示门禁口径三行，移除了旧版卡片底部重复的「审批队列口径」注记（样板无此段）；口径文案仍保留在门禁口径卡与页内折叠区。
