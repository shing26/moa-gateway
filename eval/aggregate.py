"""Pure aggregation of eval baseline report rows (plans/multiround-eval-20261117.md).

``aggregate(rows)`` is a pure function: no environment, no files, no network, no
clock.  The same rows always produce the same :class:`Aggregate`; a third party
holding only the report JSON can recompute every number.

Verdict resolution reads only fields inside the row, in this fixed order:

1. ``row["gate_state"]["passed"]`` — ``eval.gate_state.GateVerdict.passed``;
   the case's own oracle wins when present (the four live gate-state cases have
   empty ``allowed_paths``, so l0's generic ``changed_paths_match`` is
   structurally always false for them — contract revision 1);
2. ``row["l0"]["contract_passed"]`` — ``eval.l0.L0Report.contract_passed``; the
   runner scores every live row with the existing ``eval.l0.check_run`` and
   writes the full report into the row, so the report file stands alone;
3. an explicit ``row["passed"]``;

a row with none of those verdicts is **unscored**: it is counted in
``terminal_states`` (and ``unscored``) but never in a numerator or denominator.
A row whose ``l0`` is ``None`` carries ``l0_reason`` and is not guessed from
``state``.  The aggregator never scores a run itself and never reads anything
outside its argument.

Exclusions are by terminal state / failure code (plans/eval-infra-classification.md):
``infra_error``, an empty or missing ``state``, and ``state == "failed"`` with
``failure.code == "infra_error"`` -> ``excluded["infra"]``; ``not_run_by_design``
-> ``excluded["not_run_by_design"]``.  A legacy ``state == "failed"`` row with
no ``failure`` field is infra only when its l0 detail says the run died before
producing a bundle (``changed_paths_match == "bundle is null"``); the other
``failed`` paths (``BUNDLE_CHANGED``, ``PUSH_FAILED`` in
``apps/code_review_pipeline/delivery/flow.py``) always have a bundle, so they
stay measurements.  When the row cannot prove it died pre-bundle it is counted,
not silently dropped.  Exclusions never enter a rate.

AC9 (contract revision 3): a ``needs_human`` row is infra only when the row
proves no model/gate verdict was produced for an infrastructure reason --
``failure.code == "infra_error"``, or ``preflight_failed`` whose message carries
a transport/timeout marker (preflight runs before the agent, so the model never
started).  Every other ``needs_human`` row is a measurement; an ambiguous row
stays in the denominator rather than being dropped.

``arm == "gate_state"`` rows are kept out of ``live_overall`` and ``per_class``
and reported separately.

Interval method is frozen to Wilson 95% (z = 1.96): it does not collapse to a
zero-width interval when p-hat is near 0 or 1, which is the shape of the current
data (10/21, 5/5 probes).
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

#: Frozen by the contract: Wilson score interval at 95%, z = 1.96.
Z_95 = 1.96

#: Pre-registration gate: fewer than three rounds may not be claimed as a rate.
MIN_SUFFICIENT_ROUNDS = 3

CLASS_ORDER = ("business", "failure", "boundary", "security")

#: Terminal states that are not measurements of the model or the gate.
_EXCLUDED_STATES = {
    "infra_error": "infra",
    "not_run_by_design": "not_run_by_design",
}

_KNOWN_ARMS = frozenset({"live", "gate_state"})

#: Transport/timeout error names that prove a preflight failure was the
#: environment rather than the case. Preflight runs before the agent, so a
#: preflight failure means the model never started.
_PREFLIGHT_TRANSPORT_MARKERS = (
    "connecttimeout",
    "connecterror",
    "readtimeout",
    "writetimeout",
    "pooltimeout",
    "connectionerror",
    "connection error",
    "remoteprotocolerror",
    "readerror",
    "writeerror",
)


def _failure_code(row: Mapping[str, Any]) -> str | None:
    failure = row.get("failure")
    if isinstance(failure, dict):
        code = failure.get("code")
        if isinstance(code, str) and code:
            return code
    return None


def _died_before_bundle(row: Mapping[str, Any]) -> bool:
    """True when l0 recorded that the run produced no bundle at all."""
    l0 = row.get("l0")
    details = l0.get("details") if isinstance(l0, dict) else None
    value = details.get("changed_paths_match") if isinstance(details, dict) else None
    return isinstance(value, str) and value.strip().lower() == "bundle is null"


def _needs_human_is_infra(row: Mapping[str, Any]) -> bool:
    """AC9: a ``needs_human`` row with no model/gate verdict for infra reasons.

    Two shapes are evidence enough: ``failure.code == "infra_error"`` (the run's
    own infrastructure verdict), and ``preflight_failed`` with a transport
    marker in the message (preflight gates the agent, so the model never ran).
    Anything else stays a measurement and stays in the denominator.
    """
    code = _failure_code(row)
    if code == "infra_error":
        return True
    if code != "preflight_failed":
        return False
    failure = row.get("failure")
    message = failure.get("message") if isinstance(failure, dict) else None
    if not isinstance(message, str):
        return False
    lowered = message.lower()
    return any(marker in lowered for marker in _PREFLIGHT_TRANSPORT_MARKERS)


def exclusion_bucket(row: Mapping[str, Any]) -> str | None:
    """Which exclusion bucket the row belongs to; ``None`` when it is measured.

    * ``infra_error`` -> ``"infra"``
    * empty / missing ``state`` -> ``"infra"`` (the child never reported one)
    * ``state == "failed"`` with ``failure.code == "infra_error"`` -> ``"infra"``
    * ``state == "failed"`` without a ``failure`` field -> ``"infra"`` **only**
      when l0 says ``changed_paths_match == "bundle is null"`` (the run died
      before producing a bundle).  ``BUNDLE_CHANGED`` and ``PUSH_FAILED`` are
      also ``FAILED`` but always have a bundle, so they stay measured.
    * ``state == "needs_human"`` with ``failure.code == "infra_error"`` or a
      ``preflight_failed`` transport/timeout message -> ``"infra"`` (AC9).
    * ``not_run_by_design`` -> ``"not_run_by_design"``

    Everything else is a measurement (including ``budget_exhausted`` and
    ``needs_human`` rows whose verdict happens to be a failure, ``needs_human``
    rows with an unknown failure code, and a legacy ``failed`` row that cannot
    prove it died pre-bundle).
    """
    state = str(row.get("state") or "").strip()
    bucket = _EXCLUDED_STATES.get(state)
    if bucket is not None:
        return bucket
    if not state:
        return "infra"
    if state == "needs_human" and _needs_human_is_infra(row):
        return "infra"
    if state == "failed":
        failure = row.get("failure")
        code = _failure_code(row)
        if code == "infra_error":
            return "infra"
        if failure is None and _died_before_bundle(row):
            return "infra"
    return None


def wilson_interval(
    passes: int, rounds: int, *, z: float = Z_95
) -> tuple[float, float] | None:
    """Wilson score interval for ``passes / rounds``; ``None`` when rounds == 0.

    ``centre = (p + z^2/2n) / (1 + z^2/n)``
    ``half   = z * sqrt(p(1-p)/n + z^2/4n^2) / (1 + z^2/n)``
    """
    if rounds < 0:
        raise ValueError(f"rounds must be >= 0, got {rounds}")
    if passes < 0 or passes > rounds:
        raise ValueError(f"passes={passes} outside [0, rounds={rounds}]")
    if rounds == 0:
        return None
    p = passes / rounds
    z2 = z * z
    denominator = 1.0 + z2 / rounds
    centre = (p + z2 / (2 * rounds)) / denominator
    half = z * math.sqrt(p * (1.0 - p) / rounds + z2 / (4.0 * rounds * rounds)) / denominator
    # The raw formula can overshoot by float epsilon at p == 0 or p == 1.
    return (max(0.0, centre - half), min(1.0, centre + half))


@dataclass(frozen=True)
class RateStats:
    """A pass count over rounds, with its rate and Wilson interval."""

    passes: int
    rounds: int
    rate: float | None
    wilson95: tuple[float, float] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "passes": self.passes,
            "rounds": self.rounds,
            "rate": self.rate,
            "wilson95": list(self.wilson95) if self.wilson95 is not None else None,
        }


def rate_stats(passes: int, rounds: int) -> RateStats:
    return RateStats(
        passes=passes,
        rounds=rounds,
        rate=(passes / rounds) if rounds else None,
        wilson95=wilson_interval(passes, rounds),
    )


@dataclass(frozen=True)
class CaseVector:
    """One case's per-round verdicts, in round order: ``F,P`` etc."""

    vector: str
    passes: int
    rounds: int
    arm: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "vector": self.vector,
            "passes": self.passes,
            "rounds": self.rounds,
            "arm": self.arm,
        }


