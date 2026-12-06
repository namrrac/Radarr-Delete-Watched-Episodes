"""Persistent, conservative state for incremental Plex movie playback history."""

import json
import os
import tempfile
from pathlib import Path

from cleanup_plan import CleanupError, positive_id

STATE_VERSION = 1

METADATA_FIELDS = {"tmdb", "imdb", "genres", "complete"}
KEYLESS_EVENT_FIELDS = {"history_key", "viewed_at", "title", "year"}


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


def _imdb(value):
    if value is None:
        return None
    if not isinstance(value, str) or not value.startswith("tt") or not value[2:].isdigit():
        raise CleanupError("Invalid Plex history state: IMDb ID is invalid.")
    return value


def _year(value):
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise CleanupError("Invalid Plex history state: year is invalid.")
    return value


def _empty_state():
    return {
        "version": STATE_VERSION,
        "checkpoint": None,
        "checkpoints": {},
        "pending": {},
        "completed": {},
        "keyless": {"pending": {}, "unresolved": {}, "resolved": {}, "completed": {}},
    }


def _validate_metadata(record):
    for field in ("tmdb",):
        _rating_key(record[field])
    _imdb(record["imdb"])
    if not isinstance(record["genres"], list) or not all(
        isinstance(item, str) for item in record["genres"]
    ):
        raise CleanupError("Plex history state pending genres are invalid.")
    if type(record["complete"]) is not bool:
        raise CleanupError("Plex history state pending completion flag is invalid.")


def _validate_state(state):
    if (
        not isinstance(state, dict)
        or not {"version", "checkpoint", "pending", "completed"}.issubset(state)
        or not set(state).issubset(
            {"version", "checkpoint", "checkpoints", "pending", "completed", "keyless"}
        )
    ):
        raise CleanupError("Plex history state has an invalid structure.")
    state.setdefault("checkpoints", {})
    checkpoints = state["checkpoints"]
    if not isinstance(checkpoints, dict):
        raise CleanupError("Plex history state checkpoints must be an object.")
    for section_id, checkpoint in checkpoints.items():
        try:
            positive_id(section_id)
        except ValueError:
            raise CleanupError("Plex history state checkpoint section ID is invalid.") from None
        _timestamp(checkpoint, "checkpoint")
    state.setdefault(
        "keyless",
        {"pending": {}, "unresolved": {}, "resolved": {}, "completed": {}},
    )
    keyless = state["keyless"]
    if not isinstance(keyless, dict) or set(keyless) != {
        "pending",
        "unresolved",
        "resolved",
        "completed",
    }:
        raise CleanupError("Plex history state keyless section is invalid.")
    for section in keyless.values():
        if not isinstance(section, dict):
            raise CleanupError("Plex history state keyless records must be objects.")
    for history_key, record in keyless["unresolved"].items():
        if not isinstance(history_key, str) or not history_key or not isinstance(record, dict):
            raise CleanupError("Plex history state unresolved record is invalid.")
        _timestamp(record.get("viewed_at"), "unresolved viewed_at")
        if not isinstance(record.get("title"), str):
            raise CleanupError("Plex history state unresolved title is invalid.")
        _year(record.get("year"))
    for section in ("pending", "completed"):
        for identity, record in keyless[section].items():
            if not isinstance(identity, str) or not isinstance(record, dict):
                raise CleanupError("Plex history state keyless playback record is invalid.")
            _rating_key(record.get("tmdb"))
            _timestamp(record.get("viewed_at"), "keyless viewed_at")
            if not isinstance(record.get("title"), str):
                raise CleanupError("Plex history state keyless title is invalid.")
            _year(record.get("year"))
            if not isinstance(record.get("history_key"), str) or not record["history_key"]:
                raise CleanupError("Plex history state keyless history key is invalid.")
            if section == "completed":
                _timestamp(record.get("completed_at"), "keyless completed_at")
    for history_key, record in keyless["resolved"].items():
        if not isinstance(history_key, str) or not isinstance(record, dict):
            raise CleanupError("Plex history state resolved record is invalid.")
        _timestamp(record.get("viewed_at"), "resolved viewed_at")
        if not isinstance(record.get("status"), str):
            raise CleanupError("Plex history state resolved status is invalid.")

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
            allowed = expected | (METADATA_FIELDS if section == "pending" else set())
            if not expected.issubset(record) or not set(record).issubset(allowed):
                raise CleanupError(f"Plex history state {section} record is incomplete.")

            if section == "pending" and set(record) != expected:
                if not METADATA_FIELDS.issubset(record):
                    raise CleanupError("Plex history state pending metadata is incomplete.")
                _validate_metadata(record)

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
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
        except OSError:
            return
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


