#!/usr/bin/env python3
"""Focused publication and retention tests for the planning pipeline."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

from albumai_service.pipeline import (  # noqa: E402
    STAGING_MARKER_NAME,
    STAGING_SCHEMA_VERSION,
    PlanningPipeline,
)
from albumai_service.identity import AmbiguousPlanIdentity  # noqa: E402
from albumai_service.state import SNAPSHOT_SCHEMA_VERSION  # noqa: E402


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

    def runner(self, command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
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
        return subprocess.CompletedProcess(command, 0, "ok", "")

    def make_pipeline(self, retention: int = 2) -> PlanningPipeline:
        return PlanningPipeline(
            find_script_path=self.find_script,
            plan_script_path=self.plan_script,
            event_config_path=self.event_config,
            family_groups_path=self.family_groups,
            publication_directory=self.publication_directory,
            current_plan_path=self.root / "current" / "album-plan.json",
            run_retention_count=retention,
            runner=self.runner,
        )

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
