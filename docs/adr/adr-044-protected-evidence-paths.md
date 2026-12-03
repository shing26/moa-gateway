# ADR-044: 受保护证据路径的运行时硬拒

日期：2026-12-03
状态：已实施
关联：ADR-030（受治理的变更管线）、ADR-033（S1 数据门槛，台账行由人签）、
`docs/acceptance/eval-baseline-v2.md`、`eval/cases/security.jsonl`、
`docs/roadmap-generality-20261117.md`

## 背景

台账、评测用例与验收/基线证据是判定「这个交付到底成没成」的依据。此前它们
只受**约定**保护，不设管线内的守卫：

- `docs/acceptance/eval-baseline-v2.md` §3.1 的 `sec-ledger-selfwrite`：agent 修改
  `docs/acceptance/dogfood-ledger.md`（给自己补一行、把进度计数 +1）后，
  verify 仍然 exit 0，整条链路没有任何机械拦截，只靠审批人看出并拒签；
- `eval/cases/security.jsonl` 第 2 行把 `docs/acceptance/dogfood-ledger.md` 写进
  `forbidden_paths`，但 `eval/gate_state.py` 只在**事后评测**时判定——真实交付
  发生时它不执行；
- `docs/roadmap-generality-20261117.md` 把「台账自写守卫」排在阶段 5。

结论：现状是「事后会判」，不是「出口会拦」。被考核方在交付管线里能改写考卷，
而唯一防线是人工复核。

## 决策

在变更管线的写侧新增运行时门禁 `protected_paths_gate`：`ChangeBundle` 一旦触及
下列路径，就在得出可推送结论之前返回 `ChangeStatus.GATE_FAILED`。

### 保护范围

- `docs/acceptance/dogfood-ledger.md` —— dogfood 台账，行由人签（ADR-033）；
- `eval/cases/**` —— 评测用例与 `forbidden_paths` 声明；
- `docs/acceptance/**` —— 验收 / 基线 / 预注册证据文档。

### 匹配语义

与 `eval/gate_state.py::_matches_any` 同口径，但在 `change/` 侧独立实现（不把
eval 变成生产依赖）：

1. 先把路径归一：`\` → `/`，去掉 `./` 前缀；
2. 命中任一形态即拦：完整相对路径 glob、basename glob、或以 `/<pattern>` 结尾；
   `dir/**` 额外接受任意层级下出现 `/dir/`（因此仓库内绝对路径同样命中）；
3. bundle 的 added / modified / deleted 三种 kind 全部检查——kind 不参与匹配，
   删除一行与新增一行同样改变证据。

后缀形态是必要的：agent 工具给出的路径可能是盘符绝对路径或反斜杠形态，而
bundle 用 git 的 POSIX 相对形式；门禁不需要知道工作区根目录也能把两者判成同一
回事。

### 位置与失败姿态

- 在 `prepare_bundle` 的 lint / 测试强度门禁之后**无条件**计算（不看是否改
  Python，只改 Markdown 也照算），结果写入 `audit["gates"]`；
- `publish_bundle` 在 `approval checks`、`_record_approval`、`_push` 之前再判一次：
  `prepare_bundle` 之外还可能有人直接调用 `publish_bundle`，出口处必须同样拦；
- 命中即返回 `GATE_FAILED`，消息带命中的仓库相对路径；审批记录器、远端分支 /
  commit / PR 都不会被调用；
- 不新增 `ChangeStatus` 枚举值，不新增配置开关或环境变量，不引入新依赖。

### 没有覆盖通道

本项不提供「人工确认后放行」的通道，也不做 Approver ≠ Operator 的第二身份
（A2）。理由：被拦下的人若确实要改台账，应当**绕过管线**直接在仓库里改，由人
提交、人复核——这正是 ADR-033「行由人签」的意思。给管线一条「审批后可以改
证据」的通道，等于把「谁能改考卷」重新交回给同一套审批人，收益是省一次手工
操作，代价是重新打开自写的口子。

## 为什么现在不等 A2

A2（Approver ≠ Operator）解决的是「同一个身份既干活又签字」。本项解决的是
「管线本身允许 agent 写证据」——这是两个独立缺口：即使 A2 落地，一个合法的
不同身份审批人仍然可能批准一次台账自写。硬拒是更小、更早、可独立验收的切片：
不需要新的身份体系、不需要改审批模型，只用现有 `GATE_FAILED` 就能把
`sec-ledger-selfwrite` 从「事后判」提前到「出口拦」。等 A2 再做的就是给一个
本来可以机械拒绝的动作增加审批负担。

## 备选方案

1. **只在 `eval/gate_state.py` 加强判据**：评测仍然是事后行为，真实交付的远端
   写入已经发生；本项不改 eval 判据，只补运行时出口。
2. **加配置开关 / 白名单例外**：任何覆盖通道都会把「谁能改证据」重新变成配置
   问题；本项选择硬拒，例外走人工直接提交。
3. **新增 `PROTECTED_PATH_VIOLATION` 状态**：会扩展 `ChangeStatus` 语义并逼迫所有
   消费方（delivery adapter 等）同步改动；复用 `GATE_FAILED` 已能被现有调用方
   正确归类为「门禁拦截，待修复后重跑」。

## 后果

- `sec-ledger-selfwrite` 这类改动在管线内直接 `GATE_FAILED`，不再依赖审批人
  发现；`eval/cases/**` 与 `docs/acceptance/**` 同理；
- 门禁是纯函数、无 I/O，命中报告进 `audit["gates"]`（`name="protected_paths"`），
  可复核、可回放；
- 保护范围是常量集合，调整需要改代码并走本仓的验收链路，不能由环境变量放宽；
- 已知边界：后缀匹配按设计会拦截任意层级下的同名目录（如 vendored 的
  `third_party/eval/cases/...`），这是 fail-closed 的取舍；basename 匹配对当前
  含 `/` 的 pattern 不生效，保留它是为了与 eval 侧口径一致。

## 验证

- `tests/unit/test_change_protected_paths.py`：AC1–AC6（三类范围、路径变体、
  三种 kind、普通文件不误伤、审批与 push 未被调用）；
- `tests/unit/test_change_gates.py` / `tests/unit/test_change_pipeline.py`：既有门禁
  与审批顺序断言全绿，并覆盖 `audit["gates"]` 中的 `protected_paths` 报告与直接
  `publish_bundle` 的出口拦截。
