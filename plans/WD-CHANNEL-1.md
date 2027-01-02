# WD-CHANNEL-1 Warden 收窄为 Agent 交付渠道审批层

**批准留痕**：Shing 2027-01-02 已批准按优先级派工四批核心项目改进（owner's agent handoff `msg_96ed7984f037`，第一优先 WD-CHANNEL-1；本批收口后依次 OS-ALERT-1、AC-SIGNAL-1、NX-REDIS-1）。
**仓库**：moa-gateway（Warden）；开工基线 `main` @ `66d5670d95dc66cd50ce386e49159e8b898147ad`（开工先 `git fetch ssh443 main` 记录实际基线 SHA）。
**交付方式**：独立 worktree `wd-channel-1` / 分支 `shing26/wd-channel-1` / 单个 PR 指向 `main`；实现 worker 与独立 Codex Verifier 分离会话；一批次一 run。

## 目标（只做这一层）
Warden 收窄为 **Agent 交付渠道审批层**：Agent 产出证据 → 推到 IM（飞书）→ 人在 IM 里批/拒 → 全程留痕并与证据链打通。既有能力不回归，不做平台化扩张。

## Allowed paths（仅这些；需要扩范围先回报，不得先改后报）
- `app/channels/`（飞书卡片/事件/签名/长连接客户端，含新增文件）
- `app/routes/feishu.py`、`app/routes/webhook.py`（仅渠道动作共用处理所需接线）
- `app/services/approval_execution.py`、`app/services/approval_metrics.py`（如需审批闸门/统计复用）
- `app/audit/`（渠道决策审计字段、证据链关联）
- `app/config.py`、`.env.template`、`README.md`、`docs/`（配置与文档/ADR）
- `apps/code_review_pipeline/delivery/`（推送/合并审批卡、端口、证据摘要装配）
- `apps/code_review_pipeline/notifications/merge_notifier.py`、`apps/code_review_pipeline/task_audit.py`（合并审批卡与人工决策审计）
- `app/cli.py`（仅当现场真单接线必须）
- `pyproject.toml`、`uv.lock`（仅当引入飞书官方 SDK / 长连接依赖）
- `scripts/`（新增只读现场验证/证据脚本）
- `tests/`（新增/调整直接相关测试）
- `plans/WD-CHANNEL-1.md`（本契约冻结）
- `app/routes/product_surface.py`、`app/schemas/product_surface.py`、`app/services/product_surface.py`（经 item 296 契约修正案 am.1 批准：仅证据链投影渠道审批字段与按 `run_id`/`hitl_id` 只读查询所需的最小改动，不改其它行为）

## 冻结要求

### A. 一个渠道真接（飞书优先，复用 Aftercare 活体经验：官方 SDK 长连接，零公网暴露）
1. 渠道接收走 **飞书官方 SDK 长连接**（出站 WSS；复用 Aftercare 做法：心跳/重连由 SDK 承担）：接收卡片回传动作（`card.action.trigger` 等同义事件）；**不依赖公网回调地址 / 隧道 / 新开入站端口**。
2. 长连接有显式开关与凭据校验（缺 `FEISHU_APP_ID`/`FEISHU_APP_SECRET` 时 fail-closed：不假装在线、不打印凭据）；启动/重连/事件日志不含 secret/token。既有 `/feishu/event` HTTP 回调路径保留且不回归（测试覆盖）。
3. 长连接事件与既有 HTTP 回调 **共用同一套决策处理逻辑与闸门**，不复制两套。
4. 事件幂等：同一 `event_id`/`message_id`/同一卡片的重复投递或重复点击只生效一次。
5. 文档/ADR：写明长连接零暴露形态、开关与配置、闸门与审计口径；README 定位与本批一致（不夸大）。

### B. 审批卡片：证据摘要 + 批准/拒绝
1. 推送审批与合并审批各自独立卡片（`gate=push` / `gate=merge`）；卡面含**证据摘要**（至少：run_id、repo、branch/PR、HEAD SHA、bundle_hash/patch_hash、验证结论（verify exit / verifier 结论 / 测试摘要）、变更文件数、发起方/operator、过期时间），以及「批准」「拒绝」按钮。
2. 证据摘要从 run / 证据链既有只读数据派生（单一来源），不手填；bundle_hash、HEAD SHA 完整显示、不截断；卡片点击回传值只带单据标识（hitl_id/gate/trace_id），不携带可伪造的决策或身份。
3. 卡片有终态更新：批准/拒绝/过期/作废后更新卡片显示（尽力而为，失败不影响已生效决策与审计）。
4. 既有通知卡/失败升级卡/聊天 HITL 卡不回归。

