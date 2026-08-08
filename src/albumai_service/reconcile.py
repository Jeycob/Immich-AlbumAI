from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable

from .config import ReconcileConfig
from .controller_state import (
    ControllerState,
    LogicalPlanRecord,
    ManagedAlbumRecord,
)
from .immich import ImmichApiError, ImmichClient


@dataclass(frozen=True)
class MembershipDiff:
    to_add: frozenset[str]
    to_remove: frozenset[str]
    preserved_user_assets: frozenset[str]


@dataclass(frozen=True)
class ReconcileResult:
    logical_id: str
    status: str
    album_id: str | None
    added: int
    removed: int
    planned_additions: int
    planned_removals: int
    detail: str | None = None


@dataclass(frozen=True)
class AlbumSnapshot:
    """Remote and locally tracked state read for one reconciliation phase."""

    plan: LogicalPlanRecord
    album_id: str | None
    would_create: bool
    current: frozenset[str]
    tracked: frozenset[str]
    diff: MembershipDiff


def compute_membership_diff(
    desired: set[str], current: set[str], tracked: set[str]
) -> MembershipDiff:
    """Remove only remote members that this controller previously added."""

    return MembershipDiff(
        to_add=frozenset(desired - current),
        to_remove=frozenset((tracked & current) - desired),
        preserved_user_assets=frozenset((current - tracked) - desired),
    )


def _batches(values: Iterable[str], size: int) -> Iterable[set[str]]:
    ordered = sorted(set(values))
    for offset in range(0, len(ordered), size):
        yield set(ordered[offset : offset + size])


