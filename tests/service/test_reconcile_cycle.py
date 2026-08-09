#!/usr/bin/env python3
"""Integration tests for destination-first, cycle-wide reconciliation safety."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Iterable


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

from albumai_service.app import AlbumAiService  # noqa: E402
from albumai_service.controller_state import (  # noqa: E402
    ControllerState,
    LogicalPlanRecord,
    ManagedAlbumRecord,
)
from tests.service.test_reconcile import (  # noqa: E402
    FakeImmichClient,
    config,
    plan,
)


class OrderedImmichClient(FakeImmichClient):
    def __init__(self) -> None:
        super().__init__()
        self.mutations: list[tuple[str, str, frozenset[str]]] = []
        self.fail_add_for: set[str] = set()

    def add_album_assets(self, album_id: str, asset_ids: Iterable[str]) -> list:
        batch = frozenset(asset_ids)
        self.mutations.append(("add", album_id, batch))
        if album_id in self.fail_add_for:
            self.add_calls.append((album_id, batch))
            raise RuntimeError("simulated destination write failure")
        return super().add_album_assets(album_id, batch)

    def remove_album_assets(self, album_id: str, asset_ids: Iterable[str]) -> list:
        batch = frozenset(asset_ids)
        self.mutations.append(("remove", album_id, batch))
        return super().remove_album_assets(album_id, batch)


class DestinationFirstCycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="immich-albumai-cycle-"
        )
        self.state = ControllerState(
            Path(self.temporary_directory.name) / "controller.sqlite3"
        )
        self.client = OrderedImmichClient()
        self.server = "server-a"

    def tearDown(self) -> None:
        self.state.close()
        self.temporary_directory.cleanup()

    def bind_album(
        self,
        logical_id: str,
        album_id: str,
        members: set[str],
        *,
        tracked: set[str] | None = None,
    ) -> None:
        marker = f"[AlbumAI managed:v1; logicalId={logical_id}]"
        self.client.albums[album_id] = {
            "id": album_id,
            "albumName": logical_id,
            "description": f"Managed by test\n{marker}",
            "ownerId": self.client.current_user_id,
            "albumUsers": [
                {
                    "role": "owner",
                    "user": {"id": self.client.current_user_id},
                }
            ],
        }
        self.client.memberships[album_id] = set(members)
        self.state.bind_managed_album(
            self.server,
            ManagedAlbumRecord(logical_id, album_id, marker),
        )
        self.state.mark_assets_added(
            self.server,
            logical_id,
            set(members if tracked is None else tracked),
        )

    def service(
        self,
        *,
        mode: str = "managed-sync",
        maximum_removals: int = 100,
        maximum_removal_fraction: float = 0.0,
    ) -> AlbumAiService:
        service = AlbumAiService.__new__(AlbumAiService)
        service.client = self.client
        service.controller_state = self.state
        service.config = SimpleNamespace(
            reconcile=config(
                mode,
                maximum_removals_per_run=maximum_removals,
                maximum_removal_fraction=maximum_removal_fraction,
            )
        )
        return service

    def test_source_listed_before_destination_is_removed_only_after_add(self) -> None:
        source = plan({"stay"}, "trip:source")
        destination = plan({"move"}, "trip:destination")
        self.bind_album(
            source.logical_id,
            "album-source",
            {"stay", "move"},
        )
        self.bind_album(destination.logical_id, "album-destination", set())

        results = self.service()._reconcile_cycle(
            self.server, [source, destination], [source, destination]
        )

        self.assertEqual(
            self.client.mutations,
            [
                ("add", "album-destination", frozenset({"move"})),
                ("remove", "album-source", frozenset({"move"})),
            ],
        )
        self.assertEqual(self.client.memberships["album-source"], {"stay"})
        self.assertEqual(
            self.client.memberships["album-destination"], {"move"}
        )
        by_id = {result.logical_id: result for result in results}
        self.assertEqual(by_id[source.logical_id].status, "applied")
        self.assertEqual(by_id[source.logical_id].removed, 1)

    def test_destination_add_failure_preserves_source_membership(self) -> None:
        source = plan({"stay"}, "trip:source")
        destination = plan({"move"}, "trip:destination")
        self.bind_album(
            source.logical_id,
            "album-source",
            {"stay", "move"},
        )
        self.bind_album(destination.logical_id, "album-destination", set())
        self.client.fail_add_for.add("album-destination")

        results = self.service()._reconcile_cycle(
            self.server, [source, destination], [source, destination]
        )

        self.assertEqual(self.client.remove_calls, [])
        self.assertEqual(
            self.client.memberships["album-source"], {"stay", "move"}
        )
        by_id = {result.logical_id: result for result in results}
        self.assertEqual(by_id[destination.logical_id].status, "blocked")
        self.assertEqual(by_id[destination.logical_id].album_id, "album-destination")
        self.assertEqual(by_id[destination.logical_id].planned_additions, 1)
        self.assertEqual(by_id[source.logical_id].status, "blocked")
        self.assertIn(
            "not verified in a destination",
            by_id[source.logical_id].detail or "",
        )

    def test_global_removal_cap_stops_all_sources_after_safe_additions(self) -> None:
        first = plan({"keep-a"}, "trip:source-a")
        second = plan({"keep-b"}, "trip:source-b")
        destination = plan({"move-a", "move-b"}, "trip:destination")
        self.bind_album(
            first.logical_id,
            "album-source-a",
            {"keep-a", "move-a"},
        )
        self.bind_album(
            second.logical_id,
            "album-source-b",
            {"keep-b", "move-b"},
        )
        self.bind_album(destination.logical_id, "album-destination", set())

        results = self.service(maximum_removals=1)._reconcile_cycle(
            self.server,
            [first, second, destination],
            [first, second, destination],
        )

        self.assertEqual(self.client.remove_calls, [])
        self.assertEqual(
            self.client.memberships["album-destination"],
            {"move-a", "move-b"},
        )
        self.assertIn("move-a", self.client.memberships["album-source-a"])
        self.assertIn("move-b", self.client.memberships["album-source-b"])
        by_id = {result.logical_id: result for result in results}
        self.assertEqual(by_id[first.logical_id].status, "removal-safety-stop")
        self.assertEqual(by_id[second.logical_id].status, "removal-safety-stop")
        self.assertIn("global limit", by_id[first.logical_id].detail or "")

    def test_dry_run_retirement_survives_until_managed_sync(self) -> None:
        old = plan({"move"}, "trip:old")
        destination = plan({"move"}, "trip:destination")
        self.bind_album(old.logical_id, "album-old", {"move"})
        self.bind_album(destination.logical_id, "album-destination", set())
        self.state.replace_reconciled_plans(self.server, [old])

        dry_run = self.service(mode="dry-run")
        dry_results = dry_run._reconcile_cycle(self.server, [], [old])
        self.assertFalse(
            dry_run._promote_reconciled_baseline(
                self.server, [], dry_results
            )
        )
        self.assertEqual(
            self.state.list_reconciled_plans(self.server), [old]
        )

        managed = self.service(mode="managed-sync")
        previous = self.state.list_reconciled_plans(self.server)
        results = managed._reconcile_cycle(
            self.server, [destination], previous
        )

        self.assertEqual(self.client.memberships["album-old"], set())
        self.assertEqual(
            self.client.memberships["album-destination"], {"move"}
        )
        self.assertTrue(
            managed._promote_reconciled_baseline(
                self.server, [destination], results
            )
        )
        self.assertEqual(
            self.state.list_reconciled_plans(self.server), [destination]
        )

    def test_unpromoted_additions_never_dilute_fraction_on_later_cycle(self) -> None:
        old_assets = {f"old-{index}" for index in range(10)}
        new_assets = {f"new-{index}" for index in range(100)}
        baseline = plan(old_assets, "trip:source")
        current = plan(new_assets, "trip:source")
        self.bind_album(
            current.logical_id,
            "album-source",
            old_assets,
        )
        self.state.replace_reconciled_plans(self.server, [baseline])
        service = self.service(
            maximum_removals=200,
            maximum_removal_fraction=0.25,
        )

        first = service._reconcile_cycle(
            self.server, [current], [baseline]
        )

        self.assertEqual(first[0].status, "removal-safety-stop")
        self.assertEqual(first[0].added, 100)
        self.assertEqual(self.client.remove_calls, [])
        self.assertFalse(
            service._promote_reconciled_baseline(
                self.server, [current], first
            )
        )

        # A later unrelated planning run sees phase-1 additions as remote and
        # tracked, but the denominator still comes from the last successful
        # managed-sync baseline (10), not all 110 current members.
        second = service._reconcile_cycle(
            self.server, [current], [baseline]
        )

        self.assertEqual(second[0].status, "removal-safety-stop")
        self.assertEqual(second[0].added, 0)
        self.assertEqual(second[0].planned_removals, 10)
        self.assertEqual(self.client.remove_calls, [])
        self.assertEqual(
            self.client.memberships["album-source"],
            old_assets | new_assets,
        )

    def test_retired_baseline_survives_until_later_asset_relocation(self) -> None:
        old = plan({"move-now", "move-later"}, "trip:old")
        destination_first = plan({"move-now"}, "trip:destination")
        destination_later = plan(
            {"move-now", "move-later"}, "trip:destination"
        )
        self.bind_album(
            old.logical_id,
            "album-old",
            {"move-now", "move-later"},
        )
        self.bind_album(
            destination_first.logical_id,
            "album-destination",
            set(),
        )
        self.state.replace_reconciled_plans(self.server, [old])
        service = self.service(maximum_removals=10)

        first = service._reconcile_cycle(
            self.server, [destination_first], [old]
        )
        self.assertTrue(
            service._promote_reconciled_baseline(
                self.server, [destination_first], first
            )
        )
        self.assertEqual(
            self.client.memberships["album-old"], {"move-later"}
        )
        retained = {
            item.logical_id: item
            for item in self.state.list_reconciled_plans(self.server)
        }
        self.assertEqual(retained[old.logical_id].membership, {"move-later"})

        second_previous = self.state.list_reconciled_plans(self.server)
        second = service._reconcile_cycle(
            self.server, [destination_first], second_previous
        )
        self.assertTrue(
            service._promote_reconciled_baseline(
                self.server, [destination_first], second
            )
        )
        self.assertEqual(
            self.client.memberships["album-old"], {"move-later"}
        )

        third_previous = self.state.list_reconciled_plans(self.server)
        third = service._reconcile_cycle(
            self.server, [destination_later], third_previous
        )
        self.assertTrue(
            service._promote_reconciled_baseline(
                self.server, [destination_later], third
            )
        )
        self.assertEqual(self.client.memberships["album-old"], set())
        self.assertEqual(
            self.client.memberships["album-destination"],
            {"move-now", "move-later"},
        )
        final_ids = {
            item.logical_id
            for item in self.state.list_reconciled_plans(self.server)
        }
        self.assertNotIn(old.logical_id, final_ids)
    def test_add_only_retirement_survives_until_managed_sync(self) -> None:
        old = plan({"move"}, "trip:old")
        destination = plan({"move"}, "trip:destination")
        self.bind_album(old.logical_id, "album-old", {"move"})
        self.bind_album(destination.logical_id, "album-destination", set())

        add_only = self.service(mode="add-only")
        first_results = add_only._reconcile_cycle(self.server, [old], [])
        self.assertTrue(
            add_only._promote_reconciled_baseline(
                self.server, [old], first_results
            )
        )
        retired_results = add_only._reconcile_cycle(self.server, [], [old])
        self.assertTrue(
            add_only._promote_reconciled_baseline(
                self.server, [], retired_results
            )
        )
        self.assertEqual(
            self.state.list_reconciled_plans(self.server), [old]
        )

        managed = self.service(mode="managed-sync")
        previous = self.state.list_reconciled_plans(self.server)
        results = managed._reconcile_cycle(
            self.server, [destination], previous
        )

        self.assertEqual(self.client.memberships["album-old"], set())
        self.assertEqual(
            self.client.memberships["album-destination"], {"move"}
        )
        self.assertTrue(
            managed._promote_reconciled_baseline(
                self.server, [destination], results
            )
        )

    def test_add_only_keeps_unremoved_members_in_cleanup_baseline(self) -> None:
        original = plan({"keep", "move"}, "trip:old")
        narrowed = plan({"keep"}, "trip:old")
        destination = plan({"move"}, "trip:destination")
        self.bind_album(
            original.logical_id,
            "album-old",
            {"keep", "move"},
        )
        self.bind_album(destination.logical_id, "album-destination", set())
        add_only = self.service(mode="add-only")

        narrowed_results = add_only._reconcile_cycle(
            self.server, [narrowed], [original]
        )
        self.assertTrue(
            add_only._promote_reconciled_baseline(
                self.server, [narrowed], narrowed_results
            )
        )
        retained = self.state.list_reconciled_plans(self.server)
        self.assertEqual(retained[0].membership, {"keep", "move"})

        retired_results = add_only._reconcile_cycle(
            self.server, [], retained
        )
        self.assertTrue(
            add_only._promote_reconciled_baseline(
                self.server, [], retired_results
            )
        )

        managed = self.service(mode="managed-sync")
        previous = self.state.list_reconciled_plans(self.server)
        results = managed._reconcile_cycle(
            self.server, [destination], previous
        )

        self.assertEqual(
            self.client.memberships["album-old"], {"keep"}
        )
        self.assertEqual(
            self.client.memberships["album-destination"], {"move"}
        )
        self.assertTrue(
            managed._promote_reconciled_baseline(
                self.server, [destination], results
            )
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
