from __future__ import annotations
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from app.config import settings
from app.deps import _retriever, pipeline, vector_client
from app.middleware.auth import insecure_mode_enabled
import logging
import pathlib
import time
from typing import Any

logger = logging.getLogger("moa.routes.health")
router = APIRouter()
_healthz_cache: dict[str, Any] = {"at": 0.0, "result": None}
_HEALTHZ_TTL = 5.0

# 审计链自检的文件大小上限：/healthz 挂在请求路径上（5 秒缓存一次），不该在这里做
# 全量文件 IO。超大文件交给 CLI（scripts/verify_audit_chain.py）。
_CHAIN_CHECK_MAX_BYTES = 8 * 1024 * 1024


def _audit_chain_check() -> dict[str, str]:
    """校验**最新一个**审计文件的哈希链（ADR-019 那条回路的末端之一）。

    链在此前**没有任何消费者**——写出来却没人跑，"篡改可发现"就没有回路末端。
    这里和 CLI 一起构成末端：healthz 只回答"最近这个文件有没有被动过"且代价封顶，
    全量校验是 CLI 的活。

    返回 ``{check, detail}``：``check`` 进 ``checks`` 参与健康判定（``ok`` 在
    ``healthy_values`` 里，``degraded: …`` 不在，于是断裂会把 status 拉成 degraded）；
    ``detail`` 是给人看的一句话，放在 ``checks`` 之外。
    """
    from app.audit.wal import verify_audit_dir

    directory = pathlib.Path(settings.log_dir)
    files = sorted(directory.glob("audit-*.jsonl"))
    if not files:
        return {"check": "ok", "detail": "无审计文件"}
    newest = files[-1]
    try:
        size = newest.stat().st_size
    except OSError as exc:
        return {"check": "ok", "detail": f"读不到 {newest.name}（{exc}）"}
    if size > _CHAIN_CHECK_MAX_BYTES:
        return {
            "check": "ok",
            "detail": (
                f"{newest.name} 过大（{size // (1024 * 1024)}MB），"
                "请用 scripts/verify_audit_chain.py 全量校验"
            ),
        }
    report = verify_audit_dir(directory, limit=1)
    if not report:
        return {"check": "ok", "detail": "无审计文件"}
    name, (line, chained) = next(iter(report.items()))
    if chained == 0:
        # 链上线（2026-09-28）**之前**写的文件没有哈希字段 —— 无链可校验。
        # 说成"断裂"会让信号永远红（永远红和永远绿一样没人看）；说成"完整"则是假的。
        return {"check": "ok", "detail": f"{name} 无链可校验（链上线前的数据）"}
    if line is not None:
        return {
            "check": f"degraded: 审计链断裂 {name}:{line}",
            "detail": f"{name} 第 {line} 行起无法证明未被改动",
        }
    return {"check": "ok", "detail": f"{name} 链完整（{chained} 行带链）"}


async def _merge_worker_check() -> str:
    """合并 worker 的三态检查：``disabled`` / ``running`` / ``degraded: ...``。

    合并通道关闭是合法部署（``disabled`` 健康）；开启后心跳缺失或过期才降级。
    这里**绝不向外抛异常**：``/healthz`` 是附加能力，不该因为 Redis 抖动 5xx。
    """
    try:
        if not settings.code_review_merge_enabled:
            return "disabled"
        from apps.code_review_pipeline.merge_preflight import (
            read_worker_heartbeat_age_s,
            worker_heartbeat_max_age_s,
        )

        age = await read_worker_heartbeat_age_s()
        if age is None:
            return "degraded: merge worker 心跳缺失（python -m app.merge_worker 未启动）"
        max_age = worker_heartbeat_max_age_s()
        if age > max_age:
            return (
                f"degraded: merge worker 心跳过期（{age:.0f}s > {max_age:.0f}s）"
            )
        return "running"
    except Exception as exc:  # noqa: BLE001 - 健康探针任意异常都降级为字符串，healthz 不能 500
        return f"degraded: merge worker 检查失败：{str(exc)[:60]}"


