# Contract for album membership and advisory recommendations

Status: version 2 design contract. This file does not authorize or perform any Immich mutation.

## Non-negotiable membership invariant

Every trip album contains the complete authoritative trip candidate set. Quality scores, visual clusters, burst logic, preview failures, quotas, and recommendation eligibility never add or remove album members.

The planner is the only component that defines membership. The quality component may produce optional cover, highlight, and future-memory recommendations, but its output is never a membership source. A recommendation run may be absent, partial, failed, or disabled without changing membership.

## Pipeline boundary

Keep these artifacts and commands separate:

1. `album-candidates.json` -- deterministic version 2 candidate and authoritative membership manifest.
2. `album-recommendations.json` plus `album-recommendation-evidence.jsonl` -- optional AI/rule-generated advice.
3. `album-approval.json` -- separate human approval bound to the exact membership hash.
4. `album-apply-state.json` plus append-only `album-apply-journal.jsonl` -- future remote reconciliation state and audit log.

The candidate generator and recommendation component must never expose an `-Apply` switch. A future apply command must default to dry-run and require both an explicit `-Apply` switch and a valid, separate version 2 approval artifact.

## Candidate manifest v2

The planner currently emits bare plans in `album-plan.json`, and each bare plan includes explicit `albumMembership`. At recommendation-run startup, the curator's read-only legacy adapter validates the requested plans and writes the normalized `immich-ai-album-candidates/v2` manifest. Its `plans` field is always an array, including for zero or one plan.

```json
{
  "schemaVersion": "immich-ai-album-candidates/v2",
  "manifestId": "candidate-7b3b5dd449e653681234",
  "generatedAt": "2030-01-20T12:00:00Z",
  "generator": {
    "name": "quality-curator legacy adapter",
    "version": "0.2.0"
  },
  "source": {
    "path": "/workspace/album-plan.json",
    "format": "legacy-array",
    "sha256": "sha256:..."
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
        "participantType": "family",
        "tripType": "roadtrip",
        "sourceMonths": ["2030-01"],
        "sourceDays": ["2030-01-15", "2030-01-16", "2030-01-17", "2030-01-18"],
        "familyFaceAssetCount": 80,
        "carriedCandidateCount": 0
      },
      "candidates": {
        "count": 123,
        "assetIdsSha256": "sha256:...",
        "assetIds": ["00000000-0000-0000-0000-000000000001"]
      },
      "albumMembership": {
        "policy": "all-trip-candidates",
        "qualityFilteringAllowed": false,
        "count": 123,
        "assetIdsSha256": "sha256:...",
        "assetIds": ["00000000-0000-0000-0000-000000000001"]
      }
    }
  ]
}
```

For every `trip` plan:

- `albumMembership.policy` must equal `all-trip-candidates`;
- `albumMembership.assetIds` must be set-equal to `candidates.assetIds`;
- both counts and hashes must match;
- no quality or recommendation field may participate in either set.

For every `monthly-family` plan, the policy is `all-planner-candidates`, and membership is set-equal to every candidate admitted by the monthly planner. The same count and hash rules apply.

`candidateRevision` is a canonical hash over `planId`, `kind`, `eventId`, `month`, the normalized window, sorted candidate IDs, and membership policy. It is not a hash of ordinary PowerShell `ConvertTo-Json` output. Candidate and membership hashes bind the exact sorted ID sets separately. Model names, model weights, scores, quality configuration, clusters, quotas, and recommendations are deliberately excluded so they cannot change membership.

Per-asset eligibility provenance may use a sidecar keyed by `planId + assetId`. It should record the asset checksum or immutable content fingerprint, `updatedAt`, capture time, media type, and planner reason codes such as `trip-window`, `core-face`, `family-session-context`, or `carried-from-suppressed-month`. Do not infer eligibility from a filename.

## Quality recommendation configuration v2

The quality schema is `immich-quality-curator-config/v2`. It controls analysis and recommendation counts only. The complete production shape is:

```json
{
  "schemaVersion": "immich-quality-curator-config/v2",
  "previewSize": "preview",
  "editedPreview": true,
  "models": ["musiq-spaq", "musiq-ava"],
  "weights": {
    "musiq-spaq": 0.5,
    "musiq-ava": 0.25,
    "sharpness": 0.1,
    "exposure": 0.07,
    "resolution": 0.05,
    "people": 0.03
  },
  "highlights": {
    "trip": {
      "minimum": 24,
      "maximum": 120,
      "perSourceDay": 8
    },
    "monthly-family": {
      "minimum": 24,
      "maximum": 80,
      "perSourceDay": 3
    },
    "maximumPerBurst": 1,
    "diversityPenalty": 0.18,
    "favoriteBonus": 0.2,
    "videoBonus": 0.04
  },
  "burst": {
    "maximumGapSeconds": 90,
    "maximumSpanSeconds": 180,
    "maximumPHashDistance": 12
  },
  "network": {
    "pageSize": 1000,
    "downloadWorkers": 8,
    "timeoutSeconds": 120,
    "maximumPreviewBytes": 52428800
  }
}
```

