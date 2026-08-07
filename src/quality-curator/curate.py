#!/usr/bin/env python3
"""Read-only quality recommendation generator for Immich album plans.

The program intentionally implements only two API operations:

* POST /search/metadata (a read-only search)
* GET  /assets/{id}/thumbnail

It cannot create albums or mutate assets. Every authoritative candidate remains
an album member. Quality scores only produce optional highlight suggestions for
future memories or album-cover review.
"""

from __future__ import annotations

import argparse
import bisect
import csv
import gc
import hashlib
import html
import json
import math
import os
import platform
import random
import shutil
import sys
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote

import imagehash
import numpy as np
import requests
from PIL import Image, ImageOps
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


VERSION = "0.2.0"
CANDIDATE_SCHEMA = "immich-ai-album-candidates/v2"
RECOMMENDATION_SCHEMA = "immich-ai-album-recommendations/v2"
CONFIG_SCHEMA = "immich-quality-curator-config/v2"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(value: datetime | None = None) -> str:
    value = value or utc_now()
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def log(message: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {message}", flush=True)


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def sha256_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return "sha256:" + digest.hexdigest()


def stable_hash(value: Any) -> str:
    return sha256_bytes(canonical_bytes(value))


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".tmp-{os.getpid()}")
    with temporary.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def atomic_write_json(path: Path, value: Any) -> None:
    data = json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
    atomic_write_bytes(path, data)


def parse_time(value: Any) -> datetime:
    text = str(value or "").strip()
    if not text:
        raise ValueError("missing capture time")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def asset_time(asset: dict[str, Any]) -> datetime:
    return parse_time(asset.get("localDateTime") or asset.get("fileCreatedAt"))


