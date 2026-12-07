# 契约：评测 infra 失败归类（issue #180 / item 142）

- 任务 id：`eval-infra-classification`
- base：`origin/main` = `e7d5036c758fbf10c0552c0dbc905cec46b9a4af`
- 分支：`fix/eval-infra-classification`（从 base 新建）

## 问题

2026-12-07 的 K=3 在 11/78 行中止。两类环境失败没有被正确排除：

1. 5 行的 run record 是 `state=failed` + `failure.code=infra_error`（litellm Connection error）。
   报告行没有 `failure` 字段，`eval.aggregate` 只按 `state == "infra_error"` 排除，
   于是这些行的 `l0.contract_passed=False` 被计为 **F**，污染分子/分母。
   收窄时必须只认「死在 bundle 之前」：`apps/code_review_pipeline/delivery/flow.py`
   还有两条 `FAILED` 路径——`:442 BundleChanged`（`FailureCode.BUNDLE_CHANGED`）和
   `:456` publish 异常（`FailureCode.PUSH_FAILED`），它们一定已有 bundle；裸 failed
   不能无条件当 infra，否则真实交付失败会静默从分母消失。
2. 3 行子进程崩溃（GitHub `httpx ConnectError/ConnectTimeout`），stdout 无 state；
   报告行 `state` 为空、只能计入 `unscored`，没有 `excluded["infra"]` 归类与理由。

## 目标

环境失败从通过率中排除，并在报告产物里留下可复算的理由；真实测量行不受影响。

## 归类口径（修订 2，2026-12-08）

只用报告行内数据，`aggregate` 仍不读文件系统、不读 run record：

- `state == "failed"` 且 `failure.code == "infra_error"` → `excluded["infra"]`。
- `state == "failed"` 且没有 `failure` 字段：
  - `l0.details.changed_paths_match`（去空白、忽略大小写）等于 `bundle is null`
    → `excluded["infra"]`。这是早于 `failure` 复制落盘的 legacy 行，证据表明子进程
    死在产出 bundle 之前（与 litellm 连接失败一致）。
  - 否则（有 bundle、`l0` 缺失、字段是别的值）→ 正常测量行，按 `l0` 判 P/F。
- `state` 为空或缺失 → `excluded["infra"]`；`not_run_by_design` 归类不变。

`BUNDLE_CHANGED` / `PUSH_FAILED` 两条 `FAILED` 路径一定已有 bundle，所以
`bundle is null` 能分开「死在 bundle 之前的环境失败」与「真实交付失败」。判不了宁可
当测量行，不能静默丢分母。

## Allowed paths

- `eval/aggregate.py`
- `scripts/run_eval_baseline.py`
- `scripts/eval_report.py`
- `tests/unit/test_eval_aggregate.py`
- `tests/unit/test_evals_runner.py`
- `plans/eval-infra-classification.md`

## Acceptance criteria

1. `aggregate`：`state == "failed"` 且 `failure.code == "infra_error"` → 计入
   `excluded["infra"]`，不进 `per_case` / `live_overall` / `per_class`。
   裸 `state == "failed"`（无 `failure` 字段）只有
   `l0.details.changed_paths_match == "bundle is null"` 时才计入 `excluded["infra"]`；
   有 bundle、`l0` 缺失或字段为其它值 → 计测量行。
2. `aggregate`：`state` 为空或缺失 → 计入 `excluded["infra"]`（不再只算 `unscored`）。
3. `state == "not_run_by_design"` 的归类与计数保持不变。
4. 真实测量失败仍计 F：`budget_exhausted`、`needs_human` 且 `l0.contract_passed=False`
   等不得被排除。
5. `run_case` 把 run record 的 `failure` 复制进报告行；子进程非零退出或超时且解析不到
   state 时，行写 `state="infra_error"`、`failure={"code":"infra_error","message":<退出码与 stderr 尾部>}`。
6. `eval_report.py` 的 unscored 警告不列出已排除行；`excluded` 计数与 `aggregate` 一致。
7. Wilson（z=1.96）、`MIN_SUFFICIENT_ROUNDS`、live/gate_state 双臂、报告合取语义均不变。
8. 新增回归测试覆盖 AC 1–5；既有测试全部通过。

## Verification commands（在 worktree 根目录，使用 `D:\HermesData\moa-gateway\.venv\Scripts\python.exe` + `PYTHONPATH='.'`）

```
python -m pytest tests/unit/test_eval_aggregate.py tests/unit/test_evals_runner.py -q
python -m ruff check .
python scripts/eval_report.py evals/reports/eval-multiround-v1.json --json
```

最后一条的验收读数（对现有 11 行报告，不得改这个 json）：

- `excluded.infra == 8`（5 行 failed+infra_error + 3 行空 state）
- live 臂 `passes/rounds == 2/3`（biz-067 P、biz-043 P、fail-070-87419c6f F）
- 5 个 failed 行不再出现 F 向量
- unscored == 0

全量 pytest 本轮不跑：上一轮 12 failed / 4 errors 均为既有环境问题（Postgres role
缺失、health degraded、Windows GBK 解码），与这三个模块无关。

## Forbidden

- 改 Wilson 公式/z 值/阈值，或改 K=3 门槛、协议版本。
- 改 `eval/cases/`、语料、`eval/schema.py`（除非 AC 明确要求）。
- 改 `app/` 运行时行为、加重试/退避，或调整模型端点。
- 手改 `evals/reports/*.json` 或伪造行；删除/弱化既有测试。
- push、开 PR、merge、改 `.env`。

## 交付

- 分支上的 commit（不 push）。
- 报告：HEAD SHA、`git status --short`、四条验证命令的真实输出（含改前/改后 `eval_report` 对比）、新增测试名。
