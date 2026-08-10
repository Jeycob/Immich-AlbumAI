from __future__ import annotations

import json
import math
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ConfigurationError(ValueError):
    """Raised when service configuration is missing or unsafe."""


@dataclass(frozen=True)
class ImmichAccountConfig:
    name: str
    api_key: str


@dataclass(frozen=True)
class ImmichConfig:
    api_url: str
    api_key: str
    page_size: int
    request_timeout_seconds: int
    page_delay_seconds: float
    additional_accounts: tuple[ImmichAccountConfig, ...] = ()


@dataclass(frozen=True)
class SchedulerConfig:
    poll_interval_seconds: int
    debounce_seconds: int
    maximum_debounce_seconds: int
    full_scan_interval_seconds: int
    retry_interval_seconds: int
    incremental_overlap_seconds: int
    reconciliation_interval_seconds: int


@dataclass(frozen=True)
class ReconcileConfig:
    mode: str
    marker_prefix: str
    add_batch_size: int
    remove_batch_size: int
    maximum_removals_per_run: int
    maximum_removal_fraction: float
    share_with_user_ids: tuple[str, ...] = ()
    shared_user_role: str = "viewer"


@dataclass(frozen=True)
class ServiceConfig:
    immich: ImmichConfig
    scheduler: SchedulerConfig
    reconcile: ReconcileConfig
    data_directory: Path
    event_config_path: Path
    family_groups_path: Path
    include_current_month: bool
    planning_run_retention_count: int
    planning_worker_count: int
    health_port: int


