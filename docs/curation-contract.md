# Contract for curated Immich album plans

Status: design draft. This file does not authorize or perform any Immich mutation.

## Pipeline boundary

Keep these four artifacts and commands separate:

1. `album-candidates.json` -- deterministic, read-only candidate manifest.
2. `album-curation.json` plus `album-curation-evidence.jsonl` -- AI/rule-generated draft.
3. `album-approval.json` -- separate human approval bound to the exact draft hash.
4. `album-apply-state.json` plus append-only `album-apply-journal.jsonl` -- remote reconciliation state and audit log.

The candidate generator and curator must never expose an `-Apply` switch. The apply command must default to dry-run and require both an explicit `-Apply` switch and a valid, separate approval artifact.

## Candidate manifest v1

The current bare-array `album-plan.json` is not a stable machine contract: PowerShell pipeline serialization produces no JSON for zero plans, an object for one plan, and an array for multiple plans. A versioned envelope keeps `plans` an array for every cardinality.

```json
{
  "schemaVersion": "immich-ai-album-candidates/v1",
  "manifestId": "run-20300120T120000Z-7b3b5dd4",
  "generatedAt": "2030-01-20T12:00:00Z",
  "generator": {
    "name": "New-ImmichAlbumPlan.ps1",
    "version": "1"
  },
  "source": {
    "serverFingerprint": "sha256:...",
    "serverVersion": "3.1.0",
    "ownerUserId": "immutable-user-id",
    "timezone": "Etc/UTC",
    "assetSnapshotCreatedBefore": "2030-01-20T11:59:58Z",
    "tripReportSha256": "sha256:...",
    "suppressedMonthsSha256": "sha256:...",
    "configSha256": "sha256:...",
    "familyGroupsSha256": "sha256:..."
  },
  "plans": [
    {
      "planId": "trip:trip-001-20300115",
      "candidateRevision": "sha256:...",
      "kind": "trip",
      "proposedAlbumName": "AI draft - Family trip - 2030-01-15 - Example Country",
      "eventId": "trip-001-20300115",
      "month": null,
      "windowStart": "2030-01-15T02:00:00Z",
      "windowEndExclusive": "2030-01-18T18:00:00Z",
      "provenance": {
        "eventStatus": "closed",
        "closureReason": "confirmed-home-return",
        "windowSource": "authoritative-event-window",
        "participantType": "family",
        "participantConfidence": "high",
        "tripType": "roadtrip",
        "sourceMonths": ["2030-01"]
      },
      "candidates": {
        "count": 123,
        "assetIdsSha256": "sha256:...",
        "assetIds": ["00000000-0000-0000-0000-000000000001"]
      }
    }
  ]
}
```

`candidateRevision` is a documented canonical hash over stable plan fields and the sorted, normalized candidate-ID set. It is not a hash of PowerShell's ordinary `ConvertTo-Json` output. The full source-file hashes bind the manifest to the detector/config inputs.

For per-asset eligibility provenance, generate a sidecar record keyed by `planId + assetId` with the asset checksum (or immutable content fingerprint), `updatedAt`, capture time, media type, and reason codes such as `trip-window`, `core-face`, `family-session-context`, or `carried-from-suppressed-month`. Do not infer evidence from a filename. Mark plans that used a legacy window fallback instead of an authoritative detector window.

## Curated draft v1

The curator writes a new file and never overwrites the candidate manifest.

```json
{
  "schemaVersion": "immich-ai-album-curation/v1",
  "curationId": "curation-20300120T123000Z-49e65368",
  "generatedAt": "2030-01-20T12:30:00Z",
  "sourceManifest": {
    "manifestId": "run-20300120T120000Z-7b3b5dd4",
    "path": "album-candidates.json",
    "sha256": "sha256:..."
  },
  "curator": {
    "kind": "local-ai",
    "implementation": "New-ImmichAlbumCuration.ps1",
    "version": "1",
    "model": "local-model-id",
    "modelRevision": "immutable-model-revision",
    "promptSha256": "sha256:...",
    "policySha256": "sha256:...",
    "seed": 42
  },
  "albums": [
    {
      "planId": "trip:trip-001-20300115",
      "sourceCandidateRevision": "sha256:...",
      "disposition": "propose",
      "album": {
        "name": "AI draft - Family trip - 2030-01-15 - Example Country",
        "description": "Curated local proposal; originals unchanged."
      },
      "selection": {
        "count": 42,
        "assetIdsSha256": "sha256:...",
        "assetIds": ["00000000-0000-0000-0000-000000000001"]
      },
      "evidence": {
        "path": "album-curation-evidence.jsonl",
        "sha256": "sha256:...",
        "recordCount": 123
      },
      "reviewState": "draft"
    }
  ]
}
```

