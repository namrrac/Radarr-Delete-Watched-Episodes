#!/usr/bin/env python3
"""Preview watched-episode cleanup; use --apply to permit file deletion."""

from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from uuid import UUID

from cleanup_plan import CleanupError, attach_file_metadata, execute_plans, plan_series, positive_id
from deletion_history import append_deletion
from jellyfin_match import JellyfinMatcher, relative_path, tvdb_id
from plex_history_state import (commit_history_batch, complete_pending, complete_keyless_pending, load_state, reconcile_keyless_history)
from run_logging import configure_logging, log_report
from sonarr_client import create_sonarr_client


class Eligibility(dict):
    """Eligible episode TVDB IDs by series, with read-only exclusion reasons."""

    def __init__(self):
        super().__init__()
        self.exclusions = []
        self.history_records = {}
        self.history_state_path = None
        self.history_summary = {}


def sonarr_series_tags(client):
    """Return recognized Sonarr tag labels indexed by unique TVDB series ID."""
    tags = client.get_tag()
    if not isinstance(tags, list):
        raise CleanupError("Sonarr tag lookup must return a list.")

    tag_ids = {}
    for tag in tags:
        if not isinstance(tag, dict) or not isinstance(tag.get("label"), str):
            raise CleanupError("Sonarr returned an invalid tag definition.")

        label = tag["label"].strip().casefold()
        if not label:
            raise CleanupError("Sonarr returned an empty tag label.")

        tag_id = positive_id(tag.get("id"))
        if label in tag_ids and tag_ids[label] != tag_id:
            raise CleanupError("Sonarr returned ambiguous tag labels.")

        tag_ids[label] = tag_id

    recognized = {
        label: tag_ids[label]
        for label in ("delete", "keep")
        if label in tag_ids
    }

    series_list = client.get_series()
    if not isinstance(series_list, list):
        raise CleanupError("Sonarr series lookup must return a list.")

    result = {}
    duplicates = set()

    for series in series_list:
        if not isinstance(series, dict) or series.get("tvdbId") in (None, ""):
            continue

        tvdb_id = positive_id(series["tvdbId"])
        series_tags = series.get("tags", [])

        if not isinstance(series_tags, list):
            raise CleanupError("Sonarr series tags must be a list.")

        assigned = {positive_id(tag_id) for tag_id in series_tags}
        labels = {
            label for label, tag_id in recognized.items()
            if tag_id in assigned
        }

        if tvdb_id in result:
            duplicates.add(tvdb_id)
        else:
            result[tvdb_id] = labels

    for tvdb_id in duplicates:
        result.pop(tvdb_id, None)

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


def validate_config(env):
    require_url(env, "SONARR_URL")
    require_env(env, "SONARR_KEY")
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
    elif not env.get("PLEX_LIBRARY", "TV Shows").strip():
        raise CleanupError("PLEX_LIBRARY cannot be empty.")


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


def _tvdb(guids):
    identifiers = set()
    for guid in guids or []:
        text = getattr(guid, "id", "")
        if isinstance(text, str) and text.startswith("tvdb://"):
            try:
                identifiers.add(positive_id(text.removeprefix("tvdb://")))
            except ValueError:
                return None
    return identifiers.pop() if len(identifiers) == 1 else None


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


def _sonarr_episode_tvdb(client, series_tvdb, season_number, episode_number, cache):
    """Resolve a missing Plex episode GUID through one unique Sonarr series/episode."""
    try:
        if isinstance(season_number, bool) or isinstance(episode_number, bool):
            raise ValueError()
        season = int(season_number)
        number = int(episode_number)
        if season < 0 or number <= 0:
            raise ValueError()
    except (TypeError, ValueError):
        return None

    identity = (series_tvdb, season, number)
    if identity in cache["resolved"]:
        return cache["resolved"][identity]

    if series_tvdb not in cache["series"]:
        matches = client.get_series(id_=series_tvdb, tvdb=True)
        if not isinstance(matches, list):
            raise CleanupError("Sonarr TVDB series lookup must return a list.")
        if len(matches) != 1:
            cache["series"][series_tvdb] = None
        else:
            series = matches[0]
            try:
                if positive_id(series.get("tvdbId")) != series_tvdb:
                    raise ValueError()
                cache["series"][series_tvdb] = positive_id(series.get("id"))
            except (AttributeError, TypeError, ValueError):
                cache["series"][series_tvdb] = None

    sonarr_series_id = cache["series"][series_tvdb]
    if sonarr_series_id is None:
        cache["resolved"][identity] = None
        return None

    if sonarr_series_id not in cache["episodes"]:
        episodes = client.get_episode(id_=sonarr_series_id, series=True)
        if not isinstance(episodes, list):
            raise CleanupError("Sonarr episode lookup must return a list.")
        cache["episodes"][sonarr_series_id] = episodes

    matches = [
        item for item in cache["episodes"][sonarr_series_id]
        if isinstance(item, dict)
        and not isinstance(item.get("seasonNumber"), bool)
        and not isinstance(item.get("episodeNumber"), bool)
        and item.get("seasonNumber") == season
        and item.get("episodeNumber") == number
    ]
    if len(matches) != 1:
        cache["resolved"][identity] = None
        return None

    episode = matches[0]
    try:
        if episode.get("seriesId") not in (None, sonarr_series_id):
            raise ValueError()
        episode_tvdb = positive_id(episode.get("tvdbId"))
    except (AttributeError, TypeError, ValueError):
        episode_tvdb = None

    cache["resolved"][identity] = episode_tvdb
    return episode_tvdb


