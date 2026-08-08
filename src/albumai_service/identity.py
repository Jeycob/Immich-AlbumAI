from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .controller_state import LogicalPlanRecord


_SCORE_SCALE = 1_000_000


class AmbiguousPlanIdentity(RuntimeError):
    pass


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _time_overlap(left: LogicalPlanRecord, right: LogicalPlanRecord) -> float:
    left_start = _parse_time(left.window_start)
    left_end = _parse_time(left.window_end)
    right_start = _parse_time(right.window_start)
    right_end = _parse_time(right.window_end)
    if None in {left_start, left_end, right_start, right_end}:
        return 0.0
    intersection = max(
        0.0,
        (min(left_end, right_end) - max(left_start, right_start)).total_seconds(),
    )
    shortest = min(
        (left_end - left_start).total_seconds(),
        (right_end - right_start).total_seconds(),
    )
    return 0.0 if shortest <= 0 else intersection / shortest


def _membership_overlap(left: LogicalPlanRecord, right: LogicalPlanRecord) -> float:
    union = left.membership | right.membership
    return 0.0 if not union else len(left.membership & right.membership) / len(union)


def _candidate_match(left: LogicalPlanRecord, right: LogicalPlanRecord) -> bool:
    membership = _membership_overlap(left, right)
    time = _time_overlap(left, right)
    return membership >= 0.30 or (time >= 0.70 and membership > 0)


def _candidate_score(
    current: LogicalPlanRecord, previous: LogicalPlanRecord
) -> tuple[float, float, int]:
    """Rank identity inheritance by membership first, then time and evidence."""

    return (
        _membership_overlap(current, previous),
        _time_overlap(current, previous),
        len(current.membership & previous.membership),
    )


def _maximum_weight_assignment(weights: list[list[int]]) -> dict[int, int]:
    """Return a deterministic globally maximum-weight one-to-one assignment."""

    if not weights or not weights[0]:
        return {}
    row_count = len(weights)
    column_count = len(weights[0])
    size = max(row_count, column_count)
    maximum = max(max(row) for row in weights)
    costs = [
        [
            maximum
            - (
                weights[row][column]
                if row < row_count and column < column_count
                else 0
            )
            for column in range(size)
        ]
        for row in range(size)
    ]

    # Hungarian assignment for a square minimization matrix. Rows and columns
    # are sorted by stable plan keys before this function is called; choosing
    # the first equal-cost augmenting edge therefore gives deterministic ties.
    row_potential = [0] * (size + 1)
    column_potential = [0] * (size + 1)
    column_match = [0] * (size + 1)
    predecessor = [0] * (size + 1)
    for row in range(1, size + 1):
        column_match[0] = row
        current_column = 0
        minimum_slack: list[int | None] = [None] * (size + 1)
        used = [False] * (size + 1)
        while True:
            used[current_column] = True
            current_row = column_match[current_column]
            delta: int | None = None
            next_column = 0
            for column in range(1, size + 1):
                if used[column]:
                    continue
                reduced_cost = (
                    costs[current_row - 1][column - 1]
                    - row_potential[current_row]
                    - column_potential[column]
                )
                if (
                    minimum_slack[column] is None
                    or reduced_cost < minimum_slack[column]
                ):
                    minimum_slack[column] = reduced_cost
                    predecessor[column] = current_column
                if delta is None or minimum_slack[column] < delta:
                    delta = minimum_slack[column]
                    next_column = column
            if delta is None:
                raise RuntimeError("Identity assignment could not find an augmenting edge")
            for column in range(size + 1):
                if used[column]:
                    row_potential[column_match[column]] += delta
                    column_potential[column] -= delta
                elif minimum_slack[column] is not None:
                    minimum_slack[column] -= delta
            current_column = next_column
            if column_match[current_column] == 0:
                break
        while True:
            previous_column = predecessor[current_column]
            column_match[current_column] = column_match[previous_column]
            current_column = previous_column
            if current_column == 0:
                break

    assignment: dict[int, int] = {}
    for column in range(1, size + 1):
        row = column_match[column]
        if (
            1 <= row <= row_count
            and column <= column_count
            and weights[row - 1][column - 1] > 0
        ):
            assignment[row - 1] = column - 1
    return assignment


