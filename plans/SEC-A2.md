# SEC-A2 Warden 安全修复批次 A（P2-2 + P2-3）— 冻结计划

- Item: 276
- Run: run_83f108637276
- Baseline: moa-gateway `origin/main` @ `a6823c9`
- Branch: `shing26/sec-a2`
- Role: implementer only（独立 Codex verifier 对后续 HEAD 验证；不自行宣告验收）

## 1. Allowed paths

以下为可修改文件的**精确字面列表**，超出即停下上报范围扩张：

- `app/routes/collab.py`
- `app/orchestration/collaboration.py`
- `app/agents/command_runner.py`
- `app/config.py`
- `app/middleware/auth.py`（仅当 fail-closed 判定需要；本次 validate() 内导入 `insecure_mode_enabled` 需要它）
- `app/main.py`（启动入口；本次不改动，仅保留在清单内以防 fail-closed 需要启动检查）
- `docker-compose.dev.yml`
- `README.md`
- `.env.template`（仅新增配置变量 `COLLAB_VERIFY_COMMAND` / `POSTGRES_PASSWORD` 相关条目）
- `tests/unit/test_collab_routes.py`（更新：请求体 verify_command 不再透传）
- `tests/unit/test_collaboration.py`（更新 `_cfg()` 与 `_workspace_state` 调用契约）
- `tests/unit/test_config.py`（新增：COLLAB_VERIFY_COMMAND 解析、COLLAB_ENABLED fail-closed 启动校验）
- `tests/live/test_collaboration_live_smoke.py`（更新：verify_command 来自配置）
- `tests/conftest.py`（新增 COLLAB_ENABLED / COLLAB_VERIFY_COMMAND 隔离置空）
- `tests/unit/test_sec_a2_compose_hardening.py`（新增：compose/README dev-only 静态断言）
- `tests/unit/test_sec_a2_collab_command.py`（新增：命令注入收敛 + 审计字段断言）
- `plans/SEC-A2.md`

### 本轮整改追加（独立复验 FAIL）

独立 Verifier 复验发现 P1：`collaboration.py` 用正则从模型自由文本解析退出码/通过状态，且未真实执行时仍无条件审计配置命令，模型文本可伪造审计结果。追加以下路径，仅用于把真实 `run_tests` 的工具执行结果以结构化元数据传到审计层，并修正过期文档：

- `app/agents/stubs.py`（在真实工具循环中把 `run_tests` 的结构化执行元数据写入 `agent_local_slot`）
- `app/agents/workspace_tools.py`（`run_tests` 产出实际 argv、exit_code、passed 的结构化元数据）
- `app/agents/tool_contract.py`（为 `ToolCallOutcome` 增加可选 metadata 透传字段，保持既有 `str` 返回值兼容）
- `docs/multi-agent-collaboration.md`（仅修正仍教客户端发送 `verify_command` 的过期段落）

## 2. Acceptance criteria

- Targeted tests and the existing full suite are green; report exact commands + results.
- Lint/typecheck (if configured) stay green; do not disable them.
- `docker compose -f docker-compose.dev.yml config` validates (if Docker is available; otherwise a static test asserts the required properties).
- Branch pushed, one PR opened against `main`, PR left unmerged.
- Commit is scoped to the Allowed paths; report HEAD SHA and `git status --short`.
- 整改轮附加（不弱化上述任何验收项）：`collab_exec_command` / `collab_exec_exit` / `collab_exec_passed` 只来自真实 `run_tests` 工具执行的结构化元数据，模型输出文本不能伪造；无真实执行时命令为空且 exit/passed 为 `None`；真实执行成功或失败后再由模型输出自然语言总结，审计仍与真实结果一致；多次实际执行记录最后一次；文档不再教客户端发送 `verify_command`。

## 3. Verification commands

在冻结计划时按仓库现状（CI `.github/workflows/ci.yml`、`pyproject.toml`）选定；Docker 在本机不可用（`docker` 命令不存在），compose 校验走静态测试：

```sh
# 最窄相关测试（collab / config / compose / 启动 / 实验 CLI）
uv run pytest tests/unit/test_collab_routes.py tests/unit/test_collaboration.py tests/unit/test_config.py tests/unit/test_sec_a2_collab_command.py tests/unit/test_sec_a2_compose_hardening.py tests/unit/test_run_experiment_cli.py -q
# 协作 checkpoint / 配置一致性回归（本轮补充）
uv run pytest tests/unit/test_collaboration_checkpoint.py tests/unit/test_config_consistency.py -q
# 全量单测（与 CI 一致）
uv run pytest tests/unit -v
# lint（CI: ruff check .）
uv run ruff check .
# bandit（CI: uv run bandit -r app -q -s B105,B107,B110,B112,B324）
uv run bandit -r app -q -s B105,B107,B110,B112,B324
# 启动导入检查（CI）
uv run python -c "import app.main"
# 源补丁脚本检查（CI）
uv run python scripts/check_no_source_patch.py
# lock 一致性
uv lock --check
# compose 静态断言（Docker 不可用时的替代）
uv run pytest tests/unit/test_sec_a2_compose_hardening.py -q
```

## 4. Forbidden

- 不做批次 B 工作（certifi/lib 升级、orjson/aiohttp 等），不做其他 P2/P3 项，不碰其他仓库。
- 不改生产 compose（仅 `docker-compose.dev.yml`）。
- 不删除/弱化测试、不无记录跳测试、不禁用 lint/typecheck。
- 仓库与日志不出现真实口令/密钥。
- 不 merge、tag、release、deploy、删除分支。
- 不触碰 triage 报告原件。
- 不自宣验收通过（独立 verifier 验证）。