def _age_since(iso_value: Any) -> float | None:
    """ISO 时间戳到现在的秒数；解析不了就返回 None（观测面不猜）。"""
    if not isinstance(iso_value, str) or not iso_value.strip():
        return None
    from datetime import UTC, datetime

    try:
        at = datetime.fromisoformat(iso_value)
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return max(0.0, (datetime.now(UTC) - at).total_seconds())


async def _delivery_check() -> tuple[str, dict[str, object]]:
    """投递/对账三段状态（D5）。

    ``GOVERNANCE_REPOS`` 为空时**在碰 Redis 之前**返回 ``disabled``：默认部署
    不受影响，``test_health_merge_worker`` / ``test_healthz_cache`` 也靠这一点
    保持连接次数不变。这些字段放在 ``checks`` 之外，不参与 ``all_healthy``。
    """
    fields: dict[str, object] = {
        "last_delivery_at": None,
        "last_reconcile_at": None,
        "reconcile_lag_s": None,
        "backfilled_last_run": None,
    }
    if not settings.governance_repos:
        return "disabled", fields
    try:
        from apps.code_review_pipeline import reconcile as governance

        state = governance.build_delivery_state()
        received = await state.read(governance.DELIVERY_LAST_RECEIVED_KEY)
        reconcile_state = await state.read(governance.RECONCILE_STATE_KEY)
    except Exception as exc:  # noqa: BLE001 - 主动读取观测键：异常降级为字符串
        return f"degraded: 投递状态读取失败：{str(exc)[:60]}", fields

    if received:
        fields["last_delivery_at"] = received.get("at")
    if not reconcile_state:
        return (
            "degraded: 对账尚未运行（GOVERNANCE_REPOS 已开启）",
            fields,
        )

    fields["last_reconcile_at"] = reconcile_state.get("at")
    fields["backfilled_last_run"] = reconcile_state.get("backfilled")
    lag = _age_since(reconcile_state.get("at"))
    fields["reconcile_lag_s"] = lag
    if not reconcile_state.get("ok"):
        error = str(reconcile_state.get("error") or "unknown")[:60]
        return f"degraded: 上次对账失败：{error}", fields
    # D5 的阈值必须与 reconcile 的常量同源，否则两处各自漂移（F4）。
    max_lag = governance.RECONCILE_LAG_MULTIPLIER * int(
        settings.governance_reconcile_interval_s
    )
    if lag is not None and lag > max_lag:
        return f"degraded: 对账已 {lag:.0f}s 未运行（阈值 {max_lag}s）", fields
    return "ok", fields


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "version": "0.1.0"}

