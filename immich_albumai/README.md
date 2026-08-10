# Immich AlbumAI

Immich AlbumAI is an experimental Home Assistant app that runs the project's CPU-only controller as a low-impact background service. It incrementally watches one or more users' libraries on the same Immich server, discovers trip and monthly-family album plans, and can safely reconcile them into one shared set of household albums.

The app defaults to `dry-run`. It never deletes albums, original assets, or files. Trip album membership always contains the complete planner-selected trip set; optional visual quality scores are advisory and are not used to remove photos from albums.

## Highlights

- Periodic incremental scans plus a conservative daily full scan.
- Debounced planning so a phone upload does not trigger repeated heavy work.
- Structured activity, elapsed-time progress, and error messages in the Home Assistant app log.
- Configurable trip-analysis parallelism from one to three workers; two by default.
- Persistent scan, plan, and reconciliation state in the app's `/data` volume.
- Optional multi-account merge: the primary user owns each album and additional users contribute private assets with their own API keys.
- `disabled`, `dry-run`, `add-only`, and guarded `managed-sync` modes.
- Read-only status page through Home Assistant ingress and a native container health check.
- No host networking, privileged access, Docker socket, or Home Assistant API access.

See [the app documentation](DOCS.md) before changing the mode from `dry-run`.

Project source and issue tracker: <https://github.com/Jeycob/Immich-AlbumAI>
