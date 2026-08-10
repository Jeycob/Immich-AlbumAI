# Architecture

Immich AlbumAI has two deliberately separate runtime paths:

- a lightweight, always-on controller that maintains metadata state, generates deterministic album plans, and optionally reconciles complete plan membership into Immich;
- a one-shot local quality container that scores previews and produces advisory cover, highlight, and future-memory recommendations.

The planner owns membership. Quality scores, visual clusters, burst logic, preview failures, quotas, and recommendation eligibility never add or remove album members.

## Goals and non-goals

The system is designed to:

- detect travel windows and family-oriented monthly candidate sets;
- maintain a durable, owner-scoped metadata view without repeatedly rebuilding all state;
- retain provenance for why each asset entered a membership plan;
- keep logical album identity stable when sequential detector plan IDs change;
- create or reconcile managed Immich albums under an explicit safety mode;
- combine owner-scoped snapshots from several users into one household plan when each user supplies a separate API key;
- add configured contributors and recipients to those albums without automatically revoking access or changing existing roles;
- preserve user-added album members and user-renamed albums;
- score preview quality and group visual duplicates only for advisory recommendations;
- fail closed on duplicate or malformed resolved identity, missing mappings, unsafe removal counts, and incomplete scans.

It is not designed to:

- let quality analysis filter album membership;
- edit, move, delete, upload, restore, or trash original media;
- delete Immich albums;
- scan multiple users' private libraries from one API key or create separately owned album copies for every user;
- use manual event overrides as the primary mechanism for album identity;
- replace human review of faces, expressions, private content, or narrative value;
- provide a commercial-use license for `pyiqa` or its model weights.

## Components

| Component | Responsibility | Immich access | Persistent writes |
| --- | --- | --- | --- |
| `albumai-controller` | Schedule scans, debounce changes, invoke planning, maintain logical identities, and reconcile albums | Metadata/user/version/album reads; mode-dependent album create/add/remove and recipient addition | `/data/state.sqlite3`, current snapshot, immutable service runs |
| `src/albumai_service/scanner.py` | Perform owner-scoped overlapping incremental scans and atomic full scans, then publish one combined snapshot with exact-checksum deduplication | Read-only API calls through each configured account | SQLite asset rows and `/data/current/asset-snapshot.json` |
| `scripts/Find-ImmichTrips.ps1` | Detect trip windows, classify participants, assess GPS evidence, and decide monthly suppression | Reads the shared snapshot in controller operation; can query metadata in manual operation | Trip reports and diagnostic CSV files |
| `scripts/New-ImmichAlbumPlan.ps1` | Build complete trip and monthly-family membership sets | Reads the same shared snapshot in controller operation; can query metadata in manual operation | `album-plan.json` and a human-readable CSV |
| `src/albumai_service/identity.py` | Resolve source plans to stable logical plan IDs with deterministic global matching and reject duplicate resolved IDs | None | Logical-plan records through controller state |
| `src/albumai_service/reconcile.py` | Compute membership diffs and perform mode-limited album and add-only recipient reconciliation | Owned-album reads; optional album create, membership add/remove, and album-user addition | Managed mapping, tracked membership, reconciliation journal |
| `src/quality-curator/curate.py` | Fetch previews, score, cluster, recommend, and report | Metadata and thumbnail reads only | Cached previews and immutable recommendation artifacts |

## Controller data flow

```mermaid
flowchart LR
    I["Immich v3 API through each account"] --> S["Owner-scoped incremental or full scanners"]
    S --> DB["SQLite state and versioned fingerprints"]
    DB --> SNAP["Atomic shared asset snapshot"]
    SNAP --> D["Trip detector"]
    D --> P["Membership-plan generator"]
    P --> ID["Stable logical identity resolver"]
    ID --> R["Mode-specific album reconciler"]
    R -->|"dry-run: counts only"| O["Status, logs, and immutable run"]
    R -->|"add-only or managed-sync"| I
    P --> Q["Separate optional quality stage"]
    Q --> A["Advisory recommendations only"]
```

### Persistent metadata state