def _global_trip_assignment(
    current: list[LogicalPlanRecord], previous: list[LogicalPlanRecord]
) -> dict[str, str]:
    """Match trips by maximum total continuity, independent of input order."""

    current_sorted = sorted(
        current,
        key=lambda plan: (
            plan.source_plan_id,
            plan.window_start or "",
            plan.window_end or "",
            tuple(sorted(plan.membership)),
        ),
    )
    previous_sorted = sorted(
        previous,
        key=lambda plan: (
            plan.logical_id,
            plan.source_plan_id,
            plan.window_start or "",
            plan.window_end or "",
        ),
    )
    if not current_sorted or not previous_sorted:
        return {}

    components: dict[tuple[int, int], tuple[float, float, int]] = {}
    for new_index, new_plan in enumerate(current_sorted):
        for old_index, old_plan in enumerate(previous_sorted):
            if _candidate_match(new_plan, old_plan):
                components[(new_index, old_index)] = _candidate_score(
                    new_plan, old_plan
                )
    if not components:
        return {}

    assignment_size = max(1, min(len(current_sorted), len(previous_sorted)))
    maximum_evidence = max(score[2] for score in components.values())
    evidence_base = assignment_size * maximum_evidence + 1
    membership_base = (
        assignment_size
        * (_SCORE_SCALE * evidence_base + maximum_evidence)
        + 1
    )
    weights = [
        [0 for _old_plan in previous_sorted]
        for _new_plan in current_sorted
    ]
    for (new_index, old_index), score in components.items():
        membership_units = max(1, round(score[0] * _SCORE_SCALE))
        time_units = round(score[1] * _SCORE_SCALE)
        weights[new_index][old_index] = (
            membership_units * membership_base
            + time_units * evidence_base
            + score[2]
        )

    assignment = _maximum_weight_assignment(weights)
    return {
        current_sorted[new_index].source_plan_id: previous_sorted[
            old_index
        ].logical_id
        for new_index, old_index in assignment.items()
    }


def _require_unique(values: list[str], label: str) -> None:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for value in values:
        if value in seen:
            duplicates.add(value)
        seen.add(value)
    if duplicates:
        rendered = ", ".join(repr(value) for value in sorted(duplicates))
        raise AmbiguousPlanIdentity(f"Duplicate {label}: {rendered}")


def validate_resolved_plans(
    plans: list[LogicalPlanRecord], *, label: str = "resolved logical plan IDs"
) -> None:
    """Fail closed if resolved work could address one logical album twice."""

    if any(not plan.logical_id.strip() for plan in plans):
        raise AmbiguousPlanIdentity("Resolved plans must have non-empty logical IDs")
    _require_unique([plan.logical_id for plan in plans], label)


