from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SOURCE_ROOT = REPOSITORY_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from albumai_service.addon_entrypoint import run as run_addon_entrypoint  # noqa: E402
from albumai_service.addon_options import (  # noqa: E402
    AddonConfigurationError,
    load_event_defaults,
    prepare_config,
    write_runtime_files,
)


EVENT_DEFAULTS_PATH = REPOSITORY_ROOT / "config" / "event-engine.example.json"
SHARED_USER_ID = "a1111111-b111-4111-8111-111111111111"
SECOND_SHARED_USER_ID = "c2222222-d222-4222-8222-222222222222"


def valid_options() -> dict[str, object]:
    return {
        "immich": {
            "api_url": "http://192.0.2.20:8181/api/",
            "api_key": "test-secret-api-key-value",
            "page_size": 500,
            "page_delay_milliseconds": 500,
            "request_timeout_seconds": 120,
        },
        "scheduler": {
            "poll_interval_minutes": 30,
            "incremental_overlap_minutes": 10,
            "debounce_minutes": 45,
            "maximum_debounce_minutes": 180,
            "full_scan_interval_hours": 24,
            "reconciliation_interval_hours": 24,
            "retry_interval_minutes": 10,
        },
        "albums": {
            "mode": "dry-run",
            "marker_prefix": "Immich-AlbumAI managed:v1",
            "add_batch_size": 100,
            "remove_batch_size": 50,
            "maximum_removals_per_run": 200,
            "maximum_removal_fraction": 0.25,
            "share_with_user_ids": [SHARED_USER_ID, SECOND_SHARED_USER_ID],
            "shared_user_role": "editor",
        },
        "planning": {
            "include_current_month": False,
            "run_retention_count": 30,
        },
        "home": {
            "countries": ["Czech Republic"],
            "radius_km": 12,
            "city_exceptions": [
                "Poland|Example City",
                "Poland|Example City Two",
                "Slovakia|Bratislava",
            ],
        },
        "family": {
            "core": ["Primary User", "Partner", "Child"],
            "extended": ["Relative"],
            "friends": ["Friend"],
        },
        "trip_policy": {
            "minimum_gps_assets": 3,
            "minimum_span_hours": 2,
            "foreign_day_trip_maximum_hours": 36,
            "suppress_monthly_for_family_foreign_trip": True,
            "suppress_monthly_day_trips": False,
            "create_album_for_day_trips": False,
            "carry_suppressed_monthly_candidates_forward": True,
            "minimum_monthly_assets": 15,
        },
        "runtime": {
            "planning_workers": 2,
            "nice_level": 10,
            "ionice_idle": True,
        },
    }


class AddonOptionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.event_defaults = load_event_defaults(EVENT_DEFAULTS_PATH)

    def prepare(
        self,
        options: dict[str, object] | None = None,
        runtime: Path = Path("/run/albumai"),
        data: Path = Path("/data/albumai"),
    ):
        return prepare_config(
            valid_options() if options is None else options,
            event_defaults=self.event_defaults,
            runtime_directory=runtime,
            data_directory=data,
        )

    def test_maps_all_home_assistant_sections_to_runtime_contracts(self) -> None:
        prepared = self.prepare()

        self.assertEqual(
            prepared.service_config["immich"]["apiUrl"],
            "http://192.0.2.20:8181/api",
        )
        self.assertEqual(prepared.service_config["albums"]["mode"], "dry-run")
        self.assertEqual(
            prepared.service_config["scheduler"]["retryIntervalMinutes"], 10
        )
        self.assertEqual(
            prepared.event_config["home"]["cityExceptions"],
            [
                {
                    "country": "Poland",
                    "cities": ["Example City", "Example City Two"],
                },
                {"country": "Slovakia", "cities": ["Bratislava"]},
            ],
        )
        self.assertEqual(
            prepared.event_config["albums"]["minimumMonthlyAssets"], 15
        )
        self.assertEqual(
            prepared.family_groups["coreFamily"],
            ["Primary User", "Partner", "Child"],
        )
        self.assertEqual(prepared.nice_level, 10)
        self.assertTrue(prepared.ionice_idle)
        self.assertEqual(prepared.service_config["planning"]["workerCount"], 2)
        self.assertEqual(prepared.summary["planningWorkers"], 2)
        self.assertEqual(
            prepared.service_config["albums"]["shareWithUserIds"],
            [SHARED_USER_ID, SECOND_SHARED_USER_ID],
        )
        self.assertEqual(
            prepared.service_config["albums"]["sharedUserRole"], "editor"
        )
        self.assertEqual(prepared.summary["sharedUserCount"], 2)
        self.assertEqual(prepared.summary["sharedUserRole"], "editor")

    def test_missing_album_sharing_options_preserve_legacy_defaults(self) -> None:
        options = valid_options()
        del options["albums"]["share_with_user_ids"]  # type: ignore[index]
        del options["albums"]["shared_user_role"]  # type: ignore[index]

        prepared = self.prepare(options)

        self.assertEqual(
            prepared.service_config["albums"]["shareWithUserIds"], []
        )
        self.assertEqual(
            prepared.service_config["albums"]["sharedUserRole"], "viewer"
        )
        self.assertEqual(prepared.summary["sharedUserCount"], 0)
        self.assertEqual(prepared.summary["sharedUserRole"], "viewer")

    def test_secret_is_not_embedded_in_generated_json_or_summary(self) -> None:
        prepared = self.prepare()
        serialized = json.dumps(
            {
                "service": prepared.service_config,
                "event": prepared.event_config,
                "family": prepared.family_groups,
                "summary": prepared.summary,
            },
            ensure_ascii=False,
        )

        self.assertNotIn("test-secret-api-key-value", serialized)
        self.assertEqual(
            prepared.service_config["immich"]["apiKeyFile"],
            "/run/albumai/immich_api_key",
        )

    def test_runtime_files_are_private_and_secret_is_separate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            runtime = Path(temporary) / "runtime"
            prepared = self.prepare(runtime=runtime)
            files = write_runtime_files(prepared, runtime)

            self.assertEqual(
                files["secret"].read_text(encoding="utf-8").strip(),
                "test-secret-api-key-value",
            )
            if os.name == "posix":
                for path in files.values():
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), stat.S_IRUSR)
            for name in ("service", "event", "family"):
                self.assertNotIn(
                    "test-secret-api-key-value",
                    files[name].read_text(encoding="utf-8"),
                )

    def test_additional_account_keys_are_written_only_to_separate_secret_files(
        self,
    ) -> None:
        options = valid_options()
        options["additional_accounts"] = [
            {"name": "Partner", "api_key": "partner-secret-key"},
            {"name": "Child", "api_key": "child-secret-key"},
        ]

        with tempfile.TemporaryDirectory() as temporary:
            runtime = Path(temporary) / "runtime"
            prepared = self.prepare(options, runtime=runtime)
            files = write_runtime_files(prepared, runtime)

            self.assertEqual(prepared.summary["immichAccountCount"], 3)
            self.assertEqual(
                prepared.service_config["immich"]["additionalAccounts"],
                [
                    {
                        "name": "Partner",
                        "apiKeyFile": (runtime / "immich_api_key_1").as_posix(),
                    },
                    {
                        "name": "Child",
                        "apiKeyFile": (runtime / "immich_api_key_2").as_posix(),
                    },
                ],
            )
            self.assertEqual(
                files["secret_1"].read_text(encoding="utf-8").strip(),
                "partner-secret-key",
            )
            self.assertEqual(
                files["secret_2"].read_text(encoding="utf-8").strip(),
                "child-secret-key",
            )

            generated_json = "\n".join(
                files[name].read_text(encoding="utf-8")
                for name in ("service", "event", "family")
            )
            for secret in (
                "test-secret-api-key-value",
                "partner-secret-key",
                "child-secret-key",
            ):
                self.assertNotIn(secret, generated_json)

    def test_additional_accounts_require_unique_names_and_keys(self) -> None:
        for label, accounts in (
            (
                "duplicate name",
                [
                    {"name": "Partner", "api_key": "partner-secret-one"},
                    {"name": "partner", "api_key": "partner-secret-two"},
                ],
            ),
            (
                "duplicate API key",
                [
                    {
                        "name": "Partner",
                        "api_key": "test-secret-api-key-value",
                    }
                ],
            ),
        ):
            with self.subTest(label=label):
                options = valid_options()
                options["additional_accounts"] = accounts
                with self.assertRaisesRegex(AddonConfigurationError, label):
                    self.prepare(options)

    def test_prepare_only_entrypoint_redacts_secret_from_logs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            options_path = root / "options.json"
            options_path.write_text(
                json.dumps(valid_options(), ensure_ascii=False), encoding="utf-8"
            )
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                exit_code = run_addon_entrypoint(
                    [
                        "--options",
                        str(options_path),
                        "--runtime-directory",
                        str(root / "runtime"),
                        "--data-directory",
                        str(root / "data"),
                        "--event-defaults",
                        str(EVENT_DEFAULTS_PATH),
                        "--prepare-only",
                    ]
                )

            self.assertEqual(exit_code, 0)
            self.assertIn('"event": "addon-config-ready"', output.getvalue())
            self.assertNotIn("test-secret-api-key-value", output.getvalue())

    def test_rejects_unknown_options(self) -> None:
        options = valid_options()
        options["unexpected"] = True
        with self.assertRaisesRegex(AddonConfigurationError, "Unknown root"):
            self.prepare(options)

        options = valid_options()
        options["immich"]["unexpected"] = True  # type: ignore[index]
        with self.assertRaisesRegex(AddonConfigurationError, "Unknown immich"):
            self.prepare(options)

    def test_rejects_credentials_query_and_missing_api_suffix_in_url(self) -> None:
        invalid_urls = [
            "http://user:password@immich.local/api",
            "http://immich.local/api?token=secret",
            "http://immich.local:8181",
            "file:///tmp/immich/api",
        ]
        for invalid_url in invalid_urls:
            with self.subTest(invalid_url=invalid_url):
                options = valid_options()
                options["immich"]["api_url"] = invalid_url  # type: ignore[index]
                with self.assertRaises(AddonConfigurationError):
                    self.prepare(options)

    def test_rejects_blank_or_multiline_api_key_without_echoing_it(self) -> None:
        for invalid_key in ("", "abc", "secret-value\nleak"):
            with self.subTest(invalid_key=invalid_key):
                options = valid_options()
                options["immich"]["api_key"] = invalid_key  # type: ignore[index]
                with self.assertRaises(AddonConfigurationError) as raised:
                    self.prepare(options)
                if invalid_key:
                    self.assertNotIn(invalid_key, str(raised.exception))

    def test_rejects_malformed_city_exception(self) -> None:
        options = valid_options()
        options["home"]["city_exceptions"] = ["Poland/Example City"]  # type: ignore[index]
        with self.assertRaisesRegex(AddonConfigurationError, r"Country\|City"):
            self.prepare(options)

    def test_rejects_duplicate_person_across_groups(self) -> None:
        options = valid_options()
        options["family"]["friends"] = ["partner"]  # type: ignore[index]
        with self.assertRaisesRegex(AddonConfigurationError, "cannot appear"):
            self.prepare(options)

    def test_rejects_debounce_maximum_smaller_than_quiet_period(self) -> None:
        options = valid_options()
        options["scheduler"]["debounce_minutes"] = 60  # type: ignore[index]
        options["scheduler"]["maximum_debounce_minutes"] = 30  # type: ignore[index]
        with self.assertRaisesRegex(
            AddonConfigurationError, "maximum_debounce_minutes"
        ):
            self.prepare(options)

    def test_rejects_planning_workers_outside_supported_range(self) -> None:
        for value in (0, 4, True, "2"):
            with self.subTest(value=value):
                options = valid_options()
                options["runtime"]["planning_workers"] = value  # type: ignore[index]
                with self.assertRaisesRegex(
                    AddonConfigurationError, "planning_workers"
                ):
                    self.prepare(options)

    def test_rejects_invalid_shared_user_ids_and_roles(self) -> None:
        cases = [
            ("not-list", SHARED_USER_ID, "share_with_user_ids"),
            ("not-string", [123], "canonical UUID"),
            ("invalid", ["not-a-uuid"], "canonical UUID"),
            ("uppercase", [SHARED_USER_ID.upper()], "canonical UUID"),
            ("whitespace", [f" {SHARED_USER_ID}"], "canonical UUID"),
            (
                "duplicate",
                [SHARED_USER_ID, SHARED_USER_ID],
                "duplicate UUIDs",
            ),
        ]
        for name, value, message in cases:
            with self.subTest(name=name):
                options = valid_options()
                options["albums"]["share_with_user_ids"] = value  # type: ignore[index]
                with self.assertRaisesRegex(AddonConfigurationError, message):
                    self.prepare(options)

        for role in ("owner", "Viewer", True):
            with self.subTest(role=role):
                options = valid_options()
                options["albums"]["shared_user_role"] = role  # type: ignore[index]
                with self.assertRaisesRegex(
                    AddonConfigurationError, "shared_user_role"
                ):
                    self.prepare(options)

    def test_invalid_validation_does_not_overwrite_last_runtime_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            runtime = Path(temporary) / "runtime"
            prepared = self.prepare(runtime=runtime)
            files = write_runtime_files(prepared, runtime)
            before = {name: path.read_bytes() for name, path in files.items()}

            invalid = valid_options()
            invalid["scheduler"]["poll_interval_minutes"] = 1  # type: ignore[index]
            with self.assertRaises(AddonConfigurationError):
                self.prepare(invalid, runtime=runtime)

            self.assertEqual(
                before, {name: path.read_bytes() for name, path in files.items()}
            )


if __name__ == "__main__":
    unittest.main()
