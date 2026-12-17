# B22-WD Warden「Agent 在干活」产品面 · 证据卡

- 生成时刻：2026-12-16T20:31:52.820501+00:00
- git.head：`af8ab978ddc55297b333593a397b569e6cc4eddc`
- git.status_short：`M README.md
 M app/rendering/product_html.py
 M app/schemas/product_surface.py
 M app/services/product_surface.py
 M "delivery/\345\256\232\344\275\215\344\270\216\345\207\217\346\263\225\346\270\205\345\215\225.md"
?? docs/EVIDENCE.md
?? docs/acceptance/b22-warden-agent-surface-20261216T202030Z/
?? plans/b22-warden-agent-surface.md
?? scripts/b22_warden_task_demo.py
?? scripts/b22_warden_verify.py
?? tests/unit/test_b22_process_visibility.py
?? tests/unit/test_b22_warden_task_demo.py`
- 判定：**pass**
- 判据：21/21 passed
- secret_leak_check：`{"ok": true, "expected": true}`

## 判据级对照

| 判据 | 类型 | 结果 | got | expected |
| --- | --- | --- | --- | --- |
| AC1 首屏任务闭环顺序 | 实测 | ✅ | `{"输入仓库任务": 86, "读代码": 105, "改代码": 109, "跑验证": 113, "带证据的 PR": 119, "人审批合并": 129}` | `"六段首屏内按序出现"` |
| AC1 治理块未被删 | 实测 | ✅ | `true` | `true` |
| AC1 同源文档同步 | 实测 | ✅ | `true` | `true` |
| AC2 README 窄范围 | 实测 | ✅ | `"44 份 ADR 已同步为 45；diff 见 git.status_short"` | `"ADR 计数 45、write 白名单三 POST"` |
| AC2 write 白名单口径 | 实测 | ✅ | `true` | `true` |
| AC2 ADR 实测计数 | 实测 | ✅ | `45` | `45` |
| AC2 git diff 存在 | 实测 | ✅ | `"README/delivery 已改；HEAD 见 git"` | `"非空"` |
| AC3 demo 退出码 | 实测 | ✅ | `0` | `0` |
| AC3 四阶段标记 | 实测 | ✅ | `["读文件", "改文件", "跑验证", "等待人工审批"]` | `["读文件", "改文件", "跑验证", "等待人工审批"]` |
| AC3 脚本化标注 + 不触远端 | 实测 | ✅ | `{"disclaimer": "脚本化演示，非真实模型决策", "landed_at": "等待人工审批，未执行推送"}` | `{"disclaimer": "脚本化演示，非真实模型决策", "landed_at": "等待人工审批，未执行推送"}` |
| AC3 真实 step 工具来源 | 实测 | ✅ | `["read_file", "replace_in_file", "run_tests"]` | `["read_file", "replace_in_file", "run_tests"]` |
| AC4 禁改面零改动 | 实测 | ✅ | `"(empty)"` | `""` |
| AC7 setInterval 计数 | 实测 | ✅ | `1` | `1` |
| AC7 无 SSE | 实测 | ✅ | `false` | `false` |
| AC5 工具调用清单字段 | 实测 | ✅ | `{"count": 3, "keys": ["action", "arguments", "at", "at_source", "attempt_index", "attempt_role", "elapsed_ms", "index", "observation", "outcome", "tool"]}` | `"count=3 且含 tool/arguments/observation/outcome/elapsed_ms"` |
| AC5 四段类别 | 实测 | ✅ | `["任务/规划", "审批", "工具调用", "验证"]` | `["任务/规划", "工具调用", "验证", "审批"]` |
| AC5 开 PR 标注 | 实测 | ✅ | `true` | `true` |
| AC6 API/HTML 脱敏 | 实测 | ✅ | `{"api_secret_absent": true, "html_secret_absent": true, "redacted_present": true}` | `{"api_secret_absent": true, "html_secret_absent": true, "redacted_present": true}` |
| AC6 run JSON 字节未变 | 实测 | ✅ | `"before==after"` | `"before==after"` |
| AC8 全量门禁 | 自评 | ✅ | `"本证据卡未重跑全量 pytest/ruff；见 Verifier 独立重跑记录"` | `"Verifier 重跑 §6 全绿"` |
| AC9 证据卡可复跑 | 自评 | ✅ | `"本脚本一条命令产出三份报告"` | `"report.json / report.md / summary.txt"` |

## 边界

- fixture 段全部在临时目录执行，不碰真实审批门、不写 decision、不调用远端、不读 .env 值。
- 自评/实测已逐条标注；AC8 全量门禁须由独立 Verifier 重跑契约 §6。
- 报告不含 token、口令或 .env 内容（已做序列化自检）。
