"""Persistent, conservative state for incremental Plex playback history."""

import json
import os
import tempfile
from pathlib import Path

from cleanup_plan import CleanupError, positive_id


STATE_VERSION = 1


def _timestamp(value, name):
    if type(value) is not int or value <= 0:
        raise CleanupError(f"Invalid Plex history state: {name} must be a positive integer.")
    return value


def _rating_key(value):
    try:
        return positive_id(value)
    except (TypeError, ValueError):
        raise CleanupError(
            "Invalid Plex history state: rating key must be a positive integer."
        ) from None


def _empty_state():
    return {
        "version": STATE_VERSION,
        "checkpoint": None,
        "pending": {},
        "completed": {},
        "keyless": {"pending": {}, "unresolved": {}, "resolved": {}, "completed": {}},
    }


def _validate_state(state):
    if not isinstance(state, dict) or not {
        "version", "checkpoint", "pending", "completed"
    }.issubset(state) or not set(state).issubset({
        "version", "checkpoint", "pending", "completed", "keyless"
    }):
        raise CleanupError("Plex history state has an invalid structure.")
    state.setdefault(
        "keyless",
        {"pending": {}, "unresolved": {}, "resolved": {}, "completed": {}},
    )
    keyless = state["keyless"]
    if not isinstance(keyless, dict) or set(keyless) != {
        "pending", "unresolved", "resolved", "completed"
    }:
        raise CleanupError("Plex history state keyless section is invalid.")
    for section in keyless.values():
        if not isinstance(section, dict):
            raise CleanupError("Plex history state keyless records must be objects.")
    for history_key, record in keyless["unresolved"].items():
        if not isinstance(history_key, str) or not history_key or not isinstance(record, dict):
            raise CleanupError("Plex history state unresolved record is invalid.")
        _timestamp(record.get("viewed_at"), "unresolved viewed_at")
        for field in ("series_title", "episode_title"):
            if not isinstance(record.get(field), str):
                raise CleanupError("Plex history state unresolved title is invalid.")
    for section in ("pending", "completed"):
        for identity, record in keyless[section].items():
            if not isinstance(identity, str) or not isinstance(record, dict):
                raise CleanupError("Plex history state keyless playback record is invalid.")
            _rating_key(record.get("series_tvdb"))
            _rating_key(record.get("episode_tvdb"))
            _timestamp(record.get("viewed_at"), "keyless viewed_at")
            if section == "completed":
                _timestamp(record.get("completed_at"), "keyless completed_at")
    for history_key, record in keyless["resolved"].items():
        if not isinstance(history_key, str) or not isinstance(record, dict):
            raise CleanupError("Plex history state resolved record is invalid.")
        _timestamp(record.get("viewed_at"), "resolved viewed_at")

    if type(state["version"]) is not int or state["version"] != STATE_VERSION:
        raise CleanupError("Plex history state has an unsupported version.")

    checkpoint = state["checkpoint"]
    if checkpoint is not None:
        _timestamp(checkpoint, "checkpoint")

    for section in ("pending", "completed"):
        records = state[section]
        if not isinstance(records, dict):
            raise CleanupError(f"Plex history state {section} must be an object.")

        for key, record in records.items():
            rating_key = _rating_key(key)
            if not isinstance(record, dict):
                raise CleanupError(f"Plex history state {section} record is invalid.")

            expected = (
                {"rating_key", "viewed_at", "completed_at"}
                if section == "completed"
                else {"rating_key", "viewed_at"}
            )
            allowed = expected | (
                {"series_tvdb", "episode_tvdb", "genres", "show_rating_key", "complete"}
                if section == "pending"
                else set()
            )
            if not expected.issubset(record) or not set(record).issubset(allowed):
                raise CleanupError(f"Plex history state {section} record is incomplete.")

            if section == "pending" and set(record) != expected:
                metadata_fields = {
                    "series_tvdb", "episode_tvdb", "genres", "show_rating_key", "complete"
                }
                if not metadata_fields.issubset(record):
                    raise CleanupError("Plex history state pending metadata is incomplete.")
                for field in ("series_tvdb", "episode_tvdb", "show_rating_key"):
                    _rating_key(record[field])
                if not isinstance(record["genres"], list) or not all(
                    isinstance(item, str) for item in record["genres"]
                ):
                    raise CleanupError("Plex history state pending genres are invalid.")
                if type(record["complete"]) is not bool:
                    raise CleanupError("Plex history state pending completion flag is invalid.")

            if type(record["rating_key"]) is not int or record["rating_key"] != rating_key:
                raise CleanupError(f"Plex history state {section} rating key is inconsistent.")

            _timestamp(record["viewed_at"], f"{section} viewed_at")
            if section == "completed":
                _timestamp(record["completed_at"], "completed_at")

    return state


