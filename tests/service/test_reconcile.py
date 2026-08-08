#!/usr/bin/env python3
"""Contract tests for safe and idempotent Immich album reconciliation."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Iterable


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

from albumai_service.config import ReconcileConfig  # noqa: E402
from albumai_service.controller_state import (  # noqa: E402
    ControllerState,
    LogicalPlanRecord,
    ManagedAlbumRecord,
)
from albumai_service.immich import ImmichApiError  # noqa: E402
from albumai_service.reconcile import (  # noqa: E402
    AlbumReconciler,
    compute_membership_diff,
)


class FakeImmichClient:
    """In-memory fake that records every remote mutation."""

    def __init__(self) -> None:
        self.albums: dict[str, dict] = {}
        self.memberships: dict[str, set[str]] = {}
        self.create_calls: list[tuple[str, str]] = []
        self.add_calls: list[tuple[str, frozenset[str]]] = []
        self.remove_calls: list[tuple[str, frozenset[str]]] = []
        self.missing_album_ids: set[str] = set()

    @property
    def remote_write_count(self) -> int:
        return len(self.create_calls) + len(self.add_calls) + len(self.remove_calls)

    def list_owned_albums(self) -> list[dict]:
        return [dict(album) for album in self.albums.values()]

    def get_album(self, album_id: str) -> dict:
        if album_id in self.missing_album_ids or album_id not in self.albums:
            raise ImmichApiError("album not found", status=404)
        return dict(self.albums[album_id])

    def get_album_asset_ids(self, album_id: str) -> set[str]:
        return set(self.memberships.get(album_id, set()))

    def create_album(self, name: str, description: str) -> dict:
        self.create_calls.append((name, description))
        album_id = f"album-{len(self.create_calls)}"
        album = {"id": album_id, "albumName": name, "description": description}
        self.albums[album_id] = album
        self.memberships[album_id] = set()
        return dict(album)

    def add_album_assets(self, album_id: str, asset_ids: Iterable[str]) -> list:
        batch = frozenset(asset_ids)
        self.add_calls.append((album_id, batch))
        self.memberships.setdefault(album_id, set()).update(batch)
        return [{"id": asset_id, "success": True} for asset_id in sorted(batch)]

    def remove_album_assets(self, album_id: str, asset_ids: Iterable[str]) -> list:
        batch = frozenset(asset_ids)
        self.remove_calls.append((album_id, batch))
        self.memberships.setdefault(album_id, set()).difference_update(batch)
        return [{"id": asset_id, "success": True} for asset_id in sorted(batch)]


def plan(asset_ids: set[str], logical_id: str = "trip:logical-1") -> LogicalPlanRecord:
    return LogicalPlanRecord(
        logical_id=logical_id,
        kind="trip",
        source_plan_id="trip:source-1",
        name="Managed trip",
        window_start="2030-01-01T00:00:00Z",
        window_end="2030-01-03T00:00:00Z",
        membership=frozenset(asset_ids),
        plan={"planId": "trip:source-1"},
    )


def config(
    mode: str,
    *,
    add_batch_size: int = 2,
    remove_batch_size: int = 2,
    maximum_removals_per_run: int = 100,
    maximum_removal_fraction: float = 1.0,
) -> ReconcileConfig:
    return ReconcileConfig(
        mode=mode,
        marker_prefix="AlbumAI managed:v1",
        add_batch_size=add_batch_size,
        remove_batch_size=remove_batch_size,
        maximum_removals_per_run=maximum_removals_per_run,
        maximum_removal_fraction=maximum_removal_fraction,
    )


class ReconcileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="immich-albumai-reconcile-"
        )
        database_path = Path(self.temporary_directory.name) / "controller.sqlite3"
        self.state = ControllerState(database_path)
        self.client = FakeImmichClient()
        self.server = "server-a"

    def tearDown(self) -> None:
        self.state.close()
        self.temporary_directory.cleanup()

    def bind_album(
        self, logical_id: str, album_id: str, members: set[str]
    ) -> None:
        marker = f"[AlbumAI managed:v1; logicalId={logical_id}]"
        self.client.albums[album_id] = {
            "id": album_id,
            "albumName": "Existing album",
            "description": f"Managed by test\n{marker}",
        }
        self.client.memberships[album_id] = set(members)
        self.state.bind_managed_album(
            self.server,
            ManagedAlbumRecord(logical_id, album_id, marker),
        )

    def test_membership_diff_preserves_user_added_assets(self) -> None:
        diff = compute_membership_diff(
            desired={"keep", "new"},
            current={"keep", "tracked-old", "user-added"},
            tracked={"keep", "tracked-old"},
        )

        self.assertEqual(diff.to_add, frozenset({"new"}))
        self.assertEqual(diff.to_remove, frozenset({"tracked-old"}))
        self.assertEqual(diff.preserved_user_assets, frozenset({"user-added"}))

    def test_dry_run_performs_no_remote_writes(self) -> None:
        reconciler = AlbumReconciler(
            self.client, self.state, self.server, config("dry-run")
        )

        result = reconciler.reconcile(plan({"a", "b"}))

        self.assertEqual(result.status, "dry-run-create")
        self.assertEqual(result.planned_additions, 2)
        self.assertEqual(result.planned_removals, 0)
        self.assertEqual(self.client.remote_write_count, 0)

    def test_add_only_is_idempotent_and_uses_bounded_batches(self) -> None:
        desired = {"a", "b", "c", "d", "e"}
        reconciler = AlbumReconciler(
            self.client,
            self.state,
            self.server,
            config("add-only", add_batch_size=2),
        )

        first = reconciler.reconcile(plan(desired))
        second = reconciler.reconcile(plan(desired))

        self.assertEqual(first.status, "applied")
        self.assertEqual(first.added, 5)
        self.assertEqual(second.status, "applied")
        self.assertEqual(second.added, 0)
        self.assertEqual(len(self.client.create_calls), 1)
        self.assertEqual([len(batch) for _album, batch in self.client.add_calls], [2, 2, 1])
        self.assertEqual(
            set().union(*(set(batch) for _album, batch in self.client.add_calls)),
            desired,
        )
        self.assertEqual(
            self.state.tracked_assets(self.server, "trip:logical-1"), desired
        )

    def test_managed_sync_removes_only_tracked_assets(self) -> None:
        logical_id = "trip:logical-1"
        self.bind_album(
            logical_id,
            "album-existing",
            {"keep", "tracked-old", "user-added"},
        )
        self.state.mark_assets_added(
            self.server, logical_id, {"keep", "tracked-old"}
        )
        reconciler = AlbumReconciler(
            self.client, self.state, self.server, config("managed-sync")
        )

        result = reconciler.reconcile(plan({"keep"}, logical_id))

        self.assertEqual(result.status, "applied")
        self.assertEqual(result.removed, 1)
        self.assertEqual(
            self.client.remove_calls,
            [("album-existing", frozenset({"tracked-old"}))],
        )
        self.assertEqual(
            self.client.memberships["album-existing"], {"keep", "user-added"}
        )
        self.assertEqual(
            self.state.tracked_assets(self.server, logical_id), {"keep"}
        )

    def test_interrupted_add_is_recovered_without_duplicate_remote_write(self) -> None:
        logical_id = "trip:logical-1"
        self.bind_album(logical_id, "album-existing", {"added-before-crash"})
        self.state.journal(
            self.server,
            logical_id,
            "add",
            {"added-before-crash"},
            "attempting",
            "2030-01-01T00:00:00Z",
        )
        reconciler = AlbumReconciler(
            self.client, self.state, self.server, config("add-only")
        )

        result = reconciler.reconcile(
            plan({"added-before-crash"}, logical_id)
        )

        self.assertEqual(result.status, "applied")
        self.assertEqual(result.added, 0)
        self.assertEqual(self.client.add_calls, [])
        self.assertEqual(
            self.state.tracked_assets(self.server, logical_id),
            {"added-before-crash"},
        )
        self.assertEqual(
            self.state.pending_attempt_assets(self.server, logical_id, "add"),
            set(),
        )

    def test_interrupted_remove_is_resolved_per_asset_before_diff(self) -> None:
        logical_id = "trip:logical-1"
        self.bind_album(
            logical_id,
            "album-existing",
            {"keep", "still-present"},
        )
        self.state.mark_assets_added(
            self.server,
            logical_id,
            {"keep", "removed-before-crash", "still-present"},
        )
        self.state.journal(
            self.server,
            logical_id,
            "remove",
            {"removed-before-crash", "still-present"},
            "attempting",
            "2030-01-01T00:00:00Z",
        )
        reconciler = AlbumReconciler(
            self.client, self.state, self.server, config("managed-sync")
        )

        snapshot = reconciler.inspect(plan({"keep"}, logical_id))

        self.assertEqual(
            snapshot.tracked,
            frozenset({"keep", "still-present"}),
        )
        self.assertEqual(
            snapshot.diff.to_remove,
            frozenset({"still-present"}),
        )
        self.assertEqual(
            self.state.pending_attempt_assets(
                self.server, logical_id, "remove"
            ),
            set(),
        )
        self.assertEqual(self.client.remove_calls, [])

    def test_user_removal_untracks_asset_and_later_readd_is_preserved(self) -> None:
        logical_id = "trip:logical-1"
        self.bind_album(logical_id, "album-existing", {"keep", "old"})
        self.state.mark_assets_added(
            self.server, logical_id, {"keep", "old"}
        )
        reconciler = AlbumReconciler(
            self.client, self.state, self.server, config("managed-sync")
        )

        # The asset is no longer desired and the user removes it before the
        # controller's next reconciliation pass.
        self.client.memberships["album-existing"].remove("old")
        first = reconciler.reconcile(plan({"keep"}, logical_id))

        self.assertEqual(first.status, "applied")
        self.assertEqual(
            self.state.tracked_assets(self.server, logical_id), {"keep"}
        )
        self.assertEqual(self.client.remove_calls, [])

        # A later manual re-add is user-owned because AlbumAI relinquished its
        # tracking record when it observed the remote removal.
        self.client.memberships["album-existing"].add("old")
        second = reconciler.reconcile(plan({"keep"}, logical_id))

        self.assertEqual(second.status, "applied")
        self.assertEqual(second.removed, 0)
        self.assertEqual(self.client.remove_calls, [])
        self.assertEqual(
            self.client.memberships["album-existing"], {"keep", "old"}
        )
        self.assertEqual(
            self.state.tracked_assets(self.server, logical_id), {"keep"}
        )

    def test_verified_relocation_bypasses_fraction_but_not_absolute_limit(self) -> None:
        first_logical_id = "trip:relocated-within-limit"
        first_assets = {"move-a", "move-b"}
        self.bind_album(first_logical_id, "album-first", first_assets)
        self.state.mark_assets_added(
            self.server, first_logical_id, first_assets
        )
        within_limit = AlbumReconciler(
            self.client,
            self.state,
            self.server,
            config(
                "managed-sync",
                maximum_removals_per_run=2,
                maximum_removal_fraction=0.0,
            ),
        )

        applied = within_limit.reconcile(
            plan(set(), first_logical_id),
            verified_relocations=first_assets,
        )

        self.assertEqual(applied.status, "applied")
        self.assertEqual(applied.removed, 2)
        self.assertEqual(self.client.memberships["album-first"], set())

        second_logical_id = "trip:relocated-over-limit"
        second_assets = {"move-c", "move-d"}
        self.bind_album(second_logical_id, "album-second", second_assets)
        self.state.mark_assets_added(
            self.server, second_logical_id, second_assets
        )
        over_limit = AlbumReconciler(
            self.client,
            self.state,
            self.server,
            config(
                "managed-sync",
                maximum_removals_per_run=1,
                maximum_removal_fraction=0.0,
            ),
        )

        blocked = over_limit.reconcile(
            plan(set(), second_logical_id),
            verified_relocations=second_assets,
        )

        self.assertEqual(blocked.status, "removal-safety-stop")
        self.assertEqual(blocked.planned_removals, 2)
        self.assertEqual(
            self.client.memberships["album-second"], second_assets
        )
        self.assertEqual(
            self.client.remove_calls,
            [("album-first", frozenset(first_assets))],
        )

    def test_removal_limit_stops_removals_after_safe_additions(self) -> None:
        logical_id = "trip:logical-1"
        old_assets = {"old-a", "old-b", "old-c"}
        self.bind_album(logical_id, "album-existing", old_assets)
        self.state.mark_assets_added(self.server, logical_id, old_assets)
        reconciler = AlbumReconciler(
            self.client,
            self.state,
            self.server,
            config(
                "managed-sync",
                maximum_removals_per_run=1,
                maximum_removal_fraction=1.0,
            ),
        )

        result = reconciler.reconcile(plan({"new-a", "new-b"}, logical_id))

        self.assertEqual(result.status, "removal-safety-stop")
        self.assertEqual(result.added, 2)
        self.assertEqual(result.planned_additions, 2)
        self.assertEqual(result.planned_removals, 3)
        self.assertEqual(self.client.remove_calls, [])
        self.assertEqual(
            self.client.memberships["album-existing"],
            old_assets | {"new-a", "new-b"},
        )

    def test_missing_mapped_album_blocks_without_creating_duplicate(self) -> None:
        logical_id = "trip:logical-1"
        self.state.bind_managed_album(
            self.server,
            ManagedAlbumRecord(logical_id, "album-missing", "managed-marker"),
        )
        self.client.missing_album_ids.add("album-missing")
        reconciler = AlbumReconciler(
            self.client, self.state, self.server, config("add-only")
        )

        result = reconciler.reconcile(plan({"a"}, logical_id))

        self.assertEqual(result.status, "blocked")
        self.assertIn("refusing to create a duplicate", result.detail or "")
        self.assertEqual(self.client.remote_write_count, 0)

    def test_mapped_album_without_exact_marker_fails_closed(self) -> None:
        logical_id = "trip:logical-1"
        self.bind_album(logical_id, "album-existing", {"keep"})
        self.client.albums["album-existing"]["description"] = (
            "The user removed the ownership marker"
        )
        reconciler = AlbumReconciler(
            self.client, self.state, self.server, config("managed-sync")
        )

        result = reconciler.reconcile(plan(set(), logical_id))

        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.album_id, "album-existing")
        self.assertIn("exact management marker", result.detail or "")
        self.assertEqual(self.client.remove_calls, [])
        self.assertEqual(self.client.memberships["album-existing"], {"keep"})

    def test_corrupt_persisted_marker_fails_closed(self) -> None:
        logical_id = "trip:logical-1"
        self.bind_album(logical_id, "album-existing", {"keep"})
        self.state.bind_managed_album(
            self.server,
            ManagedAlbumRecord(logical_id, "album-existing", "corrupt-marker"),
        )
        reconciler = AlbumReconciler(
            self.client, self.state, self.server, config("managed-sync")
        )

        result = reconciler.reconcile(plan(set(), logical_id))

        self.assertEqual(result.status, "blocked")
        self.assertIn("unexpected management marker", result.detail or "")
        self.assertEqual(self.client.remove_calls, [])

    def test_unexpected_known_album_owner_fails_closed(self) -> None:
        class OwnerAwareClient(FakeImmichClient):
            def get_current_user(self) -> dict:
                return {"id": "expected-owner"}

        logical_id = "trip:logical-1"
        client = OwnerAwareClient()
        marker = f"[AlbumAI managed:v1; logicalId={logical_id}]"
        client.albums["album-existing"] = {
            "id": "album-existing",
            "albumName": "Existing album",
            "description": f"Managed by test\n{marker}",
            "ownerId": "different-owner",
        }
        client.memberships["album-existing"] = {"keep"}
        self.state.bind_managed_album(
            self.server,
            ManagedAlbumRecord(
                logical_id, "album-existing", marker
            ),
        )
        reconciler = AlbumReconciler(
            client, self.state, self.server, config("managed-sync")
        )

        result = reconciler.reconcile(plan(set(), logical_id))

        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.album_id, "album-existing")
        self.assertIn("expected Immich user", result.detail or "")
        self.assertEqual(client.remove_calls, [])

    def test_partial_add_failure_preserves_album_and_counters(self) -> None:
        class PartialAddClient(FakeImmichClient):
            def add_album_assets(
                self, album_id: str, asset_ids: Iterable[str]
            ) -> list:
                batch = frozenset(asset_ids)
                self.add_calls.append((album_id, batch))
                first = sorted(batch)[0]
                self.memberships.setdefault(album_id, set()).add(first)
                return [{"id": first, "success": True}]

        client = PartialAddClient()
        reconciler = AlbumReconciler(
            client, self.state, self.server, config("add-only", add_batch_size=2)
        )

        result = reconciler.reconcile(plan({"a", "b"}))

        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.album_id, "album-1")
        self.assertEqual(result.added, 1)
        self.assertEqual(result.planned_additions, 2)
        self.assertEqual(result.removed, 0)
        self.assertEqual(result.planned_removals, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
