# Immich AlbumAI app documentation

## What this app does

This app runs the Immich AlbumAI controller continuously on Home Assistant OS. The controller reads Immich metadata, maintains a local incremental snapshot, detects trips and family-month candidates, and reconciles album membership according to the selected safety mode.

The app is experimental. Start with `dry-run`, inspect at least one completed planning cycle, and enable writes only after the plans and diagnostics match your library.

Immich AlbumAI never deletes albums, original assets, or files. `managed-sync` can remove an asset only from a controller-managed album, only when that asset was previously recorded as controller-added, and only within the configured removal limits. User-added album members are preserved.

## Before installation

You need:

- Home Assistant OS on an `amd64` machine;
- an Immich v3 server reachable from the Home Assistant app network;
- an Immich API key for the primary user who will own every managed album;
- a separate API key for each additional user's private library you want to merge.

Use least-privileged API keys suitable for the mode. The primary key needs:

- `disabled` and `dry-run`: user/server, metadata search, people, and album read access;
- `add-only`: the read permissions plus album creation and asset addition;
- `managed-sync`: the preceding permissions plus removal of assets from albums.

Every additional-account key needs the same metadata, search, people, and album read access for its own library. In a write-enabled mode it also needs permission to add its own assets to a shared album. The primary key needs `albumUser.create` so it can attach each contributor as an editor. AlbumAI does not revoke sharing or change existing roles, so `albumUser.delete` and `albumUser.update` are not required.

If an additional account is already shared into an existing managed album as a viewer, change that role to **Editor** in Immich before starting reconciliation. AlbumAI blocks the merge rather than silently changing an existing role.

While controller-managed albums with the old `AI draft - ` prefix remain, write-enabled modes also require `album.update` for their one-time rename. AlbumAI preserves every other manually customized name.

Album deletion and original-asset mutation permissions are not required. The Immich URL must include `/api`, for example `http://192.168.1.20:2283/api`. Do not use `localhost` unless Immich actually runs inside this same app container.

## Installation

1. In Home Assistant, open **Settings > Apps > App store**.
2. Open the app-store menu, choose **Repositories**, and add `https://github.com/Jeycob/Immich-AlbumAI`.
3. Install **Immich AlbumAI**.
4. Open its **Configuration** tab, replace the example Immich URL, enter the primary account's API key, optionally add each contributor under `additional_accounts`, and set the family and home values for your household.
5. Keep `albums.mode` set to `dry-run`, save, and start the app.
6. Watch the **Log** tab until the first scan and debounced planning cycle finish. Open the app UI to inspect `/status` through Home Assistant ingress.

The first scan reads the complete Immich library and is the longest operation. Subsequent polls are incremental; the full scan still runs periodically to detect metadata, GPS, date, and recognized-person corrections that may not advance Immich's asset update cursor.

## Configuration reference

### `immich`

- `api_url`: reachable Immich API base URL, including `/api`.
- `api_key`: secret API key for the primary account. This account owns every managed album.
- `page_size`: assets requested per page. The low-impact default is `500`.
- `page_delay_milliseconds`: delay between page requests. Increase it if scanning competes with other services.
- `request_timeout_seconds`: timeout for one Immich API request.

### `additional_accounts`

Optional top-level list of named contributors. Each entry contains `name` and that Immich user's own `api_key`; its private library is merged into the household plan and its assets are added with its own credentials.

### `scheduler`

- `poll_interval_minutes`: interval between incremental checks.
- `incremental_overlap_minutes`: overlap applied to the incremental cursor so boundary updates are not missed.
- `debounce_minutes`: quiet period after a detected change before plans are rebuilt.
- `maximum_debounce_minutes`: maximum time planning can be postponed while uploads continue.
- `full_scan_interval_hours`: interval between complete metadata scans.
- `reconciliation_interval_hours`: interval for checking managed-album drift against the persisted plan without rerunning the planners.
- `retry_interval_minutes`: base retry delay after a failed reconciliation. Later failures use bounded exponential backoff.

The defaults poll every 30 minutes, delay each API page by 500 ms, debounce uploads for 45 minutes, and run full scan and reconciliation work once per day.

