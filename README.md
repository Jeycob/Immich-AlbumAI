# Immich AlbumAI

Immich AlbumAI quietly watches one or more users' libraries on the same Immich server and turns photo metadata into useful shared albums. It can recognize longer trips, road trips, short day trips, and ordinary family months by looking at dates, GPS locations, and people already recognized by Immich.

Trip albums always contain the complete set of photos selected for that trip. Optional quality scoring is only for future cover, highlight, and memory suggestions; it never removes photos from an album.

AlbumAI starts in preview-only mode and never deletes original photos, videos, files, or albums.

## What it does

- notices new photos and later changes to dates, GPS locations, or recognized people;
- groups photos into trip and monthly-family plans;
- creates and updates managed Immich albums when you allow it;
- can combine several users' private assets into one shared household album;
- can also share managed albums with view-only recipients whose libraries are not scanned;
- keeps user-added album photos untouched;
- runs periodically in the background with conservative resource settings;
- writes clear activity and error messages to its log.

The first scan reads the whole library and therefore takes the longest. Later scans are incremental, with a regular full check so corrections made in Immich are not missed.

Independent trip summaries use two workers by default. In the Home Assistant configuration you can set `runtime.planning_workers` from `1` (most gentle) to `3` (more concurrency); this is not a CPU-percentage limit. The trip detector and album planner report progress in the log about every 30 seconds.

## Choose how to run it

| Option | Best for |
| --- | --- |
| **Home Assistant OS app** | The easiest always-on setup. Recommended for most users. Currently supports `amd64`. |
| **Docker Compose** | Advanced users who want to run the controller on another Docker host. |

AlbumAI itself does not need a GPU or a separate AI server. If you use Immich Remote Machine Learning on an RTX computer, keep configuring it in Immich; AlbumAI simply uses the person information that Immich produces.

## Home Assistant quick start

You need Home Assistant OS on an `amd64` machine, Immich v3 reachable from that machine, and an Immich API key for the primary account. Each additional private library you want to include needs its own user API key.

1. In Home Assistant, open **Settings > Apps > App store**.
2. Open **Repositories** and add:

   ```text
   https://github.com/Jeycob/Immich-AlbumAI
   ```

3. Install **Immich AlbumAI**.
4. In its **Configuration** tab, enter:
   - the Immich address, including `/api`, for example `http://192.168.1.20:2283/api`;
   - the primary account's Immich API key with only the permissions needed for your chosen mode;
   - optional named entries under `additional_accounts`, each with that user's own API key;
   - your home country and any extra home cities;
   - family names exactly as they appear under **People** in Immich.
5. Leave `albums.mode` set to `dry-run`, save, and start the app.
6. Watch the **Log** tab and open the app status page after the first planning cycle finishes.

Review the proposed work before enabling changes. Once the plans look correct, switch to `add-only`. Use `managed-sync` only after you understand its removal rules and have backed up the app state.

The primary account owns every managed album. A user configured under `additional_accounts` is automatically shared into the same album as an editor, then contributes assets from their own private library with their own API key. This creates one combined household album instead of separate copies. Use `albums.share_with_user_ids` only for extra recipients whose private libraries should not be scanned.

The app stores its scan history and ownership records in its private `/data` directory. Include the app in Home Assistant backups, especially before enabling `managed-sync`.

See the [full Home Assistant app guide](immich_albumai/DOCS.md) for every setting, API permission guidance, migration steps, and troubleshooting.

## Safety modes

| Mode | What happens in Immich |
| --- | --- |
| `disabled` | Scanning and status remain available, but album planning and synchronization are disabled. |
| `dry-run` | Album changes are calculated and logged, but Immich is not changed. This is the default. |
| `add-only` | AlbumAI can create its managed albums and add missing photos. It never removes album membership. |
| `managed-sync` | AlbumAI can also remove outdated membership that it previously added and recorded, within configured safety limits. |

In every mode:

- original photos, videos, and files are never changed, moved, trashed, or deleted;
- albums are never deleted;
- photos that you manually add to an album are preserved;
- quality scores never decide which photos belong to a trip album.

Do not run two write-enabled AlbumAI controllers against the same primary or contributor accounts. During a migration, keep both in `dry-run`, stop the old controller, and only then enable writes on the new one.

## Merged household albums and sharing

The account in `immich.api_key` is the primary account and owns every managed album. Add another account only when its private library should take part in the same trip and monthly plans:

```yaml
immich:
  api_key: <primary account API key>
additional_accounts:
  - name: Laura
    api_key: <Laura's API key>
  - name: Jakub
    api_key: <Jakub's API key>
```

AlbumAI scans each configured account separately, builds one combined plan, shares the primary account's album with every contributor as an editor, and uses each contributor's own key to add that user's private assets. The result is one shared album visible to all contributors, not one copy per user. Every account must belong to the same Immich server and must have a distinct API key.

Only exact duplicates with the same Immich checksum are collapsed when account snapshots are combined. The first configured copy is kept. Edited photos, recompressed exports, and merely similar shots remain separate assets, so this is not quality filtering.

If a contributor is already attached to an existing managed album as a viewer, change that user's role to **Editor** in Immich. AlbumAI deliberately does not change existing roles automatically and will not merge that user's assets into the album until the role is sufficient.

API keys are written to separate protected runtime files. They are not included in generated service configuration summaries or application logs.

