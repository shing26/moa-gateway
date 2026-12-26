"""全局测试环境配置。

必须在任何测试模块 import ``app.main`` **之前**注入鉴权密钥：``AuthMiddleware``
在 ``app.main`` 导入时就把令牌固化进中间件实例（app/main.py 装配段），
之后再改环境变量对中间件无效。pytest 会先加载本文件，因此这里是唯一可靠时机。

用 ``setdefault`` 而非直接赋值：本机已配置真实密钥时不覆盖，
测试凭据统一由 ``tests/support.py`` 从环境变量回读，二者不会脱节。
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
import pytest

DEFAULT_GATEWAY_TOKEN = "test-gateway-token"  # nosec B105
DEFAULT_DASHBOARD_PASSWORD = "test-dashboard-pw"  # nosec B105

os.environ.setdefault("WEBHOOK_AUTH_TOKEN", DEFAULT_GATEWAY_TOKEN)
os.environ.setdefault("DASHBOARD_PASSWORD", DEFAULT_DASHBOARD_PASSWORD)

# Unit tests must never inherit a developer's real database configuration via
# app.config.load_dotenv().  Empty values take precedence over .env because
# python-dotenv does not overwrite pre-existing environment variables.
for name in (
    "VECTOR_DB_DSN",
    "CODE_REVIEW_DATABASE_URL",
    "DATABASE_URL",
    "POSTGRES_URL",
    # DSN 为空时 build_vector_store() 会改看这个路径。若继承开发机的
    # ./data/code_review_vectors.sqlite，单测结果就依赖当前工作目录里是否
    # 恰好事先存在 data/；完整跑一开始没有该目录，实测两条例例直接报
    # "unable to open database file"。需要持久化的用例各自显式设置。
    "CODE_REVIEW_VECTOR_DB_PATH",
):
    # 只在未设置时置空：用户显式传入的值（如 CI 或本地真库验证）不应被覆盖。
    if not os.environ.get(name):
        os.environ[name] = ""

# 集成用例依赖"自动迁移开"这条路径（每次 build_review_store 会建表）。
# 开发者 .env 里若把它关了，集成用例会因为表不存在而报 undefined_column，
# 看起来像代码坏了。显式钉死，别让本机配置渗进测试。
os.environ["CODE_REVIEW_AUTO_MIGRATE"] = "1"

# GATEWAY_PORT/APP_PORT 同理：开发机 .env 若写了非法端口，config.validate()
# 会在 import 期 raise，把整个测试进程炸掉。置空 = 未配置 = 默认 8081。
for name in ("GATEWAY_PORT", "APP_PORT"):
    os.environ[name] = ""

# 合并通道开关同理：开发机 .env 若开着 CODE_REVIEW_MERGE_ENABLED 而本文件又把
# 数据库 DSN 置空，config 的"启用合并通道必须有共享库"这条校验会在 import 期
# raise，把整个测试进程炸掉（本机 .env 就是这么配的，实测踩到）。测试要验这条
# 校验时各自 monkeypatch 显式设。
for name in ("CODE_REVIEW_MERGE_ENABLED", "CODE_REVIEW_MERGE_CHANNEL"):
    os.environ[name] = ""

# CI triage limits must not inherit a developer .env: tests assert exact defaults
# and set their own values when exercising overrides.
for name in (
    "CI_TRIAGE_OUTPUT_DIR",
    "CI_TRIAGE_MAX_JOBS",
    "CI_TRIAGE_MAX_LOG_CHARS",
):
    os.environ[name] = ""

# 飞书回调的验签凭据同理：不置空的话，开发机 .env 里配好的
# FEISHU_VERIFICATION_TOKEN 会让 /feishu/event 在测试里要求 body 携带 token，
# 于是 5 条路由用例（构造的是不带 token 的 v2 事件）会 401 —— 这正是它们此前
# 被 skip 掉的真实原因之一（理由写的是"需要真实环境"，其实是被环境**污染**）。
# 置空 = 未配置；再显式开 insecure，让这两条路由在测试里可达（策略见
# app/middleware/auth.py，与 /webhook、/dashboard 共用同一判定）。
# 验签本身的行为由 test_feishu_signature.py 直接断言，不走 env。
# 同理，HITL_APPROVER_IDS 也必须置空（2026-09-29 补）：开发者按文档配好自己的审批人
# 白名单之后，本地跑测试会把白名单带进测试进程 —— 那些**不带 operator**（或 operator
# 不在名单里）的回调用例就全部 403。本次就是这么红的：5 条 /webhook/callback 用例从
# 200 变 403，而代码没错，是环境渗进来了。需要白名单的用例各自 monkeypatch 显式设。
for name in ("FEISHU_VERIFICATION_TOKEN", "FEISHU_ENCRYPT_KEY", "HITL_APPROVER_IDS"):
    os.environ[name] = ""
os.environ["GATEWAY_ALLOW_INSECURE"] = "1"

# 协作链路的配置同理由：开发者 .env 若开着 COLLAB_ENABLED 或配了
# COLLAB_VERIFY_COMMAND，会让协作相关单测继承本机配置。置空 = 未配置
# （fail-closed 相关测试各自显式 monkeypatch）。
for name in ("COLLAB_ENABLED", "COLLAB_VERIFY_COMMAND"):
    os.environ[name] = ""

# 向量库集成测试：未配置 VECTOR_DB_DSN 时跳过需要真实 PG 连接的测试。
# 这些测试验证的是 pgvector client 的行为，不是业务逻辑，跳过不影响单元测试覆盖。
_needs_vector_db = pytest.mark.skipif(
    not os.getenv("VECTOR_DB_DSN"),
    reason="VECTOR_DB_DSN not set; skipping vector DB integration tests",
)

# 同理，单测不能继承开发者 .env 里的真实 LLM 凭据：意图路由的
# router_llm 会在测试期间真的发起外网请求，超时取消后还会触发 litellm
# 的 “coroutine was never awaited” 告警，让结果依赖网络。需要 LLM 配置
# 的用例各自用 monkeypatch 显式注入（见 test_intent_router_wiring.py）。
for name in (
    "LLM_MODEL",
    "LLM_API_KEY",
    "LLM_BASE_URL",
    "LLM_FALLBACK_MODELS",
    "ROUTER_LLM_MODEL",
    "ROUTER_LLM_API_KEY",
    "ROUTER_LLM_BASE_URL",
    "MICRO_LLM_MODEL",
    "MICRO_LLM_API_KEY",
    "MICRO_LLM_BASE_URL",
    "OPENAI_API_KEY",
    "OMNIROUTE_API_KEY",
):
    os.environ[name] = ""

# GITHUB_TOKEN / 飞书应用凭据同理：settings 在 import 期读取，开发机 .env 里的
# 真实值若漏进来，"是否已配置"的分支就会依赖开发者的机器（又一种非 hermetic）。
# 需要凭据的用例各自 monkeypatch settings 对应字段（见 test_review_agent.py）。
for name in (
    "GITHUB_TOKEN",
    "FEISHU_APP_ID",
    "FEISHU_APP_SECRET",
    "MOA_DEFAULT_ROLE",
    "GOVERNANCE_REPOS",
):
    os.environ[name] = ""

# 审计日志同理隔离：request_logger 的 WAL 与 audit_stats 的读取都走 settings.log_dir
# （LOG_DIR）。不隔离的话，跑一次 pytest 会把测试请求写进开发机真实的 logs/audit-*.jsonl
# ——而 dashboard 的审计统计读的就是那份文件，等于测试污染面板数字（2026-09-24 实测
# 42 条 h2-sess / web:test-* 条目混在真实审计里）。
_TEST_LOG_DIR = tempfile.mkdtemp(prefix="moa-test-audit-")
os.environ["LOG_DIR"] = _TEST_LOG_DIR
atexit.register(shutil.rmtree, _TEST_LOG_DIR, ignore_errors=True)