Terms such as minimum, maximum, quota, duplicate, hard failure, and burst representative refer only to recommendations. Changing any version 2 quality setting must leave the candidate revision and membership hash unchanged.

## Advisory recommendation artifact v2

The quality component writes a new artifact and never overwrites the candidate manifest. The authoritative schema is `immich-ai-album-recommendations/v2`.

```json
{
  "schemaVersion": "immich-ai-album-recommendations/v2",
  "recommendationId": "recommendation-20300120T123000Z-49e65368",
  "generatedAt": "2030-01-20T12:30:00Z",
  "advisoryOnly": true,
  "affectsAlbumMembership": false,
  "sourceManifest": {
    "manifestId": "candidate-7b3b5dd449e653681234",
    "path": "album-candidates.json",
    "sha256": "sha256:...",
    "immichMetadataSnapshotCreatedBefore": "2030-01-20T12:29:58Z",
    "serverUrlSha256": "sha256:..."
  },
  "curator": {
    "kind": "local-ai",
    "implementation": "curate.py",
    "version": "0.2.0",
    "configSha256": "sha256:...",
    "models": {
      "mockModels": false,
      "pyiqa": "0.1.16",
      "torch": "example-version",
      "cudaRuntime": "example-version",
      "gpu": "example-device",
      "models": {
        "musiq-spaq": {"lowerBetter": false},
        "musiq-ava": {"lowerBetter": false}
      }
    },
    "device": "cuda",
    "host": {
      "platform": "recorded-platform",
      "python": "recorded-version"
    },
    "inputMedia": {
      "kind": "Immich thumbnail",
      "size": "preview",
      "edited": true,
      "originalsInspected": false
    }
  },
  "safety": {
    "immichMutationsPerformed": false,
    "originalsChanged": false,
    "applySupported": false,
    "qualityAffectsAlbumMembership": false
  },
  "albums": [
    {
      "planId": "trip:trip-001-20300115",
      "sourceCandidateRevision": "sha256:...",
      "recommendationStatus": "ready",
      "album": {
        "name": "AI draft - Family trip - 2030-01-15 - Example Country",
        "description": "Complete planner membership; quality recommendations are advisory only."
      },
      "albumMembership": {
        "policy": "all-trip-candidates",
        "qualityFilteringAllowed": false,
        "count": 123,
        "assetIdsSha256": "sha256:...",
        "assetIds": ["00000000-0000-0000-0000-000000000001"]
      },
      "qualityHighlights": {
        "advisoryOnly": true,
        "affectsAlbumMembership": false,
        "purposes": ["future-memory", "cover-candidate"],
        "count": 24,
        "targetCount": 24,
        "assetIdsSha256": "sha256:...",
        "assetIds": ["00000000-0000-0000-0000-000000000001"]
      },
      "evidence": {
        "path": "album-recommendation-evidence.jsonl",
        "sha256": "sha256:...",
        "recordCount": 123
      },
      "diagnostics": {
        "candidateCount": 123,
        "sourceDayCount": 4,
        "burstClusterCount": 80,
        "scoringErrorCount": 0
      },
      "reviewState": "draft"
    }
  ]
}
```

Every quality-highlight ID must be a member of the exact source membership set. An empty highlight list is valid. `recommendationStatus` may report that review is needed, but no status can modify membership. The ranked `qualityHighlights` pool supplies optional future-memory and cover candidates; it does not authorize either operation.

The evidence sidecar contains one record per album member. It reports `albumMember: true` plus an advisory `qualityRecommendation`, not inclusion or exclusion from the album:

```json
{"recommendationRunId":"recommendation-20300120T123000Z-49e65368","planId":"trip:trip-001-20300115","assetId":"00000000-0000-0000-0000-000000000001","assetChecksum":"example-checksum","mediaType":"IMAGE","captureTime":"2030-01-15T10:00:00Z","originalFileName":"example.jpg","albumMember":true,"qualityRecommendation":"highlight","rank":1,"clusterId":"visual-cluster-7","clusterSize":3,"rawScores":{"musiq-spaq":80.0,"musiq-ava":7.5,"sharpness":100.0,"exposure":0.9,"entropy":6.0,"resolutionMegapixels":12.0},"normalizedScores":{"musiq-spaq":0.9,"musiq-ava":0.85},"combinedScore":0.91,"people":[],"corePeople":[],"reasonCodes":["sharp","representative-moment"],"errors":[]}
```