The controller identifies each account scope by a fingerprint of the normalized Immich API URL and current user ID. Assets use the composite identity `(server fingerprint, asset ID)`, so moving the data volume between hosts does not mix different servers or accounts. Planning combines active rows from the configured scopes in deterministic account order. Only assets with the same non-empty Immich checksum are collapsed as exact copies; edited and visually similar assets remain independent.

SQLite stores canonical source metadata plus two versioned fingerprints:

- the membership fingerprint covers an explicit allowlist of fields that may change planning, including capture time, location and camera provenance, recognized person names, visibility, ownership, and deletion/archive state; unrelated EXIF captions, exposure values, ratings, and face presentation details remain stored metadata but do not schedule planning;
- the preview fingerprint covers media content/update identity and thumbnail parameters relevant to quality-cache reuse.

Incremental updates upsert individual assets. Full scans stage a complete generation and commit it atomically; a failed or interrupted full scan leaves the previous committed generation intact. The combined active-timeline snapshot is written through a temporary file and atomic rename.

### Scan schedule and consistency limits

The example configuration polls every 30 minutes. Each incremental query starts 10 minutes before the saved cursor, and duplicate asset IDs are collapsed, so boundary updates are not lost. A successful scan atomically commits its cursor, last-successful membership digest, and a durable pending-planning signal. The service persists the 45-minute debounce window before acknowledging that signal, so a crash or a partially applied incremental scan cannot lose a replan request. The debounce is capped at 180 minutes. A separate 24-hour reconciliation timer reads the persisted logical plan and managed albums without invoking either PowerShell stage, so remote membership drift is eventually corrected even when source metadata is unchanged.

Incremental search is based on the asset-level `updatedAt` timestamp. Immich can change EXIF records, GPS fields, or recognized-person/face associations without reliably advancing that timestamp. The controller therefore performs a full metadata scan every 24 hours by default. A hard removal is confirmed only after the asset is absent from two consecutive successful full scans; any full or incremental reappearance clears that tombstone. Incremental and full scans request EXIF and people data; neither filename nor a single GPS point is treated as identity authority.

### Shared snapshot and immutable planning runs

Both PowerShell stages consume the same `/data/current/asset-snapshot.json` generation. This avoids a detector/planner race in which the two stages observe different remote libraries. A successful cycle writes an immutable `/data/service-runs/<run-id>/` directory containing the trip report, diagnostics, suppression list, and `album-plan.json`. Incomplete runs are not promoted as current.

`planning.runRetentionCount` defaults to 30. Pruning runs only after a new run has been published successfully, and removes the oldest controller-managed published directories above the configured limit. At startup the controller removes only stale `.staging-*` directories carrying a valid AlbumAI staging marker; it leaves `current`, SQLite state, unmarked or unrecognized directories, and published runs within retention untouched.

Trip membership uses `all-trip-candidates`; monthly-family membership uses `all-planner-candidates`. The complete planner set is authoritative before any quality work begins.

### Stable logical identity

Detector source IDs are sequential labels and may change when earlier events are inserted or boundaries shift. They are not remote album identity.

- A monthly-family plan uses `monthly-family:<YYYY-MM>`.
- A new trip receives a deterministic logical trip ID.
- Candidate continuity edges combine normalized membership overlap, time overlap, and shared-asset evidence. A deterministic globally maximum-weight one-to-one assignment selects identity inheritance, so a locally strongest greedy edge cannot strand a better total mapping.
- During a split, the globally selected child inherits the old identity and other children receive deterministic new identities. During a merge, the globally selected old identity survives and the remaining old plans retire. Planner ordering does not affect the assignment.
- Empty, duplicate, or otherwise colliding resolved logical IDs are rejected before reconciliation work or remote mutation is persisted.

Logical plans are persisted per server fingerprint in SQLite.

### Managed album resolution

Each managed album receives a deterministic marker in its description and a persistent mapping from `(server fingerprint, logical ID)` to the returned Immich album ID. Resolution prefers the persisted ID and can recover an unmapped album only through a unique marker match.

If a mapped album is missing, no longer contains its exact marker line, lacks provable ownership by the API-key user, or a marker matches more than one owned album, the controller blocks that plan rather than mutating an uncertain album or creating a duplicate. Album names are presentation, not identity. The controller performs only a narrow one-time migration when the current remote title exactly equals the persisted old generated `AI draft - ...` title. Any different title, including another title that starts with `AI draft - `, is treated as a user rename and survives later reconciliations.

