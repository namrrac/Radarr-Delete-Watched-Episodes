# Watched movie cleanup for Radarr

Build a file-level cleanup plan from Plex or Jellyfin watch evidence. The default command only reads library state. Deleting movie files and unmonitoring movies requires `--apply`.

This project is a movie-oriented fork of [namrrac/Sonarr-Delete-Watched-Episodes](https://github.com/namrrac/Sonarr-Delete-Watched-Episodes). The safety model is unchanged: preview first, apply explicitly, revalidate conservative metadata, and record confirmed deletions.

## Setup and preview

Use Python 3.11 or later:

```sh
python -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
# Configure Radarr and one media provider in .env.
.venv/bin/python src/delete_watched_movies.py
```

The default output is a readable activity log: metadata problems, proposed or confirmed deletions, errors and a completion summary. Routine retention decisions are omitted. Add `--json` to print the full diagnostic report, including file paths, sizes, movie identifiers and exclusion reasons. Importing the module does not create clients or perform cleanup. Configuration is validated before network discovery; invalid values stop the run rather than changing the retention policy.

`DAYS_TO_DELETE` defaults to 2 and accepts whole numbers from 0 to 36500. A movie must have a valid playback timestamp strictly older than that many complete 24-hour periods. Movies with playback in progress are retained.

## Choose whose watch state authorises deletion

`WATCH_POLICY` is required, including for preview. Selecting users is a decision about shared files: deleting a movie file removes it for everyone who uses that library.

| Provider | Policy | Behaviour |
| --- | --- | --- |
| Plex | `selected-user` | Use the user represented by `PLEX_TOKEN`. Other users' watch state is not checked. |
| Jellyfin | `selected-user` | Require exactly one explicitly selected user. |
| Jellyfin | `all-selected` | Require every selected user to have eligible watch evidence and no protection on each movie. Missing or inaccessible evidence blocks eligibility. |

For Jellyfin, set exactly one of `JELLYFIN_USER_ID` or comma-separated `JELLYFIN_USER_IDS`. IDs must be UUIDs; duplicate IDs are rejected. The runner never picks the first user or automatically discovers the users whose state should count. Include every relevant user when using `all-selected`; users outside that list are not checked.

Plex uses `PLEX_LIBRARY` (default: `Movies`). Set a comma-separated list such as `Movies, Standup Comedy, Documentaries` to watch several movie libraries; each name must match a Plex movie library exactly and duplicate names are rejected. A movie is authorized for deletion if it has either the Plex `Delete` genre or the Radarr `Delete` tag. The Radarr tag names `Delete` and `Keep` are reserved and matched case-insensitively; other Radarr tags are ignored. A Plex `Keep` genre or Radarr `Keep` tag always overrides deletion authorization. With `DEFAULT_DELETE=false`, a movie must have an explicit `Delete` genre or tag. With `DEFAULT_DELETE=true`, all movies qualify by default unless protected by `Keep`. Radarr tags are associated using movie TMDB IDs; duplicate or ambiguous Radarr mappings do not authorize deletion.

Plex discovery uses the selected token user's movie playback history for each configured library section instead of enumerating every movie in the library. The first run backfills available history; later runs query each library from its own saved checkpoint with a one-day overlap, so adding a library only backfills that library's unseen history. Pending history events are retained until a file is confirmed deleted, so adding a Radarr `Delete` tag later can authorize an older watched movie. Rewatching a movie updates its pending timestamp and restarts its retention period. The state file defaults to `output/plex-history-state.json`; configure `PLEX_HISTORY_STATE_FILE` to change it. Keep this file on persistent storage and do not remove it between runs. Preview updates this local history state, but does not modify Plex or Radarr. Jellyfin continues to use its existing library discovery.

Plex history events that no longer carry a rating key are stored with their title and year and resolved against Radarr when possible. Missing or ambiguous title/year matches remain unresolved in state for a later retry. An event that resolves to a Radarr movie without a file is recorded as already removed.

Jellyfin requires explicit `IsFavorite=false`, `Played=true`, a timezone-aware played timestamp, and a zero playback position. Missing metadata is conservative. Paging requires consistent counts, offsets and unique item IDs; inconsistent responses stop the run. Favourite protection applies to every selected user.

When Jellyfin lacks a movie TMDB ID, the runner can infer it from Radarr after watch checks pass. The fallback requires one unique Radarr movie match by IMDb ID and an exact positive byte size from a single local Jellyfin media source whose basename matches the Radarr movie file. IMDb IDs must be valid `tt` identifiers. This permits different container mount roots without matching by basename alone. Missing or inconsistent metadata, multiple matches, multiple media sources, remote sources and changed file sizes are retained. Identifiers are not overwritten.

Fallback lookups are read-only and cached only during one discovery. Each Jellyfin apply revalidation performs fresh matching before unmonitoring and again before deletion. Every selected Jellyfin user must independently qualify when using `all-selected`; native and inferred mappings participate in the same duplicate checks.

## Apply a bounded plan

Review a preview before running:

```sh
.venv/bin/python src/delete_watched_movies.py --apply --max-files 10 --max-bytes 10000000000
```

The default limits are 10 files and 10 GB (decimal bytes). Configure them with `MAX_FILES` and `MAX_BYTES` in `.env`, or override each with its CLI flag. A value of `0` disables that limit independently. Negative or malformed values stop the run before network discovery.

To disable both caps in `.env`:

```dotenv
MAX_FILES=0
MAX_BYTES=0
```

Or for one apply invocation:

```sh
.venv/bin/python src/delete_watched_movies.py --apply --max-files 0 --max-bytes 0
```

The optional JSON report shows the effective limits. If the complete plan exceeds either enabled limit, the run makes no mutations; it never silently deletes a truncated subset. Preview remains available when the plan exceeds apply limits. Disabling caps leaves explicit apply, eligibility, metadata and revalidation checks in effect.

Each physical movie file is planned once. Incomplete, duplicate or contradictory Radarr movie/file metadata skips the movie. A valid file ID, movie ID, path, size and import date are required for planning. A Radarr movie that reports `hasFile=false` and no file is simply outside the cleanup set; inconsistent file fields still fail closed.

Before unmonitoring, and again before deletion, Jellyfin runs refresh media watch eligibility, the Radarr movie mapping, the movie's file membership and the file fingerprint. Plex plans use one discovery snapshot because the history window is short; Radarr membership and file fingerprints are still checked by the executor when per-file revalidation is active. Changed or unavailable evidence stops further operations.

Only the selected movie is unmonitored. The runner never unmonitors a collection, empties library trash or triggers a library-wide refresh.

## Outcomes and remaining limits

The command prints activity messages to stdout (or a JSON report with `--json`) and exits 1 on configuration errors, discovery failures, blocked applies or partial results. Apply results include `deleted`, `blocked` (no mutation attempted for that file), `unconfirmed` (a mutation was attempted), and `not_attempted`. Partial reports identify the phase and number of confirmed unmonitor calls. Radarr calls have bounded timeouts, reject unexpected HTTP statuses and do not retry or follow redirects.

Unmonitoring and deletion are separate remote actions. An error or a changed eligibility check after unmonitoring can leave a movie unmonitored with its file still present. A timeout can happen after Radarr completed a deletion. Inspect Radarr and the media server before any later apply; the runner does not automatically restore monitoring or retry mutations.

This project remains suited to supervised use. It does not provide a cross-provider transaction, a persistent operation journal, a process lock, or crash recovery. Another process or user can change state after the final check. Do not run concurrent applies or add apply to an unattended schedule yet.

Apply performs new discovery rather than applying a saved, approved plan. The set of proposed files can differ from an earlier preview. Existing schedules that invoke the script without arguments preview only, and need the explicit watch-policy configuration.

## Rotating logs

Readable activity messages go to both stdout and the rotating log file. Use `--json` for a full report on stdout; file logs remain readable in either mode. File logging preserves the original environment settings:

| Setting | Default | Behaviour |
| --- | --- | --- |
| `LOG_FILE` | `output/log.txt` | Append to this file, creating its parent directory when the command runs. |
| `LOG_LEVEL` | `INFO` | Standard Python level, case-insensitive. Run starts, previews and confirmed deletions use INFO; actionable metadata problems use WARNING; stopped or partial runs use ERROR. |
| `LOG_RETENTION_WEEKS` | `4` | Keep up to this many weekly rotated backups. `0` keeps all backups. |
| `TZ` | `America/Los_Angeles` | Container timezone used for log timestamps, weekly rotation, and deletion-history CSV timestamps. Set an IANA timezone such as `America/Los_Angeles`. |

The container defaults to Pacific time, including automatic PST/PDT daylight-saving transitions. Set `TZ` in `.env` to another IANA timezone if needed; Docker Compose passes it into the container. Log timestamps, weekly rotation, and deletion audit timestamps use this container timezone. UTC remains in use internally for Plex history checkpoints and retention calculations. Rotation is due on Monday at midnight in the container's local timezone and happens on the next log write. The timestamp and level prefix retain the original format. The file records run starts, proposed or confirmed deletions, actionable metadata problems, errors and completion summaries. Jellyfin metadata warnings are emitted only for movies that pass watch, favourite and retention checks. Unresolved TMDB warnings include the Jellyfin movie name and indicate that no unambiguous Radarr file fallback was available. Duplicate mappings are still checked across all movies, including unwatched copies, and warned about when they block an otherwise eligible movie. Routine watch eligibility, favourites and retention exclusions are not logged. `LOG_LEVEL` filters the file; console activity or optional JSON output remains available regardless of that setting.

Logging is initialized inside `main()`. Importing modules or requesting `--help` creates no directories or handlers. Each invocation closes its handler; SDK/root logger settings are left alone. Preview writes local logs while remaining read-only against the remote libraries. Invalid logging settings or an unusable log path stop cleanup before network discovery.

The file contains sanitized activity messages rather than raw SDK exception messages or authentication values. Deletion lines use the Radarr movie title and year, followed by the media filename, so the movie identity is present even when the filename omits it. Do not enable SDK debug logging with production credentials.

Confirmed file deletions are also appended to `output/deletion-history.csv`. Each row records the deletion timestamp, movie title, year, TMDB and IMDb IDs, full file path, byte size and Radarr file/movie IDs. A row is written only after Radarr confirms the file deletion. If the CSV cannot be saved, the current deletion remains reported as confirmed, the run stops before processing another file, and exits with an error so the audit trail can be checked. The CSV is an ongoing record from the version that introduces it; it does not reconstruct deletions from earlier runs. Keep the `output` directory on persistent storage.

## Container

```sh
docker build -t radarr-cleanup .
docker run --rm --env-file .env -v "$PWD/output:/app/output" radarr-cleanup
docker run --rm --env-file .env -v "$PWD/output:/app/output" radarr-cleanup --apply --max-files 10 --max-bytes 10000000000
```

The container defaults to preview. The Docker image defaults to `TZ=America/Los_Angeles` and includes timezone data; Docker Compose can override `TZ` from `.env`. Credentials, local environments, logs and tests are excluded from the image; configuration is supplied at runtime.

The volume above preserves logs when the container is removed. If you change `LOG_FILE`, mount its directory at the corresponding container path.

## Development

Application code lives in `src/`. Automated tests and their provider fixtures live in `test/` and `test/fixtures/`. The small root-level `delete_watched_movies.py` launcher preserves script-style commands and schedules.

```sh
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q test
.venv/bin/ruff check .
.venv/bin/ruff format --check .
```

Tests use synthetic Plex XML and Jellyfin/Radarr JSON fixtures. They exercise the pinned clients at their parsing or HTTP boundary without querying real libraries. Coverage includes file identity, retention boundaries, favourites, all-selected users, duplicate mappings, inconsistent pagination, replaced files, changed watch state, deletion limits, uncertain outcomes, rotating-log retention and import-safe logging. CI runs tests and formatting on Python 3.11–3.14, plus a container startup smoke test.

Provider references: [PlexAPI library filtering](https://python-plexapi.readthedocs.io/en/latest/modules/library.html), [Jellyfin user data](https://typescript-sdk.jellyfin.org/interfaces/generated-client.UserItemDataDto.html), and [Radarr API](https://radarr.video/docs/api/).

The existing licence is unchanged. See [LICENSE.md](LICENSE.md).