Do not use `selection`, `selectedAssetIds`, `include`, `exclude`, or `rejected` as album-membership terms in recommendation artifacts. A low score, duplicate cluster, hard preview failure, or lack of a recommendation role never means removal from the album.

## Separate approval v2

The recommendation component cannot approve its own output. Membership approval binds the exact candidate manifest and membership hash. Recommendations are optional and are not required for membership approval.

```json
{
  "schemaVersion": "immich-ai-album-approval/v2",
  "approvalId": "approval-20300120T130000Z-1d4becc0",
  "approvedAt": "2030-01-20T13:00:00Z",
  "approvedBy": "local-user",
  "candidateManifest": {
    "path": "album-candidates.json",
    "sha256": "sha256:..."
  },
  "membershipOperations": [
    {
      "planId": "trip:trip-001-20300115",
      "sourceCandidateRevision": "sha256:...",
      "membershipSha256": "sha256:...",
      "action": "create-or-add",
      "allowAssetRemoval": false,
      "allowAlbumDeletion": false
    }
  ],
  "presentationOperations": []
}
```

The first apply implementation should support only membership `create-or-add`, with all destructive flags fixed to `false`. A future `set-cover` action must be a separate, explicitly approved presentation operation bound to the exact recommendation artifact and to an asset in approved membership. Future-memory suggestions remain advisory unless a separately designed operation is approved.

## Mandatory validation gates

Before recommendation analysis:

- require exactly `immich-ai-album-candidates/v2`;
- require unique, non-empty `planId` values;
- require unique source `eventId` values and reject overlapping trip windows unless an explicit planner policy permits them;
- require unique, non-empty candidate and membership asset IDs;
- require counts and hashes to match their ID arrays;
- require exact candidate-to-membership set equality;
- require `all-trip-candidates` for trip plans and `all-planner-candidates` for monthly-family plans;
- reject malformed or non-half-open windows;
- ensure trip plans refer to closed, album-eligible events;
- keep CSV as a human summary only, never an authoritative input.

Before approval or apply:

- require exactly version 2 candidate and approval schemas;
- verify the exact candidate-manifest hash, candidate revision, and membership hash;
- reject duplicate approved `planId` values;
- reject any trip whose approved membership differs from its complete candidate set;
- verify that every membership asset still exists and is accessible;
- reject a stale manifest by default; an override requires a new manifest and approval;
- treat recommendation artifacts as optional input only;
- if recommendations are present, require their source membership hash to match and every recommended ID to be a membership subset;
- verify a separately approved cover operation without changing membership;
- reject every legacy version 1 selection or curation artifact for apply.

All manifests and sidecars are immutable run artifacts. Write each through a temporary file followed by an atomic rename. Never overwrite a file under review. A convenience `latest` pointer may be updated only after the complete run validates successfully.

## Idempotent, non-destructive apply

Album names are presentation, not identity. Persist a mapping from `(serverFingerprint, planId)` to the returned Immich album ID and place a deterministic management marker in the album description when supported. A safe membership operation ID is a hash of:

```text
serverFingerprint + planId + sourceCandidateRevision + membershipSha256 + action
```

On every run:

1. acquire a local apply lock;
2. validate the version 2 candidate manifest, approval, and target server identity;
3. resolve an existing album by persisted ID, then by its unique management marker;
4. if state says an album should exist but it cannot be found, stop for manual resolution rather than creating a duplicate;
5. fetch current membership and calculate `toAdd = approvedMembership - currentMembership`;
6. add only `toAdd` in bounded batches; never remove `currentMembership - approvedMembership`;
7. persist the remote album ID atomically immediately after creation and append every attempted/result operation to the journal;
8. after an uncertain network failure, re-read remote album and membership before retrying.

Quality scores and recommendations do not appear in the membership calculation. User-added assets and renamed albums remain untouched. No component may delete, trash, move, or alter an original asset.

The current sequential trip `planId` is a logical key, not proof of immutable event identity. If a rerun changes the key or creates a strong time/member overlap with an already managed album, stop for review instead of guessing by name or creating a duplicate.

## Legacy version 1 migration

Version 1 curation artifacts modeled a quality-selected subset as future album membership. That semantic is incompatible with this contract.

- A read-only migration tool may inspect a legacy bare `album-plan.json` and generate a new version 2 candidate manifest only after proving that the complete authoritative candidate set is available.
- Legacy `album-curation.json`, `selection.assetIds`, `selectedAssetIds`, and selection hashes may be retained for historical review only.
- A future apply command must reject all version 1 candidate, curation, approval, state, and journal artifacts. It must not reinterpret a selected subset as complete membership.
- Operators must regenerate version 2 membership and create a new version 2 approval before any apply operation.
