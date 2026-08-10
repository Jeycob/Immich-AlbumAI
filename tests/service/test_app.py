#!/usr/bin/env python3
"""Tests for durable controller orchestration state."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

from albumai_service.app import (  # noqa: E402
    RECONCILE_WORK_KEY,
    AlbumAiService,
)
from albumai_service.config import ReconcileConfig  # noqa: E402
from albumai_service.controller_state import (  # noqa: E402
    ControllerState,
    LogicalPlanRecord,
    ManagedAlbumRecord,
)
from albumai_service.health import HealthState  # noqa: E402
from albumai_service.reconcile import ReconcileResult  # noqa: E402
from albumai_service.scanner import (  # noqa: E402
    SCANNER_PENDING_PLANNING_KEY,
    ServerIdentity,
)
from albumai_service.state import AssetStateStore  # noqa: E402
from tests.service.test_reconcile import FakeImmichClient  # noqa: E402
from tests.service.test_scanner import make_asset  # noqa: E402


def make_plan(
    logical_id: str,
    *,
    membership: set[str],
    active: bool,
) -> LogicalPlanRecord:
    return LogicalPlanRecord(
        logical_id=logical_id,
        kind="trip",
        source_plan_id=f"source:{logical_id}",
        name=f"Managed album {logical_id}",
        window_start="2030-01-01T00:00:00Z",
        window_end=None,
        membership=frozenset(membership),
        plan={
            "planId": f"source:{logical_id}",
            "nested": {"countries": ["Czech Republic", "Poland"]},
        },
        active=active,
    )


class ReconcileWorkPersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="immich-albumai-app-"
        )
        self.database_path = (
            Path(self.temporary_directory.name) / "controller.sqlite3"
        )
        self.server = "server-a"

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    @staticmethod
    def service_with_state(state: ControllerState) -> AlbumAiService:
        service = AlbumAiService.__new__(AlbumAiService)
        service.controller_state = state
        return service

    def test_reconcile_work_round_trips_across_controller_restart(self) -> None:
        current = [
            make_plan(
                "trip:current-1",
                membership={"asset-b", "asset-a"},
                active=True,
            ),
            make_plan(
                "trip:current-2", membership={"asset-c"}, active=True
            ),
        ]
        previous_active = [
            make_plan(
                "trip:retired-1",
                membership={"asset-a", "asset-old"},
                active=True,
            )
        ]

        with ControllerState(self.database_path) as state:
            service = self.service_with_state(state)
            state.replace_logical_plans(self.server, previous_active)
            service._save_reconcile_work(
                self.server, current, previous_active
            )
            self.assertEqual(
                state.list_logical_plans(self.server), previous_active
            )

        with ControllerState(self.database_path) as reopened:
            restarted_service = self.service_with_state(reopened)
            loaded = restarted_service._load_reconcile_work(self.server)

            self.assertIsNotNone(loaded)
            assert loaded is not None
            loaded_current, loaded_previous = loaded
            self.assertEqual(loaded_current, current)
            self.assertEqual(loaded_previous, previous_active)

            # Simulate restart recovery after a crash between persisting the
            # exact work item and replacing the active logical-plan snapshot.
            reopened.replace_logical_plans(self.server, loaded_current)
            reopened.replace_logical_plans(self.server, loaded_current)
            self.assertEqual(
                reopened.list_logical_plans(self.server), current
            )
            self.assertEqual(
                reopened.list_logical_plans(self.server, active_only=False),
                current + [
                    LogicalPlanRecord(
                        logical_id=previous_active[0].logical_id,
                        kind=previous_active[0].kind,
                        source_plan_id=previous_active[0].source_plan_id,
                        name=previous_active[0].name,
                        window_start=previous_active[0].window_start,
                        window_end=previous_active[0].window_end,
                        membership=previous_active[0].membership,
                        plan=previous_active[0].plan,
                        active=False,
                    )
                ],
            )

            restarted_service._clear_reconcile_work(self.server)
            self.assertIsNone(
                restarted_service._load_reconcile_work(self.server)
            )

    def test_missing_retry_work_requests_fresh_planning(self) -> None:
        now = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        with ControllerState(self.database_path) as state:
            service = self.service_with_state(state)
            state.set_value(
                self.server,
                "service.retry-at",
                "2030-01-02T03:00:00Z",
            )
            state.set_value(self.server, "service.retry-attempts", "3")
            state.set_value(
                self.server, "service.reconcile-pending", "1"
            )
            debounce = service._load_debounce(self.server)

            service._request_fresh_planning(
                self.server, debounce, now
            )

            retry_at, retry_pending = service._load_retry(self.server)
            recovered_debounce = service._load_debounce(self.server)
            self.assertIsNone(retry_at)
            self.assertFalse(retry_pending)
            self.assertEqual(
                state.get_value(self.server, "service.retry-attempts"), "0"
            )
            self.assertEqual(recovered_debounce.first_change, now)
            self.assertEqual(recovered_debounce.last_change, now)

    def test_duplicate_logical_ids_are_rejected_before_work_is_saved(self) -> None:
        duplicate = [
            make_plan("trip:duplicate", membership={"asset-a"}, active=True),
            LogicalPlanRecord(
                logical_id="trip:duplicate",
                kind="trip",
                source_plan_id="source:other",
                name="Other duplicate",
                window_start="2030-01-02T00:00:00Z",
                window_end="2030-01-03T00:00:00Z",
                membership=frozenset({"asset-b"}),
                plan={"planId": "source:other"},
                active=True,
            ),
        ]
        with ControllerState(self.database_path) as state:
            service = self.service_with_state(state)

            with self.assertRaisesRegex(
                RuntimeError, "resolved logical plan IDs"
            ):
                service._save_reconcile_work(self.server, duplicate, [])

            self.assertIsNone(state.get_value(self.server, RECONCILE_WORK_KEY))

    def test_superseding_metadata_keeps_last_successful_retirement_baseline(
        self,
    ) -> None:
        reconciled = make_plan(
            "trip:last-successful",
            membership={"asset-old"},
            active=True,
        )
        blocked = make_plan(
            "trip:blocked-attempt",
            membership={"asset-blocked"},
            active=True,
        )
        with ControllerState(self.database_path) as state:
            service = self.service_with_state(state)
            service.config = SimpleNamespace(
                reconcile=SimpleNamespace(mode="managed-sync")
            )
            state.replace_reconciled_plans(self.server, [reconciled])
            state.replace_logical_plans(self.server, [blocked])
            service._save_reconcile_work(
                self.server, [blocked], [reconciled]
            )
            self.assertFalse(
                service._promote_reconciled_baseline(
                    self.server,
                    [blocked],
                    [
                        ReconcileResult(
                            blocked.logical_id,
                            "blocked",
                            "album-blocked",
                            0,
                            0,
                            1,
                            0,
                            "simulated failure",
                        )
                    ],
                )
            )

            # A metadata change supersedes exact retry work and produces a new
            # logical-history snapshot, but must not replace cleanup history.
            service._clear_reconcile_work(self.server)
            state.replace_logical_plans(
                self.server,
                [
                    make_plan(
                        "trip:new-metadata-plan",
                        membership={"asset-new"},
                        active=True,
                    )
                ],
            )
            self.assertEqual(
                state.list_reconciled_plans(self.server), [reconciled]
            )


class HistoricalNameMigrationCycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="immich-albumai-name-cycle-"
        )
        self.database_path = (
            Path(self.temporary_directory.name) / "controller.sqlite3"
        )
        self.server = "server-a"
        self.state: ControllerState | None = None

    def tearDown(self) -> None:
        if self.state is not None:
            self.state.close()
        self.temporary_directory.cleanup()

    @staticmethod
    def reconcile_config(
        mode: str,
        share_with_user_ids: tuple[str, ...] = (),
    ) -> ReconcileConfig:
        return ReconcileConfig(
            mode=mode,
            marker_prefix="AlbumAI managed:v1",
            add_batch_size=100,
            remove_batch_size=50,
            maximum_removals_per_run=200,
            maximum_removal_fraction=1.0,
            share_with_user_ids=share_with_user_ids,
            shared_user_role="viewer",
        )

    def run_cycle(
        self,
        mode: str,
        client_type: type[FakeImmichClient] = FakeImmichClient,
        *,
        share_with_user_ids: tuple[str, ...] = (),
        include_previous_active: bool = True,
        logical_history_only: bool = False,
    ) -> tuple[list[ReconcileResult], FakeImmichClient, ControllerState]:
        logical_id = "month:2020-01"
        marker = f"[AlbumAI managed:v1; logicalId={logical_id}]"
        historical = LogicalPlanRecord(
            logical_id=logical_id,
            kind="monthly-family",
            source_plan_id=logical_id,
            name="AI draft - Family - 2020-01",
            window_start="2020-01-01",
            window_end=None,
            membership=frozenset({"asset-a"}),
            plan={"planId": logical_id},
            active=True,
        )
        state = ControllerState(self.database_path)
        self.state = state
        if logical_history_only:
            state.replace_logical_plans(self.server, [historical])
        else:
            state.replace_reconciled_plans(self.server, [historical])
        state.bind_managed_album(
            self.server,
            ManagedAlbumRecord(logical_id, "album-existing", marker),
        )
        client = client_type()
        client.albums["album-existing"] = {
            "id": "album-existing",
            "albumName": "AI draft - Family - 2020-01",
            "description": f"Managed by test\n{marker}",
            "ownerId": client.current_user_id,
            "albumUsers": [
                {"role": "owner", "user": {"id": client.current_user_id}}
            ],
        }
        client.memberships["album-existing"] = {"asset-a"}

        service = AlbumAiService.__new__(AlbumAiService)
        service.client = client
        service.controller_state = state
        service.config = SimpleNamespace(
            reconcile=self.reconcile_config(mode, share_with_user_ids)
        )
        with patch("albumai_service.app._log"):
            results = service._reconcile_cycle(
                self.server,
                current=[],
                previous_active=(
                    [historical] if include_previous_active else []
                ),
            )
        return results, client, state

    def test_add_only_migrates_previous_only_legacy_album(self) -> None:
        results, client, state = self.run_cycle("add-only")

        self.assertEqual(
            client.albums["album-existing"]["albumName"], "Family - 2020-01"
        )
        self.assertEqual(sum(result.renamed for result in results), 1)
        self.assertEqual(
            state.get_value(
                self.server, "service.legacy-draft-name-migration-v1"
            ),
            "complete",
        )

    def test_dry_run_plans_previous_only_rename_without_mutation(self) -> None:
        results, client, state = self.run_cycle("dry-run")

        self.assertEqual(
            client.albums["album-existing"]["albumName"],
            "AI draft - Family - 2020-01",
        )
        self.assertEqual(sum(result.planned_renames for result in results), 1)
        self.assertEqual(sum(result.renamed for result in results), 0)
        self.assertIsNone(
            state.get_value(
                self.server, "service.legacy-draft-name-migration-v1"
            )
        )

    def test_managed_sync_migrates_without_authorizing_unrelated_removal(self) -> None:
        results, client, _state = self.run_cycle("managed-sync")

        self.assertEqual(
            client.albums["album-existing"]["albumName"], "Family - 2020-01"
        )
        self.assertEqual(sum(result.renamed for result in results), 1)
        self.assertEqual(client.remove_calls, [])

    def test_blocked_rename_remains_retryable_and_prevents_removal(self) -> None:
        class RejectingRenameClient(FakeImmichClient):
            def update_album_name(self, album_id: str, name: str) -> dict:
                raise RuntimeError("album.update is unavailable")

        results, client, state = self.run_cycle(
            "managed-sync", RejectingRenameClient
        )

        self.assertTrue(any(result.status == "blocked" for result in results))
        self.assertEqual(client.remove_calls, [])
        self.assertIsNone(
            state.get_value(
                self.server, "service.legacy-draft-name-migration-v1"
            )
        )

    def test_add_only_shares_previous_only_managed_album(self) -> None:
        recipient = "00000000-0000-4000-8000-000000000002"

        results, client, _state = self.run_cycle(
            "add-only", share_with_user_ids=(recipient,)
        )

        self.assertEqual(sum(result.planned_shares for result in results), 1)
        self.assertEqual(sum(result.shared for result in results), 1)
        self.assertEqual(
            client.share_calls,
            [("album-existing", ((recipient, "viewer"),))],
        )

    def test_dry_run_reports_historical_share_without_mutation(self) -> None:
        recipient = "00000000-0000-4000-8000-000000000002"

        results, client, _state = self.run_cycle(
            "dry-run", share_with_user_ids=(recipient,)
        )

        self.assertEqual(sum(result.planned_shares for result in results), 1)
        self.assertEqual(sum(result.shared for result in results), 0)
        self.assertEqual(client.share_calls, [])

    def test_disabled_does_not_share_historical_album(self) -> None:
        recipient = "00000000-0000-4000-8000-000000000002"

        results, client, _state = self.run_cycle(
            "disabled", share_with_user_ids=(recipient,)
        )

        self.assertEqual(sum(result.planned_shares for result in results), 0)
        self.assertEqual(client.share_calls, [])

    def test_inactive_historical_album_is_still_shared(self) -> None:
        recipient = "00000000-0000-4000-8000-000000000002"

        results, client, _state = self.run_cycle(
            "managed-sync",
            share_with_user_ids=(recipient,),
            include_previous_active=False,
        )

        self.assertEqual(sum(result.planned_shares for result in results), 1)
        self.assertEqual(sum(result.shared for result in results), 1)
        self.assertEqual(len(client.share_calls), 1)

    def test_unpromoted_logical_history_album_is_still_shared(self) -> None:
        recipient = "00000000-0000-4000-8000-000000000002"

        results, client, _state = self.run_cycle(
            "add-only",
            share_with_user_ids=(recipient,),
            include_previous_active=False,
            logical_history_only=True,
        )

        self.assertEqual(sum(result.planned_shares for result in results), 1)
        self.assertEqual(sum(result.shared for result in results), 1)
        self.assertEqual(len(client.share_calls), 1)

    def test_historical_share_failure_is_retryable(self) -> None:
        class RejectOnceClient(FakeImmichClient):
            def __init__(self) -> None:
                super().__init__()
                self.rejected = False

            def add_album_users(self, album_id, album_users):
                if not self.rejected:
                    self.rejected = True
                    raise RuntimeError("temporary albumUser.create failure")
                return super().add_album_users(album_id, album_users)

        recipient = "00000000-0000-4000-8000-000000000002"
        first, client, state = self.run_cycle(
            "add-only",
            RejectOnceClient,
            share_with_user_ids=(recipient,),
        )
        service = AlbumAiService.__new__(AlbumAiService)
        service.client = client
        service.controller_state = state
        service.config = SimpleNamespace(
            reconcile=self.reconcile_config("add-only", (recipient,))
        )

        with patch("albumai_service.app._log"):
            second = service._reconcile_cycle(
                self.server, current=[], previous_active=[]
            )

        self.assertTrue(any(result.status == "blocked" for result in first))
        self.assertEqual(sum(result.planned_shares for result in first), 1)
        self.assertEqual(sum(result.shared for result in first), 0)
        self.assertFalse(any(result.status == "blocked" for result in second))
        self.assertEqual(sum(result.shared for result in second), 1)


class PlanningPhaseHealthTests(unittest.TestCase):
    def test_callback_exposes_and_clears_live_phase_progress(self) -> None:
        service = AlbumAiService.__new__(AlbumAiService)
        service.health = HealthState()

        with patch("albumai_service.app._log") as log:
            service._planning_phase_event(
                "planning-phase-progress",
                {"phase": "find-immich-trips", "elapsedSeconds": 60.5},
            )
            active = service.health.snapshot()
            self.assertEqual(active["planningPhase"], "find-immich-trips")
            self.assertEqual(active["planningPhaseElapsedSeconds"], 60.5)

            service._planning_phase_event(
                "planning-phase-complete",
                {
                    "phase": "find-immich-trips",
                    "elapsedSeconds": 61.0,
                    "returnCode": 0,
                    "outcome": "succeeded",
                },
            )

        completed = service.health.snapshot()
        self.assertIsNone(completed["planningPhase"])
        self.assertIsNone(completed["planningPhaseElapsedSeconds"])
        self.assertEqual(log.call_count, 2)


class MultiAccountOrchestrationTests(unittest.TestCase):
    @staticmethod
    def identity(user_id: str, fingerprint: str) -> ServerIdentity:
        return ServerIdentity(
            normalized_api_url="https://photos.example/api",
            user_id=user_id,
            version="3.1.0",
            fingerprint=fingerprint,
        )

    def test_validate_accounts_rejects_two_keys_for_the_same_user(self) -> None:
        primary = self.identity("owner-primary", "server-primary")
        same_user = self.identity("owner-primary", "server-secondary")
        service = AlbumAiService.__new__(AlbumAiService)
        service.account_names = ("Primary", "Duplicate")
        service.scanners = (
            SimpleNamespace(validate_server=lambda: primary),
            SimpleNamespace(validate_server=lambda: same_user),
        )

        with self.assertRaisesRegex(RuntimeError, "already configured"):
            service._validate_accounts()

    def test_asset_client_map_routes_each_owner_and_rejects_id_collisions(
        self,
    ) -> None:
        primary_identity = self.identity("owner-primary", "server-primary")
        contributor_identity = self.identity(
            "owner-contributor", "server-contributor"
        )
        primary_client = FakeImmichClient()
        contributor_client = FakeImmichClient()
        contributor_client.current_user_id = contributor_identity.user_id

        with tempfile.TemporaryDirectory(prefix="albumai-account-map-") as root:
            with AssetStateStore(Path(root) / "assets.sqlite3") as store:
                store.upsert_assets(
                    primary_identity.fingerprint,
                    [make_asset("primary-asset", owner_id=primary_identity.user_id)],
                )
                store.upsert_assets(
                    contributor_identity.fingerprint,
                    [
                        make_asset(
                            "contributor-asset",
                            owner_id=contributor_identity.user_id,
                        )
                    ],
                )
                service = AlbumAiService.__new__(AlbumAiService)
                service.asset_state = store
                service.client = primary_client
                service.clients = (primary_client, contributor_client)
                service.account_identities = (
                    primary_identity,
                    contributor_identity,
                )

                mapping = service._asset_client_map()

                self.assertIs(mapping["primary-asset"], primary_client)
                self.assertIs(mapping["contributor-asset"], contributor_client)

                store.upsert_assets(
                    contributor_identity.fingerprint,
                    [
                        make_asset(
                            "primary-asset",
                            owner_id=contributor_identity.user_id,
                        )
                    ],
                )
                with self.assertRaisesRegex(RuntimeError, "multiple accounts"):
                    service._asset_client_map()


class ScannerPlanningSignalTests(unittest.TestCase):
    def test_pending_signal_from_either_account_is_durably_consumed(self) -> None:
        changed_at = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        primary_server = "server-primary"
        contributor_server = "server-contributor"
        identities = (
            MultiAccountOrchestrationTests.identity(
                "owner-primary", primary_server
            ),
            MultiAccountOrchestrationTests.identity(
                "owner-contributor", contributor_server
            ),
        )

        for pending_server in (primary_server, contributor_server):
            with self.subTest(pending_server=pending_server):
                with tempfile.TemporaryDirectory(
                    prefix="albumai-multi-scanner-signal-"
                ) as root:
                    database_path = Path(root) / "controller.sqlite3"
                    with ControllerState(database_path) as state:
                        for server in (primary_server, contributor_server):
                            state.set_value(
                                server,
                                SCANNER_PENDING_PLANNING_KEY,
                                "1" if server == pending_server else "0",
                            )
                        service = AlbumAiService.__new__(AlbumAiService)
                        service.controller_state = state
                        service.account_identities = identities
                        debounce = service._load_debounce(primary_server)

                        self.assertTrue(
                            service._consume_scanner_planning_request(
                                primary_server, debounce, changed_at
                            )
                        )
                        persisted = service._load_debounce(primary_server)
                        self.assertTrue(persisted.pending)
                        self.assertEqual(persisted.first_change, changed_at)
                        self.assertEqual(
                            state.get_value(
                                primary_server,
                                SCANNER_PENDING_PLANNING_KEY,
                            ),
                            "0",
                        )
                        self.assertEqual(
                            state.get_value(
                                contributor_server,
                                SCANNER_PENDING_PLANNING_KEY,
                            ),
                            "0",
                        )

    def test_crash_between_debounce_write_and_acknowledgement_is_recoverable(
        self,
    ) -> None:
        first_attempt = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        restart = first_attempt + timedelta(minutes=2)
        server = "server-a"

        with tempfile.TemporaryDirectory(prefix="albumai-scanner-signal-") as root:
            database_path = Path(root) / "controller.sqlite3"
            with ControllerState(database_path) as state:
                state.set_value(server, SCANNER_PENDING_PLANNING_KEY, "1")
                service = AlbumAiService.__new__(AlbumAiService)
                service.controller_state = state
                debounce = service._load_debounce(server)
                original_set_value = state.set_value

                def crash_on_acknowledgement(
                    target_server: str, key: str, value: str
                ) -> None:
                    if key == SCANNER_PENDING_PLANNING_KEY and value == "0":
                        raise RuntimeError("simulated process crash")
                    original_set_value(target_server, key, value)

                state.set_value = crash_on_acknowledgement  # type: ignore[method-assign]
                with self.assertRaisesRegex(RuntimeError, "simulated process crash"):
                    service._consume_scanner_planning_request(
                        server, debounce, first_attempt
                    )

                persisted = service._load_debounce(server)
                self.assertTrue(persisted.pending)
                self.assertEqual(persisted.first_change, first_attempt)
                self.assertEqual(
                    state.get_value(server, SCANNER_PENDING_PLANNING_KEY), "1"
                )

            with ControllerState(database_path) as reopened:
                restarted = AlbumAiService.__new__(AlbumAiService)
                restarted.controller_state = reopened
                debounce = restarted._load_debounce(server)

                self.assertTrue(
                    restarted._consume_scanner_planning_request(
                        server, debounce, restart
                    )
                )
                self.assertEqual(debounce.first_change, first_attempt)
                self.assertEqual(debounce.last_change, restart)
                self.assertEqual(
                    reopened.get_value(server, SCANNER_PENDING_PLANNING_KEY), "0"
                )

    def test_restart_discards_stale_retry_after_scanner_acknowledgement(
        self,
    ) -> None:
        changed_at = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        server = "server-a"

        with tempfile.TemporaryDirectory(prefix="albumai-scanner-ack-") as root:
            database_path = Path(root) / "controller.sqlite3"
            with ControllerState(database_path) as state:
                state.set_values(
                    server,
                    {
                        SCANNER_PENDING_PLANNING_KEY: "1",
                        RECONCILE_WORK_KEY: "stale-work",
                        "service.retry-at": "2030-01-02T09:00:00Z",
                        "service.retry-attempts": "4",
                        "service.reconcile-pending": "1",
                    },
                )
                service = AlbumAiService.__new__(AlbumAiService)
                service.controller_state = state
                debounce = service._load_debounce(server)

                self.assertTrue(
                    service._consume_scanner_planning_request(
                        server, debounce, changed_at
                    )
                )
                # Simulate a crash immediately after acknowledgement, before
                # the normal loop has invalidated stale reconciliation work.
                self.assertEqual(
                    state.get_value(server, SCANNER_PENDING_PLANNING_KEY), "0"
                )
                self.assertEqual(
                    state.get_value(server, RECONCILE_WORK_KEY), "stale-work"
                )

            with ControllerState(database_path) as reopened:
                restarted = AlbumAiService.__new__(AlbumAiService)
                restarted.controller_state = reopened
                debounce = restarted._load_debounce(server)

                self.assertTrue(
                    restarted._supersede_reconciliation_if_planning_pending(
                        server, debounce
                    )
                )
                self.assertEqual(
                    reopened.get_value(server, RECONCILE_WORK_KEY), ""
                )
                self.assertEqual(
                    reopened.get_value(server, "service.retry-at"), ""
                )
                self.assertEqual(
                    reopened.get_value(server, "service.retry-attempts"), "0"
                )
                self.assertEqual(
                    reopened.get_value(server, "service.reconcile-pending"), "0"
                )


class PeriodicReconciliationTests(unittest.TestCase):
    def test_due_time_is_persisted_and_plan_loading_skips_pipeline(self) -> None:
        server = "server-a"
        completed_at = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        current = make_plan(
            "trip:current", membership={"asset-current"}, active=True
        )
        baseline = make_plan(
            "trip:baseline", membership={"asset-old"}, active=True
        )
        with tempfile.TemporaryDirectory(
            prefix="albumai-periodic-reconcile-"
        ) as root:
            database_path = Path(root) / "controller.sqlite3"
            with ControllerState(database_path) as state:
                service = AlbumAiService.__new__(AlbumAiService)
                service.controller_state = state
                service.config = SimpleNamespace(
                    scheduler=SimpleNamespace(
                        reconciliation_interval_seconds=6 * 60 * 60
                    )
                )
                self.assertEqual(
                    service._next_periodic_reconciliation(
                        server, completed_at
                    ),
                    completed_at,
                )
                expected_due = service._record_reconciliation_completion(
                    server, completed_at
                )
                state.replace_logical_plans(server, [current])
                state.replace_reconciled_plans(server, [baseline])
                self.assertEqual(
                    service._persisted_reconciliation_work(server),
                    ([current], [baseline]),
                )

            with ControllerState(database_path) as reopened:
                restarted = AlbumAiService.__new__(AlbumAiService)
                restarted.controller_state = reopened
                restarted.config = SimpleNamespace(
                    scheduler=SimpleNamespace(
                        reconciliation_interval_seconds=6 * 60 * 60
                    )
                )
                self.assertEqual(
                    restarted._next_periodic_reconciliation(
                        server, completed_at + timedelta(minutes=5)
                    ),
                    expected_due,
                )

    def test_periodic_success_updates_only_reconciliation_health_clock(self) -> None:
        health = HealthState()
        health.update(
            lastPlanningRun="planner-run-previous",
            lastSuccessfulPlanning="2029-12-31T23:59:00.000Z",
        )
        service = AlbumAiService.__new__(AlbumAiService)
        service.health = health
        completed_at = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

        service._update_successful_reconciliation_health(
            status="idle",
            completed_at=completed_at,
            planning_run_id=None,
            planning_completed_at=None,
            blocked_albums=0,
            safety_stopped_albums=0,
        )

        status = health.snapshot()
        self.assertEqual(status["lastPlanningRun"], "planner-run-previous")
        self.assertEqual(
            status["lastSuccessfulPlanning"],
            "2029-12-31T23:59:00.000Z",
        )
        self.assertEqual(
            status["lastSuccessfulReconciliation"],
            "2030-01-02T03:04:05.000Z",
        )


class CalendarMonthTriggerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="immich-albumai-calendar-"
        )
        self.database_path = (
            Path(self.temporary_directory.name) / "controller.sqlite3"
        )
        self.server = "server-a"

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    @staticmethod
    def service_with_state(state: ControllerState) -> AlbumAiService:
        service = AlbumAiService.__new__(AlbumAiService)
        service.controller_state = state
        return service

    def test_first_month_trigger_atomically_persists_pending_debounce(self) -> None:
        now = datetime(2030, 2, 1, 0, 0, tzinfo=timezone.utc)
        with ControllerState(self.database_path) as state:
            service = self.service_with_state(state)
            debounce = service._load_debounce(self.server)
            self.assertTrue(
                service._request_calendar_planning_if_due(
                    self.server, debounce, now
                )
            )

        with ControllerState(self.database_path) as reopened:
            restarted = self.service_with_state(reopened)
            persisted, calendar_month = restarted._load_scheduler_state(
                self.server
            )
            self.assertTrue(persisted.pending)
            self.assertEqual(persisted.first_change, now)
            self.assertEqual(persisted.last_change, now)
            self.assertEqual(calendar_month, "2030-02")
            self.assertFalse(
                restarted._request_calendar_planning_if_due(
                    self.server, persisted, now + timedelta(days=10)
                )
            )

    def test_completed_month_does_not_retrigger_after_restart(self) -> None:
        january = datetime(2030, 1, 2, tzinfo=timezone.utc)
        with ControllerState(self.database_path) as state:
            service = self.service_with_state(state)
            debounce = service._load_debounce(self.server)
            self.assertTrue(
                service._request_calendar_planning_if_due(
                    self.server, debounce, january
                )
            )
            debounce.clear()
            service._save_debounce(self.server, debounce)

        with ControllerState(self.database_path) as reopened:
            restarted = self.service_with_state(reopened)
            debounce = restarted._load_debounce(self.server)
            self.assertFalse(debounce.pending)
            self.assertFalse(
                restarted._request_calendar_planning_if_due(
                    self.server,
                    debounce,
                    january + timedelta(days=20),
                )
            )
            self.assertFalse(debounce.pending)

    def test_new_utc_month_triggers_once_without_extending_existing_work(self) -> None:
        january = datetime(2030, 1, 31, 23, 0, tzinfo=timezone.utc)
        february_in_utc = datetime(
            2030,
            1,
            31,
            22,
            30,
            tzinfo=timezone(timedelta(hours=-2)),
        )
        with ControllerState(self.database_path) as state:
            service = self.service_with_state(state)
            debounce = service._load_debounce(self.server)
            self.assertTrue(
                service._request_calendar_planning_if_due(
                    self.server, debounce, january
                )
            )
            january_first_change = debounce.first_change
            january_last_change = debounce.last_change

            self.assertTrue(
                service._request_calendar_planning_if_due(
                    self.server, debounce, february_in_utc
                )
            )
            self.assertEqual(debounce.first_change, january_first_change)
            self.assertEqual(debounce.last_change, january_last_change)
            self.assertFalse(
                service._request_calendar_planning_if_due(
                    self.server,
                    debounce,
                    february_in_utc + timedelta(days=7),
                )
            )
            _window, calendar_month = service._load_scheduler_state(
                self.server
            )
            self.assertEqual(calendar_month, "2030-02")

    def test_clock_rollback_does_not_retrigger_an_older_month(self) -> None:
        march = datetime(2030, 3, 1, tzinfo=timezone.utc)
        with ControllerState(self.database_path) as state:
            service = self.service_with_state(state)
            debounce = service._load_debounce(self.server)
            self.assertTrue(
                service._request_calendar_planning_if_due(
                    self.server, debounce, march
                )
            )
            debounce.clear()
            service._save_debounce(self.server, debounce)

            self.assertFalse(
                service._request_calendar_planning_if_due(
                    self.server,
                    debounce,
                    datetime(2030, 2, 28, tzinfo=timezone.utc),
                )
            )
            self.assertFalse(debounce.pending)


if __name__ == "__main__":
    unittest.main(verbosity=2)
