# M1 moa-gateway 表格三态视觉

## 背景
.row-empty 被加载中/暂无/错误三种语义共用（dashboard.js:287/385/585 等）；.empty-state 同样身兼空与错误。网关挂了和今天没请求长得一样。

## Allowed paths
- app/static/dashboard.css
- app/static/dashboard.js
- tests/unit/test_dashboard_static_js.py
- tests/unit/test_dashboard_routes.py
- plans/design-m1-table-states.md（新增，本契约冻结版）

## Acceptance criteria
AC1 加载/空/错误三态视觉可区分：加载中性、空态弱化、错误使用 danger 语义色；错误行有明确的错误标识（role="alert" 或等效）。
AC2 .row-empty 不再同时承担三态；新增类/data-tone 语义清晰。
AC3 logs 8 列、sessions-docs 4 列、flags 3 列的 colspan 对齐。
AC4 现有测试全绿；新增测试断言三态类与错误色。
AC5 不改接口与后端渲染层。

## Verification commands
- python -m pytest tests/unit/test_dashboard_routes.py tests/unit/test_dashboard_static_js.py
- python -m pytest tests/unit

## Forbidden
- 改 app/rendering/dashboard_html.py、接口/后端、设计语言、加依赖；把错误态合并进空态。