### C. 渠道动作上的审批闸门（approver≠operator、推送与合并分开批）
1. **凭据与身份**：渠道动作必须证明来自飞书可信通道（长连接事件/验签回调）；操作者 open_id 在审批人白名单（`HITL_APPROVER_IDS`；合并审批同口径）内，否则拒绝且**不消耗单据**；身份缺失 fail-closed。
2. **approver ≠ operator**：每张单据显式记录可证明的 operator（发起方/Agent 或人，来源从 run/单据记录读取，不信任卡片回传）；渠道动作计算 approver 的规范身份与 operator 比较；同一人 → 拒绝（`self_approval`），不写通过决定、不改状态、写拒绝尝试审计、卡片提示；无法建立映射/无法证明不同人 → fail-closed（`operator_unverified`）。需要人类身份映射时（如 open_id ↔ GitHub login / operator open_id）在配置中显式声明，不猜。
3. **分开批**：推送批准与合并批准是两张单、两个 decision；gate 不匹配的卡片动作必须拒绝（`wrong_gate`）；推送批准不得使合并单生效，反之亦然。合并批准绑定 PR 当前 HEAD（与卡片/单据 head_sha 一致）及 run/bundle，不一致拒绝（`head_mismatch`/`bundle_mismatch`）。
4. **幂等**：并发/连点同一卡片只有一个生效（原子认领），其余得到已处理（`already_claimed`/`already_decided`），不改状态、不重复审计。
5. **超时**：单据过期后点击 → 拒绝（`expired`），不改状态为通过、不执行推送/合并，卡片置失效，写审计。
6. 活体真单与负向实测中**不得用 `GATEWAY_ALLOW_INSECURE=1` 等 insecure 放行路径**充当通过证据（审计 gate 不得是 `insecure_*`）；insecure 行为仅限既有单测回归。

### D. 渠道批准/拒绝事件落审计并与证据链打通
1. 每次渠道动作落**审计链记录**（复用既有审计/哈希链机制），包含：`channel=feishu`、`gate`、`decision`（approve/reject）、结果（applied/denied）与原因门（`self_approval` / `not_allowlisted` / `operator_unverified` / `wrong_gate` / `bundle_mismatch` / `head_mismatch` / `expired` / `duplicate` 等）、approver open_id、operator 身份、run_id、trace_id、bundle_hash、head_sha、卡片 message_id、event_id、`identity_verified`、时间戳。
2. 生效的 approve/reject 与所有拒绝尝试都写可查询审计；不重复写，不以纯日志替代审计。
3. **与证据链打通**：Warden 证据链（现有证据链 API/页面）能查到该单据的渠道审批事件，并与 run/bundle/HEAD/验证证据按同一组标识关联；提供只读命令/脚本按 run_id 或 hitl_id 回读「渠道审批事件 + 证据链记录」（供 Verifier 复核）。
4. 旧审计记录/旧 `HitlRequest` 兼容（缺字段可读）；既有 web/github/terminal 审批与 dashboard 口径不回归。

### E. 活体真单（Shing 本人签收）+ 负向实测
1. 用 `.env` 里的真实飞书凭据，通过 **长连接（零公网暴露）** 发出真实审批卡（真实证据摘要：本批 PR 或真实交付证据），送达 Shing 的飞书（目标会话/审批人按既有配置）。
2. **Shing 本人在飞书点「批准」** → 长连接收到 → 闸门通过（approver=Shing，operator 为可证明的 Agent/发起方，与 Shing 不同人）→ 决策生效 → 卡片刻终态 → 审计与证据链可回读。保留实测证据：时间（HKT/UTC）、message_id、event_id、审计 id、证据链回读输出、卡片终态（截图或 API 回读）。
3. 负向用例实测（逐项有证据，不得只写“已测”）：
   - 自批拒绝：approver == operator 的卡片动作被拒（`self_approval`），状态不变、审计留痕；
   - 超时：过期单据点击被拒（`expired`），卡片失效、无通过决定（可用短 TTL 现场单据实测）；
   - 重复点击：同一卡片连点/重投第二次被拒（`already_claimed`/`already_decided`），只生效一次、只一条决定审计；
   - （尽量）gate 错配与 bundle/HEAD 不一致拒绝。
   负向用例允许「真实长连接事件 + 受控单据」组合实测；每条给出真实时间戳与审计回读。
