# Security and privacy

Immich AlbumAI processes highly sensitive photo-library metadata and can optionally change managed album membership. Treat its controller data volume and quality workspace as private data, even when they contain no original photos.

## Mode-specific mutation boundary

The controller has four explicit reconciliation modes:

| Mode | Remote album writes |
| --- | --- |
| `disabled` | None. |
| `dry-run` | None; status and logs contain planned counts only. |
| `add-only` | May create marked albums and add missing planned assets. |
| `managed-sync` | May create albums, add planned assets, and remove only membership previously added and tracked by AlbumAI. |

The following guarantees apply in every mode:

- AlbumAI never deletes an album, original asset, or file.
- It never edits asset metadata, uploads or moves media, or trashes/restores assets.
- It does not rename existing albums; user renames are preserved.
- Assets not recorded in AlbumAI's tracked-membership state are treated as user-added and are not removed.
- A persisted mapping that points to a missing album, lacks its exact marker, has a different known owner, has a non-unique marker, or violates a removal limit blocks unsafe mutation rather than guessing. Trip splits and merges use deterministic globally maximum-weight one-to-one identity inheritance; duplicate resolved identities are rejected before any remote mutation.
- Quality scores, duplicate clusters, bursts, preview failures, and recommendation quotas never determine membership or deletion.

Do not build an automatic original-file deletion workflow from AlbumAI quality or duplicate evidence.

## API credentials and permissions

- Create a dedicated Immich API key and grant only the permissions required by the selected mode.
- Planning needs server version/current-user, metadata-search, and owned-album read access.
- `add-only` additionally needs album creation and album-asset addition.
- `managed-sync` additionally needs album-asset removal. It does not need album deletion or asset mutation permissions.
- The Compose deployment reads the key from the Docker secret `immich_api_key`; keep `private/immich-api-key.txt` out of source control and restrict its filesystem ACL.
- The manual PowerShell scripts support an in-memory environment variable or a Windows DPAPI-protected key file. Environment variables can be inherited by child processes.
- Never place a key in a command line, URL, image, log, screenshot, issue, or committed configuration.
- Use HTTPS when the API crosses an untrusted network. Plain HTTP is appropriate only on a trusted private network.
- Revoke and replace the key immediately if it is committed, logged, or otherwise disclosed. Removing a later commit does not erase Git history.

## Managed album identity and removal safety

Managed albums contain a deterministic description marker and have a persistent SQLite mapping from server fingerprint and logical-plan ID to Immich album ID. Names are presentation only. The controller resolves by the persisted ID first and accepts marker recovery only when exactly one owned album matches.

`managed-sync` computes removals as:

```text
(assets tracked as added by AlbumAI AND assets currently in the album)
MINUS desired planner membership
```

Anything else currently in the album is preserved as user-added. Additions and removals use bounded batches, are journaled before the remote operation, and are confirmed against remote state before tracked state advances. All destinations are added and verified before source-removal preflight. Relocation targets are revalidated immediately before removal, so a failed or concurrently changed destination leaves source membership intact.

The absolute removal-count limit is global to one complete reconciliation cycle. If the preflight total exceeds it, no removal occurs, though already verified destination additions may remain. The per-source removal fraction uses the last successfully applied baseline, preventing unpromoted additions from diluting the gate on later retries. It may be bypassed only for a verified relocation; that exception never bypasses the global absolute limit.

No mechanism can make remote changes in `disabled` or `dry-run`. Review at least one complete full-scan and debounced planning cycle in `dry-run` before enabling a write mode.

## Scanner consistency and state integrity

The 30-minute incremental scan uses an overlap window and versioned fingerprints, but Immich EXIF, GPS, and recognized-person changes do not reliably advance asset-level `updatedAt`. The daily full metadata scan is therefore a required consistency layer, not merely an optimization. Full-scan rows are staged and atomically promoted; a failed scan leaves the previous committed generation available. An absent asset remains retained until a second consecutive successful full scan confirms the absence, and any intervening incremental or full observation clears the tombstone.

The shared `/data/current/asset-snapshot.json` is atomically published and consumed by both planning stages. SQLite keys assets by server fingerprint and asset ID so the persistent volume cannot silently mix two Immich servers or users. Scan cursors, the last successfully observed membership digest, and the pending-planning signal are persisted together after a complete scan. The debounce is committed before that signal is acknowledged; a restart may therefore request the same safe replan again, but cannot silently lose it. Retry schedule, attempt count, exact pending reconciliation work, the last applied baseline, periodic reconciliation clock, and the operation journal are also persisted. Restart resumes a due retry from saved plans with exponential backoff capped at six hours; a configuration change clears that pending work. The default 24-hour drift check reuses the persisted plan and does not run the PowerShell planners.

`planning.runRetentionCount` defaults to 30. Retention deletes only the oldest successfully published controller-managed run directories after a new publication. At startup the controller removes only stale `.staging-*` directories carrying a valid AlbumAI staging marker; it leaves current state, SQLite, unmarked or unrecognized directories, and published runs within retention untouched.

Back up the SQLite database and data volume consistently; do not edit them while the controller is running.

Do not run `docker compose down -v` unless destroying controller history, album mappings, and tracked-membership safety state is intentional. Stop the controller before taking a filesystem-level copy of the SQLite volume.

## Private runtime data

Keep runtime data outside the repository. These paths may reveal faces, names, filenames, timestamps, GPS-derived trips, home locations, server identity, stable asset IDs, and album membership:

- `private/service.json`, `private/event-engine.json`, and `private/family-groups.json`;
- `private/immich-api-key.txt`;
- `/data/state.sqlite3` and its SQLite side files;
- `/data/current/asset-snapshot.json`;
- `/data/service-runs/`, including trip reports, plans, diagnostics, and journals;
- `quality-cache/`, which contains real previews;
- `quality-runs/`, including JSON, CSV, JSONL, and HTML reports;
- Docker configuration directories, which may contain registry credentials.

Ignore rules are not a security boundary. Before every push, inspect `git status --short --ignored` and the staged diff. Never force-add private runtime artifacts. Use restrictive permissions, encryption at rest, intentional backup and retention rules, and secure deletion appropriate to the storage device.

## Container boundary

The example controller service runs as a non-root user with a read-only root filesystem, all Linux capabilities dropped, `no-new-privileges`, resource limits, and only a local-host status port. Only `/data` is persistently writable; `/tmp` and `/home/albumai` are bounded ephemeral tmpfs mounts, configuration is mounted read-only, and the API key is a Docker secret.

The quality curator is a separate one-shot container. It receives the API key over standard input, reads metadata and thumbnails, and may contact dependency/model hosts during build or first model initialization. It has no Immich album or asset mutation endpoint. Review image provenance and dependency changes before rebuilding either image.

Do not expose the controller status port, local HTML reports, data volume, or Immich API directly to the public internet.

## Configuration privacy

Replace example home locations and named people only in private configuration. Person groups, home-country exceptions, and even diagnostics without exact coordinates can identify a household and its travel patterns. Do not attach real snapshots, reports, or configured files to public issues.

## Reporting a security issue

Use GitHub's private security-advisory mechanism when available. Do not attach API keys, real previews, private URLs, SQLite databases, service-run artifacts, or unredacted metadata to a public issue.