def _new_logical_id(plan: LogicalPlanRecord) -> str:
    material = json.dumps(
        {
            "kind": plan.kind,
            "windowStart": plan.window_start,
            "windowEnd": plan.window_end,
            "membership": sorted(plan.membership),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    namespace = uuid.UUID("4badc3bf-eaba-4934-a476-b4113d4e66c5")
    return f"trip:{uuid.uuid5(namespace, material)}"


def plans_from_json(raw_plans: list[dict[str, Any]]) -> list[LogicalPlanRecord]:
    result: list[LogicalPlanRecord] = []
    for raw in raw_plans:
        if not isinstance(raw, dict):
            raise ValueError("Every plan must be a JSON object")
        membership = raw.get("albumMembership") or {}
        if not isinstance(membership, dict):
            raise ValueError("Every plan must contain an albumMembership object")
        raw_asset_ids = membership.get("assetIds")
        if not isinstance(raw_asset_ids, list):
            raise ValueError("Every albumMembership must contain an assetIds array")
        normalized_asset_ids: list[str] = []
        for value in raw_asset_ids:
            if (
                not isinstance(value, str)
                or not value
                or value != value.strip()
            ):
                raise ValueError(
                    "Every albumMembership assetId must be an exact non-empty string"
                )
            normalized_asset_ids.append(value)
        if len(set(normalized_asset_ids)) != len(normalized_asset_ids):
            raise ValueError(
                f"Membership contains duplicate asset IDs for {raw.get('planId')}"
            )
        asset_ids = frozenset(normalized_asset_ids)
        membership_count = membership.get("count", len(asset_ids))
        if isinstance(membership_count, bool) or not isinstance(
            membership_count, int
        ):
            raise ValueError(f"Membership count must be an integer for {raw.get('planId')}")
        if len(asset_ids) != membership_count:
            raise ValueError(f"Membership count mismatch for {raw.get('planId')}")
        kind = str(raw.get("kind") or "").strip()
        source_id = str(raw.get("planId") or "").strip()
        if not kind or not source_id or not asset_ids:
            raise ValueError("Every plan must have kind, planId, and non-empty membership")
        if kind not in {"trip", "monthly-family"}:
            raise ValueError(f"Unsupported plan kind {kind!r} for {source_id!r}")
        month = str(raw.get("month") or "").strip()
        if kind == "monthly-family" and not re.fullmatch(
            r"\d{4}-(?:0[1-9]|1[0-2])", month
        ):
            raise ValueError(
                f"Monthly-family plan {source_id!r} must contain month in YYYY-MM format"
            )
        window_start = str(raw.get("windowStart") or "").strip()
        window_end = str(raw.get("windowEnd") or "").strip()
        parsed_start = _parse_time(window_start)
        parsed_end = _parse_time(window_end)
        if parsed_start is None:
            raise ValueError(f"Plan {source_id!r} must contain a valid windowStart")
        if window_end and parsed_end is None:
            raise ValueError(f"Plan {source_id!r} contains an invalid windowEnd")
        if kind == "trip":
            if parsed_end is None:
                raise ValueError(
                    f"Trip plan {source_id!r} must contain a valid windowEnd"
                )
            try:
                valid_window = parsed_end > parsed_start
            except TypeError:
                valid_window = False
            if not valid_window:
                raise ValueError(
                    f"Trip plan {source_id!r} must end after windowStart"
                )
        elif parsed_start.strftime("%Y-%m") != month:
            raise ValueError(
                f"Monthly-family plan {source_id!r} windowStart must be in {month}"
            )
        logical_id = f"monthly-family:{month}" if kind == "monthly-family" else ""
        result.append(
            LogicalPlanRecord(
                logical_id=logical_id,
                kind=kind,
                source_plan_id=source_id,
                name=str(raw.get("proposedAlbumName") or source_id),
                window_start=window_start,
                window_end=window_end or None,
                membership=asset_ids,
                plan=dict(raw),
            )
        )
    _require_unique([plan.source_plan_id for plan in result], "source plan IDs")
    return result


def resolve_plan_identities(
    current: list[LogicalPlanRecord], previous: list[LogicalPlanRecord]
) -> list[LogicalPlanRecord]:
    """Assign deterministic one-to-one identities across edits, splits, and merges.

    A split lets the best matching child inherit the old identity and gives every
    other child a new identity. A merge inherits the best matching old identity;
    the remaining old identities become retired plans. Destination-first album
    reconciliation makes both transitions safe without a manual override.
    """

    _require_unique(
        [plan.source_plan_id for plan in current], "current source plan IDs"
    )
    _require_unique(
        [plan.logical_id for plan in previous], "previous logical plan IDs"
    )
    previous_trips = [plan for plan in previous if plan.kind == "trip"]
    current_trips = [plan for plan in current if plan.kind == "trip"]
    inherited = _global_trip_assignment(current_trips, previous_trips)

    resolved: list[LogicalPlanRecord] = []
    for plan in current:
        if plan.kind != "trip":
            resolved.append(plan)
            continue
        resolved.append(
            LogicalPlanRecord(
                logical_id=inherited.get(
                    plan.source_plan_id, _new_logical_id(plan)
                ),
                kind=plan.kind,
                source_plan_id=plan.source_plan_id,
                name=plan.name,
                window_start=plan.window_start,
                window_end=plan.window_end,
                membership=plan.membership,
                plan=plan.plan,
                active=True,
            )
        )

    validate_resolved_plans(resolved)
    return resolved


def membership_digest(plan: LogicalPlanRecord) -> str:
    payload = "\n".join(sorted(plan.membership)).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()
