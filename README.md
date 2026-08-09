# Immich AlbumAI

Immich AlbumAI quietly watches your Immich library and turns photo metadata into useful albums. It can recognize longer trips, road trips, short day trips, and ordinary family months by looking at dates, GPS locations, and people already recognized by Immich.

Trip albums always contain the complete set of photos selected for that trip. Optional quality scoring is only for future cover, highlight, and memory suggestions; it never removes photos from an album.

AlbumAI starts in preview-only mode and never deletes original photos, videos, files, or albums.

## What it does

- notices new photos and later changes to dates, GPS locations, or recognized people;
- groups photos into trip and monthly-family plans;
- creates and updates managed Immich albums when you allow it;
- can share those same managed albums with other Immich users;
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

You need Home Assistant OS on an `amd64` machine, Immich v3 reachable from that machine, and an Immich API key.

1. In Home Assistant, open **Settings > Apps > App store**.
2. Open **Repositories** and add:

   ```text
   https://github.com/Jeycob/Immich-AlbumAI
   ```

3. Install **Immich AlbumAI**.
4. In its **Configuration** tab, enter:
   - the Immich address, including `/api`, for example `http://192.168.1.20:2283/api`;
   - an Immich API key with only the permissions needed for your chosen mode;
   - your home country and any extra home cities;
   - family names exactly as they appear under **People** in Immich.
5. Leave `albums.mode` set to `dry-run`, save, and start the app.
6. Watch the **Log** tab and open the app status page after the first planning cycle finishes.

Review the proposed work before enabling changes. Once the plans look correct, switch to `add-only`. Use `managed-sync` only after you understand its removal rules and have backed up the app state.

To make every managed album visible to other Immich users, add their Immich UUIDs to `albums.share_with_user_ids` (but do not add the API-key owner's own UUID). The default `albums.shared_user_role` is `viewer`; choose `editor` only when recipients should be able to add their own photos. Write-enabled modes need the Immich `albumUser.create` API permission when recipients are configured.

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

Do not run two write-enabled AlbumAI controllers against the same Immich user. During a migration, keep both in `dry-run`, stop the old controller, and only then enable writes on the new one.

## Sharing albums with other Immich users

One API key owns and plans one Immich user's library. AlbumAI can share each managed album with multiple recipients, so everyone sees the same album rather than separate copies:

```yaml
albums:
  share_with_user_ids:
    - 11111111-1111-4111-8111-111111111111
  shared_user_role: viewer
```

Sharing is deliberately add-only. AlbumAI adds a configured recipient when needed, but removing a UUID from the configuration does not revoke existing access, and AlbumAI does not change an existing recipient's role. Use Immich itself for revocation or role changes.

Do not include the API-key owner's UUID in `share_with_user_ids`; the owner already has access. The advanced Docker JSON configuration uses the equivalent camel-case keys `shareWithUserIds` and `sharedUserRole`.

`viewer` is the safest default. An `editor` can add photos to the shared album; AlbumAI treats those additions as user-added and preserves them. A recipient does not receive a private owned copy, and their personal library is not scanned or merged into the plan. See the [app guide](immich_albumai/DOCS.md#sharing-managed-albums) for the UUID lookup command and full permission details.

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

Edit the three JSON files for your Immich address, home locations, and family names. Keep `albums.mode` as `dry-run`, then start the controller:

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

Use the least-privileged Immich API key for the selected safety mode. Album deletion and original-asset mutation permissions are not required.

## Current limits

- The Home Assistant app currently supports `amd64` only.
- The app expects Immich v3 and an API URL ending in `/api`.
- One configured API key scans one owner's library; configured recipients receive the same shared albums, not separately owned private copies.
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
