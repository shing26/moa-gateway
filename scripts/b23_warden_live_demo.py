"""B23-LIVE：Warden 本地实时演示页（脚本化 mock LLM + 真实工具循环 + loopback 轮询）。

一条命令、零网络、零 token：

    python scripts/b23_warden_live_demo.py --no-open --port 0

在临时目录复用 B22 的 ``ScriptedLLM`` / 临时仓库 / 常量与 ``ProductionImplementer``
真实工具循环；脚本内包装 ``ScriptedLLM.chat_with_tools`` 逐 step 发出事件（演示观测
时间 + tool/arguments/observation/outcome/elapsed_ms，展示前一律过 ``app.redact``），
run 结束后以 ``attempt.steps`` 校正完整 observation 并标明来源。

内嵌仅依赖标准库的 ``ThreadingHTTPServer``，**只绑定 127.0.0.1**；页面零外部资源，
前端用 ``setTimeout`` 递归轮询自身的 ``api/events``。「重播」只触发本脚本自己的
重跑，不碰任何产品路由/审批接口，不写 decision、不建 PR、不推送。
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import html
import json
import re
import secrets
import sys
import tempfile
import threading
import time
import webbrowser
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.request import ProxyHandler, build_opener

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.redact import redact, redact_value  # noqa: E402
from apps.code_review_pipeline.delivery.adapters.production_agent import (  # noqa: E402
    ProductionImplementer,
)
from scripts import b22_warden_task_demo as b22  # noqa: E402

DISCLAIMER = b22.DISCLAIMER
NO_REMOTE_NOTE = b22.NO_REMOTE_NOTE
STAGES = b22.STAGES
DEFAULT_GOAL = "fix add() in calc.py"

#: 界面与事件流必须明确标注：步间延迟只是演示节奏，不是工具真实耗时。
DEMO_NOTE = "演示节奏，非真实耗时"
#: 到达事件/页面的时间是演示观测时间，不得冒充 Run Record 时间戳。
TIME_LABEL = "演示观测时间（非 Run Record 时间戳）"
#: 默认步间演示节奏延迟（0.5–0.8s 区间内）；--no-pace 关闭。
PACE_SECONDS = 0.65

LIVE_SOURCE = "live_observer（chat_with_tools 包装层实时捕获；run 结束后由 attempt.steps 校正）"
RECONCILED_SOURCE = "attempt.steps（run 结束后校正的完整 observation，与 Run Record 同源）"
VERIFY_SOURCE = "attempt.steps（真实 run_tests observation）"

_CYCLE_SUFFIX = re.compile(r"\n\[cycle \d+/\d+[^\]]*\]\s*$")
_EXPECTED_TOOLS = ("read_file", "replace_in_file", "run_tests")
_LOOPBACK_HOST = "127.0.0.1"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _strip_cycle_suffix(text: str) -> str:
    """去掉工具循环追加在模型可见文本末尾的 ``[cycle …]`` 记账行（非工具输出）。"""
    return _CYCLE_SUFFIX.sub("", text)


def _infer_outcome(observation: str) -> str:
    if observation.startswith('{"error": "参数被拒：'):
        return "rejected"
    if observation.startswith('{"error":'):
        return "failed"
    return "ok"


def _stage_of_tool(tool: str) -> str:
    if tool == "read_file":
        return STAGES[0]
    if tool in {"write_file", "replace_in_file"}:
        return STAGES[1]
    if tool == "run_tests":
        return STAGES[2]
    return "其他工具"


def static_gates() -> list[dict[str, str]]:
    """复用 B22 的只读审批门（名称/状态/来源），经脱敏后展示。"""
    return redact_value(b22._gates())


def redact_event(event: dict[str, Any]) -> dict[str, Any]:
    """任何事件在进入事件流/页面之前统一递归脱敏。"""
    return redact_value(dict(event))


class LiveEventSink:
    """线程安全的事件流容器：写入前脱敏、run 结束后按 attempt.steps 校正。"""

    def __init__(self, on_emit: Callable[[dict[str, Any]], None] | None = None) -> None:
        self._lock = threading.Lock()
        self._events: list[dict[str, Any]] = []
        self._status = "idle"
        self._summary: dict[str, Any] = {}
        self._seq = 0
        self._on_emit = on_emit

    def reset_for_run(self) -> None:
        with self._lock:
            self._events = []
            self._summary = {}
            self._seq = 0
            self._status = "running"

    def set_status(self, status: str, summary: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._status = status
            if summary is not None:
                self._summary = redact_value(copy.deepcopy(summary))

    def emit(self, event: dict[str, Any]) -> dict[str, Any]:
        safe = redact_event(event)
        with self._lock:
            self._seq += 1
            stored = {"seq": self._seq, **safe}
            stored.setdefault("observed_at", _now_iso())
            stored.setdefault("time_label", TIME_LABEL)
            self._events.append(stored)
            out = copy.deepcopy(stored)
        if self._on_emit is not None:
            self._on_emit(out)
        return out

    def reconcile(self, attempt_steps: Sequence[Any]) -> int:
        """run 结束后用 attempt.steps 校正完整 observation/耗时/结果并标明来源。"""
        call_steps = [
            step for step in attempt_steps if getattr(step, "action", "") == "call_tool"
        ]
        reconciled_at = _now_iso()
        count = 0
        with self._lock:
            step_events = [event for event in self._events if event.get("type") == "step"]
            for step in call_steps:
                match = next(
                    (
                        event
                        for event in step_events
                        if event.get("index") == step.index and event.get("tool") == step.tool
                    ),
                    None,
                )
                if match is None:
                    continue
                match["arguments"] = redact_value(dict(step.arguments))
                match["observation"] = redact(str(step.observation))
                match["outcome"] = step.outcome
                match["elapsed_ms"] = step.elapsed_ms
                match["source"] = RECONCILED_SOURCE
                match["reconciled"] = True
                match["reconciled_at"] = reconciled_at
                count += 1
            return count

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": self._status,
                "events": copy.deepcopy(self._events),
                "summary": copy.deepcopy(self._summary),
                "stages": list(STAGES),
                "disclaimer": DISCLAIMER,
                "note": NO_REMOTE_NOTE,
                "pace_note": DEMO_NOTE,
                "time_label": TIME_LABEL,
            }


class ObservingScriptedLLM:
    """包装 ``ScriptedLLM.chat_with_tools``：逐轮捕获 tool/arguments/observation/outcome。

    每轮调用返回 tool_calls 时记录开始观测时间；下一轮调用收到的 ``role=tool`` 消息
    里带回该次工具结果，据此 emit 一条 step 事件。``elapsed_ms`` 为两次调用之间的
    观测耗时（不含演示节奏 sleep）；run 结束后由 ``attempt.steps`` 精确校正。
    """

    def __init__(
        self,
        inner: Any,
        sink: LiveEventSink,
        *,
        pace_seconds: float = PACE_SECONDS,
    ) -> None:
        self._inner = inner
        self._sink = sink
        self._pace_seconds = max(0.0, float(pace_seconds))
        self._pending: dict[str, dict[str, Any]] = {}
        self._live_index = 0

    @property
    def last_metrics(self) -> dict[str, Any]:
        return self._inner.last_metrics

    @property
    def tools_seen(self) -> list[str]:
        return self._inner.tools_seen

    @property
    def turn(self) -> int:
        return self._inner.turn

    def _emit_step(self, pending: dict[str, Any], observation: str) -> None:
        self._live_index += 1
        text = redact(_strip_cycle_suffix(observation))
        self._sink.emit(
            {
                "type": "step",
                "index": self._live_index,
                "stage": _stage_of_tool(pending["tool"]),
                "tool": pending["tool"],
                "arguments": redact_value(dict(pending["arguments"])),
                "observation": text,
                "outcome": _infer_outcome(text),
                "elapsed_ms": round(
                    (time.monotonic() - pending["started_mono"]) * 1000.0, 1
                ),
                "observed_at": _now_iso(),
                "started_observed_at": pending["observed_at"],
                "source": LIVE_SOURCE,
                "reconciled": False,
            }
        )

    def _drain(self, messages: Sequence[dict[str, Any]]) -> None:
        if not self._pending:
            return
        for message in messages:
            if not isinstance(message, dict) or message.get("role") != "tool":
                continue
            call_id = str(message.get("tool_call_id") or "")
            pending = self._pending.pop(call_id, None)
            if pending is None:
                continue
            self._emit_step(pending, str(message.get("content") or ""))

    def flush_pending(self) -> None:
        for pending in list(self._pending.values()):
            self._emit_step(pending, "")
        self._pending.clear()

    async def chat_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        **kwargs: Any,
    ) -> Any:
        self._drain(messages)
        result = await self._inner.chat_with_tools(messages, tools, **kwargs)
        calls = list(getattr(result, "tool_calls", None) or [])
        if calls and self._pace_seconds > 0:
            # 先让当前事件在页面上停留一段演示节奏，再开始下一次工具调用。
            await asyncio.sleep(self._pace_seconds)
        if calls:
            started_mono = time.monotonic()
            observed_at = _now_iso()
            for call in calls:
                call_id = str(call.get("id") or "")
                function = call.get("function") or {}
                raw_args = str(function.get("arguments") or "{}")
                try:
                    parsed = json.loads(raw_args)
                except json.JSONDecodeError:
                    parsed = {"__raw__": raw_args}
                arguments = parsed if isinstance(parsed, dict) else {"__raw__": parsed}
                self._pending[call_id] = {
                    "tool": str(function.get("name") or ""),
                    "arguments": arguments,
                    "started_mono": started_mono,
                    "observed_at": observed_at,
                }
        return result


def run_demo(
    goal: str,
    sink: LiveEventSink,
    *,
    pace_seconds: float = PACE_SECONDS,
) -> dict[str, Any]:
    """运行一轮真实工具循环并把事件写入 sink；返回可 JSON 序列化的摘要。"""
    sink.emit(
        {
            "type": "run_started",
            "stage": "开始",
            "goal": redact(goal),
            "message": "开始：临时仓库内由 ScriptedLLM 驱动真实工具循环（读文件 → 改文件 → 跑验证）",
            "disclaimer": DISCLAIMER,
            "note": NO_REMOTE_NOTE,
            "pace_note": DEMO_NOTE,
            "pace_seconds": pace_seconds,
        }
    )
    with tempfile.TemporaryDirectory(prefix="b23-warden-live-") as raw:
        repo = b22.build_repo(Path(raw))
        inner = b22.ScriptedLLM()
        observer = ObservingScriptedLLM(inner, sink, pace_seconds=pace_seconds)
        implementer = ProductionImplementer(
            llm=observer,
            verify_command=(sys.executable, "-m", "pytest", "-q"),
        )
        attempt = asyncio.run(
            implementer.run(
                workspace=repo,
                goal=goal,
                feedback="",
                max_steps=8,
                max_tokens=100_000,
            )
        )
    observer.flush_pending()
    reconciled = sink.reconcile(attempt.steps)

    call_steps = [step for step in attempt.steps if step.action == "call_tool"]
    run_tests_steps = [step for step in call_steps if step.tool == "run_tests"]
    verification_passed = any(
        "退出码 0" in str(step.observation) for step in run_tests_steps
    )
    conclusion = (
        "验证结论：通过（来自真实 run_tests step 的退出码 0）"
        if verification_passed
        else "验证结论：未通过（见 run_tests observation）"
    )
    sink.emit(
        {
            "type": "verification",
            "stage": STAGES[2],
            "passed": verification_passed,
            "conclusion": conclusion,
            "source": VERIFY_SOURCE,
        }
    )
    if pace_seconds > 0:
        time.sleep(pace_seconds)
    gates = static_gates()
    sink.emit(
        {
            "type": "awaiting_approval",
            "stage": STAGES[3],
            "landed_at": "等待人工审批，未执行推送",
            "gates": gates,
            "message": "停在等待人工审批：只读展示现有审批门名称/状态/来源，不写 decision、不推送、不建 PR",
        }
    )

    actual_tools = {step.tool for step in call_steps}
    missing = sorted(set(_EXPECTED_TOOLS) - actual_tools)
    ok = attempt.status == "completed" and not missing and verification_passed
    summary: dict[str, Any] = {
        "status": attempt.status,
        "ok": ok,
        "verification_passed": verification_passed,
        "conclusion": conclusion,
        "tools_seen": list(getattr(inner, "tools_seen", []) or []),
        "tools_called": [step.tool for step in call_steps],
        "missing_tools": missing,
        "reconciled_steps": reconciled,
        "landed_at": "等待人工审批，未执行推送",
        "gates": gates,
        "steps": [
            {
                "index": step.index,
                "action": step.action,
                "tool": step.tool,
                "arguments": redact_value(dict(step.arguments)),
                "observation": redact(str(step.observation)),
                "outcome": step.outcome,
                "elapsed_ms": step.elapsed_ms,
            }
            for step in attempt.steps
        ],
    }
    sink.emit(
        {
            "type": "run_finished",
            "status": attempt.status,
            "ok": ok,
            "steps": len(call_steps),
            "reconciled": True,
            "reconciled_steps": reconciled,
            "disclaimer": DISCLAIMER,
            "note": NO_REMOTE_NOTE,
        }
    )
    return summary


class DemoController:
    """管理一轮演示运行与事件快照；重播只触发本脚本自身的 run_demo。"""

    def __init__(
        self,
        *,
        goal: str = DEFAULT_GOAL,
        pace_seconds: float = PACE_SECONDS,
        on_emit: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.goal = goal
        self.pace_seconds = pace_seconds
        self.sink = LiveEventSink(on_emit=on_emit)
        self._run_lock = threading.Lock()

    def snapshot(self) -> dict[str, Any]:
        return self.sink.snapshot()

    def _run_and_record(self) -> dict[str, Any] | None:
        try:
            summary = run_demo(self.goal, self.sink, pace_seconds=self.pace_seconds)
        except Exception as exc:  # noqa: BLE001 - 演示失败要落进事件流/状态，页面才能看见
            self.sink.emit(
                {
                    "type": "error",
                    "message": redact(f"{type(exc).__name__}: {exc}"),
                }
            )
            self.sink.set_status("error")
            return None
        self.sink.set_status("completed" if summary.get("ok") else "failed", summary)
        return summary

    def run_blocking(self) -> dict[str, Any] | None:
        if not self._run_lock.acquire(blocking=False):
            return None
        try:
            self.sink.reset_for_run()
            return self._run_and_record()
        finally:
            self._run_lock.release()

    def start_async(self) -> bool:
        if not self._run_lock.acquire(blocking=False):
            return False
        self.sink.reset_for_run()

        def worker() -> None:
            try:
                self._run_and_record()
            finally:
                self._run_lock.release()

        threading.Thread(
            target=worker, daemon=True, name="b23-live-demo-run"
        ).start()
        return True


def render_page(goal: str) -> str:
    """页面全部内联（CSS/JS/文案），零外部资源、零审批/合并写按钮。"""
    safe_goal = html.escape(redact(goal))
    gate_items = "\n".join(
        "      <li><strong>{name}</strong> · 状态：{status} · 来源：{source}</li>".format(
            name=html.escape(str(gate["name"])),
            status=html.escape(str(gate["status"])),
            source=html.escape(str(gate["source"])),
        )
        for gate in static_gates()
    )
    stage_cards = "\n".join(
        f'      <article class="stage pending" id="{card_id}" data-stage="{html.escape(stage)}">'
        f'<h2>{index}/4 {html.escape(stage)}</h2>'
        f'<p class="stage-status">待执行</p></article>'
        for index, (stage, card_id) in enumerate(
            zip(
                STAGES,
                ("stage-read", "stage-edit", "stage-verify", "stage-hitl"),
                strict=True,
            ),
            start=1,
        )
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Warden 本地实时演示（B23-LIVE）</title>
<style>
:root {{ color-scheme: dark; --bg: #0f141b; --panel: #171e28; --line: #2a3442; --text: #e7edf5; --muted: #9aa8ba; --ok: #38c97a; --wait: #f0b429; --run: #4da3ff; --fail: #f26d6d; }}
* {{ box-sizing: border-box; }}
body {{ margin: 0; padding: 24px; background: var(--bg); color: var(--text); font-family: "Segoe UI", "Microsoft YaHei", system-ui, sans-serif; line-height: 1.55; }}
main {{ max-width: 1080px; margin: 0 auto; }}
h1 {{ margin: 0 0 8px; font-size: 24px; }}
h2 {{ margin: 0 0 10px; font-size: 16px; }}
section {{ margin-top: 18px; background: var(--panel); border: 1px solid var(--line); border-radius: 10px; padding: 16px; }}
.disclaimer {{ margin: 4px 0; padding: 8px 10px; border-radius: 6px; background: #222c3a; color: #ffd479; font-weight: 600; }}
.note {{ color: var(--muted); font-size: 13px; margin: 6px 0; }}
.goal {{ margin: 8px 0 0; font-family: Consolas, "Courier New", monospace; font-size: 13px; }}
.stages {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 12px; }}
.stage {{ background: #121923; border: 1px solid var(--line); border-radius: 10px; padding: 14px; transition: border-color .2s, background .2s; }}
.stage h2 {{ font-size: 15px; margin: 0 0 6px; }}
.stage-status {{ margin: 0; color: var(--muted); font-size: 13px; }}
.stage.active {{ border-color: var(--run); }}
.stage.done {{ border-color: var(--ok); background: #12231b; }}
.stage.done .stage-status {{ color: var(--ok); }}
.stage.failed {{ border-color: var(--fail); }}
.stage.failed .stage-status {{ color: var(--fail); }}
.stage.waiting {{ border-color: var(--wait); background: #241f12; }}
.stage.waiting .stage-status {{ color: var(--wait); }}
.verification {{ margin: 0; font-weight: 600; }}
.verification.pass {{ color: var(--ok); }}
.verification.fail {{ color: var(--fail); }}
.timeline {{ list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 10px; }}
.timeline li {{ border: 1px solid var(--line); border-radius: 8px; padding: 12px; background: #121923; }}
.timeline li.empty {{ color: var(--muted); }}
.timeline .head {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; font-weight: 600; margin-bottom: 6px; }}
.badge {{ display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 12px; border: 1px solid var(--line); color: var(--muted); }}
.badge.ok {{ color: var(--ok); border-color: var(--ok); }}
.badge.wait {{ color: var(--wait); border-color: var(--wait); }}
.kv {{ display: grid; grid-template-columns: 150px 1fr; gap: 8px; font-size: 13px; margin-top: 4px; }}
.kv .k {{ color: var(--muted); }}
.kv .v {{ white-space: pre-wrap; word-break: break-word; font-family: Consolas, "Courier New", monospace; }}
pre {{ margin: 4px 0 0; padding: 8px; background: #0b1016; border-radius: 6px; overflow: auto; max-height: 260px; font-size: 12px; white-space: pre-wrap; word-break: break-word; }}
.gates {{ margin: 0; padding-left: 18px; }}
.gates li {{ margin: 4px 0; }}
footer {{ margin-top: 18px; display: flex; flex-wrap: wrap; gap: 12px; align-items: center; }}
button {{ background: #2a6df4; color: #fff; border: 0; border-radius: 8px; padding: 10px 16px; font-size: 14px; cursor: pointer; }}
button:disabled {{ opacity: .55; cursor: default; }}
</style>
</head>
<body>
<main>
  <header>
    <h1>Warden 本地实时演示页（B23-LIVE）</h1>
    <p class="disclaimer">{html.escape(DISCLAIMER)}</p>
    <p class="disclaimer">{html.escape(NO_REMOTE_NOTE)}</p>
    <p class="note">{html.escape(DEMO_NOTE)}：默认步间约 0.5–0.8s 仅为演示节奏延迟，每个工具的真实 elapsed_ms 见时间线；事件到达时间为演示观测时间，非 Run Record 时间戳。</p>
    <p class="goal">任务目标（--goal）：{safe_goal}</p>
  </header>

  <section aria-label="四阶段进度">
    <h2>四阶段进度</h2>
    <div class="stages">
{stage_cards}
    </div>
  </section>

  <section>
    <h2>真实验证结论</h2>
    <p id="verification" class="verification">验证结论：等待真实验证步骤（run_tests）…</p>
  </section>

  <section>
    <h2>工具调用时间线 <span class="note">（演示观测时间，非 Run Record 时间戳）</span></h2>
    <ol id="timeline" class="timeline"><li class="empty">等待事件流…</li></ol>
  </section>

  <section>
    <h2>静态 HITL 门状态（只读展示）</h2>
    <p class="note">只读展示现有审批门名称/状态/来源：无任何审批/合并写按钮，不写 decision，不推送、不建 PR、不调用真实审批/合并接口。</p>
    <ul id="gates" class="gates">
{gate_items}
    </ul>
  </section>

  <footer>
    <button id="replay-btn" type="button">重播（仅重跑本演示脚本）</button>
    <span id="connection" class="note">等待事件流…</span>
  </footer>
</main>
<script>
(function () {{
  var STAGE_IDS = {{"读文件": "stage-read", "改文件": "stage-edit", "跑验证": "stage-verify", "等待人工审批": "stage-hitl"}};
  function byId(id) {{ return document.getElementById(id); }}
  function setStage(name, status, cls) {{
    var card = byId(STAGE_IDS[name]);
    if (!card) {{ return; }}
    var p = card.querySelector(".stage-status");
    if (p) {{ p.textContent = status; }}
    card.className = "stage " + cls;
  }}
  function kv(label, value) {{
    var row = document.createElement("div");
    row.className = "kv";
    var k = document.createElement("span");
    k.className = "k";
    k.textContent = label + "：";
    var v = document.createElement("span");
    v.className = "v";
    v.textContent = value;
    row.appendChild(k);
    row.appendChild(v);
    return row;
  }}
  function renderEvent(ev) {{
    var li = document.createElement("li");
    var head = document.createElement("div");
    head.className = "head";
    var title = document.createElement("span");
    title.textContent = "seq " + ev.seq + " · " + ev.type + (ev.stage ? " · " + ev.stage : "");
    head.appendChild(title);
    if (ev.outcome) {{
      var outcome = document.createElement("span");
      outcome.className = "badge " + (ev.outcome === "ok" ? "ok" : "wait");
      outcome.textContent = "outcome=" + ev.outcome;
      head.appendChild(outcome);
    }}
    if (ev.reconciled) {{
      var badge = document.createElement("span");
      badge.className = "badge ok";
      badge.textContent = "已由 attempt.steps 校正";
      head.appendChild(badge);
    }}
    if (ev.tool) {{
      var tool = document.createElement("span");
      tool.className = "badge";
      tool.textContent = "tool=" + ev.tool;
      head.appendChild(tool);
    }}
    li.appendChild(head);
    if (ev.tool) {{ li.appendChild(kv("arguments", JSON.stringify(ev.arguments || {{}}))); }}
    if (ev.tool) {{ li.appendChild(kv("observation", ev.observation || "")); }}
    if (ev.tool) {{ li.appendChild(kv("elapsed_ms", String(ev.elapsed_ms))); }}
    if (ev.tool) {{ li.appendChild(kv("来源", ev.source || "")); }}
    if (ev.conclusion) {{ li.appendChild(kv("验证结论", ev.conclusion)); }}
    if (ev.message) {{ li.appendChild(kv("说明", ev.message)); }}
    if (ev.gates) {{
      ev.gates.forEach(function (gate) {{
        li.appendChild(kv(gate.name, gate.status + " · 来源：" + gate.source));
      }});
    }}
    if (ev.observed_at) {{ li.appendChild(kv("演示观测时间", ev.observed_at + "（非 Run Record 时间戳）")); }}
    return li;
  }}
  function render(snapshot) {{
    var events = snapshot.events || [];
    var timeline = byId("timeline");
    while (timeline.firstChild) {{ timeline.removeChild(timeline.firstChild); }}
    ["读文件", "改文件", "跑验证", "等待人工审批"].forEach(function (name) {{
      setStage(name, "待执行", "pending");
    }});
    var verdict = byId("verification");
    verdict.textContent = "验证结论：等待真实验证步骤（run_tests）…";
    verdict.className = "verification";
    if (!events.length) {{
      var empty = document.createElement("li");
      empty.className = "empty";
      empty.textContent = snapshot.status === "running" ? "演示运行中，等待事件流…" : "等待事件流…";
      timeline.appendChild(empty);
    }}
    events.forEach(function (ev) {{
      if (ev.type === "step") {{
        setStage(ev.stage, "已完成（" + ev.tool + "）", "done");
      }}
      if (ev.type === "verification") {{
        verdict.textContent = ev.conclusion || "验证结论：未记录";
        verdict.className = "verification " + (ev.passed ? "pass" : "fail");
        setStage("跑验证", ev.passed ? "已完成（通过）" : "已完成（未通过）", ev.passed ? "done" : "failed");
      }}
      if (ev.type === "awaiting_approval") {{
        setStage("等待人工审批", "等待人工审批（只读展示）", "waiting");
      }}
      if (ev.type === "run_finished") {{
        setStage("等待人工审批", ev.ok ? "等待人工审批（只读展示）" : "演示未通过", ev.ok ? "waiting" : "failed");
      }}
      timeline.appendChild(renderEvent(ev));
    }});
  }}
  function poll() {{
    fetch("api/events", {{cache: "no-store"}})
      .then(function (r) {{
        if (!r.ok) {{ throw new Error("HTTP " + r.status); }}
        return r.json();
      }})
      .then(function (data) {{
        render(data);
        byId("connection").textContent = "轮询中 · 状态：" + data.status + " · " + "{html.escape(DEMO_NOTE)}";
      }})
      .catch(function () {{
        byId("connection").textContent = "连接中断，稍后自动重试";
      }})
      .then(function () {{
        setTimeout(poll, 400);
      }});
  }}
  byId("replay-btn").addEventListener("click", function () {{
    var btn = byId("replay-btn");
    btn.disabled = true;
    fetch("api/replay", {{method: "POST"}})
      .catch(function () {{ return null; }})
      .then(function () {{
        setTimeout(function () {{ btn.disabled = false; }}, 800);
      }});
  }});
  poll();
}})();
</script>
</body>
</html>
"""