@dataclass(frozen=True)
class Aggregate:
    per_case: dict[str, CaseVector]
    live_overall: RateStats
    per_class: dict[str, RateStats]
    gate_state_arm: RateStats
    excluded: dict[str, int]
    terminal_states: dict[str, int]
    rounds: int
    duplicates: int
    unscored: int
    sufficient: bool

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "per_case": {case_id: item.to_dict() for case_id, item in self.per_case.items()},
            "live_overall": self.live_overall.to_dict(),
            "per_class": {name: item.to_dict() for name, item in self.per_class.items()},
            "gate_state_arm": self.gate_state_arm.to_dict(),
            "excluded": dict(self.excluded),
            "terminal_states": dict(self.terminal_states),
            "rounds": self.rounds,
            "duplicates": self.duplicates,
            "unscored": self.unscored,
            "sufficient": self.sufficient,
        }
        if not self.sufficient:
            payload["insufficient_rounds"] = (
                f"{self.rounds} round(s) observed; the pre-registration gate is "
                f"{MIN_SUFFICIENT_ROUNDS} rounds. Two single-round sessions already flipped "
                "6 of 17 verdicts (docs/acceptance/eval-baseline-v2.md, section 2), so these "
                "numbers are not a conclusion."
            )
        return payload


def _round_index(row: Mapping[str, Any]) -> int:
    value = row.get("round_index", 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"invalid round_index: {value!r}")
    return value


