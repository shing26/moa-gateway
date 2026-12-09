# ADR-045：审批与交付运营中心（只读聚合 + abandon-only 写入口）

- 状态：已接受（2026-12-10，随 W-P1 契约冻结实现）
- 关联：ADR-031（受治理的仓库交付 Agent）、ADR-021（审批门控合并）、ADR-038（dashboard 运维写门禁）、ADR-044（受保护证据路径）
- 契约：`plans/w-p1-approval-center.md`（v1.0，冻结）

## 背景

产品面已有四个只读页（审批队列、DeliveryRun、证据链、PR/CI），但**不能处理任何事**：
路由全部 GET，审批队列里没有关闭/收口动作。真实数据里积压的是已终结但无人收口的
运行（全量 242 条 run 中 231 条非 `merged`，其中 `abandoned` 76 条、`approval_timed_out`
28 条）；审批历史散落在审计 JSONL 里，没有产品面，也没有冻结口径。看得到、关不掉，
是当前最具体的运营缺口。

## 决策

1. **只读聚合层独立成纯函数模块**：`app/services/approval_metrics.py` 只接收显式目录
   与时间参数，不 import FastAPI、不读环境变量、不写状态。路由层负责 HTTP 形状与鉴权，
   服务层（`app/services/product_surface.py`）只做 `settings` 适配。窗口、cohort、时延、
   覆盖、心跳存活的口径全部写死在契约 §3.4，缺失语义为 `null`（未采集）而非 `0`。

2. **唯一写动作是 `abandon`**：复用既有领域服务
   （`apps/code_review_pipeline/delivery/abandon.py`）的每仓库锁、状态机守卫、合并记录
   supersede、幂等与审计；Web 路由只做三件事——独立审批令牌闸
   （`X-HITL-Approver-Token`，fail-closed，insecure 不绕过）、audit adapter（补
   `action="abandoned"` 与 `route` 字段）、失败码到 HTTP 状态的映射。
   **不做 Web 批准/拒绝/合并**：终端通道没有跨进程 decision key；飞书通道新增 Web
   第三通道需要新的认领/幂等/防重放语义，且合并批准会直接触发远端写。

3. **不新增 dashboard / 队列（沿用 ADR-031 决策 8）**：审批中心是既有
   `/dashboard/product/approvals` 的扩展（导航名改为「审批中心」），交付运行台账仍是
   `/dashboard/product/runs` 加筛选；不新增导航项、不新增独立页、不发明 enqueue/排队
   语义（交付由 CLI 同步执行，每仓库一把进程锁，本就没有队列）。读端点只读本地
   run 快照与审计 JSONL，不读 Postgres、不调 GitHub/飞书。

4. **审计经 adapter 注入，不改领域层**：路由提供 `_RouteAbandonAudit` 包装
   `WalDeliveryAudit`，在 `detail` 里补 `action="abandoned"`、`route`；
   `operator` 来自配置 `HITL_WEB_APPROVER_LABEL`，Basic 用户名不作为审批人身份。
   审计失败时 run 已终结 → 返回 502 且 `state_changed=true`，不假装成功、不自动重试。

5. **证据卡一条命令**：`scripts/verify_approval_center.py` 产出
   `report.json/report.md/summary.txt`，live 段只读真实目录，fixture 段标
   `criterion-control` 在临时目录构造；报告绑定 `git.head` 与 `git.status_short`。

## 后果

- 写面扩大到「一个 POST」，但零远端副作用（abandon 不碰 GitHub）；权限失败不消耗
  任何记录，重试安全。
- 读端点的合并审批来自 run 快照的 `merge.transitions` 同步副本，可能滞后于 Postgres；
  页面与口径说明里已标注，本期不为读端点引入数据库依赖。
- 令牌未写入 `.env.template`（既有文档缺口），在
  `docs/acceptance/w-p1-approval-center-live.md` 里写明变量名与用途。
- 若未来要求 Web 批准/拒绝（尤其合并批准），必须另立契约重新评审——那是新的
  审批通道与远端写，不是本决策的延伸。
