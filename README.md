# Immich AlbumAI

Immich AlbumAI discovers trip and monthly-family album candidates, records authoritative album membership, and can reconcile those plans into Immich albums from a lightweight, always-on controller container. A separate local quality container scores previews for optional cover, highlight, and future-memory recommendations.

Every trip album contains the complete authoritative trip candidate set. Quality scores, visual clusters, burst logic, preview failures, quotas, and recommendation eligibility never add or remove album members. They affect advisory recommendations only.

The workflow has four stages:

1. maintain a persistent metadata snapshot with incremental and full scans;
2. detect candidate trips and build trip and monthly-family plans after a debounce period;
3. reconcile complete plan membership according to the configured safety mode;
4. optionally rank previews and group similar images in a separate local container for advisory recommendations.

Album reconciliation defaults to `dry-run`. No mode deletes albums or changes, moves, trashes, or deletes original assets. The optional quality output is an HTML review report plus JSON, JSONL, and CSV evidence; it remains advisory and is never an album-membership source.

## Requirements

- Docker Engine or Docker Desktop for the continuous controller.
- PowerShell 7 (`pwsh`) only for manual host-side analysis or the optional quality-curator helper scripts; Windows PowerShell 5.1 remains supported by the planning scripts and contract tests.
- An Immich server reachable from both the host and the curator container.
- An Immich v3 server and an API key with the least privileges needed for the selected mode. Read-only planning needs server/user, metadata-search, and album-read access. `add-only` additionally needs album creation and album-asset addition; `managed-sync` also needs album-asset removal. Album deletion and asset mutation permissions are not required.
- Optional quality scoring can use an NVIDIA GPU with compatible host drivers and NVIDIA Container Toolkit support, or run more slowly on CPU.

The container images include their runtime dependencies. No host Python environment or GPU is required for the continuous controller.

## Home Assistant OS app

The repository is also a Home Assistant app repository. On an `amd64` Home Assistant OS installation, add this repository URL in **Settings > Apps > App store > Repositories**:

```text
https://github.com/Jeycob/Immich-AlbumAI
```

Install **Immich AlbumAI**, set the reachable Immich URL including `/api`, enter a scoped API key, and configure home locations and Immich person names in the app UI. The app starts in `dry-run`, writes structured activity to the standard Home Assistant **Log** tab, exposes read-only status through protected ingress, and persists its SQLite state and planning runs in the app's private `/data` volume.

The default background policy is intentionally conservative: one controller process, 500 assets per page, a 500 ms delay between pages, 30-minute incremental polling, daily full scans and reconciliation, niceness `10`, and idle-class disk I/O where supported. Home Assistant app configuration cannot impose Docker CPU or memory limits, so these bounded schedules and process priorities provide the low-impact behavior.

The app does not require an AI endpoint. Immich Remote Machine Learning (for example an RTX host on port `3003`) remains configured in Immich itself; AlbumAI consumes the resulting recognized-person metadata. The separate visual-quality scorer is not included in the first Home Assistant app release and quality never changes album membership.

Full installation, configuration, safety-mode, backup, and troubleshooting guidance is in [`immich_albumai/DOCS.md`](immich_albumai/DOCS.md). Do not run the Home Assistant app and another write-enabled AlbumAI controller against the same Immich user at the same time. Keep both in `dry-run` during migration, then stop the old controller before enabling `add-only` or `managed-sync` in the app.

## Install

Clone the repository and open PowerShell in its root:

```powershell
git clone git@github.com:Jeycob/Immich-AlbumAI.git
Set-Location .\Immich-AlbumAI
```

The continuous controller is built by Docker Compose in the deployment section below. Building the separate quality-curator image is optional:

```powershell
pwsh -NoProfile -File .\scripts\Build-QualityCurator.ps1
```

Its default image tag is `immich-albumai-curator:0.2.0`. Override it consistently when building and running:

```powershell
pwsh -NoProfile -File .\scripts\Build-QualityCurator.ps1 `
  -Image 'immich-albumai-curator:local'
