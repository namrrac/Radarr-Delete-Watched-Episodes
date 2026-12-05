# Efficiency review: watched-episode cleanup

Scope: `src/delete_watched_episodes.py`, `src/cleanup_plan.py`,
`src/jellyfin_match.py`, `src/plex_history_state.py`, `src/sonarr_client.py`.

This is a read-only analysis of the current `main` (commit `621aa5b`). No
behaviour changes are included here.

## Method

1. Traced every provider call made by a preview and an apply run.
2. Ran an instrumented harness against the existing Plex/Sonarr fixtures. The
   harness wraps the Sonarr client and the mocked `PlexServer`, then counts
   calls for 1, 2 and 5 one-file plans (two episodes per shared file).
3. Reasoned about the Jellyfin path from `jellyfin_items`,
   `_jellyfin_user_eligibility`, `discover_jellyfin` and `JellyfinMatcher`.

The harness is a scratch file and is not committed.

## Measured counts (Plex, first run, empty history state)

`plex metadata` is the number of `_plex_history_metadata` calls. Each call
currently issues two Plex requests in production: `fetchItem(ratingKey)` plus
`episode.show()` (PlexAPI does not cache `Episode.show()`). `plex HTTP` includes
the history request and that 2x factor.

| Plan | Series | Files | Mode | Sonarr calls | Plex metadata | Plex HTTP |
| ---: | -----: | ----: | ---- | -----------: | ------------: | --------: |
| 1 | 1 | 1 | preview | 3 | 4 | 9 |
| 2 | 2 | 2 | preview | 6 | 8 | 17 |
| 5 | 5 | 5 | preview | 15 | 20 | 41 |
| 1 | 1 | 1 | apply | 13 | 8 | 19 |
| 2 | 2 | 2 | apply | 26 | 20 | 45 |
| 5 | 5 | 5 | apply | 70 | 80 | 171 |

Sonarr apply detail for 5 plans: 15 `get_series`, 25 `get_episode`, 15
`get_episode_file`, 10 `upd_episode`, 5 `del_episode_file`.

The growth in apply is superlinear because `revalidate(plan)` calls the whole
`discover(env)` twice per planned file:

```
apply = 1 discovery
      + 2 full discoveries per planned file
```

For `N` planned files that is `1 + 2N` provider discoveries, and each discovery
re-evaluates every remaining candidate. For Plex this is `O(N * E)` metadata
fetches (`E` = watched episodes). With one file per series it is effectively
`O(N^2)`.

## Findings

### F1. Duplicate Plex metadata fetches in one discovery (high, low risk)

`discover_plex` hydrates new history in two passes:

- lines ~471-524 fetch metadata for new/upgraded history records;
- lines ~595-640 fetch metadata again for every deletion candidate.

A record fetched during hydration and then evaluated as a candidate in the same
run is fetched twice. First-run preview does `2E` metadata fetches instead of
`E`. Fix: keep a `rating_key -> (episode, last_viewed, metadata)` cache for the
duration of one discovery and reuse it when the candidate was already fetched
in that same run. Cached state that was not refreshed in this run must still be
re-read (freshness guarantee).

Expected: about 50% fewer Plex metadata calls on the first run, no change on
later runs where candidates are intentionally refreshed.

### F2. Plex `Episode.show()` is not cached (high, low risk)

`_plex_history_metadata` calls `episode.show()` for every episode. PlexAPI
implements this as `self.fetchItem(self.grandparentKey)`, so every episode costs
a second HTTP request. A show with many watched episodes is fetched repeatedly.

Fix: cache show metadata per `show_rating_key` within a discovery (and consider
seeding the cache from `grandparentRatingKey` on history items). Show genres and
GUIDs change rarely and a per-run cache keeps the current read point.

Expected: roughly halves Plex requests per metadata call; larger gains for
shows with many episodes.

### F3. Apply revalidation rediscovers the whole library for each plan (highest, medium risk)

`revalidate(plan)` ignores the plan, calls `discover(env)`, and then checks only
that plan's episodes. Consequences:

- every plan re-runs full provider discovery twice;
- each discovery re-fetches metadata for every remaining candidate, including
  candidates that belong to other plans;
- Jellyfin re-authenticates and re-paginates every selected user's library;
- Sonarr re-fetches the whole catalog in fallback mode.

Fix options, safest first:

1. Keep two freshness checks per plan, but scope them to the plan: refresh only
   the plan's episode identities (and its series mapping/file fingerprint).
   This preserves "fresh immediately before unmonitor/delete" for the file being
   mutated, while removing unrelated work.