`maximum_debounce_minutes` must be greater than or equal to `debounce_minutes`.

### `albums`

- `mode`: safety mode described below. Default: `dry-run`.
- `marker_prefix`: ownership marker stored in controller-managed album descriptions. Treat it as immutable after enabling writes.
- `add_batch_size`: maximum asset IDs in one add request.
- `remove_batch_size`: maximum asset IDs in one removal request.
- `maximum_removals_per_run`: absolute safety ceiling for one reconciliation cycle. Use `add-only` or `dry-run` when album-member removals must be disabled.
- `maximum_removal_fraction`: per-source fractional removal ceiling from `0` to `1`.
- `share_with_user_ids`: Immich user UUIDs that should receive every managed album without having their private libraries scanned. Empty by default.
- `shared_user_role`: role assigned when AlbumAI first adds a recipient-only share. Default: `viewer`; `editor` lets a recipient add photos manually. Accounts in `additional_accounts` are always contributors and therefore always use `editor`.

Modes:

- `disabled`: scan and status service remain available, but planning reconciliation is disabled.
- `dry-run`: calculate and log intended album operations without modifying Immich.
- `add-only`: create controller-managed albums and add missing assets, but never remove album membership.
- `managed-sync`: add missing planned assets and remove only safely tracked, controller-added memberships that no longer belong in the current plan.

The controller never adopts an unmarked existing album solely because its name matches a plan.

## Merged household albums

AlbumAI creates one household plan across all configured accounts. The account in `immich.api_key` remains the only album owner. Every entry in `additional_accounts` is automatically shared into each managed album as an editor, then uses its own API key to add assets from its own private library:

```yaml
immich:
  api_url: http://192.168.1.20:2283/api
  api_key: <primary account API key>
additional_accounts:
  - name: Laura
    api_key: <Laura's API key>
  - name: Jakub
    api_key: <Jakub's API key>
```

All accounts must belong to this same Immich server, names and keys must be unique, and every API key must identify a different active user. Account names are labels for logs and diagnostics; they do not have to equal Immich display names.

The merge does not copy or move originals. AlbumAI scans each private library in its own account scope, combines the metadata snapshot for planning, creates one album under the primary account, and asks each account to add its own planned assets. Contributors see the same shared album instead of separate user-owned copies.

Only byte-identical items with the same non-empty Immich checksum are deduplicated. Configuration order decides which exact copy is retained, with the primary account first. Edited, recompressed, or only visually similar photos remain separate and are all eligible for the album. Quality scoring never narrows album membership.

For existing managed albums, a contributor must already have editor access or no access. AlbumAI can add a missing contributor as an editor, but deliberately preserves an existing viewer role. If the log reports an insufficient contributor role, open the album in Immich and change that user from **Viewer** to **Editor**, then let reconciliation retry.

Home Assistant masks every password field. AlbumAI writes the primary and additional API keys to separate protected runtime files; generated service configuration summaries and application logs contain safe account counts, never the key values.

### Recipient-only sharing

Use `albums.share_with_user_ids` when someone should see every managed album but their private library should not contribute to planning. This creates no separate owned copy and does not scan that recipient's assets. Do not put the primary API-key owner's UUID in the recipient list.

```yaml
albums:
  share_with_user_ids:
    - 11111111-1111-4111-8111-111111111111
    - 22222222-2222-4222-8222-222222222222
  shared_user_role: viewer
```

The default `viewer` role is appropriate when recipients should only view the album. Choose `editor` when they should also add their own photos manually. Photos added by an editor are user-added membership and are preserved by AlbumAI. To merge that user's private library automatically, configure a separate key under `additional_accounts` instead.

Recipient management is intentionally add-only:

- AlbumAI adds a configured recipient if the managed album is not already shared with that user.
- It preserves an existing recipient's role instead of replacing it with `shared_user_role`.
- Removing a UUID from the configuration does not revoke that user's existing access.
- AlbumAI never calls the Immich user-removal or role-update endpoints. Revoke access or change a role in Immich itself.