```

The first quality-image build and first real scoring run download container layers, Python packages, and model weights. Later runs reuse the Docker volume `immich_albumai_model_cache`.

## Configure

Choose a workspace outside the repository for private configuration and generated artifacts:

```powershell
$workspace = Join-Path $env:USERPROFILE 'Immich-AlbumAI-data'
New-Item -ItemType Directory -Path $workspace -Force | Out-Null
$env:IMMICH_API_URL = 'http://immich.example.test:2283/api'
Copy-Item .\config\event-engine.example.json (Join-Path $workspace 'event-engine.json')
Copy-Item .\config\family-groups.example.json (Join-Path $workspace 'family-groups.json')
```

The URL must include Immich's `/api` suffix.

### API key

For a short-lived shell session, set the key in memory:

```powershell
$env:IMMICH_API_KEY = Read-Host 'Immich API key'
```

On Windows, you can instead create the DPAPI-protected file expected by the scripts. It can be decrypted only by the same Windows user on the same machine:

```powershell
Read-Host 'Immich API key' -AsSecureString |
  ConvertFrom-SecureString |
  Set-Content -LiteralPath (Join-Path $workspace 'immich-api-key.txt')
```

Do not commit an API key, workspace, preview cache, or generated report.

### Event configuration

Create `$workspace\event-engine.json`. The detector supports additional optional tuning fields, but this example shows the required structure and conservative starting values:

```json
{
  "home": {
    "countries": ["Example Country"],
    "cityExceptions": [],
    "radiusKm": 12
  },
  "trips": {
    "minimumGpsAssets": 3,
    "minimumSpanHours": 6,
    "foreignDayTripMaximumHours": 24,
    "returnHomeGpsAssets": 2,
    "returnConfirmationHours": 6
  },
  "albums": {
    "minimumMonthlyAssets": 24,
    "suppressMonthlyForFamilyForeignTrip": true,
    "carrySuppressedMonthlyCandidatesForward": true
  }
}
```

Set `home.countries` and any `home.cityExceptions` for your library. Review the generated boundary and GPS diagnostics before trusting album windows.

Create `$workspace\family-groups.json` with Immich person names that define the core family group:

```json
{
  "coreFamily": ["Example Person A", "Example Person B"]
}
```

Person names are used only for local candidate and coverage logic, but they appear in local diagnostics and score exports.

Quality scoring is configured in [`config/quality-curator.json`](config/quality-curator.json). Its model weights, advisory recommendation limits, burst thresholds, download concurrency, preview size, and timeouts are part of the run evidence. Copy it to a private workspace and pass `-ConfigPath` if you need a custom policy. None of these settings can change album membership.

## Version 2 artifact model

The version 2 contract separates authoritative membership from optional visual recommendations:

- The planner writes bare plans to `album-plan.json`, including explicit `albumMembership`. The recommendation runner normalizes the requested plans into `immich-ai-album-candidates/v2`; a trip uses `all-trip-candidates`, and a monthly-family plan uses `all-planner-candidates`.
- `immich-quality-curator-config/v2` controls scoring and recommendation quotas only.
- `immich-ai-album-recommendations/v2` records advisory cover, highlight, and future-memory candidates. It declares `advisoryOnly: true` and `affectsAlbumMembership: false`.

For a trip plan, `albumMembership.assetIds` is the complete authoritative trip candidate set. Its count and SHA-256 hash are validated independently from recommendation output. See [`docs/curation-contract.md`](docs/curation-contract.md) for the normative membership and recommendation schemas.

## Continuous controller with Docker Compose

The controller is a small CPU-only service. It does not run the neural quality models and is intended to remain online beside Immich. Its named `/data` volume persists SQLite state, the current shared metadata snapshot, and immutable planning runs.

Create private configuration and a plaintext Docker secret file outside source control. Run this block in PowerShell 7 (`pwsh`), because `Read-Host -MaskInput` is not available in Windows PowerShell 5.1:

```powershell
New-Item -ItemType Directory -Path .\private -Force | Out-Null
Copy-Item .\config\service.example.json .\private\service.json
Copy-Item .\config\event-engine.example.json .\private\event-engine.json
Copy-Item .\config\family-groups.example.json .\private\family-groups.json

$apiKey = Read-Host 'Immich API key' -MaskInput
Set-Content -LiteralPath .\private\immich-api-key.txt `
  -Value $apiKey -NoNewline
Remove-Variable apiKey
```

Edit the three JSON files. In `service.json`, set an Immich URL that the container can reach, including the `/api` suffix. Leave `albums.mode` set to `dry-run` for the first deployment. Then start the controller:

```powershell
docker compose -f .\compose.example.yaml up -d --build
docker compose -f .\compose.example.yaml logs -f albumai-controller
```