4. 若现场飞书应用缺少「长连接 + 卡片回传交互」能力或凭据不可用：**记录精确阻塞证据**（命令、报错原文、时间、缺失项），不得伪造、不得改为公网暴露；未真跑通不得宣称完成。

## 契约补充 F（Shing 2027-01-02 批准；渠道统一接口 + 钉钉适配器 mock 验证）

> 边界：不新增公网入口/入站端口；钉钉适配器 **mock-only**——不真接钉钉、不注册测试组织、不接公网回调、不申请/填写真实钉钉凭据（`.env.template` 仅写配置项说明）。不阻塞 v6 真单。

### F.1 渠道层统一接口（渠道无关三件事）
核心审批 / 闸门 / 审计 / 证据链只依赖统一渠道接口与适配器标识（`channel` 字段来自 adapter，不硬编码 `feishu`；旧 record / 旧调用缺省 `channel` 兼容为 `feishu`）：
1. **发审批卡**：证据摘要（run_id、repo、branch/PR、完整 HEAD SHA、bundle_hash/patch_hash、verify exit / verifier 结论 / 测试摘要、变更文件数、operator、过期时间）+ 批准/拒绝按钮 + 终态更新（批准/拒绝/过期/作废）。
2. **收回调/事件**：官方格式解析 + 验签/可信来源校验 + 归一化为统一决策动作（`CardAction`，带适配器 `channel`、hitl_id、gate、trace_id、operator_id、message_id、event_id、source）；同一 `event_id`/同一卡片重复投递或重复点击只生效一次，并做重放防护。
3. **身份映射**：渠道用户 → 规范审批人/操作者身份（`<channel>:<user_id>` 或显式映射），支撑 approver≠operator（`self_approval` / `operator_unverified`）；白名单按适配器命名空间解析（飞书 `HITL_APPROVER_IDS`；钉钉 `DINGTALK_APPROVER_IDS`，未配置时回退 `HITL_APPROVER_IDS`）。

### F.2 适配器与边界
- **飞书**（第一个适配器，真接 + 活体真单）：`app/channels/feishu_adapter.py` 实现统一接口，复用既有 `feishu_cards` / `feishu_actions` / `feishu_signature` / 官方 SDK 长连接；`channel="feishu"`。
- **钉钉**（mock-only）：`app/channels/dingtalk.py` 实现统一接口：
  - 互动卡片模板（证据摘要 + 批准/拒绝按钮 + 终态模板；按钮只带单据标识 hitl_id/gate/trace_id，不携带可伪造的决策或身份）；
  - 官方回调格式解析（`type=actionCallback`、`content` JSON 的 `cardPrivateData.actionIds/params`、`userId`、`cardInstanceId/outTrackId`、`spaceId`）；
  - 验签（请求头 `timestamp` + `sign`：`sign = base64(HMAC-SHA256(secret, timestamp + "\n" + secret))`）+ 时间戳窗口（默认 ±300s）+ 重放账本（同一 timestamp+sign 只受理一次）；未配置 secret 时 fail-closed；
  - 身份映射（`dingtalk:<userId>`，或 `DINGTALK_IDENTITY_MAP` 显式映射 `userId=canonical`）；
  - 默认 outbound 关闭（`DINGTALK_OUTBOUND_ENABLED=0`，mock-only 不发任何钉钉网络请求）。

### F.3 验收补充
- 钉钉 mock 回调样本「批准 / 拒绝 / 自批拒绝」全部走统一接口 → `evaluate_card_action` 闸门 → `_process_card_action` → 审计链/证据链（审计 `channel=dingtalk`、`gate_mode=allowlist`，不得为 `insecure_*`）；自批拒绝写 `self_approval`、不产生通过决定。
- 钉钉负向：验签失败（`bad_signature`）、缺少签名（`missing_signature`）、时间戳过期（`timestamp_expired`）、重放（`replay`）、缺 secret（`secret_missing`）均被拒且不产生决策/生效审计。
- 飞书既有长连接/HTTP 回调/旧卡/旧记录不回归；`channel` 不再硬编码为 `feishu`。
- 文档/ADR：ADR-047 增补统一接口与两适配器边界（飞书真接、钉钉 mock-only）；`.env.template` 增补钉钉配置项说明（空白/占位，无真实凭据）。
- 验证命令：`.venv/Scripts/python.exe -m pytest tests/unit/test_channel_adapters.py -q`；回归/全量命令沿用上方列表。