To list active users and copy their UUIDs, run this from a trusted Windows PowerShell session. The primary key needs `user.read`, which is also used to identify the album owner:

```powershell
$immichApiUrl = 'http://192.168.1.20:2283/api'
$secureKey = Read-Host 'Immich API key' -AsSecureString
$apiKey = [Net.NetworkCredential]::new('', $secureKey).Password
$headers = @{ 'x-api-key' = $apiKey }
$owner = Invoke-RestMethod -Method Get -Uri "$immichApiUrl/users/me" `
  -Headers $headers

Invoke-RestMethod -Method Get -Uri "$immichApiUrl/users" `
  -Headers $headers |
  Where-Object { $_.status -eq 'active' -and $_.id -ne $owner.id } |
  Select-Object id, name, email, status |
  Format-Table -AutoSize

Remove-Variable apiKey, secureKey, headers, owner
```

Do not paste the API key directly into the command, save the output to a public file, or publish user UUIDs together with names and email addresses. When recipient-only sharing or additional contributors are enabled in `add-only` or `managed-sync`, grant the primary key `albumUser.create`; neither `albumUser.delete` nor `albumUser.update` is needed.

### `planning`

- `include_current_month`: include the incomplete current month in monthly-family planning. Disabled by default.
- `run_retention_count`: number of successfully published immutable planning-run directories retained in app data.

### `home`

- `countries`: country names treated as home. Values must match Immich reverse-geocoding metadata.
- `radius_km`: radius used when inferring the primary home cluster from library GPS points.
- `city_exceptions`: additional home locations in `Country|City` form, one entry per location. Example: `Poland|Example City`. Keep personal locations in Home Assistant configuration, not in public issue reports.

At least one home country is required.

### `family`

- `core`: Immich person names used to classify family travel and select monthly-family candidates.
- `extended`: optional extended-family person names retained for future grouping and diagnostics.
- `friends`: optional friend person names retained for future grouping and diagnostics.

Names must match the names shown in Immich's People view exactly. Empty groups are allowed. Do not add the same person to multiple groups.

Monthly album names use the distinct configured `family.core` people present in their candidates: two or more produce `Family - YYYY-MM`, while exactly one produces `<Person> - YYYY-MM`. During the naming upgrade, AlbumAI renames only controller-managed albums whose current title still exactly matches the old generated `AI draft - ` title. A name customized manually in Immich is preserved.

### `trip_policy`

- `minimum_gps_assets`: minimum coherent GPS evidence for a trip candidate.
- `minimum_span_hours`: minimum foreign-event span.
- `foreign_day_trip_maximum_hours`: maximum duration classified as a day trip.
- `suppress_monthly_for_family_foreign_trip`: suppress a monthly album when a qualifying family trip replaces it.
- `suppress_monthly_day_trips`: allow day trips to suppress monthly albums. Disabled by default.
- `create_album_for_day_trips`: create separate day-trip album plans. Disabled by default so ordinary day trips remain in the monthly album.
- `carry_suppressed_monthly_candidates_forward`: carry non-trip monthly candidates into the next eligible month.
- `minimum_monthly_assets`: minimum candidate count for a monthly-family plan.

Travel classification is evidence-based. The detector uses coherent GPS routes, time boundaries, recognized people, and provenance checks to ignore likely received media and GPS/time outliers; it does not depend on filename exceptions.

### `runtime`

- `planning_workers`: parallel workers used for independent trip summaries, from `1` to `3`. Default: `2`. On a four-core host, `2` is a balanced setting; `3` may help libraries containing many trips but leaves less CPU headroom for Home Assistant. This setting is not a CPU-percentage limit.
- `nice_level`: Unix process niceness from `0` to `19`; larger values yield more CPU time to other Home Assistant workloads. Default: `10`.
- `ionice_idle`: request idle-class disk scheduling when the host supports it. Enabled by default.

These controls complement the scheduler and page delay. A higher nice value does not make a full scan faster; it makes the controller more willing to wait behind more important services.

## Logs and status

