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
        self.current_user_id = "00000000-0000-4000-8000-000000000001"
        self.albums: dict[str, dict] = {}
        self.memberships: dict[str, set[str]] = {}
        self.create_calls: list[tuple[str, str]] = []
        self.create_album_user_calls: list[tuple[tuple[str, str], ...]] = []
        self.share_calls: list[tuple[str, tuple[tuple[str, str], ...]]] = []
        self.rename_calls: list[tuple[str, str]] = []
        self.add_calls: list[tuple[str, frozenset[str]]] = []
        self.remove_calls: list[tuple[str, frozenset[str]]] = []
        self.missing_album_ids: set[str] = set()

    @property
    def remote_write_count(self) -> int:
        return (
            len(self.create_calls)
            + len(self.share_calls)
            + len(self.rename_calls)
            + len(self.add_calls)
            + len(self.remove_calls)
        )

    def get_current_user(self) -> dict:
        return {"id": self.current_user_id}

    def list_owned_albums(self) -> list[dict]:
        return [dict(album) for album in self.albums.values()]

    def get_album(self, album_id: str) -> dict:
        if album_id in self.missing_album_ids or album_id not in self.albums:
            raise ImmichApiError("album not found", status=404)
        return dict(self.albums[album_id])

    def get_album_asset_ids(self, album_id: str) -> set[str]:
        return set(self.memberships.get(album_id, set()))

    def create_album(
        self,
        name: str,
        description: str,
        album_users: Iterable[dict[str, str]] | None = None,
    ) -> dict:
        self.create_calls.append((name, description))
        configured = tuple(
            (str(item["userId"]), str(item["role"]))
            for item in (album_users or ())
        )
        self.create_album_user_calls.append(configured)
        album_id = f"album-{len(self.create_calls)}"
        album = {
            "id": album_id,
            "albumName": name,
            "description": description,
            "ownerId": self.current_user_id,
            "albumUsers": [
                {
                    "role": "owner",
                    "user": {"id": self.current_user_id},
                },
                *[
                    {"role": role, "user": {"id": user_id}}
                    for user_id, role in configured
                ],
            ],
        }
        self.albums[album_id] = album
        self.memberships[album_id] = set()
        return dict(album)

    def add_album_users(
        self, album_id: str, album_users: Iterable[dict[str, str]]
    ) -> dict:
        configured = tuple(
            (str(item["userId"]), str(item["role"]))
            for item in album_users
        )
        self.share_calls.append((album_id, configured))
        album = self.albums[album_id]
        current = {
            str(item["user"]["id"])
            for item in album.get("albumUsers", [])
            if isinstance(item, dict)
            and isinstance(item.get("user"), dict)
            and item["user"].get("id")
        }
        for user_id, role in configured:
            if user_id not in current:
                album.setdefault("albumUsers", []).append(
                    {"role": role, "user": {"id": user_id}}
                )
        return dict(album)

    def update_album_name(self, album_id: str, name: str) -> dict:
        self.rename_calls.append((album_id, name))
        self.albums[album_id]["albumName"] = name
        return dict(self.albums[album_id])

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


