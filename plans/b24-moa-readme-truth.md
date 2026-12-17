# B24-MOA-README-TRUTH — README 真值同步（docs-only）

## 目标
修正 moa-gateway `README.md` 上两处已结转的过期陈述，使其与 `main` 上真实 ADR 集合和审批中心写端点白名单一致。

## Allowed paths
- `plans/b24-moa-readme-truth.md`（本冻结契约，原样落盘）
- `README.md`

## Forbidden
- 不改任何产品代码、测试、schema、CI 配置、依赖、其他文档。
- 不改既有 ADR 文件、不改 ADR 决策原文。
- 不改 README 中其他数字/措辞（除 AC1–AC3 明确要求）。
- 不读 `.env`、不取真实密钥、不把任何 token/口令写进 diff、日志、证据或报告。
- 不合并 PR；不 push 到主分支；不关闭他人 issue。

## Acceptance criteria
AC1 — ADR 范围：README 中 `项目所有核心演化遵循…完整归档于 docs/adr/（adr-002 ~ adr-045）` 精确改为 `adr-002 ~ adr-046`。顶部 `<sub><b>45</b> 份 ADR …` 计数保持不变（002–046 含端点共 45 份，已复核）。

AC2 — ADR 表：在 ADR-045 行之后新增一行 ADR-046，编号/标题/要点必须来自 `docs/adr/adr-046-approval-execution-channel.md`，不得杜撰；不得改动 ADR-002…ADR-045 任何既有行。

AC3 — 写端点口径：README 中 ADR-045 行的 `唯一写动作 abandon（仅无活进程持有的运行，本地终态、不碰远端）` 改为如实陈述：产品视图是只读聚合 + 三个白名单写端点 `POST …/abandon`、`POST …/push-decision`、`POST …/merge-decision`，与 README 前文 `:320`、`:329` 及 `app/routes/product_surface.py:234/:394/:643` 一致。可保留“仅无活进程持有的运行、本地终态、不碰远端”作为 abandon 子限定，但不得再写“唯一写动作”。

AC4 — 变更面：最终 diff 只允许 `plans/b24-moa-readme-truth.md` 与 `README.md` 两个文件；`git diff --check` exit 0。

AC5 — 文档真值门禁：`rg -n 'adr-002 ~ adr-045|唯一写动作 abandon' README.md` 零命中；`rg -n 'adr-002 ~ adr-046|ADR-046|push-decision|merge-decision' README.md` 命中预期位置；`ls docs/adr` 计数为 45 并与 README 顶部 `45 份 ADR` 一致。

AC6 — PR：从干净 `origin/main` 开新分支 `shing26/b24-moa-readme-truth`，两个提交（契约、README），开 PR 到 `main`，标题 `docs: sync README ADR range and approval write endpoints`，body 写明 AC1–AC6 与证据命令。你不合并；你拥有该 PR 直到 checks 全绿、review asks 已答，然后报告 PR URL、head SHA、checks 状态。

## Verification commands（Verifier 会亲自重跑，你也要跑一遍并记录真实输出）
1. `git -C <worktree> rev-parse HEAD` 与 `git -C <worktree> status --short`
2. `git -C <worktree> diff --check`
3. `rg -n 'adr-002 ~ adr-045|唯一写动作 abandon' README.md`（期望 0 命中）
4. `rg -n 'adr-002 ~ adr-046|ADR-046|push-decision|merge-decision' README.md`
5. `ls docs/adr | wc -l`（期望 45）
6. `gh pr checks <PR> -R shing26/moa-gateway`（PR 开后跑；如有失败照实报告，不自行绕过）
