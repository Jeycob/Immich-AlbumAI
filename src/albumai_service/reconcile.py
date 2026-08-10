from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Mapping

from .config import ReconcileConfig
from .controller_state import (
    ControllerState,
    LogicalPlanRecord,
    ManagedAlbumRecord,
)
from .immich import ImmichApiError, ImmichClient


LEGACY_DRAFT_PREFIX = "AI draft - "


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
    shared: int = 0
    planned_shares: int = 0
    renamed: int = 0
    planned_renames: int = 0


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
        *,
        additional_album_users: tuple[dict[str, str], ...] = (),
        asset_clients: Mapping[str, ImmichClient] | None = None,
        addition_client_order: tuple[ImmichClient, ...] = (),
    ) -> None:
        self.client = client
        self.state = state
        self.server = server_fingerprint
        self.config = config
        self.additional_album_users = additional_album_users
        self.asset_clients = asset_clients
        self.addition_client_order = addition_client_order or (client,)
        self._owner_loaded = False
        self._expected_owner_id: str | None = None
        self._persisted_plan_names: dict[str, str] | None = None
        self._pre_add_tracked_remote_counts: dict[str, int] = {}

    def _persisted_plan_name(self, logical_id: str) -> str | None:
        if self._persisted_plan_names is None:
            self._persisted_plan_names = {
                plan.logical_id: plan.name
                for plan in self.state.list_reconciled_plans(
                    self.server, active_only=False
                )
            }
        return self._persisted_plan_names.get(logical_id)

    def _configured_album_users(self) -> tuple[dict[str, str], ...]:
        configured = [
            {"userId": user_id, "role": str(self.config.shared_user_role)}
            for user_id in tuple(
                getattr(self.config, "share_with_user_ids", ())
            )
        ]
        configured.extend(dict(target) for target in self.additional_album_users)
        if not configured:
            return ()
        owner_id = self._load_expected_owner_id()
        if not owner_id:
            raise RuntimeError(
                "Cannot validate shared-album recipients because the current "
                "Immich user ID is unavailable"
            )
        by_user: dict[str, str] = {}
        order: list[str] = []
        for target in configured:
            user_id = str(target.get("userId") or "").strip()
            role = str(target.get("role") or "").strip()
            if not user_id or role not in {"viewer", "editor"}:
                raise RuntimeError("Configured shared-album user is invalid")
            if user_id == owner_id:
                raise RuntimeError(
                    "Shared-album recipients must not contain the API-key owner"
                )
            if user_id not in by_user:
                order.append(user_id)
                by_user[user_id] = role
            elif role == "editor":
                # A contributor API key must be able to add its own assets.
                by_user[user_id] = "editor"
        return tuple(
            {"userId": user_id, "role": by_user[user_id]}
            for user_id in order
        )

    @staticmethod
    def _album_user_roles(album: dict) -> dict[str, str]:
        roles: dict[str, str] = {}
        raw_users = album.get("albumUsers")
        if not isinstance(raw_users, list):
            return roles
        for entry in raw_users:
            if not isinstance(entry, dict):
                continue
            user = entry.get("user")
            user_id = (
                user.get("id")
                if isinstance(user, dict)
                else entry.get("userId")
            )
            if not user_id:
                continue
            roles[str(user_id)] = str(entry.get("role") or "")
        return roles

    def _ensure_album_sharing(
        self,
        album_id: str | None,
        *,
        was_created: bool,
    ) -> tuple[int, int, str | None]:
        """Add configured recipients without revoking users or changing roles."""

        configured = self._configured_album_users()
        if not configured:
            return 0, 0, None
        if album_id is None:
            return len(configured), 0, None

        album = self.client.get_album(album_id)
        current_roles = self._album_user_roles(album)
        insufficient_editors = tuple(
            target["userId"]
            for target in configured
            if target["role"] == "editor"
            and target["userId"] in current_roles
            and current_roles[target["userId"]] not in {"editor", "owner"}
        )
        if insufficient_editors:
            return (
                len(configured),
                0,
                "Configured contributor account is already shared as a viewer. "
                "Change its role to editor in Immich before AlbumAI can merge "
                "that user's photos into this album: "
                + ", ".join(insufficient_editors),
            )
        missing = tuple(
            target for target in configured if target["userId"] not in current_roles
        )
        planned = len(configured) if was_created else len(missing)

        def confirmed_count(roles: dict[str, str]) -> int:
            targets = configured if was_created else missing
            return sum(target["userId"] in roles for target in targets)

        if self.config.mode == "dry-run":
            return planned, 0, None

        for target in missing:
            try:
                self.client.add_album_users(album_id, (target,))
            except Exception as exc:
                try:
                    verified_after_error = self._album_user_roles(
                        self.client.get_album(album_id)
                    )
                    confirmed = confirmed_count(verified_after_error)
                except Exception:
                    confirmed = confirmed_count(current_roles)
                return (
                    planned,
                    confirmed,
                    "Failed to share the managed album with configured Immich "
                    f"user {target['userId']}; the remote state was re-read "
                    f"after the API error: {exc}",
                )

        verified = self._album_user_roles(self.client.get_album(album_id))
        absent = [
            target["userId"]
            for target in configured
            if target["userId"] not in verified
        ]
        if absent:
            return (
                planned,
                confirmed_count(verified),
                f"Only {len(configured) - len(absent)} of "
                f"{len(configured)} shared-album recipients were confirmed",
            )
        return planned, confirmed_count(verified), None

    def _ensure_legacy_album_name(
        self,
        album_id: str | None,
        desired_name: str,
        *,
        expected_legacy_name: str | None,
        was_created: bool,
    ) -> tuple[int, int, str | None]:
        """Migrate only AlbumAI's old draft prefix; preserve other renames."""

        if album_id is None or was_created:
            return 0, 0, None
        album = self.client.get_album(album_id)
        current_name = str(album.get("albumName") or "")
        if (
            current_name == desired_name
            or expected_legacy_name is None
            or not expected_legacy_name.startswith(LEGACY_DRAFT_PREFIX)
            or current_name != expected_legacy_name
        ):
            return 0, 0, None
        if self.config.mode == "dry-run":
            return 1, 0, None

        try:
            self.client.update_album_name(album_id, desired_name)
        except Exception as exc:
            try:
                verified_after_error = self.client.get_album(album_id)
                confirmed = int(
                    str(verified_after_error.get("albumName") or "")
                    == desired_name
                )
            except Exception:
                confirmed = 0
            return (
                1,
                confirmed,
                "Failed to rename the legacy managed album; the remote state "
                f"was re-read after the API error: {exc}",
            )

        try:
            verified = self.client.get_album(album_id)
        except Exception as exc:
            return 1, 0, f"Managed album rename verification failed: {exc}"
        if str(verified.get("albumName") or "") != desired_name:
            return 1, 0, "Managed album rename was not confirmed"
        return 1, 1, None

    def reconcile_legacy_name(self, plan: LogicalPlanRecord) -> ReconcileResult:
        """Migrate an already managed historical album without touching assets."""

        desired_name = (
            plan.name[len(LEGACY_DRAFT_PREFIX) :]
            if plan.name.startswith(LEGACY_DRAFT_PREFIX)
            else plan.name
        )
        album_id: str | None = None
        planned = 0
        renamed = 0
        try:
            mapped = self.state.get_managed_album(self.server, plan.logical_id)
            if mapped is None or self.config.mode == "disabled":
                return ReconcileResult(
                    plan.logical_id, "applied", None, 0, 0, 0, 0
                )
            album_id, _marker, would_create = self._resolve_album(plan)
            if would_create:
                raise RuntimeError(
                    "Historical managed album unexpectedly resolved as new"
                )
            planned, renamed, error = self._ensure_legacy_album_name(
                album_id,
                desired_name,
                expected_legacy_name=plan.name,
                was_created=False,
            )
            if error is not None:
                raise RuntimeError(error)
            return ReconcileResult(
                logical_id=plan.logical_id,
                status="dry-run-update" if self.config.mode == "dry-run" else "applied",
                album_id=album_id,
                added=0,
                removed=0,
                planned_additions=0,
                planned_removals=0,
                renamed=renamed,
                planned_renames=planned,
            )
        except Exception as exc:
            return ReconcileResult(
                logical_id=plan.logical_id,
                status="blocked",
                album_id=album_id,
                added=0,
                removed=0,
                planned_additions=0,
                planned_removals=0,
                detail=str(exc),
                renamed=renamed,
                planned_renames=planned,
            )

    def reconcile_existing_sharing(
        self, plan: LogicalPlanRecord
    ) -> ReconcileResult:
        """Converge sharing for an existing managed album only.

        Historical plans must never recreate an album or touch its name or
        membership.  The persisted mapping, exact marker, and owner are still
        validated by ``_resolve_album`` before any recipient is added.
        """

        if self.config.mode == "disabled":
            return ReconcileResult(
                plan.logical_id, "disabled", None, 0, 0, 0, 0
            )

        album_id: str | None = None
        planned_shares = 0
        shared = 0
        try:
            mapped = self.state.get_managed_album(
                self.server, plan.logical_id
            )
            if mapped is None:
                raise RuntimeError(
                    "Historical plan has no persisted managed-album mapping; "
                    "refusing to discover or create an album while reconciling sharing"
                )
            album_id, _marker, would_create = self._resolve_album(plan)
            if would_create or album_id is None:
                raise RuntimeError(
                    "Historical managed album unexpectedly resolved as new"
                )
            planned_shares, shared, error = self._ensure_album_sharing(
                album_id,
                was_created=False,
            )
            if error is not None:
                raise RuntimeError(error)
            return ReconcileResult(
                logical_id=plan.logical_id,
                status=(
                    "dry-run-update"
                    if self.config.mode == "dry-run"
                    else "applied"
                ),
                album_id=album_id,
                added=0,
                removed=0,
                planned_additions=0,
                planned_removals=0,
                shared=shared,
                planned_shares=planned_shares,
            )
        except Exception as exc:
            return ReconcileResult(
                logical_id=plan.logical_id,
                status="blocked",
                album_id=album_id,
                added=0,
                removed=0,
                planned_additions=0,
                planned_removals=0,
                detail=str(exc),
                shared=shared,
                planned_shares=planned_shares,
            )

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
        album_users = album.get("albumUsers")
        if isinstance(album_users, list):
            for entry in album_users:
                if not isinstance(entry, dict) or entry.get("role") != "owner":
                    continue
                user = entry.get("user")
                if isinstance(user, dict) and user.get("id"):
                    return str(user["id"])
            if album_users and isinstance(album_users[0], dict):
                first_user = album_users[0].get("user")
                if isinstance(first_user, dict) and first_user.get("id"):
                    return str(first_user["id"])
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
        if expected_owner and actual_owner != expected_owner:
            raise RuntimeError(
                "Mapped album ownership could not be proven for the expected "
                "Immich user; refusing to mutate it"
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
            album_users = self._configured_album_users()
            if album_users:
                created = self.client.create_album(
                    plan.name,
                    self._description(marker),
                    album_users=album_users,
                )
            else:
                created = self.client.create_album(
                    plan.name, self._description(marker)
                )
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
        planned_shares = 0
        planned_renames = 0
        added = 0
        shared = 0
        renamed = 0
        try:
            snapshot = self.inspect(plan)
            album_id = snapshot.album_id
            planned_additions = len(snapshot.diff.to_add)
            planned_renames, renamed, rename_error = self._ensure_legacy_album_name(
                album_id,
                plan.name,
                expected_legacy_name=self._persisted_plan_name(
                    plan.logical_id
                ),
                was_created=snapshot.would_create,
            )
            if rename_error is not None:
                raise RuntimeError(rename_error)
            planned_shares, shared, sharing_error = self._ensure_album_sharing(
                album_id,
                was_created=snapshot.would_create,
            )
            if sharing_error is not None:
                raise RuntimeError(sharing_error)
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
                    shared=0,
                    planned_shares=planned_shares,
                    renamed=0,
                    planned_renames=planned_renames,
                )

            if not album_id:
                raise RuntimeError("Resolved album has no ID")
            additions_by_client: dict[ImmichClient, set[str]] = {}
            for asset_id in snapshot.diff.to_add:
                if self.asset_clients is None:
                    addition_client = self.client
                else:
                    addition_client = self.asset_clients.get(asset_id)
                    if addition_client is None:
                        raise RuntimeError(
                            f"No configured Immich account owns planned asset {asset_id}"
                        )
                additions_by_client.setdefault(addition_client, set()).add(asset_id)

            ordered_clients = [
                candidate
                for candidate in self.addition_client_order
                if candidate in additions_by_client
            ]
            ordered_clients.extend(
                sorted(
                    (
                        candidate
                        for candidate in additions_by_client
                        if candidate not in ordered_clients
                    ),
                    key=id,
                )
            )
            for addition_client in ordered_clients:
                client_assets = additions_by_client[addition_client]
                for batch in _batches(
                    client_assets, self.config.add_batch_size
                ):
                    self._journal(plan.logical_id, "add", batch, "attempting")
                    addition_client.add_album_assets(album_id, batch)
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
                logical_id=plan.logical_id,
                status="applied",
                album_id=album_id,
                added=added,
                removed=0,
                planned_additions=planned_additions,
                planned_removals=0,
                shared=shared,
                planned_shares=planned_shares,
                renamed=renamed,
                planned_renames=planned_renames,
            )
        except Exception as exc:
            if album_id is None:
                mapped = self.state.get_managed_album(
                    self.server, plan.logical_id
                )
                if mapped is not None:
                    album_id = mapped.album_id
            return ReconcileResult(
                logical_id=plan.logical_id,
                status="blocked",
                album_id=album_id,
                added=added,
                removed=0,
                planned_additions=planned_additions,
                planned_removals=0,
                detail=str(exc),
                shared=shared,
                planned_shares=planned_shares,
                renamed=renamed,
                planned_renames=planned_renames,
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
                logical_id=plan.logical_id,
                status="blocked",
                album_id=additions.album_id,
                added=additions.added,
                removed=0,
                planned_additions=additions.planned_additions,
                planned_removals=0,
                detail=str(exc),
                shared=additions.shared,
                planned_shares=additions.planned_shares,
                renamed=additions.renamed,
                planned_renames=additions.planned_renames,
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
            shared=additions.shared,
            planned_shares=additions.planned_shares,
            renamed=additions.renamed,
            planned_renames=additions.planned_renames,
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
