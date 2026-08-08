from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import traceback
from pathlib import Path

from .addon_options import (
    AddonConfigurationError,
    load_event_defaults,
    load_options,
    prepare_config,
    write_runtime_files,
)


DEFAULT_UID = 10001
DEFAULT_GID = 10001


def _log(event: str, **values: object) -> None:
    payload = {"event": event, **values}
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True), flush=True)


def _safe_chown(path: Path, uid: int, gid: int) -> None:
    if os.name == "posix" and os.geteuid() == 0:
        os.chown(path, uid, gid)


def _prepare_directory(path: Path, uid: int, gid: int, mode: int) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, mode)
    _safe_chown(path, uid, gid)


def _drop_privileges(uid: int, gid: int) -> None:
    if os.name != "posix" or os.geteuid() != 0:
        return
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)


def _apply_low_priority(nice_level: int, ionice_idle: bool) -> None:
    if nice_level:
        os.nice(nice_level)
    if ionice_idle:
        executable = shutil.which("ionice")
        if executable is None:
            _log("addon-ionice-unavailable")
            return
        result = subprocess.run(
            [executable, "-c", "3", "-p", str(os.getpid())],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        if result.returncode != 0:
            _log("addon-ionice-failed", exitCode=result.returncode)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Prepare and start the HA App")
    parser.add_argument(
        "--options", type=Path, default=Path("/data/options.json")
    )
    parser.add_argument(
        "--runtime-directory", type=Path, default=Path("/run/albumai")
    )
    parser.add_argument(
        "--data-directory", type=Path, default=Path("/data/albumai")
    )
    parser.add_argument(
        "--event-defaults",
        type=Path,
        default=Path("/app/defaults/event-engine.json"),
    )
    parser.add_argument("--uid", type=int, default=DEFAULT_UID)
    parser.add_argument("--gid", type=int, default=DEFAULT_GID)
    parser.add_argument("--prepare-only", action="store_true")
    return parser


def run(arguments: list[str] | None = None) -> int:
    args = _parser().parse_args(arguments)
    os.umask(0o077)
    try:
        options = load_options(args.options)
        defaults = load_event_defaults(args.event_defaults)
        prepared = prepare_config(
            options,
            event_defaults=defaults,
            runtime_directory=args.runtime_directory,
            data_directory=args.data_directory,
        )

        _prepare_directory(args.runtime_directory, args.uid, args.gid, 0o700)
        _prepare_directory(args.data_directory, args.uid, args.gid, 0o700)
        runtime_home = Path("/tmp/albumai-home")
        if not args.prepare_only:
            _prepare_directory(runtime_home, args.uid, args.gid, 0o700)

        files = write_runtime_files(
            prepared,
            args.runtime_directory,
            owner_uid=(args.uid if os.name == "posix" and os.geteuid() == 0 else None),
            owner_gid=(args.gid if os.name == "posix" and os.geteuid() == 0 else None),
        )
        _log("addon-config-ready", **prepared.summary)
        if args.prepare_only:
            return 0

        os.environ.update(
            {
                "ALBUMAI_CONFIG": str(files["service"]),
                "HOME": str(runtime_home),
                "XDG_CONFIG_HOME": str(runtime_home / ".config"),
                "XDG_CACHE_HOME": str(runtime_home / ".cache"),
                "DOTNET_CLI_HOME": str(runtime_home),
                "POWERSHELL_TELEMETRY_OPTOUT": "1",
                "POWERSHELL_UPDATECHECK": "Off",
                "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
                "DOTNET_NOLOGO": "true",
            }
        )
        _apply_low_priority(prepared.nice_level, prepared.ionice_idle)
        _drop_privileges(args.uid, args.gid)
        os.chdir("/app")
        os.execvp("python3", ["python3", "-m", "albumai_service"])
        raise RuntimeError("Failed to execute AlbumAI controller")
    except AddonConfigurationError as exc:
        _log("addon-configuration-invalid", error=str(exc))
        return 2
    except Exception as exc:
        _log(
            "addon-startup-fatal",
            error=str(exc),
            traceback=traceback.format_exc(),
        )
        return 1


def main() -> None:
    sys.exit(run())


if __name__ == "__main__":
    main()