The health and status endpoint is available only on the local host at [http://127.0.0.1:8090/status](http://127.0.0.1:8090/status). Persistent controller data includes:

- `/data/state.sqlite3`: scan cursors, versioned asset fingerprints, logical-plan identities, managed-album mappings, tracked membership, and the reconciliation journal;
- `/data/current/asset-snapshot.json`: the atomically published metadata snapshot shared with both PowerShell planners;
- `/data/service-runs/<run-id>/`: immutable trip reports, diagnostics, and `album-plan.json` from each completed planning cycle.

Back up the named volume and do not use `docker compose down -v` unless you intentionally want to delete mappings, tracked-membership safety state, scan history, and planning runs.

The example allows 30 seconds for an orderly container stop and rotates local Docker logs at three 10 MiB files, preventing unbounded log growth.

The default schedule polls Immich every 30 minutes with a 10-minute overlap and runs a full metadata scan every 24 hours. Changes are debounced for 45 minutes, up to a maximum of 180 minutes, before rebuilding plans. Independently, `scheduler.reconciliationIntervalHours` defaults to `24`: this low-frequency pass reuses the persisted plan to correct managed-album drift without running either PowerShell planner. The full scan is required because edits to EXIF, GPS, and recognized-person associations do not reliably advance the asset-level `updatedAt` field used by incremental search. Hard removal from controller state requires absence from two consecutive successful full scans; any intervening observation resets that tombstone.

`planning.runRetentionCount` defaults to `30`. After successfully publishing a new service run, the controller prunes only the oldest successfully published, controller-managed run directories above that limit. At startup it removes only stale `.staging-*` directories carrying a valid AlbumAI staging marker; `current`, SQLite state, unmarked or unrecognized directories, and published runs within retention remain untouched.

### Review dry-run, then enable synchronization

Let the first full scan and one debounced planning cycle finish. In `dry-run`, status and logs show planned album creation, addition, and removal counts, but the controller performs no remote writes. Review the current snapshot, the newest immutable service run, trip boundaries, plan membership, names, and planned reconciliation counts.

The controller deliberately does not adopt an existing unmarked album merely because its name matches a plan. This prevents it from taking ownership of a personal album, but an older manually created album can coexist with a newly managed one. Review or rename such albums before enabling writes. Treat `albums.markerPrefix` as immutable after the first managed album is created: changing it makes the exact ownership check reject the existing mapping instead of silently taking it over.

To copy the persisted review artifacts out of the named volume without modifying it, use the gitignored `controller-review` directory. Treat the exported files as private and move them to encrypted storage if they must be retained:

```powershell
New-Item -ItemType Directory -Path .\controller-review -Force | Out-Null
docker compose -f .\compose.example.yaml cp `
  albumai-controller:/data/current .\controller-review\current
docker compose -f .\compose.example.yaml cp `
  albumai-controller:/data/service-runs .\controller-review\service-runs
```

When the plans are trustworthy, change `albums.mode` in `private/service.json` to `managed-sync` and restart the service:

```powershell
docker compose -f .\compose.example.yaml restart albumai-controller
docker compose -f .\compose.example.yaml logs -f albumai-controller
```

`managed-sync` may create managed albums, add missing planned assets, and remove only assets that this controller previously recorded as added to that logical album. User-added assets and user-renamed albums are preserved. Reconciliation is destination-first: all current destinations are populated and read back before the controller preflights any source removal. A failed destination therefore leaves a safe duplicate, not an asset missing from both albums. The absolute `maximumRemovalsPerRun` limit is global to the complete cycle. If that total is exceeded, no removals occur, although safe destination additions from the first phase may remain. The fractional limit is evaluated per source against the last successfully applied baseline and can be bypassed only for a relocation that is read back from another current destination, then revalidated immediately before removal. For an intermediate rollout, use `add-only`, which creates albums and adds missing assets but never removes membership.

Retry time, attempt count, pending reconciliation work, last periodic-reconciliation time, last successfully applied cleanup baseline, and the operation journal are persisted in `/data/state.sqlite3`. A restart resumes a due reconciliation retry from the saved plan without regenerating it. Backoff begins at `scheduler.retryIntervalMinutes`, doubles after each failed attempt, and caps at six hours. A configuration change clears pending retry work so an old plan is never applied under new policy. Dry-run and disabled cycles never advance the remote baseline; add-only retains absent plans so later managed-sync cleanup is not orphaned. Managed-sync also retains a retired baseline entry while its old album still has tracked members, allowing a later GPS/date/person correction to relocate those remaining members safely.

## Manual analysis and quality review

The commands below remain read-only with respect to Immich. They write only to the selected local workspace and Docker cache; they do not use the controller's reconciliation mode.

### 1. Detect trips

```powershell
pwsh -NoProfile -File .\scripts\Find-ImmichTrips.ps1 `
  -Workspace $workspace
```

This produces `trip-report.json`, `trip-report.csv`, `suppressed-months.txt`, and diagnostic CSV files in the workspace.

### 2. Build candidate album plans

```powershell
pwsh -NoProfile -File .\scripts\New-ImmichAlbumPlan.ps1 `
  -Workspace $workspace
```

The command writes `album-plan.json` and `album-plan.csv`. The current month is excluded by default because it is incomplete; add `-IncludeCurrentMonth` only when that is intentional.

Inspect these files before starting quality scoring. Album names and membership plans still require human approval, but quality scoring cannot narrow a trip membership plan.

### 3. Generate advisory recommendations

Build the image first, then run one or more explicit plan IDs:

```powershell
pwsh -NoProfile -File .\scripts\Invoke-QualityCuration.ps1 `
  -Workspace $workspace `
  -PlanId 'trip:trip-001-20300115' `
  -Device cuda
```

To analyze every plan:

```powershell
pwsh -NoProfile -File .\scripts\Invoke-QualityCuration.ps1 `
  -Workspace $workspace `
  -AllPlans `
  -Device cpu
```

Use `-Image 'immich-albumai-curator:local'` if you built a custom tag. Use `-RunId` for a stable, unique local run name. An existing run ID is never overwritten.

For integration checks without loading real IQA models, add `-MockModels`. Mock scores are deterministic test substitutes and must not be treated as real curation output.

Each completed run is stored under:

```text
<workspace>/quality-runs/<run-id>/
```

Open `index.html` to review ranked recommendations and their evidence. Recommended and non-recommended assets remain album members. Other artifacts include:

- `album-candidates.json`: normalized, hashed membership manifest;
- `album-recommendations.json`: advisory cover, highlight, and future-memory suggestions;
- `album-recommendation-evidence.jsonl`: per-asset scores, clusters, recommendation roles, and reason codes;
- `asset-scores.csv`: human-readable scores and diagnostics;
- `run-summary.json`: compact run totals.

Downloaded previews are cached under `<workspace>/quality-cache/previews`.

## Test

Run the visual-curation contract and its negative controls:

```powershell
pwsh -NoProfile -File .\tests\visual-curation\Test-VisualCurationContract.ps1
```

That command validates the synthetic golden result without contacting Immich. The version 2 contract checks that every trip membership set equals its complete candidate set, that scoring changes cannot change membership hashes, that advisory recommendations are valid membership subsets, and that no API writes occur. Burst compression and hard quality failures apply only to recommendations.

Run the event-engine regression scripts separately:

```powershell
Get-ChildItem .\tests\event-engine\Test-*.ps1 |
  ForEach-Object { pwsh -NoProfile -File $_.FullName }
```

The visual contract can also validate a compatible offline runner with `-RunnerScript`; it rejects runners whose PowerShell syntax tree contains network or process-launch commands.

## Mutation and safety guarantees

Controller behavior is explicit and mode-specific:

| `albums.mode` | Album creation | Add planned assets | Remove album membership |
| --- | --- | --- | --- |
| `disabled` | No | No | No |
| `dry-run` | No | No | No; planned counts only |
| `add-only` | Yes | Yes, in bounded batches | No |
| `managed-sync` | Yes | Yes, in bounded batches | Only assets previously added and tracked by AlbumAI, subject to the absolute limit and the fractional-limit rule for verified relocations |

In every mode:

- AlbumAI never deletes an album, original asset, or file.
- It never edits asset metadata, moves or uploads media, or trashes/restores assets.
- It does not rename an existing album, so a user rename is preserved.
- A remote asset not present in AlbumAI's tracked-membership state is treated as user-added and preserved.
- A persisted mapping that points to a missing album, lacks its exact ownership marker, belongs to a different known owner, or has an ambiguous management marker blocks reconciliation instead of mutating or creating a likely duplicate.
- A removal-limit violation blocks source removals. Destination-first additions already confirmed safe may remain.

Managed albums carry a deterministic marker in their description and are bound to a stable logical-plan ID and Immich album ID in SQLite. Sequential detector IDs can change between scans. AlbumAI scores all eligible old/new trip continuity edges and uses a deterministic globally maximum-weight one-to-one assignment: the selected child inherits an old identity during a split, while the selected old identity survives a merge. Other split children receive deterministic new identities, retired sources are cleaned only through destination-first verified relocation, and duplicate resolved IDs fail before saved work or remote mutation. Monthly identities are stable by month.

The manual PowerShell planner and the quality curator remain read-only. `Find-ImmichTrips.ps1` and `New-ImmichAlbumPlan.ps1` use Immich's read-only `POST /search/metadata` query, while `curate.py` additionally reads thumbnails. The quality stage has no create, membership, asset-update, trash, upload, or delete endpoint, and its output cannot alter controller membership. Completed local run directories are finalized by atomic rename and are not overwritten.

Review local modifications, configuration, API permissions, and container images before relying on these guarantees.

## Privacy and local data

Image scoring runs locally in the Docker container. The project does not send previews to a hosted AI service. It does, however, download previews and metadata from your Immich server to the configured local workspace.

Treat the workspace as sensitive. It can contain:

- thumbnail images and edited previews;
- original filenames, capture times, locations, and recognized-person names;
- asset IDs, album proposals, model scores, and recommendation decisions;
- hashes and diagnostics that reveal library structure.

Protect the workspace with appropriate filesystem permissions, disk encryption, backup rules, and retention. Delete it only after confirming the exact path and deciding that the reports and cached previews are no longer needed. Model weights live in a separate Docker volume and do not contain your photos.

## Licensing warning: `pyiqa`

No project license has been selected for this repository. Source availability alone does not grant permission to copy, modify, or redistribute it; add an explicit project license only after the repository owner chooses one.

The curator pins `pyiqa==0.1.16`. The upstream `pyiqa` project is distributed under the **PolyForm Noncommercial License 1.0.0**, which restricts use to permitted noncommercial purposes. Do not assume this repository or its Docker image is suitable for commercial, paid, or production use. Review the upstream license and the licenses of individual model weights before deployment, and obtain legal advice or an alternative implementation when necessary. This notice is not legal advice.

Other dependencies and model checkpoints may have their own terms. Building the image downloads them from their respective sources.

## Troubleshooting

### `Set -BaseUrl or the IMMICH_API_URL environment variable`

Set `IMMICH_API_URL` or pass `-BaseUrl`. Include `/api` and ensure the URL is reachable from the host. For Docker curation, `localhost` refers to the container, not necessarily the Immich host; use a hostname or address reachable from the container.

### `401`, `403`, or missing candidate assets

Verify the API key, its permissions, the server URL, and the account's access to every planned asset. Regenerate `album-plan.json` if assets were removed or access changed.

### Docker engine is unavailable

Start Docker Desktop or the Docker service. If using a non-default daemon, pass `-DockerHost` and, when needed, `-DockerConfigDir`.

### CUDA or GPU errors

Confirm that `docker run --gpus all` works with a simple CUDA image. Otherwise run with `-Device cpu`; expect substantially longer model inference.

### Model download or initialization fails

The first real run needs network access for model weights and may take time. Check Docker DNS/proxy settings and available disk space. A failed temporary run is not promoted to a final run directory, and the quality process makes no Immich changes.

### A run ID already exists

Run IDs are immutable. Choose a new `-RunId` or omit it to generate one automatically. Do not edit a completed run in place.

### Results look wrong

Review `asset-scores.csv`, the HTML report, and reason codes. The curator scores Immich previews, not originals. A single video thumbnail cannot represent motion or audio, and technical IQA scores do not reliably detect closed eyes, poor expressions, emotional value, or intentional low-light aesthetics. These limitations affect only optional recommendations; they never remove an asset from an album membership plan. Adjust policy only after reviewing several representative plans.

## Design documents

- [`docs/architecture.md`](docs/architecture.md) describes components, data flow, trust boundaries, and failure behavior.
- [`docs/curation-contract.md`](docs/curation-contract.md) defines the version 2 membership and advisory recommendation separation and its reconciliation safety principles.
