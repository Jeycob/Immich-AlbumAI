# Architecture

Immich AlbumAI is a read-only analysis pipeline that turns Immich metadata and thumbnails into local album proposals. The current repository stops at human review: it contains no code that creates albums or modifies Immich assets.

## Goals and non-goals

The system is designed to:

- detect travel windows and family-oriented monthly candidate sets;
- retain provenance for why each asset entered a candidate plan;
- score preview quality locally and reduce visual duplicates;
- preserve day, person, and story coverage within configured limits;
- produce immutable, auditable draft artifacts for human review;
- fail without mutating Immich when inputs, downloads, decoding, or scoring are incomplete.

It is not designed to:

- edit, move, delete, upload, or trash original media;
- create, rename, delete, or change membership of Immich albums;
- replace human review of faces, expressions, private content, or narrative value;
- provide a commercial-use license for `pyiqa` or its model weights.

## Components

| Component | Responsibility | Immich access | Local writes |
| --- | --- | --- | --- |
| `scripts/Find-ImmichTrips.ps1` | Detect trip windows, classify participants, assess GPS evidence, and decide monthly suppression | `POST /search/metadata` | Trip reports, suppression list, diagnostic CSV files |
| `scripts/New-ImmichAlbumPlan.ps1` | Build trip and monthly-family candidate sets from detector output and current metadata | `POST /search/metadata` | `album-plan.json` and `album-plan.csv` |
| `scripts/Build-QualityCurator.ps1` | Build the pinned Docker scorer image | Docker daemon only | Docker image and build cache |
| `scripts/Invoke-QualityCuration.ps1` | Validate local inputs, obtain the API key, mount read-only configuration, and launch the scorer | Delegated to the container | Quality run and preview-cache directories |
| `src/quality-curator/curate.py` | Normalize plans, fetch metadata/previews, extract features, run IQA models, cluster, select, and report | `POST /search/metadata`; `GET /assets/{id}/thumbnail` | Cached previews and immutable run artifacts |
| `tests/visual-curation/Test-VisualCurationContract.ps1` | Validate an offline result contract and negative controls | None | Temporary test files under the OS temp directory |

## Data flow

```mermaid
flowchart LR
    I["Immich metadata"] -->|"read-only search"| D["Trip detector"]
    D --> R["trip-report.json and diagnostics"]
    R --> P["Candidate-plan generator"]
    I -->|"read-only search"| P
    P --> C["album-plan.json"]
    C --> Q["Local quality curator"]
    I -->|"metadata and thumbnails only"| Q
    Q --> K["Local preview cache"]
    Q --> A["Immutable draft run"]
    A --> H["Human review"]
    H -. "No apply implementation" .-> X["Immich albums unchanged"]
```

### Stage 1: event discovery

The detector pages through Immich metadata with EXIF and recognized-person data. It identifies foreign GPS clusters relative to configured home evidence, evaluates route and boundary evidence, infers likely participants, and writes an event report. The report distinguishes closed and ambiguous events and records why a monthly period should or should not be suppressed.

GPS, filename, and face data are evidence, not authority. Diagnostic exports are intentionally detailed so a reviewer can audit boundary and participant decisions.

### Stage 2: candidate planning

The plan generator re-reads current metadata and combines it with the trip report, family group, and suppressed-month list. It creates two logical plan kinds:

- `trip`: candidates inside an eligible closed event window;
- `monthly-family`: family-session candidates not owned by a trip, with optional carry-forward from suppressed months.

The current `album-plan.json` may be a legacy object or array. The curator immediately normalizes it to the versioned candidate-manifest envelope described in the curation contract and computes stable hashes over plan identity and sorted asset IDs.

### Stage 3: local visual curation

The wrapper starts a disposable container and passes the API key over standard input. Configuration files are mounted read-only; the workspace is mounted read-write for reports and cached previews. The container:

1. validates the plan shape and requested plan IDs;
2. reads a consistent metadata snapshot boundary;
3. downloads edited Immich previews into a fingerprinted, sharded cache;
4. extracts deterministic sharpness, exposure, resolution, perceptual-hash, histogram, people, and capture-time features;
5. runs configured `pyiqa` metrics (`musiq-spaq` and `musiq-ava` by default), or deterministic mock scores for integration testing;
6. converts raw measures to within-plan percentile scores;
7. groups near-duplicates, bursts, and capture units;
8. chooses representatives subject to configured quotas, diversity penalties, favorite/video bonuses, and coverage constraints;
9. writes evidence, CSV, JSON, and an HTML review report to a temporary directory;
10. atomically renames the temporary directory to the final run ID only after successful completion.

