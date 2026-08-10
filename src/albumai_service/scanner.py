"""Incremental Immich metadata scanning and atomic snapshot publication."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit

from .controller_state import ControllerState
from .immich import ImmichClient, MetadataQuery
from .state import AssetRecord, AssetStateStore, SNAPSHOT_SCHEMA_VERSION


INCREMENTAL_CURSOR_KEY = "scanner.incremental-cursor-utc"
ACTIVE_MEMBERSHIP_DIGEST_KEY = "scanner.active-membership-digest"
LAST_FULL_SCAN_KEY = "scanner.last-full-scan-utc"
SCANNER_PENDING_PLANNING_KEY = "scanner.pending-planning"
DEFAULT_OVERLAP = timedelta(minutes=10)
DEFAULT_WRITE_BATCH_SIZE = 500


class UnsupportedImmichVersion(RuntimeError):
    """Raised when the API key points at an unsupported Immich major version."""


@dataclass(frozen=True)
class ServerIdentity:
    normalized_api_url: str
    user_id: str
    version: str
    fingerprint: str


@dataclass(frozen=True)
class SnapshotExport:
    path: Path
    asset_count: int
    full_scan_generation: int
    membership_digest: str
    deduplicated_count: int = 0
    account_count: int = 1


@dataclass(frozen=True)
class ScanResult:
    identity: ServerIdentity
    full_scan: bool
    updated_after: str | None
    updated_before: str
    scanned_count: int
    owner_asset_count: int
    created_count: int
    membership_changed_count: int
    preview_changed_count: int
    metadata_changed_count: int
    hard_removed_asset_ids: frozenset[str]
    active_asset_count: int
    previous_membership_digest: str
    membership_digest: str
    planning_pending: bool
    full_scan_generation: int
    snapshot: SnapshotExport | None = None

    @property
    def requires_planning(self) -> bool:
        return self.planning_pending


def normalize_api_url(api_url: str) -> str:
    """Return a stable origin and path representation for server identity."""

    parsed = urlsplit(str(api_url or "").strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Immich API URL must be an absolute HTTP(S) URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Immich API URL cannot contain credentials, query, or fragment")

    scheme = parsed.scheme.lower()
    hostname = parsed.hostname.encode("idna").decode("ascii").lower()
    if ":" in hostname:
        hostname = f"[{hostname}]"
    port = parsed.port
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        hostname = f"{hostname}:{port}"

    path_parts = [part for part in parsed.path.split("/") if part]
    path = "/" + "/".join(path_parts) if path_parts else ""
    return urlunsplit((scheme, hostname, path, "", ""))


def compute_server_fingerprint(api_url: str, user_id: str) -> str:
    normalized_url = normalize_api_url(api_url)
    normalized_user_id = str(user_id or "").strip()
    if not normalized_user_id:
        raise ValueError("Immich current user response did not contain an id")
    material = json.dumps(
        {"apiUrl": normalized_url, "userId": normalized_user_id},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(material).hexdigest()


def _version_major(version: Mapping[str, Any]) -> tuple[int, str]:
    raw_major = version.get("major")
    try:
        major = int(raw_major)
    except (TypeError, ValueError):
        text = str(version.get("version") or version.get("semver") or "").strip()
        match = re.match(r"^[vV]?(\d+)(?:\.|$)", text)
        if match is None:
            raise UnsupportedImmichVersion(
                f"Cannot determine Immich server version from {dict(version)!r}"
            )
        major = int(match.group(1))
    text = str(
        version.get("version")
        or version.get("semver")
        or ".".join(
            str(version.get(part, 0)) for part in ("major", "minor", "patch")
        )
    )
    return major, text


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _format_time(value: datetime) -> str:
    return _as_utc(value).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_time(value: str) -> datetime:
    text = str(value or "").strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise RuntimeError(f"Stored scanner cursor is not an ISO timestamp: {value!r}") from exc
    return _as_utc(parsed)


def _asset_owner_id(asset: Mapping[str, Any]) -> str:
    owner_id = str(asset.get("ownerId") or "").strip()
    if owner_id:
        return owner_id
    owner = asset.get("owner")
    return str(owner.get("id") or "").strip() if isinstance(owner, Mapping) else ""


def _is_active_timeline_asset(asset: Mapping[str, Any], owner_id: str) -> bool:
    if _asset_owner_id(asset) != owner_id:
        return False
    if any(asset.get(name) for name in ("deletedAt", "trashedAt", "isTrashed", "isDeleted")):
        return False
    if bool(asset.get("isArchived")):
        return False
    visibility = str(asset.get("visibility") or "timeline").strip().lower()
    return visibility == "timeline"


def _active_records(
    records: list[AssetRecord], owner_id: str
) -> list[AssetRecord]:
    return [
        record
        for record in records
        if _is_active_timeline_asset(record.metadata, owner_id)
    ]


def _active_membership_digest(records: list[AssetRecord], owner_id: str) -> str:
    rows = [
        f"{record.asset_id}\0{record.membership_fingerprint.tagged}"
        for record in _active_records(records, owner_id)
    ]
    return "sha256:" + hashlib.sha256("\n".join(rows).encode("utf-8")).hexdigest()


def _atomic_write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise


class AssetScanner:
    """Maintain owner-scoped Immich asset state from incremental and full scans."""

    def __init__(
        self,
        client: ImmichClient,
        asset_store: AssetStateStore,
        controller_state: ControllerState,
        *,
        overlap: timedelta = DEFAULT_OVERLAP,
        preview_parameters: Mapping[str, Any] | None = None,
        write_batch_size: int | None = None,
    ) -> None:
        if overlap < timedelta(0):
            raise ValueError("overlap cannot be negative")
        resolved_batch_size = (
            getattr(client, "page_size", DEFAULT_WRITE_BATCH_SIZE)
            if write_batch_size is None
            else write_batch_size
        )
        try:
            resolved_batch_size = int(resolved_batch_size)
        except (TypeError, ValueError) as exc:
            raise ValueError("write_batch_size must be a positive integer") from exc
        if resolved_batch_size < 1:
            raise ValueError("write_batch_size must be a positive integer")
        self.client = client
        self.asset_store = asset_store
        self.controller_state = controller_state
        self.overlap = overlap
        self.preview_parameters = dict(preview_parameters or {})
        self.write_batch_size = resolved_batch_size

    def validate_server(self) -> ServerIdentity:
        version_response = self.client.get_server_version()
        major, version = _version_major(version_response)
        if major != 3:
            raise UnsupportedImmichVersion(
                f"Immich AlbumAI requires server major version 3; found {version}"
            )
        current_user = self.client.get_current_user()
        user_id = str(current_user.get("id") or "").strip()
        normalized_url = normalize_api_url(self.client.api_url)
        fingerprint = compute_server_fingerprint(normalized_url, user_id)
        return ServerIdentity(
            normalized_api_url=normalized_url,
            user_id=user_id,
            version=version,
            fingerprint=fingerprint,
        )

    def scan(
        self,
        *,
        full: bool = False,
        now: datetime | None = None,
        snapshot_path: str | Path | None = None,
    ) -> ScanResult:
        identity = self.validate_server()
        cutoff = _as_utc(now or datetime.now(timezone.utc))
        cutoff_text = _format_time(cutoff)
        cursor = self.controller_state.get_value(
            identity.fingerprint, INCREMENTAL_CURSOR_KEY
        )
        perform_full_scan = full or cursor is None
        updated_after: str | None = None

        before_records = self.asset_store.list_assets(identity.fingerprint)
        before_by_id = {record.asset_id: record for record in before_records}
        previous_digest = self.controller_state.get_value(
            identity.fingerprint, ACTIVE_MEMBERSHIP_DIGEST_KEY
        ) or _active_membership_digest([], identity.user_id)
        planning_was_pending = (
            self.controller_state.get_value(
                identity.fingerprint, SCANNER_PENDING_PLANNING_KEY
            )
            == "1"
        )
        scanned_count = 0
        owner_asset_count = 0

        if perform_full_scan:
            query = MetadataQuery(
                created_before=cutoff_text,
                with_deleted=True,
                visibility="timeline",
            )
            with self.asset_store.full_scan(identity.fingerprint) as session:
                write_batch: list[Mapping[str, Any]] = []
                for asset in self.client.iter_metadata(query):
                    scanned_count += 1
                    if _asset_owner_id(asset) != identity.user_id:
                        continue
                    owner_asset_count += 1
                    write_batch.append(asset)
                    if len(write_batch) >= self.write_batch_size:
                        session.stage_assets(
                            write_batch,
                            preview_parameters=self.preview_parameters,
                        )
                        write_batch = []
                session.stage_assets(
                    write_batch,
                    preview_parameters=self.preview_parameters,
                )
        else:
            cursor_time = _parse_time(cursor)
            updated_after = _format_time(cursor_time - self.overlap)
            query = MetadataQuery(
                updated_after=updated_after,
                updated_before=cutoff_text,
                with_deleted=True,
            )
            write_batch = []
            try:
                for asset in self.client.iter_metadata(query):
                    scanned_count += 1
                    if _asset_owner_id(asset) != identity.user_id:
                        continue
                    owner_asset_count += 1
                    write_batch.append(asset)
                    if len(write_batch) >= self.write_batch_size:
                        batch_to_write, write_batch = write_batch, []
                        self.asset_store.upsert_assets(
                            identity.fingerprint,
                            batch_to_write,
                            preview_parameters=self.preview_parameters,
                        )
            except BaseException:
                # Incremental scans intentionally retain every observation
                # yielded before an API/page failure. The durable cursor is not
                # advanced, so the next scan safely replays the overlap.
                self.asset_store.upsert_assets(
                    identity.fingerprint,
                    write_batch,
                    preview_parameters=self.preview_parameters,
                )
                raise
            self.asset_store.upsert_assets(
                identity.fingerprint,
                write_batch,
                preview_parameters=self.preview_parameters,
            )

        after_records = self.asset_store.list_assets(identity.fingerprint)
        after_by_id = {record.asset_id: record for record in after_records}
        membership_digest = _active_membership_digest(after_records, identity.user_id)
        hard_removed_ids = (
            frozenset(before_by_id.keys() - after_by_id.keys())
            if perform_full_scan
            else frozenset()
        )
        created_count = len(after_by_id.keys() - before_by_id.keys())
        shared_ids = before_by_id.keys() & after_by_id.keys()
        membership_changed_count = created_count + sum(
            before_by_id[asset_id].membership_fingerprint
            != after_by_id[asset_id].membership_fingerprint
            for asset_id in shared_ids
        )
        preview_changed_count = created_count + sum(
            before_by_id[asset_id].preview_fingerprint
            != after_by_id[asset_id].preview_fingerprint
            for asset_id in shared_ids
        )
        metadata_changed_count = created_count + sum(
            before_by_id[asset_id].metadata != after_by_id[asset_id].metadata
            for asset_id in shared_ids
        )

        snapshot = (
            self.export_snapshot(snapshot_path, identity=identity)
            if snapshot_path is not None
            else None
        )
        planning_pending = planning_was_pending or previous_digest != membership_digest
        scanner_values = {
            ACTIVE_MEMBERSHIP_DIGEST_KEY: membership_digest,
            INCREMENTAL_CURSOR_KEY: cutoff_text,
            SCANNER_PENDING_PLANNING_KEY: "1" if planning_pending else "0",
        }
        if perform_full_scan:
            scanner_values[LAST_FULL_SCAN_KEY] = cutoff_text
        self.controller_state.set_values(identity.fingerprint, scanner_values)

        return ScanResult(
            identity=identity,
            full_scan=perform_full_scan,
            updated_after=updated_after,
            updated_before=cutoff_text,
            scanned_count=scanned_count,
            owner_asset_count=owner_asset_count,
            created_count=created_count,
            membership_changed_count=membership_changed_count,
            preview_changed_count=preview_changed_count,
            metadata_changed_count=metadata_changed_count,
            hard_removed_asset_ids=hard_removed_ids,
            active_asset_count=len(_active_records(after_records, identity.user_id)),
            previous_membership_digest=previous_digest,
            membership_digest=membership_digest,
            planning_pending=planning_pending,
            full_scan_generation=self.asset_store.get_completed_full_generation(
                identity.fingerprint
            ),
            snapshot=snapshot,
        )

    def export_snapshot(
        self,
        destination: str | Path,
        *,
        identity: ServerIdentity | None = None,
    ) -> SnapshotExport:
        resolved_identity = identity or self.validate_server()
        records = self.asset_store.list_assets(resolved_identity.fingerprint)
        active = _active_records(records, resolved_identity.user_id)
        generation = self.asset_store.get_completed_full_generation(
            resolved_identity.fingerprint
        )
        digest = _active_membership_digest(records, resolved_identity.user_id)
        payload = {
            "schemaVersion": SNAPSHOT_SCHEMA_VERSION,
            "serverFingerprint": resolved_identity.fingerprint,
            "fullScanGeneration": generation,
            "assetCount": len(active),
            "assets": [record.metadata for record in active],
        }
        path = Path(destination).expanduser().resolve()
        _atomic_write_json(path, payload)
        return SnapshotExport(
            path=path,
            asset_count=len(active),
            full_scan_generation=generation,
            membership_digest=digest,
        )


def export_combined_snapshot(
    asset_store: AssetStateStore,
    destination: str | Path,
    identities: tuple[ServerIdentity, ...],
) -> SnapshotExport:
    """Publish one deterministic household snapshot from owner-scoped stores.

    Account order is significant: when two users uploaded the exact same bytes,
    the first configured account wins. This removes only byte-identical copies;
    visually similar or edited photos remain independent assets.
    """

    if not identities:
        raise ValueError("At least one Immich account is required")

    assets: list[dict[str, Any]] = []
    seen_asset_ids: set[str] = set()
    seen_checksums: set[str] = set()
    generations: list[int] = []
    digest_material: list[dict[str, str]] = []
    deduplicated = 0

    for identity in identities:
        records = asset_store.list_assets(identity.fingerprint)
        active = _active_records(records, identity.user_id)
        generations.append(
            asset_store.get_completed_full_generation(identity.fingerprint)
        )
        digest_material.append(
            {
                "fingerprint": identity.fingerprint,
                "membership": _active_membership_digest(
                    records, identity.user_id
                ),
            }
        )
        for record in active:
            asset_id = record.asset_id
            if asset_id in seen_asset_ids:
                raise RuntimeError(
                    f"Immich returned asset ID {asset_id} for multiple accounts"
                )
            seen_asset_ids.add(asset_id)
            checksum = str(record.metadata.get("checksum") or "").strip()
            if checksum and checksum in seen_checksums:
                deduplicated += 1
                continue
            if checksum:
                seen_checksums.add(checksum)
            assets.append(record.metadata)

    membership_digest = "sha256:" + hashlib.sha256(
        json.dumps(
            digest_material,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    primary = identities[0]
    payload = {
        "schemaVersion": SNAPSHOT_SCHEMA_VERSION,
        "serverFingerprint": primary.fingerprint,
        "fullScanGeneration": min(generations),
        "assetCount": len(assets),
        "accountCount": len(identities),
        "deduplicatedExactCopies": deduplicated,
        "assets": assets,
    }
    path = Path(destination).expanduser().resolve()
    _atomic_write_json(path, payload)
    return SnapshotExport(
        path=path,
        asset_count=len(assets),
        full_scan_generation=min(generations),
        membership_digest=membership_digest,
        deduplicated_count=deduplicated,
        account_count=len(identities),
    )


Scanner = AssetScanner


__all__ = [
    "ACTIVE_MEMBERSHIP_DIGEST_KEY",
    "DEFAULT_OVERLAP",
    "DEFAULT_WRITE_BATCH_SIZE",
    "INCREMENTAL_CURSOR_KEY",
    "LAST_FULL_SCAN_KEY",
    "SCANNER_PENDING_PLANNING_KEY",
    "AssetScanner",
    "ScanResult",
    "Scanner",
    "ServerIdentity",
    "SnapshotExport",
    "UnsupportedImmichVersion",
    "compute_server_fingerprint",
    "export_combined_snapshot",
    "normalize_api_url",
]