### F.4 允许路径
沿用上方 Allowed paths：`app/channels/`、`app/routes/feishu.py`、`app/audit/`、`app/config.py`、`.env.template`、`docs/`、`plans/WD-CHANNEL-1.md`、`tests/`（含 am.1 批准的三个 `product_surface` 文件，仅证据链只读扩展）；不新增其它路径。

## 验收标准
- A–D 实现 + 测试覆盖（含新增单测/路由/长连接事件处理测试、并发/重复/超时/自批/错配用例）。
- E 真单跑通证据（Shing 本人飞书批准）+ 自批/超时/重复点击负向实测证据；证据包落本 item。
- 窄测 + 相关回归 + 全量 `tests/unit` 全绿；`ruff check` 绿；`git diff --check` 干净；不删/弱化测试、不 skip、不关 lint/typecheck。
- 独立 Codex Verifier（只读，独立会话）复验 PASS；证据绑定 PR HEAD SHA + `git status --short`。
- 证据包呈 Shing；**Shing 在 item 批准并回读后才合并**；仅合并 PR，不部署/发布/打 tag/删分支。
- 不写密钥/真实凭据进仓库或证据；日志/证据不打印 secret/token。

## Verification commands（实现方与 Verifier 各自亲跑；测试文件名以实现为准并在 PR 说明）
- 窄测：`.venv/Scripts/python.exe -m pytest tests/unit/<相关新测试> -q`
- 相关回归：`.venv/Scripts/python.exe -m pytest tests/unit/test_feishu_route.py tests/unit/test_feishu_push_approval.py tests/unit/test_feishu_cards.py tests/unit/test_feishu_event_parse.py tests/unit/test_feishu_signature.py tests/unit/test_channel_adapter.py tests/unit/test_delivery_approval_port.py tests/unit/test_merge_worker.py tests/unit/test_health_merge_worker.py -q`
- 全量：`.venv/Scripts/python.exe -m pytest tests/unit -q`
- Lint：`.venv/Scripts/python.exe -m ruff check app apps tests/unit/<相关测试>`
- 依赖锁（如改 `pyproject.toml`）：`uv lock --check`
- 证据回读脚本：实现方在 `plans/WD-CHANNEL-1.md` 写明命令
- `git diff --check`

## Forbidden
- 不做多渠道平台；不做编排扩张 / 监控增强 / 迁 LangGraph；不公网部署、不发布、不打 tag、不删分支；不 tunnel、不开公网回调、不新增公网入口。
- 不改 `DeliveryFlow` 语义 / FSM 转移表 / 合并闸门（除非为本契约所需且先在 `plans/WD-CHANNEL-1.md` 说明）；不动不相关模块/其他仓库。
- 不写密钥/真实凭据/secret 进仓库、证据、日志；不改 `.env` 原值（可临时进程级覆盖用于实测，不改写原文件）。
- 不删/弱化测试断言、不 skip、不关 lint/typecheck；不伪造 live 证据；insecure 放行不算通过证据。
- 不合并（Implementer/Verifier 都不合并）；不部署/发布/tag/删分支；不修改先前证据原件。
- `GATEWAY_ALLOW_INSECURE=1` 不得作为真单/负向实测的通过路径。

## 当前状态
- 开工回执：item / run / worktree / branch / dispatch 见下方评论。
- 证据回读命令：`.venv/Scripts/python.exe scripts/read_channel_evidence.py --run-id <run_id>`（或 `--hitl-id <hitl_id>`）；证据链只读查询：`GET /dashboard/api/product/evidence?run_id=<run_id>` / `?hitl_id=<hitl_id>`。

Done means: 飞书长连接真接 + 证据摘要审批卡（批准/拒绝）+ approver≠operator/推送与合并分开批/自批拒绝/超时/重复点击闸门 + 渠道事件入审计链并与证据链打通；Shing 本人飞书真单批准与负向实测证据落 item；独立 Codex Verifier PASS 绑 HEAD；Shing 在 item 批准并回读后才合并 PR（仅合并，不部署/发布/tag/删分支）
