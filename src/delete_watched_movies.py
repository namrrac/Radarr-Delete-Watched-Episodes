#!/usr/bin/env python3
"""Preview watched-movie cleanup; use --apply to permit file deletion."""

from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from uuid import UUID

from cleanup_plan import (
    CleanupError,
    attach_file_metadata,
    execute_plans,
    plan_movie,
    positive_id,
)
from deletion_history import append_deletion
from jellyfin_match import JellyfinMatcher, imdb_id, tmdb_id
from plex_history_state import (
    commit_history_batch,
    complete_keyless_pending,
    complete_pending,
    load_state,
    reconcile_keyless_history,
)
from radarr_client import create_radarr_client
from run_logging import configure_logging, log_report


class Eligibility(set):
    """Eligible movie TMDB IDs, with read-only exclusion reasons."""

    def __init__(self):
        super().__init__()
        self.exclusions = []
        self.history_records = {}
        self.history_state_path = None
        self.history_summary = {}


def radarr_movie_tags(client):
    """Return recognized Radarr tag labels indexed by unique TMDB movie ID."""
    tags = client.get_tag()
    if not isinstance(tags, list):
        raise CleanupError("Radarr tag lookup must return a list.")

    tag_ids = {}
    for tag in tags:
        if not isinstance(tag, dict) or not isinstance(tag.get("label"), str):
            raise CleanupError("Radarr returned an invalid tag definition.")

        label = tag["label"].strip().casefold()
        if not label:
            raise CleanupError("Radarr returned an empty tag label.")

        tag_id = positive_id(tag.get("id"))
        if label in tag_ids and tag_ids[label] != tag_id:
            raise CleanupError("Radarr returned ambiguous tag labels.")

        tag_ids[label] = tag_id

    recognized = {label: tag_ids[label] for label in ("delete", "keep") if label in tag_ids}

    movies = client.get_movie()
    if not isinstance(movies, list):
        raise CleanupError("Radarr movie lookup must return a list.")

    result = {}
    duplicates = set()

    for movie in movies:
        if not isinstance(movie, dict) or movie.get("tmdbId") in (None, ""):
            continue

        tmdb = positive_id(movie["tmdbId"])
        movie_tags = movie.get("tags", [])

        if not isinstance(movie_tags, list):
            raise CleanupError("Radarr movie tags must be a list.")

        assigned = {positive_id(tag_id) for tag_id in movie_tags}
        labels = {label for label, tag_id in recognized.items() if tag_id in assigned}

        if tmdb in result:
            duplicates.add(tmdb)
        else:
            result[tmdb] = labels

    for tmdb in duplicates:
        result.pop(tmdb, None)

    return result


def require_env(env, name):
    value = env.get(name, "").strip()
    if not value:
        raise CleanupError(f"{name} is required.")
    return value


