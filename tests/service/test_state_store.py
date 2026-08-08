#!/usr/bin/env python3
"""Tests for persistent service fingerprints and full-scan state."""

from __future__ import annotations

import copy
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

from albumai_service.fingerprints import (  # noqa: E402
    MEMBERSHIP_FINGERPRINT_VERSION,
    PREVIEW_FINGERPRINT_VERSION,
    compute_asset_fingerprints,
)
from albumai_service.state import (  # noqa: E402
    SNAPSHOT_SCHEMA_VERSION,
    AssetStateStore,
)


def make_asset(asset_id: str, *, city: str = "Example City") -> dict:
    return {
        "id": asset_id,
        "ownerId": "owner-primary",
        "type": "IMAGE",
        "checksum": f"checksum-{asset_id}",
        "updatedAt": "2030-01-02T12:00:00Z",
        "fileCreatedAt": "2030-01-01T10:00:00Z",
        "localDateTime": "2030-01-01T11:00:00+01:00",
        "originalFileName": f"{asset_id}.jpg",
        "originalPath": f"/upload/{asset_id}.jpg",
        "duplicateId": None,
        "livePhotoVideoId": None,
        "people": [
            {"id": "person-b", "name": "Person B"},
            {"id": "person-a", "name": "Person A"},
        ],
        "exifInfo": {
            "country": "Exampleland",
            "city": city,
            "latitude": 10.0,
            "longitude": 20.0,
            "make": "Example Camera",
            "model": "Model One",
        },
    }


class FingerprintTests(unittest.TestCase):
    def test_fingerprints_are_stable_and_semantically_separate(self) -> None:
        asset = make_asset("asset-1")
        reordered = dict(reversed(list(asset.items())))
        reordered["people"] = list(reversed(asset["people"]))

        base = compute_asset_fingerprints(asset, {"size": "preview", "edited": True})
        same = compute_asset_fingerprints(
            reordered, {"edited": True, "size": "preview"}
        )

        self.assertEqual(base, same)
        self.assertEqual(base.membership.version, MEMBERSHIP_FINGERPRINT_VERSION)
        self.assertEqual(base.preview.version, PREVIEW_FINGERPRINT_VERSION)
        self.assertTrue(base.membership.tagged.startswith(MEMBERSHIP_FINGERPRINT_VERSION))
        self.assertTrue(base.preview.tagged.startswith(PREVIEW_FINGERPRINT_VERSION))

        changed_people = copy.deepcopy(asset)
        changed_people["people"].append({"id": "person-c", "name": "Person C"})
        people_fingerprints = compute_asset_fingerprints(
            changed_people, {"size": "preview", "edited": True}
        )
        self.assertNotEqual(base.membership, people_fingerprints.membership)
        self.assertEqual(base.preview, people_fingerprints.preview)

        changed_rendering = compute_asset_fingerprints(
            asset, {"size": "thumbnail", "edited": True}
        )
        self.assertEqual(base.membership, changed_rendering.membership)
        self.assertNotEqual(base.preview, changed_rendering.preview)

        renamed = copy.deepcopy(asset)
        renamed["originalFileName"] = "renamed.jpg"
        renamed_fingerprints = compute_asset_fingerprints(
            renamed, {"size": "preview", "edited": True}
        )
        self.assertEqual(base, renamed_fingerprints)

        irrelevant_exif_edit = copy.deepcopy(asset)
        irrelevant_exif_edit["exifInfo"].update(
            {
                "description": "A caption that does not affect album membership",
                "exposureTime": "1/250",
                "rating": 5,
            }
        )
        irrelevant_fingerprints = compute_asset_fingerprints(
            irrelevant_exif_edit, {"size": "preview", "edited": True}
        )
        self.assertEqual(base.membership, irrelevant_fingerprints.membership)

        irrelevant_person_edit = copy.deepcopy(asset)
        irrelevant_person_edit["people"][0].update(
            {
                "birthDate": "2000-01-01",
                "thumbnailPath": "/changed/face.jpg",
            }
        )
        person_fingerprints = compute_asset_fingerprints(
            irrelevant_person_edit, {"size": "preview", "edited": True}
        )
        self.assertEqual(base.membership, person_fingerprints.membership)


class AssetStateStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="immich-albumai-state-"
        )
        self.database_path = Path(self.temporary_directory.name) / "state.sqlite3"

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_composite_identity_change_detection_and_restart_snapshot(self) -> None:
        asset = make_asset("shared-id")
        preview_parameters = {"size": "preview", "edited": True}

        with AssetStateStore(self.database_path) as store:
            first = store.upsert_asset("server-a", asset, preview_parameters)
            self.assertTrue(first.created)
            self.assertTrue(first.membership_changed)
            self.assertTrue(first.preview_changed)

            unchanged = store.upsert_asset("server-a", asset, preview_parameters)
            self.assertFalse(unchanged.created)
            self.assertFalse(unchanged.membership_changed)
            self.assertFalse(unchanged.preview_changed)
            self.assertFalse(unchanged.metadata_changed)

            changed_metadata = copy.deepcopy(asset)
            changed_metadata["exifInfo"]["city"] = "Another City"
            changed = store.upsert_asset(
                "server-a", changed_metadata, preview_parameters
            )
            self.assertTrue(changed.membership_changed)
            self.assertFalse(changed.preview_changed)
            self.assertTrue(changed.metadata_changed)

            other_server = store.upsert_asset(
                "server-b", asset, preview_parameters
            )
            self.assertTrue(other_server.created)
            self.assertEqual(len(store.list_assets("server-a")), 1)
            self.assertEqual(len(store.list_assets("server-b")), 1)

        with AssetStateStore(self.database_path) as reopened:
            record = reopened.get_asset("server-a", "shared-id")
            self.assertIsNotNone(record)
            assert record is not None
            self.assertEqual(record.metadata["exifInfo"]["city"], "Another City")
            self.assertEqual(
                record.membership_fingerprint.version,
                MEMBERSHIP_FINGERPRINT_VERSION,
            )
            self.assertEqual(
                record.preview_fingerprint.version,
                PREVIEW_FINGERPRINT_VERSION,
            )
            snapshot = reopened.export_snapshot("server-a")
            self.assertEqual(snapshot["schemaVersion"], SNAPSHOT_SCHEMA_VERSION)
            self.assertEqual(snapshot["serverFingerprint"], "server-a")
            self.assertEqual(snapshot["fullScanGeneration"], 0)
            self.assertEqual(snapshot["assetCount"], 1)
            self.assertEqual(snapshot["assets"], [record.metadata])

    def test_incremental_page_uses_one_transaction_and_rolls_back_as_a_unit(
        self,
    ) -> None:
        with AssetStateStore(self.database_path) as store:
            statements: list[str] = []
            store._connection.set_trace_callback(statements.append)

            changes = store.upsert_assets(
                "server-a",
                [make_asset("asset-a"), make_asset("asset-b")],
            )

            self.assertEqual([change.created for change in changes], [True, True])
            self.assertEqual(
                sum(statement == "BEGIN IMMEDIATE" for statement in statements),
                1,
            )
            self.assertEqual(sum(statement == "COMMIT" for statement in statements), 1)
            self.assertEqual(
                [record.asset_id for record in store.list_assets("server-a")],
                ["asset-a", "asset-b"],
            )

            # A database error after the first row must roll back the whole
            # fetched page rather than expose a partially committed batch.
            store._connection.execute(
                """
                CREATE TRIGGER reject_asset_d
                BEFORE INSERT ON assets
                WHEN NEW.asset_id = 'asset-d'
                BEGIN
                    SELECT RAISE(ABORT, 'rejected test asset');
                END
                """
            )
            with self.assertRaisesRegex(sqlite3.IntegrityError, "rejected test asset"):
                store.upsert_assets(
                    "server-a",
                    [make_asset("asset-c"), make_asset("asset-d")],
                )
            self.assertEqual(
                [record.asset_id for record in store.list_assets("server-a")],
                ["asset-a", "asset-b"],
            )

    def test_full_scan_page_is_staged_in_one_transaction(self) -> None:
        with AssetStateStore(self.database_path) as store:
            scan = store.begin_full_scan("server-a")
            statements: list[str] = []
            store._connection.set_trace_callback(statements.append)

            staged_count = scan.stage_assets(
                [make_asset("asset-a"), make_asset("asset-b")]
            )

            self.assertEqual(staged_count, 2)
            self.assertEqual(
                sum(statement == "BEGIN IMMEDIATE" for statement in statements),
                1,
            )
            self.assertEqual(sum(statement == "COMMIT" for statement in statements), 1)
            result = store.complete_full_scan(scan.scan_id)
            self.assertEqual(result.asset_count, 2)
            self.assertEqual(
                [record.asset_id for record in store.list_assets("server-a")],
                ["asset-a", "asset-b"],
            )

    def test_failed_full_scan_does_not_change_committed_generation_or_assets(self) -> None:
        with AssetStateStore(self.database_path) as store:
            original_a = make_asset("asset-a", city="Original City")
            original_b = make_asset("asset-b")
            store.upsert_asset("server-a", original_a)
            store.upsert_asset("server-a", original_b)

            with self.assertRaisesRegex(RuntimeError, "simulated scan failure"):
                with store.full_scan("server-a") as scan:
                    scan.stage_asset(make_asset("asset-a", city="Uncommitted City"))
                    scan.stage_asset(make_asset("asset-c"))
                    raise RuntimeError("simulated scan failure")

            self.assertEqual(store.get_completed_full_generation("server-a"), 0)
            self.assertEqual(
                [record.asset_id for record in store.list_assets("server-a")],
                ["asset-a", "asset-b"],
            )
            record_a = store.get_asset("server-a", "asset-a")
            assert record_a is not None
            self.assertEqual(record_a.metadata["exifInfo"]["city"], "Original City")

    def test_successful_full_scan_replaces_one_generation_atomically(self) -> None:
        with AssetStateStore(self.database_path) as store:
            store.upsert_asset("server-a", make_asset("asset-a", city="Old City"))
            store.upsert_asset("server-a", make_asset("asset-b"))

            with store.full_scan("server-a") as scan:
                scan.stage_asset(make_asset("asset-a", city="New City"))
                scan.stage_asset(make_asset("asset-c"))

            self.assertIsNotNone(scan.result)
            assert scan.result is not None
            self.assertEqual(scan.result.generation, 1)
            self.assertEqual(scan.result.asset_count, 3)
            self.assertEqual(scan.result.removed_count, 0)
            self.assertEqual(store.get_completed_full_generation("server-a"), 1)
            self.assertEqual(
                [record.asset_id for record in store.list_assets("server-a")],
                ["asset-a", "asset-b", "asset-c"],
            )
            for record in (
                store.get_asset("server-a", "asset-a"),
                store.get_asset("server-a", "asset-c"),
            ):
                assert record is not None
                self.assertEqual(record.last_seen_full_generation, 1)
            record_a = store.get_asset("server-a", "asset-a")
            assert record_a is not None
            self.assertEqual(record_a.metadata["exifInfo"]["city"], "New City")
            self.assertEqual(store.export_snapshot("server-a")["assetCount"], 3)

            with store.full_scan("server-a") as confirmation:
                confirmation.stage_asset(make_asset("asset-a", city="New City"))
                confirmation.stage_asset(make_asset("asset-c"))

            assert confirmation.result is not None
            self.assertEqual(confirmation.result.generation, 2)
            self.assertEqual(confirmation.result.asset_count, 2)
            self.assertEqual(confirmation.result.removed_count, 1)
            self.assertEqual(
                [record.asset_id for record in store.list_assets("server-a")],
                ["asset-a", "asset-c"],
            )

    def test_reappearance_resets_the_consecutive_full_scan_tombstone(self) -> None:
        with AssetStateStore(self.database_path) as store:
            asset = make_asset("asset-a")
            store.upsert_asset("server-a", asset)

            with store.full_scan("server-a"):
                pass
            self.assertIsNotNone(store.get_asset("server-a", "asset-a"))

            # An incremental observation between authoritative scans breaks
            # the missing sequence and must clear the first tombstone.
            store.upsert_asset("server-a", asset)
            with store.full_scan("server-a"):
                pass
            self.assertIsNotNone(store.get_asset("server-a", "asset-a"))

            with store.full_scan("server-a"):
                pass
            self.assertIsNone(store.get_asset("server-a", "asset-a"))

    def test_restart_aborts_an_interrupted_staging_generation(self) -> None:
        store = AssetStateStore(self.database_path)
        store.upsert_asset("server-a", make_asset("asset-a"))
        interrupted = store.begin_full_scan("server-a")
        interrupted.stage_asset(make_asset("asset-b"))
        store.close()

        with AssetStateStore(self.database_path) as reopened:
            self.assertEqual(
                [record.asset_id for record in reopened.list_assets("server-a")],
                ["asset-a"],
            )
            with reopened.full_scan("server-a") as replacement:
                replacement.stage_asset(make_asset("asset-c"))
            self.assertEqual(
                [record.asset_id for record in reopened.list_assets("server-a")],
                ["asset-a", "asset-c"],
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