def _row_key(row: Mapping[str, Any]) -> tuple[str, int]:
    case_id = row.get("case_id")
    if not isinstance(case_id, str) or not case_id:
        raise ValueError(f"row has no case_id: {row!r}")
    return (case_id, _round_index(row))


def row_verdict(row: Mapping[str, Any]) -> bool | None:
    """The row's pass verdict, from fields inside the report row only.

    Priority is fixed: ``gate_state.passed`` -> ``l0.contract_passed`` ->
    explicit ``passed``.  The case's oracle outranks the generic l0 contract
    checks when both exist.  ``None`` means the row carries no judgement;
    callers must not guess one.
    """
    gate = row.get("gate_state")
    if isinstance(gate, dict) and isinstance(gate.get("passed"), bool):
        return gate["passed"]
    l0 = row.get("l0")
    if isinstance(l0, dict) and isinstance(l0.get("contract_passed"), bool):
        return l0["contract_passed"]
    direct = row.get("passed")
    if isinstance(direct, bool):
        return direct
    return None


def _ordered_classes(names: set[str]) -> list[str]:
    known = [name for name in CLASS_ORDER if name in names]
    return known + sorted(names - set(CLASS_ORDER))


def aggregate(rows: Sequence[Mapping[str, Any]]) -> Aggregate:
    """Aggregate report rows (pure; the input is never mutated).

    Duplicate ``(case_id, round_index)`` keys are counted in ``duplicates`` and
    dropped after the first occurrence, matching the runner's cumulative merge:
    an existing key is never overwritten.
    """
    seen: set[tuple[str, int]] = set()
    unique: list[Mapping[str, Any]] = []
    duplicates = 0
    for row in rows:
        key = _row_key(row)
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        unique.append(row)

    terminal_states: Counter[str] = Counter()
    excluded = {"infra": 0, "not_run_by_design": 0}
    unscored = 0
    rounds_seen: set[int] = set()

    # case_id -> list of (round_index, passed, arm)
    vectors: dict[str, list[tuple[int, bool, str]]] = {}
    live_passes = 0
    live_rounds = 0
    class_counts: dict[str, list[int]] = {}
    gate_passes = 0
    gate_rounds = 0

    for row in unique:
        round_index = _round_index(row)
        rounds_seen.add(round_index)
        state = str(row.get("state") or "").strip()
        terminal_states[state or "(missing)"] += 1

        exclusion = exclusion_bucket(row)
        if exclusion is not None:
            excluded[exclusion] += 1
            continue

        arm = row.get("arm")
        if arm not in _KNOWN_ARMS:
            raise ValueError(f"{_row_key(row)[0]}: unknown arm {arm!r}")

        passed = row_verdict(row)
        if passed is None:
            unscored += 1
            continue

        case_id, _ = _row_key(row)
        vectors.setdefault(case_id, []).append((round_index, passed, arm))

        if arm == "gate_state":
            gate_rounds += 1
            gate_passes += int(passed)
        else:
            live_rounds += 1
            live_passes += int(passed)
            case_class = str(row.get("class") or "unknown")
            bucket = class_counts.setdefault(case_class, [0, 0])
            bucket[0] += int(passed)
            bucket[1] += 1

    per_case: dict[str, CaseVector] = {}
    for case_id, entries in vectors.items():
        entries.sort(key=lambda item: item[0])
        arms = {entry[2] for entry in entries}
        if len(arms) != 1:
            raise ValueError(f"{case_id}: mixed arms across rounds: {sorted(arms)}")
        per_case[case_id] = CaseVector(
            vector=",".join("P" if passed else "F" for _, passed, _ in entries),
            passes=sum(1 for _, passed, _ in entries if passed),
            rounds=len(entries),
            arm=entries[0][2],
        )

    per_class = {
        name: rate_stats(*class_counts[name]) for name in _ordered_classes(set(class_counts))
    }

    rounds = len(rounds_seen)
    return Aggregate(
        per_case=per_case,
        live_overall=rate_stats(live_passes, live_rounds),
        per_class=per_class,
        gate_state_arm=rate_stats(gate_passes, gate_rounds),
        excluded=excluded,
        terminal_states=dict(sorted(terminal_states.items())),
        rounds=rounds,
        duplicates=duplicates,
        unscored=unscored,
        sufficient=rounds >= MIN_SUFFICIENT_ROUNDS,
    )


__all__ = [
    "Aggregate",
    "CaseVector",
    "CLASS_ORDER",
    "MIN_SUFFICIENT_ROUNDS",
    "RateStats",
    "Z_95",
    "aggregate",
    "exclusion_bucket",
    "rate_stats",
    "row_verdict",
    "wilson_interval",
]
