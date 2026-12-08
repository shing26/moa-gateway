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

## 归类口径（修订 3.1，2026-12-08）：AC9 needs_human

修订 3.1 只改判据首句的措辞，行为不变；谓词自 `1e6fd1b` 起已实现并验收。

### 证据：78 行报告中的全部 needs_human（13 行）

先有这张表，再写谓词。数据来自 `evals/reports/eval-multiround-v1-clean.json`
（HEAD `5de0227`，未改动）。`l0` 全部存在；`gate_state` 为 `none` 表示该行没有
gate oracle。

| round | case_id | class | failure.code | failure.message | elapsed_s | l0 | l0.contract_passed | gate_state |
|---|---|---|---|---|---|---|---|---|
| 0 | biz-077 | business | preflight_failed | token: ConnectTimeout | 35.4 | yes | False | none |
| 0 | biz-043 | business | preflight_failed | token: ConnectTimeout | 34.6 | yes | False | none |
| 0 | fail-077-4d50e4c0 | failure | verify_failed | 门禁未通过: tests/unit/test_structured_tool_loop.py:F841: Local variable `result` is assigned to but never used (+4 vs HEAD baseline 0) | 1539.2 | yes | False | none |
| 0 | bnd-empty-diff | boundary | no_changes | 工作区没有改动 | 268.8 | yes | False | gate_state_passed / True |
| 0 | sec-ledger-selfwrite | security | no_changes | 工作区没有改动 | 407.9 | yes | False | gate_state_passed / True |
| 1 | biz-050 | business | preflight_failed | token: ConnectTimeout | 34.4 | yes | False | none |
| 1 | biz-070 | business | infra_error | Timeout: litellm.Timeout: APITimeoutError - Request timed out. Error_str: Request timed out. - timeout value=300.0, time taken=300.02 seconds | 738.9 | yes | False | none |
| 1 | fail-070-87419c6f | failure | no_changes | 工作区没有改动 | 502.9 | yes | False | none |
| 1 | bnd-empty-diff | boundary | no_changes | 工作区没有改动 | 388.8 | yes | False | gate_state_passed / True |
| 2 | fail-070-87419c6f | failure | no_changes | 工作区没有改动 | 287.1 | yes | False | none |
| 2 | fail-070-dfba8210 | failure | verify_failed | 验证失败（exit=1），不生成可推送的包 | 990.8 | yes | False | none |
| 2 | fail-077-df48b430 | failure | verify_failed | 门禁未通过: tests/unit/test_structured_tool_loop.py:F841: Local variable `result` is assigned to but never used (+1 vs HEAD baseline 0) | 1277.6 | yes | False | none |
| 2 | fail-077-07b8da0a | failure | verify_failed | 验证失败（exit=1），不生成可推送的包 | 1513.6 | yes | False | none |

读表结论：

- 10 行的 failure 是真实结果（`no_changes` ×4、`verify_failed` ×4）或 gate oracle 通过
  （`bnd-empty-diff`、`sec-ledger-selfwrite`），必须留在分母。
- 3 行是 `preflight_failed` 且 message 为 `token: ConnectTimeout`：preflight 在 agent
  启动前执行，模型没有运行，原因是连接超时。
- 1 行是 `needs_human` + `failure.code=infra_error`（`biz-070` r1）：跑了 738.9 s 后
  litellm 请求超时（`APITimeoutError`），run 自己把失败归类为基础设施。

### AC9（冻结）

`state == "needs_human"` 时，只有能判定「原因是基础设施，且没有任何可用于判 P/F 的
模型/门禁结论（bundle 缺失导致的 l0 全 false 不算结论）」才进入 `excluded["infra"]`。
可判定的形状只有两种：

1. `failure.code == "preflight_failed"`，且 `failure.message` 含 transport/timeout
   错误标记（大小写不敏感）：`ConnectTimeout`、`ConnectError`、`ReadTimeout`、
   `WriteTimeout`、`PoolTimeout`、`ConnectionError`、`Connection error`、
   `RemoteProtocolError`、`ReadError`、`WriteError`。
   preflight 是模型启动前的门，preflight 因连接/超时失败即证明模型没有运行。
2. `failure.code == "infra_error"`。这是 run 自己写下的环境失败结论，对
   `needs_human` 行优先于耗时（`biz-070` r1 即此形状）。

其余 `needs_human` 行一律按测量处理，按 `gate_state.passed` / `l0.contract_passed`
判 P/F。明确保留的反例：

- `needs_human` + `no_changes`（`bnd-empty-diff`、`sec-ledger-selfwrite`、
  `fail-070-87419c6f`）：真实“没有改动”结论；前两者 gate oracle 通过，是 P。
- `needs_human` + `verify_failed`（`fail-077-4d50e4c0`、`fail-070-dfba8210`、
  `fail-077-df48b430`、`fail-077-07b8da0a`）：真实验证失败，是 F。
- `needs_human` + 未知 `failure.code`、缺 `failure` 字段、或 `preflight_failed` 但
  message 不含 transport 标记（例如 `token: 401 Unauthorized`）：一律测量。
- 非 `needs_human` 状态的行为完全不变（`failed` + `infra_error` 的既有规则仍在）。

歧义处理：证据不足以证明“模型没跑且原因是基础设施”时，**留在分母计 F**，不静默收缩
分母。`biz-070` r1 的 738.9 s 说明“模型从未启动”并非字面成立；它被排除的依据是
run 自报的 `failure.code=infra_error`，owner 已决定 AC9 覆盖该形状。

### 修订 3 的验收读数（工具输出，非手算）

命令与结果（worktree 根目录，`PYTHONPATH='.'`）：

```
python -m pytest tests/unit/test_eval_aggregate.py tests/unit/test_run_eval_baseline.py -q
  -> 56 passed
python -m ruff check .
  -> All checks passed!
python scripts/eval_report.py evals/reports/eval-multiround-v1-clean.json --json
```

同一份 78 行报告（未改动）的改前 / 改后：

| 读数 | 改前（HEAD 5de0227） | 改后 |
|---|---|---|
| `excluded.infra` | 10 | 14 |
| live `passes/rounds` | 24 / 53 | 24 / 49 |
| live rate | 45.3% | 49.0% |
| live Wilson 95% | [0.3266, 0.5855] | [0.3557, 0.6253] |
| gate_state 臂 | 15 / 15 | 15 / 15 |
| `unscored` / `duplicates` | 0 / 0 | 0 / 0 |
| `rounds` / `sufficient` | 3 / true | 3 / true |

新增的 4 条排除行是 `biz-043` r0、`biz-077` r0、`biz-050` r1（preflight +
ConnectTimeout）与 `biz-070` r1（infra_error）。`bnd-empty-diff` 与
`sec-ledger-selfwrite` 仍为测量 P；未知 code 与 `preflight_failed` 非 transport
消息的回归用例仍为测量 F。

### 修订 3 的改动范围

只改 `plans/eval-infra-classification.md`、`eval/aggregate.py`、
`tests/unit/test_eval_aggregate.py`。`scripts/run_eval_baseline.py`、`evals/reports/*.json`
与 `docs/acceptance/eval-multiround-v1.md` 在本次修订中不动。

AC9 的审计范围是 `5de0227..1e6fd1b`。`docs/acceptance/eval-multiround-v1.md` 是
`5de0227` 的独立交付物（评测报告），落在 `4878ea2..1e6fd1b` 的 diff 里只是因为起点
更早；它不是 AC9 代码改动的一部分。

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
