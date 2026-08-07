# Architecture

Immich AlbumAI is a read-only analysis pipeline that turns Immich metadata into authoritative local album-membership plans and turns thumbnails into optional visual recommendations. The current repository stops at human review: it contains no code that creates albums or modifies Immich assets.

## Core invariant

Every trip album contains the complete authoritative trip candidate set. Quality scores, visual clusters, burst logic, preview failures, quotas, and recommendation eligibility never add or remove album members.

The planner owns membership. The quality stage is advisory only and may suggest cover candidates, highlights, and assets for future memories. A missing, failed, or disabled quality run leaves the membership plan unchanged.

## Goals and non-goals

The system is designed to:

- detect travel windows and family-oriented monthly candidate sets;
- retain provenance for why each asset entered an album-membership plan;
- use `all-trip-candidates` membership for trip plans;
- use `all-planner-candidates` membership for monthly-family plans;
- score preview quality and group visual duplicates for advisory recommendations;
- produce immutable, auditable membership and recommendation artifacts;
- fail without mutating Immich when inputs, downloads, decoding, or scoring are incomplete.

It is not designed to:

- let quality analysis filter album membership;
- edit, move, delete, upload, or trash original media;
- create, rename, delete, or change membership of Immich albums;
- replace human review of faces, expressions, private content, or narrative value;
- provide a commercial-use license for `pyiqa` or its model weights.

## Components

| Component | Responsibility | Immich access | Local writes |
| --- | --- | --- | --- |
| `scripts/Find-ImmichTrips.ps1` | Detect trip windows, classify participants, assess GPS evidence, and decide monthly suppression | `POST /search/metadata` | Trip reports, suppression list, diagnostic CSV files |
| `scripts/New-ImmichAlbumPlan.ps1` | Build authoritative trip and monthly-family membership sets from detector output and current metadata | `POST /search/metadata` | Bare `album-plan.json` plans and human-readable CSV |
| `scripts/Build-QualityCurator.ps1` | Build the pinned Docker recommendation image | Docker daemon only | Docker image and build cache |
| `scripts/Invoke-QualityCuration.ps1` | Validate local inputs, obtain the API key, mount read-only configuration, and launch advisory analysis | Delegated to the container | Recommendation run and preview-cache directories |
| `src/quality-curator/curate.py` | Normalize plans, fetch metadata/previews, extract features, score, cluster, recommend, and report | `POST /search/metadata`; `GET /assets/{id}/thumbnail` | Cached previews and immutable recommendation artifacts |
| `tests/visual-curation/Test-VisualCurationContract.ps1` | Validate membership invariants, recommendation constraints, and negative controls | None | Temporary test files under the OS temp directory |

## Data flow

```mermaid
flowchart LR
    I["Immich metadata"] -->|"read-only search"| D["Trip detector"]
    D --> R["trip-report.json and diagnostics"]
    R --> P["Membership-plan generator"]
    I -->|"read-only search"| P
    P --> B["album-plan.json with albumMembership"]
    B --> N["Read-only legacy adapter"]
    N --> C["album-candidates.json v2"]
    C --> M["Authoritative albumMembership"]
    C --> Q["Local quality advisor"]
    I -->|"metadata and thumbnails only"| Q
    Q --> K["Local preview cache"]
    Q --> A["album-recommendations.json v2"]
    M --> H["Human review"]
    A --> H
    H -. "No apply implementation" .-> X["Immich albums unchanged"]
```

### Stage 1: event discovery

The detector pages through Immich metadata with EXIF and recognized-person data. It identifies foreign GPS clusters relative to configured home evidence, evaluates route and boundary evidence, infers likely participants, and writes an event report. The report distinguishes closed and ambiguous events and records why a monthly period should or should not be suppressed.

GPS, filename, and face data are evidence, not authority. Diagnostic exports are intentionally detailed so a reviewer can audit boundary and participant decisions.

### Stage 2: authoritative membership planning

The planner re-reads current metadata and combines it with the trip report, family group, and suppressed-month list. It creates two logical plan kinds:

- `trip`: `albumMembership.policy` is `all-trip-candidates`, and its asset IDs are the complete authoritative candidate set for the eligible closed event window;
- `monthly-family`: `albumMembership.policy` is `all-planner-candidates`, and its asset IDs are all candidates admitted by monthly planner rules, including configured carry-forward.

The planner currently writes a bare plan array to `album-plan.json`, and every plan carries explicit `albumMembership`. At the start of a recommendation run, the curator's read-only legacy adapter validates the requested bare plans and normalizes them into `immich-ai-album-candidates/v2`. The normalized manifest records membership count, hash, IDs, provenance, and candidate revision. Membership is fixed before any thumbnails are downloaded. Quality configuration and recommendation output are not inputs to the membership hash.

### Stage 3: local advisory analysis

The wrapper starts a disposable container and passes the API key over standard input. Configuration files are mounted read-only; the workspace is mounted read-write for reports and cached previews. The container:

1. validates the version 2 membership manifest and requested plan IDs;
2. reads a consistent metadata snapshot boundary;
3. downloads edited Immich previews into a fingerprinted, sharded cache;
4. extracts deterministic sharpness, exposure, resolution, perceptual-hash, histogram, people, and capture-time features;
5. runs configured `pyiqa` metrics (`musiq-spaq` and `musiq-ava` by default), or deterministic mock scores for integration testing;
6. converts raw measures to within-plan percentile scores;
7. groups near-duplicates, bursts, and capture units for representative recommendations;
8. ranks optional cover, highlight, and future-memory candidates subject to recommendation quotas and diversity rules;
9. writes evidence, CSV, JSON, and an HTML review report to a temporary directory;
10. atomically renames the temporary directory to the final run ID only after successful completion.