def load_state(path):
    """Load validated state, or return an empty state when the file is absent."""
    path = Path(path)

    try:
        with path.open("r", encoding="utf-8") as stream:
            state = json.load(stream)
    except FileNotFoundError:
        return _empty_state()
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CleanupError(f"Unable to read Plex history state: {exc}") from exc

    return _validate_state(state)


def _atomic_write(path, state):
    """Replace the state file atomically, using a temporary file in the same directory."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None

    try:
        descriptor, temporary_path = tempfile.mkstemp(
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=path.parent,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(state, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())

        os.replace(temporary_path, path)
        temporary_path = None

        # Persist the directory entry where supported.
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError as exc:
        raise CleanupError(f"Unable to save Plex history state: {exc}") from exc
    finally:
        if temporary_path is not None:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass


def commit_history_batch(path, events, *, keyless_events=()):
    """
    Merge a fully validated batch of Plex history events and advance its checkpoint.

    Rating-key events and keyless history events are persisted atomically with
    the shared checkpoint. Keyless events remain unresolved until Sonarr identity
    and file status have been checked.
    """
    state = load_state(path)
    batch = []

    # Validate the entire batch before changing or writing state.
    metadata_fields = {
        "series_tvdb", "episode_tvdb", "genres", "show_rating_key", "complete"
    }
    for event in events:
        if not isinstance(event, dict):
            raise CleanupError("Plex history returned an invalid event.")
        rating_key = _rating_key(event.get("rating_key"))
        viewed_at = _timestamp(event.get("viewed_at"), "event viewed_at")
        supplied = set(event) - {"rating_key", "viewed_at"}
        if supplied and supplied != metadata_fields:
            raise CleanupError("Plex history event metadata is incomplete.")
        if supplied:
            for field in ("series_tvdb", "episode_tvdb", "show_rating_key"):
                _rating_key(event[field])
            if not isinstance(event["genres"], list) or not all(
                isinstance(item, str) for item in event["genres"]
            ):
                raise CleanupError("Plex history event genres are invalid.")
            if type(event["complete"]) is not bool:
                raise CleanupError("Plex history event completion flag is invalid.")
        batch.append((rating_key, viewed_at, {field: event[field] for field in supplied}))

    keyless_batch = []
    for event in keyless_events:
        if not isinstance(event, dict):
            raise CleanupError("Plex returned an invalid keyless history event.")
        history_key = event.get("history_key")
        if not isinstance(history_key, str) or not history_key:
            raise CleanupError("Plex keyless history event has no history key.")
        viewed_at = _timestamp(event.get("viewed_at"), "keyless event viewed_at")
        if not isinstance(event.get("series_title"), str) or not isinstance(
            event.get("episode_title"), str
        ):
            raise CleanupError("Plex keyless history event titles are invalid.")
        keyless_batch.append((history_key, viewed_at, dict(event)))

    if not batch and not keyless_batch:
        return state

    for rating_key, viewed_at, metadata in batch:
        key = str(rating_key)
        completed = state["completed"].get(key)

        # Ignore old or repeated events for an already completed playback.
        if completed and viewed_at <= completed["viewed_at"]:
            continue

        pending = state["pending"].get(key)
        if pending is None or viewed_at > pending["viewed_at"]:
            state["pending"][key] = {
                "rating_key": rating_key,
                "viewed_at": viewed_at,
                **metadata,
            }
        elif viewed_at == pending["viewed_at"] and metadata:
            pending.update(metadata)

    for history_key, viewed_at, event in keyless_batch:
        keyless = state["keyless"]
        if (
            history_key in keyless["resolved"]
            or any(item.get("history_key") == history_key for item in keyless["pending"].values())
            or any(item.get("history_key") == history_key for item in keyless["completed"].values())
        ):
            continue
        existing = keyless["unresolved"].get(history_key)
        if existing is None or viewed_at >= existing["viewed_at"]:
            state["keyless"]["unresolved"][history_key] = event

    newest_event = max(
        [viewed_at for _, viewed_at, _ in batch]
        + [viewed_at for _, viewed_at, _ in keyless_batch]
    )
    checkpoint = state["checkpoint"]
    state["checkpoint"] = max(checkpoint or newest_event, newest_event)

    _atomic_write(path, state)
    return state



def reconcile_keyless_history(path, resolutions):
    """Move durable keyless events into pending, resolved-no-file, or unresolved."""
    state = load_state(path)
    for result in resolutions:
        if not isinstance(result, dict):
            raise CleanupError("Invalid keyless reconciliation result.")
        history_key = result.get("history_key")
        status = result.get("status")
        if not isinstance(history_key, str) or status not in {
            "pending", "no_file", "unresolved"
        }:
            raise CleanupError("Invalid keyless reconciliation status.")
        original = state["keyless"]["unresolved"].get(history_key)
        if original is None:
            continue
        if status == "unresolved":
            original["reason"] = str(result.get("reason", "identity unresolved"))
            continue
        state["keyless"]["unresolved"].pop(history_key)
        if status == "no_file":
            state["keyless"]["resolved"][history_key] = {
                "viewed_at": original["viewed_at"],
                "status": "no_file",
                "series_title": original["series_title"],
                "episode_title": original["episode_title"],
            }
            continue

        series_tvdb = _rating_key(result.get("series_tvdb"))
        episode_tvdb = _rating_key(result.get("episode_tvdb"))
        viewed_at = original["viewed_at"]
        identity = f"{series_tvdb}:{episode_tvdb}"
        completed = state["keyless"]["completed"].get(identity)
        if completed and viewed_at <= completed["viewed_at"]:
            state["keyless"]["resolved"][history_key] = {
                "viewed_at": viewed_at, "status": "already_completed"
            }
            continue
        pending = state["keyless"]["pending"].get(identity)
        if pending is None or viewed_at >= pending["viewed_at"]:
            state["keyless"]["pending"][identity] = {
                "series_tvdb": series_tvdb,
                "episode_tvdb": episode_tvdb,
                "viewed_at": viewed_at,
                "history_key": history_key,
                "series_title": original["series_title"],
                "episode_title": original["episode_title"],
                "season_number": original.get("season_number"),
                "episode_number": original.get("episode_number"),
                "sonarr_title": result.get("sonarr_title", original["series_title"]),
                "sonarr_episode_title": result.get(
                    "sonarr_episode_title", original["episode_title"]
                ),
            }
        else:
            state["keyless"]["resolved"][history_key] = {
                "viewed_at": viewed_at, "status": "superseded"
            }
    _atomic_write(path, state)
    return state


def complete_keyless_pending(path, series_tvdb, episode_tvdb, viewed_at, completed_at):
    """Complete a keyless Plex playback only after Sonarr confirms file deletion."""
    state = load_state(path)
    series_tvdb = _rating_key(series_tvdb)
    episode_tvdb = _rating_key(episode_tvdb)
    viewed_at = _timestamp(viewed_at, "viewed_at")
    completed_at = _timestamp(completed_at, "completed_at")
    identity = f"{series_tvdb}:{episode_tvdb}"
    pending = state["keyless"]["pending"].get(identity)
    if pending is None or pending["viewed_at"] != viewed_at:
        return False
    state["keyless"]["pending"].pop(identity)
    state["keyless"]["completed"][identity] = {
        "series_tvdb": series_tvdb,
        "episode_tvdb": episode_tvdb,
        "viewed_at": viewed_at,
        "completed_at": completed_at,
        "history_key": pending.get("history_key"),
    }
    history_key = pending.get("history_key")
    if history_key:
        state["keyless"]["resolved"][history_key] = {
            "viewed_at": viewed_at, "status": "deleted"
        }
    _atomic_write(path, state)
    return True

def complete_pending(path, rating_key, viewed_at, completed_at):
    """
    Mark one exact pending playback as completed after a confirmed deletion result.

    Returns False if the pending record is absent or has since been superseded
    by a newer playback event.
    """
    state = load_state(path)
    rating_key = _rating_key(rating_key)
    viewed_at = _timestamp(viewed_at, "viewed_at")
    completed_at = _timestamp(completed_at, "completed_at")
    key = str(rating_key)

    pending = state["pending"].get(key)
    if pending is None or pending["viewed_at"] != viewed_at:
        return False

    state["pending"].pop(key)
    state["completed"][key] = {
        "rating_key": rating_key,
        "viewed_at": viewed_at,
        "completed_at": completed_at,
    }
    _atomic_write(path, state)
    return True