def plan(
    asset_ids: set[str],
    logical_id: str = "trip:logical-1",
    *,
    name: str = "Managed trip",
) -> LogicalPlanRecord:
    return LogicalPlanRecord(
        logical_id=logical_id,
        kind="trip",
        source_plan_id="trip:source-1",
        name=name,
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
    share_with_user_ids: tuple[str, ...] = (),
    shared_user_role: str = "viewer",
) -> ReconcileConfig:
    return ReconcileConfig(
        mode=mode,
        marker_prefix="AlbumAI managed:v1",
        add_batch_size=add_batch_size,
        remove_batch_size=remove_batch_size,
        maximum_removals_per_run=maximum_removals_per_run,
        maximum_removal_fraction=maximum_removal_fraction,
        share_with_user_ids=share_with_user_ids,
        shared_user_role=shared_user_role,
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

    def remember_generated_name(
        self, logical_id: str, name: str, members: set[str]
    ) -> None:
        self.state.replace_reconciled_plans(
            self.server,
            [
                LogicalPlanRecord(
                    logical_id=logical_id,
                    kind="trip",
                    source_plan_id=logical_id,
                    name=name,
                    window_start="2030-01-01T00:00:00Z",
                    window_end=None,
                    membership=frozenset(members),
                    plan={"planId": logical_id},
                )
            ],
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

    def test_dry_run_reports_shares_without_remote_writes(self) -> None:
        recipient = "00000000-0000-4000-8000-000000000002"
        reconciler = AlbumReconciler(
            self.client,
            self.state,
            self.server,
            config("dry-run", share_with_user_ids=(recipient,)),
        )

        result = reconciler.reconcile(plan({"a"}))

        self.assertEqual(result.status, "dry-run-create")
        self.assertEqual(result.planned_shares, 1)
        self.assertEqual(result.shared, 0)
        self.assertEqual(self.client.remote_write_count, 0)

    def test_new_album_is_created_shared_and_repeat_is_idempotent(self) -> None:
        recipients = (
            "00000000-0000-4000-8000-000000000002",
            "00000000-0000-4000-8000-000000000003",
        )
        reconciler = AlbumReconciler(
            self.client,
            self.state,
            self.server,
            config(
                "add-only",
                share_with_user_ids=recipients,
                shared_user_role="viewer",
            ),
        )

        first = reconciler.reconcile(plan({"a"}))
        second = reconciler.reconcile(plan({"a"}))

        self.assertEqual(first.status, "applied")
        self.assertEqual(first.planned_shares, 2)
        self.assertEqual(first.shared, 2)
        self.assertEqual(second.planned_shares, 0)
        self.assertEqual(second.shared, 0)
        self.assertEqual(
            self.client.create_album_user_calls,
            [tuple((user_id, "viewer") for user_id in recipients)],
        )
        self.assertEqual(self.client.share_calls, [])

    def test_contributor_is_shared_as_editor_and_adds_its_own_asset(self) -> None:
        contributor_id = "00000000-0000-4000-8000-000000000002"
        contributor = FakeImmichClient()
        contributor.current_user_id = contributor_id
        contributor.albums = self.client.albums
        contributor.memberships = self.client.memberships
        reconciler = AlbumReconciler(
            self.client,
            self.state,
            self.server,
            config("add-only"),
            additional_album_users=(
                {"userId": contributor_id, "role": "editor"},
            ),
            asset_clients={
                "primary-asset": self.client,
                "contributor-asset": contributor,
            },
            addition_client_order=(self.client, contributor),
        )

        result = reconciler.reconcile(
            plan({"primary-asset", "contributor-asset"})
        )

        self.assertEqual(result.status, "applied")
        self.assertEqual(result.added, 2)
        self.assertEqual(result.shared, 1)
        self.assertEqual(
            self.client.create_album_user_calls,
            [((contributor_id, "editor"),)],
        )
        self.assertEqual(
            self.client.add_calls,
            [("album-1", frozenset({"primary-asset"}))],
        )
        self.assertEqual(
            contributor.add_calls,
            [("album-1", frozenset({"contributor-asset"}))],
        )
        self.assertEqual(
            self.client.memberships["album-1"],
            {"primary-asset", "contributor-asset"},
        )

    def test_existing_viewer_contributor_blocks_before_asset_addition(self) -> None:
        contributor_id = "00000000-0000-4000-8000-000000000002"
        contributor = FakeImmichClient()
        contributor.current_user_id = contributor_id
        contributor.albums = self.client.albums
        contributor.memberships = self.client.memberships
        self.bind_album("trip:logical-1", "album-existing", {"primary-asset"})
        self.client.albums["album-existing"]["albumUsers"].append(
            {"role": "viewer", "user": {"id": contributor_id}}
        )
        reconciler = AlbumReconciler(
            self.client,
            self.state,
            self.server,
            config("add-only"),
            additional_album_users=(
                {"userId": contributor_id, "role": "editor"},
            ),
            asset_clients={
                "primary-asset": self.client,
                "contributor-asset": contributor,
            },
            addition_client_order=(self.client, contributor),
        )

        result = reconciler.reconcile(
            plan({"primary-asset", "contributor-asset"})
        )

        self.assertEqual(result.status, "blocked")
        self.assertIn("Change its role to editor", result.detail or "")
        self.assertEqual(self.client.add_calls, [])
        self.assertEqual(contributor.add_calls, [])

    def test_existing_album_adds_only_missing_recipient_and_preserves_roles(self) -> None:
        logical_id = "trip:logical-1"
        existing = "00000000-0000-4000-8000-000000000002"
        missing = "00000000-0000-4000-8000-000000000003"
        manual = "00000000-0000-4000-8000-000000000004"
        self.bind_album(logical_id, "album-existing", {"a"})
        self.client.albums["album-existing"]["albumUsers"].extend(
            [
                {"role": "editor", "user": {"id": existing}},
                {"role": "editor", "user": {"id": manual}},
            ]
        )
        reconciler = AlbumReconciler(
            self.client,
            self.state,
            self.server,
            config(
                "add-only",
                share_with_user_ids=(existing, missing),
                shared_user_role="viewer",
            ),
        )

        first = reconciler.reconcile(plan({"a"}, logical_id))
        second = reconciler.reconcile(plan({"a"}, logical_id))

        self.assertEqual(first.planned_shares, 1)
        self.assertEqual(first.shared, 1)
        self.assertEqual(second.planned_shares, 0)
        self.assertEqual(
            self.client.share_calls,
            [("album-existing", ((missing, "viewer"),))],
        )
        roles = AlbumReconciler._album_user_roles(
            self.client.albums["album-existing"]
        )
        self.assertEqual(roles[existing], "editor")
        self.assertEqual(roles[manual], "editor")
        self.assertEqual(roles[missing], "viewer")

    def test_owner_recipient_blocks_before_album_creation(self) -> None:
        reconciler = AlbumReconciler(
            self.client,
            self.state,
            self.server,
            config(
                "add-only",
                share_with_user_ids=(self.client.current_user_id,),
            ),
        )

        result = reconciler.reconcile(plan({"a"}))

        self.assertEqual(result.status, "blocked")
        self.assertIn("API-key owner", result.detail or "")
        self.assertEqual(self.client.remote_write_count, 0)

    def test_legacy_draft_name_is_migrated_once(self) -> None:
        logical_id = "trip:logical-1"
        self.bind_album(logical_id, "album-existing", {"a"})
        self.client.albums["album-existing"]["albumName"] = (
            "AI draft - Family - 2030-01"
        )
        self.remember_generated_name(
            logical_id, "AI draft - Family - 2030-01", {"a"}
        )
        reconciler = AlbumReconciler(
            self.client, self.state, self.server, config("add-only")
        )

        first = reconciler.reconcile(plan({"a"}, logical_id))
        second = reconciler.reconcile(plan({"a"}, logical_id))

        self.assertEqual(first.planned_renames, 1)
        self.assertEqual(first.renamed, 1)
        self.assertEqual(second.planned_renames, 0)
        self.assertEqual(second.renamed, 0)
        self.assertEqual(
            self.client.rename_calls,
            [("album-existing", "Managed trip")],
        )

    def test_single_person_month_replaces_legacy_family_name(self) -> None:
        logical_id = "monthly-family:2009-03"
        old_name = "AI draft - Family - 2009-03"
        self.bind_album(logical_id, "album-existing", {"a"})
        self.client.albums["album-existing"]["albumName"] = old_name
        self.remember_generated_name(logical_id, old_name, {"a"})
        reconciler = AlbumReconciler(
            self.client, self.state, self.server, config("managed-sync")
        )

        result = reconciler.reconcile(
            plan(
                {"a"},
                logical_id,
                name="Alice - 2009-03",
            )
        )

        self.assertEqual(result.status, "applied")
        self.assertEqual(result.planned_renames, 1)
        self.assertEqual(result.renamed, 1)
        self.assertEqual(
            self.client.albums["album-existing"]["albumName"],
            "Alice - 2009-03",
        )

    def test_dry_run_reports_legacy_rename_without_mutation(self) -> None:
        logical_id = "trip:logical-1"
        self.bind_album(logical_id, "album-existing", {"a"})
        self.client.albums["album-existing"]["albumName"] = (
            "AI draft - Family - 2030-01"
        )
        self.remember_generated_name(
            logical_id, "AI draft - Family - 2030-01", {"a"}
        )
        reconciler = AlbumReconciler(
            self.client, self.state, self.server, config("dry-run")
        )

        result = reconciler.reconcile(plan({"a"}, logical_id))

        self.assertEqual(result.planned_renames, 1)
        self.assertEqual(result.renamed, 0)
        self.assertEqual(self.client.rename_calls, [])

    def test_legacy_rename_api_error_rechecks_confirmed_remote_name(self) -> None:
        class AppliedThenRaisedRenameClient(FakeImmichClient):
            def update_album_name(self, album_id: str, name: str) -> dict:
                super().update_album_name(album_id, name)
                raise RuntimeError("response was lost")

        client = AppliedThenRaisedRenameClient()
        logical_id = "trip:logical-1"
        marker = f"[AlbumAI managed:v1; logicalId={logical_id}]"
        client.albums["album-existing"] = {
            "id": "album-existing",
            "albumName": "AI draft - Family - 2030-01",
            "description": f"Managed by test\n{marker}",
            "ownerId": client.current_user_id,
            "albumUsers": [
                {"role": "owner", "user": {"id": client.current_user_id}}
            ],
        }
        client.memberships["album-existing"] = {"a"}
        self.state.bind_managed_album(
            self.server,
            ManagedAlbumRecord(logical_id, "album-existing", marker),
        )
        self.remember_generated_name(
            logical_id, "AI draft - Family - 2030-01", {"a"}
        )
        reconciler = AlbumReconciler(
            client, self.state, self.server, config("add-only")
        )

        result = reconciler.reconcile(plan({"a"}, logical_id))

        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.planned_renames, 1)
        self.assertEqual(result.renamed, 1)
        self.assertIn("remote state was re-read", result.detail or "")
        self.assertEqual(
            client.albums["album-existing"]["albumName"], "Managed trip"
        )

    def test_historical_legacy_name_migration_strips_only_prefix(self) -> None:
        logical_id = "month:2020-01"
        self.bind_album(logical_id, "album-existing", {"a"})
        self.client.albums["album-existing"]["albumName"] = (
            "AI draft - Family - 2020-01"
        )
        historical = LogicalPlanRecord(
            logical_id=logical_id,
            kind="monthly-family",
            source_plan_id=logical_id,
            name="AI draft - Family - 2020-01",
            window_start="2020-01-01",
            window_end=None,
            membership=frozenset({"a"}),
            plan={},
        )
        reconciler = AlbumReconciler(
            self.client, self.state, self.server, config("add-only")
        )

        result = reconciler.reconcile_legacy_name(historical)

        self.assertEqual(result.status, "applied")
        self.assertEqual(result.planned_renames, 1)
        self.assertEqual(result.renamed, 1)
        self.assertEqual(
            self.client.albums["album-existing"]["albumName"],
            "Family - 2020-01",
        )

    def test_nonlegacy_user_rename_is_preserved(self) -> None:
        logical_id = "trip:logical-1"
        self.bind_album(logical_id, "album-existing", {"a"})
        self.client.albums["album-existing"]["albumName"] = "My own title"
        reconciler = AlbumReconciler(
            self.client, self.state, self.server, config("managed-sync")
        )

        result = reconciler.reconcile(plan({"a"}, logical_id))

        self.assertEqual(result.status, "applied")
        self.assertEqual(result.planned_renames, 0)
        self.assertEqual(self.client.rename_calls, [])
        self.assertEqual(
            self.client.albums["album-existing"]["albumName"],
            "My own title",
        )

    def test_custom_user_name_with_legacy_prefix_is_preserved(self) -> None:
        logical_id = "trip:logical-1"
        self.bind_album(logical_id, "album-existing", {"a"})
        self.remember_generated_name(
            logical_id, "AI draft - Family - 2030-01", {"a"}
        )
        self.client.albums["album-existing"]["albumName"] = (
            "AI draft - Concert 2009"
        )
        reconciler = AlbumReconciler(
            self.client, self.state, self.server, config("managed-sync")
        )

        result = reconciler.reconcile(plan({"a"}, logical_id))

        self.assertEqual(result.status, "applied")
        self.assertEqual(result.planned_renames, 0)
        self.assertEqual(self.client.rename_calls, [])
        self.assertEqual(
            self.client.albums["album-existing"]["albumName"],
            "AI draft - Concert 2009",
        )

    def test_unconfirmed_share_blocks_before_asset_addition(self) -> None:
        class UnconfirmedShareClient(FakeImmichClient):
            def add_album_users(
                self,
                album_id: str,
                album_users: Iterable[dict[str, str]],
            ) -> dict:
                configured = tuple(
                    (str(item["userId"]), str(item["role"]))
                    for item in album_users
                )
                self.share_calls.append((album_id, configured))
                return dict(self.albums[album_id])

        recipient = "00000000-0000-4000-8000-000000000002"
        client = UnconfirmedShareClient()
        logical_id = "trip:logical-1"
        marker = f"[AlbumAI managed:v1; logicalId={logical_id}]"
        client.albums["album-existing"] = {
            "id": "album-existing",
            "albumName": "Existing album",
            "description": f"Managed by test\n{marker}",
            "ownerId": client.current_user_id,
            "albumUsers": [
                {"role": "owner", "user": {"id": client.current_user_id}}
            ],
        }
        client.memberships["album-existing"] = set()
        self.state.bind_managed_album(
            self.server,
            ManagedAlbumRecord(logical_id, "album-existing", marker),
        )
        reconciler = AlbumReconciler(
            client,
            self.state,
            self.server,
            config("add-only", share_with_user_ids=(recipient,)),
        )

        result = reconciler.reconcile(plan({"a"}, logical_id))

        self.assertEqual(result.status, "blocked")
        self.assertIn("recipients were confirmed", result.detail or "")
        self.assertEqual(client.add_calls, [])

    def test_share_api_error_rechecks_and_reports_confirmed_remote_change(self) -> None:
        class AppliedThenRaisedShareClient(FakeImmichClient):
            def add_album_users(
                self,
                album_id: str,
                album_users: Iterable[dict[str, str]],
            ) -> dict:
                super().add_album_users(album_id, album_users)
                raise RuntimeError("response was lost")

        recipient = "00000000-0000-4000-8000-000000000002"
        client = AppliedThenRaisedShareClient()
        logical_id = "trip:logical-1"
        marker = f"[AlbumAI managed:v1; logicalId={logical_id}]"
        client.albums["album-existing"] = {
            "id": "album-existing",
            "albumName": "Existing album",
            "description": f"Managed by test\n{marker}",
            "ownerId": client.current_user_id,
            "albumUsers": [
                {"role": "owner", "user": {"id": client.current_user_id}}
            ],
        }
        client.memberships["album-existing"] = set()
        self.state.bind_managed_album(
            self.server,
            ManagedAlbumRecord(logical_id, "album-existing", marker),
        )
        reconciler = AlbumReconciler(
            client,
            self.state,
            self.server,
            config("add-only", share_with_user_ids=(recipient,)),
        )

        result = reconciler.reconcile(plan({"a"}, logical_id))

        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.planned_shares, 1)
        self.assertEqual(result.shared, 1)
        self.assertIn("remote state was re-read", result.detail or "")
        self.assertEqual(client.add_calls, [])

    def test_missing_owner_evidence_fails_closed(self) -> None:
        logical_id = "trip:logical-1"
        self.bind_album(logical_id, "album-existing", {"keep"})
        album = self.client.albums["album-existing"]
        album.pop("ownerId", None)
        album.pop("albumUsers", None)
        reconciler = AlbumReconciler(
            self.client, self.state, self.server, config("managed-sync")
        )

        result = reconciler.reconcile(plan(set(), logical_id))

        self.assertEqual(result.status, "blocked")
        self.assertIn("ownership could not be proven", result.detail or "")
        self.assertEqual(self.client.remove_calls, [])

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

    def test_v3_nested_album_owner_mismatch_fails_closed(self) -> None:
        logical_id = "trip:logical-1"
        self.bind_album(logical_id, "album-existing", {"keep"})
        album = self.client.albums["album-existing"]
        album.pop("ownerId", None)
        album["albumUsers"] = [
            {
                "role": "owner",
                "user": {"id": "00000000-0000-4000-8000-000000000099"},
            },
            {
                "role": "editor",
                "user": {"id": self.client.current_user_id},
            },
        ]
        reconciler = AlbumReconciler(
            self.client, self.state, self.server, config("managed-sync")
        )

        result = reconciler.reconcile(plan(set(), logical_id))

        self.assertEqual(result.status, "blocked")
        self.assertIn("expected Immich user", result.detail or "")
        self.assertEqual(self.client.remove_calls, [])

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
