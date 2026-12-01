"""golden path 的操作入口（D5）。

    python -m app.cli demo review 42
    python -m app.cli demo status "owner/repo#42@sha"
    python -m app.cli demo approve "owner/repo#42@sha"

**为什么 ``demo review`` 走真实 HTTP + 真实签名，而不是直接调内部函数。**
直接调会跳过这次要验的全部东西：HMAC 验签、幂等判据、入队、202 语义。换句话说，
那样跑出来的"成功"只能证明函数没崩，证明不了底座是通的。而这条命令存在的意义
就是让人在 90 秒内亲眼看到 <1s 返回 202、第二次 200、崩溃后被认领。

``demo status`` / ``demo approve`` 则**直接**调内部函数：它们是人在终端前的操作，
不走 HTTP 就不会额外需要一个审批端点（那是另一件事，不在本轮范围）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from apps.code_review_pipeline.delivery.approval_port import (
    TerminalPushApprovalPort,
    build_push_approval_port as _build_push_approval_port,
)

# 兼容既有导入：测试与外部脚本从 ``app.cli`` 取这个类名。列进 ``__all__``
# 让死代码检查知道它是**有意的再导出**，不是没人用的 import。
__all__ = ["TerminalPushApprovalPort"]


def _identity_from_task_key(task_key: str) -> tuple[str, int, str]:
    """``owner/repo#42@sha`` -> ``(repo, 42, sha)``。

    task_key 保持可解析是刻意的：CLI、审计 --task、错误信息全都用它当唯一句柄，
    而如果它是一串不透明哈希，这三处就都得另外维护一张映射表。
    """
    repo, sep, rest = task_key.partition("#")
    if not sep or "@" not in rest:
        raise ValueError(f"task_key 格式应为 owner/repo#<pr>@<sha>，收到 {task_key!r}")
    number, _, sha = rest.partition("@")
    return repo, int(number), sha


def _fixture_keys(path: str) -> list[str]:
    with open(path, "r", encoding="utf-8") as fh:
        return sorted(json.load(fh).get("pulls", {}))


def _fixture_pull(path: str, repo: str, pr_number: int) -> dict[str, Any] | None:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh).get("pulls", {}).get(f"{repo}#{pr_number}")


async def _head_sha_for_demo(repo: str, pr_number: int, explicit: str | None) -> str:
    """决定这次投递的 head sha。

    **离线通道下必须取自 fixture**，不能自己推导一个：worker 是按 payload 里的 sha
    去建任务行的，而它从 fixture 读到的 `pr.head.sha` 若是另一个值，结论就会落到
    另一行任务上——于是 `demo status` 显示 queued、库里却多了一行 done。这不是
    "数据不一致的小问题"，而是 demo 会展示出一个假的成功。

    所以规则是：显式 ``--sha`` > fixture 里的值 > **向 GitHub 现取**。

    真 GitHub 模式下曾经在这里"按 (repo, pr) 稳定推导"一个假 sha，那个值只在
    离线通道下成立（fixture 的 sha 是我们自己定的）。接了真 token 之后它会立刻
    分叉：webhook 按假 sha 建任务行，而 worker 从 GitHub 取回**真** sha 再把结论
    写到真 sha 那一行——于是库里多出一行，`demo status` 盯着的那一行永远停在
    queued。现取真实 sha 同时保住了幂等演示：同一个 PR 在没有新 commit 时 sha
    不变，所以 `demo review 42` 连跑两次第二次仍然撞幂等。
    """
    if explicit:
        return explicit
    from apps.code_review_pipeline.routing.github_provider import fixture_path

    path = fixture_path()
    if path:
        # 文件读挪出事件循环：ruff ASYNC230。CLI 是同步入口，这层只是为了让
        # 两条取 sha 的路径（本地文件 / GitHub API）共用一个 async 函数。
        entry = await asyncio.to_thread(_fixture_pull, path, repo, pr_number)
        if entry is None:
            raise ValueError(
                f"fixture {path} 里没有 {repo}#{pr_number}；"
                f"现有：{', '.join(sorted(_fixture_keys(path))) or '(空)'}"
            )
        return str(entry.get("pr", {}).get("head", {}).get("sha", ""))

    from apps.code_review_pipeline.routing.github_client import GitHubRepo
    from apps.code_review_pipeline.routing.github_provider import build_github_client

    owner, _, name = repo.partition("/")
    github = build_github_client()
    try:
        pr = await github.get_pr(GitHubRepo(owner=owner, name=name), pr_number)
        return str(pr.get("head", {}).get("sha", ""))
    finally:
        close = getattr(github, "aclose", None)
        if close is not None:
            await close()


def build_webhook_payload(repo: str, pr_number: int, head_sha: str, action: str) -> dict[str, Any]:
    """一份形态真实的 ``pull_request`` 事件。

    字段取自 GitHub 的实际 schema（含 labels / requested_reviewers 这类 webhook
    带、但 ``pulls/:n`` API 不一定同形的字段），因为入队时落库的就是这份 payload
    ——字段名写错的话，库里的 labels/reviewers 会静默变空，而这正是 D2 修过的那类
    "不报错但数据丢了"。
    """
    return {
        "action": action,
        "number": pr_number,
        "pull_request": {
            "id": 900_000 + pr_number,
            "number": pr_number,
            "title": f"[demo] PR #{pr_number} 可靠性底座验收",
            "state": "open",
            "user": {"login": "shing26"},
            "head": {"sha": head_sha},
            "base": {"sha": "0" * 40},
            "html_url": f"https://github.com/{repo}/pull/{pr_number}",
            "diff_url": f"https://github.com/{repo}/pull/{pr_number}.diff",
            "labels": [{"name": "demo"}],
            "requested_reviewers": [{"login": "moa-bot"}],
        },
        "repository": {"full_name": repo},
        "sender": {"login": "shing26"},
    }


async def _post_webhook(payload: dict[str, Any], url: str, secret: str) -> tuple[int, dict[str, Any]]:
    import httpx

    from apps.code_review_pipeline.routing.github_signature import sign_payload

    # 签名必须对**实际发出的字节**算。所以自己序列化再把 content 交给 httpx；
    # 用 json= 让 httpx 序列化的话，两次序列化规则可能不同（分隔符 / 转义）。
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            url,
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Delivery": f"demo-{payload['pull_request']['head']['sha'][:12]}",
                "X-Hub-Signature-256": sign_payload(raw, secret),
            },
        )
    try:
        return resp.status_code, dict(resp.json())
    except ValueError:
        return resp.status_code, {"raw": resp.text[:400]}


def cmd_demo_review(args: argparse.Namespace) -> int:
    from app.config import settings

    secret = settings.github_webhook_secret
    if not secret:
        print(
            "GITHUB_WEBHOOK_SECRET 未设置，服务会 fail-closed 拒掉这次投递。\n"
            "  设置方法：在 .env 里加一行 GITHUB_WEBHOOK_SECRET=<任意串>，两侧用同一个值。",
            file=sys.stderr,
        )
        return 2

    repo = args.repo
    try:
        head_sha = asyncio.run(_head_sha_for_demo(repo, args.pr_number, args.sha))
    except Exception as exc:  # noqa: BLE001 - CLI 要把取 sha 失败说成人话
        # 现取 sha 会撞上 GitHub 的 401/404（token 失效、PR 不存在），而这些
        # 在这里必须变成一句可执行的提示，而不是一段 httpx 栈。
        print(f"取不到 {repo}#{args.pr_number} 的真实 head sha：{exc}", file=sys.stderr)
        print(
            "  先用 `uv run python scripts/doctor.py` 看 github 那一项；"
            "离线演示请设 CODE_REVIEW_GITHUB_FIXTURE。",
            file=sys.stderr,
        )
        return 2
    payload = build_webhook_payload(repo, args.pr_number, head_sha, args.event)
    url = f"http://{args.host}:{args.port}/webhook/github/review"

    # 计时**之前**先把依赖 import 掉。
    #
    # ``_post_webhook`` 内部才 import httpx，而它整个包在计时区间内。`import httpx`
    # 在这台机器上实测 ~640ms，于是"投递耗时"量的其实是 Python 的 import：同一个
    # 网关用直连客户端量是 19ms，走 CLI 却是 625~763ms，差额几乎全在这一条 import
    # 上。这正是"把阈值从 1000 挪到 1500 来通过"最该避免的假绿。
    import httpx  # noqa: F401 - 副作用是把它装进 sys.modules

    from apps.code_review_pipeline.routing.github_signature import (  # noqa: F401
        sign_payload,
    )

    started = time.perf_counter()
    status, body = asyncio.run(_post_webhook(payload, url, secret))
    elapsed_ms = (time.perf_counter() - started) * 1000

    print(f"POST {url}")
    print(f"  -> HTTP {status} in {elapsed_ms:.0f}ms")
    for key in ("status", "state", "task_key", "trace_id", "message", "detail", "reason"):
        if key in body:
            print(f"  {key}: {body[key]}")
    task_key = str(body.get("task_key") or f"{repo}#{args.pr_number}@{head_sha}")
    print("\n下一步：")
    print(f"  uv run python -m app.cli demo status  \"{task_key}\"")
    print(f"  uv run python -m app.cli demo approve \"{task_key}\"")

    # 202 与 200 都是"底座按预期工作"，只有 4xx/5xx 才算失败。
    return 0 if status in (200, 202) else 1


def cmd_demo_status(args: argparse.Namespace) -> int:
    identity = _identity_from_task_key(args.task_key)
    from apps.code_review_pipeline.storage.review_store import build_review_store

    store = build_review_store()
    state = store.get_task_state(identity)
    posted = store.get_posted_review_id(identity)
    print(f"task_key : {args.task_key}")
    print(f"identity : {identity}")
    print(f"state    : {state or '(任务行不存在——还没投递过?)'}")
    print(f"posted   : {posted or '(未写回)'}")
    return 0 if state else 1


def _summary_from_audit(task_key: str) -> str:
    """从审计链里还原一条人读得懂的结论摘要。

    审计链保留每个 agent 的严重度计数，即使审查结论行尚未写入，也能给 CLI
    一个可解释的摘要。逐条 finding 的定位与反馈由 review store 单独持久化。
    """
    from app.audit.recorder import entries_for_trace
    from app.config import settings
    import pathlib

    rows = entries_for_trace(pathlib.Path(settings.log_dir), task_key)
    counts: dict[str, int] = {}
    for row in rows:
        if row.get("agent_name") == "human_decision":
            continue
        for part in str(row.get("agent_output", "")).split(","):
            if "=" not in part:
                continue
            sev, _, num = part.partition("=")
            counts[sev.strip()] = counts.get(sev.strip(), 0) + int(num.strip() or 0)
    if not counts:
        return f"moa code review: `{task_key}`"
    breakdown = "，".join(f"{k} {v}" for k, v in sorted(counts.items()))
    return f"moa code review: `{task_key}`\n\n发现：{breakdown}。"


def _finding_dicts_for_task(store: Any, task_key: str) -> tuple[dict[str, Any], ...]:
    trace_id = task_key if task_key.startswith("cr_") else f"cr_{task_key}"
    rows = store.list_findings(trace_id)
    return tuple(
        {
            "finding_uid": item.finding_uid,
            "severity": item.severity,
            "file": item.file,
            "line": item.line,
            "title": item.title,
            "description": item.description,
            "suggestion": item.suggestion,
            "evidence": list(item.evidence),
        }
        for item in rows
        if getattr(item, "status", "") == "published"
    )


def cmd_demo_approve(args: argparse.Namespace) -> int:
    identity = _identity_from_task_key(args.task_key)

    async def run() -> str:
        from app.config import settings
        from apps.code_review_pipeline.approval import approve_task, reject_task
        from apps.code_review_pipeline.routing.github_provider import build_github_client
        from apps.code_review_pipeline.storage.review_store import build_review_store

        store = build_review_store()
        review_trace_id = args.task_key if args.task_key.startswith("cr_") else f"cr_{args.task_key}"
        if args.reject:
            return await reject_task(
                store, identity, review_trace_id,
                operator=args.operator, reason=args.reject,
            )
        github = build_github_client()
        try:
            findings = _finding_dicts_for_task(store, args.task_key)
            # --real 才真发；默认与 settings 一致（dry-run）。dry-run 走的是**完全
            # 相同**的判定路径（主判据 -> marker 兜底），只在最后一步停下。
            dry_run = not args.real and settings.code_review_publish_dry_run
            outcome = await approve_task(
                store, github, identity, review_trace_id,
                operator=args.operator,
                summary=_summary_from_audit(args.task_key),
                dry_run=dry_run,
                findings=findings,
                require_feedback=bool(findings)
                and settings.code_review_finding_feedback_enabled,
            )
        finally:
            close = getattr(github, "aclose", None)
            if close is not None:
                await close()
        return outcome.status + (f" (review_id={outcome.review_id})" if outcome.review_id else "")

    print(f"task_key : {args.task_key}")
    print(f"result   : {asyncio.run(run())}")
    return 0


def _delivery_repo_profile_root() -> Path:
    """档案目录。相对路径按**部署仓库根**解析，而不是当前工作目录。

    档案属于部署方（ADR-041）：不能从被交付仓库的检出里读，否则每个仓库都得
    先被交付一次才能配置。
    """
    from app.config import settings

    configured = Path(settings.delivery_repo_profile_dir)
    if configured.is_absolute():
        return configured
    return Path(__file__).resolve().parents[1] / configured


def _resolved_base_branch(args: argparse.Namespace, resolved: Any) -> tuple[str, str]:
    """返回 (base_branch, 来源)。显式参数 > 仓库档案 > 环境变量。"""
    if getattr(args, "_base_branch_explicit", False):
        return args.base_branch, "argument --base-branch"
    if resolved.profile_path is not None:
        return resolved.base_branch, resolved.base_source
    return resolved.base_branch, "env CHANGE_AGENT_BASE_BRANCH"


def cmd_delivery_run(args: argparse.Namespace) -> int:
    from app.agents.provider import LLMClient, LLMConfig
    from app.config import settings
    from apps.code_review_pipeline.change.pipeline import ChangePipeline
    from apps.code_review_pipeline.delivery.adapters.github import (
        GitHubChangeAdapter,
    )
    from apps.code_review_pipeline.delivery.adapters.production_agent import (
        ProductionImplementer,
    )
    from apps.code_review_pipeline.delivery.audit import WalDeliveryAudit
    from apps.code_review_pipeline.delivery.flow import DeliveryFlow
    from apps.code_review_pipeline.delivery.lockfile import (
        StaleLockReplaced,
        acquire,
        read_holder,
    )
    from apps.code_review_pipeline.delivery.models import (
        DeliveryPolicy,
        DeliveryRequest,
        FailureCode,
    )
    from apps.code_review_pipeline.delivery.repo_profile import (
        RepoProfileError,
        resolve_delivery_config,
    )
    from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore
    from apps.code_review_pipeline.delivery.workspace import (
        GitHubWorkspaceProvisioner,
    )
    from apps.code_review_pipeline.merge_store import (
        PostgresMergeStore,
        build_merge_store,
    )
    from apps.code_review_pipeline.routing.github_provider import build_github_client

    if not settings.change_agent_push_enabled:
        print(
            "CHANGE_AGENT_PUSH_ENABLED=0；delivery run 是真实交付入口。"
            "dry-run 请使用 scripts/run_change_demo.py。",
            file=sys.stderr,
        )
        return 2
    if settings.delivery_topology != "single":
        print(
            "delivery run 当前只支持 single topology；verified topology "
            "属于另行规划的 S1 实验，不能静默降级。",
            file=sys.stderr,
        )
        return 2
    if not settings.change_agent_model.strip():
        print("CHANGE_AGENT_MODEL 未配置", file=sys.stderr)
        return 2
    try:
        resolved = resolve_delivery_config(
            args.repo,
            _delivery_repo_profile_root(),
            env_verify_command=settings.change_agent_verify_command,
            env_base_branch=settings.change_agent_base_branch,
        )
    except RepoProfileError as exc:
        # 坏档案 fail-closed：绝不回退环境变量（见 plans/repo-profile-20261117.md）。
        print(f"仓库档案不可用: {exc}", file=sys.stderr)
        return 2
    verify_command = resolved.verify_command
    if not verify_command:
        print("CHANGE_AGENT_VERIFY_COMMAND 未配置", file=sys.stderr)
        return 2
    base_branch, _ = _resolved_base_branch(args, resolved)
    print(
        f"verify command: {' '.join(verify_command)} "
        f"(source: {resolved.verify_source})"
    )
    print(
        f"fast verify  : {' '.join(resolved.fast_verify_command)} "
        f"(source: {resolved.fast_verify_source})"
    )
    if not settings.github_token:
        print("GITHUB_TOKEN 未配置", file=sys.stderr)
        return 2

    # 防重复启动（delivery-watchdog-v1）：同一条 (record_dir, repo) 一次只
    # 允许一个 delivery 进程。持有者还活着就拒绝（exit 3）；持有者已死就
    # 抢走锁并警告——2026-11-12 有两个被放弃的 run 挂了 22 小时没人发现。
    lock_path = (
        Path(settings.delivery_run_record_dir)
        / ".locks"
        / f"delivery-{args.repo.replace('/', '-')}.lock"
    )
    lock = acquire(lock_path)
    if lock is None:
        holder = read_holder(lock_path)
        if holder is not None:
            print(
                f"delivery 已在运行: pid={holder.pid} "
                f"started_at={holder.started_at} host={holder.host}; "
                f"拒绝重复启动 ({lock_path})",
                file=sys.stderr,
            )
        else:
            print(f"delivery lock 被占用: {lock_path}", file=sys.stderr)
        return 3
    if isinstance(lock, StaleLockReplaced):
        print(
            f"warning: replaced stale lock held by pid={lock.previous.pid} "
            f"started_at={lock.previous.started_at} host={lock.previous.host}",
            file=sys.stderr,
        )

    try:
        merge_store = build_merge_store()
        if not isinstance(merge_store, PostgresMergeStore):
            print(
                "delivery run 需要共享 MergeStore；请配置 "
                "VECTOR_DB_DSN 或 CODE_REVIEW_DATABASE_URL",
                file=sys.stderr,
            )
            return 2

        config = LLMConfig.from_env("LLM")
        config.model = settings.change_agent_model
        llm = LLMClient(config)
        github = build_github_client()
        policy = DeliveryPolicy(
            verify_command=verify_command,
            topology=settings.delivery_topology,
            max_steps=settings.delivery_max_steps,
            max_tokens=settings.delivery_max_tokens,
        )
        request = DeliveryRequest(
            trace_id=args.trace_id,
            repo=args.repo,
            base_sha=args.base_sha,
            base_branch=base_branch,
            branch=args.branch,
            goal=args.goal,
            title=args.title,
            body=args.body,
            origin=args.origin,
            source_ref=args.source_ref,
        )

        async def execute():
            try:
                with tempfile.TemporaryDirectory(prefix="moa-delivery-") as raw:
                    workspace = await GitHubWorkspaceProvisioner(
                        github=github
                    ).materialize(
                        repo=args.repo,
                        base_sha=args.base_sha,
                        destination=Path(raw) / "workspace",
                    )
                    pipeline = ChangePipeline(
                        github=github,
                        repo=args.repo,
                        workspace=workspace,
                        verify_command=verify_command,
                        model_name=settings.change_agent_model,
                        base_branch=base_branch,
                        push_enabled=True,
                        verify_timeout_s=settings.change_agent_verify_timeout_s,
                    )
                    adapter = GitHubChangeAdapter(
                        pipeline=pipeline,
                        merge_store=merge_store,
                    )
                    flow = DeliveryFlow(
                        workspace=workspace,
                        policy=policy,
                        implementer=ProductionImplementer(
                            llm=llm,
                            verify_command=resolved.fast_verify_command,
                            command_timeout_s=settings.change_agent_verify_timeout_s,
                        ),
                        preparer=adapter,
                        approval=_build_push_approval_port(github),
                        publisher=adapter,
                        recorder=DeliveryRunStore(
                            settings.delivery_run_record_dir
                        ),
                        audit=WalDeliveryAudit(),
                        github=github,
                        heartbeat_dir=Path(settings.delivery_run_record_dir),
                    )
                    return await flow.run(request)
            finally:
                await merge_store.close()
                await llm.aclose()
                await github.aclose()

        run = asyncio.run(execute())
        print(f"run_id    : {run.run_id}")
        print(f"state     : {run.state.value}")
        print(f"failure   : {run.failure.to_dict() if run.failure else '-'}")
        if run.push is not None:
            print(f"pr        : {run.push.pull_request.url}")
            print(f"head_sha  : {run.push.pull_request.head_sha}")
        print(f"record    : {settings.delivery_run_record_dir}/{run.run_id}.json")
        if run.state.value in {"failed", "budget_exhausted"}:
            print(f"resume    : delivery resume --run-id {run.run_id}")
        elif run.state.value == "needs_human":
            print(f"view      : delivery view --run-id {run.run_id}")
        elif (
            run.failure is not None
            and run.failure.code is FailureCode.APPROVAL_TIMED_OUT
        ):
            print(f"resume    : delivery resume --run-id {run.run_id}")
        if run.state.value == "waiting_ci":
            return 0
        if run.state.value == "ready_for_push_approval" and run.failure is None:
            return 0
        return 1
    finally:
        lock.release()


def _one_line(value: Any) -> str:
    return " ".join(str(value).split())


def _stdout_is_tty() -> bool:
    try:
        return bool(sys.stdout.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def _print_delivery_view_summary(run: Any) -> None:
    """TTY 下把摘要写到 stderr；stdout 始终只留给机器可读 JSON。"""
    out = sys.stderr
    print(f"run_id   : {run.run_id}", file=out)
    print(f"state    : {run.state.value}", file=out)
    failure = run.failure
    if failure is None:
        print("failure  : -", file=out)
    else:
        message = _one_line(failure.message) or "-"
        print(f"failure  : {failure.code.value} - {message}", file=out)
    push = run.push
    if push is None:
        print("pr       : -", file=out)
        print("head_sha : -", file=out)
    else:
        pr = push.pull_request
        print(f"pr       : #{pr.number} {pr.url}", file=out)
        print(f"head_sha : {pr.head_sha}", file=out)
    merge = run.merge
    if merge is None:
        print("ci       : -", file=out)
        print("merge    : -", file=out)
        return
    failing = [
        _one_line(item.get("name", ""))
        for item in merge.ci_failing[:5]
        if item.get("name")
    ]
    ci_line = merge.ci_state or "-"
    if failing:
        ci_line = f"{ci_line} failing: {', '.join(failing)}"
    print(f"ci       : {ci_line}", file=out)
    merged_sha = merge.merged_sha or "-"
    print(f"merge    : {merge.state} merged_sha={merged_sha}", file=out)


def cmd_delivery_view(args: argparse.Namespace) -> int:
    """Show the current DeliveryRun view with the latest MergeRecord."""
    from app.config import settings
    from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore
    from apps.code_review_pipeline.merge_store import build_merge_store

    store = DeliveryRunStore(settings.delivery_run_record_dir)
    run = store.load(args.run_id)
    merge_store = build_merge_store()

    async def read() -> object:
        try:
            return await store.reconcile(run, merge_store)
        finally:
            close = getattr(merge_store, "close", None)
            if close is not None:
                await close()

    current = asyncio.run(read())
    if _stdout_is_tty():
        _print_delivery_view_summary(current)
    print(json.dumps(current.to_dict(), ensure_ascii=False, indent=2))
    return 0


def cmd_delivery_stats(args: argparse.Namespace) -> int:
    """Summarize persisted delivery runs without mutating the run store."""
    from datetime import date

    from app.config import settings
    from apps.code_review_pipeline.delivery.stats import (
        collect_stats,
        format_stats,
    )

    raw_since = getattr(args, "since", None)
    since = None
    if raw_since:
        try:
            since = date.fromisoformat(raw_since)
        except ValueError:
            print(
                f"--since 需要 YYYY-MM-DD 格式: {raw_since!r}",
                file=sys.stderr,
            )
            return 2

    stats = collect_stats(settings.delivery_run_record_dir, since=since)
    if getattr(args, "json", False):
        print(json.dumps(stats, ensure_ascii=False, indent=2))
    else:
        print(
            format_stats(
                stats,
                directory=settings.delivery_run_record_dir,
                since=since,
            )
        )
    return 0


def cmd_delivery_preflight(args: argparse.Namespace) -> int:
    """开工前自检。

    两次真实交付（issue #43）都是实现+验证全部跑完，才在推送那一步被 403 拒掉；
    这条命令把那组判断提到开工之前。默认只读，``--probe-workflows`` 才会为了
    验证 Workflows 写权限建一个不被任何 ref 引用的 tree。
    """
    import json as _json

    from app.config import settings
    from apps.code_review_pipeline.delivery.preflight import run_preflight
    from apps.code_review_pipeline.delivery.repo_profile import (
        RepoProfileError,
        resolve_delivery_config,
    )
    from apps.code_review_pipeline.merge_store import build_merge_store
    from apps.code_review_pipeline.routing.github_provider import build_github_client

    try:
        resolved = resolve_delivery_config(
            args.repo,
            _delivery_repo_profile_root(),
            env_verify_command=settings.change_agent_verify_command,
            env_base_branch=settings.change_agent_base_branch,
        )
    except RepoProfileError as exc:
        print(f"仓库档案不可用: {exc}", file=sys.stderr)
        return 2
    base_branch, base_source = _resolved_base_branch(args, resolved)
    print(f"base branch : {base_branch} (source: {base_source})")
    if not settings.github_token:
        print("GITHUB_TOKEN 未配置", file=sys.stderr)
        return 2

    github = build_github_client()
    merge_store = None
    try:
        merge_store = build_merge_store()
    except Exception as exc:  # noqa: BLE001 - 自检要把失败说出来，不是崩掉
        print(f"MergeStore 初始化失败: {exc}", file=sys.stderr)

    async def execute():
        try:
            return await run_preflight(
                args.repo,
                github=github,
                base_branch=base_branch,
                merge_store=merge_store,
                probe_workflows=args.probe_workflows,
                verify_command=resolved.verify_command,
            )
        finally:
            close = getattr(github, "aclose", None)
            if close is not None:
                await close()
            if merge_store is not None:
                store_close = getattr(merge_store, "close", None)
                if store_close is not None:
                    await store_close()

    report = asyncio.run(execute())
    if args.json:
        print(_json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        for check in report.checks:
            print(f"{check.status:<8} {check.name:<12} {check.detail}")
    return 0 if report.ok else 1


def cmd_delivery_ci_triage(args: argparse.Namespace) -> int:
    """Collect and diagnose failed CI evidence without writing to GitHub."""
    import httpx

    from app.config import settings

    if not settings.github_token:
        print("GITHUB_TOKEN 未配置", file=sys.stderr)
        return 2

    from apps.code_review_pipeline.delivery.adapters import github_ci
    from apps.code_review_pipeline.delivery.ci_triage import (
        build_ci_triage_report,
        invalidate_ci_triage_request,
        write_ci_triage_artifacts,
        write_ci_triage_unavailable_artifacts,
    )
    from apps.code_review_pipeline.routing.github_provider import (
        build_github_client,
    )

    github = build_github_client()

    async def execute():
        try:
            collector = github_ci.GitHubCiEvidenceCollector(
                github=github,
                max_jobs=settings.ci_triage_max_jobs,
                max_log_chars=settings.ci_triage_max_log_chars,
            )
            evidence = await collector.collect(
                repo=args.repo,
                head_sha=args.sha,
            )
            report = build_ci_triage_report(
                evidence,
                base_branch=args.base_branch,
                branch=args.branch,
                trace_id=args.trace_id,
            )
            return write_ci_triage_artifacts(
                report,
                settings.ci_triage_output_dir,
            )
        finally:
            await github.aclose()

    try:
        artifacts = asyncio.run(execute())
    except github_ci.CiNotFailed as exc:
        invalidate_ci_triage_request(
            trace_id=args.trace_id,
            head_sha=args.sha,
            directory=settings.ci_triage_output_dir,
        )
        print(f"CI triage skipped: {exc}", file=sys.stderr)
        return 1
    except httpx.HTTPStatusError as exc:
        unavailable = write_ci_triage_unavailable_artifacts(
            repo=args.repo,
            head_sha=args.sha,
            trace_id=args.trace_id,
            directory=settings.ci_triage_output_dir,
            status_code=exc.response.status_code,
        )
        print(
            "CI triage failed: GitHub API returned "
            f"HTTP {exc.response.status_code}",
            file=sys.stderr,
        )
        print(f"report    : {unavailable.json_path}", file=sys.stderr)
        print(f"markdown  : {unavailable.markdown_path}", file=sys.stderr)
        print(
            "human review required; CI failure status was not established; "
            "no GitHub writes performed.",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:  # noqa: BLE001 - CI triage CLI：任意失败都要撤销请求并打印人话返回 1，CLI 不能抛栈
        invalidate_ci_triage_request(
            trace_id=args.trace_id,
            head_sha=args.sha,
            directory=settings.ci_triage_output_dir,
        )
        print(f"CI triage failed: {exc}", file=sys.stderr)
        print(
            "human review required; CI failure status was not established; "
            "no GitHub writes performed.",
            file=sys.stderr,
        )
        return 1

    print(f"report    : {artifacts.json_path}")
    print(f"markdown  : {artifacts.markdown_path}")
    print(f"request   : {artifacts.request_path}")
    print("human review required; no GitHub writes performed.")
    return 0


def cmd_delivery_digest(args: argparse.Namespace) -> int:
    """Print the governance digest; send only when ``--send`` is given."""
    from dataclasses import replace
    from datetime import UTC, datetime

    from app.config import settings
    from apps.code_review_pipeline.delivery import digest
    from apps.code_review_pipeline.merge_store import build_merge_store

    now = datetime.now(UTC).astimezone()
    merge_records = None
    merge_error = ""

    async def load_records():
        store = build_merge_store()
        try:
            return store.list_open()
        finally:
            close = getattr(store, "close", None)
            if close is not None:
                await close()

    try:
        merge_records = asyncio.run(load_records())
    except Exception as exc:  # noqa: BLE001 - 摘要段降级为"不可用"，命令仍输出
        merge_error = digest.summarize_exception(exc)

    report = digest.build_digest_report(
        now,
        merge_records=merge_records,
        merge_error=merge_error,
        run_dir=settings.delivery_run_record_dir,
    )
    if getattr(args, "json", False):
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.text)

    if not getattr(args, "send", False):
        return 0
    target = (
        settings.digest_target
        or settings.code_review_merge_channel
        or ""
    ).strip()
    if not settings.digest_enabled:
        print("digest skipped: DIGEST_ENABLED=false")
        return 0
    if not target:
        print("digest skipped: DIGEST_TARGET 与 CODE_REVIEW_MERGE_CHANNEL 均为空")
        return 0
    path = digest.state_path(settings.digest_state_dir)
    state = digest.load_state(path)
    if not digest.should_attempt(now, hour=settings.digest_hour, state=state):
        print("digest skipped: 今日已发送或仍在 15 分钟重试下限内")
        return 0
    state = replace(state, last_attempt_at=now.isoformat())
    digest.save_state(path, state)

    from app import deps
    from apps.code_review_pipeline.notifications.merge_notifier import (
        MergeNotifier,
    )

    deps.init_feishu()
    message_id = asyncio.run(
        MergeNotifier(default_target=target).send_digest_card(
            report.text, target=target
        )
    )
    if not message_id:
        print("digest send failed; next attempt respects the 15-minute backoff")
        return 1
    digest.save_state(
        path,
        replace(
            state,
            last_sent_date=now.date().isoformat(),
            message_id=str(message_id),
        ),
    )
    print(f"digest sent: {message_id}")
    return 0


def cmd_delivery_resume(args: argparse.Namespace) -> int:
    """重入搁浅记录：门禁重入/合并对齐不重跑实现者；FAILED/BUDGET_EXHAUSTED 经 retry 重跑。"""
    from app.config import settings
    from apps.code_review_pipeline.delivery.resume import resume_run
    from apps.code_review_pipeline.delivery.retry import RetryOutcome
    from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore
    from apps.code_review_pipeline.merge_store import (
        PostgresMergeStore,
        build_merge_store,
    )
    from apps.code_review_pipeline.routing.github_provider import build_github_client

    if not settings.github_token:
        print("GITHUB_TOKEN 未配置", file=sys.stderr)
        return 2
    merge_store = build_merge_store()
    if not isinstance(merge_store, PostgresMergeStore):
        print(
            "delivery resume 需要共享 MergeStore（publish 要登记合并记录）；"
            "请配置 VECTOR_DB_DSN 或 CODE_REVIEW_DATABASE_URL",
            file=sys.stderr,
        )
        return 2
    github = build_github_client()
    store = DeliveryRunStore(settings.delivery_run_record_dir)

    async def execute():
        try:
            return await resume_run(
                args.run_id,
                store=store,
                github=github,
                merge_store=merge_store,
                settings=settings,
                approval_port=_build_push_approval_port(github),
            )
        finally:
            close = getattr(merge_store, "close", None)
            if close is not None:
                await close()
            await github.aclose()

    outcome = asyncio.run(execute())
    if isinstance(outcome, RetryOutcome):
        print(f"parent_run_id: {outcome.parent_run_id}")
        run = outcome.run
        if run is not None:
            print(f"run_id    : {run.run_id}")
            print(f"state     : {run.state.value}")
            print(f"failure   : {run.failure.to_dict() if run.failure else '-'}")
            print(
                f"record    : {settings.delivery_run_record_dir}"
                f"/{run.run_id}.json"
            )
        if outcome.reason:
            print(outcome.reason, file=sys.stderr)
        return outcome.exit_code
    if outcome.view is not None:
        print(json.dumps(outcome.view, ensure_ascii=False, indent=2))
        return outcome.exit_code
    run = outcome.run
    if run is not None:
        print(f"run_id    : {run.run_id}")
        print(f"state     : {run.state.value}")
        if run.push is not None:
            print(f"pr        : {run.push.pull_request.url}")
            print(f"head_sha  : {run.push.commit_sha}")
    if outcome.reason:
        print(outcome.reason, file=sys.stderr)
    return outcome.exit_code


def cmd_delivery_abandon(args: argparse.Namespace) -> int:
    """人工终结一条交付记录；只写本地记录与合并通道，不碰任何 GitHub 远端。"""
    from app.config import settings
    from apps.code_review_pipeline.delivery.abandon import abandon_run
    from apps.code_review_pipeline.delivery.run_store import DeliveryRunStore
    from apps.code_review_pipeline.merge_store import (
        PostgresMergeStore,
        build_merge_store,
    )

    store = DeliveryRunStore(settings.delivery_run_record_dir)
    try:
        run = store.load(args.run_id)
    except FileNotFoundError:
        print(f"delivery run not found: {args.run_id}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    # 不碰远端，因此不要求 GITHUB_TOKEN。只有已有 PR（可能有一张审批卡）时
    # 才需要共享 MergeStore；非 Postgres 实现不能用（契约 R4）。
    merge_store = None
    if run.push is not None and args.reason.strip():
        try:
            candidate = build_merge_store()
        except Exception:  # noqa: BLE001 - 拿不到共享存储时由 abandon_run 统一拒绝
            candidate = None
        if isinstance(candidate, PostgresMergeStore):
            merge_store = candidate

    async def execute():
        try:
            return await abandon_run(
                args.run_id,
                store=store,
                merge_store=merge_store,
                settings=settings,
                reason=args.reason,
                operator=getattr(args, "operator", ""),
            )
        finally:
            if merge_store is not None:
                close = getattr(merge_store, "close", None)
                if close is not None:
                    await close()

    outcome = asyncio.run(execute())
    if getattr(args, "json", False):
        print(json.dumps(outcome.to_dict(), ensure_ascii=False, indent=2))
    elif outcome.run is not None and outcome.exit_code in {0, 1}:
        run = outcome.run
        print(f"run_id    : {run.run_id}")
        print(f"state     : {run.state.value}")
        print(
            "failure   : "
            f"{run.failure.to_dict() if run.failure is not None else '-'}"
        )
        if run.push is not None:
            print(f"pr        : {run.push.pull_request.url}")
        print(f"merge_record: {outcome.merge_record}")
        if outcome.already:
            print("already abandoned")
    if outcome.reason:
        print(outcome.reason, file=sys.stderr)
    return outcome.exit_code


def cmd_delivery_reconcile(args: argparse.Namespace) -> int:
    """只读对账预览：列出将补的记录/卡片，**不写 store、不发卡、不写 Redis**。

    ``--dry-run`` 是显式声明；本命令无论是否给出都按只读执行——CLI 是观察窗口，
    不是第二个对账执行者（worker 才是）。
    """
    from app.config import settings
    from apps.code_review_pipeline.merge_store import build_merge_store
    from apps.code_review_pipeline.notifications.merge_notifier import MergeNotifier
    from apps.code_review_pipeline.reconcile import build_delivery_state, reconcile_once
    from apps.code_review_pipeline.routing.github_provider import build_github_client

    repos = tuple(settings.governance_repos)
    if not repos:
        print(
            "对账未启用：GOVERNANCE_REPOS 为空。"
            "设置逗号分隔的 owner/name 后重试。",
            file=sys.stderr,
        )
        return 2
    if not settings.github_token:
        print("GITHUB_TOKEN 未配置", file=sys.stderr)
        return 2

    github = build_github_client()
    store = build_merge_store()
    notifier = MergeNotifier(
        default_target=settings.code_review_merge_channel or None
    )

    async def execute():
        try:
            return await reconcile_once(
                github,
                store,
                notifier,
                repos,
                dry_run=True,
                state=build_delivery_state(),
            )
        finally:
            close = getattr(github, "aclose", None)
            if close is not None:
                await close()
            close_store = getattr(store, "close", None)
            if close_store is not None:
                await close_store()

    try:
        result = asyncio.run(execute())
    except Exception as exc:  # noqa: BLE001 - CLI 要把对账失败说成人话，不抛栈
        print(f"对账失败：{exc}", file=sys.stderr)
        return 1

    if getattr(args, "json", False):
        payload = result.to_dict()
        payload["dry_run"] = True
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print("对账（只读）：" + ", ".join(result.repos))
    print(f"将补记录: {result.backfilled}")
    print(f"将终结: {result.terminated}")
    print(f"将作废: {result.superseded}")
    for action in result.actions:
        detail = f" — {action.detail}" if action.detail else ""
        print(
            f"- {action.kind} {action.repo}#{action.pr_number}@"
            f"{action.head_sha[:12]} -> {action.state}{detail}"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli", description="moa-gateway 操作入口"
    )
    sub = parser.add_subparsers(dest="group", required=True)
    demo = sub.add_parser("demo", help="golden path 演示命令")
    demo_sub = demo.add_subparsers(dest="command", required=True)

    collab = sub.add_parser(
        "collab", help="跑一次多 Agent 协作链路（ADR-022 / R6）"
    )
    collab.add_argument("task", nargs="?", default="写一个 Python 函数，然后审查这段代码，并且总结一下要点")
    collab.add_argument("--live", action="store_true", help="用已配置的 LLM 做规划与评审（会花钱）")
    collab.set_defaults(func=cmd_collab)

    def gateway_args(p: argparse.ArgumentParser) -> None:
        from app.config import settings

        p.add_argument("--host", default="127.0.0.1")
        p.add_argument("--port", type=int, default=settings.gateway_port)

    review = demo_sub.add_parser(
        "review", help="按真实 HMAC 签名投递一次 PR 审查 webhook（走真实 HTTP）"
    )
    review.add_argument("pr_number", type=int)
    review.add_argument("--repo", default=os.getenv("DEMO_REPO", "shing26/moa-gateway"))
    review.add_argument(
        "--sha",
        default=None,
        help="head sha；默认按 (repo, pr) 稳定推导，于是同一条命令连跑两次能验幂等",
    )
    review.add_argument(
        "--event",
        default="opened",
        choices=["opened", "synchronize", "reopened", "closed", "labeled"],
        help="GitHub 事件类型；非审查事件会返回 200 ignored 且不入队",
    )
    gateway_args(review)
    review.set_defaults(func=cmd_demo_review)

    status = demo_sub.add_parser("status", help="查任务行状态与写回 id")
    status.add_argument("task_key", help="owner/repo#<pr>@<sha>")
    status.set_defaults(func=cmd_demo_status)

    approve = demo_sub.add_parser("approve", help="人工批准（默认 dry-run）并幂等写回")
    approve.add_argument("task_key", help="owner/repo#<pr>@<sha>")
    approve.add_argument("--operator", default="cli-demo")
    approve.add_argument("--real", action="store_true", help="真发评论（默认受 dry-run 开关约束）")
    approve.add_argument("--reject", default="", metavar="REASON", help="拒绝而不是批准")
    approve.set_defaults(func=cmd_demo_approve)

    delivery = sub.add_parser("delivery", help="受治理的仓库交付")
    delivery_sub = delivery.add_subparsers(dest="command", required=True)
    delivery_run = delivery_sub.add_parser("run", help="实现、验证、审批、推送并登记 PR")
    delivery_run.add_argument("--repo", required=True)
    delivery_run.add_argument("--base-sha", required=True)
    delivery_run.add_argument("--base-branch", default=None)
    delivery_run.add_argument("--branch", required=True)
    delivery_run.add_argument("--title", required=True)
    delivery_run.add_argument("--body", default="")
    delivery_run.add_argument("--goal", required=True)
    delivery_run.add_argument(
        "--origin",
        choices=["manual", "issue", "ci_failure"],
        default="manual",
    )
    delivery_run.add_argument("--source-ref", default="")
    delivery_run.add_argument("--trace-id", default=None)
    delivery_run.set_defaults(func=cmd_delivery_run)

    delivery_view = delivery_sub.add_parser(
        "view",
        help="读取 DeliveryRun 快照并叠加最新 MergeRecord",
    )
    delivery_view.add_argument("--run-id", required=True)
    delivery_view.set_defaults(func=cmd_delivery_view)

    delivery_stats = delivery_sub.add_parser(
        "stats",
        help="只读聚合交付记录：成功率、token、时长、失败码、续跑",
    )
    delivery_stats.add_argument("--json", action="store_true")
    delivery_stats.add_argument("--since", default=None, metavar="YYYY-MM-DD")
    delivery_stats.set_defaults(func=cmd_delivery_stats)

    delivery_resume = delivery_sub.add_parser(
        "resume",
        help="重入搁浅记录的推送门禁或对齐合并状态（不重跑实现者）",
    )
    delivery_resume.add_argument("--run-id", required=True)
    delivery_resume.set_defaults(func=cmd_delivery_resume)

    delivery_abandon = delivery_sub.add_parser(
        "abandon",
        help="人工终结交付记录（终态；不删证据、不碰远端）",
    )
    delivery_abandon.add_argument("--run-id", required=True)
    delivery_abandon.add_argument("--reason", required=True)
    delivery_abandon.add_argument("--operator", default="")
    delivery_abandon.add_argument("--json", action="store_true")
    delivery_abandon.set_defaults(func=cmd_delivery_abandon)

    delivery_preflight = delivery_sub.add_parser(
        "preflight",
        help="开工前自检：身份、仓库写权限、base 分支、合并通道、workflow 写权限",
    )
    delivery_preflight.add_argument("--repo", required=True)
    # 默认交给 _apply_delivery_defaults / 仓库档案决定；显式给出时优先。
    delivery_preflight.add_argument("--base-branch", default=None)
    delivery_preflight.add_argument(
        "--probe-workflows",
        action="store_true",
        help="建一个不被任何 ref 引用的 tree 来验证 Workflows 写权限",
    )
    delivery_preflight.add_argument("--json", action="store_true")
    delivery_preflight.set_defaults(func=cmd_delivery_preflight)

    delivery_ci_triage = delivery_sub.add_parser(
        "ci-triage",
        help="只读收集失败 CI 证据并生成本地诊断报告",
    )
    delivery_ci_triage.add_argument("--repo", required=True)
    delivery_ci_triage.add_argument("--sha", required=True)
    delivery_ci_triage.set_defaults(func=cmd_delivery_ci_triage)

    delivery_digest = delivery_sub.add_parser(
        "digest",
        help="打印每日治理摘要卡；--send 才按幂等规则发送",
    )
    delivery_digest.add_argument("--send", action="store_true")
    delivery_digest.add_argument("--json", action="store_true")
    delivery_digest.set_defaults(func=cmd_delivery_digest)

    delivery_reconcile = delivery_sub.add_parser(
        "reconcile",
        help="只读对账预览：列出将补的 open PR 记录/卡片（不写库、不发卡）",
    )
    delivery_reconcile.add_argument(
        "--dry-run",
        action="store_true",
        help="显式声明只读（本命令始终只读）",
    )
    delivery_reconcile.add_argument("--json", action="store_true")
    delivery_reconcile.set_defaults(func=cmd_delivery_reconcile)

    return parser


def cmd_collab(args: argparse.Namespace) -> int:
    """跑一次协作并打印摘要。完整执行轨迹看 ``scripts/run_collaboration.py``。

    两个入口分工：CLI 给"顺手看一眼"的人，脚本给想读 ``node_path`` 与每轮裁决的
    人。默认都是 mock（零网络零 token），``--live`` 才动真模型。
    """
    # Windows 控制台默认不是 UTF-8，中文产出会变乱码；只在本次命令里收口。
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    from app.orchestration.collaboration import (
        CollabOrchestrator,
        MockCollaborationLLM,
        ScriptedExpert,
    )

    async def run():
        if args.live:
            orchestrator = CollabOrchestrator.from_deps()
        else:
            from langgraph.checkpoint.memory import InMemorySaver

            orchestrator = CollabOrchestrator(
                collaboration_llm=MockCollaborationLLM(),
                experts={
                    key: ScriptedExpert()
                    for key in ("coder", "general", "review")
                },
                checkpointer=InMemorySaver(),
            )
        try:
            return await orchestrator.run(task=args.task, session_id="collab-cli")
        finally:
            await orchestrator.aclose()

    result = asyncio.run(run())
    print(f"trace_id : {result.trace_id}")
    print(f"status   : {result.status}  need_human_review={result.need_human_review}")
    print(f"rounds   : {result.rounds}  guard_action={result.guard_action or '-'}")
    print(f"plan     : {[(i.index, i.agent) for i in result.plan]}")
    for verdict in result.critique_history:
        print(f"critic   : {verdict.decision} targets={list(verdict.targets)} {list(verdict.reasons)}")
    print(f"node_path: {' -> '.join(result.node_path)}")
    print("text     :")
    print(result.final_text or "(empty)")
    if result.need_human_review:
        print("（未通过人工确认，请勿当作成功交付）")
    return 0


def _apply_delivery_defaults(args: argparse.Namespace) -> None:
    if getattr(args, "group", "") != "delivery":
        return
    from app.config import settings

    # 记住 base_branch 是否由**用户显式给出**（仓库档案优先于环境变量，
    # 但显式 `--base-branch` 优先于档案）。这里仍像以前一样把环境变量填进
    # args.base_branch，保持既有测试与调用方的可见行为不变。
    explicit = getattr(args, "base_branch", None) is not None
    args._base_branch_explicit = explicit
    if not explicit:
        args.base_branch = settings.change_agent_base_branch
    if getattr(args, "command", "") == "ci-triage":
        sha_prefix = args.sha
        trace_repo = re.sub(r"[^A-Za-z0-9]+", "-", args.repo).strip("-").lower()
        if getattr(args, "branch", None) is None:
            args.branch = f"moa/ci-fix-{sha_prefix}"
        if getattr(args, "trace_id", None) is None:
            args.trace_id = f"ci-{trace_repo}-{sha_prefix}"
        return
    if getattr(args, "command", "") != "run":
        return
    if getattr(args, "trace_id", None) is None:
        args.trace_id = f"delivery-{time.time_ns()}"
    if not getattr(args, "body", ""):
        args.body = args.goal


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _apply_delivery_defaults(args)
    # Windows 下 psycopg 拒绝 ProactorEventLoop（与 app/__main__.py 同一处理）。
    if os.name == "nt":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