### Multi-account and recipient reconciliation

Immich API keys are user-scoped. The primary API-key user owns every album the controller creates. Each Home Assistant `additional_accounts` key (or Docker `immich.additionalAccounts` key) establishes another owner-scoped scan context; their active timelines are combined into one planning snapshot. Exact byte copies with the same non-empty Immich checksum are collapsed in deterministic account order, while edited and visually similar assets remain independent.

Every additional account becomes a required editor on the primary owner's managed album. Addition batches are partitioned by asset owner and sent through that owner's API key, so no account is asked to add another user's private asset. The primary client verifies the resulting shared membership. This produces one merged household album without ownership impersonation or per-user album duplication.

Sharing still converges in one direction only. On album creation, contributor accounts are included as editors and configured `albums.share_with_user_ids` recipients use `albums.shared_user_role`. On an existing managed album, the controller reads current users and adds only missing configured users. A recipient already present is left unchanged, including its role, and a removed configuration entry is left in Immich. An existing contributor with only viewer access blocks merging until an operator changes it to editor in Immich. Consequently the primary key requires `albumUser.create` in write modes when sharing or contributors are configured, but the controller does not require or call `albumUser.delete` or `albumUser.update`.

An editor who is not configured as an additional account may still add assets manually through Immich. The ordinary membership diff treats those as user-added assets and preserves them, but it does not scan that recipient's private library.

### Reconciliation modes

| Mode | Remote effect |
| --- | --- |
| `disabled` | Planning may continue, but reconciliation performs no album operations. |
| `dry-run` | Calculates would-create, addition, and removal counts; performs no remote writes. |
| `add-only` | Creates a marked album when needed and adds missing planned members in bounded batches. Never removes membership. |
| `managed-sync` | Performs `add-only` behavior and may remove obsolete members that AlbumAI previously added and recorded for that logical album. |

The membership diff is deliberately asymmetric:

```text
toAdd = desired - current
toRemove = (trackedByAlbumAI AND current) - desired
preservedUserAssets = (current - trackedByAlbumAI) - desired
```

AlbumAI records each attempted batch in the operation journal, confirms it against remote membership, and only then updates tracked state. Repeating a successful run is idempotent, and a restart can recover the narrow interval between a successful remote addition and its local tracked-state commit.

Managed synchronization has two mutation phases. First, every current destination is created or resolved, populated, and read back. Second, the controller computes every source diff before any removal. A relocation is removable only after its target membership is verified and then revalidated immediately before the source batch. A crash or target failure can therefore leave duplicate album membership, never a gap.

`maximumRemovalsPerRun` is a global budget across the complete second phase. If the preflight total exceeds it, no source removals run; safe destination additions may already exist. `maximumRemovalFraction` remains per source. Its denominator is derived from membership in the last successfully applied baseline, so additions from a safety-stopped cycle cannot dilute the fraction on a retry or unrelated replan. Verified relocations may bypass only the fractional gate, never the global absolute budget.

Retry time, attempt count, pending reconciliation work, the low-frequency reconciliation clock, last successfully applied baseline, and the journal persist in `/data/state.sqlite3`. A restart resumes a due retry against the exact saved plans without rerunning detection or planning. Exponential backoff starts at `scheduler.retryIntervalMinutes` and caps at six hours. A configuration digest change clears pending retry work before the new policy is planned. Failed and safety-stopped cycles do not advance the baseline. Dry-run and disabled modes never advance it; add-only merges new current plans while retaining absent plans for a future managed-sync cleanup. A successful managed-sync retains an absent baseline plan while its album still has tracked members and reduces that record to the remaining tracked set. This lets a later metadata correction relocate those members before the retired record is finally dropped.

When `includeCurrentMonth` is `false`, the controller also requests one fresh plan when it first observes each new UTC calendar month. The month marker and debounce timestamps are committed as one persisted scheduler value. A restart therefore resumes the pending debounce, while a completed, blocked, ambiguous, or safety-stopped run cannot re-arm the same month. If metadata or configuration already has a debounce pending, the calendar trigger records the month without extending that debounce's trailing edge. A new month supersedes saved reconciliation work because month eligibility changed.

