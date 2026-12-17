# B22-WD 实现证据摘要（Warden「Agent 在干活」产品面三件）

- 批次：B22-WD · 冻结契约 `plans/b22-warden-agent-surface.md` v1.0（2026-12-17，owner 裁决五项全取 A / A / A / A / A）
- 日期：2026-12-17（本机 UTC 2026-12-16T20:20Z 起）
- 基线 HEAD：`af8ab978ddc55297b333593a397b569e6cc4eddc`（实现未 commit，未开 PR；由 Cc 派独立 Verifier 复核后决定是否合并）
- 实现顺序：1 → 3 → 2（与契约一致）
- 本文件只记录本批事实；历史 `docs/acceptance/**` 的自评数字未采信。

## 实现摘要

### 1. 首屏任务闭环叙述（Q1=A）
- `README.md:1-11` 首屏改为「输入仓库任务 → 隔离工作区读代码/改代码/跑验证 → 带证据的 PR → 人审批合并」；
  hero alt（`:3`）、副标题（`:7`）、第一句（`:9`）同步；治理/审计/门禁口径留在下文已有「先对齐口径」块（`这不是网关` 块未删）。
  badge 行（`:13,15`）、导航（`:19-28`）、上手/demo 命令（`:32-52`）、证据索引（`:87-100`）、历史 trace（`:103-120`）未改。
- 同源文档 `delivery/定位与减法清单.md:27-36` 的「一句话定位 / 对外一句话」同步为同一闭环叙述，其余减法清单不变。
- 窄范围事实同步（冻结评论采纳）：`README.md:17` 与 `:475` ADR 计数 44→45；`:358` 范围 `ADR-002 ~ ADR-046`；
  `:320`、`:329` 审批中心写端点由「唯一写动作 abandon」改为三个 POST 白名单 `abandon / push-decision / merge-decision`
  （与 `tests/unit/test_dashboard_product_surface.py:769-778` 一致；`ls docs/adr/adr-*.md | wc -l` 实测 = 45）。
- 残留（不在冻结窄范围预列，本批未改，记作下一批候选）：`README.md:373` 仍写 `adr-002 ~ adr-045`；
  `README.md:393` 的 ADR-045 表行仍写「唯一写动作 abandon」。

### 3. 过程可见性（Q4=A，服务端渲染，不改 JS）
- `app/services/product_surface.py`：新增 `_tool_calls()` 把 `attempts[].steps` 映射为工具调用清单
  （`tool / arguments / observation / outcome / elapsed_ms` + `index / attempt_index / at / at_source`）；
  `_lifecycle_events()` 只读经 `approval_metrics.read_audit_dir` 读取 `delivery_lifecycle` 审计事件；
  `_timeline()` 扩为四段类别「任务/规划 → 工具调用 → 验证 → 审批」，缺时间条目沿用
  `时间未记录（Run Record 无逐条工具调用时间）` 语义，不编造时间戳；「开 PR」标注为
  `开 PR（受治管线步骤，非模型工具调用）`；`build_run_detail()` 新增 `tool_calls` / `tool_calls_note`，
  并对 `attempts` / `verifier_verdicts` / `verification` / `push` / `merge` / `failure` 走 `redact_value`。
- `app/rendering/product_html.py`：`run_detail_page()` 新增「工具调用清单」面板（`_tool_calls_block()`），
  `_timeline_block()` 增加「类别」列；参数与 observation 先 `app.redact` 再 `esc`；空态显示
  `未记录（Run Record 无逐条工具调用）`。
- `app/schemas/product_surface.py`：`TimelineEntry` 加可选 `category`；`RunDetailResponse` 加可选
  `tool_calls` / `tool_calls_note`（不删不改既有字段）。
- 未改 `app/static/**`、`app/routes/**`、`app/services/approval_metrics.py`、审批门/鉴权/交付领域层；无 SSE/CDN/新依赖。

### 2. 最薄可演示任务入口（Q2=A + Q3=A）
- 新增 `scripts/b22_warden_task_demo.py`：接受 `--goal` 与可选 `--out`；在临时 git 仓库里用脚本化 mock LLM
  （固定步骤序列）驱动 `ProductionImplementer` 的真实工具集（`read_file` / `replace_in_file` / `run_tests` 等），
  逐步打印「1/4 读文件 → 2/4 改文件 → 3/4 跑验证 → 4/4 等待人工审批（卡在人批）」；全程标注
  「脚本化演示，非真实模型决策」；停在等待人工审批处，只展示现有推送/合并审批门名称/状态/来源；
  不建真 PR、不推送、不调用真实审批/合并接口；`--out` 落盘 `b22-demo.json`（含脱敏后的真实 attempt.steps）。

