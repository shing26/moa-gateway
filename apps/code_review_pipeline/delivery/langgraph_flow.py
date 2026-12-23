"""Warden delivery expressed as a 10-node LangGraph ``StateGraph``.

This module is a parity harness and HITL demo, not the production runtime.
``DeliveryFlow`` stays the authoritative implementation; this adapter reuses
the same models, ports, and ``assert_transition`` table and never writes the
run record or audit trail through a different vocabulary.

Node layout (exactly 10 nodes):

    prepare -> implement -> verify -> request_approval -> await_approval
        ^          ^          |             |                |
        |          +-- revise-+             |                +-- rejected
        |                                   +-- push -> waiting_ci
        +-- needs_human (failed / budget / approval errors)

``await_approval`` is intentionally separate from ``request_approval``: a
LangGraph node that calls ``interrupt()`` replays from its first line on
resume, so the state changes that describe the pending approval must live in
the preceding node.
"""

from __future__ import annotations

import operator
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Callable, TypedDict

from apps.code_review_pipeline.change.bundle import ChangeBundle
from apps.code_review_pipeline.change.pipeline import ChangeApproval
from apps.code_review_pipeline.change.refs import PullRequestRef
from apps.code_review_pipeline.delivery.flow import (
    _new_run_id,
    _revision_feedback,
    _utcnow,
)
from apps.code_review_pipeline.delivery.models import (
    SCHEMA_VERSION,
    AgentAttempt,
    AgentStep,
    DeliveryPolicy,
    DeliveryRequest,
    DeliveryRun,
    DeliveryRunState,
    DeliveryUsage,
    FailureCode,
    FailureInfo,
    PushOutcome,
    VerificationEvidence,
)
from apps.code_review_pipeline.delivery.ports import (
    BundleChanged,
    ChangePreparation,
    PushRecoveryRequired,
    PreparationStatus,
)
from apps.code_review_pipeline.delivery.state import assert_transition

NODE_NAMES: tuple[str, ...] = (
    "prepare",
    "implement",
    "verify",
    "revise",
    "request_approval",
    "await_approval",
    "push",
    "waiting_ci",
    "rejected",
    "needs_human",
)

_CHECKPOINT_TYPES: tuple[type[Any], ...] = (
    AgentAttempt,
    AgentStep,
    ChangeBundle,
    ChangePreparation,
    DeliveryRequest,
    DeliveryRun,
    DeliveryRunState,
    DeliveryUsage,
    FailureInfo,
    PreparationStatus,
    PushOutcome,
    PullRequestRef,
    VerificationEvidence,
)


def make_checkpoint_serde() -> Any:
    """JsonPlus serializer with the delivery value types explicitly allowed."""
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    return JsonPlusSerializer(allowed_msgpack_modules=list(_CHECKPOINT_TYPES))


class DeliveryGraphState(TypedDict, total=False):
    request: DeliveryRequest
    run: DeliveryRun
    feedback: str
    revisions: int
    preparation_message: str
    approval_point: dict[str, Any]
    approval_decision: dict[str, Any]
    terminal_state: str
    terminal_failure: FailureInfo | None
    terminal_style: str
    completed: bool
    node_path: Annotated[list[str], operator.add]


@dataclass(frozen=True)
class DeliveryGraphResult:
    run: DeliveryRun
    interrupted: bool
    approval_point: dict[str, Any] | None
    node_path: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run": self.run.to_dict(),
            "interrupted": self.interrupted,
            "approval_point": self.approval_point,
            "node_path": list(self.node_path),
        }


