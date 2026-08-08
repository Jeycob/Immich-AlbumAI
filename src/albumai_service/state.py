"""SQLite-backed asset state with atomic full-scan generation commits."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

from .fingerprints import (
    AssetFingerprints,
    VersionedFingerprint,
    canonical_json,
    compute_asset_fingerprints,
)


STATE_SCHEMA_VERSION = "immich-albumai-state/v1"
SNAPSHOT_SCHEMA_VERSION = "immich-albumai-asset-snapshot/v1"


@dataclass(frozen=True)
class AssetRecord:
    server_fingerprint: str
    asset_id: str
    membership_fingerprint: VersionedFingerprint
    preview_fingerprint: VersionedFingerprint
    metadata: dict[str, Any]
    last_seen_full_generation: int


@dataclass(frozen=True)
class AssetChange:
    created: bool
    membership_changed: bool
    preview_changed: bool
    metadata_changed: bool
    record: AssetRecord


@dataclass(frozen=True)
class FullScanResult:
    scan_id: str
    server_fingerprint: str
    generation: int
    asset_count: int
    removed_count: int


class FullScanSession:
    """A staging handle whose rows become visible only after successful commit."""

    def __init__(self, store: "AssetStateStore", scan_id: str, server_fingerprint: str):
        self._store = store
        self.scan_id = scan_id
        self.server_fingerprint = server_fingerprint
        self.result: FullScanResult | None = None

    def stage_asset(
        self,
        asset: Mapping[str, Any],
        preview_parameters: Mapping[str, Any] | None = None,
    ) -> None:
        self.stage_assets((asset,), preview_parameters=preview_parameters)

    def stage_assets(
        self,
        assets: Iterable[Mapping[str, Any]],
        preview_parameters: Mapping[str, Any] | None = None,
    ) -> int:
        """Stage one fetched page in a single durable transaction."""

        return self._store.stage_full_scan_assets(
            self.scan_id,
            assets,
            preview_parameters=preview_parameters,
        )


class AssetStateStore:
    """Own one SQLite connection and durable state for one service process."""

    def __init__(self, database_path: str | Path, busy_timeout_ms: int = 5_000):
        path_text = str(database_path)
        if path_text != ":memory:":
            Path(path_text).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            path_text,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            self._connection.row_factory = sqlite3.Row
            self._connection.execute("PRAGMA foreign_keys = ON")
            self._connection.execute(
                f"PRAGMA busy_timeout = {int(busy_timeout_ms)}"
            )
            self._connection.execute("PRAGMA journal_mode = WAL")
            self._connection.execute("PRAGMA synchronous = NORMAL")
            self._initialize_schema()
            self._recover_interrupted_full_scans()
        except BaseException:
            self._connection.close()
            raise

    def __enter__(self) -> "AssetStateStore":
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._connection.execute("ROLLBACK")
                raise
            else:
                self._connection.execute("COMMIT")

    def _initialize_schema(self) -> None:
        # sqlite3.executescript() controls its own transaction boundary, so it
        # must not run inside _transaction(). Keep schema creation serialized,
        # then validate/write the version in a separate explicit transaction.
        with self._lock:
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS state_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS server_state (
                    server_fingerprint TEXT PRIMARY KEY,
                    completed_full_generation INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS assets (
                    server_fingerprint TEXT NOT NULL,
                    asset_id TEXT NOT NULL,
                    membership_fingerprint_version TEXT NOT NULL,
                    membership_fingerprint TEXT NOT NULL,
                    preview_fingerprint_version TEXT NOT NULL,
                    preview_fingerprint TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    last_seen_full_generation INTEGER NOT NULL,
                    PRIMARY KEY (server_fingerprint, asset_id)
                );

                CREATE TABLE IF NOT EXISTS full_scans (
                    scan_id TEXT PRIMARY KEY,
                    server_fingerprint TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'aborted')),
                    committed_generation INTEGER
                );

                CREATE TABLE IF NOT EXISTS full_scan_assets (
                    scan_id TEXT NOT NULL,
                    server_fingerprint TEXT NOT NULL,
                    asset_id TEXT NOT NULL,
                    membership_fingerprint_version TEXT NOT NULL,
                    membership_fingerprint TEXT NOT NULL,
                    preview_fingerprint_version TEXT NOT NULL,
                    preview_fingerprint TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    PRIMARY KEY (scan_id, asset_id),
                    FOREIGN KEY (scan_id) REFERENCES full_scans(scan_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS full_scan_absences (
                    server_fingerprint TEXT NOT NULL,
                    asset_id TEXT NOT NULL,
                    first_missing_generation INTEGER NOT NULL,
                    consecutive_count INTEGER NOT NULL,
                    PRIMARY KEY (server_fingerprint, asset_id)
                );
                """
            )

        with self._transaction():
            existing = self._connection.execute(
                "SELECT value FROM state_metadata WHERE key = 'schema_version'"
            ).fetchone()
            if existing is None:
                self._connection.execute(
                    "INSERT INTO state_metadata(key, value) VALUES('schema_version', ?)",
                    (STATE_SCHEMA_VERSION,),
                )
            elif existing["value"] != STATE_SCHEMA_VERSION:
                raise RuntimeError(
                    f"Unsupported state schema {existing['value']!r}; "
                    f"expected {STATE_SCHEMA_VERSION!r}"
                )

    def _recover_interrupted_full_scans(self) -> None:
        """Abort staging generations left behind by an unclean process exit."""

        with self._transaction():
            running = self._connection.execute(
                "SELECT scan_id FROM full_scans WHERE status='running'"
            ).fetchall()
            scan_ids = [str(row["scan_id"]) for row in running]
            if not scan_ids:
                return
            self._connection.executemany(
                "DELETE FROM full_scan_assets WHERE scan_id=?",
                [(scan_id,) for scan_id in scan_ids],
            )
            self._connection.executemany(
                "UPDATE full_scans SET status='aborted' WHERE scan_id=?",
                [(scan_id,) for scan_id in scan_ids],
            )

    @staticmethod
    def _validate_server_fingerprint(server_fingerprint: str) -> str:
        value = str(server_fingerprint or "").strip()
        if not value:
            raise ValueError("server_fingerprint cannot be empty")
        return value

    @staticmethod
    def _prepare_asset(
        asset: Mapping[str, Any],
        preview_parameters: Mapping[str, Any] | None,
    ) -> tuple[str, str, AssetFingerprints]:
        asset_id = str(asset.get("id") or "").strip()
        if not asset_id:
            raise ValueError("asset metadata must contain a non-empty id")
        metadata_json = canonical_json(dict(asset))
        fingerprints = compute_asset_fingerprints(asset, preview_parameters)
        return asset_id, metadata_json, fingerprints

    def _ensure_server(self, server_fingerprint: str) -> None:
        self._connection.execute(
            """
            INSERT INTO server_state(server_fingerprint, completed_full_generation)
            VALUES(?, 0)
            ON CONFLICT(server_fingerprint) DO NOTHING
            """,
            (server_fingerprint,),
        )

    def get_completed_full_generation(self, server_fingerprint: str) -> int:
        server = self._validate_server_fingerprint(server_fingerprint)
        with self._lock:
            row = self._connection.execute(
                "SELECT completed_full_generation FROM server_state "
                "WHERE server_fingerprint = ?",
                (server,),
            ).fetchone()
        return int(row["completed_full_generation"]) if row is not None else 0

    def upsert_asset(
        self,
        server_fingerprint: str,
        asset: Mapping[str, Any],
        preview_parameters: Mapping[str, Any] | None = None,
    ) -> AssetChange:
        changes = self.upsert_assets(
            server_fingerprint,
            (asset,),
            preview_parameters=preview_parameters,
        )
        if len(changes) != 1:
            raise RuntimeError("single-asset upsert did not produce one change")
        return changes[0]

    def upsert_assets(
        self,
        server_fingerprint: str,
        assets: Iterable[Mapping[str, Any]],
        preview_parameters: Mapping[str, Any] | None = None,
    ) -> list[AssetChange]:
        """Upsert a fetched page atomically using the store's single writer."""

        server = self._validate_server_fingerprint(server_fingerprint)
        # Prepare every row before opening the write transaction. Invalid
        # metadata therefore cannot leave a partially applied page behind,
        # and fingerprint work does not lengthen the SQLite writer lock.
        prepared_assets = [
            self._prepare_asset(asset, preview_parameters) for asset in assets
        ]
        if not prepared_assets:
            return []

        changes: list[AssetChange] = []
        with self._transaction():
            self._ensure_server(server)
            generation_row = self._connection.execute(
                "SELECT completed_full_generation FROM server_state "
                "WHERE server_fingerprint = ?",
                (server,),
            ).fetchone()
            generation = int(generation_row["completed_full_generation"])
            for asset_id, metadata_json, fingerprints in prepared_assets:
                # Keep row-by-row comparison semantics inside one transaction.
                # If an input page unexpectedly repeats an ID, the later entry
                # is compared with the earlier entry just written by this page.
                previous = self._connection.execute(
                    "SELECT * FROM assets "
                    "WHERE server_fingerprint = ? AND asset_id = ?",
                    (server, asset_id),
                ).fetchone()
                last_seen = (
                    int(previous["last_seen_full_generation"])
                    if previous is not None
                    else generation
                )
                self._connection.execute(
                    """
                    INSERT INTO assets(
                        server_fingerprint, asset_id,
                        membership_fingerprint_version, membership_fingerprint,
                        preview_fingerprint_version, preview_fingerprint,
                        metadata_json, last_seen_full_generation
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(server_fingerprint, asset_id) DO UPDATE SET
                        membership_fingerprint_version = excluded.membership_fingerprint_version,
                        membership_fingerprint = excluded.membership_fingerprint,
                        preview_fingerprint_version = excluded.preview_fingerprint_version,
                        preview_fingerprint = excluded.preview_fingerprint,
                        metadata_json = excluded.metadata_json,
                        last_seen_full_generation = excluded.last_seen_full_generation
                    """,
                    (
                        server,
                        asset_id,
                        fingerprints.membership.version,
                        fingerprints.membership.digest,
                        fingerprints.preview.version,
                        fingerprints.preview.digest,
                        metadata_json,
                        last_seen,
                    ),
                )
                # Any successful metadata observation proves the asset has
                # reappeared. Reset a prior full-scan absence so only genuinely
                # consecutive misses can confirm a hard removal.
                self._connection.execute(
                    "DELETE FROM full_scan_absences "
                    "WHERE server_fingerprint=? AND asset_id=?",
                    (server, asset_id),
                )

                created = previous is None
                changes.append(
                    AssetChange(
                        created=created,
                        membership_changed=created
                        or (
                            previous["membership_fingerprint_version"]
                            != fingerprints.membership.version
                            or previous["membership_fingerprint"]
                            != fingerprints.membership.digest
                        ),
                        preview_changed=created
                        or (
                            previous["preview_fingerprint_version"]
                            != fingerprints.preview.version
                            or previous["preview_fingerprint"]
                            != fingerprints.preview.digest
                        ),
                        metadata_changed=created
                        or previous["metadata_json"] != metadata_json,
                        record=AssetRecord(
                            server_fingerprint=server,
                            asset_id=asset_id,
                            membership_fingerprint=fingerprints.membership,
                            preview_fingerprint=fingerprints.preview,
                            metadata=json.loads(metadata_json),
                            last_seen_full_generation=last_seen,
                        ),
                    )
                )
        return changes

    def get_asset(
        self, server_fingerprint: str, asset_id: str
    ) -> AssetRecord | None:
        server = self._validate_server_fingerprint(server_fingerprint)
        normalized_asset_id = str(asset_id or "").strip()
        if not normalized_asset_id:
            raise ValueError("asset_id cannot be empty")
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM assets WHERE server_fingerprint = ? AND asset_id = ?",
                (server, normalized_asset_id),
            ).fetchone()
        return self._row_to_asset_record(row) if row is not None else None

    def list_assets(self, server_fingerprint: str) -> list[AssetRecord]:
        server = self._validate_server_fingerprint(server_fingerprint)
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM assets WHERE server_fingerprint = ? ORDER BY asset_id",
                (server,),
            ).fetchall()
        return [self._row_to_asset_record(row) for row in rows]

    @staticmethod
    def _row_to_asset_record(row: sqlite3.Row) -> AssetRecord:
        return AssetRecord(
            server_fingerprint=str(row["server_fingerprint"]),
            asset_id=str(row["asset_id"]),
            membership_fingerprint=VersionedFingerprint(
                version=str(row["membership_fingerprint_version"]),
                digest=str(row["membership_fingerprint"]),
            ),
            preview_fingerprint=VersionedFingerprint(
                version=str(row["preview_fingerprint_version"]),
                digest=str(row["preview_fingerprint"]),
            ),
            metadata=json.loads(str(row["metadata_json"])),
            last_seen_full_generation=int(row["last_seen_full_generation"]),
        )

    def export_snapshot(self, server_fingerprint: str) -> dict[str, Any]:
        server = self._validate_server_fingerprint(server_fingerprint)
        records = self.list_assets(server)
        return {
            "schemaVersion": SNAPSHOT_SCHEMA_VERSION,
            "serverFingerprint": server,
            "fullScanGeneration": self.get_completed_full_generation(server),
            "assetCount": len(records),
            "assets": [record.metadata for record in records],
        }

    def begin_full_scan(self, server_fingerprint: str) -> FullScanSession:
        server = self._validate_server_fingerprint(server_fingerprint)
        scan_id = "full-" + uuid.uuid4().hex
        with self._transaction():
            self._ensure_server(server)
            active = self._connection.execute(
                "SELECT scan_id FROM full_scans "
                "WHERE server_fingerprint = ? AND status = 'running'",
                (server,),
            ).fetchone()
            if active is not None:
                raise RuntimeError(
                    f"Full scan {active['scan_id']} is already running for {server}"
                )
            self._connection.execute(
                """
                INSERT INTO full_scans(scan_id, server_fingerprint, status)
                VALUES(?, ?, 'running')
                """,
                (scan_id, server),
            )
        return FullScanSession(self, scan_id, server)

    def stage_full_scan_asset(
        self,
        scan_id: str,
        asset: Mapping[str, Any],
        preview_parameters: Mapping[str, Any] | None = None,
    ) -> None:
        self.stage_full_scan_assets(
            scan_id,
            (asset,),
            preview_parameters=preview_parameters,
        )

    def stage_full_scan_assets(
        self,
        scan_id: str,
        assets: Iterable[Mapping[str, Any]],
        preview_parameters: Mapping[str, Any] | None = None,
    ) -> int:
        """Stage a fetched full-scan page in one atomic transaction."""

        prepared_assets = [
            self._prepare_asset(asset, preview_parameters) for asset in assets
        ]
        if not prepared_assets:
            return 0

        with self._transaction():
            scan = self._connection.execute(
                "SELECT server_fingerprint, status FROM full_scans WHERE scan_id = ?",
                (scan_id,),
            ).fetchone()
            if scan is None or scan["status"] != "running":
                raise RuntimeError(f"Full scan {scan_id!r} is not running")
            self._connection.executemany(
                """
                INSERT INTO full_scan_assets(
                    scan_id, server_fingerprint, asset_id,
                    membership_fingerprint_version, membership_fingerprint,
                    preview_fingerprint_version, preview_fingerprint,
                    metadata_json
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scan_id, asset_id) DO UPDATE SET
                    membership_fingerprint_version = excluded.membership_fingerprint_version,
                    membership_fingerprint = excluded.membership_fingerprint,
                    preview_fingerprint_version = excluded.preview_fingerprint_version,
                    preview_fingerprint = excluded.preview_fingerprint,
                    metadata_json = excluded.metadata_json
                """,
                [
                    (
                        scan_id,
                        scan["server_fingerprint"],
                        asset_id,
                        fingerprints.membership.version,
                        fingerprints.membership.digest,
                        fingerprints.preview.version,
                        fingerprints.preview.digest,
                        metadata_json,
                    )
                    for asset_id, metadata_json, fingerprints in prepared_assets
                ],
            )
        return len(prepared_assets)

    def complete_full_scan(self, scan_id: str) -> FullScanResult:
        with self._transaction():
            scan = self._connection.execute(
                "SELECT server_fingerprint, status FROM full_scans WHERE scan_id = ?",
                (scan_id,),
            ).fetchone()
            if scan is None or scan["status"] != "running":
                raise RuntimeError(f"Full scan {scan_id!r} is not running")
            server = str(scan["server_fingerprint"])
            generation_row = self._connection.execute(
                "SELECT completed_full_generation FROM server_state "
                "WHERE server_fingerprint = ?",
                (server,),
            ).fetchone()
            generation = int(generation_row["completed_full_generation"]) + 1
            old_asset_ids = {
                str(row["asset_id"])
                for row in self._connection.execute(
                    "SELECT asset_id FROM assets WHERE server_fingerprint = ?",
                    (server,),
                ).fetchall()
            }
            staged_rows = self._connection.execute(
                "SELECT * FROM full_scan_assets WHERE scan_id = ? ORDER BY asset_id",
                (scan_id,),
            ).fetchall()
            staged_asset_ids = {str(row["asset_id"]) for row in staged_rows}
            missing_asset_ids = old_asset_ids - staged_asset_ids
            self._connection.executemany(
                """
                INSERT INTO assets(
                    server_fingerprint, asset_id,
                    membership_fingerprint_version, membership_fingerprint,
                    preview_fingerprint_version, preview_fingerprint,
                    metadata_json, last_seen_full_generation
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(server_fingerprint, asset_id) DO UPDATE SET
                    membership_fingerprint_version = excluded.membership_fingerprint_version,
                    membership_fingerprint = excluded.membership_fingerprint,
                    preview_fingerprint_version = excluded.preview_fingerprint_version,
                    preview_fingerprint = excluded.preview_fingerprint,
                    metadata_json = excluded.metadata_json,
                    last_seen_full_generation = excluded.last_seen_full_generation
                """,
                [
                    (
                        server,
                        str(row["asset_id"]),
                        str(row["membership_fingerprint_version"]),
                        str(row["membership_fingerprint"]),
                        str(row["preview_fingerprint_version"]),
                        str(row["preview_fingerprint"]),
                        str(row["metadata_json"]),
                        generation,
                    )
                    for row in staged_rows
                ],
            )
            if staged_asset_ids:
                self._connection.executemany(
                    "DELETE FROM full_scan_absences "
                    "WHERE server_fingerprint=? AND asset_id=?",
                    [(server, asset_id) for asset_id in sorted(staged_asset_ids)],
                )
            if missing_asset_ids:
                self._connection.executemany(
                    """
                    INSERT INTO full_scan_absences(
                      server_fingerprint,asset_id,first_missing_generation,
                      consecutive_count
                    ) VALUES(?,?,?,1)
                    ON CONFLICT(server_fingerprint,asset_id) DO UPDATE SET
                      consecutive_count=full_scan_absences.consecutive_count+1
                    """,
                    [
                        (server, asset_id, generation)
                        for asset_id in sorted(missing_asset_ids)
                    ],
                )
            confirmed_missing_ids = {
                str(row["asset_id"])
                for row in self._connection.execute(
                    """
                    SELECT asset_id FROM full_scan_absences
                    WHERE server_fingerprint=? AND consecutive_count>=2
                    """,
                    (server,),
                ).fetchall()
            } & missing_asset_ids
            if confirmed_missing_ids:
                self._connection.executemany(
                    "DELETE FROM assets WHERE server_fingerprint=? AND asset_id=?",
                    [
                        (server, asset_id)
                        for asset_id in sorted(confirmed_missing_ids)
                    ],
                )
                self._connection.executemany(
                    "DELETE FROM full_scan_absences "
                    "WHERE server_fingerprint=? AND asset_id=?",
                    [
                        (server, asset_id)
                        for asset_id in sorted(confirmed_missing_ids)
                    ],
                )
            asset_count = int(
                self._connection.execute(
                    "SELECT COUNT(*) AS count FROM assets WHERE server_fingerprint=?",
                    (server,),
                ).fetchone()["count"]
            )
            removed_count = len(confirmed_missing_ids)
            self._connection.execute(
                "UPDATE server_state SET completed_full_generation = ? "
                "WHERE server_fingerprint = ?",
                (generation, server),
            )
            self._connection.execute(
                "UPDATE full_scans SET status = 'completed', committed_generation = ? "
                "WHERE scan_id = ?",
                (generation, scan_id),
            )
            self._connection.execute(
                "DELETE FROM full_scan_assets WHERE scan_id = ?",
                (scan_id,),
            )
        return FullScanResult(
            scan_id=scan_id,
            server_fingerprint=server,
            generation=generation,
            asset_count=asset_count,
            removed_count=removed_count,
        )

    def abort_full_scan(self, scan_id: str) -> None:
        with self._transaction():
            scan = self._connection.execute(
                "SELECT status FROM full_scans WHERE scan_id = ?", (scan_id,)
            ).fetchone()
            if scan is None:
                raise RuntimeError(f"Unknown full scan {scan_id!r}")
            if scan["status"] != "running":
                return
            self._connection.execute(
                "DELETE FROM full_scan_assets WHERE scan_id = ?", (scan_id,)
            )
            self._connection.execute(
                "UPDATE full_scans SET status = 'aborted' WHERE scan_id = ?",
                (scan_id,),
            )

    @contextmanager
    def full_scan(self, server_fingerprint: str) -> Iterator[FullScanSession]:
        session = self.begin_full_scan(server_fingerprint)
        try:
            yield session
        except BaseException:
            self.abort_full_scan(session.scan_id)
            raise
        else:
            session.result = self.complete_full_scan(session.scan_id)