def _plex_history_metadata(plex, rating_key, sonarr_client=None, sonarr_cache=None):
    """Fetch and validate one episode only when a history event is new or uncached."""
    episode = plex.fetchItem(rating_key)
    if (
        getattr(episode, "type", None) != "episode"
        or positive_id(getattr(episode, "ratingKey", None)) != rating_key
    ):
        raise CleanupError(
            f"Plex history item {rating_key} did not resolve to the expected episode."
        )

    raw_data = getattr(episode, "_data", None)
    raw_last_viewed = (
        raw_data.attrib.get("lastViewedAt") if raw_data is not None else None
    )
    try:
        last_viewed = positive_id(raw_last_viewed)
    except ValueError:
        last_viewed = None

    show = episode.show()
    series_id = _tvdb(getattr(show, "guids", []))
    episode_guids = getattr(episode, "guids", []) or []
    episode_tvdb_guids = [
        guid for guid in episode_guids
        if isinstance(getattr(guid, "id", None), str)
        and guid.id.startswith("tvdb://")
    ]
    episode_id = _tvdb(episode_guids)
    # Fall back only when the episode has no TVDB GUID at all. Conflicting or
    # malformed TVDB GUIDs remain excluded rather than being overridden.
    if series_id and not episode_tvdb_guids and sonarr_client is not None:
        episode_id = _sonarr_episode_tvdb(
            sonarr_client,
            series_id,
            getattr(episode, "seasonNumber", None),
            getattr(episode, "episodeNumber", None),
            sonarr_cache if sonarr_cache is not None else {
                "series": {}, "episodes": {}, "resolved": {}
            },
        )
    genres = sorted(
        {
            genre.tag
            for genre in (getattr(show, "genres", []) or [])
            if isinstance(getattr(genre, "tag", None), str)
        }
    )
    show_rating_key = positive_id(getattr(show, "ratingKey", None))
    metadata = None
    if series_id and episode_id:
        metadata = {
            "series_tvdb": series_id,
            "episode_tvdb": episode_id,
            "genres": genres,
            "show_rating_key": show_rating_key,
            # A Plex history event is itself Plex's watched decision. Do not
            # apply a second completion threshold using viewCount or viewOffset.
            "complete": True,
        }
    return episode, last_viewed, metadata


def _plex_retention_names(plex, record, cache):
    """Best-effort Plex titles for readable retention warnings."""
    rating_key = record.get("rating_key")
    show_rating_key = record.get("show_rating_key")
    try:
        rating_key = positive_id(rating_key)
        show_rating_key = positive_id(show_rating_key)
    except CleanupError:
        return None, None

    if rating_key not in cache["episodes"]:
        try:
            episode = plex.fetchItem(rating_key)
            title = getattr(episode, "title", None)
            cache["episodes"][rating_key] = title.strip() if isinstance(title, str) and title.strip() else None
        except Exception:
            cache["episodes"][rating_key] = None

    if show_rating_key not in cache["shows"]:
        try:
            show = plex.fetchItem(show_rating_key)
            title = getattr(show, "title", None)
            cache["shows"][show_rating_key] = title.strip() if isinstance(title, str) and title.strip() else None
        except Exception:
            cache["shows"][show_rating_key] = None

    return cache["shows"][show_rating_key], cache["episodes"][rating_key]


