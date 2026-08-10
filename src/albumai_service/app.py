from __future__ import annotations

import hashlib
import json
import os
import signal
import sys
import threading
import time
import traceback
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import ServiceConfig, load_config
from .controller_state import ControllerState, LogicalPlanRecord
from .health import HealthState, start_health_server
from .identity import (
    AmbiguousPlanIdentity,
    plans_from_json,
    resolve_plan_identities,
    validate_resolved_plans,
)
from .immich import ImmichClient
from .pipeline import PipelineCancelledError, PlanningPipeline
from .reconcile import (
    LEGACY_DRAFT_PREFIX,
    AlbumReconciler,
    ReconcileResult,
)
from .scanner import (
    LAST_FULL_SCAN_KEY,
    SCANNER_PENDING_PLANNING_KEY,
    AssetScanner,
    ServerIdentity,
    export_combined_snapshot,
)
from .scheduler import DebounceWindow, parse_utc, utc_now
from .state import AssetStateStore


SERVICE_VERSION = "0.4.0"
RECONCILE_WORK_KEY = "service.reconcile-work"
SCHEDULER_STATE_KEY = "scheduler.debounce"
LAST_RECONCILIATION_KEY = "service.last-reconciliation-at"
LEGACY_NAME_MIGRATION_KEY = "service.legacy-draft-name-migration-v1"


def _plan_payload(plan: LogicalPlanRecord) -> dict[str, Any]:
    return {
        "logicalId": plan.logical_id,
        "kind": plan.kind,
        "sourcePlanId": plan.source_plan_id,
        "name": plan.name,
        "windowStart": plan.window_start,
        "windowEnd": plan.window_end,
        "membership": sorted(plan.membership),
        "plan": plan.plan,
        "active": plan.active,
    }


def _plan_from_payload(value: dict[str, Any]) -> LogicalPlanRecord:
    return LogicalPlanRecord(
        logical_id=str(value["logicalId"]),
        kind=str(value["kind"]),
        source_plan_id=str(value["sourcePlanId"]),
        name=str(value["name"]),
        window_start=(
            None if value.get("windowStart") is None else str(value["windowStart"])
        ),
        window_end=(
            None if value.get("windowEnd") is None else str(value["windowEnd"])
        ),
        membership=frozenset(str(item) for item in value.get("membership", [])),
        plan=dict(value.get("plan") or {}),
        active=bool(value.get("active", True)),
    )