No mode deletes an album or original asset. No mode changes original metadata, uploads, moves, restores, or trashes media.

## Separate advisory quality path

The quality wrapper starts a disposable container and passes the API key over standard input. Configuration files are mounted read-only; the workspace is mounted read-write for reports and cached previews. The container:

1. validates the version 2 membership manifest and requested plan IDs;
2. reads a consistent metadata boundary;
3. downloads edited Immich previews into a fingerprinted cache;
4. extracts deterministic image features and perceptual clusters;
5. runs configured `pyiqa` metrics or deterministic mock scores;
6. ranks optional cover, highlight, and future-memory candidates;
7. writes evidence, JSON, CSV, and an HTML review report atomically.

The result declares `advisoryOnly: true` and `affectsAlbumMembership: false`. Recommended IDs must be subsets of source membership, while every non-recommended source asset remains an album member. A failed or disabled quality run cannot change controller reconciliation.

## Artifact model

| Artifact | Authority and purpose |
| --- | --- |
| `/data/state.sqlite3` | Durable scan cursor, fingerprints, full-scan generation, logical-plan history, last applied reconciliation baseline, managed mappings, tracked assets, periodic/retry schedules, pending reconciliation work, and operation journal. |
| `/data/current/asset-snapshot.json` | Atomic active-asset snapshot shared by detector and planner. |
| `/data/service-runs/<run-id>/` | Immutable event diagnostics and complete album plan from one controller cycle. |
| `album-candidates.json` | Normalized version 2 membership manifest for a quality run. |
| `album-recommendations.json` | Optional cover, highlight, and future-memory recommendations; never a membership source. |
| `album-recommendation-evidence.jsonl` | Per-member scores, clusters, recommendation roles, and reason codes. |
| `index.html` | Local quality-review surface linking to cached previews. |

## Failure behavior

The controller and quality stage fail closed at their respective boundaries:

- a failed full scan does not replace the prior committed SQLite generation;
- planning starts only after a complete shared snapshot is published;
- invalid membership counts, policies, IDs, or hashes are rejected, and every planned asset ID must be a unique exact member of the immutable input snapshot;
- malformed plans and duplicate resolved logical identities block reconciliation before remote mutation;
- a missing mapped album, missing/corrupt exact marker, unexpected known owner, or non-unique marker blocks mutation and duplicate creation;
- destination additions are verified before a complete removal preflight; unsafe global removal counts block every removal while already verified additions may remain;
- only a remotely verified and immediately revalidated relocation may bypass the per-album fractional gate, never the global absolute gate;
- failed reconciliation is retried from persisted work with bounded exponential backoff, while a configuration change invalidates that pending work;
- uncertain remote creation is resolved by a unique marker or reported as blocked;
- preview or model failures cannot narrow album membership;
- an existing immutable run ID is never overwritten.

The health service exposes controller status at `http://127.0.0.1:8090/status` in the example Compose deployment. Logs and status report dry-run plans and failures without exposing the API key.

## Security, privacy, and licensing

The controller receives each account's key as a separate Docker secret; the quality wrapper passes its key over standard input. Grant only the API permissions required by the selected reconciliation mode. Configured contributors and shared recipients add `albumUser.create` to the primary key in write modes, while every contributor key needs permission to add its own assets to a shared album; recipient deletion and role-update permissions are unnecessary. The controller image runs as a non-root user with a read-only root filesystem, dropped capabilities, `no-new-privileges`, bounded CPU/memory/PIDs, and a local-only health port in the example Compose file. Ephemeral tmpfs mounts provide `/tmp` and the non-root home directory required by the embedded PowerShell runtime; only `/data` persists.

The data volume and quality workspace can contain private thumbnails, filenames, timestamps, GPS/person metadata, membership, and travel patterns. Protect them with restrictive permissions, encrypted storage, intentional backup/retention, and source-control exclusions.

The quality image pins `pyiqa==0.1.16`. Upstream `pyiqa` uses the PolyForm Noncommercial License 1.0.0, and model weights may add separate conditions. Reconciliation itself does not require the quality image or its neural models.