def _plex_episode_names(plex, rating_key, cache):
    """Best-effort Plex show and episode titles for metadata exclusions."""
    try:
        rating_key = positive_id(rating_key)
    except CleanupError:
        return None, None

    if rating_key not in cache["episodes"]:
        try:
            episode = plex.fetchItem(rating_key)
            title = getattr(episode, "title", None)
            cache["episodes"][rating_key] = (
                title.strip() if isinstance(title, str) and title.strip() else None
            )
            show = episode.show()
            show_rating_key = positive_id(getattr(show, "ratingKey", None))
            if show_rating_key not in cache["shows"]:
                show_title = getattr(show, "title", None)
                cache["shows"][show_rating_key] = (
                    show_title.strip()
                    if isinstance(show_title, str) and show_title.strip()
                    else None
                )
            cache["episode_shows"][rating_key] = show_rating_key
        except Exception:
            cache["episodes"].setdefault(rating_key, None)
            cache["episode_shows"].setdefault(rating_key, None)

    show_rating_key = cache["episode_shows"].get(rating_key)
    show_title = cache["shows"].get(show_rating_key) if show_rating_key else None
    return show_title, cache["episodes"].get(rating_key)


def _plex_show_metadata(plex, rating_key):
    """Refresh show-level identity and genres once per series, not per episode."""
    show = plex.fetchItem(rating_key)
    if (
        getattr(show, "type", None) != "show"
        or positive_id(getattr(show, "ratingKey", None)) != rating_key
    ):
        raise CleanupError(
            f"Plex item {rating_key} did not resolve to the expected show."
        )
    series_id = _tvdb(getattr(show, "guids", []))
    genres = {
        genre.tag
        for genre in (getattr(show, "genres", []) or [])
        if isinstance(getattr(genre, "tag", None), str)
    }
    return series_id, genres


def _normalized_series_title(value):
    return " ".join(str(value or "").casefold().split())


def _reconcile_keyless_sonarr(state_path, client):
    """Retry durable keyless Plex history against Sonarr's current records."""
    state = load_state(state_path)
    unresolved = state["keyless"]["unresolved"]
    if not unresolved:
        return state

    series_list = client.get_series()
    if not isinstance(series_list, list):
        raise CleanupError("Sonarr series lookup must return a list.")
    series_index = {}
    for series in series_list:
        if not isinstance(series, dict):
            continue
        series_id = positive_id(series.get("id"))
        aliases = [series.get("title", "")]
        aliases.extend(
            item.get("title", "") if isinstance(item, dict) else item
            for item in (series.get("alternateTitles") or [])
        )
        for alias in aliases:
            title_key = _normalized_series_title(alias)
            if title_key:
                series_index.setdefault(title_key, {})[series_id] = series

    episode_cache = {}
    resolutions = []
    for history_key, event in unresolved.items():
        matches = list(
            series_index.get(_normalized_series_title(event.get("series_title")), {}).values()
        )
        if len(matches) != 1:
            reason = "no Sonarr series title match" if not matches else "ambiguous Sonarr series title"
            resolutions.append({
                "history_key": history_key, "status": "unresolved", "reason": reason
            })
            continue

        series = matches[0]
        try:
            season = int(event.get("season_number"))
            number = int(event.get("episode_number"))
            if season < 0 or number <= 0:
                raise ValueError()
        except (TypeError, ValueError):
            resolutions.append({
                "history_key": history_key,
                "status": "unresolved",
                "reason": "missing or invalid season/episode number",
            })
            continue

        series_id = positive_id(series.get("id"))
        if series_id not in episode_cache:
            episodes = client.get_episode(id_=series_id, series=True)
            if not isinstance(episodes, list):
                raise CleanupError("Sonarr episode lookup must return a list.")
            episode_cache[series_id] = episodes
        matches = [
            item for item in episode_cache[series_id]
            if item.get("seasonNumber") == season and item.get("episodeNumber") == number
        ]
        if len(matches) != 1:
            reason = "Sonarr episode not found" if not matches else "ambiguous Sonarr episode"
            resolutions.append({
                "history_key": history_key, "status": "unresolved", "reason": reason
            })
            continue

        episode = matches[0]
        has_file_flag = episode.get("hasFile")
        episode_file_id = episode.get("episodeFileId")
        if has_file_flag is False and episode_file_id in (None, 0, "0"):
            resolutions.append({"history_key": history_key, "status": "no_file"})
            continue
        if (
            has_file_flag is not True
            or episode_file_id in (None, 0, "0")
        ):
            resolutions.append({
                "history_key": history_key,
                "status": "unresolved",
                "reason": "Sonarr file status is incomplete or inconsistent",
            })
            continue

        try:
            series_tvdb = positive_id(series.get("tvdbId"))
            episode_tvdb = positive_id(episode.get("tvdbId"))
        except CleanupError:
            resolutions.append({
                "history_key": history_key,
                "status": "unresolved",
                "reason": "Sonarr series or episode has no valid TVDB ID",
            })
            continue
        resolutions.append({
            "history_key": history_key,
            "status": "pending",
            "series_tvdb": series_tvdb,
            "episode_tvdb": episode_tvdb,
            "sonarr_title": series.get("title", event.get("series_title", "")),
            "sonarr_episode_title": episode.get("title", event.get("episode_title", "")),
        })

    return reconcile_keyless_history(state_path, resolutions) if resolutions else state


