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
from albumai_service.controller_state import (  # noqa: E402
    ControllerState,
    LogicalPlanRecord,
)
from albumai_service.health import HealthState  # noqa: E402
from albumai_service.scanner import SCANNER_PENDING_PLANNING_KEY  # noqa: E402
from albumai_service.reconcile import ReconcileResult  # noqa: E402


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


class ScannerPlanningSignalTests(unittest.TestCase):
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