def require_url(env, name):
    value = require_env(env, name)
    parsed = urlparse(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise CleanupError(
            f"{name} must be an HTTP or HTTPS URL without credentials, query or fragment."
        )
    try:
        parsed.port
    except ValueError:
        raise CleanupError(f"{name} contains an invalid port.") from None
    return value.rstrip("/")


def retention_days(env):
    raw = env.get("DAYS_TO_DELETE", "2")
    if not raw.isascii() or not raw.isdigit() or not 0 <= int(raw) <= 36500:
        raise CleanupError("DAYS_TO_DELETE must be an integer between 0 and 36500.")
    return int(raw)


def watch_policy(env, service):
    policy = require_env(env, "WATCH_POLICY").lower()
    allowed = {"selected-user"} if service == "plex" else {"selected-user", "all-selected"}
    if policy not in allowed:
        raise CleanupError(f"WATCH_POLICY is unsupported for {service}.")
    return policy


def jellyfin_users(env):
    single, multiple = (
        env.get("JELLYFIN_USER_ID", "").strip(),
        env.get("JELLYFIN_USER_IDS", "").strip(),
    )
    if bool(single) == bool(multiple):
        raise CleanupError("Set exactly one of JELLYFIN_USER_ID or JELLYFIN_USER_IDS.")
    raw_users = [single] if single else [part.strip() for part in multiple.split(",")]
    try:
        users = [UUID(item).hex for item in raw_users]
    except ValueError:
        raise CleanupError("Jellyfin user IDs must be UUIDs.") from None
    if len(set(users)) != len(users):
        raise CleanupError("Duplicate Jellyfin users are not permitted.")
    policy = watch_policy(env, "jellyfin")
    if policy == "selected-user" and len(users) != 1:
        raise CleanupError("selected-user requires exactly one Jellyfin user.")
    return users


def plex_libraries(env):
    """Return the configured Plex movie library names as a unique ordered list."""
    raw = env.get("PLEX_LIBRARY", "Movies")
    if not isinstance(raw, str):
        raise CleanupError("PLEX_LIBRARY must be a comma-separated list of movie libraries.")
    names = [name.strip() for name in raw.split(",")]
    if not names or any(not name for name in names):
        raise CleanupError("PLEX_LIBRARY must contain movie library names separated by commas.")
    if len(set(names)) != len(names):
        raise CleanupError("PLEX_LIBRARY contains duplicate library names.")
    return names


def validate_config(env):
    require_url(env, "RADARR_URL")
    require_env(env, "RADARR_KEY")
    retention_days(env)
    service = env.get("MEDIA_SERVICE", "plex").lower()
    if service not in {"plex", "jellyfin"}:
        raise CleanupError("MEDIA_SERVICE must be plex or jellyfin.")
    watch_policy(env, service)
    require_url(env, f"{service.upper()}_URL")
    require_env(env, f"{service.upper()}_TOKEN")
    if service == "jellyfin":
        jellyfin_users(env)
    elif env.get("DEFAULT_DELETE", "false").lower() not in {"true", "false"}:
        raise CleanupError("DEFAULT_DELETE must be true or false.")
    elif not env.get("PLEX_LIBRARY", "Movies").strip():
        raise CleanupError("PLEX_LIBRARY cannot be empty.")
    elif service == "plex":
        plex_libraries(env)


def get_last_played_timestamp(user_data):
    if not isinstance(user_data, dict):
        return None
    raw = next(
        (
            user_data.get(k)
            for k in ("LastPlayedDate", "DatePlayed", "LastPlayedDateUtc", "LastPlayedAt")
            if user_data.get(k)
        ),
        None,
    )
    if not isinstance(raw, str):
        return None
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return None
        return stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def get_last_played_date(user_data):
    stamp = get_last_played_timestamp(user_data)
    return stamp.date() if stamp is not None else None


def _guid_id(guids, scheme, validator):
    identifiers = set()
    for guid in guids or []:
        text = getattr(guid, "id", "")
        prefix = f"{scheme}://"
        if isinstance(text, str) and text.startswith(prefix):
            value = validator(text.removeprefix(prefix))
            if value is None:
                return None
            identifiers.add(value)
    return identifiers.pop() if len(identifiers) == 1 else None


def _tmdb(guids):
    return _guid_id(guids, "tmdb", lambda value: tmdb_id(value))


def _imdb(guids):
    return _guid_id(guids, "imdb", imdb_id)


def _plex_history_timestamp(value):
    if isinstance(value, datetime):
        stamp = value
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        result = int(stamp.timestamp())
        if result <= 0:
            raise CleanupError("Plex returned an invalid history timestamp.")
        return result
    return positive_id(value)


def _normalized_title(value):
    return " ".join(str(value or "").casefold().split())


def _radarr_imdb_index(client, cache):
    if cache.get("index") is None:
        movies = client.get_movie()
        if not isinstance(movies, list):
            raise CleanupError("Radarr movie lookup must return a list.")
        index = {}
        for movie in movies:
            if not isinstance(movie, dict):
                continue
            imdb = imdb_id(movie.get("imdbId"))
            if imdb is not None:
                index.setdefault(imdb, []).append(movie)
        cache["index"] = index
    return cache["index"]


def _radarr_tmdb_from_imdb(client, imdb, cache):
    """Resolve a missing Plex movie TMDB GUID through one unique Radarr IMDb ID."""
    matches = _radarr_imdb_index(client, cache).get(imdb, [])
    if len(matches) != 1:
        return None
    try:
        return positive_id(matches[0].get("tmdbId"))
    except ValueError:
        return None


def _plex_history_metadata(plex, rating_key, radarr_client=None, radarr_cache=None):
    """Fetch and validate one movie only when a history event is new or uncached."""
    movie = plex.fetchItem(rating_key)
    if (
        getattr(movie, "type", None) != "movie"
        or positive_id(getattr(movie, "ratingKey", None)) != rating_key
    ):
        raise CleanupError(f"Plex history item {rating_key} did not resolve to the expected movie.")

    raw_data = getattr(movie, "_data", None)
    raw_last_viewed = raw_data.attrib.get("lastViewedAt") if raw_data is not None else None
    try:
        last_viewed = positive_id(raw_last_viewed)
    except ValueError:
        last_viewed = None

    guids = getattr(movie, "guids", []) or []
    tmdb_guids = [
        guid
        for guid in guids
        if isinstance(getattr(guid, "id", None), str) and guid.id.startswith("tmdb://")
    ]
    movie_tmdb = _tmdb(guids)
    movie_imdb = _imdb(guids)
    # Fall back only when the movie has no TMDB GUID at all. Conflicting or
    # malformed TMDB GUIDs remain excluded rather than being overridden.
    if not tmdb_guids and movie_imdb and radarr_client is not None:
        movie_tmdb = _radarr_tmdb_from_imdb(
            radarr_client, movie_imdb, radarr_cache if radarr_cache is not None else {}
        )
    genres = sorted(
        {
            genre.tag
            for genre in (getattr(movie, "genres", []) or [])
            if isinstance(getattr(genre, "tag", None), str)
        }
    )
    metadata = None
    if movie_tmdb is not None:
        metadata = {
            "tmdb": movie_tmdb,
            "imdb": movie_imdb,
            "genres": genres,
            # A Plex history event is itself Plex's watched decision. Do not
            # apply a second completion threshold using viewCount or viewOffset.
            "complete": True,
        }
    return movie, last_viewed, metadata


def _plex_movie_metadata(plex, rating_key):
    """Refresh movie-level identity and genres once per candidate."""
    movie = plex.fetchItem(rating_key)
    if (
        getattr(movie, "type", None) != "movie"
        or positive_id(getattr(movie, "ratingKey", None)) != rating_key
    ):
        raise CleanupError(f"Plex item {rating_key} did not resolve to the expected movie.")
    genres = {
        genre.tag
        for genre in (getattr(movie, "genres", []) or [])
        if isinstance(getattr(genre, "tag", None), str)
    }
    return _tmdb(getattr(movie, "guids", [])), genres


def _plex_retention_name(plex, rating_key, cache):
    """Best-effort Plex movie title/year for readable retention warnings."""
    try:
        rating_key = positive_id(rating_key)
    except CleanupError:
        return None, None
    if rating_key not in cache:
        try:
            movie = plex.fetchItem(rating_key)
            title = getattr(movie, "title", None)
            year = getattr(movie, "year", None)
            cache[rating_key] = (
                title.strip() if isinstance(title, str) and title.strip() else None,
                year if isinstance(year, int) and not isinstance(year, bool) else None,
            )
        except Exception:
            cache[rating_key] = (None, None)
    return cache[rating_key]


def _reconcile_keyless_radarr(state_path, client):
    """Retry durable keyless Plex history against Radarr's current records."""
    state = load_state(state_path)
    unresolved = state["keyless"]["unresolved"]
    if not unresolved:
        return state

    movies = client.get_movie()
    if not isinstance(movies, list):
        raise CleanupError("Radarr movie lookup must return a list.")
    movie_index = {}
    for movie in movies:
        if not isinstance(movie, dict):
            continue
        movie_id = positive_id(movie.get("id"))
        year = movie.get("year")
        aliases = [movie.get("title", "")]
        aliases.extend(
            item.get("title", "") if isinstance(item, dict) else item
            for item in (movie.get("alternateTitles") or [])
        )
        for alias in aliases:
            title_key = _normalized_title(alias)
            if title_key:
                movie_index.setdefault((title_key, year), {})[movie_id] = movie

    resolutions = []
    for history_key, event in unresolved.items():
        matches = list(
            movie_index.get((_normalized_title(event.get("title")), event.get("year")), {}).values()
        )
        if len(matches) != 1:
            reason = "no Radarr title/year match" if not matches else "ambiguous Radarr title/year"
            resolutions.append(
                {"history_key": history_key, "status": "unresolved", "reason": reason}
            )
            continue

        movie = matches[0]
        has_file_flag = movie.get("hasFile")
        movie_file_id = movie.get("movieFileId")
        if has_file_flag is False and movie_file_id in (None, 0, "0"):
            resolutions.append({"history_key": history_key, "status": "no_file"})
            continue
        if has_file_flag is not True or movie_file_id in (None, 0, "0"):
            resolutions.append(
                {
                    "history_key": history_key,
                    "status": "unresolved",
                    "reason": "Radarr file status is incomplete or inconsistent",
                }
            )
            continue

        try:
            movie_tmdb = positive_id(movie.get("tmdbId"))
        except CleanupError:
            resolutions.append(
                {
                    "history_key": history_key,
                    "status": "unresolved",
                    "reason": "Radarr movie has no valid TMDB ID",
                }
            )
            continue
        resolutions.append(
            {
                "history_key": history_key,
                "status": "pending",
                "tmdb": movie_tmdb,
                "radarr_title": movie.get("title", event.get("title", "")),
            }
        )

    return reconcile_keyless_history(state_path, resolutions) if resolutions else state


def _optional_year(value):
    try:
        year = int(value)
        return year if 0 <= year <= 9999 else None
    except (TypeError, ValueError):
        return None


def discover_plex(env, days, radarr_tags=None, *, radarr_client=None, logger=None):
    """Discover watched movies from Plex history, without scanning the library."""
    total_started = time.perf_counter()
    watch_policy(env, "plex")
    delete_default = env.get("DEFAULT_DELETE", "false").lower()
    if delete_default not in {"true", "false"}:
        raise CleanupError("DEFAULT_DELETE must be true or false.")

    url = require_url(env, "PLEX_URL")
    token = require_env(env, "PLEX_TOKEN")
    state_path = env.get("PLEX_HISTORY_STATE_FILE", "output/plex-history-state.json").strip()
    if not state_path:
        raise CleanupError("PLEX_HISTORY_STATE_FILE cannot be empty.")

    from plexapi.server import PlexServer

    plex_started = time.perf_counter()
    plex = PlexServer(url, token, timeout=30)
    libraries = []
    seen_sections = set()
    for name in plex_libraries(env):
        library = plex.library.section(name)
        section_id = positive_id(
            getattr(library, "key", None) or getattr(library, "sectionID", None)
        )
        library_type = getattr(library, "type", None)
        if isinstance(library_type, str) and library_type != "movie":
            raise CleanupError(f"Plex library {name!r} is not a movie library.")
        if section_id in seen_sections:
            raise CleanupError("PLEX_LIBRARY resolves to duplicate Plex library sections.")
        seen_sections.add(section_id)
        libraries.append((name, section_id))

    state = load_state(state_path)
    history_events = {}
    keyless_events = {}
    section_checkpoints = {}
    total_history_events = 0
    for _, section_id in libraries:
        checkpoint = state["checkpoints"].get(str(section_id))
        history_args = {"librarySectionID": section_id}
        if checkpoint is not None:
            # A one-day overlap catches events that become visible late or share a
            # checkpoint second. The state module deduplicates repeated events.
            history_args["mindate"] = datetime.fromtimestamp(
                max(1, checkpoint - 86400), timezone.utc
            )

        history_items = plex.history(**history_args)
        total_history_events += len(history_items)
        section_newest = 0
        for item in history_items:
            viewed_at = _plex_history_timestamp(getattr(item, "viewedAt", None))
            section_newest = max(section_newest, viewed_at)
            raw_rating_key = getattr(item, "ratingKey", None)
            if raw_rating_key not in (None, ""):
                rating_key = positive_id(raw_rating_key)
                history_events[rating_key] = max(viewed_at, history_events.get(rating_key, 0))
                continue

            raw_data = getattr(item, "_data", None)
            attributes = getattr(raw_data, "attrib", {}) if raw_data is not None else {}
            event_type = attributes.get("type")
            if event_type not in (None, "", "movie"):
                continue
            history_key = attributes.get("historyKey")
            title = str(attributes.get("title") or "")
            year = _optional_year(attributes.get("year"))
            if not isinstance(history_key, str) or not history_key:
                history_key = f"fallback:{viewed_at}:{_normalized_title(title)}:{year}"

            existing = keyless_events.get(history_key)
            if existing is None or viewed_at >= existing["viewed_at"]:
                keyless_events[history_key] = {
                    "history_key": history_key,
                    "viewed_at": viewed_at,
                    "title": title,
                    "year": year,
                }
        if section_newest:
            section_checkpoints[str(section_id)] = section_newest

    if logger is not None:
        logger.info(
            "Plex connection, %d library lookup(s) and history request: %.2fs (%d history events).",
            len(libraries),
            time.perf_counter() - plex_started,
            total_history_events,
        )
    metadata_started = time.perf_counter()
    batch = []
    fetched_metadata = set()
    hydrated_metadata = {}
    radarr_cache = {"index": None}
    for rating_key, event_time in sorted(history_events.items()):
        key = str(rating_key)
        completed = state["completed"].get(key)
        if completed and event_time <= completed["viewed_at"]:
            batch.append({"rating_key": rating_key, "viewed_at": event_time})
            continue

        pending = state["pending"].get(key)
        has_cached_metadata = pending and "tmdb" in pending and pending.get("complete") is True
        if pending and event_time <= pending["viewed_at"] and has_cached_metadata:
            continue

        movie, last_viewed, metadata = _plex_history_metadata(
            plex, rating_key, radarr_client, radarr_cache
        )
        effective_time = max(event_time, last_viewed or 0)
        event = {"rating_key": rating_key, "viewed_at": effective_time}
        if metadata:
            event.update(metadata)
            hydrated_metadata[rating_key] = (metadata["tmdb"], set(metadata["genres"]))
        batch.append(event)
        fetched_metadata.add(rating_key)

    # Upgrade pending records written by an earlier state format. Once their
    # TMDB identity and genres are cached, later runs need not refetch every item.
    for key, record in state["pending"].items():
        rating_key = positive_id(key)
        if ("tmdb" in record and record.get("complete") is True) or rating_key in fetched_metadata:
            continue
        movie, last_viewed, metadata = _plex_history_metadata(
            plex, rating_key, radarr_client, radarr_cache
        )
        if metadata:
            batch.append(
                {
                    "rating_key": rating_key,
                    "viewed_at": max(record["viewed_at"], last_viewed or 0),
                    **metadata,
                }
            )
            hydrated_metadata[rating_key] = (metadata["tmdb"], set(metadata["genres"]))
            fetched_metadata.add(rating_key)

    if logger is not None:
        logger.info(
            "Plex metadata hydration and state commit: %.2fs (%d metadata fetches, %d state updates).",
            time.perf_counter() - metadata_started,
            len(fetched_metadata),
            len(batch),
        )
    reconcile_started = time.perf_counter()
    if batch or keyless_events or section_checkpoints:
        commit_history_batch(
            state_path,
            batch,
            keyless_events=keyless_events.values(),
            checkpoints=section_checkpoints,
        )
    if radarr_client is not None:
        state = _reconcile_keyless_radarr(state_path, radarr_client)
    else:
        state = load_state(state_path)

    if logger is not None:
        logger.info(
            "Keyless Radarr reconciliation: %.2fs (%d unresolved events after reconciliation).",
            time.perf_counter() - reconcile_started,
            len(state["keyless"]["unresolved"]),
        )
    eligibility_started = time.perf_counter()
    eligible = Eligibility()
    eligible.history_state_path = state_path
    eligible.history_summary = {
        "keyless_unresolved": len(state["keyless"]["unresolved"]),
        "keyless_no_file": sum(
            1 for item in state["keyless"]["resolved"].values() if item.get("status") == "no_file"
        ),
        "keyless_pending": len(state["keyless"]["pending"]),
    }
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    movie_metadata_cache = hydrated_metadata
    retention_title_cache = {}

    for key, record in sorted(
        state["pending"].items(), key=lambda pair: (pair[1]["viewed_at"], pair[0])
    ):
        rating_key = positive_id(key)
        if "tmdb" not in record:
            title, year = _plex_retention_name(plex, rating_key, retention_title_cache)
            if title and year:
                identity = f"Plex movie {title} ({year})"
            elif title:
                identity = f"Plex movie {title}"
            else:
                identity = f"Plex movie {rating_key}"
            eligible.exclusions.append(
                f"{identity} retained: missing or ambiguous TMDB identifiers."
            )
            continue

        movie_tmdb = record["tmdb"]
        tags = (radarr_tags or {}).get(movie_tmdb, set())

        if not record["complete"]:
            eligible.exclusions.append(
                f"Plex movie {movie_tmdb} retained: unwatched or in progress."
            )
            continue
        if "keep" in tags:
            eligible.exclusions.append(f"Movie {movie_tmdb} retained: Radarr Keep tag.")
            continue

        # Movie genres are refreshed once per candidate per discovery so a
        # changed Plex genre cannot be authorized by stale cached metadata.
        if rating_key not in movie_metadata_cache:
            movie_metadata_cache[rating_key] = _plex_movie_metadata(plex, rating_key)
        current_tmdb, current_genres = movie_metadata_cache[rating_key]
        if current_tmdb != movie_tmdb:
            title, year = _plex_retention_name(plex, rating_key, retention_title_cache)
            if title and year:
                identity = f"Plex movie {title} ({year})"
            elif title:
                identity = f"Plex movie {title}"
            else:
                identity = f"Plex movie {movie_tmdb}"
            eligible.exclusions.append(
                f"{identity} retained: current movie identity changed or is ambiguous."
            )
            continue
        if "Keep" in current_genres:
            eligible.exclusions.append(f"Movie {movie_tmdb} retained: Keep genre.")
            continue
        if delete_default == "false" and "Delete" not in current_genres and "delete" not in tags:
            eligible.exclusions.append(f"Plex movie {movie_tmdb} retained: authorization policy.")
            continue
        if datetime.fromtimestamp(record["viewed_at"], timezone.utc) >= cutoff:
            title, year = _plex_retention_name(plex, rating_key, retention_title_cache)
            if title and year:
                identity = f"Plex movie {title} ({year})"
            elif title:
                identity = f"Plex movie {title}"
            else:
                identity = f"Plex movie {movie_tmdb}"
            eligible.exclusions.append(f"{identity} retained: inside retention.")
            continue

        eligible.add(movie_tmdb)
        eligible.history_records.setdefault(movie_tmdb, []).append(
            {"rating_key": rating_key, "viewed_at": record["viewed_at"]}
        )

    if state["keyless"]["unresolved"]:
        eligible.exclusions.append(
            f"Plex history has {len(state['keyless']['unresolved'])} unresolved "
            "keyless event(s); they are retained in state for retry."
        )

    for identity, record in sorted(
        state["keyless"]["pending"].items(),
        key=lambda pair: (pair[1]["viewed_at"], pair[0]),
    ):
        movie_tmdb = record["tmdb"]
        tags = (radarr_tags or {}).get(movie_tmdb, set())
        if "keep" in tags:
            eligible.exclusions.append(f"Radarr movie {movie_tmdb} retained: Radarr Keep tag.")
            continue
        if delete_default == "false" and "delete" not in tags:
            eligible.exclusions.append(
                f"Radarr movie {movie_tmdb} retained: Delete tag required for keyless Plex history."
            )
            continue
        if datetime.fromtimestamp(record["viewed_at"], timezone.utc) >= cutoff:
            eligible.exclusions.append(f"Radarr movie {movie_tmdb} retained: inside retention.")
            continue
        eligible.add(movie_tmdb)
        eligible.history_records.setdefault(movie_tmdb, []).append(
            {"keyless_key": identity, "viewed_at": record["viewed_at"]}
        )

    if logger is not None:
        logger.info(
            "Plex eligibility evaluation: %.2fs (%d movie metadata refreshes, %d eligible movies, %d exclusions).",
            time.perf_counter() - eligibility_started,
            len(movie_metadata_cache),
            len(eligible),
            len(eligible.exclusions),
        )
        logger.info("Total Plex discovery: %.2fs.", time.perf_counter() - total_started)
    return eligible


def jellyfin_items(client, user_id, params):
    """Bounded pagination: stable counts, valid offsets and unique item IDs."""
    offset, expected_total, seen = 0, None, set()
    while True:
        page = client.jellyfin._get(
            f"Users/{user_id}/Items",
            params={
                **params,
                "Limit": "100",
                "StartIndex": str(offset),
                "EnableUserData": "true",
                "EnableTotalRecordCount": "true",
                "SortBy": "SortName",
                "SortOrder": "Ascending",
            },
        )
        if not isinstance(page, dict):
            raise CleanupError("Invalid Jellyfin page.")
        batch, total = page.get("Items"), page.get("TotalRecordCount")
        if (
            not isinstance(batch, list)
            or isinstance(total, bool)
            or not isinstance(total, int)
            or total < 0
        ):
            raise CleanupError("Invalid Jellyfin page.")
        if expected_total is not None and total != expected_total:
            raise CleanupError("Jellyfin item count changed during pagination.")
        expected_total = total
        if (
            page.get("StartIndex", offset) != offset
            or len(batch) > 100
            or offset + len(batch) > total
            or (not batch and offset < total)
        ):
            raise CleanupError("Incomplete or inconsistent Jellyfin page.")
        for item in batch:
            item_id = item.get("Id") if isinstance(item, dict) else None
            if not isinstance(item_id, str) or not item_id or item_id in seen:
                raise CleanupError("Missing or duplicate Jellyfin item ID.")
            seen.add(item_id)
            yield item
        offset += len(batch)
        if offset == total:
            break


def _jellyfin_user_eligibility(client, user_id, cutoff, fallback=None):
    tmdb = tmdb_id
    movies = list(
        jellyfin_items(
            client,
            user_id,
            {
                "Recursive": "true",
                "IncludeItemTypes": "Movie",
                "Fields": "ProviderIds,Path,MediaSources",
                "IsMissing": "false",
            },
        )
    )
    resolved, inferred = {}, set()

    def mapping(movie):
        if movie["Id"] not in resolved:
            providers = movie.get("ProviderIds") or {}
            movie_tmdb = tmdb(providers.get("Tmdb"))
            if movie_tmdb is None and fallback:
                movie_tmdb = fallback.match(movie)
                if movie_tmdb is not None:
                    inferred.add(movie["Id"])
            resolved[movie["Id"]] = movie_tmdb
        return resolved[movie["Id"]]

    eligible = Eligibility()
    for movie in movies:
        identity = f"Jellyfin item {movie['Id']}"
        data = movie.get("UserData")
        if not isinstance(data, dict):
            eligible.exclusions.append(f"{identity} retained: missing user metadata.")
            continue
        played = get_last_played_timestamp(data)
        if (
            data.get("IsFavorite") is not False
            or data.get("Played") is not True
            or type(data.get("PlaybackPositionTicks")) is not int
            or data.get("PlaybackPositionTicks") != 0
            or played is None
            or played >= cutoff
        ):
            eligible.exclusions.append(
                f"{identity} retained: ambiguous, protected, in progress or outside watch policy."
            )
            continue

        # Check watch eligibility before validating TMDB metadata or warning.
        match = mapping(movie)
        if match is None:
            name = movie.get("Name") or movie["Id"]
            year = movie.get("ProductionYear")
            if isinstance(year, int) and not isinstance(year, bool):
                name = f"{name} ({year})"
            movie_tmdb = tmdb((movie.get("ProviderIds") or {}).get("Tmdb"))
            if movie_tmdb is None:
                eligible.exclusions.append(
                    f"Skipping Jellyfin movie '{name}': "
                    "missing movie TMDB identifier; no unambiguous Radarr file fallback."
                )
            else:
                eligible.exclusions.append(
                    f"Jellyfin movie {movie_tmdb} retained: no Radarr mapping "
                    "or unambiguous file fallback."
                )
            continue
        eligible.add(match)

    if not eligible:
        return eligible
    # Audit every mapping, including unwatched copies, so an eligible movie
    # cannot bypass duplicate protection. Only blocked candidates need warnings.
    seen, duplicates = set(), set()
    for movie in movies:
        match = mapping(movie)
        if match is None:
            continue
        if match in seen:
            duplicates.add(match)
        seen.add(match)
    for movie_tmdb in duplicates:
        if movie_tmdb in eligible:
            eligible.discard(movie_tmdb)
            eligible.exclusions.append(
                f"Jellyfin movie {movie_tmdb} retained: duplicate TMDB mapping."
            )
    # A conflicting/unmapped copy must not disappear from the duplicate
    # audit simply because its provider IDs or path cannot be resolved.
    seen_paths, duplicate_paths = set(), set()
    for movie in movies:
        path = movie.get("Path")
        if isinstance(path, str) and path:
            if path in seen_paths:
                duplicate_paths.add(path)
            seen_paths.add(path)
    for movie in movies:
        if movie["Id"] not in inferred:
            continue
        if movie.get("Path") in duplicate_paths:
            movie_tmdb = resolved[movie["Id"]]
            if movie_tmdb in eligible:
                eligible.discard(movie_tmdb)
                eligible.exclusions.append(
                    f"Jellyfin movie {movie_tmdb} retained: duplicate Jellyfin file mapping."
                )
    return eligible


def discover_jellyfin(env, days, *, radarr_client=None):
    users = jellyfin_users(env)
    url, token = require_url(env, "JELLYFIN_URL"), require_env(env, "JELLYFIN_TOKEN")
    from jellyfin_apiclient_python import JellyfinClient

    client = JellyfinClient()
    client.config.data["auth.ssl"] = url.lower().startswith("https://")
    client.config.data["app.name"] = "radarr_cleanup"
    client.config.data["app.version"] = "0.2.0"
    client.authenticate({"Servers": [{"AccessToken": token, "address": url}]}, discover=False)
    if not client.config.data.get("auth.server"):
        raise CleanupError("Jellyfin authentication failed.")
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    combined = None
    fallback = JellyfinMatcher(radarr_client) if radarr_client is not None else None
    try:
        for user_id in users:
            selected = _jellyfin_user_eligibility(client, user_id, cutoff, fallback)
            if combined is None:
                combined = selected
            else:
                combined.exclusions.extend(selected.exclusions)
                combined.intersection_update(selected)
    finally:
        client.http.stop_session()
    return combined


def discover_eligible(env, *, radarr_client=None, logger=None):
    days = retention_days(env)
    service = env.get("MEDIA_SERVICE", "plex").lower()
    if service == "plex":
        if radarr_client is None:
            raise CleanupError("Radarr client is required for Plex discovery.")
        tags_started = time.perf_counter()
        radarr_tags = radarr_movie_tags(radarr_client)
        if logger is not None:
            logger.info(
                "Radarr tag and movie lookup: %.2fs (%d movie records).",
                time.perf_counter() - tags_started,
                len(radarr_tags),
            )
        return discover_plex(
            env,
            days,
            radarr_tags=radarr_tags,
            radarr_client=radarr_client,
            logger=logger,
        )
    if service == "jellyfin":
        return discover_jellyfin(env, days, radarr_client=radarr_client)
    raise CleanupError("MEDIA_SERVICE must be plex or jellyfin.")


def radarr_match(client, tmdb_value, *, movie_details=None):
    matches = client.get_movie(id_=positive_id(tmdb_value), tmdb=True)
    if not isinstance(matches, list):
        raise CleanupError("Radarr TMDB lookup must return a list.")
    if len(matches) != 1:
        return None
    match = matches[0]
    if positive_id(match.get("tmdbId")) != tmdb_value:
        raise CleanupError("Radarr returned a different movie TMDB identifier.")
    movie_id = positive_id(match.get("id"))
    if movie_details is not None:
        movie_details[movie_id] = match
    return movie_id


def deletion_limit(cli_value, env, name, default):
    if cli_value is not None:
        if cli_value < 0:
            raise CleanupError(f"{name} must be a non-negative integer; 0 disables that limit.")
        return cli_value
    raw = env.get(name, str(default))
    if not isinstance(raw, str) or not raw.isascii() or not raw.isdigit():
        raise CleanupError(f"{name} must be a non-negative integer; 0 disables that limit.")
    return int(raw)


def main(argv=None, *, env=None, discover=None, client_factory=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Permit unmonitoring and deletion. Default is read-only.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the full JSON report instead of activity messages.",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        help="Maximum files in one apply run (MAX_FILES or 10). 0 disables this limit.",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        help="Maximum bytes in one apply run (MAX_BYTES or 10 GB). 0 disables this limit.",
    )
    args = parser.parse_args(argv)
    mode = "apply" if args.apply else "preview"
    client = None
    logger, log_handler = None, None

    def report_result(report):
        if args.json:
            print(json.dumps(report, indent=2))
        log_report(logger, report, console=not args.json)

    try:
        if env is None:
            from dotenv import load_dotenv

            load_dotenv()
            env = os.environ
        env = dict(env)
        logger, log_handler = configure_logging(env)
        logger.info("Cleanup %s started.", mode)
        run_started = time.perf_counter()
        if not args.json:
            print(f"[INFO] Cleanup {mode} started.")
        max_files = deletion_limit(args.max_files, env, "MAX_FILES", 10)
        max_bytes = deletion_limit(args.max_bytes, env, "MAX_BYTES", 10_000_000_000)
        validate_config(env)
        client = (client_factory or create_radarr_client)(
            require_url(env, "RADARR_URL"), require_env(env, "RADARR_KEY")
        )
        if discover is None:

            def discover(env):
                return discover_eligible(env, radarr_client=client, logger=logger)

        discovery_started = time.perf_counter()
        eligible = discover(env)
        if logger is not None:
            logger.info("Discovery phase total: %.2fs.", time.perf_counter() - discovery_started)
        planning_started = time.perf_counter()
        plans, exclusions = [], list(getattr(eligible, "exclusions", []))
        plan_display = {}
        movie_by_id = {}
        for tmdb_value in sorted(eligible):
            tmdb_value = positive_id(tmdb_value)
            movie_id = radarr_match(client, tmdb_value, movie_details=movie_by_id)
            if movie_id is None:
                exclusions.append(f"Movie {tmdb_value} skipped: no unique Radarr match.")
                continue
            movie = movie_by_id.get(movie_id)
            if movie is None:
                movie = client.get_movie(id_=movie_id)
            selected, reasons = plan_movie(movie_id, movie, tmdb_value)
            selected, file_reasons = attach_file_metadata(client, selected)
            plans.extend(selected)
            exclusions.extend(reasons + file_reasons)
            for plan in selected:
                plan_display[plan.file_id] = {
                    "movie_title": str(movie.get("title") or "").strip(),
                    "year": movie.get("year")
                    if isinstance(movie.get("year"), int)
                    and not isinstance(movie.get("year"), bool)
                    else None,
                    "imdb_id": imdb_id(movie.get("imdbId")),
                }

        if logger is not None:
            logger.info(
                "Cleanup planning: %.2fs (%d planned files, %d exclusions).",
                time.perf_counter() - planning_started,
                len(plans),
                len(exclusions),
            )

        def revalidate(plan):
            try:
                fresh = discover(env)
            except CleanupError:
                raise
            except Exception as error:
                raise CleanupError(
                    "Fresh media eligibility discovery failed.",
                    phase="eligibility_discovery",
                    exception_type=type(error).__name__,
                ) from None

            try:
                matched_movie_id = radarr_match(client, plan.tmdb_id)
            except CleanupError:
                raise
            except Exception as error:
                raise CleanupError(
                    "Radarr movie mapping revalidation failed.",
                    phase="radarr_movie_mapping",
                    exception_type=type(error).__name__,
                ) from None

            return plan.tmdb_id in fresh and matched_movie_id == plan.movie_id

        def record_deleted_history(plan):
            if not getattr(eligible, "history_state_path", None):
                return
            completed_at = int(datetime.now(timezone.utc).timestamp())
            for event in eligible.history_records.get(plan.tmdb_id, []):
                if "keyless_key" in event:
                    complete_keyless_pending(
                        eligible.history_state_path,
                        plan.tmdb_id,
                        event["viewed_at"],
                        completed_at,
                    )
                else:
                    complete_pending(
                        eligible.history_state_path,
                        event["rating_key"],
                        event["viewed_at"],
                        completed_at,
                    )

        def record_deletion_history(plan):
            display = plan_display.get(plan.file_id, {})
            append_deletion(
                env.get("DELETION_HISTORY_FILE", "output/deletion-history.csv"),
                movie_title=display.get("movie_title") or f"Radarr movie {plan.movie_id}",
                year=display.get("year"),
                tmdb_id=plan.tmdb_id,
                imdb_id=display.get("imdb_id"),
                file_path=plan.identity.path,
                file_size=plan.identity.size,
                file_id=plan.file_id,
                movie_id=plan.movie_id,
            )

        # Plex plans are built from one complete discovery snapshot. Plex
        # history has a 2-7 day retention window, so repeating discovery and
        # Radarr membership reads for every file adds cost without useful value.
        # Jellyfin retains its existing per-file revalidation workflow.
        provider_revalidation = (
            revalidate if env.get("MEDIA_SERVICE", "plex").lower() == "jellyfin" else False
        )
        if logger is not None and args.apply and provider_revalidation is False:
            logger.info(
                "Executing the Plex queue snapshot without per-file rediscovery or metadata revalidation."
            )

        execution_started = time.perf_counter()
        results = execute_plans(
            client,
            plans,
            apply=args.apply,
            max_files=max_files,
            max_bytes=max_bytes,
            revalidate=provider_revalidation,
            on_deleted=record_deleted_history if args.apply else None,
            on_deleted_record=record_deletion_history if args.apply else None,
        )
        for result in results:
            display = plan_display.get(result.get("file_id"))
            if display:
                result["display"] = display
        if logger is not None:
            logger.info(
                "Plan execution: %.2fs (%d result records).",
                time.perf_counter() - execution_started,
                len(results),
            )
            logger.info("Total run time: %.2fs.", time.perf_counter() - run_started)
        report_result(
            {
                "mode": mode,
                "planned_files": len(plans),
                "planned_bytes": sum(p.identity.size for p in plans),
                "limits": {"max_files": max_files, "max_bytes": max_bytes},
                "results": results,
                "exclusions": exclusions,
                "plex_history": getattr(eligible, "history_summary", {}),
            }
        )
        return (
            1
            if any(
                r["status"] in {"blocked", "unconfirmed", "not_attempted"}
                or "history_state_error" in r
                or "deletion_history_error" in r
                for r in results
            )
            else 0
        )
    except CleanupError as error:
        report_result({"mode": mode, "status": "stopped", "reason": str(error)})
        return 1
    except Exception as error:
        report_result(
            {
                "mode": mode,
                "status": "stopped",
                "error_type": type(error).__name__,
                "reason": "Discovery or planning failed. No automatic mutation retry was made.",
            }
        )
        return 1
    finally:
        try:
            if client is not None:
                client.session.close()
        finally:
            if log_handler is not None:
                logger.removeHandler(log_handler)
                log_handler.close()


if __name__ == "__main__":
    raise SystemExit(main())
