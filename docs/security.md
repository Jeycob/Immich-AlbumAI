# Security and privacy

Immich AlbumAI processes highly sensitive photo-library metadata. Treat its local workspace as private data, even when it contains no original photos.

## Safety boundary

The detector, planner, and quality curator are read-only clients. They may search assets and download previews, but they do not create albums, modify metadata, move files, trash assets, or delete originals. There is intentionally no apply or delete command in this repository.

Review generated plans and reports as untrusted suggestions. Do not build an automatic deletion workflow on top of quality scores or duplicate detection.

Quality scores, duplicate clusters, burst rules, preview failures, quotas, and recommendation eligibility never determine album membership or deletion; they are advisory only for optional highlights, future memories, and cover suggestions.

## API credentials

- Create a dedicated Immich API key with the minimum permissions available for the required read operations.
- Prefer the DPAPI-protected `immich-api-key.txt` supported by the PowerShell scripts. It is bound to the Windows account that created it and must remain outside this repository.
- `IMMICH_API_KEY` is supported for temporary automation, but environment variables can be inherited by child processes. Never place a key in a command line, URL, log, screenshot, issue, or configuration example.
- Use HTTPS when the API crosses an untrusted network. Plain HTTP is appropriate only on a network you trust; do not expose the Immich API directly to the internet.
- Revoke and replace the key immediately if it is committed, logged, or otherwise disclosed. Removing a file in a later commit does not remove it from Git history.

## Private runtime data

Keep the runtime workspace outside the repository. The following artifacts may reveal faces, names, filenames, timestamps, GPS-derived trips, home locations, server addresses, and stable Immich asset IDs:

- `family-groups.json` and `event-engine.json`;
- `trip-report.*`, `album-plan.*`, diagnostics, and suppression lists;
- `quality-cache/`, which contains real image previews;
- `quality-runs/`, including JSON, CSV, JSONL, and HTML reports;
- Docker configuration directories, which may contain registry credentials.

The repository ignore rules cover these paths, but ignore rules are not a security boundary. Before every push, inspect `git status --short --ignored` and the staged diff. Never use `git add -f` on an ignored runtime artifact.

## Configuration examples

Copy the example files into a private runtime workspace and replace every placeholder with the exact country, city, and named-person values returned by your Immich instance. Only `coreFamily` is currently used for participant inference and family coverage; the other groups are reserved for future policies.

Do not publish a configured home-country exception or named-person list. Even without coordinates, these values can identify a household and its travel patterns.

## Docker and model downloads

The quality curator sends the API key to its one-shot container over standard input rather than a Docker environment variable. The container still has network access to read Immich previews and may download model weights on its first run. Review image provenance and dependency updates before rebuilding, and protect Docker credential directories.

The curator writes only to its mounted runtime workspace. Generated previews and reports should be encrypted at rest if other users can access the host.

## Reporting a security issue

Use GitHub's private security-advisory mechanism when available. Do not attach real previews, API keys, private URLs, report files, or unredacted metadata to a public issue.
