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
    }


def _validate_state(state):
    if not isinstance(state, dict) or set(state) != {
        "version", "checkpoint", "pending", "completed"
    }:
        raise CleanupError("Plex history state has an invalid structure.")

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


def commit_history_batch(path, events):
    """
    Merge a fully validated batch of Plex history events and advance its checkpoint.

    Each event must be a dict containing positive integer rating_key and viewed_at
    values. The caller should only call this after fetching and validating all
    current episode metadata for the batch.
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

    if not batch:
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
                **(metadata or (
                    {
                        field: pending[field]
                        for field in metadata_fields
                        if field in pending
                    } if pending else {}
                )),
            }
        elif viewed_at == pending["viewed_at"] and metadata:
            pending.update(metadata)

    newest_event = max(viewed_at for _, viewed_at in batch)
    checkpoint = state["checkpoint"]
    state["checkpoint"] = max(checkpoint or newest_event, newest_event)

    _atomic_write(path, state)
    return state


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