2. Alternatively, take one fresh discovery snapshot and reuse it across all
   plans. This is faster but weakens the per-file freshness guarantee; not
   recommended.

Option 1 removes the `O(N^2)` term. The existing
`test_cli_apply_refreshes_discovery` asserts a `discover` call count of 2; it
would need to express the new contract (2 targeted revalidations per plan).

### F4. Sonarr series catalog is fetched repeatedly (medium, low risk)

- `sonarr_series_tags` fetches all series once.
- `sonarr_match` fetches all series by TVDB once per eligible series during
  planning (N calls).
- `_reconcile_keyless_sonarr` fetches all series again when unresolved keyless
  events exist.
- `JellyfinMatcher` fetches the catalog again per discovery.

Fix: fetch the catalog once per discovery and build a `tvdb -> series id`
index. Reuse it for tag lookup, planning, keyless reconciliation and the
Jellyfin matcher. Keep the targeted `get_series(id_, tvdb=True)` call in apply
revalidation if the goal is a fresh mapping cheaply.

Expected: preview planning drops from `N + 1` series calls to 1; keyless runs
drop one more.

### F5. Sonarr episode files are fetched one at a time (medium, low risk)

`attach_file_metadata` calls `get_episode_file(file_id)` per planned file, and
`check()` does the same again on each revalidation. Sonarr supports
`get_episode_file(series_id, series=True)`, which `JellyfinMatcher` already
uses.

Fix: fetch the series' file list once and index by file id when planning and
when revalidating. This is especially valuable for series with several
candidate files.

Expected: planning `get_episode_file` calls go from one per file to one per
series; revalidation from one per plan-check to one per plan-check regardless
of file count.

### F6. Jellyfin requests heavy fields for every episode (medium, medium risk)

`_jellyfin_user_eligibility` requests
`Fields=ProviderIds,Path,MediaSources` for every episode page, even though
`MediaSources`/`Path` are only needed by the Sonarr fallback when a native TVDB
mapping is missing. `MediaSources` can be large.

Fix: request the lightweight fields first and only fetch media sources/paths
for episodes that need fallback matching. Also check whether `SortBy=SortName`
is needed for stable pagination; sorting a large library has server cost.

### F7. State file is loaded and rewritten per event (low, low risk)

- `discover_plex` calls `commit_history_batch`, then `_reconcile_keyless_sonarr`
  (or `load_state`) reloads from disk.
- `record_deleted_history` calls `complete_pending` /
  `complete_keyless_pending` once per episode event; each call validates and
  rewrites the whole JSON file.

Fix: reuse the state object returned by `commit_history_batch`, and add a batch
completion helper that marks all events for a deleted file in one write.

### F8. Unresolved Plex records are re-fetched every run (low, low risk)

A pending record with no `series_tvdb` cannot be a candidate, but every run
re-fetches its metadata because no negative result is cached. Persisting a
"metadata unavailable" marker (with a retry policy) would stop repeated work.

### F9. Windows state write is broken (blocker for local use, tiny fix)

`_atomic_write` opens the directory for `fsync`:

```python
directory_fd = os.open(path.parent, os.O_RDONLY)
```

On Windows this raises `PermissionError`. It happens after `os.replace`, so the
state file is written, but the run still reports "Unable to save Plex history
state" and stops. It causes 37 test failures locally (187 passed, 37 failed)
and would stop any real Windows run at the first state commit.

Fix: guard directory fsync with a platform/permission check (e.g. try/except
`OSError`, or use `O_DIRECTORY` where available). The state file itself must
remain fsync'd and atomically replaced.

## Suggested order of work

1. **F9** first: makes local tests trustworthy.
2. **F1, F2**: contained to `discover_plex`/`_plex_history_metadata`; typical
   first-run and per-run Plex traffic roughly halves.
3. **F4, F5, F7**: mechanical call reduction, low semantic risk.
4. **F3**: the largest win for multi-file applies; agree on the revalidation
   contract first (targeted per-file refresh vs. full discovery).
5. **F6, F8**: Jellyfin payload and negative-cache polish.

## Proposed guardrails

- Add tests that count provider calls for a preview and an apply of 1/2/5
  files, so regressions in the `O(N^2)` behavior are visible.
- Keep revalidation freshness explicit: a cache may live for one discovery or
  one targeted revalidation, never for the whole apply run.
- Re-run `ruff` independently of this work: the clone already reports 3 lint
  errors and 8 unformatted files before any change.
