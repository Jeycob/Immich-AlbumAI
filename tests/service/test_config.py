#!/usr/bin/env python3
"""Focused validation tests for controller service configuration."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

from albumai_service.config import ConfigurationError, load_config  # noqa: E402


SHARED_USER_ID = "a1111111-b111-4111-8111-111111111111"


def valid_config() -> dict:
    return {
        "schemaVersion": "immich-albumai-service/v1",
        "immich": {
            "apiUrl": "http://immich.example.test:2283/api",
            "pageSize": 1000,
            "pageDelayMilliseconds": 250,
        },
        "scheduler": {
            "pollIntervalMinutes": 30,
            "incrementalOverlapMinutes": 10,
            "debounceMinutes": 45,
            "maximumDebounceMinutes": 180,
            "fullScanIntervalHours": 24,
            "reconciliationIntervalHours": 24,
            "retryIntervalMinutes": 5,
        },
        "planning": {
            "includeCurrentMonth": False,
            "runRetentionCount": 30,
            "workerCount": 2,
        },
        "albums": {
            "maximumRemovalFraction": 0.25,
            "shareWithUserIds": [SHARED_USER_ID],
            "sharedUserRole": "editor",
        },
        "healthPort": 8090,
    }


class ConfigurationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="immich-albumai-config-"
        )
        self.path = Path(self.temporary_directory.name) / "service.json"
        self.environment = patch.dict(
            os.environ, {"IMMICH_API_KEY": "test-api-key"}, clear=False
        )
        self.environment.start()

    def tearDown(self) -> None:
        self.environment.stop()
        self.temporary_directory.cleanup()

    def write(self, value: object) -> None:
        self.path.write_text(json.dumps(value), encoding="utf-8")

    def test_valid_configuration_exposes_runtime_limits(self) -> None:
        self.write(valid_config())

        config = load_config(self.path)

        self.assertEqual(config.immich.page_size, 1000)
        self.assertEqual(config.immich.page_delay_seconds, 0.25)
        self.assertEqual(config.scheduler.incremental_overlap_seconds, 600)
        self.assertEqual(config.scheduler.reconciliation_interval_seconds, 86400)
        self.assertEqual(config.planning_run_retention_count, 30)
        self.assertEqual(config.planning_worker_count, 2)
        self.assertEqual(config.reconcile.share_with_user_ids, (SHARED_USER_ID,))
        self.assertEqual(config.reconcile.shared_user_role, "editor")

    def test_additional_accounts_load_keys_from_configured_secret_files(self) -> None:
        partner_key_path = self.path.parent / "partner.key"
        child_key_path = self.path.parent / "child.key"
        partner_key_path.write_text("partner-secret-key\n", encoding="utf-8")
        child_key_path.write_text("child-secret-key\n", encoding="utf-8")
        value = valid_config()
        value["immich"]["additionalAccounts"] = [
            {"name": "Partner", "apiKeyFile": str(partner_key_path)},
            {"name": "Child", "apiKeyFile": str(child_key_path)},
        ]
        self.write(value)

        config = load_config(self.path)

        self.assertEqual(
            [
                (account.name, account.api_key)
                for account in config.immich.additional_accounts
            ],
            [
                ("Partner", "partner-secret-key"),
                ("Child", "child-secret-key"),
            ],
        )
        serialized_config = self.path.read_text(encoding="utf-8")
        self.assertNotIn("partner-secret-key", serialized_config)
        self.assertNotIn("child-secret-key", serialized_config)

    def test_missing_album_sharing_options_preserve_legacy_defaults(self) -> None:
        value = valid_config()
        del value["albums"]["shareWithUserIds"]
        del value["albums"]["sharedUserRole"]
        self.write(value)

        config = load_config(self.path)

        self.assertEqual(config.reconcile.share_with_user_ids, ())
        self.assertEqual(config.reconcile.shared_user_role, "viewer")

    def test_missing_worker_count_keeps_legacy_single_worker_default(self) -> None:
        value = valid_config()
        del value["planning"]["workerCount"]
        self.write(value)

        self.assertEqual(load_config(self.path).planning_worker_count, 1)

    def test_scheduler_defaults_use_low_impact_intervals(self) -> None:
        value = valid_config()
        value["scheduler"] = {}
        self.write(value)

        config = load_config(self.path)

        self.assertEqual(config.scheduler.debounce_seconds, 45 * 60)
        self.assertEqual(config.scheduler.maximum_debounce_seconds, 180 * 60)
        self.assertEqual(config.scheduler.reconciliation_interval_seconds, 24 * 60 * 60)

    def test_malformed_numeric_and_section_values_raise_configuration_error(self) -> None:
        cases = [
            ("root-array", []),
            ("scheduler-array", {"scheduler": []}),
            ("poll-not-number", {"scheduler": {"pollIntervalMinutes": "bad"}}),
            ("poll-not-finite", {"scheduler": {"pollIntervalMinutes": "NaN"}}),
            ("poll-boolean", {"scheduler": {"pollIntervalMinutes": True}}),
            (
                "full-scan-not-finite",
                {"scheduler": {"fullScanIntervalHours": "Infinity"}},
            ),
            (
                "reconciliation-too-frequent",
                {"scheduler": {"reconciliationIntervalHours": 0.5}},
            ),
            (
                "page-delay-not-number",
                {"immich": {"pageDelayMilliseconds": "bad"}},
            ),
            (
                "page-delay-not-finite",
                {"immich": {"pageDelayMilliseconds": "NaN"}},
            ),
            ("page-delay-negative", {"immich": {"pageDelayMilliseconds": -1}}),
            ("page-size-too-large", {"immich": {"pageSize": 1001}}),
            ("page-size-boolean", {"immich": {"pageSize": True}}),
            ("retention-zero", {"planning": {"runRetentionCount": 0}}),
            ("retention-string", {"planning": {"runRetentionCount": "30"}}),
            ("retention-boolean", {"planning": {"runRetentionCount": True}}),
            ("workers-zero", {"planning": {"workerCount": 0}}),
            ("workers-too-large", {"planning": {"workerCount": 4}}),
            ("workers-string", {"planning": {"workerCount": "2"}}),
            ("workers-boolean", {"planning": {"workerCount": True}}),
            (
                "removal-fraction-boolean",
                {"albums": {"maximumRemovalFraction": True}},
            ),
            (
                "include-current-not-boolean",
                {"planning": {"includeCurrentMonth": "false"}},
            ),
            ("marker-not-string", {"albums": {"markerPrefix": 123}}),
            (
                "marker-multiline",
                {"albums": {"markerPrefix": "managed\nother"}},
            ),
            (
                "marker-grammar-injection",
                {"albums": {"markerPrefix": "managed; logicalId=other"}},
            ),
            (
                "share-user-ids-not-list",
                {"albums": {"shareWithUserIds": SHARED_USER_ID}},
            ),
            (
                "share-user-id-not-string",
                {"albums": {"shareWithUserIds": [123]}},
            ),
            (
                "share-user-id-not-uuid",
                {"albums": {"shareWithUserIds": ["not-a-uuid"]}},
            ),
            (
                "share-user-id-not-canonical",
                {"albums": {"shareWithUserIds": [SHARED_USER_ID.upper()]}},
            ),
            (
                "share-user-id-duplicate",
                {
                    "albums": {
                        "shareWithUserIds": [SHARED_USER_ID, SHARED_USER_ID]
                    }
                },
            ),
            (
                "shared-user-role-invalid",
                {"albums": {"sharedUserRole": "owner"}},
            ),
            (
                "shared-user-role-not-string",
                {"albums": {"sharedUserRole": True}},
            ),
        ]
        baseline = valid_config()
        for name, overlay in cases:
            with self.subTest(name=name):
                if name == "root-array":
                    candidate = overlay
                else:
                    candidate = deepcopy(baseline)
                    for section, values in overlay.items():
                        if isinstance(values, dict) and isinstance(
                            candidate.get(section), dict
                        ):
                            candidate[section].update(values)
                        else:
                            candidate[section] = values
                self.write(candidate)
                with self.assertRaises(ConfigurationError):
                    load_config(self.path)

    def test_unknown_options_are_rejected_in_every_section(self) -> None:
        cases = [
            ("root", None, "unexpectedRootOption"),
            ("immich", "immich", "unexpectedImmichOption"),
            ("scheduler", "scheduler", "unexpectedSchedulerOption"),
            ("planning", "planning", "unexpectedPlanningOption"),
            ("albums-safety-typo", "albums", "maximumRemovalPerRun"),
        ]
        for name, section, option in cases:
            with self.subTest(name=name):
                candidate = deepcopy(valid_config())
                target = candidate if section is None else candidate[section]
                target[option] = 1
                self.write(candidate)
                with self.assertRaisesRegex(ConfigurationError, option):
                    load_config(self.path)


if __name__ == "__main__":
    unittest.main()
