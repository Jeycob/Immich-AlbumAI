"""Persistent building blocks for the Immich AlbumAI service."""

from .fingerprints import (
    MEMBERSHIP_FINGERPRINT_VERSION,
    PREVIEW_FINGERPRINT_VERSION,
    AssetFingerprints,
    VersionedFingerprint,
    compute_asset_fingerprints,
    compute_membership_fingerprint,
    compute_preview_fingerprint,
)
from .state import (
    AssetChange,
    AssetRecord,
    AssetStateStore,
    FullScanResult,
    FullScanSession,
)

__all__ = [
    "MEMBERSHIP_FINGERPRINT_VERSION",
    "PREVIEW_FINGERPRINT_VERSION",
    "AssetChange",
    "AssetFingerprints",
    "AssetRecord",
    "AssetStateStore",
    "FullScanResult",
    "FullScanSession",
    "VersionedFingerprint",
    "compute_asset_fingerprints",
    "compute_membership_fingerprint",
    "compute_preview_fingerprint",
]
