from __future__ import annotations

import logging
import os
from typing import Any

from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("moa.config")


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true"}


def _parse_int(value: str | None, default: int, *, name: str = "") -> int:
    """Parse an int, falling back to ``default`` on garbage.

    Deliberately forgiving: a malformed env var should not stop the gateway
    from booting. The timeout settings above parse with bare ``int()`` and will
    raise on bad input; new settings use this instead. When ``name`` is given,
    the fallback is announced via a warning so silent misconfiguration at
    least leaves a trace in the log.
    """
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        if name:
            logger.warning("配置项 %s=%r 不是合法整数，回退默认值 %s", name, value, default)
        return default


def _parse_float(value: str | None, default: float, *, name: str = "") -> float:
    """Parse a float, falling back to ``default`` on garbage (see _parse_int)."""
    if value is None or not value.strip():
        return default
    try:
        return float(value.strip())
    except ValueError:
        if name:
            logger.warning("配置项 %s=%r 不是合法数字，回退默认值 %s", name, value, default)
        return default


def _parse_es_hosts(value: str | None) -> list[str]:
    if not value:
        return []
    hosts: list[str] = []
    for item in value.split(","):
        item = item.strip()
        if item:
            hosts.append(item)
    return hosts


def _parse_identity_map(
    value: str | None, *, name: str = "FEISHU_IDENTITY_MAP"
) -> dict[str, str]:
    """Parse an explicit ``user_id=canonical`` list (comma separated).

    Unknown/malformed entries are ignored with a warning rather than guessed.
    """
    result: dict[str, str] = {}
    if not value:
        return result
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        open_id, sep, canonical = item.partition("=")
        open_id = open_id.strip()
        canonical = canonical.strip()
        if not sep or not open_id or not canonical:
            logger.warning("%s 条目 %r 缺少 user_id=canonical，已忽略", name, item)
            continue
        result[open_id] = canonical
    return result


def _parse_sentinel_hosts(value: str | None) -> list[tuple[str, int]]:
    if not value:
        return []
    hosts: list[tuple[str, int]] = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        parts = item.split(":", 1)
        if len(parts) != 2:
            logger.warning("REDIS_SENTINEL_HOSTS 条目 %r 缺少 host:port，已忽略", item)
            continue
        host, port = parts
        try:
            hosts.append((host.strip(), int(port)))
        except ValueError:
            logger.warning("REDIS_SENTINEL_HOSTS 条目 %r 端口不是整数，已忽略", item)
            continue
    return hosts


