from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping


@dataclass(frozen=True)
class LogicalPlanRecord:
    logical_id: str
    kind: str
    source_plan_id: str
    name: str
    window_start: str | None
    window_end: str | None
    membership: frozenset[str]
    plan: dict[str, Any]
    active: bool = True


@dataclass(frozen=True)
class ManagedAlbumRecord:
    logical_id: str
    album_id: str
    marker: str


class ControllerState:
    """Durable scheduler, logical-plan, and managed-album state."""

    def __init__(self, database_path: str | Path) -> None:
        path = Path(database_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            str(path), isolation_level=None, check_same_thread=False
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA busy_timeout = 5000")
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS controller_values (
                server_fingerprint TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY(server_fingerprint, key)
            );

            CREATE TABLE IF NOT EXISTS logical_plans (
                server_fingerprint TEXT NOT NULL,
                logical_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                source_plan_id TEXT NOT NULL,
                name TEXT NOT NULL,
                window_start TEXT,
                window_end TEXT,
                membership_json TEXT NOT NULL,
                plan_json TEXT NOT NULL,
                active INTEGER NOT NULL,
                PRIMARY KEY(server_fingerprint, logical_id)
            );

            CREATE TABLE IF NOT EXISTS reconciled_plans (
                server_fingerprint TEXT NOT NULL,
                logical_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                source_plan_id TEXT NOT NULL,
                name TEXT NOT NULL,
                window_start TEXT,
                window_end TEXT,
                membership_json TEXT NOT NULL,
                plan_json TEXT NOT NULL,
                active INTEGER NOT NULL,
                PRIMARY KEY(server_fingerprint, logical_id)
            );

            CREATE TABLE IF NOT EXISTS managed_albums (
                server_fingerprint TEXT NOT NULL,
                logical_id TEXT NOT NULL,
                album_id TEXT NOT NULL,
                marker TEXT NOT NULL,
                PRIMARY KEY(server_fingerprint, logical_id),
                UNIQUE(server_fingerprint, album_id)
            );

            CREATE TABLE IF NOT EXISTS managed_album_assets (
                server_fingerprint TEXT NOT NULL,
                logical_id TEXT NOT NULL,
                asset_id TEXT NOT NULL,
                PRIMARY KEY(server_fingerprint, logical_id, asset_id)
            );

            CREATE TABLE IF NOT EXISTS reconcile_journal (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                server_fingerprint TEXT NOT NULL,
                logical_id TEXT NOT NULL,
                action TEXT NOT NULL,
                asset_ids_json TEXT NOT NULL,
                outcome TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                detail TEXT
            );
            """
        )

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def __enter__(self) -> "ControllerState":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._connection.execute("ROLLBACK")
                raise
            else:
                self._connection.execute("COMMIT")

    def get_value(self, server: str, key: str) -> str | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT value FROM controller_values WHERE server_fingerprint=? AND key=?",
                (server, key),
            ).fetchone()
        return None if row is None else str(row["value"])

    def set_value(self, server: str, key: str, value: str) -> None:
        self.set_values(server, {key: value})

    def set_values(self, server: str, values: Mapping[str, str]) -> None:
        """Persist related controller values in one SQLite transaction."""

        if not values:
            return
        with self.transaction():
            self._connection.executemany(
                """
                INSERT INTO controller_values(server_fingerprint,key,value) VALUES(?,?,?)
                ON CONFLICT(server_fingerprint,key) DO UPDATE SET value=excluded.value
                """,
                [
                    (server, key, value)
                    for key, value in sorted(values.items())
                ],
            )

    def list_logical_plans(self, server: str, *, active_only: bool = True) -> list[LogicalPlanRecord]:
        sql = "SELECT * FROM logical_plans WHERE server_fingerprint=?"
        if active_only:
            sql += " AND active=1"
        sql += " ORDER BY logical_id"
        with self._lock:
            rows = self._connection.execute(sql, (server,)).fetchall()
        return [self._row_to_plan(row) for row in rows]

    @staticmethod
    def _row_to_plan(row: sqlite3.Row) -> LogicalPlanRecord:
        return LogicalPlanRecord(
            logical_id=str(row["logical_id"]),
            kind=str(row["kind"]),
            source_plan_id=str(row["source_plan_id"]),
            name=str(row["name"]),
            window_start=row["window_start"],
            window_end=row["window_end"],
            membership=frozenset(json.loads(str(row["membership_json"]))),
            plan=json.loads(str(row["plan_json"])),
            active=bool(row["active"]),
        )

    def replace_logical_plans(self, server: str, plans: list[LogicalPlanRecord]) -> None:
        self._replace_plans("logical_plans", server, plans)

    def list_reconciled_plans(
        self, server: str, *, active_only: bool = True
    ) -> list[LogicalPlanRecord]:
        return self._list_plans("reconciled_plans", server, active_only=active_only)

    def replace_reconciled_plans(
        self, server: str, plans: list[LogicalPlanRecord]
    ) -> None:
        self._replace_plans("reconciled_plans", server, plans)

    def _list_plans(
        self, table: str, server: str, *, active_only: bool
    ) -> list[LogicalPlanRecord]:
        if table not in {"logical_plans", "reconciled_plans"}:
            raise ValueError("Unsupported plan table")
        sql = f"SELECT * FROM {table} WHERE server_fingerprint=?"
        if active_only:
            sql += " AND active=1"
        sql += " ORDER BY logical_id"
        with self._lock:
            rows = self._connection.execute(sql, (server,)).fetchall()
        return [self._row_to_plan(row) for row in rows]

    def _replace_plans(
        self, table: str, server: str, plans: list[LogicalPlanRecord]
    ) -> None:
        if table not in {"logical_plans", "reconciled_plans"}:
            raise ValueError("Unsupported plan table")
        logical_ids = {plan.logical_id for plan in plans}
        with self.transaction():
            self._connection.execute(
                f"UPDATE {table} SET active=0 WHERE server_fingerprint=?",
                (server,),
            )
            for plan in plans:
                self._connection.execute(
                    f"""
                    INSERT INTO {table}(
                      server_fingerprint,logical_id,kind,source_plan_id,name,
                      window_start,window_end,membership_json,plan_json,active
                    ) VALUES(?,?,?,?,?,?,?,?,?,1)
                    ON CONFLICT(server_fingerprint,logical_id) DO UPDATE SET
                      kind=excluded.kind,source_plan_id=excluded.source_plan_id,
                      name=excluded.name,window_start=excluded.window_start,
                      window_end=excluded.window_end,
                      membership_json=excluded.membership_json,
                      plan_json=excluded.plan_json,active=1
                    """,
                    (
                        server,
                        plan.logical_id,
                        plan.kind,
                        plan.source_plan_id,
                        plan.name,
                        plan.window_start,
                        plan.window_end,
                        json.dumps(sorted(plan.membership), separators=(",", ":")),
                        json.dumps(plan.plan, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    ),
                )
            if not logical_ids:
                return

    def get_managed_album(self, server: str, logical_id: str) -> ManagedAlbumRecord | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM managed_albums WHERE server_fingerprint=? AND logical_id=?",
                (server, logical_id),
            ).fetchone()
        if row is None:
            return None
        return ManagedAlbumRecord(
            logical_id=str(row["logical_id"]),
            album_id=str(row["album_id"]),
            marker=str(row["marker"]),
        )

    def bind_managed_album(self, server: str, record: ManagedAlbumRecord) -> None:
        with self.transaction():
            self._connection.execute(
                """
                INSERT INTO managed_albums(server_fingerprint,logical_id,album_id,marker)
                VALUES(?,?,?,?)
                ON CONFLICT(server_fingerprint,logical_id) DO UPDATE SET
                  album_id=excluded.album_id,marker=excluded.marker
                """,
                (server, record.logical_id, record.album_id, record.marker),
            )

    def tracked_assets(self, server: str, logical_id: str) -> set[str]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT asset_id FROM managed_album_assets WHERE server_fingerprint=? AND logical_id=?",
                (server, logical_id),
            ).fetchall()
        return {str(row["asset_id"]) for row in rows}

    def mark_assets_added(self, server: str, logical_id: str, asset_ids: set[str]) -> None:
        if not asset_ids:
            return
        with self.transaction():
            self._connection.executemany(
                """
                INSERT INTO managed_album_assets(server_fingerprint,logical_id,asset_id)
                VALUES(?,?,?) ON CONFLICT DO NOTHING
                """,
                [(server, logical_id, asset_id) for asset_id in sorted(asset_ids)],
            )

    def mark_assets_removed(self, server: str, logical_id: str, asset_ids: set[str]) -> None:
        if not asset_ids:
            return
        with self.transaction():
            self._connection.executemany(
                "DELETE FROM managed_album_assets WHERE server_fingerprint=? AND logical_id=? AND asset_id=?",
                [(server, logical_id, asset_id) for asset_id in sorted(asset_ids)],
            )

    def journal(
        self,
        server: str,
        logical_id: str,
        action: str,
        asset_ids: set[str],
        outcome: str,
        recorded_at: str,
        detail: str | None = None,
    ) -> None:
        with self.transaction():
            self._connection.execute(
                """
                INSERT INTO reconcile_journal(
                  server_fingerprint,logical_id,action,asset_ids_json,outcome,recorded_at,detail
                ) VALUES(?,?,?,?,?,?,?)
                """,
                (
                    server,
                    logical_id,
                    action,
                    json.dumps(sorted(asset_ids), separators=(",", ":")),
                    outcome,
                    recorded_at,
                    detail,
                ),
            )

    def pending_attempt_assets(
        self, server: str, logical_id: str, action: str
    ) -> set[str]:
        """Return attempted asset IDs that have no later terminal outcome."""

        with self._lock:
            rows = self._connection.execute(
                """
                SELECT asset_ids_json,outcome FROM reconcile_journal
                WHERE server_fingerprint=? AND logical_id=? AND action=?
                ORDER BY sequence
                """,
                (server, logical_id, action),
            ).fetchall()
        pending: set[str] = set()
        for row in rows:
            asset_ids = {str(value) for value in json.loads(row["asset_ids_json"])}
            if row["outcome"] == "attempting":
                pending.update(asset_ids)
            elif row["outcome"] in {"confirmed", "not-applied"}:
                pending.difference_update(asset_ids)
        return pending