Model and deterministic features are complementary. MUSIQ estimates technical/aesthetic quality, while explicit rules preserve coverage and reduce repetition. Neither understands every human preference.

## Artifact model

A completed quality run contains:

| Artifact | Authority and purpose |
| --- | --- |
| `album-candidates.json` | Normalized source candidate set, revision hashes, and provenance. Authoritative input boundary for this run. |
| `album-curation.json` | Draft selections, model/config identity, thumbnail provenance, and safety declarations. Never an approval. |
| `album-curation-evidence.jsonl` | One audit record per candidate with raw/normalized scores, cluster, decision, and reason codes. |
| `asset-scores.csv` | Human-readable derived view. Convenient for analysis but not an authoritative machine input. |
| `index.html` | Local review surface linking to cached previews. |
| `run-summary.json` | Compact counts and explicit zero-mutation statement. |

The preview cache is outside individual run directories and keyed by asset identity plus checksum/update/thumbnail parameters. Cache reuse avoids repeated downloads without weakening the input fingerprint.

## Read-only trust boundary

The API surface is intentionally narrow:

- metadata search uses `POST /search/metadata` because Immich accepts the query as a JSON body; it is a read operation;
- preview retrieval uses `GET /assets/{id}/thumbnail`;
- no component defines a generic request helper that accepts arbitrary methods or paths;
- no album, asset-update, upload, trash, or delete endpoint is present;
- the runner has no `-Apply` parameter, and the Python curator reports `applySupported: false`.

The contract test adds a second layer for compatible offline PowerShell runners: it inspects the PowerShell abstract syntax tree for network and process-launch commands and uses runtime tripwires for forbidden operations.

This boundary does not make every local artifact harmless. The cache and reports contain private thumbnails and metadata and must be protected as sensitive data.

## Determinism and auditability

Deterministic behavior is provided by:

- canonical JSON hashing for manifests, candidate revisions, and selection sets;
- stable sorting by plan, capture time, score, and asset identity;
- fingerprinted preview-cache paths;
- an explicit config hash and model/version metadata in each run;
- append-style JSONL evidence with one record per candidate;
- refusal to overwrite an existing final or temporary run ID;
- mock-model scores derived deterministically for integration testing.

Real neural-model results can still vary across hardware, library versions, model weights, and numerical kernels. The run records the device, platform, Python version, `pyiqa` version, model names, and configuration hash so differences can be investigated.

## Failure behavior

The pipeline fails closed for the current local-draft scope:

- missing or duplicate plan IDs are rejected;
- candidate counts and ownership are validated;
- missing Immich assets abort the run;
- preview download or decode failures abort rather than silently selecting around missing evidence;
- model initialization and scoring failures abort real runs;
- preview size and pagination have safety limits;
- an existing run ID is never reused;
- incomplete output remains in a dot-prefixed temporary directory and is never presented as a completed run;
- none of these failures can trigger an Immich mutation because no mutation method exists.

## Security and privacy

The API key is read from an environment variable or a Windows DPAPI-protected file by the PowerShell stages. The curator wrapper passes it to the container over standard input rather than as a command-line argument or mounted plaintext configuration. It is cleared from wrapper variables after the container exits.

The local workspace may contain previews, filenames, timestamps, location/person metadata, and decisions. Operational controls should include restrictive filesystem permissions, encrypted storage, intentional backup/retention policy, and exclusion from source control. The HTML report is intended to be opened locally and should not be published to a web server.

The container may contact dependency and model-hosting services during build or first model initialization, but photo previews are fetched only from the configured Immich server and processed locally.

## Licensing boundary

The image pins `pyiqa==0.1.16`. Upstream `pyiqa` uses the PolyForm Noncommercial License 1.0.0, and individual weights may add separate conditions. The architecture therefore assumes noncommercial evaluation unless the operator has independently established appropriate rights or replaced the scorer. Licensing is an operational deployment gate, not a runtime feature.

## Future apply boundary

[`curation-contract.md`](curation-contract.md) describes a possible separate approval and non-destructive reconciliation protocol. That protocol is deliberately outside the current executable architecture. A future implementation must remain a separate command, default to dry-run, require an approval bound to exact hashes, preserve user-added assets, and keep destructive operations disabled. Until such code exists and is separately reviewed, album creation and membership changes are unsupported.
