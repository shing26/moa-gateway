# Item 239 / B23-LIVE：Warden 本地实时演示页（冻结契约 v1.0）

## 基线
- Repo: `shing26/moa-gateway`；远端 main `10aa27957bde21e2e915739c2f035e8cb782b45a`（含 B22 PR #221、B24 PR #222）。实现分支必须从该 SHA 出发；开工第一步重核远端 HEAD，漂移即停报。
- Owner 裁决（item 239 event e3942）：**方案 A 本地实时演示页**；Q1–Q5 均取 A（Q5 = 不碰 README）。勘察报告：`D:\orca\workspaces\moa-gateway\melusine\plans\item239-live-process-visibility-survey-20261219.md`。

## 范围（单切片：新增脚本 + 测试）
新增独立本地实时演示脚本与测试，复用 B22 的 `ScriptedLLM`、临时仓库构建、`DISCLAIMER`/`NO_REMOTE_NOTE`/`_gates` 常量与 `ProductionImplementer` 真实工具循环：
1. `scripts/b23_warden_live_demo.py`（新文件）：
   - 在临时目录运行一轮真实工具循环（read_file → replace_in_file → run_tests），在脚本内包装 `ScriptedLLM.chat_with_tools`（和/或包装 ToolRegistry）逐 step emit 事件；每个事件含演示观测时间、tool/arguments/observation/outcome/elapsed_ms，展示前一律过 `app.redact`/`redact_value`。
   - 内嵌 stdlib `http.server`/`ThreadingHTTPServer` 页面服务，仅绑定 `127.0.0.1`，`--port` 可控（默认随机端口）；页面四阶段卡片（读文件/改文件/跑验证/等待人工审批）+ 工具调用时间线 + 真实验证结论 + 静态 HITL 门状态 + 免责声明；前端 `setTimeout` 递归轮询脚本自身的 `/api/events`（禁 `window.setInterval(`、禁 SSE/WebSocket/EventSource/StreamingResponse）；支持「重播」按钮（仅触发脚本自身重跑，不碰任何产品路由/审批接口；建议随机路径 token 防同机误触）。
   - `--no-open`/`--no-pace` 支持；默认启用步间演示节奏延迟（0.5–0.8s），界面与事件流明确标注「演示节奏，非真实耗时」；每个工具的真实 elapsed_ms 如实展示。
   - 页面保留 `脚本化演示，非真实模型决策`、`零网络、零 token；未建 PR、未推送、未调用真实审批/合并接口`；HITL 只读展示门名/状态/来源，无任何审批/合并写按钮；到达时间标注为「演示观测时间」不得冒充 Run Record 时间戳。
   - 页面零外部资源（无 CDN/字体/图片），全部内联；不写 `data/`/`logs/`/`.env`；不启停共享容器。
2. `tests/unit/test_b23_warden_live_demo.py`（新文件）：事件顺序（开始 → read_file → replace_in_file → run_tests → 验证通过 → 等待人工审批）、四阶段标记、免责声明与脱敏（注入 ghp_/sk- 断言不出现原文）、loopback 仅绑 127.0.0.1、无外部 URL、无 setInterval/SSE、B22 demo 与既有断言未回归。
3. `plans/b23-warden-live-demo.md`：契约入仓副本。

## Acceptance criteria（全部可核查）
- AC1：`--no-open --port 0`（或等价测试入口）可启动并退出 0；绑定地址仅 127.0.0.1；无任何外网请求（ScriptedLLM 零 token）。
- AC2：事件流顺序与内容：每步真实 tool/arguments/observation/outcome/elapsed_ms 且经脱敏；run 结束后以 `attempt.steps` 校正完整 observation 并标明来源。
- AC3：页面含四阶段标记、两条免责声明、静态门名/状态/来源、演示节奏标注、演示观测时间标注；无审批/合并写按钮；无外部资源引用。
- AC4：既有测试原样通过：`tests/unit/test_b22_warden_task_demo.py`、`tests/unit/test_b22_process_visibility.py`、`tests/unit/test_dashboard_product_surface.py`、`tests/unit/test_dashboard_static_js.py`；全量 `pytest tests/unit` 绿。
- AC5：`git diff --name-only <base>..HEAD` 仅含三个新文件；`app/`、`apps/`、`README.md`、`delivery/定位与减法清单.md`、`docs/adr/`、`pyproject.toml`、`uv.lock`、既有测试零改动；`git diff --check` 干净。
- AC6：无 feature flag/路由/迁移/CI workflow 变更；7 个 GET/3 个 POST 白名单与 `window.setInterval(` 计数不动。

## Allowed paths
- `scripts/b23_warden_live_demo.py`（新增）
- `tests/unit/test_b23_warden_live_demo.py`（新增）
- `plans/b23-warden-live-demo.md`（新增）

## Forbidden
- 不改 `scripts/b22_warden_task_demo.py`、`scripts/b22_warden_verify.py`、`app/**`（含 product_surface 系列、static、routes、config、main）、`apps/**`、`docs/adr/**`、`plans/b22-warden-agent-surface.md`、`README.md`、`delivery/定位与减法清单.md`、`pyproject.toml`、`uv.lock`、任何既有测试/迁移/CI workflow。
- 不新增 SSE/WebSocket/StreamingResponse/EventSource；不出现 `window.setInterval(` 字面量。
- 不写真实 decision、不建 PR、不推送、不调用真实审批/合并接口；不写 `data/`/`logs/`/`.env`；不启停共享 infra 容器；不引入新依赖。
- 不为过测试弱化断言；不自行合并。

## Verification commands（Verifier 亲自重跑）
```bash
git rev-parse HEAD; git status --short
git diff --name-only 10aa27957bde21e2e915739c2f035e8cb782b45a..HEAD
PYTHONUTF8=1 python -m pytest tests/unit -q
PYTHONUTF8=1 python -m pytest tests/unit/test_b22_warden_task_demo.py tests/unit/test_b22_process_visibility.py tests/unit/test_dashboard_product_surface.py tests/unit/test_dashboard_static_js.py tests/unit/test_b23_warden_live_demo.py -q
PYTHONUTF8=1 python scripts/b23_warden_live_demo.py --no-open --port 0 --selfcheck   # 或契约认可的等价自检入口
git diff --check
# 事件流含两条免责声明、脱敏断言、127.0.0.1 绑定断言
```
- AC 逐条核对 + 交付可见效果回执：页面截图或 HTML 片段 + 事件流输出节选（给 owner 看效果用）。
- 人审四问通过后 owner 书面授权，协调方 REST merge commit 合并。

## 备注
- 若流式 observation 截断影响观感，允许在脚本内改用包装 ToolRegistry 的精确路径（仍不碰核心），在 PR 描述注明取舍。
- 出现新的决策问题（如必须动核心/路由）停下呈 owner，不自行改契约。
