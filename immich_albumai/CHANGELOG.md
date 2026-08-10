# Changelog

## 0.4.0

- Add optional `additional_accounts` credentials for combining several users' private libraries into one household plan.
- Keep one primary owner for every managed album and automatically share it with configured contributor accounts as editors.
- Add each user's assets with that user's own API key, so private libraries can contribute to the same shared album without copying originals.
- Deduplicate only byte-identical assets with the same Immich checksum; edited or merely similar photos remain in the album.
- Keep API keys in protected runtime files and out of generated configuration summaries and logs.

## 0.3.0

- Add optional shared-album recipients through `albums.share_with_user_ids`.
- Add a configurable `viewer` or `editor` role for newly shared recipients.
- Keep sharing reconciliation add-only: existing roles and previously shared users are preserved.
- Remove the `AI draft - ` prefix from newly planned album names.
- Name a monthly album `Family` only when at least two distinct configured core-family people are present; use the person's name when exactly one is present.
- Safely rename controller-managed albums that still use the old draft prefix while preserving names customized by the user.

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
