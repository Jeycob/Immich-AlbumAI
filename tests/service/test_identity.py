#!/usr/bin/env python3
"""Contract tests for stable logical album-plan identities."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

from albumai_service.identity import (  # noqa: E402
    AmbiguousPlanIdentity,
    plans_from_json,
    resolve_plan_identities,
)


def raw_plan(
    plan_id: str,
    asset_ids: set[str],
    *,
    kind: str = "trip",
    month: str | None = None,
    window_start: str = "2030-01-01T00:00:00Z",
    window_end: str = "2030-01-10T00:00:00Z",
) -> dict:
    ordered_ids = sorted(asset_ids)
    return {
        "planId": plan_id,
        "kind": kind,
        "month": month,
        "proposedAlbumName": f"Album for {plan_id}",
        "windowStart": window_start,
        "windowEnd": window_end,
        "albumMembership": {
            "count": len(ordered_ids),
            "assetIds": ordered_ids,
        },
    }


class LogicalIdentityTests(unittest.TestCase):
    def test_sequential_source_plan_ids_reuse_logical_trip_id_by_overlap(self) -> None:
        previous = resolve_plan_identities(
            plans_from_json(
                [raw_plan("trip:trip-001-20300101", {"a", "b", "c", "d"})]
            ),
            [],
        )
        current = resolve_plan_identities(
            plans_from_json(
                [
                    raw_plan(
                        "trip:trip-009-20300102",
                        {"b", "c", "d", "e"},
                        window_start="2030-01-02T00:00:00Z",
                        window_end="2030-01-11T00:00:00Z",
                    )
                ]
            ),
            previous,
        )

        self.assertNotEqual(previous[0].source_plan_id, current[0].source_plan_id)
        self.assertEqual(previous[0].logical_id, current[0].logical_id)

    def test_split_and_merge_receive_deterministic_automatic_identities(self) -> None:
        previous_single = resolve_plan_identities(
            plans_from_json(
                [raw_plan("trip:old", {"a", "b", "c", "d"})]
            ),
            [],
        )
        split = plans_from_json(
            [
                raw_plan("trip:new-left", {"a", "b"}),
                raw_plan("trip:new-right", {"c", "d"}),
            ]
        )
        resolved_split = resolve_plan_identities(split, previous_single)
        with self.subTest(shape="split"):
            self.assertEqual(len({item.logical_id for item in resolved_split}), 2)
            self.assertEqual(resolved_split[0].logical_id, previous_single[0].logical_id)
            self.assertNotEqual(resolved_split[1].logical_id, previous_single[0].logical_id)

        previous_pair = resolve_plan_identities(
            plans_from_json(
                [
                    raw_plan("trip:old-left", {"a", "b"}),
                    raw_plan("trip:old-right", {"c", "d"}),
                ]
            ),
            [],
        )
        merged = plans_from_json(
            [raw_plan("trip:new-merged", {"a", "b", "c", "d"})]
        )
        resolved_merge = resolve_plan_identities(merged, previous_pair)
        with self.subTest(shape="merge"):
            self.assertEqual(len(resolved_merge), 1)
            self.assertIn(
                resolved_merge[0].logical_id,
                {item.logical_id for item in previous_pair},
            )

    def test_split_identity_does_not_depend_on_planner_output_order(self) -> None:
        previous = resolve_plan_identities(
            plans_from_json([raw_plan("trip:old", {"a", "b", "c", "d"})]),
            [],
        )
        left = raw_plan("trip:left", {"a", "b"})
        right = raw_plan("trip:right", {"c", "d"})

        forward = resolve_plan_identities(plans_from_json([left, right]), previous)
        reverse = resolve_plan_identities(plans_from_json([right, left]), previous)

        self.assertEqual(
            {item.source_plan_id: item.logical_id for item in forward},
            {item.source_plan_id: item.logical_id for item in reverse},
        )

    def test_global_matching_beats_a_greedy_crossing_edge(self) -> None:
        old_a_assets = {f"a-{index}" for index in range(10)}
        old_b_assets = {f"b-{index}" for index in range(10)}
        previous = resolve_plan_identities(
            plans_from_json(
                [
                    raw_plan("trip:old-a", old_a_assets),
                    raw_plan("trip:old-b", old_b_assets),
                ]
            ),
            [],
        )
        new_x = raw_plan(
            "trip:new-x",
            {f"a-{index}" for index in range(9)}
            | {f"b-{index}" for index in range(6)},
        )
        new_y = raw_plan(
            "trip:new-y", {f"a-{index}" for index in range(5)}
        )

        resolved = resolve_plan_identities(
            plans_from_json([new_x, new_y]), previous
        )
        identities = {
            plan.source_plan_id: plan.logical_id for plan in resolved
        }
        previous_identities = {
            plan.source_plan_id: plan.logical_id for plan in previous
        }

        # Greedy takes new-x -> old-a and strands new-y. The globally optimal
        # crossing assignment retains both identities with greater total overlap.
        self.assertEqual(identities["trip:new-x"], previous_identities["trip:old-b"])
        self.assertEqual(identities["trip:new-y"], previous_identities["trip:old-a"])

        reordered = resolve_plan_identities(
            plans_from_json([new_y, new_x]), list(reversed(previous))
        )
        self.assertEqual(
            identities,
            {plan.source_plan_id: plan.logical_id for plan in reordered},
        )

    def test_monthly_plan_identity_is_stable_across_source_ids(self) -> None:
        first = resolve_plan_identities(
            plans_from_json(
                [
                    raw_plan(
                        "monthly-family:first",
                        {"a", "b"},
                        kind="monthly-family",
                        month="2030-01",
                    )
                ]
            ),
            [],
        )
        second = resolve_plan_identities(
            plans_from_json(
                [
                    raw_plan(
                        "monthly-family:regenerated",
                        {"b", "c"},
                        kind="monthly-family",
                        month="2030-01",
                    )
                ]
            ),
            first,
        )

        self.assertEqual(first[0].logical_id, "monthly-family:2030-01")
        self.assertEqual(second[0].logical_id, first[0].logical_id)

    def test_monthly_plan_requires_a_nonempty_month(self) -> None:
        with self.assertRaisesRegex(ValueError, "YYYY-MM"):
            plans_from_json(
                [
                    raw_plan(
                        "monthly-family:missing-month",
                        {"a"},
                        kind="monthly-family",
                        month="   ",
                    )
                ]
            )

    def test_monthly_plan_rejects_an_invalid_calendar_month(self) -> None:
        with self.assertRaisesRegex(ValueError, "YYYY-MM"):
            plans_from_json(
                [
                    raw_plan(
                        "monthly-family:invalid-month",
                        {"a"},
                        kind="monthly-family",
                        month="2030-13",
                    )
                ]
            )

    def test_trip_requires_a_valid_ordered_window(self) -> None:
        for window_start, window_end in (
            ("", "2030-01-10T00:00:00Z"),
            ("not-a-date", "2030-01-10T00:00:00Z"),
            ("2030-01-10T00:00:00Z", ""),
            ("2030-01-10T00:00:00Z", "2030-01-01T00:00:00Z"),
        ):
            with self.subTest(start=window_start, end=window_end):
                with self.assertRaisesRegex(ValueError, "window"):
                    plans_from_json(
                        [
                            raw_plan(
                                "trip:bad-window",
                                {"a"},
                                window_start=window_start,
                                window_end=window_end,
                            )
                        ]
                    )

    def test_duplicate_source_plan_ids_are_rejected(self) -> None:
        with self.assertRaisesRegex(AmbiguousPlanIdentity, "source plan IDs"):
            plans_from_json(
                [raw_plan("trip:duplicate", {"a"}), raw_plan("trip:duplicate", {"b"})]
            )

    def test_identical_unmatched_trip_hashes_are_rejected(self) -> None:
        identical = plans_from_json(
            [
                raw_plan("trip:first", {"a", "b"}),
                raw_plan("trip:second", {"a", "b"}),
            ]
        )

        with self.assertRaisesRegex(
            AmbiguousPlanIdentity, "resolved logical plan IDs"
        ):
            resolve_plan_identities(identical, [])

    def test_duplicate_monthly_logical_ids_are_rejected(self) -> None:
        duplicate_month = plans_from_json(
            [
                raw_plan(
                    "monthly-family:first",
                    {"a"},
                    kind="monthly-family",
                    month="2030-01",
                ),
                raw_plan(
                    "monthly-family:second",
                    {"b"},
                    kind="monthly-family",
                    month="2030-01",
                ),
            ]
        )

        with self.assertRaisesRegex(
            AmbiguousPlanIdentity, "resolved logical plan IDs"
        ):
            resolve_plan_identities(duplicate_month, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