The app writes controller activity, counts, scheduling decisions, reconciliation previews, retries, and failures to standard output. The trip detector and album planner emit a progress message about every 30 seconds with their elapsed time. Home Assistant collects these messages in the app's **Log** tab. Secrets are redacted.

Use **Open Web UI** to view the read-only JSON status endpoint. Important fields include health state, scan timestamps, pending planning state, last plan, last reconciliation, and the most recent error. The container image also defines a native Docker health check against `/healthz`, so Home Assistant can report an unhealthy controller.

Normal idle operation is intentionally quiet. A lack of asset-change messages between polls does not mean the app has stopped.

## Persistent data and backups

Home Assistant mounts the app's private `/data` directory automatically. It contains the SQLite controller state, current metadata snapshot, immutable planning runs, ownership mappings, and the operation journal. App backups use cold mode so this state is captured consistently.

API keys are not stored in planning reports or logs. Treat every Home Assistant backup as sensitive because the Supervisor backup includes app options and persistent state. Protect backups with encryption and do not publish logs or diagnostics without reviewing them for person and location metadata.

Uninstalling the app with its data-removal option, or restoring an older app backup, can remove or roll back ownership tracking. Return to `dry-run` after a restore and review the next reconciliation before enabling writes again.

## GPU and remote AI host

The AlbumAI controller in this app is CPU-only and does not need a GPU host. It consumes metadata already stored by Immich, including recognized-person information produced by Immich Machine Learning.

If Immich uses a powerful remote machine-learning host, configure that endpoint in **Immich Administration > Machine Learning Settings**. For example, `http://gpu-host.local:3003` is an Immich Machine Learning backend; it is not an AlbumAI endpoint and therefore does not belong in this app's configuration. The app continues to scan and plan when that machine is off, using metadata already committed to Immich.

The optional visual-quality curator is not part of this first Home Assistant app release. Quality scoring remains advisory and cannot narrow album membership.

## Safe rollout

1. Complete a full scan and one planning cycle in `dry-run`.
2. Review trip boundaries, participant classification, generated names, candidate counts, and planned operations in the logs and status data.
3. Correct Immich dates, GPS, or person assignments where necessary and wait for the next full scan.
4. Use `add-only` if you want a cautious first write-enabled phase.
5. Enable `managed-sync` only after the ownership marker and safety limits are understood.

Changing an asset's date, GPS location, or recognized people can move it between future plans. The daily full scan detects such corrections, and reconciliation then updates only controller-managed membership according to the selected mode.

## Troubleshooting

### The app cannot reach Immich

Confirm that `immich.api_url` includes `/api` and is reachable from the Home Assistant host. Do not use the browser-only ingress URL for Immich. Check firewall rules between Home Assistant and the Immich host.

### The API returns `401` or `403`

Create a new Immich API key for the correct user and grant only the permissions required for the selected mode. Save the configuration and restart the app.

If album membership updates work but recipients are not added, verify that the key has `albumUser.create` and that every `albums.share_with_user_ids` entry is an active Immich user UUID. AlbumAI does not need `albumUser.delete` or `albumUser.update`.

If a contributor's photos are not added, verify that its key belongs to the intended active user, can read that user's private assets, and can add assets to a shared album. Also open an existing managed album in Immich and confirm that the contributor is an editor rather than a viewer. Each additional user requires a separate key; one user's key cannot read another user's private library.

### No family albums are planned

Verify that `family.core` names exactly match named Immich people, face-recognition jobs have finished, and the selected period contains enough candidates for `trip_policy.minimum_monthly_assets`.

### A GPS or date correction is not visible yet

Incremental polling cannot reliably observe every metadata correction. Wait for the next `scheduler.full_scan_interval_hours` cycle or restart the app only if the logs show an actual failure. Repeated restarts do not make planning safer.

### Home Assistant is busy during the first scan

Reduce `runtime.planning_workers`, increase `immich.page_delay_milliseconds`, reduce `immich.page_size`, increase `scheduler.poll_interval_minutes`, or raise `runtime.nice_level`. Keep daily full scans enabled because they are required for correctness.

Support and source: <https://github.com/Jeycob/Immich-AlbumAI>