def _positive_int(value: Any, name: str, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigurationError(f"{name} must be an integer")
    parsed = value
    if parsed < minimum:
        raise ConfigurationError(f"{name} must be at least {minimum}")
    return parsed


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ConfigurationError(f"{name} must be a number")
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ConfigurationError(f"{name} must be a number") from exc
    if not math.isfinite(parsed):
        raise ConfigurationError(f"{name} must be finite")
    return parsed


def _object_section(raw: dict[str, Any], name: str) -> dict[str, Any]:
    value = raw.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigurationError(f"{name} must be a JSON object")
    return dict(value)


def _reject_unknown_keys(
    value: dict[str, Any], allowed: set[str], section: str
) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        prefix = "service config" if section == "root" else section
        raise ConfigurationError(
            f"Unknown {prefix} option(s): {', '.join(unknown)}"
        )


def _boolean(section: dict[str, Any], name: str, default: bool) -> bool:
    value = section.get(name, default)
    if not isinstance(value, bool):
        raise ConfigurationError(f"planning.{name} must be true or false")
    return value


def _canonical_uuid_list(value: Any, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ConfigurationError(f"{name} must be a list")

    result: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise ConfigurationError(f"{name}[{index}] must be a canonical UUID")
        try:
            canonical = str(uuid.UUID(item))
        except (ValueError, AttributeError) as exc:
            raise ConfigurationError(
                f"{name}[{index}] must be a canonical UUID"
            ) from exc
        if item != canonical:
            raise ConfigurationError(f"{name}[{index}] must be a canonical UUID")
        if canonical in seen:
            raise ConfigurationError(f"{name} cannot contain duplicate UUIDs")
        seen.add(canonical)
        result.append(canonical)
    return tuple(result)


def _duration_seconds(section: dict[str, Any], name: str, default_minutes: int) -> int:
    minutes = _number(section.get(name, default_minutes), f"scheduler.{name}")
    if minutes <= 0:
        raise ConfigurationError(f"scheduler.{name} must be positive")
    return max(1, int(minutes * 60))


def _read_key_file(path_value: Any, label: str) -> str:
    path = Path(str(path_value or ""))
    if not str(path_value or "").strip():
        raise ConfigurationError(f"{label} must be a non-empty path")
    try:
        key = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError as exc:
        raise ConfigurationError(f"Missing API key file configured by {label}") from exc
    if not key:
        raise ConfigurationError(f"API key file configured by {label} is empty")
    return key


def _read_api_key(immich: dict[str, Any]) -> str:
    key = os.environ.get("IMMICH_API_KEY", "").strip()
    if key:
        return key

    configured_path = str(
        os.environ.get("IMMICH_API_KEY_FILE")
        or immich.get("apiKeyFile")
        or "/run/secrets/immich_api_key"
    )
    return _read_key_file(configured_path, "immich.apiKeyFile")


def _read_additional_accounts(immich: dict[str, Any]) -> tuple[ImmichAccountConfig, ...]:
    raw_accounts = immich.get("additionalAccounts", [])
    if not isinstance(raw_accounts, list):
        raise ConfigurationError("immich.additionalAccounts must be a list")

    accounts: list[ImmichAccountConfig] = []
    names: set[str] = set()
    key_files: set[str] = set()
    for index, raw_account in enumerate(raw_accounts):
        label = f"immich.additionalAccounts[{index}]"
        if not isinstance(raw_account, dict):
            raise ConfigurationError(f"{label} must be an object")
        account = dict(raw_account)
        _reject_unknown_keys(account, {"name", "apiKeyFile"}, label)
        name_value = account.get("name")
        if not isinstance(name_value, str):
            raise ConfigurationError(f"{label}.name must be a string")
        name = name_value.strip()
        if (
            not name
            or name != name_value
            or len(name) > 100
            or any(character in name for character in "\r\n\x00")
        ):
            raise ConfigurationError(
                f"{label}.name must be a trimmed single-line value up to 100 characters"
            )
        identity = name.casefold()
        if identity in names:
            raise ConfigurationError("immich.additionalAccounts contains a duplicate name")
        names.add(identity)

        key_file_value = account.get("apiKeyFile")
        if not isinstance(key_file_value, str) or not key_file_value.strip():
            raise ConfigurationError(f"{label}.apiKeyFile must be a non-empty path")
        key_file = str(Path(key_file_value).expanduser())
        if key_file in key_files:
            raise ConfigurationError(
                "immich.additionalAccounts cannot reuse an API key file"
            )
        key_files.add(key_file)
        accounts.append(
            ImmichAccountConfig(
                name=name,
                api_key=_read_key_file(key_file, f"{label}.apiKeyFile"),
            )
        )
    return tuple(accounts)


def load_config(path: Path) -> ServiceConfig:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise ConfigurationError(f"Missing service config: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigurationError(f"Invalid JSON in {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigurationError("service config must be a JSON object")

    _reject_unknown_keys(
        raw,
        {
            "schemaVersion",
            "immich",
            "scheduler",
            "planning",
            "albums",
            "dataDirectory",
            "healthPort",
        },
        "root",
    )

    if raw.get("schemaVersion") != "immich-albumai-service/v1":
        raise ConfigurationError(
            "service config schemaVersion must be immich-albumai-service/v1"
        )

    immich_raw = _object_section(raw, "immich")
    _reject_unknown_keys(
        immich_raw,
        {
            "apiUrl",
            "apiKeyFile",
            "additionalAccounts",
            "pageSize",
            "pageDelayMilliseconds",
            "requestTimeoutSeconds",
        },
        "immich",
    )
    api_url = str(os.environ.get("IMMICH_API_URL") or immich_raw.get("apiUrl") or "")
    api_url = api_url.rstrip("/")
    if not api_url.endswith("/api"):
        raise ConfigurationError("immich.apiUrl must include the /api suffix")

    scheduler_raw = _object_section(raw, "scheduler")
    _reject_unknown_keys(
        scheduler_raw,
        {
            "pollIntervalMinutes",
            "incrementalOverlapMinutes",
            "debounceMinutes",
            "maximumDebounceMinutes",
            "fullScanIntervalHours",
            "reconciliationIntervalHours",
            "retryIntervalMinutes",
        },
        "scheduler",
    )
    poll = _duration_seconds(scheduler_raw, "pollIntervalMinutes", 30)
    debounce = _duration_seconds(scheduler_raw, "debounceMinutes", 45)
    maximum_debounce = _duration_seconds(
        scheduler_raw, "maximumDebounceMinutes", 180
    )
    if maximum_debounce < debounce:
        raise ConfigurationError(
            "scheduler.maximumDebounceMinutes must not be smaller than debounceMinutes"
        )

    full_scan_hours = _number(
        scheduler_raw.get("fullScanIntervalHours", 24),
        "scheduler.fullScanIntervalHours",
    )
    full_scan_seconds = int(full_scan_hours * 3600)
    if full_scan_seconds < 3600:
        raise ConfigurationError(
            "scheduler.fullScanIntervalHours must be at least one hour"
        )
    reconciliation_hours = _number(
        scheduler_raw.get("reconciliationIntervalHours", 24),
        "scheduler.reconciliationIntervalHours",
    )
    reconciliation_seconds = int(reconciliation_hours * 3600)
    if reconciliation_seconds < 3600:
        raise ConfigurationError(
            "scheduler.reconciliationIntervalHours must be at least one hour"
        )

    reconcile_raw = _object_section(raw, "albums")
    _reject_unknown_keys(
        reconcile_raw,
        {
            "mode",
            "markerPrefix",
            "addBatchSize",
            "removeBatchSize",
            "maximumRemovalsPerRun",
            "maximumRemovalFraction",
            "shareWithUserIds",
            "sharedUserRole",
        },
        "albums",
    )
    mode = str(reconcile_raw.get("mode", "dry-run"))
    if mode not in {"disabled", "dry-run", "add-only", "managed-sync"}:
        raise ConfigurationError(
            "albums.mode must be disabled, dry-run, add-only, or managed-sync"
        )
    removal_fraction = _number(
        reconcile_raw.get("maximumRemovalFraction", 0.25),
        "albums.maximumRemovalFraction",
    )
    if not 0 <= removal_fraction <= 1:
        raise ConfigurationError("albums.maximumRemovalFraction must be from 0 to 1")
    share_with_user_ids = _canonical_uuid_list(
        reconcile_raw.get("shareWithUserIds"),
        "albums.shareWithUserIds",
    )
    shared_user_role_value = reconcile_raw.get("sharedUserRole", "viewer")
    if not isinstance(shared_user_role_value, str) or shared_user_role_value not in {
        "viewer",
        "editor",
    }:
        raise ConfigurationError("albums.sharedUserRole must be viewer or editor")
    marker_prefix_value = reconcile_raw.get(
        "markerPrefix", "Immich-AlbumAI managed:v1"
    )
    if not isinstance(marker_prefix_value, str):
        raise ConfigurationError("albums.markerPrefix must be a string")
    marker_prefix = marker_prefix_value.strip()
    if (
        not marker_prefix
        or marker_prefix != marker_prefix_value
        or len(marker_prefix) > 128
        or any(character in marker_prefix for character in "\r\n[];")
    ):
        raise ConfigurationError(
            "albums.markerPrefix must be a non-empty single-line marker "
            "without brackets or semicolons"
        )

    data_directory = Path(
        os.environ.get("ALBUMAI_DATA_DIR")
        or raw.get("dataDirectory")
        or "/data"
    ).resolve()
    planning_raw = _object_section(raw, "planning")
    _reject_unknown_keys(
        planning_raw,
        {
            "eventConfigPath",
            "familyGroupsPath",
            "includeCurrentMonth",
            "runRetentionCount",
            "workerCount",
        },
        "planning",
    )

    page_delay_milliseconds = _number(
        immich_raw.get("pageDelayMilliseconds", 250),
        "immich.pageDelayMilliseconds",
    )
    if page_delay_milliseconds < 0:
        raise ConfigurationError("immich.pageDelayMilliseconds cannot be negative")
    health_port = _positive_int(raw.get("healthPort", 8090), "healthPort")
    if health_port != 8090:
        raise ConfigurationError(
            "healthPort is fixed at 8090 by the controller container contract"
        )

    page_size = _positive_int(
        immich_raw.get("pageSize", 1000), "immich.pageSize"
    )
    if page_size > 1000:
        raise ConfigurationError("immich.pageSize must not exceed 1000")

    planning_worker_count = _positive_int(
        planning_raw.get("workerCount", 1),
        "planning.workerCount",
    )
    if planning_worker_count > 3:
        raise ConfigurationError("planning.workerCount must not exceed 3")

    return ServiceConfig(
        immich=ImmichConfig(
            api_url=api_url,
            api_key=_read_api_key(immich_raw),
            page_size=page_size,
            request_timeout_seconds=_positive_int(
                immich_raw.get("requestTimeoutSeconds", 120),
                "immich.requestTimeoutSeconds",
            ),
            page_delay_seconds=page_delay_milliseconds / 1000.0,
            additional_accounts=_read_additional_accounts(immich_raw),
        ),
        scheduler=SchedulerConfig(
            poll_interval_seconds=poll,
            debounce_seconds=debounce,
            maximum_debounce_seconds=maximum_debounce,
            full_scan_interval_seconds=full_scan_seconds,
            retry_interval_seconds=_duration_seconds(
                scheduler_raw, "retryIntervalMinutes", 5
            ),
            incremental_overlap_seconds=_duration_seconds(
                scheduler_raw, "incrementalOverlapMinutes", 10
            ),
            reconciliation_interval_seconds=reconciliation_seconds,
        ),
        reconcile=ReconcileConfig(
            mode=mode,
            marker_prefix=marker_prefix,
            add_batch_size=_positive_int(
                reconcile_raw.get("addBatchSize", 100), "albums.addBatchSize"
            ),
            remove_batch_size=_positive_int(
                reconcile_raw.get("removeBatchSize", 50), "albums.removeBatchSize"
            ),
            maximum_removals_per_run=_positive_int(
                reconcile_raw.get("maximumRemovalsPerRun", 200),
                "albums.maximumRemovalsPerRun",
            ),
            maximum_removal_fraction=removal_fraction,
            share_with_user_ids=share_with_user_ids,
            shared_user_role=shared_user_role_value,
        ),
        data_directory=data_directory,
        event_config_path=Path(
            planning_raw.get("eventConfigPath", "/config/event-engine.json")
        ),
        family_groups_path=Path(
            planning_raw.get("familyGroupsPath", "/config/family-groups.json")
        ),
        include_current_month=_boolean(
            planning_raw, "includeCurrentMonth", False
        ),
        planning_run_retention_count=_positive_int(
            planning_raw.get("runRetentionCount", 30),
            "planning.runRetentionCount",
        ),
        planning_worker_count=planning_worker_count,
        health_port=health_port,
    )
