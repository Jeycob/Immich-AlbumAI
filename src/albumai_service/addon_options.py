from __future__ import annotations

import copy
import json
import math
import os
import stat
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit


class AddonConfigurationError(ValueError):
    """Raised when Home Assistant App options are incomplete or unsafe."""


@dataclass(frozen=True)
class PreparedImmichAccount:
    name: str
    api_key: str
    api_key_path: Path


@dataclass(frozen=True)
class PreparedAddonConfig:
    service_config: dict[str, Any]
    event_config: dict[str, Any]
    family_groups: dict[str, list[str]]
    api_key: str
    additional_accounts: tuple[PreparedImmichAccount, ...]
    nice_level: int
    ionice_idle: bool
    summary: dict[str, Any]


ROOT_KEYS = {
    "immich",
    "additional_accounts",
    "scheduler",
    "albums",
    "planning",
    "home",
    "family",
    "trip_policy",
    "runtime",
}

SECTION_KEYS: dict[str, set[str]] = {
    "immich": {
        "api_url",
        "api_key",
        "page_size",
        "page_delay_milliseconds",
        "request_timeout_seconds",
    },
    "scheduler": {
        "poll_interval_minutes",
        "incremental_overlap_minutes",
        "debounce_minutes",
        "maximum_debounce_minutes",
        "full_scan_interval_hours",
        "reconciliation_interval_hours",
        "retry_interval_minutes",
    },
    "albums": {
        "mode",
        "marker_prefix",
        "add_batch_size",
        "remove_batch_size",
        "maximum_removals_per_run",
        "maximum_removal_fraction",
        "share_with_user_ids",
        "shared_user_role",
    },
    "planning": {"include_current_month", "run_retention_count"},
    "home": {"countries", "radius_km", "city_exceptions"},
    "family": {"core", "extended", "friends"},
    "trip_policy": {
        "minimum_gps_assets",
        "minimum_span_hours",
        "foreign_day_trip_maximum_hours",
        "suppress_monthly_for_family_foreign_trip",
        "suppress_monthly_day_trips",
        "create_album_for_day_trips",
        "carry_suppressed_monthly_candidates_forward",
        "minimum_monthly_assets",
    },
    "runtime": {"planning_workers", "nice_level", "ionice_idle"},
}