def discover_plex(env, days, sonarr_tags=None, *, sonarr_client=None, logger=None):
    """Discover watched episodes from Plex history, without scanning the library."""
    total_started = time.perf_counter()
    watch_policy(env, "plex")
    delete_default = env.get("DEFAULT_DELETE", "false").lower()
    if delete_default not in {"true", "false"}:
        raise CleanupError("DEFAULT_DELETE must be true or false.")

    url = require_url(env, "PLEX_URL")
    token = require_env(env, "PLEX_TOKEN")
    state_path = env.get(
        "PLEX_HISTORY_STATE_FILE", "output/plex-history-state.json"
    ).strip()
    if not state_path:
        raise CleanupError("PLEX_HISTORY_STATE_FILE cannot be empty.")

    from plexapi.server import PlexServer

    plex_started = time.perf_counter()
    plex = PlexServer(url, token, timeout=30)
    library = plex.library.section(env.get("PLEX_LIBRARY", "TV Shows"))
    section_id = positive_id(
        getattr(library, "key", None) or getattr(library, "sectionID", None)
    )
    state = load_state(state_path)
    checkpoint = state["checkpoint"]

    history_args = {"librarySectionID": section_id}
    if checkpoint is not None:
        # A one-day overlap catches events that become visible late or share a
        # checkpoint second. The state module deduplicates repeated events.
        history_args["mindate"] = datetime.fromtimestamp(
            max(1, checkpoint - 86400), timezone.utc
        )

    history_items = plex.history(**history_args)
    if logger is not None:
        logger.info(
            "Plex connection, library lookup and history request: %.2fs (%d history events).",
            time.perf_counter() - plex_started,
            len(history_items),
        )
    parse_started = time.perf_counter()
    history_events = {}
    keyless_events = {}
    for item in history_items:
        viewed_at = _plex_history_timestamp(getattr(item, "viewedAt", None))
        raw_rating_key = getattr(item, "ratingKey", None)
        if raw_rating_key not in (None, ""):
            rating_key = positive_id(raw_rating_key)
            history_events[rating_key] = max(
                viewed_at, history_events.get(rating_key, 0)
            )
            continue

        raw_data = getattr(item, "_data", None)
        attributes = getattr(raw_data, "attrib", {}) if raw_data is not None else {}
        history_key = attributes.get("historyKey")
        if not isinstance(history_key, str) or not history_key:
            history_key = (
                f"fallback:{viewed_at}:"
                f"{_normalized_series_title(attributes.get('grandparentTitle'))}:"
                f"{attributes.get('parentIndex', '')}:{attributes.get('index', '')}"
            )

        def optional_number(value):
            try:
                number = int(value)
                return number if number >= 0 else None
            except (TypeError, ValueError):
                return None

        keyless_events[history_key] = {
            "history_key": history_key,
            "viewed_at": viewed_at,
            "series_title": str(attributes.get("grandparentTitle") or ""),
            "episode_title": str(attributes.get("title") or ""),
            "season_number": optional_number(attributes.get("parentIndex")),
            "episode_number": optional_number(attributes.get("index")),
        }

    if logger is not None:
        logger.info(
            "Plex history parsing: %.2fs (%d rating-key events, %d keyless events).",
            time.perf_counter() - parse_started,
            len(history_events),
            len(keyless_events),
        )
    metadata_started = time.perf_counter()
    batch = []
    fetched_metadata = set()
    sonarr_episode_cache = {"series": {}, "episodes": {}, "resolved": {}}
    for rating_key, event_time in sorted(history_events.items()):
        key = str(rating_key)
        completed = state["completed"].get(key)
        if completed and event_time <= completed["viewed_at"]:
            batch.append({"rating_key": rating_key, "viewed_at": event_time})
            continue

        pending = state["pending"].get(key)
        has_cached_metadata = (
            pending
            and "series_tvdb" in pending
            and pending.get("complete") is True
            and pending.get("show_rating_key") not in (None, "", 0, "0")
        )
        if pending and event_time <= pending["viewed_at"] and has_cached_metadata:
            continue

        episode, last_viewed, metadata = _plex_history_metadata(
            plex, rating_key, sonarr_client, sonarr_episode_cache
        )
        effective_time = max(event_time, last_viewed or 0)
        event = {"rating_key": rating_key, "viewed_at": effective_time}
        if metadata:
            event.update(metadata)
        batch.append(event)
        fetched_metadata.add(rating_key)

    # Upgrade pending records written by the original state format. Once their
    # TVDB identity and genres are cached, later runs need not refetch every item.
    for key, record in state["pending"].items():
        rating_key = positive_id(key)
        if (
            (
                "series_tvdb" in record
                and record.get("complete") is True
                and record.get("show_rating_key") not in (None, "", 0, "0")
            )
            or rating_key in fetched_metadata
        ):
            continue
        episode, last_viewed, metadata = _plex_history_metadata(
            plex, rating_key, sonarr_client, sonarr_episode_cache
        )
        if metadata:
            batch.append(
                {
                    "rating_key": rating_key,
                    "viewed_at": max(record["viewed_at"], last_viewed or 0),
                    **metadata,
                }
            )
            fetched_metadata.add(rating_key)

    if logger is not None:
        logger.info(
            "Plex metadata hydration and state commit: %.2fs (%d metadata fetches, %d state updates).",
            time.perf_counter() - metadata_started,
            len(fetched_metadata),
            len(batch),
        )
    reconcile_started = time.perf_counter()
    if batch or keyless_events:
        commit_history_batch(
            state_path, batch, keyless_events=keyless_events.values()
        )
    if sonarr_client is not None:
        state = _reconcile_keyless_sonarr(state_path, sonarr_client)
    else:
        state = load_state(state_path)

    if logger is not None:
        logger.info(
            "Keyless Sonarr reconciliation: %.2fs (%d unresolved events after reconciliation).",
            time.perf_counter() - reconcile_started,
            len(state["keyless"]["unresolved"]),
        )
    eligibility_started = time.perf_counter()
    eligible = Eligibility()
    eligible.history_state_path = state_path
    eligible.history_summary = {
        "keyless_unresolved": len(state["keyless"]["unresolved"]),
        "keyless_no_file": sum(
            1 for item in state["keyless"]["resolved"].values()
            if item.get("status") == "no_file"
        ),
        "keyless_pending": len(state["keyless"]["pending"]),
    }
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    show_metadata_cache = {}
    retention_title_cache = {"shows": {}, "episodes": {}, "episode_shows": {}}

    for key, record in sorted(
        state["pending"].items(), key=lambda pair: (pair[1]["viewed_at"], pair[0])
    ):
        rating_key = positive_id(key)
        if "series_tvdb" not in record:
            show_title, episode_title = _plex_episode_names(
                plex, rating_key, retention_title_cache
            )
            if show_title and episode_title:
                identity = f"Plex series {show_title}, {episode_title}"
            else:
                identity = f"Plex episode {rating_key}"
            eligible.exclusions.append(
                f"{identity} retained: missing or ambiguous TVDB identifiers."
            )
            continue

        series_id = record["series_tvdb"]
        episode_id = record["episode_tvdb"]
        tags = (sonarr_tags or {}).get(series_id, set())

        if not record["complete"]:
            eligible.exclusions.append(
                f"Plex series {series_id}, episode {episode_id} retained: unwatched or in progress."
            )
            continue
        if "keep" in tags:
            eligible.exclusions.append(
                f"Series {series_id}, episode {episode_id} retained: Sonarr Keep tag."
            )
            continue

        try:
            show_rating_key = positive_id(record.get("show_rating_key"))
        except CleanupError:
            eligible.exclusions.append(
                f"Plex series {series_id}, episode {episode_id} retained: missing show metadata identity."
            )
            continue

        # Plex genres are show-level. Refresh each show once per discovery
        # rather than refetching every eligible episode independently.
        if show_rating_key not in show_metadata_cache:
            show_metadata_cache[show_rating_key] = _plex_show_metadata(
                plex, show_rating_key
            )
        current_series_id, current_genres = show_metadata_cache[show_rating_key]
        if current_series_id != series_id:
            eligible.exclusions.append(
                f"Plex series {series_id}, episode {episode_id} retained: current show identity changed or is ambiguous."
            )
            continue
        if "Keep" in current_genres:
            eligible.exclusions.append(
                f"Series {series_id}, episode {episode_id} retained: Keep genre."
            )
            continue
        if (
            delete_default == "false"
            and "Delete" not in current_genres
            and "delete" not in tags
        ):
            eligible.exclusions.append(
                f"Plex series {series_id}, episode {episode_id} retained: authorization policy."
            )
            continue

        # Only authorized shows need retention evaluation. This keeps
        # ordinary, non-targeted shows out of the retention warning stream.
        if datetime.fromtimestamp(record["viewed_at"], timezone.utc) >= cutoff:
            show_title, episode_title = _plex_retention_names(
                plex, record, retention_title_cache
            )
            if show_title and episode_title:
                identity = f"Plex series {show_title}, {episode_title}"
            else:
                identity = f"Plex series {series_id}, episode {episode_id}"
            eligible.exclusions.append(
                f"{identity} retained: inside retention."
            )
            continue

        eligible.setdefault(series_id, set()).add(episode_id)
        eligible.history_records.setdefault((series_id, episode_id), []).append(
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
        series_id = record["series_tvdb"]
        episode_id = record["episode_tvdb"]
        tags = (sonarr_tags or {}).get(series_id, set())
        if "keep" in tags:
            eligible.exclusions.append(
                f"Sonarr series {series_id}, episode {episode_id} retained: Sonarr Keep tag."
            )
            continue
        if delete_default == "false" and "delete" not in tags:
            eligible.exclusions.append(
                f"Sonarr series {series_id}, episode {episode_id} retained: Delete tag required for keyless Plex history."
            )
            continue
        if datetime.fromtimestamp(record["viewed_at"], timezone.utc) >= cutoff:
            eligible.exclusions.append(
                f"Sonarr series {series_id}, episode {episode_id} retained: inside retention."
            )
            continue
        eligible.setdefault(series_id, set()).add(episode_id)
        eligible.history_records.setdefault((series_id, episode_id), []).append(
            {"keyless_key": identity, "viewed_at": record["viewed_at"]}
        )

    if logger is not None:
        logger.info(
            "Plex eligibility evaluation: %.2fs (%d show metadata refreshes, %d eligible series, %d eligible episodes, %d exclusions).",
            time.perf_counter() - eligibility_started,
            len(show_metadata_cache),
            len(eligible),
            sum(len(items) for items in eligible.values()),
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
    series = list(
        jellyfin_items(
            client,
            user_id,
            {"Recursive": "true", "IncludeItemTypes": "Series", "Fields": "ProviderIds,Path"},
        )
    )
    series_by_id = {show["Id"]: show for show in series}
    resolved, inferred = {}, set()

    def mapping(episode):
        if episode["Id"] not in resolved:
            show = series_by_id.get(episode.get("SeriesId"))
            series_id = tvdb_id((show.get("ProviderIds") or {}).get("Tvdb")) if show else None
            episode_id = tvdb_id((episode.get("ProviderIds") or {}).get("Tvdb"))
            if series_id and episode_id:
                result = (series_id, episode_id)
            else:
                result = fallback.match(show, episode) if fallback and show else None
                if result is not None:
                    inferred.add(episode["Id"])
            resolved[episode["Id"]] = result
        return resolved[episode["Id"]]

    eligible = Eligibility()
    episodes = list(
        jellyfin_items(
            client,
            user_id,
            {
                "Recursive": "true",
                "IncludeItemTypes": "Episode",
                "Fields": "ProviderIds,Path,MediaSources",
                "IsMissing": "false",
            },
        )
    )
    for episode in episodes:
        identity = f"Jellyfin item {episode['Id']}"
        data = episode.get("UserData")
        show_data = series_by_id.get(episode.get("SeriesId"))
        show_user_data = show_data.get("UserData") if show_data is not None else None
        if not isinstance(data, dict) or not isinstance(show_user_data, dict):
            eligible.exclusions.append(f"{identity} retained: missing user metadata.")
            continue
        played = get_last_played_timestamp(data)
        if (
            show_user_data.get("IsFavorite") is not False
            or data.get("IsFavorite") is not False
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

        # Check watch eligibility before validating TVDB metadata or warning.
        match = mapping(episode)
        if match is None:
            episode_name = episode.get("Name") or episode["Id"]
            season, number = episode.get("ParentIndexNumber"), episode.get("IndexNumber")
            if type(season) is int and type(number) is int:
                episode_name = f"{episode_name} (S{season:02}E{number:02})"
            series_name = (
                show_data.get("Name")
                or episode.get("SeriesName")
                or episode.get("SeriesId")
                or "unknown series"
            )
            episode_id = tvdb_id((episode.get("ProviderIds") or {}).get("Tvdb"))
            if episode_id is None:
                eligible.exclusions.append(
                    f"Skipping Jellyfin episode '{episode_name}' in series '{series_name}': "
                    "missing episode TVDB identifier; no unambiguous Sonarr file fallback."
                )
            else:
                eligible.exclusions.append(
                    f"Jellyfin episode {episode_id} retained: no series TVDB mapping "
                    "or unambiguous Sonarr file fallback."
                )
            continue
        series_id, episode_id = match
        eligible.setdefault(series_id, set()).add(episode_id)
    if not eligible:
        return eligible
    # Audit every mapping, including unwatched copies, so an eligible episode
    # cannot bypass duplicate protection. Only blocked candidates need warnings.
    seen, duplicates = set(), set()
    for episode in episodes:
        match = mapping(episode)
        if match is None:
            continue
        if match in seen:
            duplicates.add(match)
        seen.add(match)
    seen_series, ambiguous_series = set(), set()
    for show in series:
        series_id = tvdb_id((show.get("ProviderIds") or {}).get("Tvdb"))
        if series_id is None and fallback:
            match = fallback.series(show)
            series_id = tvdb_id(match.get("tvdbId")) if match else None
        if series_id is not None:
            if series_id in seen_series:
                ambiguous_series.add(series_id)
            seen_series.add(series_id)
    for series_id in ambiguous_series:
        if eligible.pop(series_id, None):
            eligible.exclusions.append(
                f"Jellyfin series {series_id} retained: duplicate series TVDB mapping."
            )
    for series_id, episode_id in duplicates:
        candidates = eligible.get(series_id, set())
        if episode_id in candidates:
            candidates.discard(episode_id)
            eligible.exclusions.append(
                f"Jellyfin series {series_id}, episode {episode_id} retained: duplicate TVDB mapping."
            )
    # A conflicting/unmapped copy must not disappear from the duplicate
    # audit simply because its provider IDs or numbering cannot be resolved.
    seen_paths, duplicate_paths = set(), set()
    for episode in episodes:
        path = relative_path(episode.get("Path"), "/")
        if path is not None:
            if path in seen_paths:
                duplicate_paths.add(path)
            seen_paths.add(path)
    for episode in episodes:
        if episode["Id"] not in inferred:
            continue
        if relative_path(episode.get("Path"), "/") in duplicate_paths:
            series_id, episode_id = resolved[episode["Id"]]
            candidates = eligible.get(series_id, set())
            if episode_id in candidates:
                candidates.discard(episode_id)
                eligible.exclusions.append(
                    f"Jellyfin series {series_id}, episode {episode_id} retained: "
                    "duplicate Jellyfin file mapping."
                )
    return eligible


def discover_jellyfin(env, days, *, sonarr_client=None):
    users = jellyfin_users(env)
    url, token = require_url(env, "JELLYFIN_URL"), require_env(env, "JELLYFIN_TOKEN")
    from jellyfin_apiclient_python import JellyfinClient

    client = JellyfinClient()
    client.config.data["auth.ssl"] = url.lower().startswith("https://")
    client.config.data["app.name"] = "sonarr_cleanup"
    client.config.data["app.version"] = "0.2.0"
    client.authenticate({"Servers": [{"AccessToken": token, "address": url}]}, discover=False)
    if not client.config.data.get("auth.server"):
        raise CleanupError("Jellyfin authentication failed.")
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    combined = None
    fallback = JellyfinMatcher(sonarr_client) if sonarr_client is not None else None
    try:
        for user_id in users:
            selected = _jellyfin_user_eligibility(client, user_id, cutoff, fallback)
            if combined is None:
                combined = selected
            else:
                combined.exclusions.extend(selected.exclusions)
                for series_id in combined:
                    combined[series_id].intersection_update(selected.get(series_id, set()))
    finally:
        client.http.stop_session()
    return combined


def discover_eligible(env, *, sonarr_client=None, logger=None):
    days = retention_days(env)
    service = env.get("MEDIA_SERVICE", "plex").lower()
    if service == "plex":
        if sonarr_client is None:
            raise CleanupError("Sonarr client is required for Plex discovery.")
        tags_started = time.perf_counter()
        sonarr_tags = sonarr_series_tags(sonarr_client)
        if logger is not None:
            logger.info(
                "Sonarr tag and series lookup: %.2fs (%d series records).",
                time.perf_counter() - tags_started,
                len(sonarr_tags),
            )
        return discover_plex(
            env,
            days,
            sonarr_tags=sonarr_tags,
            sonarr_client=sonarr_client,
            logger=logger,
        )
    if service == "jellyfin":
        return discover_jellyfin(env, days, sonarr_client=sonarr_client)
    raise CleanupError("MEDIA_SERVICE must be plex or jellyfin.")


def sonarr_match(client, tvdb_id):
    matches = client.get_series(id_=positive_id(tvdb_id), tvdb=True)
    if not isinstance(matches, list):
        raise CleanupError("Sonarr TVDB lookup must return a list.")
    if len(matches) != 1:
        return None
    match = matches[0]
    if positive_id(match.get("tvdbId")) != tvdb_id:
        raise CleanupError("Sonarr returned a different series TVDB identifier.")
    return positive_id(match.get("id"))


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
        client = (client_factory or create_sonarr_client)(
            require_url(env, "SONARR_URL"), require_env(env, "SONARR_KEY")
        )
        if discover is None:

            def discover(env):
                return discover_eligible(env, sonarr_client=client, logger=logger)

        discovery_started = time.perf_counter()
        eligible = discover(env)
        if logger is not None:
            logger.info("Discovery phase total: %.2fs.", time.perf_counter() - discovery_started)
        planning_started = time.perf_counter()
        plans, exclusions, series_tvdb = [], list(getattr(eligible, "exclusions", [])), {}
        plan_display = {}
        series_records = client.get_series()
        if not isinstance(series_records, list):
            raise CleanupError("Sonarr series lookup must return a list.")
        series_by_id = {
            positive_id(item.get("id")): item
            for item in series_records
            if isinstance(item, dict) and item.get("id") not in (None, "")
        }
        for tvdb_id, episode_ids in sorted(eligible.items()):
            tvdb_id = positive_id(tvdb_id)
            if not episode_ids:
                continue
            series_id = sonarr_match(client, tvdb_id)
            if series_id is None:
                exclusions.append(f"Series {tvdb_id} skipped: no unique Sonarr match.")
                continue
            series_tvdb[series_id] = tvdb_id
            sonarr_episodes = client.get_episode(id_=series_id, series=True)
            selected, reasons = plan_series(series_id, sonarr_episodes, episode_ids)
            selected, file_reasons = attach_file_metadata(client, selected)
            plans.extend(selected)
            exclusions.extend(reasons + file_reasons)
            series_record = series_by_id.get(series_id, {})
            show_title = str(series_record.get("title") or "").strip()
            episode_by_id = {
                positive_id(item.get("id")): item
                for item in sonarr_episodes
                if isinstance(item, dict) and item.get("id") not in (None, "")
            }
            for plan in selected:
                episode_labels = []
                for episode_id, _ in plan.episodes:
                    episode = episode_by_id.get(episode_id, {})
                    season = episode.get("seasonNumber")
                    number = episode.get("episodeNumber")
                    if (
                        isinstance(season, int) and not isinstance(season, bool)
                        and season >= 0
                        and isinstance(number, int) and not isinstance(number, bool)
                        and number > 0
                    ):
                        episode_labels.append({
                            "season": season,
                            "number": number,
                            "title": str(episode.get("title") or "").strip(),
                        })
                plan_display[plan.file_id] = {
                    "show_title": show_title or f"Sonarr series {series_id}",
                    "episodes": episode_labels,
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
                tvdb_id = series_tvdb[plan.series_id]
                matched_series_id = sonarr_match(client, tvdb_id)
            except CleanupError:
                raise
            except Exception as error:
                raise CleanupError(
                    "Sonarr series mapping revalidation failed.",
                    phase="sonarr_series_mapping",
                    exception_type=type(error).__name__,
                ) from None

            return (
                all(tvdb in fresh.get(tvdb_id, set()) for _, tvdb in plan.episodes)
                and matched_series_id == plan.series_id
            )

        def record_deleted_history(plan):
            if not getattr(eligible, "history_state_path", None):
                return
            completed_at = int(datetime.now(timezone.utc).timestamp())
            tvdb_id = series_tvdb[plan.series_id]
            for _, episode_tvdb in plan.episodes:
                for event in eligible.history_records.get(
                    (tvdb_id, episode_tvdb), []
                ):
                    if "keyless_key" in event:
                        complete_keyless_pending(
                            eligible.history_state_path,
                            tvdb_id,
                            episode_tvdb,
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
            episodes = [
                (item["season"], item["number"], item["title"])
                for item in display.get("episodes", [])
            ]
            if not episodes:
                episodes = [(0, episode_id, f"Sonarr episode {episode_id}")
                            for episode_id, _ in plan.episodes]
            append_deletion(
                env.get("DELETION_HISTORY_FILE", "output/deletion-history.csv"),
                show_title=display.get("show_title") or f"Sonarr series {plan.series_id}",
                episodes=episodes,
                file_path=plan.identity.path,
                file_size=plan.identity.size,
                file_id=plan.file_id,
                series_id=plan.series_id,
            )

        # Plex plans are built from one complete discovery snapshot. Plex
        # history has a 2-7 day retention window, so repeating discovery and
        # Sonarr membership reads for every file adds cost without useful value.
        # Jellyfin retains its existing per-file revalidation workflow.
        provider_revalidation = (
            revalidate
            if env.get("MEDIA_SERVICE", "plex").lower() == "jellyfin"
            else False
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