@router.get("/healthz")
async def healthz() -> dict[str, object]:
    now = time.monotonic()
    if _healthz_cache["result"] is not None and now - _healthz_cache["at"] < _HEALTHZ_TTL:
        return dict(_healthz_cache["result"])
    checks = {}
    redis_check = "unknown"
    try:
        from app.redis_state.store import RedisConfig, RedisStateStore
        store = RedisStateStore(RedisConfig(url=settings.redis_url))
        client = await store.connect()
        pong = await client.ping()
        if pong:
            redis_check = "fallback_memory" if store.is_fallback else "connected"
        await store.close()
    except Exception as e:  # noqa: BLE001 - redis 健康探针：任意异常都要转成 checks 字符串，healthz 不能 500
        redis_check = "error: " + str(e)[:50]
    checks["redis"] = redis_check
    # 检索后端必须可见：静默退回内存存储会让"数据其实没落盘"这件事无人知晓。
    vector_info = vector_client.describe()
    dim_mismatch = int(vector_info.get("embedding_dim_mismatches") or 0)
    if dim_mismatch:
        # 模型返回的维度与表不符 → 向量被逐条丢弃、稠密腿永远空、检索静默退化成纯稀疏。
        # 这**是健康问题**（语义索引实际上没在建立），不能算正常；启动时的表维度校验
        # 抓不到它（配置与表一致，错的是模型），所以由这个计数兜住（2026-09-28）。
        checks["vectordb"] = (
            f"degraded: {dim_mismatch} 条 embedding 维度与表不符、已丢弃（语义索引未建立）"
        )
    elif vector_info.get("degraded"):
        checks["vectordb"] = f"degraded: {str(vector_info.get('reason') or 'unknown')[:60]}"
    else:
        checks["vectordb"] = str(vector_info.get("backend", "unknown"))
    check_chain = _audit_chain_check()
    checks["audit_chain"] = check_chain["check"]
    # 合并 worker 是独立进程（ADR-021）：通道开着但进程没起时，卡片永远不来。
    # disabled/running 都算健康；degraded 会把整体 status 拉下来。
    checks["merge_worker"] = await _merge_worker_check()
    # 投递/对账：只加不减。disabled / ok 算健康；degraded 前缀把 status 拉下来。
    delivery_check, delivery_fields = await _delivery_check()
    checks["delivery"] = delivery_check
    # "memory" 是受支持的零配置模式，与 redis 的 fallback_memory 同级；
    # 只有 "degraded: ..." 才代表配置与实际不符，需要告警。
    healthy_values = {
        "connected",
        "ok",
        "healthy",
        "fallback_memory",
        "memory",
        "postgres",
        "running",
        "disabled",
    }
    all_healthy = all(v in healthy_values for v in checks.values())
    # 引擎不是健康项（没有"坏值"），所以放在 checks 之外，避免污染
    # all_healthy 的取值集合。
    describe = getattr(pipeline, "describe", None)
    engine_name = str(describe().get("engine", "fsm")) if callable(describe) else "fsm"
    # 审批链路的状态必须可见（2026-09-28）：`HITL_ENABLED` 的默认值是 **false**
    # （app/config.py），而审批人白名单为空时走 fail-closed——"审批根本没生效"
    # 和"谁能批"这两件事此前在运行时完全看不见，只能去读 .env 才知道。
    # 放在 checks 之外：它们是**配置事实**，不是健康项，不该把 status 拉成 degraded。
    if not settings.hitl_enabled:
        hitl_state = "disabled(HITL_ENABLED=false)：输出不会被挂起等人工"
    elif settings.hitl_approver_ids:
        hitl_state = f"enabled(审批人白名单 {len(settings.hitl_approver_ids)} 人)"
    elif insecure_mode_enabled(settings.gateway_allow_insecure):
        hitl_state = "enabled(⚠️ 无白名单且 GATEWAY_ALLOW_INSECURE=1：能看到卡片的人都能批)"
    else:
        hitl_state = "enabled(⚠️ 无白名单且非 insecure：所有审批都会被拒)"
    result = {
        "status": "healthy" if all_healthy else "degraded",
        "checks": checks,
        "engine": engine_name,
        "hitl": hitl_state,
        "audit_chain": check_chain["detail"],
        **delivery_fields,
    }
    _healthz_cache["at"] = now
    _healthz_cache["result"] = result
    return result

@router.delete("/api/v1/privacy/user/{user_id}")
async def privacy_erase(user_id: str) -> JSONResponse:
    deleted = {}
    try:
        count = await _retriever._client.delete_by_metadata({"user_id": user_id})
        deleted["vectordb"] = count
    except Exception:
        # 隐私删除必须 fail-closed（契约 ble001-exception-debt-20261117，B 类）：
        # 向量删除失败时不能回 status=ok，否则调用方会误以为用户数据已清除。
        # 记录后原样上抛，由统一错误契约交付 500；宽捕获只用于记录任意后端故障。
        logger.exception("privacy erase failed user=%s", user_id)
        raise
    logger.info("privacy erase user=%s deleted=%s", user_id, deleted)
    return JSONResponse({"user_id": user_id, "deleted": deleted, "status": "ok"})
