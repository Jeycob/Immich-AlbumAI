#!/usr/bin/env python3
"""Focused publication and retention tests for the planning pipeline."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import call, patch


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

from albumai_service.pipeline import (  # noqa: E402
    PipelineCancelledError,
    STAGING_MARKER_NAME,
    STAGING_SCHEMA_VERSION,
    PlanningPipeline,
)
from albumai_service import pipeline as pipeline_module  # noqa: E402
from albumai_service.identity import AmbiguousPlanIdentity  # noqa: E402
from albumai_service.state import SNAPSHOT_SCHEMA_VERSION  # noqa: E402


class ImmediateProcess:
    def __init__(self, command: list[str]) -> None:
        self.args = command
        self.returncode: int | None = 0
        self.stdout = None
        self.stderr = None

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        return "ok", ""

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.returncode = -15

    def kill(self) -> None:
        self.returncode = -9


class OnePollDelayProcess(ImmediateProcess):
    def __init__(self, command: list[str]) -> None:
        super().__init__(command)
        self.calls = 0

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        self.calls += 1
        if self.calls == 1:
            # Make the heartbeat assertion deterministic even on Windows
            # systems whose monotonic clock has a relatively coarse tick.
            time.sleep(0.02)
            raise subprocess.TimeoutExpired(self.args, timeout or 0)
        return "ok", ""


class BlockingProcess:
    def __init__(
        self,
        command: list[str],
        cancel_event: threading.Event,
        *,
        ignore_terminate: bool,
    ) -> None:
        self.args = command
        self.cancel_event = cancel_event
        self.ignore_terminate = ignore_terminate
        self.returncode: int | None = None
        self.pid = 4242
        self.stdout = None
        self.stderr = None
        self.terminated = False
        self.killed = False

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        if self.killed or (self.terminated and not self.ignore_terminate):
            return "partial planner output", ""
        self.cancel_event.set()
        raise subprocess.TimeoutExpired(
            self.args,
            timeout or 0,
            output="partial planner output",
            stderr="",
        )

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if not self.ignore_terminate:
            self.returncode = -15

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


class PlanningPipelineRetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="immich-albumai-pipeline-"
        )
        self.root = Path(self.temporary_directory.name)
        self.find_script = self.root / "Find-ImmichTrips.ps1"
        self.plan_script = self.root / "New-ImmichAlbumPlan.ps1"
        self.event_config = self.root / "event-engine.json"
        self.family_groups = self.root / "family-groups.json"
        for path in (
            self.find_script,
            self.plan_script,
            self.event_config,
            self.family_groups,
        ):
            path.write_text("{}\n", encoding="utf-8")
        self.snapshot = self.root / "asset-snapshot.json"
        self.snapshot.write_text(
            json.dumps(
                {
                    "schemaVersion": SNAPSHOT_SCHEMA_VERSION,
                    "serverFingerprint": "server-a",
                    "fullScanGeneration": 1,
                    "assetCount": 1,
                    "assets": [{"id": "asset-a"}],
                }
            ),
            encoding="utf-8",
        )
        self.publication_directory = self.root / "service-runs"
        self.commands: list[list[str]] = []
        self.planner_output: object = {
            "planId": "trip:default",
            "kind": "trip",
            "month": None,
            "windowStart": "2030-01-01T00:00:00Z",
            "windowEnd": "2030-01-02T00:00:00Z",
            "albumMembership": {"count": 1, "assetIds": ["asset-a"]},
        }

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def process_factory(
        self, command: list[str], **kwargs: object
    ) -> ImmediateProcess:
        self.commands.append(command)
        workspace = Path(str(kwargs["cwd"]))
        script = Path(command[command.index("-File") + 1]).name
        if script == self.find_script.name:
            (workspace / "trip-report.json").write_text("[]\n", encoding="utf-8")
            (workspace / "suppressed-months.txt").write_text("", encoding="utf-8")
        else:
            (workspace / "album-plan.json").write_text(
                json.dumps(self.planner_output),
                encoding="utf-8",
            )
        return ImmediateProcess(command)

    def delayed_process_factory(
        self, command: list[str], **kwargs: object
    ) -> OnePollDelayProcess:
        self.commands.append(command)
        workspace = Path(str(kwargs["cwd"]))
        script = Path(command[command.index("-File") + 1]).name
        if script == self.find_script.name:
            (workspace / "trip-report.json").write_text("[]\n", encoding="utf-8")
            (workspace / "suppressed-months.txt").write_text("", encoding="utf-8")
        else:
            (workspace / "album-plan.json").write_text(
                json.dumps(self.planner_output),
                encoding="utf-8",
            )
        return OnePollDelayProcess(command)

    def make_pipeline(
        self,
        retention: int = 2,
        **overrides: object,
    ) -> PlanningPipeline:
        process_factory = overrides.pop("process_factory", self.process_factory)
        return PlanningPipeline(
            find_script_path=self.find_script,
            plan_script_path=self.plan_script,
            event_config_path=self.event_config,
            family_groups_path=self.family_groups,
            publication_directory=self.publication_directory,
            current_plan_path=self.root / "current" / "album-plan.json",
            run_retention_count=retention,
            process_factory=process_factory,  # type: ignore[arg-type]
            **overrides,
        )

    def test_shutdown_cancels_running_planner_and_removes_staging(self) -> None:
        cancel_event = threading.Event()
        processes: list[BlockingProcess] = []

        def factory(command: list[str], **_kwargs: object) -> BlockingProcess:
            process = BlockingProcess(
                command,
                cancel_event,
                ignore_terminate=False,
            )
            processes.append(process)
            return process

        pipeline = self.make_pipeline(
            cancel_event=cancel_event,
            termination_grace_seconds=0.01,
            process_factory=factory,
        )

        with self.assertRaisesRegex(PipelineCancelledError, "service shutdown"):
            pipeline.run(self.snapshot, run_id="cancelled-run")

        self.assertEqual(len(processes), 1)
        self.assertTrue(processes[0].terminated)
        self.assertFalse(processes[0].killed)
        self.assertFalse((self.publication_directory / "cancelled-run").exists())
        self.assertFalse(pipeline.current_plan_path.exists())
        self.assertEqual(list(self.publication_directory.glob(".staging-*")), [])

    def test_shutdown_does_not_start_another_planner_phase(self) -> None:
        cancel_event = threading.Event()
        cancel_event.set()

        def factory(
            _command: list[str], **_kwargs: object
        ) -> ImmediateProcess:
            self.fail("A planner process was started after shutdown was requested")

        pipeline = self.make_pipeline(
            cancel_event=cancel_event,
            process_factory=factory,
        )

        with self.assertRaises(PipelineCancelledError):
            pipeline.run(self.snapshot, run_id="already-cancelled-run")

        self.assertFalse(
            (self.publication_directory / "already-cancelled-run").exists()
        )
        self.assertEqual(list(self.publication_directory.glob(".staging-*")), [])

    def test_shutdown_before_publication_does_not_publish_completed_plan(self) -> None:
        cancel_event = threading.Event()
        pipeline = self.make_pipeline(cancel_event=cancel_event)
        canonicalize = pipeline_module._canonical_plan_bytes

        def cancel_after_validation(plans: list[dict[str, object]]) -> bytes:
            result = canonicalize(plans)  # type: ignore[arg-type]
            cancel_event.set()
            return result

        with patch(
            "albumai_service.pipeline._canonical_plan_bytes",
            side_effect=cancel_after_validation,
        ):
            with self.assertRaises(PipelineCancelledError):
                pipeline.run(self.snapshot, run_id="cancel-before-publication")

        self.assertFalse(
            (self.publication_directory / "cancel-before-publication").exists()
        )
        self.assertFalse(pipeline.current_plan_path.exists())
        self.assertEqual(list(self.publication_directory.glob(".staging-*")), [])

    def test_shutdown_force_kills_planner_after_bounded_grace(self) -> None:
        cancel_event = threading.Event()
        processes: list[BlockingProcess] = []

        def factory(command: list[str], **_kwargs: object) -> BlockingProcess:
            process = BlockingProcess(
                command,
                cancel_event,
                ignore_terminate=True,
            )
            processes.append(process)
            return process

        pipeline = self.make_pipeline(
            cancel_event=cancel_event,
            termination_grace_seconds=0.01,
            process_factory=factory,
        )

        with self.assertRaises(PipelineCancelledError):
            pipeline.run(self.snapshot, run_id="force-killed-run")

        self.assertEqual(len(processes), 1)
        self.assertTrue(processes[0].terminated)
        self.assertTrue(processes[0].killed)
        self.assertFalse(
            (self.publication_directory / "force-killed-run").exists()
        )
        self.assertEqual(list(self.publication_directory.glob(".staging-*")), [])

    @unittest.skipUnless(os.name == "posix", "POSIX process-group behavior")
    def test_posix_shutdown_signals_the_entire_planner_process_group(self) -> None:
        cancel_event = threading.Event()
        process = BlockingProcess(
            ["pwsh", "planner.ps1"],
            cancel_event,
            ignore_terminate=True,
        )
        pipeline = self.make_pipeline(termination_grace_seconds=0.01)

        with patch.object(os, "killpg", create=True) as kill_group:
            pipeline._stop_process(  # noqa: SLF001 - focused process test
                process,  # type: ignore[arg-type]
                process_group=True,
            )

        self.assertEqual(
            kill_group.call_args_list,
            [call(process.pid, signal.SIGTERM), call(process.pid, signal.SIGKILL)],
        )
        self.assertFalse(process.terminated)
        self.assertFalse(process.killed)

    def test_retention_prunes_only_oldest_managed_published_runs(self) -> None:
        pipeline = self.make_pipeline(retention=2)
        pipeline.run(self.snapshot, run_id="run-1")
        pipeline.run(self.snapshot, run_id="run-2")

        unmanaged = self.publication_directory / "manual-review"
        unmanaged.mkdir()
        (unmanaged / "notes.txt").write_text("keep", encoding="utf-8")
        staging = self.publication_directory / ".staging-interrupted"
        staging.mkdir()
        (staging / "partial.txt").write_text("keep", encoding="utf-8")

        result = pipeline.run(self.snapshot, run_id="run-3")

        self.assertEqual(result.pruned_run_ids, ("run-1",))
        self.assertFalse((self.publication_directory / "run-1").exists())
        self.assertTrue((self.publication_directory / "run-2").is_dir())
        self.assertTrue((self.publication_directory / "run-3").is_dir())
        self.assertTrue(unmanaged.is_dir())
        self.assertTrue(staging.is_dir())
        self.assertTrue(result.current_plan_path.is_file())

    def test_retention_count_must_be_positive(self) -> None:
        for value in (0, -1, True, 1.5, "2"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.make_pipeline(retention=value)  # type: ignore[arg-type]

    def test_planning_workers_are_passed_only_to_trip_detector(self) -> None:
        pipeline = self.make_pipeline(planning_workers=3)

        pipeline.run(self.snapshot, run_id="worker-command-run")

        finder_command, planner_command = self.commands
        worker_index = finder_command.index("-PlanningWorkers")
        self.assertEqual(finder_command[worker_index + 1], "3")
        self.assertNotIn("-PlanningWorkers", planner_command)

    def test_planning_worker_count_must_be_from_one_to_three(self) -> None:
        for value in (0, 4, True, 1.5, "2"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.make_pipeline(planning_workers=value)  # type: ignore[arg-type]

    def test_phase_events_include_progress_and_elapsed_time(self) -> None:
        events: list[tuple[str, dict[str, object]]] = []
        pipeline = self.make_pipeline(
            process_factory=self.delayed_process_factory,
            phase_event_callback=lambda event, fields: events.append(
                (event, dict(fields))
            ),
            progress_interval_seconds=0.005,
        )

        pipeline.run(self.snapshot, run_id="phase-events-run")

        for phase in ("find-immich-trips", "new-immich-album-plan"):
            phase_events = [item for item in events if item[1]["phase"] == phase]
            self.assertEqual(phase_events[0][0], "planning-phase-started")
            self.assertIn("planning-phase-progress", [item[0] for item in phase_events])
            self.assertEqual(phase_events[-1][0], "planning-phase-complete")
            self.assertEqual(phase_events[-1][1]["returnCode"], 0)
            self.assertEqual(phase_events[-1][1]["outcome"], "succeeded")
            self.assertGreaterEqual(
                float(phase_events[-1][1]["elapsedSeconds"]), 0.0
            )

    def test_initialization_removes_only_marked_owned_staging_directories(self) -> None:
        self.publication_directory.mkdir()
        owned = self.publication_directory / ".staging-owned-deadbeef"
        owned.mkdir()
        (owned / STAGING_MARKER_NAME).write_text(
            json.dumps(
                {
                    "schemaVersion": STAGING_SCHEMA_VERSION,
                    "runId": "owned",
                }
            ),
            encoding="utf-8",
        )
        unmarked = self.publication_directory / ".staging-unmarked-deadbeef"
        unmarked.mkdir()
        arbitrary_file = self.publication_directory / ".staging-file"
        arbitrary_file.write_text("keep", encoding="utf-8")

        self.make_pipeline()

        self.assertFalse(owned.exists())
        self.assertTrue(unmarked.is_dir())
        self.assertTrue(arbitrary_file.is_file())

    def test_planner_cannot_reference_an_asset_outside_the_snapshot(self) -> None:
        self.planner_output = {
            "planId": "trip:malicious",
            "kind": "trip",
            "windowStart": "2030-01-01T00:00:00Z",
            "windowEnd": "2030-01-02T00:00:00Z",
            "albumMembership": {"count": 1, "assetIds": ["asset-not-present"]},
        }
        pipeline = self.make_pipeline()

        with self.assertRaisesRegex(ValueError, "outside the exact input snapshot"):
            pipeline.run(self.snapshot, run_id="malicious-run")

        self.assertFalse((self.publication_directory / "malicious-run").exists())
        self.assertFalse(pipeline.current_plan_path.exists())

    def test_planner_rejects_empty_and_duplicate_membership_ids(self) -> None:
        invalid_memberships = (
            {"count": 1, "assetIds": [""]},
            {"count": 1, "assetIds": [" asset-a "]},
            {"count": 2, "assetIds": ["asset-a", "asset-a"]},
        )
        for index, membership in enumerate(invalid_memberships, start=1):
            with self.subTest(membership=membership):
                self.planner_output = {
                    "planId": f"trip:invalid-{index}",
                    "kind": "trip",
                    "windowStart": "2030-01-01T00:00:00Z",
                    "windowEnd": "2030-01-02T00:00:00Z",
                    "albumMembership": membership,
                }
                with self.assertRaisesRegex(ValueError, "assetId|duplicate"):
                    self.make_pipeline().run(
                        self.snapshot, run_id=f"invalid-membership-{index}"
                    )

    def test_identical_unmatched_trip_ids_are_rejected_before_publication(self) -> None:
        base = {
            "kind": "trip",
            "windowStart": "2030-01-01T00:00:00Z",
            "windowEnd": "2030-01-02T00:00:00Z",
            "albumMembership": {"count": 1, "assetIds": ["asset-a"]},
        }
        self.planner_output = [
            {**base, "planId": "trip:first"},
            {**base, "planId": "trip:second"},
        ]
        pipeline = self.make_pipeline()

        with self.assertRaises(AmbiguousPlanIdentity):
            pipeline.run(self.snapshot, run_id="duplicate-logical-run")

        self.assertFalse(
            (self.publication_directory / "duplicate-logical-run").exists()
        )
        self.assertFalse(pipeline.current_plan_path.exists())


if __name__ == "__main__":
    unittest.main()