def _validate_event_metadata(event):
    supplied = set(event) - {"rating_key", "viewed_at"}
    if supplied and supplied != METADATA_FIELDS:
        raise CleanupError("Plex history event metadata is incomplete.")
    if supplied:
        _validate_metadata(event)


def commit_history_batch(path, events, *, keyless_events=(), checkpoints=None):
    """
    Merge a fully validated batch of Plex history events and advance its checkpoint.

    Rating-key events and keyless history events are persisted atomically with
    the shared checkpoint. Keyless events remain unresolved until Radarr identity
    and file status have been checked. Per-library checkpoints are updated when
    supplied so adding a Plex library backfills only that library's unseen history.
    """
    state = load_state(path)
    batch = []

    # Validate the entire batch before changing or writing state.
    for event in events:
        if not isinstance(event, dict):
            raise CleanupError("Plex history returned an invalid event.")
        rating_key = _rating_key(event.get("rating_key"))
        viewed_at = _timestamp(event.get("viewed_at"), "event viewed_at")
        _validate_event_metadata(event)
        supplied = set(event) - {"rating_key", "viewed_at"}
        batch.append((rating_key, viewed_at, {field: event[field] for field in supplied}))

    keyless_batch = []
    for event in keyless_events:
        if not isinstance(event, dict):
            raise CleanupError("Plex returned an invalid keyless history event.")
        history_key = event.get("history_key")
        if not isinstance(history_key, str) or not history_key:
            raise CleanupError("Plex keyless history event has no history key.")
        if set(event) != KEYLESS_EVENT_FIELDS:
            raise CleanupError("Plex keyless history event metadata is incomplete.")
        viewed_at = _timestamp(event.get("viewed_at"), "keyless event viewed_at")
        if not isinstance(event.get("title"), str):
            raise CleanupError("Plex keyless history event title is invalid.")
        _year(event.get("year"))
        keyless_batch.append((history_key, viewed_at, dict(event)))

    checkpoint_updates = {}
    for section_id, viewed_at in (checkpoints or {}).items():
        try:
            section_id = str(positive_id(section_id))
        except ValueError:
            raise CleanupError("Plex history checkpoint section ID is invalid.") from None
        checkpoint_updates[section_id] = _timestamp(viewed_at, "checkpoint")

    if not batch and not keyless_batch and not checkpoint_updates:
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

    for section_id, viewed_at in checkpoint_updates.items():
        existing = state["checkpoints"].get(section_id)
        state["checkpoints"][section_id] = max(existing or viewed_at, viewed_at)

    newest_event = max(
        [viewed_at for _, viewed_at, _ in batch]
        + [viewed_at for _, viewed_at, _ in keyless_batch]
        + list(checkpoint_updates.values())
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
        if not isinstance(history_key, str) or status not in {"pending", "no_file", "unresolved"}:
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
            }
            continue

        tmdb = _rating_key(result.get("tmdb"))
        viewed_at = original["viewed_at"]
        identity = str(tmdb)
        completed = state["keyless"]["completed"].get(identity)
        if completed and viewed_at <= completed["viewed_at"]:
            state["keyless"]["resolved"][history_key] = {
                "viewed_at": viewed_at,
                "status": "already_completed",
            }
            continue
        pending = state["keyless"]["pending"].get(identity)
        if pending is None or viewed_at >= pending["viewed_at"]:
            state["keyless"]["pending"][identity] = {
                "tmdb": tmdb,
                "viewed_at": viewed_at,
                "history_key": history_key,
                "title": original["title"],
                "year": original.get("year"),
                "radarr_title": result.get("radarr_title", original["title"]),
            }
        else:
            state["keyless"]["resolved"][history_key] = {
                "viewed_at": viewed_at,
                "status": "superseded",
            }
    _atomic_write(path, state)
    return state


def complete_keyless_pending(path, tmdb, viewed_at, completed_at):
    """Complete a keyless Plex playback only after Radarr confirms file deletion."""
    state = load_state(path)
    tmdb = _rating_key(tmdb)
    viewed_at = _timestamp(viewed_at, "viewed_at")
    completed_at = _timestamp(completed_at, "completed_at")
    identity = str(tmdb)
    pending = state["keyless"]["pending"].get(identity)
    if pending is None or pending["viewed_at"] != viewed_at:
        return False
    state["keyless"]["pending"].pop(identity)
    state["keyless"]["completed"][identity] = {
        "tmdb": tmdb,
        "viewed_at": viewed_at,
        "completed_at": completed_at,
        "history_key": pending["history_key"],
        "title": pending["title"],
        "year": pending.get("year"),
    }
    history_key = pending["history_key"]
    state["keyless"]["resolved"][history_key] = {"viewed_at": viewed_at, "status": "deleted"}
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