You can still share every managed album with people whose libraries should not contribute. Add those users' Immich UUIDs under `albums.share_with_user_ids`:

```yaml
albums:
  share_with_user_ids:
    - 11111111-1111-4111-8111-111111111111
  shared_user_role: viewer
```

This recipient-only sharing is deliberately add-only. AlbumAI adds a configured recipient when needed, but removing a UUID from the configuration does not revoke existing access, and AlbumAI does not change an existing recipient's role. Use Immich itself for revocation or role changes.

Do not include the API-key owner's UUID in `share_with_user_ids`; the owner already has access. The advanced Docker JSON configuration uses the equivalent camel-case keys `shareWithUserIds` and `sharedUserRole`.

`viewer` is the safest default for a recipient-only share. An `editor` can add photos manually; AlbumAI treats those additions as user-added and preserves them. Adding a UUID here does not scan that person's library—use `additional_accounts` for that. See the [app guide](immich_albumai/DOCS.md#merged-household-albums) for setup and permission details.

## How album planning works

AlbumAI reads dates, locations, and recognized people from Immich. It uses that information to separate normal home life from travel, split independent journeys, decide whether a trip was a family trip, and build a complete album plan. Ordinary one-day outings can stay in a monthly album, while longer family travel can get its own album.

Monthly names reflect the distinct configured `family.core` people found in the album candidates: two or more use `Family - YYYY-MM`, while exactly one uses `<Person> - YYYY-MM`. During the naming upgrade, AlbumAI renames only controller-managed albums whose current title still exactly matches the old generated `AI draft - ` title; manually customized album names are preserved. That one-time migration needs the Immich `album.update` API-key permission in a write-enabled mode.

When photos are added later, or when you correct a photo's date, GPS location, or people in Immich, a later scan rebuilds the affected plans. AlbumAI does not rely on filename-specific exceptions.

The controller keeps a small local database so it knows which albums and memberships it owns. It never takes over an existing album just because the album has the same name.

## Docker Compose (advanced)

Clone the repository and create private configuration files:

```powershell
git clone git@github.com:Jeycob/Immich-AlbumAI.git
Set-Location .\Immich-AlbumAI

New-Item -ItemType Directory -Path .\private -Force | Out-Null
Copy-Item .\config\service.example.json .\private\service.json
Copy-Item .\config\event-engine.example.json .\private\event-engine.json
Copy-Item .\config\family-groups.example.json .\private\family-groups.json

$apiKey = Read-Host 'Immich API key'
Set-Content -LiteralPath .\private\immich-api-key.txt -Value $apiKey -NoNewline
Remove-Variable apiKey
```

Edit the three JSON files for your Immich address, home locations, and family names. Keep `albums.mode` as `dry-run`. For each additional account, create another Docker secret, mount it under `/run/secrets`, and add its label and file path to `immich.additionalAccounts`:

```json
"additionalAccounts": [
  {
    "name": "Laura",
    "apiKeyFile": "/run/secrets/immich_api_key_laura"
  }
]
```

For example, add the matching secret to `compose.example.yaml` and keep its source file private:

```yaml
services:
  albumai-controller:
    secrets:
      - immich_api_key
      - immich_api_key_laura

secrets:
  immich_api_key_laura:
    file: ./private/immich-api-key-laura.txt
```

Then start the controller:

```powershell
docker compose -f .\compose.example.yaml up -d --build
docker compose -f .\compose.example.yaml logs -f albumai-controller
```

The local status page is available at `http://127.0.0.1:8090/status`. Private configuration, API keys, generated data, and preview caches must never be committed to Git.

## Optional quality review

The separate quality curator can score local previews and prepare suggestions for covers, highlights, or future memories. It can use an NVIDIA GPU or run more slowly on a CPU.

This component is intentionally separate from the always-on controller and is not included in the first Home Assistant app release. Its output is advisory: it does not add or remove album members and does not touch originals.

See the [quality curation contract](docs/curation-contract.md) for details.

## Privacy and backups

AlbumAI works with sensitive metadata such as filenames, dates, locations, and recognized people. Protect the API key, controller data directory, Home Assistant backups, reports, and any downloaded previews as carefully as the original photo library.

Use least-privileged Immich API keys for the selected safety mode. Album deletion and original-asset mutation permissions are not required.

## Current limits

- The Home Assistant app currently supports `amd64` only.
- The app expects Immich v3 and an API URL ending in `/api`.
- One primary account owns the managed albums; every additional private library requires a distinct API key for a user on the same Immich server.
- A contributor already shared as a viewer must be changed to editor in Immich before that user's assets can be merged.
- The optional quality curator is a separate local workflow.
- AlbumAI cannot recover originals; keep an independent backup of both Immich media and its database.

## License notice

This repository does not currently declare a project license. Do not assume permission for redistribution or commercial use.

The optional quality image uses `pyiqa==0.1.16`, which is distributed under the PolyForm Noncommercial License 1.0.0. Review that license before any commercial or production use of the quality workflow.

## More documentation

- [Home Assistant app guide](immich_albumai/DOCS.md)
- [Architecture](docs/architecture.md)
- [Security model](docs/security.md)
- [Quality curation contract](docs/curation-contract.md)
- [Home Assistant app changelog](immich_albumai/CHANGELOG.md)