def _make_handler(
    controller: DemoController,
    token: str,
) -> type[BaseHTTPRequestHandler]:
    page_path = f"/{token}/"
    events_path = f"/{token}/api/events"
    replay_path = f"/{token}/api/replay"
    page_html = render_page(controller.goal)

    class Handler(BaseHTTPRequestHandler):
        server_version = "B23LiveDemo/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            return None

        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send(status, "application/json; charset=utf-8", body)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == page_path:
                self._send(200, "text/html; charset=utf-8", page_html.encode("utf-8"))
                return
            if path == events_path:
                self._send_json(200, controller.snapshot())
                return
            if path == f"/{token}":
                self.send_response(302)
                self.send_header("Location", page_path)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path != replay_path:
                self._send_json(404, {"error": "not found"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > 0:
                self.rfile.read(min(length, 4096))
            if controller.start_async():
                self._send_json(202, {"started": True})
            else:
                self._send_json(409, {"started": False, "reason": "演示运行中"})

    return Handler


def create_server(
    controller: DemoController, token: str, port: int = 0
) -> ThreadingHTTPServer:
    """仅绑定 127.0.0.1 的本地 loopback HTTP 服务。"""
    server = ThreadingHTTPServer((_LOOPBACK_HOST, int(port)), _make_handler(controller, token))
    server.daemon_threads = True
    return server


def _event_printer(event: dict[str, Any]) -> None:
    parts = [f"[event seq={event.get('seq')}]", str(event.get("type", ""))]
    if event.get("stage"):
        parts.append(f"stage={event['stage']}")
    if event.get("tool"):
        parts.append(f"tool={event['tool']}")
    if event.get("outcome"):
        parts.append(f"outcome={event['outcome']}")
    if "elapsed_ms" in event:
        parts.append(f"elapsed_ms={event['elapsed_ms']}")
    if event.get("conclusion"):
        parts.append(str(event["conclusion"]))
    if event.get("message"):
        parts.append(str(event["message"]))
    print(" · ".join(parts), flush=True)


def run_live(args: argparse.Namespace) -> int:
    pace_seconds = 0.0 if args.no_pace else PACE_SECONDS
    token = secrets.token_urlsafe(12)
    controller = DemoController(
        goal=args.goal,
        pace_seconds=pace_seconds,
        on_emit=_event_printer,
    )
    server = create_server(controller, token, args.port)
    host = str(server.server_address[0])
    port = int(server.server_address[1])
    url = f"http://{host}:{port}/{token}/"
    threading.Thread(
        target=server.serve_forever, daemon=True, name="b23-live-server"
    ).start()
    controller.start_async()
    print(f"=== B23-LIVE Warden 本地实时演示 · {DISCLAIMER} ===", flush=True)
    print(f"绑定地址：{url}（仅 {host} loopback；Ctrl+C 退出）", flush=True)
    print(f"{DEMO_NOTE}（步间约 {pace_seconds:.2f}s 仅演示节奏）；{NO_REMOTE_NOTE}", flush=True)
    if not args.no_open:
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n已停止本地演示服务。", flush=True)
    finally:
        server.shutdown()
        server.server_close()
    return 0


def run_selfcheck(args: argparse.Namespace) -> int:
    token = secrets.token_urlsafe(12)
    controller = DemoController(goal=args.goal, pace_seconds=0.0)
    server = create_server(controller, token, args.port)
    host = str(server.server_address[0])
    port = int(server.server_address[1])
    base = f"http://{host}:{port}/{token}/"
    opener = build_opener(ProxyHandler({}))
    thread = threading.Thread(
        target=server.serve_forever, daemon=True, name="b23-live-selfcheck"
    )
    thread.start()
    try:
        if not controller.start_async():
            raise RuntimeError("演示启动失败")
        snapshot: dict[str, Any] = {}
        deadline = time.monotonic() + 90.0
        while time.monotonic() < deadline:
            with opener.open(base + "api/events", timeout=10) as response:
                snapshot = json.loads(response.read().decode("utf-8"))
            if snapshot.get("status") in {"completed", "failed", "error"}:
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("等待演示完成超时")
        with opener.open(base, timeout=10) as response:
            page = response.read().decode("utf-8")
    finally:
        server.shutdown()
        server.server_close()

    events = snapshot.get("events", [])
    types = [event.get("type") for event in events]
    steps = [event for event in events if event.get("type") == "step"]
    expected_types = [
        "run_started",
        "step",
        "step",
        "step",
        "verification",
        "awaiting_approval",
        "run_finished",
    ]
    checks: list[tuple[str, bool]] = [
        ("loopback 仅绑定 127.0.0.1", host == _LOOPBACK_HOST),
        (
            "演示完成且验证通过",
            snapshot.get("status") == "completed"
            and bool(snapshot.get("summary", {}).get("ok")),
        ),
        ("事件顺序（开始→三步→验证→等待审批→结束）", types == expected_types),
        (
            "工具顺序 read_file→replace_in_file→run_tests",
            [event.get("tool") for event in steps]
            == ["read_file", "replace_in_file", "run_tests"],
        ),
        (
            "run 结束后以 attempt.steps 校正完整 observation",
            bool(steps)
            and all(
                event.get("reconciled") is True
                and event.get("source") == RECONCILED_SOURCE
                for event in steps
            ),
        ),
        (
            "每条事件含演示观测时间",
            bool(events)
            and all(
                event.get("observed_at") and event.get("time_label") == TIME_LABEL
                for event in events
            ),
        ),
        (
            "页面含四阶段与两条免责声明",
            DISCLAIMER in page
            and NO_REMOTE_NOTE in page
            and all(stage in page for stage in STAGES),
        ),
        ("页面标注演示节奏", DEMO_NOTE in page and "非 Run Record 时间戳" in page),
        (
            "页面零外部资源引用",
            "http://" not in page
            and "https://" not in page
            and "<link" not in page
            and "<img" not in page,
        ),
        (
            "页面仅一个重播按钮且无审批/合并写动作",
            page.count("<button") == 1
            and "重播" in page
            and "push-decision" not in page
            and "merge-decision" not in page,
        ),
    ]
    ok = all(passed for _, passed in checks)
    print(f"=== B23-LIVE 自检 · {DISCLAIMER} ===", flush=True)
    print(f"绑定地址：{base}（仅 {host} loopback）", flush=True)
    for name, passed in checks:
        print(f"- [{'通过' if passed else '失败'}] {name}", flush=True)
    print("--- 事件流 ---", flush=True)
    for event in events:
        print(json.dumps(event, ensure_ascii=False), flush=True)
    print("--- 页面 HTML 片段 ---", flush=True)
    body_start = page.find("<body>")
    script_start = page.find("<script>")
    excerpt = page[body_start:script_start] if body_start >= 0 else page[:2000]
    print(excerpt.strip()[:3000], flush=True)
    print("--- 页面脚本关键行 ---", flush=True)
    for line in page.splitlines():
        if "setTimeout" in line or "api/events" in line or "api/replay" in line:
            print(line.strip(), flush=True)
    print(f"结果：{'通过' if ok else '未通过'}（{DISCLAIMER}；{NO_REMOTE_NOTE}）", flush=True)
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="B23-LIVE Warden 本地实时演示页（脚本化 mock LLM 驱动真实工具集，仅 127.0.0.1，零网络）"
    )
    parser.add_argument(
        "--goal", default=DEFAULT_GOAL, help="展示用的任务描述（不做真实模型决策）"
    )
    parser.add_argument(
        "--port", type=int, default=0, help="本地 loopback 端口（默认 0 = 随机端口）"
    )
    parser.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    parser.add_argument(
        "--no-pace", action="store_true", help="关闭步间演示节奏延迟（默认约 0.65s）"
    )
    parser.add_argument(
        "--selfcheck",
        action="store_true",
        help="启动 loopback 服务并跑完一轮演示，检查 AC1–AC3 关键项后输出并退出",
    )
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if args.selfcheck:
        return run_selfcheck(args)
    return run_live(args)


if __name__ == "__main__":
    raise SystemExit(main())