def _reject_unknown(value: dict[str, Any], allowed: set[str], label: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise AddonConfigurationError(
            f"Unknown {label} option(s): {', '.join(unknown)}"
        )


def _section(options: dict[str, Any], name: str) -> dict[str, Any]:
    value = options.get(name, {})
    if not isinstance(value, dict):
        raise AddonConfigurationError(f"{name} must be an object")
    result = dict(value)
    _reject_unknown(result, SECTION_KEYS[name], name)
    return result


def _integer(
    value: Any,
    label: str,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    if value is None:
        value = default
    if isinstance(value, bool) or not isinstance(value, int):
        raise AddonConfigurationError(f"{label} must be an integer")
    if not minimum <= value <= maximum:
        raise AddonConfigurationError(
            f"{label} must be between {minimum} and {maximum}"
        )
    return value


def _number(
    value: Any,
    label: str,
    *,
    default: float,
    minimum: float,
    maximum: float,
) -> float:
    if value is None:
        value = default
    if isinstance(value, bool):
        raise AddonConfigurationError(f"{label} must be a number")
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise AddonConfigurationError(f"{label} must be a number") from exc
    if not math.isfinite(parsed) or not minimum <= parsed <= maximum:
        raise AddonConfigurationError(
            f"{label} must be between {minimum} and {maximum}"
        )
    return parsed


def _boolean(value: Any, label: str, *, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise AddonConfigurationError(f"{label} must be true or false")
    return value


def _clean_text(value: Any, label: str, *, default: str | None = None) -> str:
    if value is None:
        value = default
    if not isinstance(value, str):
        raise AddonConfigurationError(f"{label} must be a string")
    cleaned = unicodedata.normalize("NFC", value.strip())
    if not cleaned or any(character in cleaned for character in "\r\n\x00"):
        raise AddonConfigurationError(f"{label} must be a non-empty single line")
    return cleaned


def _string_list(
    value: Any,
    label: str,
    *,
    default: list[str] | None = None,
    allow_empty: bool,
) -> list[str]:
    if value is None:
        value = [] if default is None else default
    if not isinstance(value, list):
        raise AddonConfigurationError(f"{label} must be a list")
    result: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        cleaned = _clean_text(item, f"{label}[{index}]")
        identity = cleaned.casefold()
        if identity in seen:
            raise AddonConfigurationError(f"{label} contains a duplicate value")
        seen.add(identity)
        result.append(cleaned)
    if not allow_empty and not result:
        raise AddonConfigurationError(f"{label} must contain at least one value")
    return result


def _canonical_uuid_list(value: Any, label: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise AddonConfigurationError(f"{label} must be a list")
    result: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise AddonConfigurationError(
                f"{label}[{index}] must be a canonical UUID"
            )
        try:
            canonical = str(uuid.UUID(item))
        except (ValueError, AttributeError) as exc:
            raise AddonConfigurationError(
                f"{label}[{index}] must be a canonical UUID"
            ) from exc
        if item != canonical:
            raise AddonConfigurationError(
                f"{label}[{index}] must be a canonical UUID"
            )
        if canonical in seen:
            raise AddonConfigurationError(f"{label} cannot contain duplicate UUIDs")
        seen.add(canonical)
        result.append(canonical)
    return result


def _additional_immich_accounts(
    value: Any, runtime_directory: Path, primary_api_key: str
) -> tuple[PreparedImmichAccount, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise AddonConfigurationError("additional_accounts must be a list")

    result: list[PreparedImmichAccount] = []
    names: set[str] = set()
    keys = {primary_api_key}
    for index, raw_account in enumerate(value):
        label = f"additional_accounts[{index}]"
        if not isinstance(raw_account, dict):
            raise AddonConfigurationError(f"{label} must be an object")
        account = dict(raw_account)
        _reject_unknown(account, {"name", "api_key"}, label)
        name = _clean_text(account.get("name"), f"{label}.name")
        if len(name) > 100:
            raise AddonConfigurationError(f"{label}.name is too long")
        name_identity = name.casefold()
        if name_identity in names:
            raise AddonConfigurationError(
                "additional_accounts contains a duplicate name"
            )
        names.add(name_identity)

        api_key = _clean_text(account.get("api_key"), f"{label}.api_key")
        if len(api_key) < 8:
            raise AddonConfigurationError(f"{label}.api_key is too short")
        if api_key in keys:
            raise AddonConfigurationError(
                "additional_accounts contains a duplicate API key"
            )
        keys.add(api_key)
        result.append(
            PreparedImmichAccount(
                name=name,
                api_key=api_key,
                api_key_path=runtime_directory / f"immich_api_key_{index + 1}",
            )
        )
    return tuple(result)


def _normalize_api_url(value: Any) -> str:
    raw = _clean_text(value, "immich.api_url")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise AddonConfigurationError("immich.api_url is not a valid URL") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise AddonConfigurationError(
            "immich.api_url must be an absolute http or https URL"
        )
    if parsed.username is not None or parsed.password is not None:
        raise AddonConfigurationError("immich.api_url must not contain credentials")
    if parsed.query or parsed.fragment:
        raise AddonConfigurationError(
            "immich.api_url must not contain a query string or fragment"
        )
    if port is not None and not 1 <= port <= 65535:
        raise AddonConfigurationError("immich.api_url contains an invalid port")
    path = parsed.path.rstrip("/")
    if not path.endswith("/api"):
        raise AddonConfigurationError("immich.api_url must include the /api suffix")
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _city_exceptions(value: Any) -> list[dict[str, Any]]:
    entries = _string_list(
        value,
        "home.city_exceptions",
        default=[],
        allow_empty=True,
    )
    grouped: dict[str, tuple[str, list[str]]] = {}
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        if entry.count("|") != 1:
            raise AddonConfigurationError(
                "Each home.city_exceptions value must use Country|City"
            )
        country_raw, city_raw = entry.split("|", 1)
        country = _clean_text(country_raw, "home.city_exceptions country")
        city = _clean_text(city_raw, "home.city_exceptions city")
        key = (country.casefold(), city.casefold())
        if key in seen:
            raise AddonConfigurationError(
                "home.city_exceptions contains a duplicate country/city pair"
            )
        seen.add(key)
        country_key = country.casefold()
        if country_key not in grouped:
            grouped[country_key] = (country, [])
        grouped[country_key][1].append(city)
    return [
        {"country": country, "cities": cities}
        for country, cities in grouped.values()
    ]


def _family_groups(value: dict[str, Any]) -> dict[str, list[str]]:
    groups = {
        "coreFamily": _string_list(
            value.get("core"), "family.core", default=[], allow_empty=True
        ),
        "extendedFamily": _string_list(
            value.get("extended"),
            "family.extended",
            default=[],
            allow_empty=True,
        ),
        "friends": _string_list(
            value.get("friends"), "family.friends", default=[], allow_empty=True
        ),
    }
    owners: dict[str, str] = {}
    for group, people in groups.items():
        for person in people:
            identity = person.casefold()
            previous = owners.get(identity)
            if previous is not None:
                raise AddonConfigurationError(
                    f"A family person cannot appear in both {previous} and {group}"
                )
            owners[identity] = group
    return groups


def load_options(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise AddonConfigurationError(f"Missing Home Assistant options: {path}") from exc
    except json.JSONDecodeError as exc:
        raise AddonConfigurationError("Home Assistant options contain invalid JSON") from exc
    if not isinstance(value, dict):
        raise AddonConfigurationError("Home Assistant options must be an object")
    return value


def prepare_config(
    options: dict[str, Any],
    *,
    event_defaults: dict[str, Any],
    runtime_directory: Path,
    data_directory: Path,
) -> PreparedAddonConfig:
    _reject_unknown(options, ROOT_KEYS, "root")
    immich = _section(options, "immich")
    scheduler = _section(options, "scheduler")
    albums = _section(options, "albums")
    planning = _section(options, "planning")
    home = _section(options, "home")
    family = _section(options, "family")
    trip_policy = _section(options, "trip_policy")
    runtime = _section(options, "runtime")

    api_url = _normalize_api_url(immich.get("api_url"))
    api_key = _clean_text(immich.get("api_key"), "immich.api_key")
    if len(api_key) < 8:
        raise AddonConfigurationError("immich.api_key is too short")
    additional_accounts = _additional_immich_accounts(
        options.get("additional_accounts"), runtime_directory, api_key
    )

    page_size = _integer(
        immich.get("page_size"),
        "immich.page_size",
        default=500,
        minimum=10,
        maximum=1000,
    )
    page_delay = _integer(
        immich.get("page_delay_milliseconds"),
        "immich.page_delay_milliseconds",
        default=500,
        minimum=0,
        maximum=10000,
    )
    request_timeout = _integer(
        immich.get("request_timeout_seconds"),
        "immich.request_timeout_seconds",
        default=120,
        minimum=10,
        maximum=600,
    )

    poll = _integer(
        scheduler.get("poll_interval_minutes"),
        "scheduler.poll_interval_minutes",
        default=30,
        minimum=5,
        maximum=1440,
    )
    overlap = _integer(
        scheduler.get("incremental_overlap_minutes"),
        "scheduler.incremental_overlap_minutes",
        default=10,
        minimum=1,
        maximum=1440,
    )
    debounce = _integer(
        scheduler.get("debounce_minutes"),
        "scheduler.debounce_minutes",
        default=45,
        minimum=5,
        maximum=1440,
    )
    maximum_debounce = _integer(
        scheduler.get("maximum_debounce_minutes"),
        "scheduler.maximum_debounce_minutes",
        default=180,
        minimum=5,
        maximum=10080,
    )
    if maximum_debounce < debounce:
        raise AddonConfigurationError(
            "scheduler.maximum_debounce_minutes must not be smaller than debounce_minutes"
        )
    full_scan = _integer(
        scheduler.get("full_scan_interval_hours"),
        "scheduler.full_scan_interval_hours",
        default=24,
        minimum=1,
        maximum=720,
    )
    reconciliation = _integer(
        scheduler.get("reconciliation_interval_hours"),
        "scheduler.reconciliation_interval_hours",
        default=24,
        minimum=1,
        maximum=720,
    )
    retry = _integer(
        scheduler.get("retry_interval_minutes"),
        "scheduler.retry_interval_minutes",
        default=10,
        minimum=1,
        maximum=1440,
    )

    mode = _clean_text(albums.get("mode"), "albums.mode", default="dry-run")
    if mode not in {"disabled", "dry-run", "add-only", "managed-sync"}:
        raise AddonConfigurationError(
            "albums.mode must be disabled, dry-run, add-only, or managed-sync"
        )
    marker_prefix = _clean_text(
        albums.get("marker_prefix"),
        "albums.marker_prefix",
        default="Immich-AlbumAI managed:v1",
    )
    if len(marker_prefix) > 128 or any(
        character in marker_prefix for character in "[];"
    ):
        raise AddonConfigurationError("albums.marker_prefix contains unsafe characters")
    add_batch = _integer(
        albums.get("add_batch_size"),
        "albums.add_batch_size",
        default=100,
        minimum=1,
        maximum=1000,
    )
    remove_batch = _integer(
        albums.get("remove_batch_size"),
        "albums.remove_batch_size",
        default=50,
        minimum=1,
        maximum=1000,
    )
    maximum_removals = _integer(
        albums.get("maximum_removals_per_run"),
        "albums.maximum_removals_per_run",
        default=200,
        minimum=1,
        maximum=10000,
    )
    removal_fraction = _number(
        albums.get("maximum_removal_fraction"),
        "albums.maximum_removal_fraction",
        default=0.25,
        minimum=0,
        maximum=1,
    )
    share_with_user_ids = _canonical_uuid_list(
        albums.get("share_with_user_ids"),
        "albums.share_with_user_ids",
    )
    shared_user_role = _clean_text(
        albums.get("shared_user_role"),
        "albums.shared_user_role",
        default="viewer",
    )
    if shared_user_role not in {"viewer", "editor"}:
        raise AddonConfigurationError(
            "albums.shared_user_role must be viewer or editor"
        )

    include_current_month = _boolean(
        planning.get("include_current_month"),
        "planning.include_current_month",
        default=False,
    )
    retention = _integer(
        planning.get("run_retention_count"),
        "planning.run_retention_count",
        default=30,
        minimum=2,
        maximum=365,
    )

    countries = _string_list(
        home.get("countries"),
        "home.countries",
        default=["Czech Republic"],
        allow_empty=False,
    )
    radius_km = _number(
        home.get("radius_km"),
        "home.radius_km",
        default=12,
        minimum=1,
        maximum=100,
    )
    city_exceptions = _city_exceptions(home.get("city_exceptions"))
    groups = _family_groups(family)

    minimum_gps_assets = _integer(
        trip_policy.get("minimum_gps_assets"),
        "trip_policy.minimum_gps_assets",
        default=3,
        minimum=1,
        maximum=100,
    )
    minimum_span_hours = _number(
        trip_policy.get("minimum_span_hours"),
        "trip_policy.minimum_span_hours",
        default=2,
        minimum=0,
        maximum=168,
    )
    day_trip_hours = _number(
        trip_policy.get("foreign_day_trip_maximum_hours"),
        "trip_policy.foreign_day_trip_maximum_hours",
        default=36,
        minimum=1,
        maximum=168,
    )
    minimum_monthly_assets = _integer(
        trip_policy.get("minimum_monthly_assets"),
        "trip_policy.minimum_monthly_assets",
        default=15,
        minimum=1,
        maximum=10000,
    )

    if not isinstance(event_defaults, dict):
        raise AddonConfigurationError("Bundled event defaults must be an object")
    event_config = copy.deepcopy(event_defaults)
    for required in ("home", "trips", "albums"):
        if not isinstance(event_config.get(required), dict):
            raise AddonConfigurationError(
                f"Bundled event defaults are missing the {required} section"
            )
    event_config["home"]["countries"] = countries
    event_config["home"]["cityExceptions"] = city_exceptions
    event_config["home"]["radiusKm"] = radius_km
    event_config["trips"]["minimumGpsAssets"] = minimum_gps_assets
    event_config["trips"]["minimumSpanHours"] = minimum_span_hours
    event_config["trips"]["foreignDayTripMaximumHours"] = day_trip_hours
    event_config["albums"]["suppressMonthlyForFamilyForeignTrip"] = _boolean(
        trip_policy.get("suppress_monthly_for_family_foreign_trip"),
        "trip_policy.suppress_monthly_for_family_foreign_trip",
        default=True,
    )
    event_config["albums"]["suppressMonthlyDayTrips"] = _boolean(
        trip_policy.get("suppress_monthly_day_trips"),
        "trip_policy.suppress_monthly_day_trips",
        default=False,
    )
    event_config["albums"]["createAlbumForDayTrips"] = _boolean(
        trip_policy.get("create_album_for_day_trips"),
        "trip_policy.create_album_for_day_trips",
        default=False,
    )
    event_config["albums"]["carrySuppressedMonthlyCandidatesForward"] = _boolean(
        trip_policy.get("carry_suppressed_monthly_candidates_forward"),
        "trip_policy.carry_suppressed_monthly_candidates_forward",
        default=True,
    )
    event_config["albums"]["minimumMonthlyAssets"] = minimum_monthly_assets

    planning_workers = _integer(
        runtime.get("planning_workers"),
        "runtime.planning_workers",
        default=2,
        minimum=1,
        maximum=3,
    )
    nice_level = _integer(
        runtime.get("nice_level"),
        "runtime.nice_level",
        default=10,
        minimum=0,
        maximum=19,
    )
    ionice_idle = _boolean(
        runtime.get("ionice_idle"), "runtime.ionice_idle", default=True
    )

    secret_path = runtime_directory / "immich_api_key"
    event_path = runtime_directory / "event-engine.json"
    family_path = runtime_directory / "family-groups.json"
    service_config = {
        "schemaVersion": "immich-albumai-service/v1",
        "immich": {
            "apiUrl": api_url,
            "apiKeyFile": secret_path.as_posix(),
            "additionalAccounts": [
                {
                    "name": account.name,
                    "apiKeyFile": account.api_key_path.as_posix(),
                }
                for account in additional_accounts
            ],
            "pageSize": page_size,
            "pageDelayMilliseconds": page_delay,
            "requestTimeoutSeconds": request_timeout,
        },
        "scheduler": {
            "pollIntervalMinutes": poll,
            "incrementalOverlapMinutes": overlap,
            "debounceMinutes": debounce,
            "maximumDebounceMinutes": maximum_debounce,
            "fullScanIntervalHours": full_scan,
            "reconciliationIntervalHours": reconciliation,
            "retryIntervalMinutes": retry,
        },
        "planning": {
            "eventConfigPath": event_path.as_posix(),
            "familyGroupsPath": family_path.as_posix(),
            "includeCurrentMonth": include_current_month,
            "runRetentionCount": retention,
            "workerCount": planning_workers,
        },
        "albums": {
            "mode": mode,
            "markerPrefix": marker_prefix,
            "addBatchSize": add_batch,
            "removeBatchSize": remove_batch,
            "maximumRemovalsPerRun": maximum_removals,
            "maximumRemovalFraction": removal_fraction,
            "shareWithUserIds": share_with_user_ids,
            "sharedUserRole": shared_user_role,
        },
        "dataDirectory": data_directory.as_posix(),
        "healthPort": 8090,
    }
    summary = {
        "immichApiUrl": api_url,
        "albumMode": mode,
        "pollIntervalMinutes": poll,
        "fullScanIntervalHours": full_scan,
        "pageSize": page_size,
        "pageDelayMilliseconds": page_delay,
        "coreFamilyCount": len(groups["coreFamily"]),
        "homeCountryCount": len(countries),
        "homeCityExceptionCount": sum(
            len(item["cities"]) for item in city_exceptions
        ),
        "niceLevel": nice_level,
        "ioniceIdle": ionice_idle,
        "planningWorkers": planning_workers,
        "sharedUserCount": len(share_with_user_ids),
        "sharedUserRole": shared_user_role,
        "immichAccountCount": 1 + len(additional_accounts),
    }
    return PreparedAddonConfig(
        service_config=service_config,
        event_config=event_config,
        family_groups=groups,
        api_key=api_key,
        additional_accounts=additional_accounts,
        nice_level=nice_level,
        ionice_idle=ionice_idle,
        summary=summary,
    )


def _atomic_write(
    path: Path,
    content: bytes,
    *,
    mode: int,
    owner_uid: int | None,
    owner_gid: int | None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        mode,
    )
    try:
        with os.fdopen(descriptor, "wb", closefd=True) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        if owner_uid is not None and owner_gid is not None and hasattr(os, "chown"):
            os.chown(temporary, owner_uid, owner_gid)
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def write_runtime_files(
    prepared: PreparedAddonConfig,
    runtime_directory: Path,
    *,
    owner_uid: int | None = None,
    owner_gid: int | None = None,
) -> dict[str, Path]:
    runtime_directory.mkdir(parents=True, exist_ok=True)
    files = {
        "service": runtime_directory / "service.json",
        "event": runtime_directory / "event-engine.json",
        "family": runtime_directory / "family-groups.json",
        "secret": runtime_directory / "immich_api_key",
    }
    for index, account in enumerate(prepared.additional_accounts, start=1):
        files[f"secret_{index}"] = account.api_key_path
    payloads = {
        "service": prepared.service_config,
        "event": prepared.event_config,
        "family": prepared.family_groups,
    }
    for name, payload in payloads.items():
        content = (
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        _atomic_write(
            files[name],
            content,
            mode=stat.S_IRUSR,
            owner_uid=owner_uid,
            owner_gid=owner_gid,
        )
    _atomic_write(
        files["secret"],
        (prepared.api_key + "\n").encode("utf-8"),
        mode=stat.S_IRUSR,
        owner_uid=owner_uid,
        owner_gid=owner_gid,
    )
    for index, account in enumerate(prepared.additional_accounts, start=1):
        _atomic_write(
            files[f"secret_{index}"],
            (account.api_key + "\n").encode("utf-8"),
            mode=stat.S_IRUSR,
            owner_uid=owner_uid,
            owner_gid=owner_gid,
        )
    return files


def load_event_defaults(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise AddonConfigurationError(
            f"Bundled event defaults are missing: {path}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise AddonConfigurationError("Bundled event defaults contain invalid JSON") from exc
    if not isinstance(value, dict):
        raise AddonConfigurationError("Bundled event defaults must be an object")
    return value


__all__ = [
    "AddonConfigurationError",
    "PreparedAddonConfig",
    "load_event_defaults",
    "load_options",
    "prepare_config",
    "write_runtime_files",
]
