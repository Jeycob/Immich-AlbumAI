"""Isolated PowerShell planning pipeline with atomic publication."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import signal
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from .identity import plans_from_json, resolve_plan_identities
from .state import SNAPSHOT_SCHEMA_VERSION


LOGGER = logging.getLogger(__name__)
STAGING_MARKER_NAME = ".albumai-staging.json"
STAGING_SCHEMA_VERSION = "immich-albumai-planning-staging/v1"


class PipelineExecutionError(RuntimeError):
    """A planning stage failed before its output could be published."""

    def __init__(
        self,
        phase: str,
        command: Sequence[str],
        return_code: int,
        stdout: str,
        stderr: str,
    ) -> None:
        detail = (stderr or stdout).strip()
        if len(detail) > 2_000:
            detail = detail[-2_000:]
        super().__init__(
            f"{phase} failed with exit code {return_code}"
            + (f": {detail}" if detail else "")
        )
        self.phase = phase
        self.command = tuple(command)
        self.return_code = return_code
        self.stdout = stdout
        self.stderr = stderr


class PipelineCancelledError(RuntimeError):
    """Raised after an in-flight planner has stopped for service shutdown."""

    def __init__(self, phase: str) -> None:
        super().__init__(f"{phase} cancelled during service shutdown")
        self.phase = phase


@dataclass(frozen=True)
class PipelineResult:
    run_id: str
    run_directory: Path
    current_plan_path: Path
    snapshot_path: Path
    snapshot_sha256: str
    plans: tuple[dict[str, Any], ...]
    finder_stdout: str
    planner_stdout: str
    pruned_run_ids: tuple[str, ...]


def _atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise


def _write_stage_file(path: Path, content: bytes) -> None:
    with path.open("wb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())


def _read_snapshot(path: Path) -> tuple[bytes, dict[str, Any]]:
    try:
        content = path.read_bytes()
    except FileNotFoundError as exc:
        raise ValueError(f"Asset snapshot does not exist: {path}") from exc
    try:
        parsed = json.loads(content.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Asset snapshot is not valid UTF-8 JSON: {path}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Pipeline requires a versioned asset snapshot object")
    if parsed.get("schemaVersion") != SNAPSHOT_SCHEMA_VERSION:
        raise ValueError(
            f"Asset snapshot schemaVersion must be {SNAPSHOT_SCHEMA_VERSION!r}"
        )
    assets = parsed.get("assets")
    if not isinstance(assets, list):
        raise ValueError("Asset snapshot must contain an assets array")
    if parsed.get("assetCount") != len(assets):
        raise ValueError("Asset snapshot assetCount does not match its assets array")
    seen: set[str] = set()
    for asset in assets:
        if not isinstance(asset, dict):
            raise ValueError("Every snapshot asset must be an object")
        raw_asset_id = asset.get("id")
        if (
            not isinstance(raw_asset_id, str)
            or not raw_asset_id
            or raw_asset_id != raw_asset_id.strip()
        ):
            raise ValueError(
                "Every snapshot asset must contain an exact non-empty string id"
            )
        asset_id = raw_asset_id
        normalized_id = asset_id.casefold()
        if normalized_id in seen:
            raise ValueError(f"Asset snapshot contains duplicate id {asset_id!r}")
        seen.add(normalized_id)
    return content, parsed


def _load_plans(
    path: Path, snapshot_asset_ids: frozenset[str]
) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError as exc:
        raise ValueError(f"Planner did not create required output: {path}") from exc
    if not text:
        raise ValueError(f"Planner created an empty output file: {path}")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Planner produced invalid JSON in {path}: {exc}") from exc
    raw_plans = parsed if isinstance(parsed, list) else [parsed]
    if not all(isinstance(plan, dict) for plan in raw_plans):
        raise ValueError("album-plan.json must contain one plan object or an array of them")
    plans = [dict(plan) for plan in raw_plans]
    seen: set[str] = set()
    for plan in plans:
        plan_id = str(plan.get("planId") or "").strip()
        if not plan_id:
            raise ValueError("Every album plan must contain a non-empty planId")
        if plan_id in seen:
            raise ValueError(f"Planner produced duplicate planId {plan_id!r}")
        seen.add(plan_id)
    parsed_records = plans_from_json(plans)
    # Resolve against an empty history as an additional structural check. It
    # rejects duplicate monthly IDs and identical deterministic new-trip IDs
    # before the staging directory can be published.
    resolve_plan_identities(parsed_records, [])
    planned_asset_ids = {
        asset_id
        for record in parsed_records
        for asset_id in record.membership
    }
    unknown_asset_ids = sorted(planned_asset_ids - snapshot_asset_ids)
    if unknown_asset_ids:
        rendered = ", ".join(repr(value) for value in unknown_asset_ids[:10])
        suffix = " ..." if len(unknown_asset_ids) > 10 else ""
        raise ValueError(
            "Planner referenced asset IDs outside the exact input snapshot: "
            f"{rendered}{suffix}"
        )
    return plans


def _canonical_plan_bytes(plans: list[dict[str, Any]]) -> bytes:
    return (
        json.dumps(plans, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")


def _managed_run_timestamp(directory: Path) -> datetime | None:
    if directory.is_symlink() or not directory.is_dir():
        return None
    required = (
        directory / "run-manifest.json",
        directory / "album-plan.json",
        directory / "asset-snapshot.json",
    )
    if not all(path.is_file() for path in required):
        return None
    try:
        manifest = json.loads(required[0].read_text(encoding="utf-8-sig"))
        if not isinstance(manifest, dict):
            return None
        if manifest.get("schemaVersion") != "immich-albumai-planning-run/v1":
            return None
        if str(manifest.get("runId") or "") != directory.name:
            return None
        created_at = str(manifest.get("createdAt") or "").replace("Z", "+00:00")
        timestamp = datetime.fromisoformat(created_at)
        if timestamp.tzinfo is None:
            return None
        return timestamp.astimezone(timezone.utc)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None


class PlanningPipeline:
    """Run both read-only PowerShell planners against one immutable snapshot."""

    def __init__(
        self,
        *,
        find_script_path: str | Path,
        plan_script_path: str | Path,
        event_config_path: str | Path,
        family_groups_path: str | Path,
        publication_directory: str | Path,
        powershell_executable: str = "pwsh",
        include_current_month: bool = False,
        planning_workers: int = 1,
        current_plan_path: str | Path | None = None,
        run_retention_count: int = 30,
        timeout_seconds: int | None = None,
        cancel_event: threading.Event | None = None,
        termination_grace_seconds: float = 5.0,
        process_factory: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
        phase_event_callback: Callable[[str, dict[str, Any]], None] | None = None,
        progress_interval_seconds: float = 30.0,
    ) -> None:
        self.find_script_path = Path(find_script_path).expanduser().resolve()
        self.plan_script_path = Path(plan_script_path).expanduser().resolve()
        self.event_config_path = Path(event_config_path).expanduser().resolve()
        self.family_groups_path = Path(family_groups_path).expanduser().resolve()
        self.publication_directory = Path(publication_directory).expanduser().resolve()
        self.runs_directory = self.publication_directory
        self.current_plan_path = (
            Path(current_plan_path).expanduser().resolve()
            if current_plan_path is not None
            else self.publication_directory.parent / "current" / "album-plan.json"
        )
        self.powershell_executable = str(powershell_executable)
        self.include_current_month = bool(include_current_month)
        if isinstance(planning_workers, bool) or not isinstance(planning_workers, int):
            raise ValueError("planning_workers must be an integer")
        if not 1 <= planning_workers <= 3:
            raise ValueError("planning_workers must be from 1 to 3")
        self.planning_workers = planning_workers
        if isinstance(run_retention_count, bool) or not isinstance(
            run_retention_count, int
        ):
            raise ValueError("run_retention_count must be an integer")
        if run_retention_count < 1:
            raise ValueError("run_retention_count must be at least 1")
        self.run_retention_count = run_retention_count
        self.timeout_seconds = timeout_seconds
        self.cancel_event = cancel_event
        if termination_grace_seconds <= 0:
            raise ValueError("termination_grace_seconds must be positive")
        self.termination_grace_seconds = float(termination_grace_seconds)
        self.process_factory = process_factory
        self.phase_event_callback = phase_event_callback
        if progress_interval_seconds <= 0:
            raise ValueError("progress_interval_seconds must be positive")
        self.progress_interval_seconds = float(progress_interval_seconds)
        self._lock = threading.Lock()

        for path, label in (
            (self.find_script_path, "trip detector script"),
            (self.plan_script_path, "album planner script"),
            (self.event_config_path, "event configuration"),
            (self.family_groups_path, "family groups configuration"),
        ):
            if not path.is_file():
                raise ValueError(f"Missing {label}: {path}")
        self.runs_directory.mkdir(parents=True, exist_ok=True)
        self._cleanup_stale_staging()

    def _cleanup_stale_staging(self) -> None:
        for directory in self.runs_directory.iterdir():
            if (
                not directory.name.startswith(".staging-")
                or directory.is_symlink()
                or not directory.is_dir()
            ):
                continue
            marker_path = directory / STAGING_MARKER_NAME
            try:
                marker = json.loads(marker_path.read_text(encoding="utf-8"))
                if not isinstance(marker, dict):
                    continue
                run_id = str(marker.get("runId") or "")
                owned = (
                    marker.get("schemaVersion") == STAGING_SCHEMA_VERSION
                    and bool(run_id)
                    and directory.name.startswith(f".staging-{run_id}-")
                )
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                owned = False
            if not owned:
                continue
            try:
                shutil.rmtree(directory)
            except OSError as exc:
                LOGGER.warning(
                    "Could not remove stale planning staging directory %s: %s",
                    directory,
                    exc,
                )

    def _command(
        self,
        script: Path,
        workspace: Path,
        snapshot_path: Path,
        config_path: Path,
        groups_path: Path,
        *,
        planner: bool,
    ) -> list[str]:
        command = [
            self.powershell_executable,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-Workspace",
            str(workspace),
            "-AssetSnapshotPath",
            str(snapshot_path),
            "-ConfigPath",
            str(config_path),
            "-FamilyGroupsPath",
            str(groups_path),
        ]
        if planner and self.include_current_month:
            command.append("-IncludeCurrentMonth")
        if not planner:
            command.extend(["-PlanningWorkers", str(self.planning_workers)])
        return command

    def _emit_phase_event(self, event: str, **fields: Any) -> None:
        if self.phase_event_callback is None:
            return
        try:
            self.phase_event_callback(event, fields)
        except Exception:
            # Observability must never change planning behavior.
            LOGGER.exception("Planning phase event callback failed")

    def _run_phase(
        self, phase: str, command: list[str], workspace: Path
    ) -> subprocess.CompletedProcess[str]:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise PipelineCancelledError(phase)
        started = time.monotonic()
        self._emit_phase_event(
            "planning-phase-started",
            phase=phase,
            elapsedSeconds=0.0,
        )
        process_options: dict[str, Any] = {
            "cwd": str(workspace),
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
        }
        if os.name == "posix":
            process_options["start_new_session"] = True
        try:
            process = self.process_factory(command, **process_options)
        except BaseException:
            self._emit_phase_event(
                "planning-phase-complete",
                phase=phase,
                elapsedSeconds=round(time.monotonic() - started, 3),
                returnCode=None,
                outcome="start-failed",
            )
            raise
        process_group = os.name == "posix" and isinstance(
            process, subprocess.Popen
        )
        next_progress = started + self.progress_interval_seconds
        completion_emitted = False

        def complete(return_code: int | None, outcome: str) -> None:
            nonlocal completion_emitted
            if completion_emitted:
                return
            completion_emitted = True
            self._emit_phase_event(
                "planning-phase-complete",
                phase=phase,
                elapsedSeconds=round(time.monotonic() - started, 3),
                returnCode=return_code,
                outcome=outcome,
            )

        try:
            while True:
                if self.cancel_event is not None and self.cancel_event.is_set():
                    stdout, stderr = self._stop_process(
                        process, process_group=process_group
                    )
                    self._write_phase_logs(phase, workspace, stdout, stderr)
                    complete(process.poll(), "cancelled")
                    raise PipelineCancelledError(phase)

                wait_seconds = 0.25
                if self.timeout_seconds is not None:
                    remaining = self.timeout_seconds - (time.monotonic() - started)
                    if remaining <= 0:
                        stdout, stderr = self._stop_process(
                            process, process_group=process_group
                        )
                        self._write_phase_logs(phase, workspace, stdout, stderr)
                        complete(process.poll(), "timeout")
                        raise subprocess.TimeoutExpired(
                            command,
                            self.timeout_seconds,
                            output=stdout,
                            stderr=stderr,
                        )
                    wait_seconds = min(wait_seconds, remaining)
                try:
                    stdout, stderr = process.communicate(timeout=wait_seconds)
                    break
                except subprocess.TimeoutExpired:
                    current = time.monotonic()
                    if current >= next_progress:
                        self._emit_phase_event(
                            "planning-phase-progress",
                            phase=phase,
                            elapsedSeconds=round(current - started, 3),
                        )
                        while next_progress <= current:
                            next_progress += self.progress_interval_seconds
                    continue
            if self.cancel_event is not None and self.cancel_event.is_set():
                self._write_phase_logs(phase, workspace, stdout, stderr)
                complete(process.poll(), "cancelled")
                raise PipelineCancelledError(phase)
        except BaseException:
            if process.poll() is None:
                self._stop_process(process, process_group=process_group)
            complete(process.poll(), "failed")
            raise

        completed = subprocess.CompletedProcess(
            command,
            int(process.returncode),
            stdout,
            stderr,
        )
        stdout = str(completed.stdout or "")
        stderr = str(completed.stderr or "")
        self._write_phase_logs(phase, workspace, stdout, stderr)
        complete(
            int(completed.returncode),
            "succeeded" if completed.returncode == 0 else "failed",
        )
        if completed.returncode != 0:
            raise PipelineExecutionError(
                phase, command, int(completed.returncode), stdout, stderr
            )
        return completed

    @staticmethod
    def _write_phase_logs(
        phase: str,
        workspace: Path,
        stdout: str | bytes | None,
        stderr: str | bytes | None,
    ) -> None:
        def text(value: str | bytes | None) -> str:
            if isinstance(value, bytes):
                return value.decode("utf-8", errors="replace")
            return str(value or "")

        _write_stage_file(
            workspace / f"{phase}.stdout.log", text(stdout).encode("utf-8")
        )
        _write_stage_file(
            workspace / f"{phase}.stderr.log", text(stderr).encode("utf-8")
        )

    def _stop_process(
        self,
        process: subprocess.Popen[str],
        *,
        process_group: bool,
    ) -> tuple[str | bytes | None, str | bytes | None]:
        self._signal_process(process, process_group=process_group, force=False)
        try:
            return process.communicate(timeout=self.termination_grace_seconds)
        except subprocess.TimeoutExpired:
            self._signal_process(process, process_group=process_group, force=True)
            try:
                return process.communicate(timeout=self.termination_grace_seconds)
            except subprocess.TimeoutExpired as exc:
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        stream.close()
                return exc.output, exc.stderr

    @staticmethod
    def _signal_process(
        process: subprocess.Popen[str],
        *,
        process_group: bool,
        force: bool,
    ) -> None:
        if process_group:
            try:
                os.killpg(
                    process.pid,
                    signal.SIGKILL if force else signal.SIGTERM,
                )
                return
            except ProcessLookupError:
                return
            except OSError:
                # Fall back to the direct child if the session could not be
                # signalled. This still bounds shutdown of the planner itself.
                pass
        if process.poll() is not None:
            return
        try:
            if force:
                process.kill()
            else:
                process.terminate()
        except ProcessLookupError:
            return

    def run(
        self,
        asset_snapshot_path: str | Path,
        *,
        run_id: str | None = None,
    ) -> PipelineResult:
        source_snapshot = Path(asset_snapshot_path).expanduser().resolve()
        snapshot_bytes, snapshot = _read_snapshot(source_snapshot)
        snapshot_asset_ids = frozenset(
            str(asset["id"]).strip() for asset in snapshot["assets"]
        )
        snapshot_hash = hashlib.sha256(snapshot_bytes).hexdigest()
        selected_run_id = run_id or (
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ-")
            + uuid.uuid4().hex[:8]
        )
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", selected_run_id):
            raise ValueError("run_id must be 1-128 safe filename characters")

        with self._lock:
            self.runs_directory.mkdir(parents=True, exist_ok=True)
            final_directory = self.runs_directory / selected_run_id
            if final_directory.exists():
                raise FileExistsError(f"Planning run already exists: {final_directory}")
            staging_directory = Path(
                tempfile.mkdtemp(
                    prefix=f".staging-{selected_run_id}-", dir=str(self.runs_directory)
                )
            )
            published = False
            try:
                _write_stage_file(
                    staging_directory / STAGING_MARKER_NAME,
                    (
                        json.dumps(
                            {
                                "schemaVersion": STAGING_SCHEMA_VERSION,
                                "runId": selected_run_id,
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                        + "\n"
                    ).encode("utf-8"),
                )
                staged_snapshot = staging_directory / "asset-snapshot.json"
                staged_config = staging_directory / "event-engine.json"
                staged_groups = staging_directory / "family-groups.json"
                _write_stage_file(staged_snapshot, snapshot_bytes)
                _write_stage_file(staged_config, self.event_config_path.read_bytes())
                _write_stage_file(staged_groups, self.family_groups_path.read_bytes())

                finder = self._run_phase(
                    "find-immich-trips",
                    self._command(
                        self.find_script_path,
                        staging_directory,
                        staged_snapshot,
                        staged_config,
                        staged_groups,
                        planner=False,
                    ),
                    staging_directory,
                )

                trip_report = staging_directory / "trip-report.json"
                suppressed_months = staging_directory / "suppressed-months.txt"
                if not trip_report.is_file():
                    raise ValueError(
                        f"Trip detector did not create required output: {trip_report}"
                    )
                if not suppressed_months.is_file():
                    raise ValueError(
                        "Trip detector did not create required suppressed-months output"
                    )
                try:
                    json.loads(trip_report.read_text(encoding="utf-8-sig"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError(
                        f"Trip detector produced invalid JSON: {trip_report}"
                    ) from exc

                planner = self._run_phase(
                    "new-immich-album-plan",
                    self._command(
                        self.plan_script_path,
                        staging_directory,
                        staged_snapshot,
                        staged_config,
                        staged_groups,
                        planner=True,
                    ),
                    staging_directory,
                )

                plan_path = staging_directory / "album-plan.json"
                plans = _load_plans(plan_path, snapshot_asset_ids)
                canonical_plan = _canonical_plan_bytes(plans)
                _write_stage_file(plan_path, canonical_plan)
                manifest = {
                    "schemaVersion": "immich-albumai-planning-run/v1",
                    "runId": selected_run_id,
                    "createdAt": datetime.now(timezone.utc)
                    .isoformat(timespec="milliseconds")
                    .replace("+00:00", "Z"),
                    "serverFingerprint": snapshot.get("serverFingerprint"),
                    "fullScanGeneration": snapshot.get("fullScanGeneration"),
                    "snapshotSha256": snapshot_hash,
                    "snapshotAssetCount": snapshot.get("assetCount"),
                    "planCount": len(plans),
                }
                _write_stage_file(
                    staging_directory / "run-manifest.json",
                    (
                        json.dumps(
                            manifest,
                            ensure_ascii=False,
                            sort_keys=True,
                            indent=2,
                        )
                        + "\n"
                    ).encode("utf-8"),
                )

                if self.cancel_event is not None and self.cancel_event.is_set():
                    raise PipelineCancelledError("planning-publication")
                os.replace(staging_directory, final_directory)
                published = True
                (final_directory / STAGING_MARKER_NAME).unlink(missing_ok=True)
                _atomic_write_bytes(self.current_plan_path, canonical_plan)
                pruned_run_ids = self._prune_old_runs(final_directory)

                return PipelineResult(
                    run_id=selected_run_id,
                    run_directory=final_directory,
                    current_plan_path=self.current_plan_path,
                    snapshot_path=final_directory / staged_snapshot.name,
                    snapshot_sha256=snapshot_hash,
                    plans=tuple(plans),
                    finder_stdout=str(finder.stdout or ""),
                    planner_stdout=str(planner.stdout or ""),
                    pruned_run_ids=pruned_run_ids,
                )
            finally:
                if not published and staging_directory.exists():
                    shutil.rmtree(staging_directory, ignore_errors=True)

    def _prune_old_runs(self, protected_directory: Path) -> tuple[str, ...]:
        managed: list[tuple[datetime, Path]] = []
        for directory in self.runs_directory.iterdir():
            timestamp = _managed_run_timestamp(directory)
            if timestamp is not None and directory != protected_directory:
                managed.append((timestamp, directory))
        managed.sort(key=lambda item: (item[0], item[1].name), reverse=True)
        keep_count = max(0, self.run_retention_count - 1)
        pruned: list[str] = []
        for _timestamp, directory in managed[keep_count:]:
            try:
                shutil.rmtree(directory)
            except OSError as exc:
                LOGGER.warning("Could not prune planning run %s: %s", directory, exc)
                continue
            pruned.append(directory.name)
        return tuple(pruned)


Pipeline = PlanningPipeline


__all__ = [
    "Pipeline",
    "PipelineCancelledError",
    "PipelineExecutionError",
    "PipelineResult",
    "PlanningPipeline",
    "STAGING_MARKER_NAME",
    "STAGING_SCHEMA_VERSION",
]
