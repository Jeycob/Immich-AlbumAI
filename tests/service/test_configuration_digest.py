#!/usr/bin/env python3
"""Regression tests for controller-code upgrade invalidation."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

from albumai_service.app import _configuration_digest  # noqa: E402
from albumai_service.config import ReconcileConfig  # noqa: E402


class ConfigurationDigestTests(unittest.TestCase):
    def test_controller_module_change_invalidates_persisted_work(self) -> None:
        with (
            tempfile.TemporaryDirectory(prefix="albumai-config-digest-") as root_text,
            tempfile.TemporaryDirectory(prefix="albumai-external-config-") as config_text,
        ):
            root = Path(root_text)
            scripts = root / "scripts"
            modules = root / "src" / "albumai_service"
            config_directory = Path(config_text)
            scripts.mkdir(parents=True)
            modules.mkdir(parents=True)

            event_config = config_directory / "event-engine.json"
            family_groups = config_directory / "family-groups.json"
            event_config.write_text("{}\n", encoding="utf-8")
            family_groups.write_text("{}\n", encoding="utf-8")
            (scripts / "Find-ImmichTrips.ps1").write_text(
                "Write-Output detector\n", encoding="utf-8"
            )
            (scripts / "New-ImmichAlbumPlan.ps1").write_text(
                "Write-Output planner\n", encoding="utf-8"
            )
            controller_module = modules / "identity.py"
            controller_module.write_text("ALGORITHM = 1\n", encoding="utf-8")

            config = SimpleNamespace(
                reconcile=ReconcileConfig(
                    mode="dry-run",
                    marker_prefix="managed:v1",
                    add_batch_size=100,
                    remove_batch_size=50,
                    maximum_removals_per_run=200,
                    maximum_removal_fraction=0.25,
                ),
                include_current_month=False,
                event_config_path=event_config,
                family_groups_path=family_groups,
            )

            before = _configuration_digest(config, root)
            controller_module.write_text("ALGORITHM = 2\n", encoding="utf-8")
            after = _configuration_digest(config, root)

            self.assertNotEqual(before, after)

            planner = scripts / "New-ImmichAlbumPlan.ps1"
            planner.write_text(
                "Write-Output updated-planner\n", encoding="utf-8"
            )
            after_planner_change = _configuration_digest(config, root)

            self.assertNotEqual(after, after_planner_change)


if __name__ == "__main__":
    unittest.main(verbosity=2)
