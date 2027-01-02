# ADR-047：飞书渠道审批层（长连接、统一闸门与证据链）

- 状态：已接受（2027-01-02，WD-CHANNEL-1 契约实现）
- 关联：ADR-021（审批门控合并）、ADR-042（飞书推送审批）、ADR-019（审计链）、ADR-046（Web 审批执行面）
- 契约：`plans/WD-CHANNEL-1.md`

## 背景

Warden 的推送/合并审批分散在 HTTP 回调、飞书卡片与 Web 端点三条路径，口径不一致：
身份与自审批校验各自实现；卡片回传值可能被伪造；过期/重复点击与 gate 错配没有统一
拒绝原因；渠道决策没有进入同一份哈希链审计，也无法按 run_id / hitl_id 回读证据。

## 决策

1. **零公网暴露的长连接**：渠道接收走飞书官方 SDK 长连接（出站 WSS，
   `lark_oapi.ws.Client`），心跳/重连由 SDK 承担；不新增回调地址、端口或隧道。
   显式开关 `FEISHU_LONG_CONNECTION_ENABLED`（默认关）；缺 `FEISHU_APP_ID` /
   `FEISHU_APP_SECRET` 或 SDK 不可用时状态为 `credentials_missing` /
   `sdk_unavailable`（fail-closed），日志只记录定位字段，不打印 secret/token。
   既有 `/feishu/event` 与 `/webhook/callback` HTTP 路径保留且不回归。
   SDK 1.12.0 的 `ws.Client._handle_data_frame` 对 `card` 帧直接 `return`（不派发
   `card.action.trigger`、不回写响应帧，点击约 3 秒后客户端报 200671/200340；
   上游 larksuite/oapi-sdk-python issue #126）。实现继承官方 `ws.Client` 仅补齐
   `card` 帧与 `event` 帧同路径的派发与响应帧（3 秒内返回 toast ack），连接、心跳、
   重连仍完全由官方 SDK 承担。
2. **一套共用处理逻辑与闸门**：长连接事件与 HTTP 回调都归一为 `CardAction`，
   经 `evaluate_card_action` 同一闸门后再进入 `_process_card_action`：
   - 来源必须可信（验签回调 / SDK 长连接）；身份缺失 fail-closed。
   - 操作者 open_id 必须在 `HITL_APPROVER_IDS` 内，否则 `not_allowlisted` 且**不消耗单据**。
   - 卡片回传的 `gate` 只用于与单据真实类型比对，不匹配即 `wrong_gate`。
   - 推送与合并是两张单、两个 decision；推送绑定 run/bundle（及 HEAD），
     合并绑定 MergeRecord/run 的 HEAD 与 bundle，不一致为 `bundle_mismatch` / `head_mismatch`。
   - `approver ≠ operator`：operator 只从服务端单据/run 读取（不信任卡片回传）；
     `FEISHU_IDENTITY_MAP` 显式声明 `open_id=canonical`，同一人 `self_approval`，
     无法证明不同人 `operator_unverified`（fail-closed）。
   - 过期 `expired`（不改状态为通过、不执行推送/合并）；原子 `pop_hitl` 认领，
     并发/重复点击得到 `already_claimed` / `already_decided`，只生效一次、不写第二条
     生效决定审计，但这些拒绝尝试仍各写一条 `denied` 审计。
   - `event_id` 去重账本拦住重投；同一 `event_id` 的卡片事件（长连接或 HTTP 重投）
     写一条 `duplicate` `denied` 审计且不产生第二条生效决定，HTTP 仍回 `{}`；
     非卡片事件重投仍忽略回 `{}`；无 event_id 时按卡片+动作+操作者去重。
3. **证据摘要卡片**：推送与合并卡片分别标记 `gate=push` / `gate=merge`，
   证据摘要从 run / MergeRecord / PR 只读数据派生（run_id、repo、branch/PR、完整
   HEAD SHA、bundle_hash/patch_hash、验证退出码与 verifier 结论、测试摘要、变更文件数、
   发起方/operator、过期时间）。按钮 value 只带单据标识（hitl_id/gate/trace_id），
   不携带可伪造的决策或身份。批准/拒绝/过期/作废后尽力更新卡片终态；改卡失败只告警，
   不影响已生效决策与审计。旧的聊天 HITL 卡、通知卡与失败升级卡保持兼容。
4. **审计与证据链打通**：每次渠道动作经 `app.audit.channel_audit` 写入既有哈希链
   （`agent_name=channel_approval`），字段含 channel/gate/decision/effective_decision/
   result/reason/approver_open_id/operator/run_id/trace_id/hitl_id/bundle_hash/head_sha/
   message_id/event_id/gate_mode/identity_verified/时间戳；旧记录缺字段按空串兼容。
   证据链 API `GET /dashboard/api/product/evidence?run_id=...|hitl_id=...` 投影渠道字段，
   只读脚本 `scripts/read_channel_evidence.py --run-id|--hitl-id` 回读渠道事件、
   证据链记录、run 快照摘要与链校验结果。