This stage writes `immich-ai-album-recommendations/v2`. It declares `advisoryOnly: true` and `affectsAlbumMembership: false`. Its recommended asset IDs must be subsets of the source membership, but non-recommended assets remain members. A hard preview or scoring failure means only that an asset cannot be recommended from that run.

## Version 2 schemas

The pipeline uses three independently hashed schema families:

- `immich-ai-album-candidates/v2`: authoritative membership and provenance;
- `immich-quality-curator-config/v2`: model, scoring, clustering, and recommendation policy;
- `immich-ai-album-recommendations/v2`: optional presentation and memory suggestions.

Candidate revisions and membership hashes never include model weights, quality scores, recommendation quotas, or recommendation output. Recommendation revisions bind the exact source membership hash and quality-config hash. See [`curation-contract.md`](curation-contract.md) for normative examples and validation gates.

## Artifact model

A completed recommendation run contains:

| Artifact | Authority and purpose |
| --- | --- |
| `album-candidates.json` | Authoritative version 2 album-membership manifest, revision hashes, and provenance. |
| `album-recommendations.json` | Optional cover, highlight, and future-memory suggestions. Never a membership source or approval. |
| `album-recommendation-evidence.jsonl` | One audit record per member with raw/normalized scores, clusters, recommendation roles, and reason codes. |
| `asset-scores.csv` | Human-readable derived view. Convenient for analysis but not an authoritative machine input. |
| `index.html` | Local review surface linking to cached previews. |
| `run-summary.json` | Compact counts and explicit zero-mutation and advisory-only statements. |

The preview cache is outside individual run directories and keyed by asset identity plus checksum, update state, and thumbnail parameters. Cache reuse avoids repeated downloads without weakening the input fingerprint.

## Read-only trust boundary

The API surface is intentionally narrow:

- metadata search uses `POST /search/metadata` because Immich accepts the query as a JSON body; it is a read operation;
- preview retrieval uses `GET /assets/{id}/thumbnail`;
- no component defines a generic request helper that accepts arbitrary methods or paths;
- no album, asset-update, upload, trash, or delete endpoint is present;
- the runner has no `-Apply` parameter, and recommendations report `applySupported: false`.

The contract test adds a second layer for compatible offline PowerShell runners: it inspects the PowerShell abstract syntax tree for network and process-launch commands and uses runtime tripwires for forbidden operations.

This boundary does not make every local artifact harmless. The cache and reports contain private thumbnails and metadata and must be protected as sensitive data.

## Determinism and auditability

Deterministic behavior is provided by:

- canonical JSON hashing for manifests, candidate revisions, membership sets, recommendation sets, and configuration;
- stable sorting by plan, capture time, score, and asset identity;
- fingerprinted preview-cache paths;
- explicit config and model/version metadata in each run;
- append-style JSONL evidence with one record per album member;
- refusal to overwrite an existing final or temporary run ID;
- mock-model scores derived deterministically for integration testing.

The membership hash must remain identical across changes to quality models, weights, quotas, clusters, hardware, or recommendations. Real neural-model recommendations can still vary across hardware, library versions, model weights, and numerical kernels. The run records enough information to investigate those differences without granting them membership authority.

## Failure behavior

The pipeline fails closed for its current read-only scope:

- missing or duplicate plan IDs are rejected;
- membership counts, hashes, policies, and ownership are validated;
- a trip plan is rejected unless its membership equals its complete authoritative trip candidate set;
- missing Immich assets invalidate the stale membership plan rather than being silently dropped;
- preview download, decode, model initialization, or scoring failures may fail or mark the recommendation run incomplete, but cannot narrow membership;
- preview size and pagination have safety limits;
- an existing run ID is never reused;
- incomplete output remains in a dot-prefixed temporary directory and is never presented as completed;
- none of these failures can trigger an Immich mutation because no mutation method exists.

## Security and privacy

The API key is read from an environment variable or a Windows DPAPI-protected file by the PowerShell stages. The recommendation wrapper passes it to the container over standard input rather than as a command-line argument or mounted plaintext configuration. It is cleared from wrapper variables after the container exits.

The local workspace may contain previews, filenames, timestamps, location/person metadata, membership, scores, and recommendations. Operational controls should include restrictive filesystem permissions, encrypted storage, intentional backup/retention policy, and exclusion from source control. The HTML report is intended to be opened locally and should not be published to a web server.

The container may contact dependency and model-hosting services during build or first model initialization, but photo previews are fetched only from the configured Immich server and processed locally.

## Licensing boundary

The image pins `pyiqa==0.1.16`. Upstream `pyiqa` uses the PolyForm Noncommercial License 1.0.0, and individual weights may add separate conditions. The architecture therefore assumes noncommercial evaluation unless the operator has independently established appropriate rights or replaced the scorer. Licensing is an operational deployment gate, not a runtime feature.

## Future apply boundary

[`curation-contract.md`](curation-contract.md) describes a possible separate approval and non-destructive reconciliation protocol. That protocol is deliberately outside the current executable architecture. A future implementation must remain a separate command, default to dry-run, and require approval bound to the exact membership hash.

For apply, `toAdd` is calculated from approved membership, never from scores or recommendations. Cover changes require a separate optional presentation approval. Legacy version 1 selection artifacts must be rejected for apply, not reinterpreted. Until such code exists and is separately reviewed, album creation and membership changes are unsupported.
