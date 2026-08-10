# Immich AlbumAI

Immich AlbumAI watches your Immich library and builds useful trip and family albums from dates, GPS locations, and faces already recognized by Immich.

It can combine the private libraries of several people into one shared household album. One person owns the album, and every other configured person adds their own photos with their own Immich API key.

AlbumAI starts in preview mode. It never deletes original photos, videos, files, or albums.

## What it does

- Finds holidays, road trips, short outings, and normal family months.
- Creates one complete album for each detected trip. Quality scores never remove photos from a trip album.
- Notices new uploads and later corrections to dates, GPS locations, or recognized faces.
- Can merge photos from several Immich users into the same shared album.
- Preserves photos that you add to an album yourself.
- Runs quietly in the background and reports its work in the Home Assistant log.

AlbumAI does not need a GPU. It uses face information that Immich has already produced. Immich Remote Machine Learning can still run on another computer, but that is configured in Immich, not in AlbumAI.

## The three kinds of people in the configuration

These are easy to confuse, so decide which group a person belongs to before setup.

### Primary Immich account

The API key in `immich.api_key` belongs to the primary account. This account owns every album created by AlbumAI.

The primary account is already included. **Do not add it again under `additional_accounts`.**

### Additional Immich accounts

Add a person under `additional_accounts` when AlbumAI should scan that person's private library and merge their photos into the household albums.

Each additional user needs a separate API key. Sign in to Immich as that exact user, open their API-key settings, and create the key there. An administrator's key cannot read another user's private library.

AlbumAI automatically shares managed albums with these users as editors. If an existing managed album already shares with one of them as a viewer, change that user to **Editor** in Immich before retrying.

### Recognized family faces

Names under `family.core` are names from Immich's **People** page. They are recognized faces used to understand whether photos show one family member or several family members.

They are not Immich login accounts, email addresses, or API-key users. Enter each name exactly as Immich displays it.

## Create the API keys in Immich

Choose the person who should own the albums. This is the primary account.

1. Sign in to Immich as the primary user.
2. Open the user menu, then **Account Settings > API Keys**.
3. Create a key named `AlbumAI Primary` and save it somewhere private.
4. Sign out. For each additional library, sign in as that user and create a separate key, for example `AlbumAI Sam`.

Using a private browser window helps prevent creating every key under the same account by mistake. Never paste API keys into an issue, chat, command history, or public file.

The same person can be both an Immich account and a recognized face, but those are two separate settings. The account decides which private library is scanned; the face name helps AlbumAI understand who appears in photos.

## Home Assistant installation

You need:

- Home Assistant OS on an `amd64` computer;
- Immich v3 reachable from Home Assistant;
- an Immich API URL ending in `/api`;
- an API key for the primary Immich user;
- one more API key for every additional private library you want to include.

Install the app:

1. Open **Settings > Apps > App store** in Home Assistant.
2. Open **Repositories** and add:

   ```text
   https://github.com/Jeycob/Immich-AlbumAI
   ```

3. Install **Immich AlbumAI**.
4. Open its **Configuration** tab.

A small example configuration looks like this:

```yaml
immich:
  api_url: http://192.168.1.20:2283/api
  api_key: <primary user's API key>

additional_accounts:
  - name: Second user
    api_key: <API key created while signed in as that user>

albums:
  mode: dry-run
  share_with_user_ids: []
  shared_user_role: viewer

family:
  core:
    - Alex
    - Sam

home:
  countries:
    - Czech Republic
  city_exceptions:
    - Poland|Example City
```

Use your real values. `name` under `additional_accounts` is only a friendly label for logs. The API key decides which Immich user is actually scanned.

Keep private family names, home locations, and keys in your Home Assistant configuration. Do not post them in public issues.

## API-key permissions

Give every key only the permissions it needs. Immich may show friendly labels in the web interface; the API permission names are included here for clarity.

Every key needs:

- user read (`user.read`), so AlbumAI can identify which account owns the key;
- asset read (`asset.read`), for dates, GPS data, checksums, and recognized faces.

The primary key also needs album read (`album.read`). Additional-account keys do not need album read because they only scan their own assets and, in write-enabled modes, add those assets to an album already shared with them.

For a write-enabled mode, also grant:

- primary key: album create (`album.create`) and album-asset create (`albumAsset.create`);
- additional-account key: album-asset create (`albumAsset.create`) for that user's own photos;
- primary key with contributors or viewer-only recipients: album-user create (`albumUser.create`);
- primary key in `managed-sync`: album-asset delete (`albumAsset.delete`). This removes membership from an album, not the original asset.

