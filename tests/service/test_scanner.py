#!/usr/bin/env python3
"""Regression tests for incremental and authoritative Immich asset scans."""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from unittest import mock


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

from albumai_service.controller_state import ControllerState  # noqa: E402
from albumai_service.immich import MetadataQuery  # noqa: E402
from albumai_service.scanner import (  # noqa: E402
    ACTIVE_MEMBERSHIP_DIGEST_KEY,
    INCREMENTAL_CURSOR_KEY,
    SCANNER_PENDING_PLANNING_KEY,
    AssetScanner,
    export_combined_snapshot,
)
from albumai_service.state import AssetStateStore  # noqa: E402


OWNER_ID = "owner-primary"
INITIAL_SCAN_TIME = datetime(2030, 1, 2, 10, 0, tzinfo=timezone.utc)
INCREMENTAL_SCAN_TIME = datetime(2030, 1, 2, 11, 0, tzinfo=timezone.utc)


def make_asset(asset_id: str = "asset-a", *, owner_id: str = OWNER_ID) -> dict:
    return {
        "id": asset_id,
        "ownerId": owner_id,
        "type": "IMAGE",
        "checksum": f"checksum-{asset_id}",
        "createdAt": "2030-01-02T09:00:00.000Z",
        "updatedAt": "2030-01-02T09:30:00.000Z",
        "fileCreatedAt": "2029-12-15T10:00:00.000Z",
        "localDateTime": "2029-12-15T11:00:00+01:00",
        "originalFileName": f"{asset_id}.jpg",
        "originalPath": f"/upload/{asset_id}.jpg",
        "visibility": "timeline",
        "isTrashed": False,
        "isOffline": False,
        "deletedAt": None,
        "duplicateId": None,
        "livePhotoVideoId": None,
        "people": [{"id": "person-a", "name": "Person A"}],
        "exifInfo": {
            "country": "Czech Republic",
            "city": "Prague",
            "latitude": 50.0755,
            "longitude": 14.4378,
        },
    }


class FakeImmichClient:
    """Return an explicit asset batch for each scanner metadata request."""

    api_url = "https://photos.example/api"

    def __init__(self, owner_id: str = OWNER_ID) -> None:
        self.owner_id = owner_id
        self._batches: deque[tuple[list[dict], Exception | None]] = deque()
        self.queries: list[MetadataQuery] = []

    def queue_scan(self, assets: Iterable[dict]) -> None:
        self._batches.append((copy.deepcopy(list(assets)), None))

    def queue_partial_failure(
        self, assets: Iterable[dict], error: Exception
    ) -> None:
        self._batches.append((copy.deepcopy(list(assets)), error))

    def get_server_version(self) -> dict:
        return {"major": 3, "minor": 1, "patch": 0}

    def get_current_user(self) -> dict:
        return {"id": self.owner_id}

    def iter_metadata(self, query: MetadataQuery):
        self.queries.append(query)
        if not self._batches:
            raise AssertionError("No fake metadata batch was queued")
        assets, error = self._batches.popleft()
        yield from copy.deepcopy(assets)
        if error is not None:
            raise error


class AssetScannerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="immich-albumai-scanner-"
        )
        root = Path(self.temporary_directory.name)
        self.asset_store = AssetStateStore(root / "assets.sqlite3")
        self.controller_state = ControllerState(root / "controller.sqlite3")
        self.client = FakeImmichClient()
        self.scanner = AssetScanner(
            self.client, self.asset_store, self.controller_state
        )
        self.original = make_asset()
        self.client.queue_scan([self.original])
        initial = self.scanner.scan(full=True, now=INITIAL_SCAN_TIME)
        self.assertTrue(initial.full_scan)
        self.assertTrue(initial.requires_planning)
        self.identity = initial.identity
        self.server = initial.identity.fingerprint
        # Simulate the service durably enqueueing the initial planning run.
        self.controller_state.set_value(
            self.server, SCANNER_PENDING_PLANNING_KEY, "0"
        )

    def tearDown(self) -> None:
        self.asset_store.close()
        self.controller_state.close()
        self.temporary_directory.cleanup()

    def _incremental_scan(self, asset: dict):
        self.client.queue_scan([asset])
        return self.scanner.scan(now=INCREMENTAL_SCAN_TIME)

    @staticmethod
    def _mark_updated(asset: dict) -> dict:
        changed = copy.deepcopy(asset)
        changed["updatedAt"] = "2030-01-02T10:30:00.000Z"
        return changed

    def test_unchanged_incremental_overlap_does_not_request_planning(self) -> None:
        result = self._incremental_scan(self.original)

        self.assertFalse(result.full_scan)
        self.assertFalse(result.requires_planning)
        self.assertEqual(result.created_count, 0)
        self.assertEqual(result.membership_changed_count, 0)
        self.assertEqual(result.metadata_changed_count, 0)

    def test_pending_request_survives_an_unchanged_scan_until_acknowledged(self) -> None:
        changed = self._mark_updated(self.original)
        changed["exifInfo"]["city"] = "Brno"
        first = self._incremental_scan(changed)
        self.assertTrue(first.requires_planning)

        self.client.queue_scan([changed])
        unchanged = self.scanner.scan(
            now=datetime(2030, 1, 2, 12, 0, tzinfo=timezone.utc)
        )

        self.assertEqual(unchanged.membership_changed_count, 0)
        self.assertTrue(unchanged.requires_planning)
        self.assertEqual(
            self.controller_state.get_value(
                self.server, SCANNER_PENDING_PLANNING_KEY
            ),
            "1",
        )

    def test_partial_scan_failure_cannot_lose_a_metadata_change(self) -> None:
        original_digest = self.controller_state.get_value(
            self.server, ACTIVE_MEMBERSHIP_DIGEST_KEY
        )
        original_cursor = self.controller_state.get_value(
            self.server, INCREMENTAL_CURSOR_KEY
        )
        changed = self._mark_updated(self.original)
        changed["exifInfo"].update(
            {
                "latitude": 48.2082,
                "longitude": 16.3738,
                "country": "Austria",
                "city": "Vienna",
            }
        )
        self.client.queue_partial_failure(
            [changed], RuntimeError("connection dropped after first page")
        )

        with self.assertRaisesRegex(RuntimeError, "connection dropped"):
            self.scanner.scan(now=INCREMENTAL_SCAN_TIME)

        # The partial upsert is allowed, but no successful-scan watermark was
        # advanced. A retry therefore compares against the old durable digest.
        self.assertEqual(
            self.controller_state.get_value(
                self.server, ACTIVE_MEMBERSHIP_DIGEST_KEY
            ),
            original_digest,
        )
        self.assertEqual(
            self.controller_state.get_value(self.server, INCREMENTAL_CURSOR_KEY),
            original_cursor,
        )
        self.assertEqual(
            self.controller_state.get_value(
                self.server, SCANNER_PENDING_PLANNING_KEY
            ),
            "0",
        )

        self.client.queue_scan([])
        recovered = self.scanner.scan(
            now=datetime(2030, 1, 2, 12, 0, tzinfo=timezone.utc)
        )

        self.assertEqual(recovered.membership_changed_count, 0)
        self.assertTrue(recovered.requires_planning)
        self.assertNotEqual(recovered.membership_digest, original_digest)
        self.assertEqual(
            self.controller_state.get_value(
                self.server, SCANNER_PENDING_PLANNING_KEY
            ),
            "1",
        )

    def test_new_photo_requests_planning(self) -> None:
        new_photo = make_asset("asset-b")
        new_photo["createdAt"] = "2030-01-02T10:15:00.000Z"
        new_photo["updatedAt"] = "2030-01-02T10:15:00.000Z"

        result = self._incremental_scan(new_photo)

        self.assertTrue(result.requires_planning)
        self.assertEqual(result.created_count, 1)
        self.assertEqual(result.membership_changed_count, 1)
        self.assertEqual(result.active_asset_count, 2)

    def test_incremental_assets_are_written_in_bounded_batches(self) -> None:
        scanner = AssetScanner(
            self.client,
            self.asset_store,
            self.controller_state,
            write_batch_size=2,
        )
        new_assets = [make_asset(f"asset-{suffix}") for suffix in ("b", "c", "d")]
        self.client.queue_scan(new_assets)

        with mock.patch.object(
            self.asset_store,
            "upsert_assets",
            wraps=self.asset_store.upsert_assets,
        ) as upsert_pages:
            result = scanner.scan(now=INCREMENTAL_SCAN_TIME)

        self.assertEqual(
            [len(call.args[1]) for call in upsert_pages.call_args_list],
            [2, 1],
        )
        self.assertEqual(result.created_count, 3)
        self.assertEqual(result.active_asset_count, 4)

    def test_gps_change_requests_planning(self) -> None:
        changed = self._mark_updated(self.original)
        changed["exifInfo"]["latitude"] = 48.2082
        changed["exifInfo"]["longitude"] = 16.3738
        changed["exifInfo"]["country"] = "Austria"
        changed["exifInfo"]["city"] = "Vienna"

        result = self._incremental_scan(changed)

        self.assertTrue(result.requires_planning)
        self.assertEqual(result.membership_changed_count, 1)
        self.assertEqual(result.metadata_changed_count, 1)

    def test_irrelevant_exif_edit_is_stored_without_requesting_planning(self) -> None:
        changed = self._mark_updated(self.original)
        changed["exifInfo"].update(
            {
                "description": "Edited caption",
                "exposureTime": "1/250",
                "rating": 5,
            }
        )

        result = self._incremental_scan(changed)

        self.assertFalse(result.requires_planning)
        self.assertEqual(result.membership_changed_count, 0)
        self.assertEqual(result.metadata_changed_count, 1)
        stored = self.asset_store.get_asset(self.server, self.original["id"])
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored.metadata["exifInfo"]["description"], "Edited caption")
        self.assertEqual(stored.metadata["exifInfo"]["rating"], 5)

    def test_provenance_exif_edits_request_planning(self) -> None:
        edits = {
            "make": "Changed Camera Maker",
            "model": "Changed Camera Model",
            "lensModel": "Changed Lens",
            "modifyDate": "2030-01-02T10:31:00Z",
            "dateTimeOriginal": "2029-12-16T10:00:00Z",
        }
        current = copy.deepcopy(self.original)
        for index, (field, value) in enumerate(edits.items(), start=1):
            with self.subTest(field=field):
                changed = copy.deepcopy(current)
                changed["updatedAt"] = f"2030-01-02T10:{30 + index:02d}:00.000Z"
                changed["exifInfo"][field] = value
                self.client.queue_scan([changed])

                result = self.scanner.scan(
                    now=datetime(
                        2030, 1, 2, 11, index, tzinfo=timezone.utc
                    )
                )

                self.assertTrue(result.requires_planning)
                self.assertEqual(result.membership_changed_count, 1)
                self.controller_state.set_value(
                    self.server, SCANNER_PENDING_PLANNING_KEY, "0"
                )
                current = changed

    def test_capture_date_month_change_requests_planning(self) -> None:
        changed = self._mark_updated(self.original)
        changed["fileCreatedAt"] = "2030-01-15T10:00:00.000Z"
        changed["localDateTime"] = "2030-01-15T11:00:00+01:00"

        result = self._incremental_scan(changed)

        self.assertTrue(result.requires_planning)
        self.assertEqual(result.membership_changed_count, 1)

    def test_people_change_requests_planning(self) -> None:
        changed = self._mark_updated(self.original)
        changed["people"] = [
            {"id": "person-a", "name": "Person A"},
            {"id": "person-b", "name": "Person B"},
        ]

        result = self._incremental_scan(changed)

        self.assertTrue(result.requires_planning)
        self.assertEqual(result.membership_changed_count, 1)

    def test_combined_snapshot_merges_accounts_and_only_deduplicates_exact_bytes(
        self,
    ) -> None:
        second_owner = "owner-secondary"
        second_client = FakeImmichClient(second_owner)
        second_scanner = AssetScanner(
            second_client, self.asset_store, self.controller_state
        )
        exact_copy = make_asset("asset-a-copy", owner_id=second_owner)
        exact_copy["checksum"] = self.original["checksum"]
        edited_copy = make_asset("asset-a-edited", owner_id=second_owner)
        edited_copy["checksum"] = "checksum-edited-copy"
        unique = make_asset("asset-b", owner_id=second_owner)
        second_client.queue_scan([exact_copy, edited_copy, unique])
        second_result = second_scanner.scan(
            full=True,
            now=datetime(2030, 1, 3, 10, 0, tzinfo=timezone.utc),
        )

        output_path = Path(self.temporary_directory.name) / "household.json"
        exported = export_combined_snapshot(
            self.asset_store,
            output_path,
            (self.identity, second_result.identity),
        )
        payload = json.loads(output_path.read_text(encoding="utf-8"))

        self.assertEqual(exported.account_count, 2)
        self.assertEqual(exported.asset_count, 3)
        self.assertEqual(exported.deduplicated_count, 1)
        self.assertEqual(payload["accountCount"], 2)
        self.assertEqual(payload["deduplicatedExactCopies"], 1)
        self.assertEqual(
            [asset["id"] for asset in payload["assets"]],
            ["asset-a", "asset-a-edited", "asset-b"],
        )

    def test_incremental_scan_detects_archive_visibility_transition(self) -> None:
        archived = self._mark_updated(self.original)
        archived["visibility"] = "archive"

        result = self._incremental_scan(archived)

        self.assertTrue(result.requires_planning)
        self.assertEqual(result.active_asset_count, 0)
        incremental_query = self.client.queries[-1]
        self.assertIsNone(incremental_query.visibility)
        self.assertTrue(incremental_query.with_deleted)
        self.assertIsNotNone(incremental_query.updated_after)
        self.assertIsNotNone(incremental_query.updated_before)

    def test_full_scan_detects_exif_change_without_updated_at_change(self) -> None:
        changed = copy.deepcopy(self.original)
        unchanged_updated_at = changed["updatedAt"]
        changed["exifInfo"]["latitude"] = 64.1466
        changed["exifInfo"]["longitude"] = -21.9426
        changed["exifInfo"]["country"] = "Iceland"
        changed["exifInfo"]["city"] = "Reykjavik"
        self.assertEqual(changed["updatedAt"], unchanged_updated_at)
        self.client.queue_scan([changed])

        result = self.scanner.scan(
            full=True,
            now=datetime(2030, 1, 3, 10, 0, tzinfo=timezone.utc),
        )

        self.assertTrue(result.full_scan)
        self.assertTrue(result.requires_planning)
        self.assertEqual(result.created_count, 0)
        self.assertEqual(result.membership_changed_count, 1)
        self.assertEqual(result.metadata_changed_count, 1)

        # A full scan freezes the set of pre-existing rows at asset.createdAt.
        # Using updatedBefore here would temporarily omit an existing asset
        # changed during pagination and could incorrectly hard-remove it.
        full_query = self.client.queries[-1]
        self.assertEqual(full_query.created_before, "2030-01-03T10:00:00.000Z")
        self.assertIsNone(full_query.updated_before)
        self.assertIsNone(full_query.updated_after)
        self.assertEqual(full_query.visibility, "timeline")

    def test_full_scan_detects_people_change_without_updated_at_change(self) -> None:
        changed = copy.deepcopy(self.original)
        unchanged_updated_at = changed["updatedAt"]
        changed["people"] = [{"id": "person-b", "name": "Person B"}]
        self.assertEqual(changed["updatedAt"], unchanged_updated_at)
        self.client.queue_scan([changed])

        result = self.scanner.scan(
            full=True,
            now=datetime(2030, 1, 3, 10, 0, tzinfo=timezone.utc),
        )

        self.assertTrue(result.requires_planning)
        self.assertEqual(result.membership_changed_count, 1)
        self.assertEqual(result.metadata_changed_count, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
