# Safety-first cleanup modernisation

Status: guarded implementation with automated provider fixtures; keep this work supervised until live validation is complete.

## Implemented

- Movie-oriented fork of the original Sonarr cleanup tool, targeting Radarr.
- Import-safe command entry point, readable activity output by default, optional JSON reports and explicit `--apply`.
- Separate pure planner and mutation boundary with operation details and exclusion reasons.
- File and byte limits checked across the complete plan before mutation; `MAX_FILES`/`MAX_BYTES` and CLI overrides support `0` to disable each cap independently.
- One planned operation per physical movie file.
- Conservative missing, duplicate and contradictory metadata handling.
- Radarr movie, file membership and file fingerprint rechecks.
- Fresh media eligibility before unmonitoring and again before deletion for Jellyfin; Plex plans use one short-window history snapshot.
- Explicit watch policy: Plex token user; Jellyfin selected user or intersection of all explicitly selected users.
- Strict retention, URL, user-selection and boolean configuration validation before network clients.
- Jellyfin favourite protection, in-progress protection and pagination consistency checks.
- Plex movie-level playback timestamps, genre protection and ambiguous-mapping exclusions.
- Plex keyless history records resolved through unique Radarr title/year matches.
- Jellyfin movie TMDB fallback through unique Radarr IMDb IDs with exact filename and byte-size evidence.
- No collection-wide unmonitoring, library trash emptying or automatic mutation retry.
- Structured partial outcomes and confirmation of movie unmonitoring responses.
- Silent, per-movie Radarr `PUT /api/v3/movie/{id}` update wrapper that avoids a `pyarr` 5.2.0 defect.
- Bounded Radarr requests; all unexpected HTTP statuses and redirects rejected.
- Synthetic Plex/Jellyfin/Radarr fixtures and pinned-SDK contract tests.
- CI for Python 3.11–3.14, lint/format checks and container startup verification.
- Container arguments, build-context exclusions and documented setup/safety model.
- Application modules in `src/`, automated fixtures/tests in `test/`, and a root CLI compatibility launcher.
- Rotating file logs with the original settings/defaults, initialized in `main()` alongside activity output and optional JSON stdout reports; rotation/retention and error-reporting tests.
- Movie-oriented deletion audit CSV with TMDB and IMDb identifiers.

## Follow-up before unattended use

- Supervised read-only compatibility checks against supported live server versions.
- Persistent operation journal, process ownership and uncertain-outcome reconciliation.
- Saved-plan approval bound to configuration and refreshed state.
- Assessment of unavoidable remote races and provider identity/path matching beyond TMDB metadata.
- Optimise repeated provider discovery without weakening eligibility refresh.

Live preview testing has been performed against a real Radarr and Plex instance, but no destructive `--apply` run has been used to validate this fork. Revalidation does not lock remote servers or make unmonitoring and deletion transactional. The README describes the supervised apply and partial-failure boundaries.
