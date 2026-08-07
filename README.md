# Immich AlbumAI

Immich AlbumAI discovers trip and monthly-family album candidates, records authoritative album membership, and scores previews locally to produce optional cover, highlight, and future-memory recommendations. It does **not** create albums, change assets, or write anything to Immich.

Every trip album contains the complete authoritative trip candidate set. Quality scores, visual clusters, burst logic, preview failures, quotas, and recommendation eligibility never add or remove album members. They affect advisory recommendations only.

The workflow has three stages:

1. detect candidate trips from Immich metadata;
2. build trip and monthly-family candidate plans;
3. rank previews and group similar images in a local Docker container for advisory recommendations.

The output is an HTML review report plus JSON, JSONL, and CSV evidence. There is currently no apply command.

## Requirements

- PowerShell 7 (`pwsh`) is recommended; Windows PowerShell 5.1 is also supported by the PowerShell scripts and contract test.
- Docker Engine or Docker Desktop.
- An Immich server reachable from both the host and the curator container.
- An Immich API key that can search asset metadata and read thumbnails. Use the least privilege your Immich version supports.
- For the default GPU path: an NVIDIA GPU, compatible host drivers, and NVIDIA Container Toolkit support in Docker.
- For CPU-only use: enough memory and time to run the configured image-quality models.

The Docker image installs Python dependencies itself. No host Python environment is required for normal use.

## Install

Clone the repository, open PowerShell in its root, and build the curator image:

```powershell
git clone git@github.com:Jeycob/Immich-AlbumAI.git
Set-Location .\Immich-AlbumAI
```

```powershell
pwsh -NoProfile -File .\scripts\Build-QualityCurator.ps1
```

The default image tag is `immich-albumai-curator:0.2.0`. Override it consistently when building and running:

```powershell
pwsh -NoProfile -File .\scripts\Build-QualityCurator.ps1 `
  -Image 'immich-albumai-curator:local'
```

The first build and first real scoring run download container layers, Python packages, and model weights. Later runs reuse the Docker volume `immich_albumai_model_cache`.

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

For a trip plan, `albumMembership.assetIds` is the complete authoritative trip candidate set. Its count and SHA-256 hash are validated independently from recommendation output. See [`docs/curation-contract.md`](docs/curation-contract.md) for the normative schemas and future approval/apply rules.

## Run

All commands below are read-only with respect to Immich. They write only to the selected local workspace and Docker cache.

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

## Read-only guarantee

The shipped code has no Immich apply implementation.

- `Find-ImmichTrips.ps1` and `New-ImmichAlbumPlan.ps1` call only `POST /search/metadata`, which is a read-only search operation.
- `curate.py` calls only `POST /search/metadata` and `GET /assets/{id}/thumbnail`.
- The curator has no create, update, delete, trash, move, upload, album-membership, or original-file endpoint.
- The PowerShell generators and curator expose no `-Apply` switch.
- Recommendation artifacts record `immichMutationsPerformed: false`, `originalsChanged: false`, `applySupported: false`, `advisoryOnly: true`, and `affectsAlbumMembership: false`.
- Run directories are finalized by atomic rename and are not overwritten.

`POST` does not always mean mutation: Immich's metadata search uses `POST` for a query body. It does not change server state.

These guarantees apply to the files shipped in this repository. Review local modifications and container images before relying on them. The future apply protocol described in [`docs/curation-contract.md`](docs/curation-contract.md) is a design only and is not implemented.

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

The first real run needs network access for model weights and may take time. Check Docker DNS/proxy settings and available disk space. A failed temporary run is not promoted to a final run directory, and Immich remains unchanged.

### A run ID already exists

Run IDs are immutable. Choose a new `-RunId` or omit it to generate one automatically. Do not edit a completed run in place.

### Results look wrong

Review `asset-scores.csv`, the HTML report, and reason codes. The curator scores Immich previews, not originals. A single video thumbnail cannot represent motion or audio, and technical IQA scores do not reliably detect closed eyes, poor expressions, emotional value, or intentional low-light aesthetics. These limitations affect only optional recommendations; they never remove an asset from an album membership plan. Adjust policy only after reviewing several representative plans.

## Design documents

- [`docs/architecture.md`](docs/architecture.md) describes components, data flow, trust boundaries, and failure behavior.
- [`docs/curation-contract.md`](docs/curation-contract.md) defines the version 2 candidate, recommendation, approval, and future non-destructive apply artifacts.