class AlbumReconciler:
    def __init__(
        self,
        client: ImmichClient,
        state: ControllerState,
        server_fingerprint: str,
        config: ReconcileConfig,
    ) -> None:
        self.client = client
        self.state = state
        self.server = server_fingerprint
        self.config = config
        self._owner_loaded = False
        self._expected_owner_id: str | None = None
        self._pre_add_tracked_remote_counts: dict[str, int] = {}

    def _marker(self, logical_id: str) -> str:
        return f"[{self.config.marker_prefix}; logicalId={logical_id}]"

    def _description(self, marker: str) -> str:
        return (
            "Managed by Immich AlbumAI. Album membership may be reconciled; "
            "original assets are never edited or deleted.\n" + marker
        )

    @staticmethod
    def _has_exact_marker(album: dict, marker: str) -> bool:
        description = str(album.get("description") or "")
        return marker in {line.strip() for line in description.splitlines()}

    @staticmethod
    def _album_owner_id(album: dict) -> str | None:
        direct = album.get("ownerId")
        if direct:
            return str(direct)
        owner = album.get("owner")
        if isinstance(owner, dict) and owner.get("id"):
            return str(owner["id"])
        return None

    def _load_expected_owner_id(self) -> str | None:
        if self._owner_loaded:
            return self._expected_owner_id
        self._owner_loaded = True
        getter = getattr(self.client, "get_current_user", None)
        if getter is None:
            return None
        user = getter()
        if isinstance(user, dict) and user.get("id"):
            self._expected_owner_id = str(user["id"])
        return self._expected_owner_id

    def _validate_owned_album(
        self,
        album: dict,
        *,
        marker: str,
        mapped: ManagedAlbumRecord | None,
    ) -> None:
        if mapped is not None and mapped.marker != marker:
            raise RuntimeError(
                "Persisted album mapping has an unexpected management marker"
            )
        if not self._has_exact_marker(album, marker):
            raise RuntimeError(
                "Mapped album no longer contains its exact management marker; "
                "refusing to mutate it"
            )
        expected_owner = self._load_expected_owner_id()
        actual_owner = self._album_owner_id(album)
        if expected_owner and actual_owner and expected_owner != actual_owner:
            raise RuntimeError(
                "Mapped album is not owned by the expected Immich user; "
                "refusing to mutate it"
            )

    def _find_by_marker(self, marker: str) -> list[dict]:
        return [
            album
            for album in self.client.list_owned_albums()
            if self._has_exact_marker(album, marker)
        ]

    def _resolve_album(
        self, plan: LogicalPlanRecord
    ) -> tuple[str | None, str, bool]:
        marker = self._marker(plan.logical_id)
        mapped = self.state.get_managed_album(self.server, plan.logical_id)
        if mapped is not None:
            try:
                album = self.client.get_album(mapped.album_id)
            except ImmichApiError as exc:
                if exc.status == 404:
                    raise RuntimeError(
                        f"Mapped album {mapped.album_id} is missing; refusing to create a duplicate"
                    ) from exc
                raise
            self._validate_owned_album(album, marker=marker, mapped=mapped)
            return mapped.album_id, marker, False

        matches = self._find_by_marker(marker)
        if len(matches) > 1:
            raise RuntimeError(
                f"Multiple owned albums contain management marker for {plan.logical_id}"
            )
        if len(matches) == 1:
            album = matches[0]
            self._validate_owned_album(album, marker=marker, mapped=None)
            album_id = str(album.get("id") or "")
            if not album_id:
                raise RuntimeError("Managed album match has no ID")
            self.state.bind_managed_album(
                self.server,
                ManagedAlbumRecord(plan.logical_id, album_id, marker),
            )
            return album_id, marker, False

        if self.config.mode in {"disabled", "dry-run"}:
            return None, marker, True

        try:
            created = self.client.create_album(plan.name, self._description(marker))
            album_id = str(created.get("id") or "")
        except ImmichApiError as exc:
            if not exc.uncertain:
                raise
            matches = self._find_by_marker(marker)
            if len(matches) != 1:
                raise RuntimeError(
                    "Album creation outcome is uncertain and marker resolution was not unique"
                ) from exc
            album_id = str(matches[0].get("id") or "")
        if not album_id:
            raise RuntimeError("Immich created an album without returning an ID")
        self.state.bind_managed_album(
            self.server, ManagedAlbumRecord(plan.logical_id, album_id, marker)
        )
        return album_id, marker, True

    def inspect(self, plan: LogicalPlanRecord) -> AlbumSnapshot:
        """Read a fresh diff and recover any narrow journal crash windows."""

        album_id, _marker, would_create = self._resolve_album(plan)
        current = (
            set() if album_id is None else self.client.get_album_asset_ids(album_id)
        )
        tracked = self.state.tracked_assets(self.server, plan.logical_id)

        pending_adds = self.state.pending_attempt_assets(
            self.server, plan.logical_id, "add"
        )
        recovered_adds = pending_adds & current
        if recovered_adds:
            self.state.mark_assets_added(
                self.server, plan.logical_id, recovered_adds
            )
            self._journal(plan.logical_id, "add", recovered_adds, "confirmed")
            tracked.update(recovered_adds)

        # A process can stop after Immich accepted a removal but before the
        # controller recorded its outcome. Resolve that narrow journal window
        # against the fresh remote membership before computing a new diff.
        # Absent assets were removed successfully; present assets were not.
        if album_id is not None:
            pending_removes = self.state.pending_attempt_assets(
                self.server, plan.logical_id, "remove"
            )
            recovered_removes = pending_removes - current
            not_applied_removes = pending_removes & current
            if recovered_removes:
                self.state.mark_assets_removed(
                    self.server, plan.logical_id, recovered_removes
                )
                self._journal(
                    plan.logical_id, "remove", recovered_removes, "confirmed"
                )
                tracked.difference_update(recovered_removes)
            if not_applied_removes:
                self._journal(
                    plan.logical_id,
                    "remove",
                    not_applied_removes,
                    "not-applied",
                )

        # A remote member that disappeared outside AlbumAI is no longer owned
        # by the controller. A later manual re-add must remain user-owned.
        no_longer_remote = tracked - current
        if no_longer_remote:
            self.state.mark_assets_removed(
                self.server, plan.logical_id, no_longer_remote
            )
            tracked.difference_update(no_longer_remote)

        diff = compute_membership_diff(set(plan.membership), current, tracked)
        return AlbumSnapshot(
            plan=plan,
            album_id=album_id,
            would_create=would_create,
            current=frozenset(current),
            tracked=frozenset(tracked),
            diff=diff,
        )

    def reconcile_additions(self, plan: LogicalPlanRecord) -> ReconcileResult:
        """Create/resolve a destination and add all missing desired members."""

        if self.config.mode == "disabled":
            return ReconcileResult(
                plan.logical_id, "disabled", None, 0, 0, 0, 0
            )

        album_id: str | None = None
        planned_additions = 0
        added = 0
        try:
            snapshot = self.inspect(plan)
            album_id = snapshot.album_id
            planned_additions = len(snapshot.diff.to_add)
            self._pre_add_tracked_remote_counts[plan.logical_id] = len(
                snapshot.tracked & snapshot.current
            )
            if self.config.mode == "dry-run":
                return ReconcileResult(
                    logical_id=plan.logical_id,
                    status=(
                        "dry-run-create"
                        if snapshot.would_create
                        else "dry-run-update"
                    ),
                    album_id=album_id,
                    added=0,
                    removed=0,
                    planned_additions=planned_additions,
                    planned_removals=len(snapshot.diff.to_remove),
                )

            if not album_id:
                raise RuntimeError("Resolved album has no ID")
            for batch in _batches(snapshot.diff.to_add, self.config.add_batch_size):
                self._journal(plan.logical_id, "add", batch, "attempting")
                self.client.add_album_assets(album_id, batch)
                confirmed = self.client.get_album_asset_ids(album_id) & batch
                missing = batch - confirmed
                if confirmed:
                    self.state.mark_assets_added(
                        self.server, plan.logical_id, confirmed
                    )
                    added += len(confirmed)
                    self._journal(
                        plan.logical_id, "add", confirmed, "confirmed"
                    )
                if missing:
                    self._journal(
                        plan.logical_id, "add", missing, "not-applied"
                    )
                    raise RuntimeError(
                        f"Only {len(confirmed)} of {len(batch)} additions were confirmed"
                    )

            return ReconcileResult(
                plan.logical_id,
                "applied",
                album_id,
                added,
                0,
                planned_additions,
                0,
            )
        except Exception as exc:
            if album_id is None:
                mapped = self.state.get_managed_album(
                    self.server, plan.logical_id
                )
                if mapped is not None:
                    album_id = mapped.album_id
            return ReconcileResult(
                plan.logical_id,
                "blocked",
                album_id,
                added,
                0,
                planned_additions,
                0,
                str(exc),
            )

    def removal_safety_detail(
        self,
        snapshot: AlbumSnapshot,
        *,
        verified_relocations: set[str] | None = None,
        tracked_remote_count: int | None = None,
    ) -> str | None:
        removal_set = set(snapshot.diff.to_remove)
        verified = removal_set & set(verified_relocations or set())
        ordinary_removals = removal_set - verified
        denominator = max(
            1,
            len(snapshot.tracked & snapshot.current)
            if tracked_remote_count is None
            else tracked_remote_count,
        )
        removal_fraction = len(ordinary_removals) / denominator
        if removal_fraction > self.config.maximum_removal_fraction:
            return (
                "Planned ordinary removal fraction exceeds the configured "
                "per-album safety limit"
            )
        return None

    def pre_add_tracked_remote_count(self, logical_id: str) -> int | None:
        return self._pre_add_tracked_remote_counts.get(logical_id)

    def apply_removals(
        self,
        snapshot: AlbumSnapshot,
        *,
        verified_relocations: set[str] | None = None,
        remaining_removal_budget: int,
        tracked_remote_count: int | None = None,
    ) -> ReconcileResult:
        """Apply the exact preflighted removals within a shared cycle budget."""

        removal_set = set(snapshot.diff.to_remove)
        planned_removals = len(removal_set)
        album_id = snapshot.album_id
        if self.config.mode != "managed-sync" or not removal_set:
            return ReconcileResult(
                snapshot.plan.logical_id,
                "applied",
                album_id,
                0,
                0,
                0,
                planned_removals if self.config.mode == "managed-sync" else 0,
            )

        detail = self.removal_safety_detail(
            snapshot,
            verified_relocations=verified_relocations,
            tracked_remote_count=tracked_remote_count,
        )
        if detail is not None or planned_removals > remaining_removal_budget:
            if detail is None:
                detail = (
                    "Planned removals exceed the remaining global cycle limit; "
                    "no removals were applied"
                )
            return ReconcileResult(
                snapshot.plan.logical_id,
                "removal-safety-stop",
                album_id,
                0,
                0,
                0,
                planned_removals,
                detail,
            )

        if not album_id:
            return ReconcileResult(
                snapshot.plan.logical_id,
                "blocked",
                album_id,
                0,
                0,
                0,
                planned_removals,
                "Cannot remove members from an unresolved album",
            )

        removed = 0
        try:
            for batch in _batches(removal_set, self.config.remove_batch_size):
                if len(batch) > remaining_removal_budget - removed:
                    raise RuntimeError(
                        "Shared global removal budget was exhausted before mutation"
                    )
                self._journal(
                    snapshot.plan.logical_id, "remove", batch, "attempting"
                )
                self.client.remove_album_assets(album_id, batch)
                remaining = self.client.get_album_asset_ids(album_id) & batch
                confirmed = batch - remaining
                if confirmed:
                    self.state.mark_assets_removed(
                        self.server, snapshot.plan.logical_id, confirmed
                    )
                    removed += len(confirmed)
                    self._journal(
                        snapshot.plan.logical_id,
                        "remove",
                        confirmed,
                        "confirmed",
                    )
                if remaining:
                    self._journal(
                        snapshot.plan.logical_id,
                        "remove",
                        remaining,
                        "not-applied",
                    )
                    raise RuntimeError(
                        f"Only {len(confirmed)} of {len(batch)} removals were confirmed"
                    )
            return ReconcileResult(
                snapshot.plan.logical_id,
                "applied",
                album_id,
                0,
                removed,
                0,
                planned_removals,
            )
        except Exception as exc:
            return ReconcileResult(
                snapshot.plan.logical_id,
                "blocked",
                album_id,
                0,
                removed,
                0,
                planned_removals,
                str(exc),
            )

    def reconcile(
        self,
        plan: LogicalPlanRecord,
        *,
        verified_relocations: set[str] | None = None,
    ) -> ReconcileResult:
        """Compatibility wrapper for one album; service cycles use two phases."""

        additions = self.reconcile_additions(plan)
        if additions.status in {"blocked", "disabled"} or self.config.mode != "managed-sync":
            return additions
        try:
            snapshot = self.inspect(plan)
        except Exception as exc:
            return ReconcileResult(
                plan.logical_id,
                "blocked",
                additions.album_id,
                additions.added,
                0,
                additions.planned_additions,
                0,
                str(exc),
            )
        removals = self.apply_removals(
            snapshot,
            verified_relocations=verified_relocations,
            remaining_removal_budget=self.config.maximum_removals_per_run,
            tracked_remote_count=self._pre_add_tracked_remote_counts.get(
                plan.logical_id
            ),
        )
        return ReconcileResult(
            logical_id=plan.logical_id,
            status=removals.status,
            album_id=removals.album_id or additions.album_id,
            added=additions.added,
            removed=removals.removed,
            planned_additions=additions.planned_additions,
            planned_removals=removals.planned_removals,
            detail=removals.detail,
        )

    def _journal(
        self, logical_id: str, action: str, asset_ids: set[str], outcome: str
    ) -> None:
        self.state.journal(
            self.server,
            logical_id,
            action,
            asset_ids,
            outcome,
            datetime.now(timezone.utc).isoformat(),
        )
