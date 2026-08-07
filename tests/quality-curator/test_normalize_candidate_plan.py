#!/usr/bin/env python3
"""Contract tests for the production candidate-plan normalizer."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
CURATOR_PATH = REPOSITORY_ROOT / "src" / "quality-curator" / "curate.py"


def install_dependency_stubs() -> None:
    """Provide import-only stubs so this contract uses the Python stdlib alone."""

    imagehash = types.ModuleType("imagehash")
    numpy = types.ModuleType("numpy")

    requests = types.ModuleType("requests")
    requests.__path__ = []
    requests_adapters = types.ModuleType("requests.adapters")
    requests_adapters.HTTPAdapter = type("HTTPAdapter", (), {})
    requests.adapters = requests_adapters

    pil = types.ModuleType("PIL")
    pil.__path__ = []
    pil_image = types.ModuleType("PIL.Image")
    pil_image_ops = types.ModuleType("PIL.ImageOps")
    pil.Image = pil_image
    pil.ImageOps = pil_image_ops

    urllib3 = types.ModuleType("urllib3")
    urllib3.__path__ = []
    urllib3_util = types.ModuleType("urllib3.util")
    urllib3_util.__path__ = []
    urllib3_retry = types.ModuleType("urllib3.util.retry")
    urllib3_retry.Retry = type("Retry", (), {})
    urllib3.util = urllib3_util
    urllib3_util.retry = urllib3_retry

    stubs = {
        "imagehash": imagehash,
        "numpy": numpy,
        "requests": requests,
        "requests.adapters": requests_adapters,
        "PIL": pil,
        "PIL.Image": pil_image,
        "PIL.ImageOps": pil_image_ops,
        "urllib3": urllib3,
        "urllib3.util": urllib3_util,
        "urllib3.util.retry": urllib3_retry,
    }
    sys.modules.update(stubs)


def load_curator() -> Any:
    install_dependency_stubs()
    module_name = "immich_albumai_quality_curator_contract"
    spec = importlib.util.spec_from_file_location(module_name, CURATOR_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load production curator: {CURATOR_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


CURATOR = load_curator()


class NormalizeCandidatePlanContractTests(unittest.TestCase):
    def normalize(self, document: Any) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="immich-albumai-normalizer-") as root:
            source_path = Path(root) / "album-plan.json"
            source_path.write_text(json.dumps(document), encoding="utf-8")
            return CURATOR.normalize_candidate_plan(source_path, [])

    @staticmethod
    def versioned_plan(
        *,
        candidate_ids: list[str],
        membership_ids: list[str] | None = None,
        membership_count: int | None = None,
        quality_filtering_allowed: bool = False,
    ) -> dict[str, Any]:
        membership_ids = list(candidate_ids if membership_ids is None else membership_ids)
        membership_count = len(membership_ids) if membership_count is None else membership_count
        return {
            "schemaVersion": CURATOR.CANDIDATE_SCHEMA,
            "plans": [
                {
                    "planId": "trip:contract-trip",
                    "kind": "trip",
                    "proposedAlbumName": "Contract trip",
                    "eventId": "contract-trip",
                    "candidates": {
                        "count": len(candidate_ids),
                        "assetIds": candidate_ids,
                    },
                    "albumMembership": {
                        "policy": "all-trip-candidates",
                        "qualityFilteringAllowed": quality_filtering_allowed,
                        "count": membership_count,
                        "assetIds": membership_ids,
                    },
                }
            ],
        }

    def test_complete_trip_candidates_become_complete_album_membership(self) -> None:
        candidate_ids = ["trip-asset-a", "trip-asset-b", "trip-asset-c"]

        normalized = self.normalize(
            self.versioned_plan(candidate_ids=candidate_ids)
        )
        plan = normalized["plans"][0]
        membership = plan["albumMembership"]

        self.assertEqual(membership["policy"], "all-trip-candidates")
        self.assertFalse(membership["qualityFilteringAllowed"])
        self.assertEqual(membership["count"], len(candidate_ids))
        self.assertEqual(membership["assetIds"], candidate_ids)
        self.assertEqual(plan["candidates"]["assetIds"], candidate_ids)
        self.assertEqual(
            membership["assetIdsSha256"],
            plan["candidates"]["assetIdsSha256"],
        )

    def test_explicit_pruned_membership_is_rejected(self) -> None:
        document = self.versioned_plan(
            candidate_ids=["trip-asset-a", "trip-asset-b", "trip-asset-c"],
            membership_ids=["trip-asset-a", "trip-asset-c"],
        )

        with self.assertRaisesRegex(
            ValueError, "album membership must equal the complete candidate set"
        ):
            self.normalize(document)

    def test_mismatched_membership_count_is_rejected(self) -> None:
        document = self.versioned_plan(
            candidate_ids=["trip-asset-a", "trip-asset-b", "trip-asset-c"],
            membership_count=2,
        )

        with self.assertRaisesRegex(ValueError, "album membership count 2 != 3"):
            self.normalize(document)

    def test_legacy_array_defaults_to_complete_monthly_membership(self) -> None:
        candidate_ids = ["month-asset-a", "month-asset-b", "month-asset-c"]
        legacy_plan = [
            {
                "planId": "month:2030-01",
                "kind": "monthly-family",
                "proposedAlbumName": "Contract month",
                "month": "2030-01",
                "candidateCount": len(candidate_ids),
                "candidateAssetIds": candidate_ids,
            }
        ]

        normalized = self.normalize(legacy_plan)
        plan = normalized["plans"][0]
        membership = plan["albumMembership"]

        self.assertEqual(normalized["source"]["format"], "legacy-array")
        self.assertEqual(membership["policy"], "all-planner-candidates")
        self.assertFalse(membership["qualityFilteringAllowed"])
        self.assertEqual(membership["count"], len(candidate_ids))
        self.assertEqual(membership["assetIds"], candidate_ids)
        self.assertEqual(plan["candidates"]["assetIds"], candidate_ids)

    def test_quality_filtering_membership_is_rejected(self) -> None:
        document = self.versioned_plan(
            candidate_ids=["trip-asset-a", "trip-asset-b"],
            quality_filtering_allowed=True,
        )

        with self.assertRaisesRegex(
            ValueError, "quality filtering cannot change album membership"
        ):
            self.normalize(document)


if __name__ == "__main__":
    unittest.main(verbosity=2)