class Settings:
    def __init__(self) -> None:
        self.env: str = os.getenv("MOA_ENV", "dev")
        # 编排引擎选择：fsm（默认，自研状态机）| langgraph（可选第二引擎）。
        # langgraph 需要 optional extra，未安装时 deps 会告警并回退 fsm。
        self.engine: str = (os.getenv("ENGINE", "fsm") or "fsm").strip().lower()
        self.redis_url: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")
        self.redis_sentinel_hosts: list[tuple[str, int]] = _parse_sentinel_hosts(
            os.getenv("REDIS_SENTINEL_HOSTS")
        )
        self.redis_sentinel_master: str = os.getenv("REDIS_SENTINEL_MASTER", "mymaster")
        self.redis_enable_fallback: bool = _parse_bool(os.getenv("REDIS_ENABLE_FALLBACK"), True)
        self.router_llm_timeout_ms: int = int(os.getenv("ROUTER_LLM_TIMEOUT_MS", "2000"))
        self.micro_llm_timeout_ms: int = int(os.getenv("MICRO_LLM_TIMEOUT_MS", "1000"))

        # ── 任务 Agent（拆解 / ReAct）──────────────────────────────────────
        # AGENT_LLM：任务 Agent 的拆解后端。mock（默认，正则切分，离线可跑）或
        # litellm（真模型，复用 LLM_* 配置）。此前它由 app/agent_core/task_agent.py
        # **直读 env**、且 .env.template 完全没记录，于是"有真拆解"这件事没人知道
        # 怎么打开——收编进这里，并进 test_config_consistency 的单一来源守卫。
        self.agent_llm: str = (os.getenv("AGENT_LLM", "mock") or "mock").strip().lower()
        # AGENT_MAX_STEPS：工具轮次 / ReAct 步数的**唯一**上限。此前同一概念有两个
        # 值——app/agents/stubs.py 的 MAX_TOOL_ROUNDS=3 与 ReActLoop(max_steps=8)——
        # 而 README 的架构图写的是"工具循环 <=3 轮"。统一到这里，默认取更严的 3。
        self.agent_max_steps: int = _parse_int(
            os.getenv("AGENT_MAX_STEPS"), 3, name="AGENT_MAX_STEPS"
        )
        self.hitl_enabled: bool = _parse_bool(os.getenv("HITL_ENABLED"), False)
        # 审批人白名单（逗号分隔的 open_id）。**非空即强制**：回调里点击者不在此列则拒绝，
        # 且**不消耗**挂起记录（不该让他人把待审批点没了）。留空 = 不校验（默认，保持既有行为），
        # 但那时"聊天里任何人点一下都能批准"——所以 README 与 .env.template 都写明。
        self.hitl_approver_ids: tuple[str, ...] = tuple(
            item.strip()
            for item in os.getenv("HITL_APPROVER_IDS", "").split(",")
            if item.strip()
        )
        # Web 对话 HITL 的**独立审批令牌**（2026-12-06）。dashboard 只有 Basic 共享
        # 口令，无法证明"是谁在点批准"；此前 Web 端点又把请求体里的 user_id 当身份，
        # 任何持口令者都能自报白名单 open_id 通过闸门。令牌只放请求头
        # X-HITL-Approver-Token，且**不接受 insecure 旁路**：空值即 fail-closed。
        # label 仅用于审计里的审批人标识，不作任何鉴权判断。
        self.hitl_web_approver_token: str = os.getenv("HITL_WEB_APPROVER_TOKEN", "")
        self.hitl_web_approver_label: str = os.getenv(
            "HITL_WEB_APPROVER_LABEL", "web-approver"
        )
        self.feishu_verification_token: str = os.getenv("FEISHU_VERIFICATION_TOKEN", "")
        # ⚠️ 未实现且**已删除字段**：加密模式（X-Lark-Signature 的 HMAC / 时间戳防重放，
        # 以及加密体的 AES 解密）没有接线，且无法对着真实加密回调验证，所以决定不做
        # （2026-09-23）。此前留着这个字段会让人以为它生效——实际配了它事件会被静默忽略。
        # 见 README 已知边界；要支持需：AES 解密 + 签名校验 + 时间戳窗口。
        self.feishu_encrypt_key: str = ""
        self.es_hosts: list[str] = _parse_es_hosts(os.getenv("ES_HOSTS", ""))
        self.es_index_prefix: str = os.getenv("ES_INDEX_PREFIX", "moa-audit")

        # ── 检索存储 (P4 / P5) ─────────────────────────────────────────────
        # 空 DSN = 内存存储，即当前行为，零变化；配置 DSN 后由 PostgreSQL +
        # pgvector 接管，上层消费者无需改动。
        self.vector_db_dsn: str = (
            os.getenv("VECTOR_DB_DSN", "")
            or os.getenv("CODE_REVIEW_DATABASE_URL", "")
            # 这两条是 code-review 侧历史沿用的名字，一并收编：review_store 过去
            # 自己读它们而 config 不认，于是只设 DATABASE_URL 的部署在网关上"有库"、
            # 在 review_store 上静默回落非持久化（同类分叉，2026-09-23）。
            or os.getenv("DATABASE_URL", "")
            or os.getenv("POSTGRES_URL", "")
        )
        self.vector_db_table: str = os.getenv("VECTOR_DB_TABLE", "gateway_documents")
        # 维度必须与 db/gateway_schema.sql 中的 vector(N) 一致。
        self.vector_db_embedding_dim: int = _parse_int(
            os.getenv("VECTOR_DB_EMBEDDING_DIM")
            or os.getenv("CODE_REVIEW_EMBEDDING_DIM"),
            1536,
        )
        self.vector_db_pool_min_size: int = _parse_int(
            os.getenv("VECTOR_DB_POOL_MIN_SIZE"), 1, name="VECTOR_DB_POOL_MIN_SIZE"
        )
        self.vector_db_pool_max_size: int = _parse_int(
            os.getenv("VECTOR_DB_POOL_MAX_SIZE"), 4, name="VECTOR_DB_POOL_MAX_SIZE"
        )
        self.vector_db_keyword_scan_limit: int = _parse_int(
            os.getenv("VECTOR_DB_KEYWORD_SCAN_LIMIT"), 2000, name="VECTOR_DB_KEYWORD_SCAN_LIMIT"
        )
        # strict=False：PG 不可用时降级并在 /healthz 暴露，不阻断启动。
        # 拿到稳定实例后建议置 1，让配置错误在启动阶段就暴露。
        self.vector_db_strict: bool = _parse_bool(os.getenv("VECTOR_DB_STRICT"), False)
        self.vector_db_auto_migrate: bool = _parse_bool(os.getenv("VECTOR_DB_AUTO_MIGRATE"), True)

        # ── Rerank 与检索质量评测（ADR-016/020）──────────────────────────
        # 默认关闭：未配置端点时保留 RRF 排序，不改变既有行为。
        self.rerank_enabled: bool = _parse_bool(os.getenv("RERANK_ENABLED"), False)
        self.rerank_base_url: str = (
            os.getenv("RERANK_BASE_URL", "")
            or os.getenv("RERANK_OPENAI_BASE_URL", "")
        )
        self.rerank_model: str = os.getenv("RERANK_MODEL", "")
        self.rerank_api_key: str = (
            os.getenv("RERANK_API_KEY", "")
            or os.getenv("RERANK_OPENAI_API_KEY", "")
            or os.getenv("OPENAI_API_KEY", "")
        )
        self.rerank_top_k: int = _parse_int(
            os.getenv("RERANK_TOP_K"), 5, name="RERANK_TOP_K"
        )
        self.rerank_timeout_s: float = _parse_float(
            os.getenv("RERANK_TIMEOUT_S"), 10.0, name="RERANK_TIMEOUT_S"
        )

        # ── 多 Agent 协作（ADR-022 / R6）──────────────────────────────────
        # 默认关闭：协作是新增路径，不进入请求主路径，关闭时行为零变化。
        self.collab_enabled: bool = _parse_bool(os.getenv("COLLAB_ENABLED"), False)
        self.collab_llm: str = (os.getenv("COLLAB_LLM", "mock") or "mock").strip().lower()
        # 反思回边与子任务数的双重上限：达到上限仍不通过时转人工。
        self.collab_max_rounds: int = _parse_int(
            os.getenv("COLLAB_MAX_ROUNDS"), 2, name="COLLAB_MAX_ROUNDS"
        )
        self.collab_max_subtasks: int = _parse_int(
            os.getenv("COLLAB_MAX_SUBTASKS"), 4, name="COLLAB_MAX_SUBTASKS"
        )
        # 部署方配置的验证命令（P2-2）。请求体不得提供 verify_command，实际执行的
        # 命令只从这里来；留空 = 不启用任何验证命令（工作区请求将被 4xx 拒绝）。
        self.collab_verify_command: str = os.getenv("COLLAB_VERIFY_COMMAND", "")
        # 工作区工具的宿主边界。空值 = 协作入口不允许传 workspace_path；
        # 只有显式配置一个根目录后，请求才能把该目录内的子目录交给专家。
        self.collab_workspace_root: str = os.getenv("COLLAB_WORKSPACE_ROOT", "")
        # HITL 挂起必须跨进程恢复；:memory: 仅用于显式临时运行。
        self.collab_checkpoint_path: str = os.getenv(
            "COLLAB_CHECKPOINT_PATH", "data/collab-checkpoints.sqlite3"
        )

        # ── Embedding ─────────────────────────────────────────────────────
        # 未配置则整条语义检索关闭，走 BD-01 关键词回退。仅在配置了
        # VECTOR_DB_DSN 时才会真正发起调用，因此不会影响现有的内存存储路径。
        self.embedding_api_key: str = (
            os.getenv("EMBEDDING_API_KEY", "")
            or os.getenv("CODE_REVIEW_EMBEDDING_API_KEY", "")
            or os.getenv("OPENAI_API_KEY", "")
        )
        self.embedding_base_url: str = (
            os.getenv("EMBEDDING_BASE_URL", "")
            or os.getenv("CODE_REVIEW_EMBEDDING_BASE_URL", "")
            or os.getenv("OPENAI_BASE_URL", "")
            or "https://api.openai.com/v1"
        )
        self.embedding_model: str = (
            os.getenv("EMBEDDING_MODEL", "")
            or os.getenv("CODE_REVIEW_EMBEDDING_MODEL", "")
            or "text-embedding-3-small"
        )
        self.embedding_timeout_s: float = _parse_float(
            os.getenv("EMBEDDING_TIMEOUT_S"), 10.0, name="EMBEDDING_TIMEOUT_S"
        )

        # 进程启动时是否自动跑 review 表的建表 DDL。
        #
        # 默认开（保持既有行为：以前每次 build_review_store 都会跑）。D3 的 worker
        # 是独立进程，应显式关掉：迁移要 ACCESS EXCLUSIVE 锁，worker 与 gateway
        # 都在启动时跑迁移会互相排队，而任何一条在途的只读连接就能让迁移挂死
        # （真库实测）。schema 的所有权归 gateway / 显式迁移命令，消费方不该在
        # 启动时改 schema。详见 apps/code_review_pipeline/storage/review_store.py。
        self.code_review_auto_migrate: bool = _parse_bool(
            os.getenv("CODE_REVIEW_AUTO_MIGRATE"), True
        )
        # PR 审查工作区：chroot 在临时目录里，测试命令可由仓库显式覆盖。
        # 留空时使用系统临时目录 / 自动探测 pytest。
        self.code_review_workspace_root: str = os.getenv(
            "CODE_REVIEW_WORKSPACE_ROOT", ""
        )
        self.code_review_verify_command: str = os.getenv(
            "CODE_REVIEW_VERIFY_COMMAND", ""
        )

        # 写回 GitHub 默认**关**（即 dry-run）。刻意与"功能开关"的直觉相反：
        # 往真实 PR 上贴评论是有外部后果的动作，而漏发只是少一次自动化。
        # 所以默认走 dry-run（判定路径完全相同，只在最后一步停下），要真发显式开。
        self.code_review_publish_dry_run: bool = _parse_bool(
            os.getenv("CODE_REVIEW_PUBLISH_DRY_RUN"), True
        )
        # Review L1 / feedback are demo defaults, but both have explicit kill
        # switches so an operator can return to the R0 pipeline without a code
        # change.
        self.code_review_critic_enabled: bool = _parse_bool(
            os.getenv("CODE_REVIEW_CRITIC_ENABLED"), True
        )
        self.code_review_finding_feedback_enabled: bool = _parse_bool(
            os.getenv("CODE_REVIEW_FINDING_FEEDBACK_ENABLED"), True
        )

        # ── 变更管线（ADR-030）────────────────────────────────────────────
        # 默认关：推送分支/开 PR 是外部写操作，必须显式开启且经人工审批。
        self.change_agent_push_enabled: bool = _parse_bool(
            os.getenv("CHANGE_AGENT_PUSH_ENABLED"), False
        )
        # 变更 agent 的模型。留空则管线以 model_not_configured 终止，
        # 不会静默降级成本机小模型（ADR-030 决策 8）。
        self.change_agent_model: str = os.getenv("CHANGE_AGENT_MODEL", "")
        self.change_agent_verify_command: str = os.getenv(
            "CHANGE_AGENT_VERIFY_COMMAND",
            self.code_review_verify_command,
        )
        self.change_agent_base_branch: str = os.getenv(
            "CHANGE_AGENT_BASE_BRANCH", "main"
        )
        # 验证门禁的超时上限。run_command 自带的 300s 是给"跑一条观察命令"设计的；
        # 真门禁（tests/unit）在本机实测 578s，用默认值会把一次正确的改动判成
        # exit=124 超时，进而误挡成 verify_failed。默认 900s 留了约 1.5 倍余量。
        # 用 _parse_float：非法值退回默认并告警，不会让整条管线起不来。
        change_verify_timeout_s: float = _parse_float(
            os.getenv("CHANGE_AGENT_VERIFY_TIMEOUT"),
            900.0,
            name="CHANGE_AGENT_VERIFY_TIMEOUT",
        )
        if change_verify_timeout_s <= 0:
            logger.warning(
                "配置项 CHANGE_AGENT_VERIFY_TIMEOUT=%r 不是正数，回退默认值 900.0",
                change_verify_timeout_s,
            )
            change_verify_timeout_s = 900.0
        self.change_agent_verify_timeout_s: float = change_verify_timeout_s

        # ── 受治理仓库交付（ADR-031）────────────────────────────────────
        self.delivery_topology: str = (
            os.getenv("DELIVERY_TOPOLOGY", "single") or "single"
        ).strip().lower()
        self.delivery_max_steps: int = _parse_int(
            os.getenv("DELIVERY_MAX_STEPS"),
            40,
            name="DELIVERY_MAX_STEPS",
        )
        self.delivery_max_tokens: int = _parse_int(
            os.getenv("DELIVERY_MAX_TOKENS"),
            400_000,
            name="DELIVERY_MAX_TOKENS",
        )
        self.delivery_run_record_dir: str = (
            os.getenv("DELIVERY_RUN_RECORD_DIR", "data/delivery-runs")
            or "data/delivery-runs"
        ).strip()
        # 仓库档案目录（ADR-041）：`<owner>/<repo>.toml` 承载该仓库的
        # verify_command / base_branch。档案**属于部署方**，不读被交付仓库的检出。
        # 相对路径按本仓库根解析；档案存在即优先于 CHANGE_AGENT_* 环境变量，
        # 档案损坏时 fail-closed（不回退环境变量）。
        self.delivery_repo_profile_dir: str = (
            os.getenv("DELIVERY_REPO_PROFILE_DIR", "config/repos") or "config/repos"
        ).strip() or "config/repos"
        # CI triage is read-only evidence collection. These limits bound local
        # artifacts and downloaded logs; none of them enable GitHub writes.
        self.ci_triage_output_dir: str = (
            os.getenv("CI_TRIAGE_OUTPUT_DIR", "data/ci-triage")
            or "data/ci-triage"
        ).strip()
        self.ci_triage_max_jobs: int = _parse_int(
            os.getenv("CI_TRIAGE_MAX_JOBS"),
            10,
            name="CI_TRIAGE_MAX_JOBS",
        )
        self.ci_triage_max_log_chars: int = _parse_int(
            os.getenv("CI_TRIAGE_MAX_LOG_CHARS"),
            50_000,
            name="CI_TRIAGE_MAX_LOG_CHARS",
        )
        # ── 每日治理摘要卡 ──────────────────────────────────────────────
        # 只读聚合合并通道与 delivery run，按本地日发送一次。DIGEST_TARGET
        # 留空时回退 CODE_REVIEW_MERGE_CHANNEL；两者都空则不发送、不写状态。
        self.digest_enabled: bool = _parse_bool(
            os.getenv("DIGEST_ENABLED"), True
        )
        self.digest_hour: int = _parse_int(
            os.getenv("DIGEST_HOUR"), 9, name="DIGEST_HOUR"
        )
        self.digest_target: str = (
            os.getenv("DIGEST_TARGET", "") or ""
        ).strip()
        self.digest_state_dir: str = (
            os.getenv("DIGEST_STATE_DIR", "data/digest") or "data/digest"
        ).strip() or "data/digest"

        # ── 合并通道（ADR-021）────────────────────────────────────────────
        # 默认关：合并是有外部后果的写操作，必须显式开启才生效。
        self.code_review_merge_enabled: bool = _parse_bool(
            os.getenv("CODE_REVIEW_MERGE_ENABLED"), False
        )
        # 合并审批卡片的收件目标（飞书 chat_id）。**独立于**审查通知的
        # CODE_REVIEW_FEISHU_CHANNEL：合并审批是"人做决策"的动作，与审查报告
        # 的推送目标分开，避免审查报告把审批卡片淹没。
        self.code_review_merge_channel: str = os.getenv("CODE_REVIEW_MERGE_CHANNEL", "")
        # ── 飞书推送审批（A1 / ADR-042）──────────────────────────────────
        # 默认关：开的时候 delivery run 会阻塞等待飞书卡片，而不是读终端。
        # 关的时候终端端口行为逐字不变。
        self.feishu_push_approval_enabled: bool = _parse_bool(
            os.getenv("FEISHU_PUSH_APPROVAL_ENABLED"), False
        )
        self.feishu_push_approval_timeout_s: int = _parse_int(
            os.getenv("FEISHU_PUSH_APPROVAL_TIMEOUT_S"),
            1800,
            name="FEISHU_PUSH_APPROVAL_TIMEOUT_S",
        )
        # 操作者自己的飞书 open_id。空 = 无法验证「approver ≠ operator」，
        # 默认 fail-closed；只有显式 GATEWAY_ALLOW_INSECURE=1 才放行并标记 gate。
        self.feishu_operator_open_id: str = (
            os.getenv("FEISHU_OPERATOR_OPEN_ID", "") or ""
        ).strip()
        # 飞书官方 SDK 长连接（WD-CHANNEL-1）：显式开关，默认关。
        # 打开但缺 FEISHU_APP_ID/SECRET 时由长连接服务 fail-closed（不假装在线）。
        self.feishu_long_connection_enabled: bool = _parse_bool(
            os.getenv("FEISHU_LONG_CONNECTION_ENABLED"), False
        )
        # 显式的人类身份映射：`open_id=canonical`，逗号分隔。
        # canonical 形如 `github:login` / `human:name` / `agent:id`。未声明的映射
        # 一律不猜：approver 与 operator 无法证明不同人时 fail-closed。
        self.feishu_identity_map: dict[str, str] = _parse_identity_map(
            os.getenv("FEISHU_IDENTITY_MAP", "")
        )
        # ── 钉钉渠道适配器（WD-CHANNEL-1 契约补充 F；mock-only）──────────────
        # 仅用于 mock 回调样本验证：默认不启用外发（不会发起任何钉钉网络请求）、
        # 不填真实凭据；配置项仅在 .env.template 里说明。
        self.dingtalk_outbound_enabled: bool = _parse_bool(
            os.getenv("DINGTALK_OUTBOUND_ENABLED"), False
        )
        self.dingtalk_callback_secret: str = (
            os.getenv("DINGTALK_CALLBACK_SECRET", "") or ""
        ).strip()
        self.dingtalk_approver_ids: tuple[str, ...] = tuple(
            item.strip()
            for item in os.getenv("DINGTALK_APPROVER_IDS", "").split(",")
            if item.strip()
        )
        self.dingtalk_identity_map: dict[str, str] = _parse_identity_map(
            os.getenv("DINGTALK_IDENTITY_MAP", ""), name="DINGTALK_IDENTITY_MAP"
        )
        # 合并审批卡的有效期（秒）。过期后点击被拒（expired）并置卡失效。
        self.feishu_merge_approval_ttl_s: int = _parse_int(
            os.getenv("FEISHU_MERGE_APPROVAL_TTL_S"),
            3600,
            name="FEISHU_MERGE_APPROVAL_TTL_S",
        )
        # 审批卡收件目标；未单独配置时沿用合并审批会话。
        self.delivery_approval_chat_id: str = (
            os.getenv("DELIVERY_APPROVAL_CHAT_ID", "") or ""
        ).strip() or self.code_review_merge_channel
        # 轮询间隔（秒）。网关跑在笔记本上，经 Tailscale Funnel 暴露，
        # 休眠时 GitHub 推来的事件会丢，轮询在恢复后能补上。
        self.code_review_merge_poll_interval_s: int = _parse_int(
            os.getenv("CODE_REVIEW_MERGE_POLL_INTERVAL_S"), 60,
            name="CODE_REVIEW_MERGE_POLL_INTERVAL_S",
        )
        # ── 仓库治理对账（P0-A / repo-governance-personal-20261130）──────────
        # 逗号分隔的 owner/name。**默认空 = 对账关闭**（webhook 仍是唯一入口），
        # 不从 config/repos/*.toml 推断：交付档案与"治理哪些仓库"是两个概念。
        self.governance_repos: tuple[str, ...] = tuple(
            item.strip()
            for item in os.getenv("GOVERNANCE_REPOS", "").split(",")
            if item.strip()
        )
        # 对账周期独立于 CI 轮询：CI 仍按 CODE_REVIEW_MERGE_POLL_INTERVAL_S 走。
        self.governance_reconcile_interval_s: int = _parse_int(
            os.getenv("GOVERNANCE_RECONCILE_INTERVAL_S"),
            180,
            name="GOVERNANCE_RECONCILE_INTERVAL_S",
        )
        # 发卡幂等 claim 的 TTL（秒），默认 7 天。
        self.governance_card_claim_ttl_s: int = _parse_int(
            os.getenv("GOVERNANCE_CARD_CLAIM_TTL_S"),
            604800,
            name="GOVERNANCE_CARD_CLAIM_TTL_S",
        )
        # ── GitHub 原生合并审批（ADR-040）────────────────────────────────
        # 默认关：白名单 login 在 PR 上评论 ``APPROVE <bundle_hash>`` 就触发真实
        # 合并，是新增的外部写入口，必须显式打开。未开时 worker 不读评论、不调
        # 任何额外 API。
        self.github_comment_approval_enabled: bool = _parse_bool(
            os.getenv("GITHUB_COMMENT_APPROVAL_ENABLED"), False
        )
        # 允许批准合并的 GitHub 登录名（逗号分隔，比较时大小写不敏感）。
        # **空 = 通道未配置，一条都不批**（fail-closed）。这是与
        # ``HITL_APPROVER_IDS`` 相互独立的一套身份命名空间：飞书 open_id 不会
        # 因为同名而被这里接受，反之亦然。
        self.github_approver_logins: tuple[str, ...] = tuple(
            item.strip()
            for item in os.getenv("GITHUB_APPROVER_LOGINS", "").split(",")
            if item.strip()
        )

        # ── 鉴权与端口（原 main.py / __main__.py 的旁路 env 读取，收编统一校验）──
        self.webhook_auth_token: str = os.getenv("WEBHOOK_AUTH_TOKEN", "")
        self.dashboard_password: str = os.getenv("DASHBOARD_PASSWORD", "")
        # 保留原始字符串：真值集合（1/true/yes/on）由 auth.insecure_mode_enabled
        # 判定，与 _parse_bool 的 {1,true} 刻意不同，不要"统一"两者。
        self.gateway_allow_insecure: str = os.getenv("GATEWAY_ALLOW_INSECURE", "")
        # 裸 int()：端口写错属于启动失败级错误，语义与旧 __main__ 入口一致。
        self.gateway_port: int = int(os.getenv("GATEWAY_PORT") or os.getenv("APP_PORT") or "8081")

        # ── 2026-09-24 收编：此前这些概念散落多处各自读 env（有的 config 根本不认），
        # 是 ADR-012 那类"同一概念多个读取点"的未关完实例。现在唯一的读取点在这里，
        # tests/unit/test_config_consistency.py 的守卫自动开始覆盖它们。
        # RBAC 的兜底角色：payload 未带 role 时的默认（guard / pipeline / graph 三处共用）。
        # 空串=未配置（与其他配置同一约定）：conftest 用置空来中和开发机的 .env。
        self.default_role: str = (os.getenv("MOA_DEFAULT_ROLE", "operator") or "operator").strip()
        # 飞书应用凭据（HITL 卡片 / 事件适配器 / 通知器 / 面板展示共用）。
        self.feishu_app_id: str = os.getenv("FEISHU_APP_ID", "")
        self.feishu_app_secret: str = os.getenv("FEISHU_APP_SECRET", "")
        # OTel 导出端点（tracing 初始化 + 面板展示）。
        self.otel_exporter_otlp_endpoint: str = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
        # GitHub 令牌（PR 审查链路的唯一凭据来源）。
        self.github_token: str = os.getenv("GITHUB_TOKEN", "")
        # GitHub webhook 签名密钥（X-Hub-Signature-256 的 HMAC 密钥）。
        # 与 GITHUB_TOKEN 分工不同：token 是**读/写 API** 的凭据（我方主动
        # 调 GitHub 时用），这个是**验证入站请求**的共享密钥（GitHub 签给我方
        # 的 webhook 时用）。2026-10-01 之前本项目对该端点零校验：任何人 POST
        # 一个伪造的 PR 事件都能让流水线跑起来；在加写回之后，那等于让别人
        # 替我们往任意仓库发评论。未配置时端点 fail-closed（见
        # apps/code_review_pipeline/routing/github_review_route.py）。
        self.github_webhook_secret: str = os.getenv("GITHUB_WEBHOOK_SECRET", "")
        # 交付事件 webhook（issue #26）：PR opened/synchronize/closed → 合并通道。
        # 默认关闭，与 COLLAB_ENABLED / CHANGE_AGENT_PUSH_ENABLED 同一姿态——
        # 打开后 PR 一进通道就会被轮询、弹审批卡，没有这个开关等于默认改行为。
        self.delivery_webhook_enabled: bool = _parse_bool(
            os.getenv("DELIVERY_WEBHOOK_ENABLED"), False
        )
        # 审计日志目录与保留期。此前 .env.template 文档写了 LOG_DIR / LOG_RETENTION_DAYS，
        # 但**没有任何代码读它们**（wal 硬编码 "logs"/90，audit_stats 也硬编码 "logs"）——
        # 两个死旋钮，这里复活它们。
        self.log_dir: str = os.getenv("LOG_DIR", "logs")
        self.log_retention_days: int = _parse_int(
            os.getenv("LOG_RETENTION_DAYS"), 90, name="LOG_RETENTION_DAYS"
        )

        # ── 预算拦截（M6）─────────────────────────────────────────────────
        # 0 = 只核算不拦截（默认，行为与未引入预算层完全一致）；
        # >0 = per-session 累计成本达到限额后拒后续请求。
        self.budget_session_limit_usd: float = _parse_float(
            os.getenv("BUDGET_SESSION_LIMIT_USD"), 0.0, name="BUDGET_SESSION_LIMIT_USD"
        )

        # ── 上下文预算（上下文工程：裁剪与压缩）───────────────────────────
        # token 估算口径见 app/context_budget.py（CJK 按字计）。0 = 禁用该项预算，
        # 保持既有行为；本机 1024 上下文的演示模型建议两个都设 384。
        self.context_history_budget: int = _parse_int(
            os.getenv("CONTEXT_HISTORY_BUDGET"), 1024, name="CONTEXT_HISTORY_BUDGET"
        )
        self.context_summary_budget: int = _parse_int(
            os.getenv("CONTEXT_SUMMARY_BUDGET"), 1024, name="CONTEXT_SUMMARY_BUDGET"
        )

        self.validate()

    def validate(self) -> None:
        """启动期 fail-fast 校验：只拦截"配置了但非法"的值。

        约定：空串/未配置一律放行并回落默认——tests/conftest.py 依赖
        "置空即屏蔽"的语义，本项目对缺失配置保持 forgiving。校验在
        Settings.__init__ 尾部执行，因此 import 期即暴露错误配置
        （deps 在 import 期就会用这些值构造单例，lifespan 里再校验太晚）。
        """
        def _raw(*names: str) -> str:
            for name in names:
                raw = (os.getenv(name) or "").strip()
                if raw:
                    return raw
            return ""

        dim_raw = _raw("VECTOR_DB_EMBEDDING_DIM", "CODE_REVIEW_EMBEDDING_DIM")
        if dim_raw:
            try:
                dim = int(dim_raw)
            except ValueError:
                dim = -1
            if dim <= 0:
                raise ValueError(
                    f"VECTOR_DB_EMBEDDING_DIM 必须是正整数（与 db schema 的 vector(N) 一致），得到 {dim_raw!r}"
                )
        for name, value in (
            ("ROUTER_LLM_TIMEOUT_MS", self.router_llm_timeout_ms),
            ("MICRO_LLM_TIMEOUT_MS", self.micro_llm_timeout_ms),
            ("AGENT_MAX_STEPS", self.agent_max_steps),
        ):
            if value <= 0:
                raise ValueError(f"{name} 必须为正整数，得到 {value}")
        if self.vector_db_pool_min_size > self.vector_db_pool_max_size:
            raise ValueError(
                "VECTOR_DB_POOL_MIN_SIZE 不能大于 VECTOR_DB_POOL_MAX_SIZE "
                f"（min={self.vector_db_pool_min_size}, max={self.vector_db_pool_max_size}）"
            )
        if not 1 <= self.gateway_port <= 65535:
            raise ValueError(f"GATEWAY_PORT 必须在 1-65535 之间，得到 {self.gateway_port}")
        if self.budget_session_limit_usd < 0:
            raise ValueError(
                f"BUDGET_SESSION_LIMIT_USD 不能为负（0 表示只核算不拦截），得到 {self.budget_session_limit_usd}"
            )
        for name, value in (
            ("CONTEXT_HISTORY_BUDGET", self.context_history_budget),
            ("CONTEXT_SUMMARY_BUDGET", self.context_summary_budget),
        ):
            if value < 0:
                raise ValueError(f"{name} 不能为负（0 表示禁用该预算），得到 {value}")
        if self.log_retention_days <= 0:
            raise ValueError(f"LOG_RETENTION_DAYS 必须为正整数，得到 {self.log_retention_days}")
        if self.code_review_merge_poll_interval_s <= 0:
            raise ValueError(
                f"CODE_REVIEW_MERGE_POLL_INTERVAL_S 必须为正整数，"
                f"得到 {self.code_review_merge_poll_interval_s}"
            )
        if self.governance_reconcile_interval_s <= 0:
            raise ValueError(
                "GOVERNANCE_RECONCILE_INTERVAL_S 必须为正整数，"
                f"得到 {self.governance_reconcile_interval_s}"
            )
        if self.governance_card_claim_ttl_s <= 0:
            raise ValueError(
                "GOVERNANCE_CARD_CLAIM_TTL_S 必须为正整数，"
                f"得到 {self.governance_card_claim_ttl_s}"
            )
        if self.delivery_topology not in {"single", "verified"}:
            raise ValueError(
                "DELIVERY_TOPOLOGY 只允许 single 或 verified，"
                f"得到 {self.delivery_topology!r}"
            )
        if self.delivery_max_steps <= 0:
            raise ValueError(
                f"DELIVERY_MAX_STEPS 必须为正整数，得到 {self.delivery_max_steps}"
            )
        if self.delivery_max_tokens <= 0:
            raise ValueError(
                f"DELIVERY_MAX_TOKENS 必须为正整数，得到 {self.delivery_max_tokens}"
            )
        if not self.delivery_run_record_dir:
            raise ValueError("DELIVERY_RUN_RECORD_DIR 不能为空")
        if self.ci_triage_max_jobs <= 0:
            raise ValueError(
                f"CI_TRIAGE_MAX_JOBS 必须为正整数，得到 {self.ci_triage_max_jobs}"
            )
        if self.ci_triage_max_log_chars <= 0:
            raise ValueError(
                "CI_TRIAGE_MAX_LOG_CHARS 必须为正整数，"
                f"得到 {self.ci_triage_max_log_chars}"
            )
        if not self.ci_triage_output_dir:
            raise ValueError("CI_TRIAGE_OUTPUT_DIR 不能为空")
        # 合并通道由**独立 worker 进程**轮询（app/merge_worker.py），网关与 worker
        # 各建一份 merge_store。无共享 DSN 时两边都是进程内存，worker 看不到网关
        # 建的记录，通道永远不动、也不报错。这是"配了却静默不生效"，所以在启动时
        # 当作非法配置拒掉。
        if self.code_review_merge_enabled and not self.vector_db_dsn:
            raise ValueError(
                "CODE_REVIEW_MERGE_ENABLED=1 需要共享数据库："
                "请配置 VECTOR_DB_DSN 或 CODE_REVIEW_DATABASE_URL。"
                "合并通道的 worker 与网关是两个进程，内存实现下状态不共享，通道不会推进"
            )
        if self.rerank_enabled and not self.rerank_base_url:
            raise ValueError(
                "RERANK_ENABLED=1 时必须配置 RERANK_BASE_URL；"
                "未配置端点时无法安全地启用精排"
            )
        if self.collab_max_rounds < 0:
            raise ValueError(f"COLLAB_MAX_ROUNDS 不能为负，得到 {self.collab_max_rounds}")
        if self.collab_max_subtasks < 1:
            raise ValueError(
                f"COLLAB_MAX_SUBTASKS 必须为正整数，得到 {self.collab_max_subtasks}"
            )
        # P2-2 fail-closed：协作端点在鉴权白名单保护下（/api/ 前缀）。口令为空或
        # 显式开启 GATEWAY_ALLOW_INSECURE 时协作会无鉴权放行，启动期直接拒绝，
        # 绝不允许静默以开放状态运行。
        if self.collab_enabled:
            from app.middleware.auth import insecure_mode_enabled

            if not self.dashboard_password or insecure_mode_enabled(
                self.gateway_allow_insecure
            ):
                raise ValueError(
                    "COLLAB_ENABLED=1 需要受保护的管理口令：DASHBOARD_PASSWORD 为空或 "
                    "GATEWAY_ALLOW_INSECURE=1 时协作端点无鉴权放行，"
                    "禁止启动（fail-closed）"
                )

    def to_redis_config(self) -> dict[str, Any]:
        return {
            "url": self.redis_url,
            "sentinel_hosts": self.redis_sentinel_hosts,
            "sentinel_master": self.redis_sentinel_master,
            "enable_fallback": self.redis_enable_fallback,
        }


settings = Settings()