AlbumAI does not need permission to delete albums or change, move, trash, restore, or delete original assets.

Older AlbumAI versions used album names beginning with `AI draft - `. If those managed albums still need their one-time automatic rename, the primary key also needs `album.update` until the migration is complete.

## Common account setup errors

- `additional_accounts contains a duplicate API key`: the same key text was entered twice.
- `authenticates as a user that is already configured`: two different keys belong to the same Immich user. The usual cause is adding the primary user again under `additional_accounts`.
- `GET /users/me failed with HTTP 403`: that key is missing user read (`user.read`).

The account count in the startup log includes the primary account. For one primary user and one additional user, `immichAccountCount` should be `2`.

## Start safely

Use the modes in this order:

1. `dry-run`: AlbumAI scans and plans, but changes nothing in Immich. Check the log and proposed albums first.
2. `add-only`: AlbumAI may create managed albums and add missing photos, but it does not remove album membership.
3. `managed-sync`: AlbumAI may also remove outdated membership that it previously added and recorded. Safety limits still apply.

Do not jump directly to `managed-sync`. Back up the AlbumAI app data and review at least one complete planning run first.

The app never deletes an album or an original file in any mode. In `managed-sync`, it can remove a photo only from a managed album, only when AlbumAI previously recorded that membership as its own, and only within the configured count and percentage limits. Photos added manually by a person are preserved.

Do not run two write-enabled AlbumAI controllers with the same primary or additional accounts. During a move, keep both controllers in `dry-run`, stop the old one, and then enable writes on the new one.

## How the shared household album works

AlbumAI scans every configured account separately and keeps their state separate. It then builds one combined plan:

1. The primary account creates and owns the album.
2. Each additional account is added as an editor.
3. The primary key adds the primary user's photos.
4. Each additional user's key adds that user's private photos to the same album.

The result is one album shared across the household, not a separate copy for every user. Originals stay in their original accounts and are not copied or moved.

When two accounts contain the exact same file with the same non-empty Immich checksum, AlbumAI keeps the first configured copy in the plan. Edited versions, recompressed files, and merely similar photos remain separate. This is exact duplicate protection, not quality filtering.

## Viewer-only recipients

Use `albums.share_with_user_ids` only for people who should see the managed albums but whose private libraries should not be scanned.

```yaml
albums:
  share_with_user_ids:
    - 11111111-1111-4111-8111-111111111111
  shared_user_role: viewer
```

Keep `shared_user_role` set to `viewer` for this list. To include someone's private photos automatically, give that person their own entry under `additional_accounts` instead.

Do not add the primary user's UUID to `share_with_user_ids`; the owner already has access. Removing a UUID from the configuration does not revoke access that was already granted. Remove sharing manually in Immich when needed.

