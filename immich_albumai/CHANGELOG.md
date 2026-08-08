# Changelog

## 0.2.0

- Add planning phase heartbeat logs with elapsed time so long-running work remains visible.
- Add configurable `planning_workers` concurrency from 1 to 3 for PowerShell 7 planning.
- Speed up trip and monthly-album planning with indexed time-window lookups and deterministic parallel summaries.
- Batch SQLite asset writes to reduce transaction overhead during metadata scans.

## 0.1.0

- Initial experimental Home Assistant app release.
- Add periodic incremental and daily full-library scanning.
- Add debounced trip and monthly-family album planning.
- Add safe `disabled`, `dry-run`, `add-only`, and `managed-sync` modes.
- Add structured Home Assistant logging, ingress status, and a native container health check.
- Add low-impact API pacing, process niceness, and optional idle I/O priority.
- Persist scan, planning, ownership, and reconciliation state in app data.