class InstanceLock:
    """Hold an OS lock so two controllers cannot share one state volume."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = path.open("a+b")
        try:
            if os.name == "posix":
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                import msvcrt

                if path.stat().st_size == 0:
                    self._handle.write(b"0")
                    self._handle.flush()
                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
        except (BlockingIOError, OSError) as exc:
            self._handle.close()
            raise RuntimeError(
                f"Another AlbumAI controller is using {path.parent}"
            ) from exc

    def close(self) -> None:
        if not self._handle.closed:
            self._handle.close()


def _timestamp(value: datetime | None = None) -> str:
    return (value or utc_now()).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


def _log(event: str, **values: Any) -> None:
    record = {"time": _timestamp(), "event": event, **values}
    print(json.dumps(record, ensure_ascii=False, sort_keys=True), flush=True)


def _configuration_digest(config: ServiceConfig, repository_root: Path) -> str:
    digest = hashlib.sha256()
    immich = getattr(config, "immich", None)
    additional_accounts = getattr(immich, "additional_accounts", ())
    digest.update(f"service:{SERVICE_VERSION}\n".encode("utf-8"))
    digest.update(
        json.dumps(
            {
                "reconcile": asdict(config.reconcile),
                "includeCurrentMonth": config.include_current_month,
                "immichAccounts": [
                    "primary",
                    *[
                        account.name
                        for account in additional_accounts
                    ],
                ],
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    for path in (
        config.event_config_path,
        config.family_groups_path,
        repository_root / "scripts" / "Find-ImmichTrips.ps1",
        repository_root / "scripts" / "New-ImmichAlbumPlan.ps1",
        *sorted((repository_root / "src" / "albumai_service").glob("*.py")),
    ):
        try:
            label = str(path.relative_to(repository_root))
        except ValueError:
            # Runtime configuration is mounted outside /app in the container.
            # Its content matters; its host/container path does not.
            label = f"external-config:{path.name}"
        digest.update(label.encode("utf-8"))
        digest.update(path.read_bytes())
    return "sha256:" + digest.hexdigest()


class AlbumAiService:
    def __init__(self, config: ServiceConfig, health: HealthState) -> None:
        self.config = config
        self.health = health
        self.stop_event = threading.Event()
        self.repository_root = Path(__file__).resolve().parents[2]
        self.config.data_directory.mkdir(parents=True, exist_ok=True)
        self.instance_lock = InstanceLock(
            self.config.data_directory / "controller.lock"
        )
        self.current_directory = self.config.data_directory / "current"
        self.current_directory.mkdir(parents=True, exist_ok=True)
        self.database_path = self.config.data_directory / "state.sqlite3"

        self.asset_state = AssetStateStore(self.database_path)
        self.controller_state = ControllerState(self.database_path)
        self.client = ImmichClient(
            config.immich.api_url,
            config.immich.api_key,
            timeout_seconds=config.immich.request_timeout_seconds,
            page_size=config.immich.page_size,
            page_delay_seconds=config.immich.page_delay_seconds,
        )
        self.scanner = AssetScanner(
            self.client,
            self.asset_state,
            self.controller_state,
            overlap=timedelta(
                seconds=config.scheduler.incremental_overlap_seconds
            ),
        )
        additional_clients = tuple(
            ImmichClient(
                config.immich.api_url,
                account.api_key,
                timeout_seconds=config.immich.request_timeout_seconds,
                page_size=config.immich.page_size,
                page_delay_seconds=config.immich.page_delay_seconds,
            )
            for account in config.immich.additional_accounts
        )
        self.account_names = (
            "Primary",
            *(account.name for account in config.immich.additional_accounts),
        )
        self.clients = (self.client, *additional_clients)
        self.scanners = (
            self.scanner,
            *(
                AssetScanner(
                    client,
                    self.asset_state,
                    self.controller_state,
                    overlap=timedelta(
                        seconds=config.scheduler.incremental_overlap_seconds
                    ),
                )
                for client in additional_clients
            ),
        )
        self.account_identities: tuple[ServerIdentity, ...] = ()
        self.additional_album_users: tuple[dict[str, str], ...] = ()
        self.pipeline = PlanningPipeline(
            find_script_path=self.repository_root / "scripts" / "Find-ImmichTrips.ps1",
            plan_script_path=self.repository_root
            / "scripts"
            / "New-ImmichAlbumPlan.ps1",
            event_config_path=config.event_config_path,
            family_groups_path=config.family_groups_path,
            publication_directory=config.data_directory / "service-runs",
            current_plan_path=self.current_directory / "album-plan.json",
            include_current_month=config.include_current_month,
            planning_workers=config.planning_worker_count,
            run_retention_count=config.planning_run_retention_count,
            timeout_seconds=4 * 60 * 60,
            cancel_event=self.stop_event,
            termination_grace_seconds=5,
            phase_event_callback=self._planning_phase_event,
        )
        self.configuration_digest = _configuration_digest(config, self.repository_root)

    def _validate_accounts(self) -> tuple[ServerIdentity, ...]:
        identities: list[ServerIdentity] = []
        seen_fingerprints: set[str] = set()
        seen_user_ids: set[str] = set()
        for name, scanner in zip(self.account_names, self.scanners, strict=True):
            identity = scanner.validate_server()
            if identity.fingerprint in seen_fingerprints or identity.user_id in seen_user_ids:
                raise RuntimeError(
                    f"Immich account {name!r} authenticates as a user that is "
                    "already configured"
                )
            if identities and (
                identity.normalized_api_url != identities[0].normalized_api_url
            ):
                raise RuntimeError("All Immich accounts must use the same server")
            seen_fingerprints.add(identity.fingerprint)
            seen_user_ids.add(identity.user_id)
            identities.append(identity)

        self.account_identities = tuple(identities)
        self.additional_album_users = tuple(
            {"userId": identity.user_id, "role": "editor"}
            for identity in self.account_identities[1:]
        )
        return self.account_identities

    def _scanner_servers(self, primary_server: str) -> tuple[str, ...]:
        identities = getattr(self, "account_identities", ())
        if not identities:
            return (primary_server,)
        return tuple(identity.fingerprint for identity in identities)

    def _asset_client_map(self) -> dict[str, ImmichClient]:
        identities = getattr(self, "account_identities", ())
        clients = getattr(self, "clients", (self.client,))
        result: dict[str, ImmichClient] = {}
        for identity, client in zip(identities, clients, strict=True):
            for record in self.asset_state.list_assets(identity.fingerprint):
                previous = result.setdefault(record.asset_id, client)
                if previous is not client:
                    raise RuntimeError(
                        f"Immich asset ID {record.asset_id} belongs to multiple accounts"
                    )
        return result

    def _planning_phase_event(self, event: str, fields: dict[str, Any]) -> None:
        phase = str(fields.get("phase") or "")
        elapsed = fields.get("elapsedSeconds")
        if event == "planning-phase-complete":
            self.health.update(
                planningPhase=None,
                planningPhaseElapsedSeconds=None,
            )
        else:
            self.health.update(
                planningPhase=phase or None,
                planningPhaseElapsedSeconds=elapsed,
            )
        _log(event, **fields)

    def close(self) -> None:
        self.controller_state.close()
        self.asset_state.close()
        self.instance_lock.close()

    def stop(self, *_args: Any) -> None:
        self.stop_event.set()

    def _load_scheduler_state(
        self, server: str
    ) -> tuple[DebounceWindow, str | None]:
        raw = self.controller_state.get_value(server, SCHEDULER_STATE_KEY)
        if not raw:
            return DebounceWindow(), None
        value = json.loads(raw)
        calendar_month = value.get("lastCalendarMonthTrigger")
        if calendar_month is not None and not isinstance(calendar_month, str):
            raise RuntimeError("Invalid persisted calendar-month trigger")
        return (
            DebounceWindow(
                first_change=parse_utc(value.get("firstChange")),
                last_change=parse_utc(value.get("lastChange")),
            ),
            calendar_month,
        )

    def _load_debounce(self, server: str) -> DebounceWindow:
        window, _calendar_month = self._load_scheduler_state(server)
        return window

    def _save_scheduler_state(
        self,
        server: str,
        window: DebounceWindow,
        calendar_month: str | None,
    ) -> None:
        value = {
            "firstChange": _timestamp(window.first_change)
            if window.first_change
            else None,
            "lastChange": _timestamp(window.last_change)
            if window.last_change
            else None,
            "lastCalendarMonthTrigger": calendar_month,
        }
        self.controller_state.set_value(
            server,
            SCHEDULER_STATE_KEY,
            json.dumps(value, sort_keys=True, separators=(",", ":")),
        )

    def _save_debounce(self, server: str, window: DebounceWindow) -> None:
        _persisted_window, calendar_month = self._load_scheduler_state(server)
        self._save_scheduler_state(server, window, calendar_month)

    def _consume_scanner_planning_request(
        self,
        server: str,
        debounce: DebounceWindow,
        now: datetime,
    ) -> bool:
        """Durably enqueue a scanner change before acknowledging its signal."""

        pending_servers = tuple(
            candidate
            for candidate in self._scanner_servers(server)
            if self.controller_state.get_value(
                candidate, SCANNER_PENDING_PLANNING_KEY
            )
            == "1"
        )
        if not pending_servers:
            return False
        debounce.trigger(now)
        self._save_debounce(server, debounce)
        # This acknowledgement deliberately follows the durable debounce
        # write. A crash between the writes causes a harmless retrigger after
        # restart instead of losing a metadata change.
        for pending_server in pending_servers:
            self.controller_state.set_value(
                pending_server, SCANNER_PENDING_PLANNING_KEY, "0"
            )
        return True

    def _supersede_reconciliation_if_planning_pending(
        self, server: str, debounce: DebounceWindow
    ) -> bool:
        """Discard stale saved reconciliation whenever a fresh plan is queued."""

        if not debounce.pending:
            return False
        self._clear_retry(server)
        self._clear_reconcile_work(server)
        return True

    @staticmethod
    def _utc_calendar_month(now: datetime) -> str:
        if now.tzinfo is None:
            raise ValueError("Calendar trigger timestamps must include a timezone")
        return now.astimezone(timezone.utc).strftime("%Y-%m")

    def _request_calendar_planning_if_due(
        self,
        server: str,
        debounce: DebounceWindow,
        now: datetime,
    ) -> bool:
        """Durably enqueue one eligibility replan per new UTC month."""

        _persisted_window, previous_month = self._load_scheduler_state(server)
        current_month = self._utc_calendar_month(now)
        if previous_month is not None and current_month <= previous_month:
            return False

        # If another change already requested planning, that run will also see
        # the newly eligible previous month. Do not extend its trailing edge.
        if not debounce.pending:
            debounce.trigger(now)
        self._save_scheduler_state(server, debounce, current_month)
        return True

    def _full_scan_due(self, server: str, now: datetime) -> bool:
        last = parse_utc(
            self.controller_state.get_value(server, LAST_FULL_SCAN_KEY)
        )
        return last is None or (
            now - last
        ).total_seconds() >= self.config.scheduler.full_scan_interval_seconds

    def _next_periodic_reconciliation(
        self, server: str, now: datetime
    ) -> datetime:
        last = parse_utc(
            self.controller_state.get_value(
                server, LAST_RECONCILIATION_KEY
            )
        )
        if last is None:
            return now
        return last + timedelta(
            seconds=self.config.scheduler.reconciliation_interval_seconds
        )

    def _record_reconciliation_completion(
        self, server: str, completed_at: datetime
    ) -> datetime:
        self.controller_state.set_value(
            server, LAST_RECONCILIATION_KEY, _timestamp(completed_at)
        )
        return completed_at + timedelta(
            seconds=self.config.scheduler.reconciliation_interval_seconds
        )

    def _update_successful_reconciliation_health(
        self,
        *,
        status: str,
        completed_at: datetime,
        planning_run_id: str | None,
        planning_completed_at: datetime | None,
        blocked_albums: int,
        safety_stopped_albums: int,
    ) -> None:
        """Publish reconciliation success without inventing a planning run."""

        values: dict[str, Any] = {
            "status": status,
            "lastSuccessfulReconciliation": _timestamp(completed_at),
            "pendingPlanning": False,
            "blockedAlbums": blocked_albums,
            "safetyStoppedAlbums": safety_stopped_albums,
            "lastError": None,
        }
        if planning_run_id is not None:
            if planning_completed_at is None:
                raise ValueError(
                    "A planning completion timestamp is required for a planning run"
                )
            values.update(
                lastPlanningRun=planning_run_id,
                lastSuccessfulPlanning=_timestamp(planning_completed_at),
            )
        self.health.update(**values)

    def _persisted_reconciliation_work(
        self, server: str
    ) -> tuple[list[LogicalPlanRecord], list[LogicalPlanRecord]]:
        """Load the latest plan and cleanup baseline without running planners."""

        return (
            self.controller_state.list_logical_plans(
                server, active_only=True
            ),
            self.controller_state.list_reconciled_plans(
                server, active_only=True
            ),
        )

    def _run_planning(
        self, server: str
    ) -> tuple[list[LogicalPlanRecord], list[LogicalPlanRecord], str]:
        identities = getattr(self, "account_identities", ())
        if len(identities) > 1:
            snapshot = export_combined_snapshot(
                self.asset_state,
                self.current_directory / "asset-snapshot.json",
                identities,
            )
            _log(
                "household-snapshot-ready",
                accountCount=snapshot.account_count,
                assetCount=snapshot.asset_count,
                exactDuplicatesRemoved=snapshot.deduplicated_count,
            )
        else:
            snapshot = self.scanner.export_snapshot(
                self.current_directory / "asset-snapshot.json"
            )
        pipeline_result = self.pipeline.run(snapshot.path)
        parsed_plans = plans_from_json(list(pipeline_result.plans))
        previous_reconciled = self.controller_state.list_reconciled_plans(
            server, active_only=True
        )
        previous_all = self.controller_state.list_logical_plans(
            server, active_only=False
        )
        resolved = resolve_plan_identities(parsed_plans, previous_all)
        return resolved, previous_reconciled, pipeline_result.run_id

    @staticmethod
    def _merge_reconcile_results(
        additions: ReconcileResult,
        later: ReconcileResult,
    ) -> ReconcileResult:
        return ReconcileResult(
            logical_id=additions.logical_id,
            status=later.status,
            album_id=later.album_id or additions.album_id,
            added=additions.added + later.added,
            removed=additions.removed + later.removed,
            planned_additions=(
                additions.planned_additions + later.planned_additions
            ),
            planned_removals=later.planned_removals,
            detail=later.detail,
            shared=additions.shared + later.shared,
            planned_shares=(
                additions.planned_shares + later.planned_shares
            ),
            renamed=additions.renamed + later.renamed,
            planned_renames=(
                additions.planned_renames + later.planned_renames
            ),
        )

    @staticmethod
    def _merge_auxiliary_results(
        first: ReconcileResult,
        second: ReconcileResult,
    ) -> ReconcileResult:
        """Combine independent name/sharing work without hiding failures."""

        details = [detail for detail in (first.detail, second.detail) if detail]
        if "blocked" in {first.status, second.status}:
            status = "blocked"
        elif "dry-run-update" in {first.status, second.status}:
            status = "dry-run-update"
        else:
            status = "applied"
        return ReconcileResult(
            logical_id=first.logical_id,
            status=status,
            album_id=second.album_id or first.album_id,
            added=first.added + second.added,
            removed=first.removed + second.removed,
            planned_additions=(
                first.planned_additions + second.planned_additions
            ),
            planned_removals=(
                first.planned_removals + second.planned_removals
            ),
            detail="; ".join(details) or None,
            shared=first.shared + second.shared,
            planned_shares=(first.planned_shares + second.planned_shares),
            renamed=first.renamed + second.renamed,
            planned_renames=(
                first.planned_renames + second.planned_renames
            ),
        )

    @staticmethod
    def _log_reconcile_result(phase: str, result: ReconcileResult) -> None:
        _log(
            "album-reconcile",
            phase=phase,
            logicalId=result.logical_id,
            status=result.status,
            albumId=result.album_id,
            plannedAdditions=result.planned_additions,
            plannedRemovals=result.planned_removals,
            added=result.added,
            removed=result.removed,
            plannedShares=result.planned_shares,
            shared=result.shared,
            plannedRenames=result.planned_renames,
            renamed=result.renamed,
            detail=result.detail,
        )

    @staticmethod
    def _blocked_after_additions(
        additions: ReconcileResult,
        *,
        album_id: str | None,
        planned_removals: int,
        detail: str,
        status: str = "blocked",
    ) -> ReconcileResult:
        return ReconcileResult(
            logical_id=additions.logical_id,
            status=status,
            album_id=album_id or additions.album_id,
            added=additions.added,
            removed=additions.removed,
            planned_additions=additions.planned_additions,
            planned_removals=planned_removals,
            detail=detail,
            shared=additions.shared,
            planned_shares=additions.planned_shares,
            renamed=additions.renamed,
            planned_renames=additions.planned_renames,
        )

    def _reconcile_cycle(
        self,
        server: str,
        current: list[LogicalPlanRecord],
        previous_active: list[LogicalPlanRecord],
    ) -> list[ReconcileResult]:
        validate_resolved_plans(current)
        validate_resolved_plans(
            previous_active, label="previous active logical plan IDs"
        )
        reconciler = AlbumReconciler(
            self.client,
            self.controller_state,
            server,
            self.config.reconcile,
            additional_album_users=getattr(
                self, "additional_album_users", ()
            ),
            asset_clients=(
                self._asset_client_map()
                if getattr(self, "account_identities", ())
                else None
            ),
            addition_client_order=getattr(
                self, "clients", (self.client,)
            ),
        )

        # Phase 1 is destination-first. Every current album is created/resolved
        # and receives its complete desired membership before any source album
        # can lose a member. A crash here can leave duplicates, never a gap.
        results_by_id: dict[str, ReconcileResult] = {}
        result_order: list[str] = []
        for plan in current:
            result = reconciler.reconcile_additions(plan)
            results_by_id[plan.logical_id] = result
            result_order.append(plan.logical_id)
            self._log_reconcile_result("destination-add", result)

        mode = self.config.reconcile.mode
        current_ids = {plan.logical_id for plan in current}
        # A mapping can be bound before a first reconciliation completes. If
        # that plan later disappears, it exists only in logical-plan history,
        # not the promoted baseline. Include both durable histories so every
        # mapped AlbumAI album can converge to newly configured recipients.
        historical_by_id = {
            plan.logical_id: plan
            for plan in self.controller_state.list_logical_plans(
                server, active_only=False
            )
            if plan.logical_id not in current_ids
        }
        historical_by_id.update(
            {
                plan.logical_id: plan
                for plan in self.controller_state.list_reconciled_plans(
                    server, active_only=False
                )
                if plan.logical_id not in current_ids
            }
        )
        historical_plans = [
            historical_by_id[logical_id]
            for logical_id in sorted(historical_by_id)
            if self.controller_state.get_managed_album(server, logical_id)
            is not None
        ]
        historical_results: dict[str, ReconcileResult] = {}

        # Recipient configuration is converged independently of planner
        # output. Retired/inactive managed albums remain shareable, and this
        # pass is deliberately not gated by the one-time name migration.
        if (
            mode != "disabled"
            and (
                self.config.reconcile.share_with_user_ids
                or getattr(self, "additional_album_users", ())
            )
        ):
            for historical in historical_plans:
                result = reconciler.reconcile_existing_sharing(historical)
                if result.planned_shares or result.status == "blocked":
                    historical_results[historical.logical_id] = result
                    self._log_reconcile_result(
                        "historical-sharing", result
                    )

        legacy_rename_results: dict[str, ReconcileResult] = {}
        migration_complete = (
            self.controller_state.get_value(
                server, LEGACY_NAME_MIGRATION_KEY
            )
            == "complete"
        )
        if (
            not migration_complete
            and mode != "disabled"
        ):
            for historical in historical_plans:
                # Old persisted plans retain their original draft name. The
                # reconciler validates the exact marker and owner before it
                # strips that prefix from the corresponding remote album.
                if not historical.name.startswith(LEGACY_DRAFT_PREFIX):
                    continue
                result = reconciler.reconcile_legacy_name(historical)
                if result.planned_renames or result.status == "blocked":
                    legacy_rename_results[historical.logical_id] = result
                    existing = historical_results.get(
                        historical.logical_id
                    )
                    historical_results[historical.logical_id] = (
                        result
                        if existing is None
                        else self._merge_auxiliary_results(existing, result)
                    )
                    self._log_reconcile_result(
                        "legacy-name-migration", result
                    )

            current_renames_complete = all(
                result.status != "blocked"
                and result.planned_renames == result.renamed
                for result in results_by_id.values()
            )
            historical_renames_complete = all(
                result.status != "blocked"
                and result.planned_renames == result.renamed
                for result in legacy_rename_results.values()
            )
            if (
                mode != "dry-run"
                and current_renames_complete
                and historical_renames_complete
            ):
                self.controller_state.set_value(
                    server, LEGACY_NAME_MIGRATION_KEY, "complete"
                )

        if mode in {"disabled", "add-only"}:
            return [
                *[results_by_id[logical_id] for logical_id in result_order],
                *historical_results.values(),
            ]
        if mode == "dry-run":
            # Dry-run reports current-album diffs without claiming remote
            # verification or performing retirement mutations.
            return [
                *[results_by_id[logical_id] for logical_id in result_order],
                *historical_results.values(),
            ]

        intended_target_assets: set[str] = set()
        for plan in current:
            intended_target_assets.update(plan.membership)

        # Verify each destination with a fresh read. A failed write or read does
        # not authorize removal from any source that intended to move there.
        verified_target_assets: set[str] = set()
        verified_target_albums: dict[str, set[str]] = {}
        for plan in current:
            additions = results_by_id[plan.logical_id]
            if additions.status != "applied" or not additions.album_id:
                continue
            try:
                remote_ids = self.client.get_album_asset_ids(additions.album_id)
                present = set(plan.membership) & remote_ids
                verified_target_assets.update(present)
                for asset_id in present:
                    verified_target_albums.setdefault(asset_id, set()).add(
                        additions.album_id
                    )
            except Exception as exc:
                blocked = self._blocked_after_additions(
                    additions,
                    album_id=additions.album_id,
                    planned_removals=0,
                    detail=f"Destination membership verification failed: {exc}",
                )
                results_by_id[plan.logical_id] = blocked
                self._log_reconcile_result("destination-verify", blocked)

        source_records = list(current)
        baseline_membership = {
            plan.logical_id: set(plan.membership) for plan in previous_active
        }
        for previous in previous_active:
            if previous.logical_id in current_ids:
                continue
            if self.controller_state.get_managed_album(
                server, previous.logical_id
            ) is None:
                continue
            # Retired albums relinquish only members that are intended for a
            # current destination. Unrelated historical membership is retained.
            source_records.append(
                LogicalPlanRecord(
                    logical_id=previous.logical_id,
                    kind=previous.kind,
                    source_plan_id=previous.source_plan_id,
                    name=previous.name,
                    window_start=previous.window_start,
                    window_end=previous.window_end,
                    membership=frozenset(
                        set(previous.membership) - intended_target_assets
                    ),
                    plan=previous.plan,
                    active=False,
                )
            )
            result_order.append(previous.logical_id)
            results_by_id[previous.logical_id] = historical_results.pop(
                previous.logical_id,
                ReconcileResult(
                    previous.logical_id,
                    "applied",
                    None,
                    0,
                    0,
                    0,
                    0,
                ),
            )

        # Phase 2 starts with a complete read-only preflight. The absolute cap
        # is global to this cycle, while fractional safety remains per album.
        snapshots = {}
        verified_by_plan: dict[str, set[str]] = {}
        removal_blocked: set[str] = set()
        total_planned_removals = 0
        for plan in source_records:
            additions = results_by_id[plan.logical_id]
            if additions.status == "blocked":
                removal_blocked.add(plan.logical_id)
            try:
                snapshot = reconciler.inspect(plan)
                snapshots[plan.logical_id] = snapshot
                removal_set = set(snapshot.diff.to_remove)
                total_planned_removals += len(removal_set)
                verified = removal_set & verified_target_assets
                verified_by_plan[plan.logical_id] = verified
                unverified_moves = (
                    removal_set & intended_target_assets
                ) - verified
                if unverified_moves:
                    blocked = self._blocked_after_additions(
                        additions,
                        album_id=snapshot.album_id,
                        planned_removals=len(removal_set),
                        detail=(
                            f"{len(unverified_moves)} planned relocations are not "
                            "verified in a destination album; source membership was preserved"
                        ),
                    )
                    results_by_id[plan.logical_id] = blocked
                    removal_blocked.add(plan.logical_id)
                    self._log_reconcile_result("removal-preflight", blocked)
                    continue

                detail = reconciler.removal_safety_detail(
                    snapshot,
                    verified_relocations=verified,
                    tracked_remote_count=len(
                        snapshot.tracked
                        & snapshot.current
                        & baseline_membership.get(plan.logical_id, set())
                    ),
                )
                if detail is not None:
                    stopped = self._blocked_after_additions(
                        additions,
                        album_id=snapshot.album_id,
                        planned_removals=len(removal_set),
                        detail=detail,
                        status="removal-safety-stop",
                    )
                    results_by_id[plan.logical_id] = stopped
                    removal_blocked.add(plan.logical_id)
                    self._log_reconcile_result("removal-preflight", stopped)
            except Exception as exc:
                blocked = self._blocked_after_additions(
                    additions,
                    album_id=additions.album_id,
                    planned_removals=0,
                    detail=f"Removal preflight failed: {exc}",
                )
                results_by_id[plan.logical_id] = blocked
                removal_blocked.add(plan.logical_id)
                self._log_reconcile_result("removal-preflight", blocked)

        global_limit = self.config.reconcile.maximum_removals_per_run
        if total_planned_removals > global_limit:
            detail = (
                f"Cycle planned {total_planned_removals} removals, exceeding "
                f"the global limit of {global_limit}; no removals were applied. "
                "Verified destination additions may remain."
            )
            for plan in source_records:
                snapshot = snapshots.get(plan.logical_id)
                if snapshot is None or not snapshot.diff.to_remove:
                    continue
                if results_by_id[plan.logical_id].status == "blocked":
                    # Preserve the retryable failure and its accurate counters;
                    # the global guard still prevents every removal below.
                    continue
                stopped = self._blocked_after_additions(
                    results_by_id[plan.logical_id],
                    album_id=snapshot.album_id,
                    planned_removals=len(snapshot.diff.to_remove),
                    detail=detail,
                    status="removal-safety-stop",
                )
                results_by_id[plan.logical_id] = stopped
                self._log_reconcile_result("global-removal-preflight", stopped)
            return [
                *[results_by_id[logical_id] for logical_id in result_order],
                *historical_results.values(),
            ]

        remaining_budget = global_limit
        removal_phase_failed = False
        for plan in source_records:
            logical_id = plan.logical_id
            if logical_id in removal_blocked:
                continue
            snapshot = snapshots.get(logical_id)
            if snapshot is None or not snapshot.diff.to_remove:
                continue
            if removal_phase_failed:
                blocked = self._blocked_after_additions(
                    results_by_id[logical_id],
                    album_id=snapshot.album_id,
                    planned_removals=len(snapshot.diff.to_remove),
                    detail=(
                        "A previous removal mutation failed; later sources were "
                        "left unchanged for retry"
                    ),
                )
                results_by_id[logical_id] = blocked
                self._log_reconcile_result("source-remove", blocked)
                continue
            verified_relocations = verified_by_plan.get(logical_id, set())
            if verified_relocations:
                try:
                    target_album_ids = {
                        album_id
                        for asset_id in verified_relocations
                        for album_id in verified_target_albums.get(
                            asset_id, set()
                        )
                    }
                    fresh_memberships = {
                        album_id: self.client.get_album_asset_ids(album_id)
                        for album_id in sorted(target_album_ids)
                    }
                    no_longer_verified = {
                        asset_id
                        for asset_id in verified_relocations
                        if not any(
                            asset_id in fresh_memberships.get(album_id, set())
                            for album_id in verified_target_albums.get(
                                asset_id, set()
                            )
                        )
                    }
                    if no_longer_verified:
                        raise RuntimeError(
                            f"{len(no_longer_verified)} relocation targets "
                            "changed after preflight"
                        )
                except Exception as exc:
                    blocked = self._blocked_after_additions(
                        results_by_id[logical_id],
                        album_id=snapshot.album_id,
                        planned_removals=len(snapshot.diff.to_remove),
                        detail=(
                            "Destination revalidation failed immediately before "
                            f"source removal: {exc}"
                        ),
                    )
                    results_by_id[logical_id] = blocked
                    self._log_reconcile_result("source-revalidate", blocked)
                    continue
            removal = reconciler.apply_removals(
                snapshot,
                verified_relocations=verified_relocations,
                remaining_removal_budget=remaining_budget,
                tracked_remote_count=len(
                    snapshot.tracked
                    & snapshot.current
                    & baseline_membership.get(logical_id, set())
                ),
            )
            remaining_budget -= removal.removed
            merged = self._merge_reconcile_results(
                results_by_id[logical_id], removal
            )
            results_by_id[logical_id] = merged
            self._log_reconcile_result("source-remove", merged)
            if removal.status == "blocked":
                removal_phase_failed = True

        return [
            *[results_by_id[logical_id] for logical_id in result_order],
            *historical_results.values(),
        ]

    def _promote_reconciled_baseline(
        self,
        server: str,
        current: list[LogicalPlanRecord],
        results: list[ReconcileResult],
    ) -> bool:
        """Advance cleanup history only as far as remote mutations allow."""

        if any(
            result.status in {"blocked", "removal-safety-stop"}
            for result in results
        ):
            return False
        mode = self.config.reconcile.mode
        if mode == "managed-sync":
            promoted = {plan.logical_id: plan for plan in current}
            for previous in self.controller_state.list_reconciled_plans(
                server, active_only=True
            ):
                if previous.logical_id in promoted:
                    continue
                tracked = self.controller_state.tracked_assets(
                    server, previous.logical_id
                )
                if not tracked:
                    continue
                # The retired album still owns historical membership that was
                # intentionally preserved. Keep only that remaining tracked
                # set so a later destination can safely relocate it.
                promoted[previous.logical_id] = LogicalPlanRecord(
                    logical_id=previous.logical_id,
                    kind=previous.kind,
                    source_plan_id=previous.source_plan_id,
                    name=previous.name,
                    window_start=previous.window_start,
                    window_end=previous.window_end,
                    membership=frozenset(tracked),
                    plan=previous.plan,
                    active=True,
                )
            self.controller_state.replace_reconciled_plans(
                server, list(promoted.values())
            )
            return True
        if mode == "add-only":
            # Add-only applies current destinations but intentionally leaves
            # retired/source memberships in place. Retain absent baseline rows
            # so a future managed-sync still sees that pending cleanup.
            retained = {
                plan.logical_id: plan
                for plan in self.controller_state.list_reconciled_plans(
                    server, active_only=True
                )
            }
            for plan in current:
                tracked = self.controller_state.tracked_assets(
                    server, plan.logical_id
                )
                retained[plan.logical_id] = LogicalPlanRecord(
                    logical_id=plan.logical_id,
                    kind=plan.kind,
                    source_plan_id=plan.source_plan_id,
                    name=plan.name,
                    window_start=plan.window_start,
                    window_end=plan.window_end,
                    membership=frozenset(set(plan.membership) | tracked),
                    plan=plan.plan,
                    active=True,
                )
            self.controller_state.replace_reconciled_plans(
                server, list(retained.values())
            )
            return True
        # Dry-run and disabled mode do not establish remote truth.
        return False

    def _save_reconcile_work(
        self,
        server: str,
        current: list[LogicalPlanRecord],
        previous_active: list[LogicalPlanRecord],
    ) -> None:
        validate_resolved_plans(current)
        validate_resolved_plans(
            previous_active, label="previous active logical plan IDs"
        )
        payload = {
            "schemaVersion": "immich-albumai-reconcile-work/v1",
            "current": [_plan_payload(plan) for plan in current],
            "previousActive": [
                _plan_payload(plan) for plan in previous_active
            ],
        }
        self.controller_state.set_value(
            server,
            RECONCILE_WORK_KEY,
            json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
        )

    def _load_reconcile_work(
        self, server: str
    ) -> tuple[list[LogicalPlanRecord], list[LogicalPlanRecord]] | None:
        raw = self.controller_state.get_value(server, RECONCILE_WORK_KEY)
        if not raw:
            return None
        value = json.loads(raw)
        if value.get("schemaVersion") != "immich-albumai-reconcile-work/v1":
            raise RuntimeError("Unsupported persisted reconciliation work")
        current = [_plan_from_payload(item) for item in value.get("current", [])]
        previous_active = [
            _plan_from_payload(item)
            for item in value.get("previousActive", [])
        ]
        validate_resolved_plans(current)
        validate_resolved_plans(
            previous_active, label="previous active logical plan IDs"
        )
        return current, previous_active

    def _clear_reconcile_work(self, server: str) -> None:
        self.controller_state.set_value(server, RECONCILE_WORK_KEY, "")

    def _request_fresh_planning(
        self,
        server: str,
        debounce: DebounceWindow,
        now: datetime,
    ) -> None:
        """Replace an unrecoverable retry with a safe planning debounce."""

        self._clear_retry(server)
        self._clear_reconcile_work(server)
        debounce.trigger(now)
        self._save_debounce(server, debounce)
        _log("reconciliation-work-missing-rebuild")

    def _load_retry(self, server: str) -> tuple[datetime | None, bool]:
        retry_at = parse_utc(
            self.controller_state.get_value(server, "service.retry-at")
        )
        pending = (
            self.controller_state.get_value(server, "service.reconcile-pending")
            == "1"
        )
        return retry_at, pending

    def _clear_retry(self, server: str) -> None:
        self.controller_state.set_value(server, "service.retry-at", "")
        self.controller_state.set_value(server, "service.retry-attempts", "0")
        self.controller_state.set_value(server, "service.reconcile-pending", "0")

    def _schedule_retry(
        self,
        server: str,
        now: datetime,
        *,
        reconciliation_pending: bool,
    ) -> datetime:
        raw_attempts = self.controller_state.get_value(
            server, "service.retry-attempts"
        )
        attempts = int(raw_attempts or "0") + 1
        delay = min(
            6 * 60 * 60,
            self.config.scheduler.retry_interval_seconds * (2 ** (attempts - 1)),
        )
        retry_at = now + timedelta(seconds=delay)
        self.controller_state.set_value(
            server, "service.retry-at", _timestamp(retry_at)
        )
        self.controller_state.set_value(
            server, "service.retry-attempts", str(attempts)
        )
        self.controller_state.set_value(
            server,
            "service.reconcile-pending",
            "1" if reconciliation_pending else "0",
        )
        _log(
            "retry-scheduled",
            attempt=attempts,
            retryAt=_timestamp(retry_at),
            delaySeconds=delay,
            reconciliationPending=reconciliation_pending,
        )
        return retry_at

    def run(self) -> int:
        identities = self._validate_accounts()
        identity = identities[0]
        server = identity.fingerprint
        debounce = self._load_debounce(server)
        startup_now = utc_now()
        self._consume_scanner_planning_request(
            server, debounce, startup_now
        )
        previous_config_digest = self.controller_state.get_value(
            server, "service.configuration-digest"
        )
        configuration_changed = previous_config_digest != self.configuration_digest
        if configuration_changed:
            debounce.trigger(startup_now)
            self._save_debounce(server, debounce)
            _log("configuration-changed")

        next_poll = utc_now()
        next_periodic_reconciliation = self._next_periodic_reconciliation(
            server, startup_now
        )
        next_retry, reconcile_pending = self._load_retry(server)
        if self._supersede_reconciliation_if_planning_pending(
            server, debounce
        ):
            next_retry = None
            reconcile_pending = False
        elif (
            not reconcile_pending
            and self.controller_state.get_value(server, RECONCILE_WORK_KEY)
        ):
            next_retry = utc_now()
            reconcile_pending = True
            self.controller_state.set_value(
                server, "service.retry-at", _timestamp(next_retry)
            )
            self.controller_state.set_value(
                server, "service.reconcile-pending", "1"
            )
            _log("reconciliation-work-recovered")
        if reconcile_pending and next_retry is None:
            next_retry = utc_now()
        self.health.update(
            status="idle",
            serverVersion=identity.version,
            serverFingerprint=server,
            serviceVersion=SERVICE_VERSION,
            accountCount=len(identities),
        )
        _log(
            "service-started",
            version=SERVICE_VERSION,
            serverVersion=identity.version,
            albumMode=self.config.reconcile.mode,
            accountCount=len(identities),
        )

        while not self.stop_event.is_set():
            now = utc_now()
            if (
                not self.config.include_current_month
                and self._request_calendar_planning_if_due(
                    server, debounce, now
                )
            ):
                # Month eligibility changed, so any saved reconciliation plan
                # is stale. The atomically persisted debounce survives a crash
                # and supersedes the old retry with a fresh planning run.
                self._clear_retry(server)
                self._clear_reconcile_work(server)
                next_retry = None
                reconcile_pending = False
                self.health.update(
                    status="debouncing",
                    pendingPlanning=True,
                )
                _log(
                    "calendar-month-planning-requested",
                    calendarMonth=self._utc_calendar_month(now),
                    timezone="UTC",
                )
            if now >= next_poll:
                scan_started = time.monotonic()
                try:
                    scan_modes = tuple(
                        "full"
                        if self._full_scan_due(account.fingerprint, now)
                        else "incremental"
                        for account in identities
                    )
                    scan_type = (
                        scan_modes[0]
                        if len(set(scan_modes)) == 1
                        else "mixed"
                    )
                    self.health.update(status="scanning", scanType=scan_type)
                    _log(
                        "metadata-scan-started",
                        scanType=scan_type,
                        accountCount=len(identities),
                    )
                    account_results = []
                    for account_name, scanner, account_identity, mode in zip(
                        self.account_names,
                        self.scanners,
                        identities,
                        scan_modes,
                        strict=True,
                    ):
                        account_started = time.monotonic()
                        _log(
                            "metadata-account-scan-started",
                            account=account_name,
                            scanType=mode,
                        )
                        account_result = scanner.scan(
                            full=(mode == "full"), now=now
                        )
                        if (
                            account_result.identity.fingerprint
                            != account_identity.fingerprint
                        ):
                            raise RuntimeError(
                                f"Immich identity changed while scanning account "
                                f"{account_name!r}"
                            )
                        account_results.append(account_result)
                        _log(
                            "metadata-account-scan-complete",
                            account=account_name,
                            scanType=(
                                "full"
                                if account_result.full_scan
                                else "incremental"
                            ),
                            scanned=account_result.scanned_count,
                            owned=account_result.owner_asset_count,
                            active=account_result.active_asset_count,
                            membershipChanges=(
                                account_result.membership_changed_count
                            ),
                            previewChanges=(
                                account_result.preview_changed_count
                            ),
                            hardRemovals=len(
                                account_result.hard_removed_asset_ids
                            ),
                            planningRequired=(
                                account_result.requires_planning
                            ),
                            elapsedSeconds=round(
                                time.monotonic() - account_started, 3
                            ),
                        )

                    planning_required = any(
                        result.requires_planning
                        for result in account_results
                    )
                    active_asset_count = sum(
                        result.active_asset_count
                        for result in account_results
                    )
                    _log(
                        "metadata-scan-complete",
                        scanType=scan_type,
                        accountCount=len(account_results),
                        scanned=sum(
                            result.scanned_count for result in account_results
                        ),
                        owned=sum(
                            result.owner_asset_count
                            for result in account_results
                        ),
                        active=active_asset_count,
                        membershipChanges=sum(
                            result.membership_changed_count
                            for result in account_results
                        ),
                        previewChanges=sum(
                            result.preview_changed_count
                            for result in account_results
                        ),
                        hardRemovals=sum(
                            len(result.hard_removed_asset_ids)
                            for result in account_results
                        ),
                        planningRequired=planning_required,
                        elapsedSeconds=round(time.monotonic() - scan_started, 3),
                    )
                    if planning_required:
                        if not self._consume_scanner_planning_request(
                            server, debounce, now
                        ):
                            raise RuntimeError(
                                "Scanner requested planning without a durable pending signal"
                            )
                        self._clear_retry(server)
                        self._clear_reconcile_work(server)
                        next_retry = None
                        reconcile_pending = False
                    scan_completed = utc_now()
                    self.health.update(
                        status="debouncing" if debounce.pending else "idle",
                        lastSuccessfulScan=_timestamp(scan_completed),
                        activeAssetCount=active_asset_count,
                        pendingPlanning=debounce.pending,
                        lastError=None,
                    )
                except Exception as exc:
                    self.health.update(status="degraded", lastError=str(exc))
                    _log(
                        "metadata-scan-failed",
                        error=str(exc),
                        elapsedSeconds=round(time.monotonic() - scan_started, 3),
                    )
                next_poll = utc_now() + timedelta(
                    seconds=self.config.scheduler.poll_interval_seconds
                )

            now = utc_now()
            retry_ready = next_retry is None or now >= next_retry
            planning_due = retry_ready and debounce.due(
                now,
                self.config.scheduler.debounce_seconds,
                self.config.scheduler.maximum_debounce_seconds,
            )
            retry_due = retry_ready and reconcile_pending and not debounce.pending
            periodic_reconciliation_due = (
                retry_ready
                and not debounce.pending
                and not reconcile_pending
                and now >= next_periodic_reconciliation
            )
            if planning_due or retry_due or periodic_reconciliation_due:
                reconciliation_work_available = (
                    retry_due or periodic_reconciliation_due
                )
                try:
                    self.health.update(status="planning")
                    if planning_due:
                        _log("planning-started", reason="metadata-change")
                        current, previous_active, run_id = self._run_planning(server)
                        self._save_reconcile_work(
                            server, current, previous_active
                        )
                        reconciliation_work_available = True
                    elif periodic_reconciliation_due:
                        run_id = "periodic-reconcile"
                        current, previous_active = (
                            self._persisted_reconciliation_work(server)
                        )
                        self._save_reconcile_work(
                            server, current, previous_active
                        )
                        reconciliation_work_available = True
                        _log(
                            "periodic-reconciliation-started",
                            albumCount=len(current),
                        )
                    else:
                        run_id = "reconcile-retry"
                        _log("reconciliation-retry-started")
                        persisted = self._load_reconcile_work(server)
                        if persisted is None:
                            self._request_fresh_planning(
                                server, debounce, now
                            )
                            next_retry = None
                            reconcile_pending = False
                            self.health.update(
                                status="debouncing",
                                pendingPlanning=True,
                                lastError=None,
                            )
                            continue
                        current, previous_active = persisted
                    self.controller_state.replace_logical_plans(server, current)
                    self._planning_phase_event(
                        "planning-phase-started",
                        {
                            "phase": "reconcile",
                            "elapsedSeconds": 0.0,
                        },
                    )
                    reconcile_started = time.monotonic()
                    try:
                        results = self._reconcile_cycle(
                            server, current, previous_active
                        )
                    except Exception:
                        self._planning_phase_event(
                            "planning-phase-complete",
                            {
                                "phase": "reconcile",
                                "elapsedSeconds": round(
                                    time.monotonic() - reconcile_started, 3
                                ),
                                "returnCode": 1,
                                "outcome": "failed",
                            },
                        )
                        raise
                    self._planning_phase_event(
                        "planning-phase-complete",
                        {
                            "phase": "reconcile",
                            "elapsedSeconds": round(
                                time.monotonic() - reconcile_started, 3
                            ),
                            "returnCode": 0,
                            "outcome": "succeeded",
                        },
                    )
                    blocked = [result for result in results if result.status == "blocked"]
                    safety_stops = [
                        result
                        for result in results
                        if result.status == "removal-safety-stop"
                    ]
                    self._promote_reconciled_baseline(
                        server, current, results
                    )
                    completed_at = utc_now()
                    next_periodic_reconciliation = (
                        self._record_reconciliation_completion(
                            server, completed_at
                        )
                    )
                    if planning_due:
                        debounce.clear()
                        self._save_debounce(server, debounce)
                        self.controller_state.set_value(
                            server,
                            "service.configuration-digest",
                            self.configuration_digest,
                        )
                    if blocked:
                        next_retry = self._schedule_retry(
                            server, now, reconciliation_pending=True
                        )
                        reconcile_pending = True
                        status = "degraded"
                    elif safety_stops:
                        self._clear_retry(server)
                        self._clear_reconcile_work(server)
                        next_retry = None
                        reconcile_pending = False
                        status = "needs-review"
                    else:
                        self._clear_retry(server)
                        self._clear_reconcile_work(server)
                        next_retry = None
                        reconcile_pending = False
                        status = "idle"
                    self._update_successful_reconciliation_health(
                        status=status,
                        completed_at=completed_at,
                        planning_run_id=run_id if planning_due else None,
                        planning_completed_at=now if planning_due else None,
                        blocked_albums=len(blocked),
                        safety_stopped_albums=len(safety_stops),
                    )
                    _log(
                        "planning-complete",
                        runId=run_id,
                        albumCount=len(results),
                        blockedAlbums=len(blocked),
                        safetyStoppedAlbums=len(safety_stops),
                    )
                except PipelineCancelledError:
                    self.health.update(
                        status="stopping", running=False, lastError=None
                    )
                    _log("planning-cancelled", reason="service-shutdown")
                    break
                except AmbiguousPlanIdentity as exc:
                    debounce.clear()
                    self._save_debounce(server, debounce)
                    next_retry = None
                    reconcile_pending = False
                    self._clear_retry(server)
                    self._clear_reconcile_work(server)
                    next_periodic_reconciliation = (
                        self._record_reconciliation_completion(
                            server, utc_now()
                        )
                    )
                    self.health.update(status="needs-review", lastError=str(exc))
                    _log("planning-identity-ambiguous", error=str(exc))
                except Exception as exc:
                    if reconciliation_work_available and debounce.pending:
                        debounce.clear()
                        self._save_debounce(server, debounce)
                        self.controller_state.set_value(
                            server,
                            "service.configuration-digest",
                            self.configuration_digest,
                        )
                    next_retry = self._schedule_retry(
                        server,
                        now,
                        reconciliation_pending=reconciliation_work_available,
                    )
                    reconcile_pending = reconciliation_work_available
                    self.health.update(status="degraded", lastError=str(exc))
                    _log("planning-failed", error=str(exc))

            wake_at = min(
                value
                for value in (next_poll, next_retry)
                if value is not None
            )
            wait_seconds = max(1.0, min(60.0, (wake_at - utc_now()).total_seconds()))
            self.stop_event.wait(wait_seconds)

        self.health.update(status="stopping", running=False)
        _log("service-stopped")
        return 0


def main() -> int:
    config_path = Path(os.environ.get("ALBUMAI_CONFIG", "/config/service.json"))
    health = HealthState()
    server = None
    service = None
    try:
        config = load_config(config_path)
        server = start_health_server(health, config.health_port)
        service = AlbumAiService(config, health)
        signal.signal(signal.SIGTERM, service.stop)
        signal.signal(signal.SIGINT, service.stop)
        return service.run()
    except Exception as exc:
        health.update(status="fatal", running=False, lastError=str(exc))
        _log("service-fatal", error=str(exc), traceback=traceback.format_exc())
        return 1
    finally:
        if service is not None:
            service.close()
        if server is not None:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    sys.exit(main())