class WardenLangGraphFlow:
    """Ten-node StateGraph mirroring ``DeliveryFlow``'s local path."""

    def __init__(
        self,
        *,
        workspace: Path,
        policy: DeliveryPolicy,
        implementer: Any,
        preparer: Any,
        publisher: Any,
        recorder: Any,
        audit: Any,
        clock: Callable[[], datetime] = _utcnow,
        new_run_id: Callable[[], str] = _new_run_id,
        github: Any = None,
        checkpointer: Any = None,
    ) -> None:
        if policy.topology != "single":
            raise ValueError(
                "verified topology requires the separately planned S1 Verifier; "
                "S0 refuses to silently degrade"
            )
        self._workspace = Path(workspace).resolve()
        self._policy = policy
        self._implementer = implementer
        self._preparer = preparer
        self._publisher = publisher
        self._recorder = recorder
        self._audit = audit
        self._clock = clock
        self._new_run_id = new_run_id
        self._github = github
        self._checkpointer = checkpointer
        self._graph: Any = None

    def _build(self) -> Any:
        from langgraph.checkpoint.memory import InMemorySaver
        from langgraph.graph import END, START, StateGraph

        graph = StateGraph(DeliveryGraphState)
        graph.add_node("prepare", self._node_prepare)
        graph.add_node("implement", self._node_implement)
        graph.add_node("verify", self._node_verify)
        graph.add_node("revise", self._node_revise)
        graph.add_node("request_approval", self._node_request_approval)
        graph.add_node("await_approval", self._node_await_approval)
        graph.add_node("push", self._node_push)
        graph.add_node("waiting_ci", self._node_waiting_ci)
        graph.add_node("rejected", self._node_rejected)
        graph.add_node("needs_human", self._node_needs_human)

        graph.add_edge(START, "prepare")
        graph.add_conditional_edges(
            "prepare",
            self._after_prepare,
            {"done": END, "implement": "implement"},
        )
        graph.add_conditional_edges(
            "implement",
            self._after_implement,
            {"terminal": "needs_human", "verify": "verify"},
        )
        graph.add_conditional_edges(
            "verify",
            self._after_verify,
            {
                "terminal": "needs_human",
                "ready": "request_approval",
                "revise": "revise",
            },
        )
        graph.add_edge("revise", "implement")
        graph.add_edge("request_approval", "await_approval")
        graph.add_conditional_edges(
            "await_approval",
            self._after_await_approval,
            {
                "approve": "push",
                "reject": "rejected",
                "terminal": "needs_human",
            },
        )
        graph.add_conditional_edges(
            "push",
            self._after_push,
            {"terminal": "needs_human", "waiting_ci": "waiting_ci"},
        )
        graph.add_edge("waiting_ci", END)
        graph.add_edge("rejected", END)
        graph.add_edge("needs_human", END)
        return graph.compile(
            checkpointer=self._checkpointer
            if self._checkpointer is not None
            else InMemorySaver(serde=make_checkpoint_serde())
        )

    @property
    def graph(self) -> Any:
        if self._graph is None:
            self._graph = self._build()
        return self._graph

    def node_names(self) -> tuple[str, ...]:
        return tuple(self.graph.get_graph().nodes.keys() - {"__start__", "__end__"})

    # ── public API ────────────────────────────────────────────────────────

    async def run(
        self,
        request: DeliveryRequest,
        *,
        thread_id: str | None = None,
    ) -> DeliveryGraphResult:
        state = await self.graph.ainvoke(
            {
                "request": request,
                "feedback": "",
                "revisions": 0,
                "node_path": [],
            },
            self._config(thread_id or request.trace_id),
        )
        return self._to_result(state)

    async def resume(
        self,
        thread_id: str,
        decision: Any,
    ) -> DeliveryGraphResult:
        from langgraph.types import Command

        state = await self.graph.ainvoke(
            Command(resume=decision),
            self._config(thread_id),
        )
        return self._to_result(state)

    def pending_payload(self, thread_id: str) -> dict[str, Any] | None:
        snapshot = self.graph.get_state(self._config(thread_id))
        interrupts = getattr(snapshot, "interrupts", ()) or ()
        if not interrupts:
            return None
        value = interrupts[0].value
        return dict(value) if isinstance(value, dict) else {"value": value}

    async def apending_payload(self, thread_id: str) -> dict[str, Any] | None:
        snapshot = await self.graph.aget_state(self._config(thread_id))
        interrupts = getattr(snapshot, "interrupts", ()) or ()
        if not interrupts:
            return None
        value = interrupts[0].value
        return dict(value) if isinstance(value, dict) else {"value": value}

    def has_checkpoint(self, thread_id: str) -> bool:
        snapshot = self.graph.get_state(self._config(thread_id))
        return bool(getattr(snapshot, "values", None))

    @staticmethod
    def _config(thread_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": thread_id}}

    @staticmethod
    def _to_result(state: dict[str, Any]) -> DeliveryGraphResult:
        run = state.get("run")
        if run is None:
            raise RuntimeError("graph finished without a DeliveryRun")
        interrupted = "__interrupt__" in state
        return DeliveryGraphResult(
            run=run,
            interrupted=interrupted,
            approval_point=state.get("approval_point"),
            node_path=tuple(state.get("node_path", ())),
        )

    # ── nodes ─────────────────────────────────────────────────────────────

    async def _node_prepare(self, state: DeliveryGraphState) -> dict[str, Any]:
        request = state["request"]
        now = self._clock()
        run = DeliveryRun(
            schema_version=SCHEMA_VERSION,
            run_id=self._new_run_id(),
            trace_id=request.trace_id,
            request=request,
            topology=self._policy.topology,
            state=DeliveryRunState.PREPARING,
            attempts=(),
            verification=None,
            verifier_verdicts=(),
            bundle=None,
            push=None,
            merge=None,
            usage=DeliveryUsage(),
            failure=None,
            started_at=now,
            updated_at=now,
        )
        await self._recorder.save(run)
        await self._audit.record(
            run=run,
            previous=None,
            current=DeliveryRunState.PREPARING,
            detail={"action": "created"},
        )
        preflight: Any = None
        if self._github is not None:
            from apps.code_review_pipeline.delivery.preflight import (
                MERGE_STORE_UNCHECKED,
                run_preflight,
            )

            preflight = await run_preflight(
                request.repo,
                github=self._github,
                base_branch=request.base_branch,
                merge_store=MERGE_STORE_UNCHECKED,
                probe_workflows=False,
            )
            blocked = [c for c in preflight.checks if c.status == "blocked"]
            if blocked:
                message = "; ".join(
                    f"{c.name}: {c.detail}" for c in blocked
                )
                updated = replace(
                    run,
                    state=DeliveryRunState.NEEDS_HUMAN,
                    failure=FailureInfo(FailureCode.PREFLIGHT_FAILED, message),
                    updated_at=self._clock(),
                )
                await self._recorder.save(updated)
                await self._audit.record(
                    run=updated,
                    previous=DeliveryRunState.PREPARING,
                    current=DeliveryRunState.NEEDS_HUMAN,
                    detail={
                        "action": "preflight_blocked",
                        "code": FailureCode.PREFLIGHT_FAILED.value,
                        "message": message,
                        "preflight": preflight.to_dict(),
                    },
                )
                return {
                    "run": updated,
                    "completed": True,
                    "node_path": ["prepare"],
                }
        extra = {"preflight": preflight.to_dict()} if preflight is not None else None
        run = await self._move(
            run,
            DeliveryRunState.IMPLEMENTING,
            "start",
            extra=extra,
        )
        return {"run": run, "node_path": ["prepare"]}

    async def _node_implement(self, state: DeliveryGraphState) -> dict[str, Any]:
        run = state["run"]
        feedback = state.get("feedback", "")
        remaining_steps, remaining_tokens = self._remaining_budget(run)
        if remaining_steps <= 0 or remaining_tokens <= 0:
            return {
                "run": run,
                "terminal_state": DeliveryRunState.BUDGET_EXHAUSTED.value,
                "terminal_failure": None,
                "node_path": ["implement"],
            }
        try:
            attempt = await self._implementer.run(
                workspace=self._workspace,
                goal=run.request.goal,
                feedback=feedback,
                max_steps=remaining_steps,
                max_tokens=remaining_tokens,
            )
        except Exception as exc:  # noqa: BLE001 - mirror DeliveryFlow's terminal mapping
            target = (
                DeliveryRunState.NEEDS_HUMAN
                if run.state is DeliveryRunState.REVISING
                else DeliveryRunState.FAILED
            )
            return {
                "run": run,
                "terminal_state": target.value,
                "terminal_failure": FailureInfo(
                    FailureCode.INFRA_ERROR,
                    f"implementer failed: {type(exc).__name__}: {exc}",
                ),
                "node_path": ["implement"],
            }

        run = replace(
            run,
            attempts=(*run.attempts, attempt),
            usage=run.usage + attempt.usage,
            updated_at=self._clock(),
        )
        await self._recorder.save(run)

        if attempt.status == "budget_exhausted":
            return {
                "run": run,
                "terminal_state": DeliveryRunState.BUDGET_EXHAUSTED.value,
                "terminal_failure": None,
                "node_path": ["implement"],
            }
        if run.usage.total_tokens >= self._policy.max_tokens:
            return {
                "run": run,
                "terminal_state": DeliveryRunState.BUDGET_EXHAUSTED.value,
                "terminal_failure": None,
                "node_path": ["implement"],
            }
        remaining_steps, remaining_tokens = self._remaining_budget(run)
        if remaining_steps <= 0 or remaining_tokens <= 0:
            return {
                "run": run,
                "terminal_state": DeliveryRunState.BUDGET_EXHAUSTED.value,
                "terminal_failure": None,
                "node_path": ["implement"],
            }
        if attempt.status == "error":
            target = (
                DeliveryRunState.NEEDS_HUMAN
                if run.state is DeliveryRunState.REVISING
                else DeliveryRunState.FAILED
            )
            return {
                "run": run,
                "terminal_state": target.value,
                "terminal_failure": FailureInfo(
                    FailureCode.INFRA_ERROR,
                    attempt.stop_reason or "implementer returned error",
                ),
                "node_path": ["implement"],
            }
        if attempt.status == "step_limit":
            return {
                "run": run,
                "terminal_state": DeliveryRunState.BUDGET_EXHAUSTED.value,
                "terminal_failure": None,
                "node_path": ["implement"],
            }
        return {"run": run, "node_path": ["implement"]}

    async def _node_verify(self, state: DeliveryGraphState) -> dict[str, Any]:
        run = state["run"]
        run = await self._move(run, DeliveryRunState.CHECKING, "verify")
        try:
            preparation: ChangePreparation = await self._preparer.prepare(
                workspace=self._workspace,
                request=run.request,
                policy=self._policy,
            )
        except Exception as exc:  # noqa: BLE001 - mirror DeliveryFlow's terminal mapping
            return {
                "run": run,
                "terminal_state": DeliveryRunState.NEEDS_HUMAN.value,
                "terminal_failure": FailureInfo(
                    FailureCode.INFRA_ERROR,
                    f"preparation failed: {type(exc).__name__}: {exc}",
                ),
                "node_path": ["verify"],
            }

        if preparation.verification is not None:
            run = replace(
                run,
                verification=preparation.verification,
                updated_at=self._clock(),
            )
            await self._recorder.save(run)

        if preparation.status is PreparationStatus.READY:
            if preparation.bundle is None or preparation.verification is None:
                return {
                    "run": run,
                    "terminal_state": DeliveryRunState.NEEDS_HUMAN.value,
                    "terminal_failure": FailureInfo(
                        FailureCode.INFRA_ERROR,
                        "ready preparation lacked bundle or verification evidence",
                    ),
                    "node_path": ["verify"],
                }
            run = replace(
                run,
                bundle=preparation.bundle,
                updated_at=self._clock(),
            )
            await self._recorder.save(run)
            return {
                "run": run,
                "preparation_message": preparation.message,
                "node_path": ["verify"],
            }

        retryable = preparation.status in {
            PreparationStatus.VERIFY_FAILED,
            PreparationStatus.GATE_FAILED,
        }
        revisions = int(state.get("revisions", 0))
        if retryable and revisions < self._policy.max_revisions:
            return {
                "run": run,
                "feedback": _revision_feedback(preparation),
                "revisions": revisions + 1,
                "node_path": ["verify"],
            }

        if preparation.status is PreparationStatus.NO_CHANGES:
            code = FailureCode.NO_CHANGES
        elif retryable:
            code = FailureCode.VERIFY_FAILED
        else:
            code = FailureCode.INFRA_ERROR
        return {
            "run": run,
            "terminal_state": DeliveryRunState.NEEDS_HUMAN.value,
            "terminal_failure": FailureInfo(
                code,
                preparation.message or preparation.status.value,
            ),
            "node_path": ["verify"],
        }

    async def _node_revise(self, state: DeliveryGraphState) -> dict[str, Any]:
        run = state["run"]
        feedback = state.get("feedback", "")
        run = await self._move(run, DeliveryRunState.REVISING, feedback)
        return {"run": run, "node_path": ["revise"]}

    async def _node_request_approval(
        self, state: DeliveryGraphState
    ) -> dict[str, Any]:
        run = state["run"]
        message = state.get("preparation_message", "")
        run = await self._move(
            run,
            DeliveryRunState.READY_FOR_PUSH_APPROVAL,
            "awaiting_push_approval",
            extra={"message": message} if message else None,
        )
        bundle = run.bundle
        if bundle is None:
            raise RuntimeError("push approval requested without a bundle")
        approval_point = {
            "kind": "push_approval",
            "thread_id": run.trace_id,
            "run_id": run.run_id,
            "trace_id": run.trace_id,
            "bundle_hash": bundle.bundle_hash,
            "branch": bundle.branch,
            "title": bundle.title,
            "files_changed": len(bundle.files),
            "verify_exit_code": bundle.verify_exit_code,
            "verify_command": list(bundle.verify_command),
        }
        return {
            "run": run,
            "approval_point": approval_point,
            "node_path": ["request_approval"],
        }

    async def _node_await_approval(
        self, state: DeliveryGraphState
    ) -> dict[str, Any]:
        from langgraph.types import interrupt

        raw = interrupt(state.get("approval_point", {}))
        decision = _normalize_decision(raw)
        update: dict[str, Any] = {
            "approval_decision": decision,
            "node_path": ["await_approval"],
        }
        if decision.get("decision") == "timeout":
            run = state["run"]
            update.update(
                {
                    "terminal_state": DeliveryRunState.READY_FOR_PUSH_APPROVAL.value,
                    "terminal_failure": FailureInfo(
                        FailureCode.APPROVAL_TIMED_OUT,
                        "push approval timed out; nothing pushed; "
                        f"resume with delivery resume --run-id {run.run_id}",
                    ),
                    "terminal_style": "in_place",
                }
            )
        return update

    async def _node_push(self, state: DeliveryGraphState) -> dict[str, Any]:
        run = state["run"]
        decision = state.get("approval_decision", {})
        approval = ChangeApproval(
            approver=str(decision.get("approver", "")),
            trace_id=str(decision.get("trace_id", "")),
            bundle_hash=str(decision.get("bundle_hash", "")),
            decision="approve",
            run_id=str(decision.get("run_id", "")),
            channel=str(decision.get("channel", "terminal")),
            identity_verified=bool(decision.get("identity_verified", False)),
            operator_login=str(decision.get("operator_login", "")),
            gate=str(decision.get("gate", "")),
        )
        if approval.run_id != run.run_id:
            return {
                "run": run,
                "terminal_state": DeliveryRunState.NEEDS_HUMAN.value,
                "terminal_failure": FailureInfo(
                    FailureCode.INFRA_ERROR,
                    "approval run_id does not match the active DeliveryRun: "
                    f"{approval.run_id!r} != {run.run_id!r}",
                ),
                "node_path": ["push"],
            }
        assert run.bundle is not None
        if (
            approval.trace_id != run.bundle.trace_id
            or approval.bundle_hash != run.bundle.bundle_hash
        ):
            return {
                "run": run,
                "terminal_state": DeliveryRunState.NEEDS_HUMAN.value,
                "terminal_failure": FailureInfo(
                    FailureCode.APPROVAL_REJECTED,
                    "approval does not match the active bundle; "
                    "refusing to enter PUSHING",
                ),
                "node_path": ["push"],
            }
        run = await self._move(
            run,
            DeliveryRunState.PUSHING,
            "approved",
            extra={
                "approver": approval.approver,
                "channel": approval.channel,
                "identity_verified": approval.identity_verified,
                "operator_login": approval.operator_login,
                "gate": approval.gate,
            },
        )
        try:
            push = await self._publisher.publish(
                workspace=self._workspace,
                bundle=run.bundle,
                approval=approval,
            )
        except BundleChanged as exc:
            return {
                "run": run,
                "terminal_state": DeliveryRunState.FAILED.value,
                "terminal_failure": FailureInfo(
                    FailureCode.BUNDLE_CHANGED, str(exc)
                ),
                "node_path": ["push"],
            }
        except PushRecoveryRequired as exc:
            run = replace(run, push=exc.push, updated_at=self._clock())
            await self._recorder.save(run)
            return {
                "run": run,
                "terminal_state": DeliveryRunState.NEEDS_HUMAN.value,
                "terminal_failure": FailureInfo(
                    FailureCode.INFRA_ERROR, str(exc)
                ),
                "node_path": ["push"],
            }
        except Exception as exc:  # noqa: BLE001 - mirror DeliveryFlow's terminal mapping
            return {
                "run": run,
                "terminal_state": DeliveryRunState.FAILED.value,
                "terminal_failure": FailureInfo(
                    FailureCode.PUSH_FAILED,
                    f"{type(exc).__name__}: {exc}",
                ),
                "node_path": ["push"],
            }
        run = replace(run, push=push, updated_at=self._clock())
        await self._recorder.save(run)
        return {"run": run, "node_path": ["push"]}

    async def _node_waiting_ci(self, state: DeliveryGraphState) -> dict[str, Any]:
        run = await self._finish(
            state["run"], DeliveryRunState.WAITING_CI, None
        )
        return {"run": run, "completed": True, "node_path": ["waiting_ci"]}

    async def _node_rejected(self, state: DeliveryGraphState) -> dict[str, Any]:
        run = await self._finish(
            state["run"],
            DeliveryRunState.REJECTED,
            FailureInfo(
                FailureCode.APPROVAL_REJECTED,
                "human rejected or unavailable for push approval",
            ),
        )
        return {"run": run, "completed": True, "node_path": ["rejected"]}

    async def _node_needs_human(
        self, state: DeliveryGraphState
    ) -> dict[str, Any]:
        run = state["run"]
        failure = state.get("terminal_failure")
        if state.get("terminal_style") == "in_place":
            assert failure is not None
            run = await self._record_failure_in_place(run, failure)
        else:
            run = await self._finish(
                run,
                DeliveryRunState(state["terminal_state"]),
                failure,
            )
        return {"run": run, "completed": True, "node_path": ["needs_human"]}

    # ── routing ───────────────────────────────────────────────────────────

    @staticmethod
    def _after_prepare(state: DeliveryGraphState) -> str:
        return "done" if state.get("completed") else "implement"

    @staticmethod
    def _after_implement(state: DeliveryGraphState) -> str:
        return "terminal" if state.get("terminal_state") else "verify"

    @staticmethod
    def _after_verify(state: DeliveryGraphState) -> str:
        if state.get("terminal_state"):
            return "terminal"
        if state.get("run") is not None and state["run"].bundle is not None:
            return "ready"
        return "revise"

    @staticmethod
    def _after_await_approval(state: DeliveryGraphState) -> str:
        decision = state.get("approval_decision", {})
        outcome = decision.get("decision", "reject")
        if outcome == "approve":
            return "approve"
        if outcome == "timeout":
            return "terminal"
        return "reject"

    @staticmethod
    def _after_push(state: DeliveryGraphState) -> str:
        return "terminal" if state.get("terminal_state") else "waiting_ci"

    # ── shared transitions (same as DeliveryFlow) ─────────────────────────

    async def _move(
        self,
        run: DeliveryRun,
        target: DeliveryRunState,
        detail: str,
        extra: dict[str, Any] | None = None,
    ) -> DeliveryRun:
        assert_transition(run.state, target)
        previous = run.state
        updated = replace(run, state=target, updated_at=self._clock())
        await self._recorder.save(updated)
        audit_detail: dict[str, object] = {"action": detail}
        if extra:
            audit_detail.update(extra)
        await self._audit.record(
            run=updated,
            previous=previous,
            current=target,
            detail=audit_detail,
        )
        return updated

    def _remaining_budget(self, run: DeliveryRun) -> tuple[int, int]:
        tool_steps = sum(
            1
            for attempt in run.attempts
            for step in attempt.steps
            if step.action == "call_tool"
        )
        return (
            self._policy.max_steps - tool_steps,
            self._policy.max_tokens - run.usage.total_tokens,
        )

    async def _record_failure_in_place(
        self,
        run: DeliveryRun,
        failure: FailureInfo,
    ) -> DeliveryRun:
        updated = replace(run, failure=failure, updated_at=self._clock())
        await self._recorder.save(updated)
        await self._audit.record(
            run=updated,
            previous=run.state,
            current=run.state,
            detail={
                "action": "failure",
                "code": failure.code.value,
                "message": failure.message,
            },
        )
        return updated

    async def _finish(
        self,
        run: DeliveryRun,
        target: DeliveryRunState,
        failure: FailureInfo | None,
    ) -> DeliveryRun:
        updated = await self._move(
            run,
            target,
            failure.code.value if failure else "done",
        )
        if failure is not None:
            updated = replace(updated, failure=failure, updated_at=self._clock())
            await self._recorder.save(updated)
            await self._audit.record(
                run=updated,
                previous=target,
                current=target,
                detail={
                    "action": "failure",
                    "code": failure.code.value,
                    "message": failure.message,
                },
            )
        return updated


def _normalize_decision(raw: Any) -> dict[str, Any]:
    """Turn an interrupt resume value into a ``ChangeApproval`` shaped dict.

    ``None`` mirrors ``PushApprovalPort.request()`` returning ``None``. A
    plain string keeps the demo ergonomic; a dict carries identity metadata
    so approval audit fields match the FSM path field-for-field.
    """
    if raw is None:
        return {"decision": "reject"}
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in {"approve", "approved", "ok", "true"}:
            return {"decision": "approve"}
        if lowered == "timeout":
            return {"decision": "timeout"}
        return {"decision": "reject"}
    if isinstance(raw, dict):
        raw_decision = str(raw.get("decision", "reject")).strip().lower()
        if raw_decision in {"approve", "approved", "ok", "true"}:
            decision = "approve"
        elif raw_decision == "timeout":
            decision = "timeout"
        else:
            decision = "reject"
        return {
            "decision": decision,
            "approver": str(raw.get("approver", "")),
            "trace_id": str(raw.get("trace_id", "")),
            "bundle_hash": str(raw.get("bundle_hash", "")),
            "run_id": str(raw.get("run_id", "")),
            "channel": str(raw.get("channel", "terminal")),
            "identity_verified": bool(raw.get("identity_verified", False)),
            "operator_login": str(raw.get("operator_login", "")),
            "gate": str(raw.get("gate", "")),
        }
    return {"decision": "reject"}


__all__ = [
    "NODE_NAMES",
    "DeliveryGraphResult",
    "DeliveryGraphState",
    "WardenLangGraphFlow",
    "make_checkpoint_serde",
]