### 测试与证据
- 新增 `tests/unit/test_b22_process_visibility.py`（3 项）与 `tests/unit/test_b22_warden_task_demo.py`（3 项）；未改任何既有测试断言。
- 新增 `scripts/b22_warden_verify.py`：产出 `docs/acceptance/b22-warden-agent-surface-20261216T202030Z/`
  的 `report.json` / `report.md` / `summary.txt`，21/21 判据 pass，`secret_leak_check: ok`（不含 token/口令/`.env` 值）。
- 本工作树无 `.venv`：按 README 执行 `uv sync --all-extras --dev` 后统一用 `uv run`（`.venv` 被 gitignore）。

## 实测命令与结果（本批最终状态；退出码由 Bash `$?` 记录）

| 命令 | 结果 / 退出码 |
|---|---|
| `git rev-parse HEAD` | `af8ab978ddc55297b333593a397b569e6cc4eddc`（0） |
| `git rev-parse origin/main` | `af8ab978ddc55297b333593a397b569e6cc4eddc`（0） |
| `git status --short` | 5 个修改文件 + 下方新增未跟踪文件（含协调方放入的契约 `plans/b22-warden-agent-surface.md`） |
| `git diff --name-only` | `README.md`、`app/rendering/product_html.py`、`app/schemas/product_surface.py`、`app/services/product_surface.py`、`delivery/定位与减法清单.md` |
| `uv run python scripts/b22_warden_task_demo.py --goal "fix add() in calc.py" --out <tmp>` | 退出 0；stdout 四阶段标记 / `read_file` / `replace_in_file` / `run_tests` / `等待人工审批` / `脚本化演示` 命中 |
| `uv run python -m pytest tests/unit/test_b22_warden_task_demo.py tests/unit/test_b22_process_visibility.py -q` | `6 passed`（0） |
| `PYTHONUTF8=1 uv run python -m pytest tests/unit -q` | `2943 passed, 7 skipped in 575.12s`（0） |
| `uv run python -m ruff check app tests` | `All checks passed!`（0）；新增 scripts/tests 单独 ruff 亦 `All checks passed!`（0） |
| `uv lock --check` | `Resolved 99 packages in 2ms`（0） |
| `PYTHONUTF8=1 uv run python -m pytest tests/unit/test_dashboard_product_surface.py tests/unit/test_dashboard_static_js.py -q` | `47 passed`（0） |
| `ls docs/adr/adr-*.md \| wc -l` | `45` |
| `node --check app/static/dashboard.js` / `node --check app/static/chat.js` | 退出 0 / 0 |
| `git diff --check` | 退出 0 |
| `uv run python scripts/b22_warden_verify.py --out docs/acceptance/b22-warden-agent-surface-20261216T202030Z` | 退出 0；`verdict: pass`，21/21 |
| `grep -rniE 'text/event-stream\|EventSource\|StreamingResponse' app/` | 无命中 |
| `app/static/dashboard.js` 中 `window.setInterval(` 计数 | 1（未改 JS） |

### 全量回归
- `PYTHONUTF8=1 uv run python -m pytest tests/unit -q`（最终树）：`2943 passed, 7 skipped in 575.12s`，退出码 0。
- 说明：`PYTHONUTF8=1` 用于规避 Windows GBK locale 下既有环境项；未改任何测试或配置。

## 未改/边界确认
- 未改：既有测试断言、CI、配置、`pyproject.toml`、`uv.lock`、`apps/code_review_pipeline/**`、`app/agents/**`、
  `app/routes/**`、`app/static/**`、`app/audit/**`、`app/middleware/**`、`app/services/approval_metrics.py`、
  `plans/w-p1-*`、`plans/w-p2-*`、`docs/adr/**`、`.github/**`、`scripts/run_change_demo.py` 及其他既有脚本。
- 未读取或打印 `.env` 值；demo 与证据卡输出/报告不含 token、口令或 `.env` 内容。
- 未 commit、未推送、未开 PR。