def as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def unique_strings(values: Iterable[Any]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def normalize_candidate_plan(
    source_path: Path, requested_plan_ids: list[str]
) -> dict[str, Any]:
    raw_bytes = source_path.read_bytes()
    parsed = json.loads(raw_bytes.decode("utf-8-sig"))

    if isinstance(parsed, dict) and parsed.get("schemaVersion") == CANDIDATE_SCHEMA:
        source_plans = as_list(parsed.get("plans"))
        source_format = CANDIDATE_SCHEMA
    elif isinstance(parsed, list):
        source_plans = parsed
        source_format = "legacy-array"
    elif isinstance(parsed, dict) and parsed.get("planId"):
        source_plans = [parsed]
        source_format = "legacy-object"
    else:
        raise ValueError("Unsupported album-plan JSON shape")

    by_id: dict[str, dict[str, Any]] = {}
    for plan in source_plans:
        plan_id = str(plan.get("planId") or "").strip()
        if not plan_id:
            raise ValueError("Candidate plan has an empty planId")
        if plan_id in by_id:
            raise ValueError(f"Duplicate planId: {plan_id}")
        by_id[plan_id] = plan

    processed_plan_ids = requested_plan_ids or sorted(by_id)
    missing_plans = sorted(set(processed_plan_ids) - set(by_id))
    if missing_plans:
        raise ValueError("Unknown planId(s): " + ", ".join(missing_plans))

    normalized_plans: list[dict[str, Any]] = []
    all_asset_owners: dict[str, str] = {}
    for plan_id in processed_plan_ids:
        plan = by_id[plan_id]
        candidate_container = plan.get("candidates") or {}
        asset_ids = unique_strings(
            candidate_container.get("assetIds") or plan.get("candidateAssetIds") or []
        )
        if not asset_ids:
            raise ValueError(f"Plan {plan_id} contains no candidate assets")

        expected_count = plan.get("candidateCount")
        if expected_count is None:
            expected_count = candidate_container.get("count")
        if expected_count is not None and int(expected_count) != len(asset_ids):
            raise ValueError(
                f"Plan {plan_id}: candidate count {expected_count} != {len(asset_ids)}"
            )

        for asset_id in asset_ids:
            previous = all_asset_owners.get(asset_id)
            if previous and previous != plan_id:
                raise ValueError(
                    f"Asset {asset_id} is present in both {previous} and {plan_id}"
                )
            all_asset_owners[asset_id] = plan_id

        kind = str(plan.get("kind") or "")
        membership_container = plan.get("albumMembership") or {}
        if "assetIds" in membership_container:
            membership_ids = unique_strings(membership_container.get("assetIds"))
        elif plan.get("albumAssetIds") is not None:
            membership_ids = unique_strings(plan.get("albumAssetIds"))
        else:
            membership_ids = list(asset_ids)
        if len(membership_ids) != len(asset_ids) or set(membership_ids) != set(asset_ids):
            raise ValueError(
                f"Plan {plan_id}: album membership must equal the complete candidate set"
            )
        expected_membership_count = membership_container.get("count")
        if (
            expected_membership_count is not None
            and int(expected_membership_count) != len(membership_ids)
        ):
            raise ValueError(
                f"Plan {plan_id}: album membership count "
                f"{expected_membership_count} != {len(membership_ids)}"
            )
        expected_membership_policy = (
            "all-trip-candidates" if kind == "trip" else "all-planner-candidates"
        )
        membership_policy = str(
            membership_container.get("policy")
            or plan.get("albumMembershipPolicy")
            or expected_membership_policy
        )
        if membership_policy != expected_membership_policy:
            raise ValueError(
                f"Plan {plan_id}: membership policy '{membership_policy}' must be "
                f"'{expected_membership_policy}'"
            )
        if bool(membership_container.get("qualityFilteringAllowed", False)):
            raise ValueError(
                f"Plan {plan_id}: quality filtering cannot change album membership"
            )

        stable_fields = {
            "planId": plan_id,
            "kind": kind,
            "eventId": plan.get("eventId"),
            "month": plan.get("month"),
            "windowStart": plan.get("windowStart"),
            "windowEndExclusive": plan.get("windowEndExclusive")
            or plan.get("windowEnd"),
            "assetIds": sorted(asset_ids),
            "albumMembershipPolicy": membership_policy,
        }
        revision = stable_hash(stable_fields)
        normalized_plans.append(
            {
                "planId": plan_id,
                "candidateRevision": revision,
                "kind": kind,
                "proposedAlbumName": plan.get("proposedAlbumName"),
                "eventId": plan.get("eventId"),
                "month": plan.get("month"),
                "windowStart": plan.get("windowStart"),
                "windowEndExclusive": plan.get("windowEndExclusive")
                or plan.get("windowEnd"),
                "provenance": {
                    "participantType": plan.get("participantType"),
                    "tripType": plan.get("tripType"),
                    "sourceMonths": as_list(plan.get("sourceMonths")),
                    "sourceDays": as_list(plan.get("sourceDays")),
                    "familyFaceAssetCount": plan.get("familyFaceAssetCount"),
                    "carriedCandidateCount": plan.get("carriedCandidateCount"),
                },
                "candidates": {
                    "count": len(asset_ids),
                    "assetIdsSha256": stable_hash(sorted(asset_ids)),
                    "assetIds": asset_ids,
                },
                "albumMembership": {
                    "policy": membership_policy,
                    "qualityFilteringAllowed": False,
                    "count": len(membership_ids),
                    "assetIdsSha256": stable_hash(sorted(membership_ids)),
                    "assetIds": membership_ids,
                },
            }
        )

    return {
        "schemaVersion": CANDIDATE_SCHEMA,
        "manifestId": "candidate-" + stable_hash(
            {
                "sourceSha256": sha256_bytes(raw_bytes),
                "planIds": processed_plan_ids,
            }
        ).split(":", 1)[1][:20],
        "generatedAt": iso_utc(),
        "generator": {
            "name": "quality-curator legacy adapter",
            "version": VERSION,
        },
        "source": {
            "path": str(source_path),
            "format": source_format,
            "sha256": sha256_bytes(raw_bytes),
        },
        "plans": normalized_plans,
    }


class ImmichReadOnlyClient:
    """Narrow API client with no mutation-capable method."""

    def __init__(self, base_url: str, api_key: str, timeout_seconds: int) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout_seconds = timeout_seconds
        self._thread_local = threading.local()

    def _session(self) -> requests.Session:
        session = getattr(self._thread_local, "session", None)
        if session is None:
            session = requests.Session()
            retries = Retry(
                total=4,
                connect=4,
                read=4,
                status=4,
                backoff_factor=0.5,
                status_forcelist=(429, 500, 502, 503, 504),
                allowed_methods=frozenset(("GET", "POST")),
            )
            session.mount("http://", HTTPAdapter(max_retries=retries))
            session.mount("https://", HTTPAdapter(max_retries=retries))
            session.headers.update(
                {"x-api-key": self.api_key, "Accept": "application/json"}
            )
            self._thread_local.session = session
        return session

    def scan_metadata(
        self, required_ids: set[str], page_size: int
    ) -> tuple[dict[str, dict[str, Any]], str]:
        found: dict[str, dict[str, Any]] = {}
        created_before = iso_utc()
        page = 1
        while True:
            body = {
                "page": page,
                "size": page_size,
                "order": "asc",
                "withExif": True,
                "withPeople": True,
                "withDeleted": False,
                "createdBefore": created_before,
            }
            response = self._session().post(
                self.base_url + "/search/metadata",
                json=body,
                timeout=self.timeout_seconds,
            )
            response.raise_for_status()
            payload = response.json()
            assets_payload = payload.get("assets") or {}
            items = as_list(assets_payload.get("items"))
            for asset in items:
                asset_id = str(asset.get("id") or "")
                if asset_id in required_ids:
                    found[asset_id] = asset
            log(
                f"Immich metadata page {page}: {len(items)} items; "
                f"matched {len(found)}/{len(required_ids)}"
            )
            if len(found) == len(required_ids):
                break
            if not items:
                break
            next_page = assets_payload.get("nextPage")
            if not next_page and len(items) < page_size:
                break
            page += 1
            if page > 10000:
                raise RuntimeError("Immich pagination safety limit exceeded")

        missing = sorted(required_ids - set(found))
        if missing:
            preview = ", ".join(missing[:10])
            raise RuntimeError(
                f"Immich metadata is missing {len(missing)} candidate asset(s): {preview}"
            )
        return found, created_before

    def download_preview(
        self,
        asset: dict[str, Any],
        cache_dir: Path,
        size: str,
        edited: bool,
        maximum_bytes: int,
    ) -> Path:
        asset_id = str(asset["id"])
        fingerprint = stable_hash(
            {
                "id": asset_id,
                "checksum": asset.get("checksum"),
                "thumbhash": asset.get("thumbhash"),
                "updatedAt": asset.get("updatedAt"),
                "size": size,
                "edited": edited,
            }
        ).split(":", 1)[1][:16]
        shard = cache_dir / "previews" / asset_id[:2]
        shard.mkdir(parents=True, exist_ok=True)
        base_name = f"{asset_id}-{fingerprint}"
        existing = list(shard.glob(base_name + ".*"))
        if existing and existing[0].stat().st_size > 0:
            return existing[0]

        url = self.base_url + f"/assets/{asset_id}/thumbnail"
        response = self._session().get(
            url,
            params={"size": size, "edited": str(edited).lower()},
            headers={"Accept": "image/*"},
            timeout=self.timeout_seconds,
            stream=True,
        )
        response.raise_for_status()
        content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
        extension = {
            "image/jpeg": ".jpg",
            "image/png": ".png",
            "image/webp": ".webp",
            "image/avif": ".avif",
        }.get(content_type, ".img")
        destination = shard / (base_name + extension)
        temporary = destination.with_name(
            destination.name + f".tmp-{os.getpid()}-{threading.get_ident()}"
        )
        total = 0
        try:
            with temporary.open("wb") as handle:
                for block in response.iter_content(1024 * 128):
                    if not block:
                        continue
                    total += len(block)
                    if total > maximum_bytes:
                        raise RuntimeError(
                            f"Preview {asset_id} exceeds {maximum_bytes} bytes"
                        )
                    handle.write(block)
            if total == 0:
                raise RuntimeError(f"Preview {asset_id} is empty")
            os.replace(temporary, destination)
        finally:
            if temporary.exists():
                temporary.unlink()
        return destination


def load_core_names(path: Path | None) -> set[str]:
    if path is None or not path.exists():
        return set()
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    return {str(name).strip().casefold() for name in payload.get("coreFamily", [])}


def image_features(path: Path, asset: dict[str, Any], core_names: set[str]) -> dict[str, Any]:
    with Image.open(path) as opened:
        image = ImageOps.exif_transpose(opened).convert("RGB")
        working = image.copy()
        working.thumbnail((768, 768), Image.Resampling.LANCZOS)
        array = np.asarray(working, dtype=np.float32)

    gray = (
        array[:, :, 0] * 0.2126
        + array[:, :, 1] * 0.7152
        + array[:, :, 2] * 0.0722
    )
    gx = np.diff(gray, axis=1)
    gy = np.diff(gray, axis=0)
    sharpness = math.log1p(float(np.mean(gx * gx) + np.mean(gy * gy)))
    dark_clip = float(np.mean(gray <= 8.0))
    bright_clip = float(np.mean(gray >= 247.0))
    midtone = float(np.mean((gray >= 20.0) & (gray <= 235.0)))
    exposure = max(0.0, 1.0 - 2.5 * (dark_clip + bright_clip)) * (
        0.70 + 0.30 * midtone
    )

    histogram_gray, _ = np.histogram(gray, bins=64, range=(0, 256))
    probability = histogram_gray.astype(np.float64)
    probability /= max(1.0, probability.sum())
    nonzero = probability[probability > 0]
    entropy = float(-(nonzero * np.log2(nonzero)).sum() / 6.0)

    color_histogram: list[float] = []
    for channel in range(3):
        values, _ = np.histogram(array[:, :, channel], bins=16, range=(0, 256))
        normalized = values.astype(np.float64)
        normalized /= max(1.0, normalized.sum())
        color_histogram.extend(float(value) for value in normalized)

    exif = asset.get("exifInfo") or {}
    width = int(exif.get("exifImageWidth") or image.width or 0)
    height = int(exif.get("exifImageHeight") or image.height or 0)
    people = unique_strings(
        person.get("name") for person in as_list(asset.get("people")) if isinstance(person, dict)
    )
    core_people = [name for name in people if name.casefold() in core_names]

    return {
        "phash": str(imagehash.phash(working, hash_size=8)),
        "sharpnessRaw": sharpness,
        "exposureRaw": exposure,
        "entropyRaw": entropy,
        "darkClipFraction": dark_clip,
        "brightClipFraction": bright_clip,
        "resolutionMegapixels": (width * height) / 1_000_000.0,
        "previewWidth": int(image.width),
        "previewHeight": int(image.height),
        "colorHistogram": color_histogram,
        "people": people,
        "corePeople": core_people,
    }


def mock_model_scores(feature: dict[str, Any], asset_id: str) -> dict[str, float]:
    # Deterministic integration-only substitute; never presented as real AI output.
    noise = int(hashlib.sha256(asset_id.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    technical = (
        0.38 * min(1.0, feature["sharpnessRaw"] / 10.0)
        + 0.34 * feature["exposureRaw"]
        + 0.18 * feature["entropyRaw"]
        + 0.10 * noise
    )
    aesthetic = (
        0.30 * feature["exposureRaw"]
        + 0.35 * feature["entropyRaw"]
        + 0.20 * min(1.0, feature["sharpnessRaw"] / 10.0)
        + 0.15 * (1.0 - noise)
    )
    return {"musiq-spaq": technical, "musiq-ava": aesthetic}


def run_model_scoring(
    records: list[dict[str, Any]],
    model_names: list[str],
    device: str,
    mock_models: bool,
) -> dict[str, Any]:
    versions: dict[str, Any] = {"mockModels": mock_models}
    if mock_models:
        for record in records:
            record["modelScores"] = mock_model_scores(
                record["features"], record["assetId"]
            )
        versions["pyiqa"] = None
        versions["torch"] = None
        return versions

    import pyiqa
    import torch

    if device == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("CUDA was requested, but torch.cuda.is_available() is false")
    torch.set_grad_enabled(False)
    if hasattr(torch, "set_float32_matmul_precision"):
        torch.set_float32_matmul_precision("high")
    versions.update(
        {
            "pyiqa": getattr(pyiqa, "__version__", "unknown"),
            "torch": torch.__version__,
            "cudaRuntime": torch.version.cuda,
            "gpu": torch.cuda.get_device_name(0) if device == "cuda" else None,
        }
    )
    for record in records:
        record["modelScores"] = {}

    for model_name in model_names:
        log(f"Loading model {model_name} on {device}")
        metric = pyiqa.create_metric(model_name, device=device)
        lower_better = bool(getattr(metric, "lower_better", False))
        versions.setdefault("models", {})[model_name] = {
            "lowerBetter": lower_better
        }
        with torch.inference_mode():
            for index, record in enumerate(records, start=1):
                try:
                    value = metric(str(record["previewPath"]))
                    score = float(value.detach().cpu().reshape(-1)[0].item())
                    if lower_better:
                        score = -score
                    record["modelScores"][model_name] = score
                except Exception as error:  # individual corrupt preview remains reviewable
                    record.setdefault("errors", []).append(
                        f"{model_name}: {type(error).__name__}: {error}"
                    )
                    record["modelScores"][model_name] = None
                if index % 50 == 0 or index == len(records):
                    log(f"{model_name}: {index}/{len(records)}")
        del metric
        gc.collect()
        if device == "cuda":
            torch.cuda.empty_cache()
    return versions


def percentile_map(values_by_id: dict[str, float | None]) -> dict[str, float]:
    finite = sorted(
        float(value)
        for value in values_by_id.values()
        if value is not None and math.isfinite(float(value))
    )
    if not finite:
        return {asset_id: 0.0 for asset_id in values_by_id}
    if len(finite) == 1:
        return {
            asset_id: (0.5 if value is not None else 0.0)
            for asset_id, value in values_by_id.items()
        }
    result: dict[str, float] = {}
    denominator = len(finite) - 1
    for asset_id, value in values_by_id.items():
        if value is None or not math.isfinite(float(value)):
            result[asset_id] = 0.0
            continue
        left = bisect.bisect_left(finite, float(value))
        right = bisect.bisect_right(finite, float(value)) - 1
        result[asset_id] = ((left + right) / 2.0) / denominator
    return result


def phash_distance(left: str, right: str) -> int:
    return (int(left, 16) ^ int(right, 16)).bit_count()


def histogram_similarity(left: list[float], right: list[float]) -> float:
    a = np.asarray(left, dtype=np.float64)
    b = np.asarray(right, dtype=np.float64)
    denominator = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denominator <= 0:
        return 0.0
    return max(0.0, min(1.0, float(np.dot(a, b) / denominator)))


def visual_similarity(left: dict[str, Any], right: dict[str, Any]) -> float:
    hash_similarity = 1.0 - phash_distance(
        left["features"]["phash"], right["features"]["phash"]
    ) / 64.0
    color_similarity = histogram_similarity(
        left["features"]["colorHistogram"],
        right["features"]["colorHistogram"],
    )
    return max(0.0, min(1.0, 0.70 * hash_similarity + 0.30 * color_similarity))


def assign_burst_clusters(
    records: list[dict[str, Any]], burst_config: dict[str, Any]
) -> list[list[dict[str, Any]]]:
    maximum_gap = float(burst_config["maximumGapSeconds"])
    maximum_span = float(burst_config["maximumSpanSeconds"])
    maximum_hash_distance = int(burst_config["maximumPHashDistance"])

    exact_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    remaining: list[dict[str, Any]] = []
    for record in records:
        duplicate_id = str(record["asset"].get("duplicateId") or "").strip()
        if duplicate_id:
            exact_groups[duplicate_id].append(record)
        else:
            remaining.append(record)

    clusters: list[list[dict[str, Any]]] = []
    used_exact: set[str] = set()
    for duplicate_id, group in exact_groups.items():
        if len(group) > 1:
            clusters.append(sorted(group, key=lambda item: item["captureTimeParsed"]))
            used_exact.add(duplicate_id)
        else:
            remaining.extend(group)

    current: list[dict[str, Any]] = []
    for record in sorted(remaining, key=lambda item: item["captureTimeParsed"]):
        if not current:
            current = [record]
            continue
        gap = (record["captureTimeParsed"] - current[-1]["captureTimeParsed"]).total_seconds()
        span = (record["captureTimeParsed"] - current[0]["captureTimeParsed"]).total_seconds()
        distances = [
            phash_distance(
                record["features"]["phash"], member["features"]["phash"]
            )
            for member in current
        ]
        if (
            gap <= maximum_gap
            and span <= maximum_span
            and distances
            and max(distances) <= maximum_hash_distance
        ):
            current.append(record)
        else:
            clusters.append(current)
            current = [record]
    if current:
        clusters.append(current)

    clusters.sort(key=lambda group: min(item["captureTimeParsed"] for item in group))
    for index, cluster in enumerate(clusters, start=1):
        cluster_id = f"burst-{index:04d}"
        for record in cluster:
            record["clusterId"] = cluster_id
            record["clusterSize"] = len(cluster)
    return clusters


def score_plan_records(
    records: list[dict[str, Any]], config: dict[str, Any]
) -> None:
    weights = config["weights"]
    metric_values: dict[str, dict[str, float | None]] = {
        model: {
            record["assetId"]: record["modelScores"].get(model)
            for record in records
        }
        for model in config["models"]
    }
    metric_values.update(
        {
            "sharpness": {
                record["assetId"]: record["features"]["sharpnessRaw"]
                for record in records
            },
            "exposure": {
                record["assetId"]: record["features"]["exposureRaw"]
                for record in records
            },
            "resolution": {
                record["assetId"]: record["features"]["resolutionMegapixels"]
                for record in records
            },
        }
    )
    normalized = {
        metric: percentile_map(values) for metric, values in metric_values.items()
    }
    for record in records:
        asset_id = record["assetId"]
        people_score = min(1.0, len(record["features"]["corePeople"]) / 2.0)
        scores = {
            model: normalized[model][asset_id] for model in config["models"]
        }
        scores.update(
            {
                "sharpness": normalized["sharpness"][asset_id],
                "exposure": normalized["exposure"][asset_id],
                "resolution": normalized["resolution"][asset_id],
                "people": people_score,
            }
        )
        combined = sum(float(weights.get(name, 0.0)) * value for name, value in scores.items())
        if record["asset"].get("isFavorite"):
            combined += float(config["highlights"]["favoriteBonus"])
        if str(record["asset"].get("type") or "").upper() == "VIDEO":
            combined += float(config["highlights"]["videoBonus"])
        if record.get("errors"):
            combined -= 1.0
        record["normalizedScores"] = scores
        record["combinedScore"] = combined


def target_highlight_count(
    plan: dict[str, Any], records: list[dict[str, Any]], config: dict[str, Any]
) -> int:
    days = {record["captureTimeParsed"].date().isoformat() for record in records}
    kind = str(plan.get("kind") or "")
    policy = config["highlights"].get(kind) or config["highlights"]["trip"]
    target = max(int(policy["minimum"]), len(days) * int(policy["perSourceDay"]))
    target = min(target, int(policy["maximum"]), len(records))
    return max(1, target)


def select_quality_highlights(
    plan: dict[str, Any], records: list[dict[str, Any]], config: dict[str, Any]
) -> tuple[list[dict[str, Any]], int]:
    quota = target_highlight_count(plan, records, config)
    maximum_per_burst = int(config["highlights"]["maximumPerBurst"])
    diversity_penalty = float(config["highlights"]["diversityPenalty"])
    highlighted: list[dict[str, Any]] = []
    highlighted_ids: set[str] = set()
    cluster_counts: dict[str, int] = defaultdict(int)
    reasons: dict[str, set[str]] = defaultdict(set)

    eligible = [record for record in records if not record.get("errors")]

    def add(record: dict[str, Any], reason: str) -> bool:
        if len(highlighted) >= quota or record["assetId"] in highlighted_ids:
            return False
        if cluster_counts[record["clusterId"]] >= maximum_per_burst:
            return False
        highlighted.append(record)
        highlighted_ids.add(record["assetId"])
        cluster_counts[record["clusterId"]] += 1
        reasons[record["assetId"]].add(reason)
        return True

    for record in sorted(
        (item for item in eligible if item["asset"].get("isFavorite")),
        key=lambda item: item["combinedScore"],
        reverse=True,
    ):
        add(record, "favorite-preserved")

    by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in eligible:
        by_day[record["captureTimeParsed"].date().isoformat()].append(record)
    for day in sorted(by_day):
        best = max(by_day[day], key=lambda item: item["combinedScore"])
        add(best, "day-coverage")

    by_core_person: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in eligible:
        for person in record["features"]["corePeople"]:
            by_core_person[person].append(record)
    for person in sorted(by_core_person, key=str.casefold):
        best = max(by_core_person[person], key=lambda item: item["combinedScore"])
        add(best, "core-person-coverage")

    while len(highlighted) < quota:
        candidates = [
            record
            for record in eligible
            if record["assetId"] not in highlighted_ids
            and cluster_counts[record["clusterId"]] < maximum_per_burst
        ]
        if not candidates:
            break

        def utility(record: dict[str, Any]) -> float:
            similarity = (
                max(visual_similarity(record, chosen) for chosen in highlighted)
                if highlighted
                else 0.0
            )
            return record["combinedScore"] - diversity_penalty * similarity

        best = max(candidates, key=lambda item: (utility(item), item["assetId"]))
        add(best, "relative-quality-and-diversity")

    quality_rank = {
        record["assetId"]: rank
        for rank, record in enumerate(
            sorted(eligible, key=lambda item: item["combinedScore"], reverse=True),
            start=1,
        )
    }
    for record in records:
        record["qualityHighlighted"] = record["assetId"] in highlighted_ids
        record["qualityRank"] = quality_rank.get(record["assetId"])
        if record["qualityHighlighted"]:
            if record["clusterSize"] > 1:
                reasons[record["assetId"]].add("burst-representative")
            record["reasonCodes"] = sorted(reasons[record["assetId"]])
        elif record.get("errors"):
            record["reasonCodes"] = ["not-highlighted-scoring-error"]
        elif cluster_counts[record["clusterId"]] >= maximum_per_burst:
            record["reasonCodes"] = ["not-highlighted-burst-alternative"]
        else:
            record["reasonCodes"] = ["not-highlighted-relative-quota"]
    return sorted(highlighted, key=lambda item: item["captureTimeParsed"]), quota


def safe_text(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def build_html_report(
    run_dir: Path,
    albums: list[dict[str, Any]],
    records_by_plan: dict[str, list[dict[str, Any]]],
    mock_models: bool,
) -> str:
    sections: list[str] = []
    for album in albums:
        plan_id = album["planId"]
        records = records_by_plan[plan_id]
        highlighted = [record for record in records if record["qualityHighlighted"]]
        other_members = [
            record for record in records if not record["qualityHighlighted"]
        ]

        def cards(items: list[dict[str, Any]]) -> str:
            rendered: list[str] = []
            for record in items:
                relative = os.path.relpath(record["previewPath"], run_dir).replace("\\", "/")
                src = quote(relative, safe="/.-_")
                asset = record["asset"]
                raw = record["modelScores"]
                rendered.append(
                    "<article class='card'>"
                    f"<img loading='lazy' src='{src}' alt='{safe_text(asset.get('originalFileName'))}'>"
                    f"<div class='meta'><strong>{safe_text(asset.get('originalFileName'))}</strong>"
                    f"<span>{safe_text(record['captureTime'])}</span>"
                    f"<span>score {record['combinedScore']:.3f} | rank {safe_text(record.get('qualityRank'))}</span>"
                    f"<span>SPAQ {safe_text(round(raw.get('musiq-spaq'), 3) if raw.get('musiq-spaq') is not None else 'error')}"
                    f" | AVA {safe_text(round(raw.get('musiq-ava'), 3) if raw.get('musiq-ava') is not None else 'error')}</span>"
                    f"<span>{safe_text(', '.join(record['reasonCodes']))}</span></div></article>"
                )
            return "".join(rendered)

        sections.append(
            f"<section><h2>{safe_text(album['album']['name'])}</h2>"
            f"<p><code>{safe_text(plan_id)}</code> | album members {len(records)}"
            f" | advisory quality highlights {len(highlighted)}"
            f" | recommendation status {safe_text(album['recommendationStatus'])}</p>"
            f"<h3>Advisory quality highlights</h3>"
            f"<div class='grid'>{cards(highlighted)}</div>"
            f"<details><summary>Other album members ({len(other_members)})</summary>"
            f"<div class='grid other-members'>{cards(other_members)}</div></details></section>"
        )

    banner = (
        "MOCK integration run -- scores are not AI output."
        if mock_models
        else "GPU quality recommendations from Immich previews; originals were not inspected or changed."
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Immich quality recommendations</title>
<style>
body{{font-family:system-ui,sans-serif;margin:0;background:#f4f5f7;color:#17191c}}main{{max-width:1500px;margin:auto;padding:24px}}
.banner{{padding:14px 18px;background:#fff4ce;border:1px solid #e2c45e;border-radius:10px}}section{{background:white;padding:18px;margin:22px 0;border-radius:12px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:12px}}.card{{border:1px solid #ddd;border-radius:9px;overflow:hidden;background:#fff}}
.card img{{width:100%;height:165px;object-fit:cover;background:#ddd}}.meta{{display:flex;flex-direction:column;gap:3px;padding:9px;font-size:12px;overflow-wrap:anywhere}}
.other-members{{opacity:.82;margin-top:14px}}summary{{cursor:pointer;margin:18px 0 8px}}code{{font-size:.9em}}
</style></head><body><main><h1>Immich AI quality recommendations</h1><p class="banner">{safe_text(banner)} Every candidate remains an album member. Quality scores never change album membership. No album, asset, or original was changed.</p>{''.join(sections)}</main></body></html>"""


def write_csv(path: Path, records: list[dict[str, Any]]) -> None:
    fields = [
        "planId",
        "assetId",
        "albumMember",
        "qualityHighlighted",
        "qualityRank",
        "combinedScore",
        "captureTime",
        "type",
        "originalFileName",
        "clusterId",
        "clusterSize",
        "musiqSpaqRaw",
        "musiqAvaRaw",
        "sharpnessRaw",
        "exposureRaw",
        "resolutionMegapixels",
        "people",
        "reasonCodes",
        "errors",
    ]
    temporary = path.with_name(path.name + f".tmp-{os.getpid()}")
    with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for record in records:
            writer.writerow(
                {
                    "planId": record["planId"],
                    "assetId": record["assetId"],
                    "albumMember": True,
                    "qualityHighlighted": record["qualityHighlighted"],
                    "qualityRank": record.get("qualityRank"),
                    "combinedScore": f"{record['combinedScore']:.8f}",
                    "captureTime": record["captureTime"],
                    "type": record["asset"].get("type"),
                    "originalFileName": record["asset"].get("originalFileName"),
                    "clusterId": record["clusterId"],
                    "clusterSize": record["clusterSize"],
                    "musiqSpaqRaw": record["modelScores"].get("musiq-spaq"),
                    "musiqAvaRaw": record["modelScores"].get("musiq-ava"),
                    "sharpnessRaw": record["features"]["sharpnessRaw"],
                    "exposureRaw": record["features"]["exposureRaw"],
                    "resolutionMegapixels": record["features"]["resolutionMegapixels"],
                    "people": ", ".join(record["features"]["people"]),
                    "reasonCodes": ", ".join(record["reasonCodes"]),
                    "errors": " | ".join(record.get("errors", [])),
                }
            )
    os.replace(temporary, path)


def evidence_record(record: dict[str, Any], run_id: str) -> dict[str, Any]:
    asset = record["asset"]
    return {
        "recommendationRunId": run_id,
        "planId": record["planId"],
        "assetId": record["assetId"],
        "assetChecksum": asset.get("checksum"),
        "mediaType": asset.get("type"),
        "captureTime": record["captureTime"],
        "originalFileName": asset.get("originalFileName"),
        "albumMember": True,
        "qualityRecommendation": (
            "highlight" if record["qualityHighlighted"] else "not-highlighted"
        ),
        "rank": record.get("qualityRank"),
        "clusterId": record["clusterId"],
        "clusterSize": record["clusterSize"],
        "rawScores": {
            **record["modelScores"],
            "sharpness": record["features"]["sharpnessRaw"],
            "exposure": record["features"]["exposureRaw"],
            "entropy": record["features"]["entropyRaw"],
            "resolutionMegapixels": record["features"]["resolutionMegapixels"],
        },
        "normalizedScores": record["normalizedScores"],
        "combinedScore": record["combinedScore"],
        "people": record["features"]["people"],
        "corePeople": record["features"]["corePeople"],
        "reasonCodes": record["reasonCodes"],
        "errors": record.get("errors", []),
    }


@dataclass
class Arguments:
    plan_file: Path
    output_root: Path
    cache_dir: Path
    config: Path
    family_groups: Path | None
    base_url: str
    api_key_stdin: bool
    device: str
    run_id: str | None
    plan_ids: list[str]
    mock_models: bool


def parse_arguments() -> Arguments:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan-file", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--cache-dir", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--family-groups", type=Path)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--api-key-stdin", action="store_true")
    parser.add_argument("--device", choices=("cuda", "cpu"), default="cuda")
    parser.add_argument("--run-id")
    parser.add_argument("--plan-id", action="append", default=[])
    parser.add_argument("--mock-models", action="store_true")
    namespace = parser.parse_args()
    return Arguments(
        plan_file=namespace.plan_file,
        output_root=namespace.output_root,
        cache_dir=namespace.cache_dir,
        config=namespace.config,
        family_groups=namespace.family_groups,
        base_url=namespace.base_url,
        api_key_stdin=namespace.api_key_stdin,
        device=namespace.device,
        run_id=namespace.run_id,
        plan_ids=namespace.plan_id,
        mock_models=namespace.mock_models,
    )


def main() -> int:
    arguments = parse_arguments()
    if not arguments.api_key_stdin:
        raise RuntimeError("API key must be provided via --api-key-stdin")
    api_key = sys.stdin.readline().strip()
    if not api_key:
        raise RuntimeError("Empty Immich API key on stdin")

    config = json.loads(arguments.config.read_text(encoding="utf-8-sig"))
    if config.get("schemaVersion") != CONFIG_SCHEMA:
        raise ValueError(f"Unsupported config schema: {config.get('schemaVersion')}")

    run_id = arguments.run_id or (
        "quality-" + utc_now().strftime("%Y%m%dT%H%M%SZ") + "-" + f"{random.randrange(0x10000):04x}"
    )
    if any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for character in run_id):
        raise ValueError("run-id may contain only letters, digits, dash, and underscore")

    arguments.output_root.mkdir(parents=True, exist_ok=True)
    final_run_dir = arguments.output_root / run_id
    temporary_run_dir = arguments.output_root / ("." + run_id + ".tmp")
    if final_run_dir.exists() or temporary_run_dir.exists():
        raise FileExistsError(f"Run already exists: {run_id}")
    temporary_run_dir.mkdir(parents=True)

    manifest = normalize_candidate_plan(arguments.plan_file, arguments.plan_ids)
    manifest_path = temporary_run_dir / "album-candidates.json"
    atomic_write_json(manifest_path, manifest)
    required_ids = {
        asset_id
        for plan in manifest["plans"]
        for asset_id in plan["candidates"]["assetIds"]
    }
    log(f"Processing {len(manifest['plans'])} plans and {len(required_ids)} unique assets")

    network = config["network"]
    client = ImmichReadOnlyClient(
        arguments.base_url, api_key, int(network["timeoutSeconds"])
    )
    metadata, metadata_snapshot = client.scan_metadata(
        required_ids, int(network["pageSize"])
    )

    log(f"Downloading/caching {len(required_ids)} Immich previews")
    preview_paths: dict[str, Path] = {}
    download_errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=int(network["downloadWorkers"])) as executor:
        futures = {
            executor.submit(
                client.download_preview,
                metadata[asset_id],
                arguments.cache_dir,
                str(config["previewSize"]),
                bool(config["editedPreview"]),
                int(network["maximumPreviewBytes"]),
            ): asset_id
            for asset_id in sorted(required_ids)
        }
        completed = 0
        for future in as_completed(futures):
            asset_id = futures[future]
            try:
                preview_paths[asset_id] = future.result()
            except Exception as error:
                download_errors[asset_id] = f"{type(error).__name__}: {error}"
            completed += 1
            if completed % 100 == 0 or completed == len(futures):
                log(f"Previews: {completed}/{len(futures)}; errors: {len(download_errors)}")

    if download_errors:
        sample = ", ".join(list(download_errors)[:10])
        raise RuntimeError(
            f"Failed to download {len(download_errors)} previews; first IDs: {sample}"
        )

    core_names = load_core_names(arguments.family_groups)
    owner_by_asset = {
        asset_id: plan["planId"]
        for plan in manifest["plans"]
        for asset_id in plan["candidates"]["assetIds"]
    }
    records: list[dict[str, Any]] = []
    log("Extracting deterministic image features")
    for index, asset_id in enumerate(sorted(required_ids), start=1):
        asset = metadata[asset_id]
        capture_time = asset_time(asset)
        record: dict[str, Any] = {
            "planId": owner_by_asset[asset_id],
            "assetId": asset_id,
            "asset": asset,
            "captureTime": capture_time.isoformat(),
            "captureTimeParsed": capture_time,
            "previewPath": preview_paths[asset_id],
            "errors": [],
        }
        try:
            record["features"] = image_features(
                preview_paths[asset_id], asset, core_names
            )
        except Exception as error:
            record["errors"].append(
                f"feature extraction: {type(error).__name__}: {error}"
            )
            raise RuntimeError(
                f"Cannot decode preview for asset {asset_id}: {error}"
            ) from error
        records.append(record)
        if index % 100 == 0 or index == len(required_ids):
            log(f"Image features: {index}/{len(required_ids)}")

    model_versions = run_model_scoring(
        records,
        [str(name) for name in config["models"]],
        arguments.device,
        arguments.mock_models,
    )

    records_by_plan: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        records_by_plan[record["planId"]].append(record)

    albums: list[dict[str, Any]] = []
    for plan in manifest["plans"]:
        plan_records = records_by_plan[plan["planId"]]
        score_plan_records(plan_records, config)
        assign_burst_clusters(plan_records, config["burst"])
        highlighted, quota = select_quality_highlights(plan, plan_records, config)
        highlighted_ids = [record["assetId"] for record in highlighted]
        membership = plan["albumMembership"]
        record_ids = {record["assetId"] for record in plan_records}
        membership_ids = set(membership["assetIds"])
        if membership_ids != record_ids:
            raise RuntimeError(
                f"Plan {plan['planId']}: quality analysis changed album membership"
            )
        if not set(highlighted_ids).issubset(membership_ids):
            raise RuntimeError(
                f"Plan {plan['planId']}: a quality highlight is not an album member"
            )
        error_count = sum(bool(record.get("errors")) for record in plan_records)
        recommendation_status = "needs-review" if error_count else "ready"
        albums.append(
            {
                "planId": plan["planId"],
                "sourceCandidateRevision": plan["candidateRevision"],
                "recommendationStatus": recommendation_status,
                "album": {
                    "name": plan.get("proposedAlbumName"),
                    "description": "Complete planner membership; quality recommendations are advisory only.",
                },
                "albumMembership": {
                    "policy": membership["policy"],
                    "qualityFilteringAllowed": False,
                    "count": membership["count"],
                    "assetIdsSha256": membership["assetIdsSha256"],
                    "assetIds": membership["assetIds"],
                },
                "qualityHighlights": {
                    "advisoryOnly": True,
                    "affectsAlbumMembership": False,
                    "purposes": ["future-memory", "cover-candidate"],
                    "count": len(highlighted_ids),
                    "targetCount": quota,
                    "assetIdsSha256": stable_hash(sorted(highlighted_ids)),
                    "assetIds": highlighted_ids,
                },
                "diagnostics": {
                    "candidateCount": len(plan_records),
                    "sourceDayCount": len(
                        {record["captureTimeParsed"].date().isoformat() for record in plan_records}
                    ),
                    "burstClusterCount": len(
                        {record["clusterId"] for record in plan_records}
                    ),
                    "scoringErrorCount": error_count,
                },
                "reviewState": "draft",
            }
        )
        log(
            f"{plan['planId']}: {membership['count']} album members; "
            f"{len(highlighted_ids)} advisory quality highlights from "
            f"{albums[-1]['diagnostics']['burstClusterCount']} visual clusters"
        )

    evidence_path = temporary_run_dir / "album-recommendation-evidence.jsonl"
    evidence_lines = [
        canonical_bytes(evidence_record(record, run_id))
        for record in sorted(records, key=lambda item: (item["planId"], item["captureTimeParsed"], item["assetId"]))
    ]
    atomic_write_bytes(evidence_path, b"\n".join(evidence_lines) + b"\n")

    source_manifest_hash = sha256_file(manifest_path)
    evidence_hash = sha256_file(evidence_path)
    for album in albums:
        album["evidence"] = {
            "path": evidence_path.name,
            "sha256": evidence_hash,
            "recordCount": len(records_by_plan[album["planId"]]),
        }

    recommendations = {
        "schemaVersion": RECOMMENDATION_SCHEMA,
        "recommendationId": run_id,
        "generatedAt": iso_utc(),
        "advisoryOnly": True,
        "affectsAlbumMembership": False,
        "sourceManifest": {
            "manifestId": manifest["manifestId"],
            "path": manifest_path.name,
            "sha256": source_manifest_hash,
            "immichMetadataSnapshotCreatedBefore": metadata_snapshot,
            "serverUrlSha256": stable_hash(arguments.base_url.rstrip("/")),
        },
        "curator": {
            "kind": "local-ai" if not arguments.mock_models else "integration-mock",
            "implementation": "curate.py",
            "version": VERSION,
            "configSha256": sha256_file(arguments.config),
            "models": model_versions,
            "device": arguments.device,
            "host": {
                "platform": platform.platform(),
                "python": platform.python_version(),
            },
            "inputMedia": {
                "kind": "Immich thumbnail",
                "size": config["previewSize"],
                "edited": bool(config["editedPreview"]),
                "originalsInspected": False,
            },
        },
        "safety": {
            "immichMutationsPerformed": False,
            "originalsChanged": False,
            "applySupported": False,
            "qualityAffectsAlbumMembership": False,
        },
        "albums": albums,
    }
    atomic_write_json(
        temporary_run_dir / "album-recommendations.json", recommendations
    )
    write_csv(temporary_run_dir / "asset-scores.csv", records)
    html_report = build_html_report(
        final_run_dir, albums, records_by_plan, arguments.mock_models
    )
    atomic_write_bytes(
        temporary_run_dir / "index.html", html_report.encode("utf-8")
    )
    atomic_write_json(
        temporary_run_dir / "run-summary.json",
        {
            "runId": run_id,
            "planCount": len(albums),
            "candidateCount": len(records),
            "albumMembershipCount": sum(
                album["albumMembership"]["count"] for album in albums
            ),
            "qualityHighlightCount": sum(
                album["qualityHighlights"]["count"] for album in albums
            ),
            "mockModels": arguments.mock_models,
            "immichMutationsPerformed": False,
            "qualityAffectsAlbumMembership": False,
            "report": "index.html",
        },
    )

    os.replace(temporary_run_dir, final_run_dir)
    log(f"Completed immutable recommendation run: {final_run_dir}")
    log(f"Open report: {final_run_dir / 'index.html'}")
    log("Immich was not changed.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        log("Interrupted; Immich was not changed")
        raise SystemExit(130)