## 配置

- `FEISHU_LONG_CONNECTION_ENABLED`：长连接开关（默认 0）。
- `FEISHU_IDENTITY_MAP`：显式 open_id 到规范身份映射（逗号分隔 `open_id=canonical`）。
- `FEISHU_MERGE_APPROVAL_TTL_S`：合并审批卡有效期（默认 3600 秒）。
- 既有：`FEISHU_APP_ID` / `FEISHU_APP_SECRET` / `FEISHU_VERIFICATION_TOKEN` /
  `HITL_APPROVER_IDS` / `FEISHU_OPERATOR_OPEN_ID`。

## 边界

`GATEWAY_ALLOW_INSECURE=1` 仅保留给既有单测回归，真单与负向实测不得走 insecure 放行；
审计 `gate_mode` 若为 `insecure_*` 不算通过证据。本层不做多渠道平台、不做公网回调、
不改变交付状态机与合并闸门语义。

## 补充 F（2027-01-02，Shing 批准）：统一渠道接口 + 钉钉适配器（mock-only）

### 渠道层统一接口

核心审批 / 闸门 / 审计 / 证据链只依赖渠道无关的三件事（`app/channels/contracts.py`
的 `ChannelApprovalAdapter` 协议），`channel` 字段来自适配器标识而不是硬编码
`feishu`（旧 record / 旧调用缺省兼容为 `feishu`）：

1. **发审批卡**：证据摘要（run_id、repo、branch/PR、完整 HEAD SHA、bundle_hash/
   patch_hash、verify/verifier/测试摘要、文件数、operator、过期时间）+ 批准/拒绝
   按钮 + 终态更新（批准/拒绝/过期/作废）。
2. **收回调/事件**：官方格式解析 + 验签/可信来源 + 归一化为统一 `CardAction`
   （含适配器 `channel`、hitl_id、gate、trace_id、operator_id、message_id、
   event_id、source）；事件/点击幂等与重放防护。
3. **身份映射**：渠道用户 → 规范审批人/操作者身份（`<channel>:<user_id>` 或显式
   映射），支撑 approver≠operator（`self_approval` / `operator_unverified`）；
   审批人白名单按适配器命名空间解析（飞书 `HITL_APPROVER_IDS`；钉钉
   `DINGTALK_APPROVER_IDS`，未配置时回退 `HITL_APPROVER_IDS`）。

### 两个适配器的边界

- **飞书**（`app/channels/feishu_adapter.py`，`channel="feishu"`）：第一个适配器，
  真接 + 活体真单；复用既有 `feishu_cards` / `feishu_actions` / `feishu_signature`
  与官方 SDK 长连接；`/feishu/event` 与 `/webhook/callback` 既有行为不变。
- **钉钉**（`app/channels/dingtalk.py`，`channel="dingtalk"`）：**mock-only**——
  不真接钉钉、不注册测试组织、不接公网回调、不申请/填写真实钉钉凭据、不发起任何
  钉钉网络请求（`DINGTALK_OUTBOUND_ENABLED` 默认 0）。
  - 互动卡片模板：证据摘要 + 批准/拒绝按钮（`actionId=approve/reject`，按钮
    `params` 只带 hitl_id/gate/trace_id/session_id，不携带决策或身份）+ 终态模板；
  - 官方回调格式解析：`type="actionCallback"`、`content` JSON 的
    `cardPrivateData.actionIds` / `params`、`userId`、`cardInstanceId`/`outTrackId`、
    `spaceId`；
  - 验签：请求头 `timestamp`（毫秒）+ `sign`，`sign = base64(HMAC-SHA256(secret,
    timestamp + "\n" + secret))`；时间戳窗口默认 ±300s；重放账本保证同一
    `timestamp+sign` 只受理一次；未配置 secret 时 fail-closed（`secret_missing`）；
  - 身份映射：`dingtalk:<userId>`，或 `DINGTALK_IDENTITY_MAP` 显式映射
    `userId=canonical`。

### 验证

钉钉 mock 样本「批准 / 拒绝 / 自批拒绝」走统一接口 → `evaluate_card_action` →
`_process_card_action` → 审计链（审计 `channel=dingtalk`、`gate_mode=allowlist`），
另覆盖验签失败 / 缺签名 / 时间戳过期 / 重放 / 缺 secret 与重复点击负向
（`tests/unit/test_channel_adapters.py`）。同批测试还断言飞书旧行为不回归、
缺省 `channel` 兼容为 `feishu`、不支持的渠道 `unsupported_channel` fail-closed。

配置项（`.env.template` 仅说明，不填真实凭据）：`DINGTALK_OUTBOUND_ENABLED`（默认 0）、
`DINGTALK_CALLBACK_SECRET`、`DINGTALK_APPROVER_IDS`、`DINGTALK_IDENTITY_MAP`。