Allowed dispositions are `propose`, `skip`, and `needs-review`. A draft cannot contain an approval claim. Every selected asset ID must be a member of the exact source candidate set. The evidence sidecar contains one record per candidate, for example:

```json
{"planId":"trip:trip-001-20300115","assetId":"00000000-0000-0000-0000-000000000001","decision":"include","rank":1,"scores":{"quality":0.91,"diversity":0.82},"reasonCodes":["sharp","representative-moment"],"clusterId":"visual-cluster-7","curatorRunId":"curation-20300120T123000Z-49e65368"}
```

The evidence file may contain exclusions, but the apply command consumes only the explicit selected-ID set from the curated draft.

## Separate approval v1

The curator must not be able to approve its own output. Approval binds the exact raw bytes of the curated file and the selected-set hash for every authorized plan.

```json
{
  "schemaVersion": "immich-ai-album-approval/v1",
  "approvalId": "approval-20300120T130000Z-1d4becc0",
  "approvedAt": "2030-01-20T13:00:00Z",
  "approvedBy": "local-user",
  "curation": {
    "path": "album-curation.json",
    "sha256": "sha256:..."
  },
  "operations": [
    {
      "planId": "trip:trip-001-20300115",
      "sourceCandidateRevision": "sha256:...",
      "selectionSha256": "sha256:...",
      "action": "create-or-add",
      "allowRename": false,
      "allowAssetRemoval": false,
      "allowAlbumDeletion": false
    }
  ]
}
```

The first apply implementation should support only `create-or-add`, with all destructive flags fixed to `false`.

## Mandatory validation gates

Before curation:

- require the exact candidate schema version;
- require unique, non-empty `planId` values;
- require unique source `eventId` values and reject overlapping trip windows unless an explicit policy permits them;
- require unique, non-empty asset IDs and `candidates.count == assetIds.Count`;
- recompute candidate-set and candidate-revision hashes;
- reject malformed or non-half-open windows;
- ensure trip plans refer to closed, album-eligible events;
- keep CSV as a human summary only, never an authoritative input.

Before approval/apply:

- verify the exact source-manifest hash and every source candidate revision;
- reject duplicate curated `planId` values;
- require every selected ID to be a member of its source candidate set;
- recompute selection counts and hashes;
- reject empty `propose` selections, control characters in names, and unsupported actions;
- verify the separate approval file's exact curation hash;
- verify the target Immich server fingerprint and that every selected asset still exists and is accessible;
- reject a stale manifest by default; an override must be explicit and produce a new approval;
- optionally reject cross-plan duplicate selections, or require an explicit policy allowing them.

All manifests and sidecars are immutable run artifacts. Write each through a temporary file followed by an atomic rename; never overwrite a file currently being reviewed. A convenience `latest` pointer may be updated only after the complete run has validated successfully.

## Idempotent, non-destructive apply

Album names are presentation, not identity. Persist a mapping from `(serverFingerprint, planId)` to the returned Immich album ID and also place a deterministic management marker in the album description when supported. A safe operation ID is a hash of:

```text
serverFingerprint + planId + sourceCandidateRevision + selectionSha256 + action
```

On every run:

1. acquire a local apply lock;
2. validate candidate, curation, approval, and server identity;
3. resolve an existing album by persisted ID, then by the unique management marker;
4. if state says an album should exist but it cannot be found, stop for manual resolution rather than creating a duplicate;
5. fetch current membership and calculate `toAdd = approvedSelection - currentMembership`;
6. add only `toAdd` in bounded batches; never remove `currentMembership - approvedSelection`;
7. persist the remote album ID atomically immediately after creation and append every attempted/result operation to the journal;
8. after an uncertain network failure, re-read remote album/membership before retrying.

User-added assets and renamed albums remain untouched unless a future, separately approved operation explicitly permits those changes. No curation/apply component may delete, trash, move, or alter an original asset.

The current sequential trip `planId` is a logical key, not proof of immutable event identity: inserting an older detected event can renumber later events. If a rerun changes the key or creates a strong time/member overlap with an already managed album, stop for review instead of guessing by album name or creating a duplicate.

## Migration from current `album-plan.json`

A temporary read-only adapter may accept the current bare object/array and normalize it with `@($parsed)`, but it must immediately calculate a candidate revision and write the versioned envelope. New curation and apply code should consume only the envelope. The existing CSV can remain as a derived display artifact with additional columns for `manifestId`, `candidateRevision`, and `assetIdsSha256`.