The [full Home Assistant guide](immich_albumai/DOCS.md#recipient-only-sharing) includes a PowerShell command for finding Immich user UUIDs.

## Faces, trips, and monthly albums

AlbumAI uses capture time, GPS history, recognized faces, and media provenance to find coherent events. It does not rely on filename-specific exceptions.

Normal one-day outings can stay in a monthly album. Longer travel can receive its own album. A qualifying family trip can replace that month's normal family album, and non-trip candidates can be carried into the next suitable month.

Monthly names depend on distinct `family.core` faces found in the candidates:

- two or more configured family faces: `Family - YYYY-MM`;
- exactly one configured family face: `<Person> - YYYY-MM`.

Correct a wrong date, GPS point, or face in Immich. A later full scan will rebuild the affected plans.

## Timing and computer load

The first run reads the whole library and takes the longest. Later checks are incremental, with a regular full scan so metadata corrections are not missed.

Planning waits for uploads to become quiet before it starts. The default delay prevents every phone upload from starting another large calculation. Progress is written to the log while planning runs.

Useful settings are:

- `scheduler.poll_interval_minutes`: how often AlbumAI checks for changes;
- `scheduler.debounce_minutes`: quiet time before planning;
- `scheduler.maximum_debounce_minutes`: longest planning may be postponed while uploads continue;
- `immich.page_delay_milliseconds`: pause between Immich API pages;
- `runtime.planning_workers`: `1` is gentlest, `2` is the default, and `3` is faster but uses more CPU;
- `runtime.nice_level`: a larger value gives other Home Assistant apps more CPU priority.

`planning_workers` is not a CPU percentage limit. On a four-core Home Assistant computer, `2` is a sensible starting value.

## Logs, status, and backups

The Home Assistant **Log** tab shows scans, planning progress, album changes, retries, and errors. API keys are stored in separate protected runtime files and are never printed in logs or generated configuration summaries.

Use **Open Web UI** for the read-only status page. It shows whether the service is healthy and when scans, planning, and reconciliation last ran.

The app keeps its database, plans, and ownership records in its private `/data` directory. Include the app in Home Assistant backups, especially before enabling `managed-sync`. A Home Assistant backup still contains sensitive app options, so encrypt and protect it.

After restoring an old backup, return to `dry-run` and review the next reconciliation before enabling writes again.

## Docker Compose for advanced users

Home Assistant is the easiest setup. Docker Compose is available when you want to run the controller on another Docker host.

In PowerShell:

```powershell
git clone git@github.com:Jeycob/Immich-AlbumAI.git
Set-Location .\Immich-AlbumAI

New-Item -ItemType Directory -Path .\private -Force | Out-Null
Copy-Item .\config\service.example.json .\private\service.json
Copy-Item .\config\event-engine.example.json .\private\event-engine.json
Copy-Item .\config\family-groups.example.json .\private\family-groups.json

$apiKey = Read-Host 'Primary Immich API key'
Set-Content -LiteralPath .\private\immich-api-key.txt -Value $apiKey -NoNewline
Remove-Variable apiKey
```

Edit the three private JSON files. Keep `albums.mode` as `dry-run`.

For another user, create another private key file:

```powershell
$apiKey = Read-Host 'Additional user Immich API key'
Set-Content -LiteralPath .\private\immich-api-key-second-user.txt -Value $apiKey -NoNewline
Remove-Variable apiKey
```

Add its Docker secret to `compose.example.yaml`:

```yaml
services:
  albumai-controller:
    secrets:
      - immich_api_key
      - immich_api_key_second_user

secrets:
  immich_api_key_second_user:
    file: ./private/immich-api-key-second-user.txt
```

Then point `private/service.json` at that secret. Docker JSON uses camel-case names:

```json
"additionalAccounts": [
  {
    "name": "Second user",
    "apiKeyFile": "/run/secrets/immich_api_key_second_user"
  }
]
```

Start the controller:

```powershell
docker compose -f .\compose.example.yaml config
docker compose -f .\compose.example.yaml up -d --build
docker compose -f .\compose.example.yaml logs -f albumai-controller
```

The Docker status page is available at `http://127.0.0.1:8090/status`.

Never commit `private/`, API keys, generated state, reports containing personal metadata, or downloaded previews.

## Development

Run the service tests from the repository root:

```powershell
py -3 -m unittest discover -s tests/service -v
```

Validate the example Compose file before starting it:

```powershell
docker compose -f .\compose.example.yaml config --quiet
```

The project also has GitHub Actions for the Python service tests, Home Assistant app linter, container build, secret-leak checks, and smoke tests.

## Optional quality review

The separate quality curator can score local previews and suggest future covers, highlights, or memories. It can use an NVIDIA GPU or run more slowly on a CPU.

It is not part of the always-on Home Assistant app. Its results are advisory and never add or remove album members or change originals. See the [quality curation contract](docs/curation-contract.md).

The quality image uses `pyiqa==0.1.16`, which is distributed under the PolyForm Noncommercial License 1.0.0. Review that license before commercial or production use.

## Current limits

- The Home Assistant app currently supports `amd64` only.
- Immich v3 and an API URL ending in `/api` are required.
- All primary and additional accounts must belong to the same Immich server.
- Each private library requires its own active user's API key.
- The primary account remains the owner of every managed album.
- A contributor already shared as a viewer must be changed to editor in Immich.
- The optional quality curator is a separate local workflow.
- AlbumAI cannot replace a real backup of Immich media and its database.

## Privacy and license

Photo filenames, dates, locations, faces, home locations, user IDs, and album membership are sensitive. Protect AlbumAI state and backups as carefully as the original library. Use HTTPS whenever the Immich API crosses an untrusted network.

This repository does not currently declare a project license. Do not assume permission for redistribution or commercial use.

## More information

- [Home Assistant app guide](immich_albumai/DOCS.md)
- [Architecture](docs/architecture.md)
- [Security model](docs/security.md)
- [Quality curation contract](docs/curation-contract.md)
- [Home Assistant app changelog](immich_albumai/CHANGELOG.md)
- [Source and issue tracker](https://github.com/Jeycob/Immich-AlbumAI)
