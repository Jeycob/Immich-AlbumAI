"""Deterministic, versioned fingerprints for cached Immich asset state."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping


MEMBERSHIP_FINGERPRINT_VERSION = "immich-albumai-membership/v2"
PREVIEW_FINGERPRINT_VERSION = "immich-albumai-preview/v1"

# These fields cover the inputs currently used to discover trips and construct
# monthly membership. File paths and names are deliberately excluded: they are
# presentation/provenance data and must not control membership decisions.
_MEMBERSHIP_FIELDS = (
    "ownerId",
    "type",
    "checksum",
    "duplicateId",
    "livePhotoVideoId",
    "fileCreatedAt",
    "localDateTime",
    "visibility",
    "isArchived",
    "isTrashed",
    "trashedAt",
    "isDeleted",
    "isOffline",
    "deletedAt",
    "people",
)

_MEMBERSHIP_EXIF_FIELDS = (
    "country",
    "city",
    "latitude",
    "longitude",
    "make",
    "model",
    "lensModel",
    "modifyDate",
    "dateTimeOriginal",
)


@dataclass(frozen=True)
class VersionedFingerprint:
    """A digest whose interpretation is fixed by an explicit algorithm tag."""

    version: str
    digest: str

    @property
    def tagged(self) -> str:
        return f"{self.version}:{self.digest}"


@dataclass(frozen=True)
class AssetFingerprints:
    membership: VersionedFingerprint
    preview: VersionedFingerprint


def canonical_json(value: Any) -> str:
    """Serialize JSON-compatible input with stable key ordering and no NaN."""

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _digest(value: Any) -> str:
    encoded = canonical_json(value).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _stable_people(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    # Event classification uses only the configured Immich person names.
    # Face thumbnails, representative assets, birth dates, and other API
    # response details must not cause a planning run.
    return sorted(
        {
            str(person.get("name") or "").strip()
            for person in value
            if isinstance(person, Mapping)
            and str(person.get("name") or "").strip()
        }
    )


def membership_fingerprint_payload(asset: Mapping[str, Any]) -> dict[str, Any]:
    """Return only metadata that can affect trip or monthly membership."""

    payload = {field: asset.get(field) for field in _MEMBERSHIP_FIELDS}
    payload["people"] = _stable_people(asset.get("people"))
    exif = asset.get("exifInfo")
    payload["exifInfo"] = {
        field: exif.get(field) if isinstance(exif, Mapping) else None
        for field in _MEMBERSHIP_EXIF_FIELDS
    }
    return payload


def preview_fingerprint_payload(
    asset: Mapping[str, Any], preview_parameters: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Return the source identity and rendering inputs for a cached preview."""

    return {
        "checksum": asset.get("checksum"),
        "updatedAt": asset.get("updatedAt"),
        "type": asset.get("type"),
        "previewParameters": dict(preview_parameters or {}),
    }


def compute_membership_fingerprint(
    asset: Mapping[str, Any],
) -> VersionedFingerprint:
    return VersionedFingerprint(
        version=MEMBERSHIP_FINGERPRINT_VERSION,
        digest=_digest(membership_fingerprint_payload(asset)),
    )


def compute_preview_fingerprint(
    asset: Mapping[str, Any],
    preview_parameters: Mapping[str, Any] | None = None,
) -> VersionedFingerprint:
    return VersionedFingerprint(
        version=PREVIEW_FINGERPRINT_VERSION,
        digest=_digest(preview_fingerprint_payload(asset, preview_parameters)),
    )


def compute_asset_fingerprints(
    asset: Mapping[str, Any],
    preview_parameters: Mapping[str, Any] | None = None,
) -> AssetFingerprints:
    return AssetFingerprints(
        membership=compute_membership_fingerprint(asset),
        preview=compute_preview_fingerprint(asset, preview_parameters),
    )
