"""Pure movie-level planning and the explicitly enabled mutation boundary."""

from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import PurePosixPath, PureWindowsPath


class CleanupError(ValueError):
    """A locally generated, credential-free reason safe for user reports."""

    def __init__(
        self, message="Cleanup planning failed closed.", *, phase=None, exception_type=None
    ):
        super().__init__(message)
        self.phase = phase
        self.exception_type = exception_type


@dataclass(frozen=True)
class FileIdentity:
    path: str
    size: int
    date_added: str


@dataclass(frozen=True)
class FilePlan:
    movie_id: int
    file_id: int
    tmdb_id: int
    identity: FileIdentity | None = None


def positive_id(value) -> int:
    if isinstance(value, bool):
        raise CleanupError("A positive numeric ID is required.")
    text = str(value)
    if not text.isascii() or not text.isdigit() or int(text) <= 0:
        raise CleanupError("A positive numeric ID is required.")
    return int(text)


def _movie_file_id(movie):
    raw = movie.get("movieFileId")
    if raw in (None, 0, "0") and isinstance(movie.get("movieFile"), dict):
        raw = movie["movieFile"].get("id")
    return positive_id(raw)


def plan_movie(movie_id, movie, eligible_tmdb_id):
    """Require one complete, unambiguous Radarr movie/file relationship."""
    movie_id = positive_id(movie_id)
    eligible_tmdb_id = positive_id(eligible_tmdb_id)
    try:
        if not isinstance(movie, dict):
            raise CleanupError
        if positive_id(movie.get("id")) != movie_id:
            raise CleanupError
        tmdb_id = positive_id(movie.get("tmdbId"))
        if tmdb_id != eligible_tmdb_id:
            raise CleanupError
        if type(movie.get("hasFile")) is not bool:
            raise CleanupError
        if movie["hasFile"] is False:
            # A movie without a file is outside cleanup. Inconsistent file
            # fields still fail closed rather than being silently ignored.
            if movie.get("movieFileId") not in (None, 0, "0"):
                raise CleanupError
            if movie.get("movieFile") not in (None, {}):
                raise CleanupError
            return [], []
        file_id = _movie_file_id(movie)
    except (AttributeError, TypeError, ValueError):
        return [], [f"Movie {movie_id} skipped: incomplete or ambiguous movie metadata."]
    return [FilePlan(movie_id, file_id, tmdb_id)], []


def file_identity(data, *, file_id, movie_id):
    if not isinstance(data, dict):
        raise CleanupError("Missing Radarr file metadata.")
    if positive_id(data.get("id")) != file_id or positive_id(data.get("movieId")) != movie_id:
        raise CleanupError("Radarr file identity does not match its movie relationship.")
    path, date_added = data.get("path"), data.get("dateAdded")
    size = data.get("size")
    if (
        not isinstance(path, str)
        or not path.strip()
        or not isinstance(date_added, str)
        or not date_added.strip()
    ):
        raise CleanupError("Incomplete Radarr file fingerprint.")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise CleanupError("Radarr file size must be a positive integer.")
    if not PurePosixPath(path).is_absolute() and not PureWindowsPath(path).is_absolute():
        raise CleanupError("Radarr file path must be absolute.")
    try:
        stamp = datetime.fromisoformat(date_added.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError
    except ValueError:
        raise CleanupError("Radarr file import date must have a valid timezone.") from None
    return FileIdentity(path, size, date_added)


def attach_file_metadata(client, plans):
    selected, reasons = [], []
    for plan in plans:
        try:
            identity = file_identity(
                client.get_movie_file(plan.file_id),
                file_id=plan.file_id,
                movie_id=plan.movie_id,
            )
        except ValueError:
            reasons.append(
                f"Movie {plan.movie_id}, file {plan.file_id} retained: invalid file metadata."
            )
            continue
        selected.append(replace(plan, identity=identity))
    return selected, reasons


def operation_report(plan, status, **extra):
    return {**asdict(plan), "status": status, **extra}


def _confirm_movie(client, plan):
    movie = client.get_movie(id_=plan.movie_id)
    if not isinstance(movie, dict):
        raise CleanupError("Radarr returned an invalid movie record.")
    if positive_id(movie.get("id")) != plan.movie_id:
        raise CleanupError("Radarr returned a different movie identifier.")
    if positive_id(movie.get("tmdbId")) != plan.tmdb_id:
        raise CleanupError("Radarr TMDB identity changed.")
    if _movie_file_id(movie) != plan.file_id:
        raise CleanupError("Radarr file membership changed.")
    return movie


def unmonitor_movie(client, plan):
    """Unmonitor one movie and confirm the resulting state with a fresh GET."""
    movie = _confirm_movie(client, plan)
    if movie.get("monitored") is not False:
        updated = dict(movie)
        updated["monitored"] = False
        try:
            client.upd_movie(updated)
        except Exception:
            # The GET below is authoritative; never retry the mutation.
            pass
    confirmed = client.get_movie(id_=plan.movie_id)
    if (
        not isinstance(confirmed, dict)
        or positive_id(confirmed.get("id")) != plan.movie_id
        or confirmed.get("monitored") is not False
    ):
        raise CleanupError("Radarr did not confirm unmonitoring.")


def execute_plans(
    client,
    plans,
    *,
    apply=False,
    max_files=10,
    max_bytes=10_000_000_000,
    revalidate=None,
    on_deleted=None,
    on_deleted_record=None,
):
    """Execute one prebuilt queue, optionally revalidating each file.

    Revalidation is available for providers/workflows that need it. Passing
    False deliberately uses the queue snapshot without per-file rediscovery or
    Radarr metadata reads. There is no cross-provider transaction.
    A zero limit disables only that cap.
    """
    for name, limit in (("max_files", max_files), ("max_bytes", max_bytes)):
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise CleanupError(f"{name} must be a non-negative integer; 0 disables that limit.")
    plans = tuple(plans)
    if len({p.file_id for p in plans}) != len(plans):
        raise CleanupError("Duplicate file operations are not permitted.")
    if not apply:
        return [
            operation_report(p, "preview", reason="The movie has eligible watch evidence.")
            for p in plans
        ]
    if (revalidate is None or (revalidate is not False and not callable(revalidate))) or any(
        p.identity is None for p in plans
    ):
        raise CleanupError("Apply requires file fingerprints and an explicit revalidation policy.")
    if (max_files > 0 and len(plans) > max_files) or (
        max_bytes > 0 and sum(p.identity.size for p in plans) > max_bytes
    ):
        raise CleanupError("The plan exceeds a deletion limit. No changes were made.")

    def check(plan, prefix):
        def call(step, label, callback):
            try:
                return callback()
            except CleanupError as error:
                if error.phase:
                    error.phase = f"{prefix}_{error.phase}"
                else:
                    error.phase = f"{prefix}_{step}"
                raise
            except Exception as error:
                raise CleanupError(
                    f"{label} failed.",
                    phase=f"{prefix}_{step}",
                    exception_type=type(error).__name__,
                ) from None

        if (
            call("eligibility", "Media eligibility revalidation", lambda: revalidate(plan))
            is not True
        ):
            raise CleanupError(
                "Media eligibility or Radarr movie mapping changed.",
                phase=f"{prefix}_eligibility",
            )
        fresh = call(
            "radarr_movie_lookup",
            "Radarr movie lookup",
            lambda: client.get_movie(id_=plan.movie_id),
        )
        rechecked, _ = call(
            "radarr_movie_membership",
            "Radarr movie membership validation",
            lambda: plan_movie(plan.movie_id, fresh, plan.tmdb_id),
        )
        if replace(plan, identity=None) not in rechecked:
            raise CleanupError(
                "Radarr movie or file membership changed.",
                phase=f"{prefix}_radarr_movie_membership",
            )
        file_data = call(
            "radarr_file_metadata",
            "Radarr movie-file lookup",
            lambda: client.get_movie_file(plan.file_id),
        )
        identity = call(
            "radarr_file_fingerprint",
            "Radarr file fingerprint validation",
            lambda: file_identity(file_data, file_id=plan.file_id, movie_id=plan.movie_id),
        )
        if identity != plan.identity:
            raise CleanupError(
                "Radarr file fingerprint changed.",
                phase=f"{prefix}_radarr_file_fingerprint",
            )

    results = []
    for plan in plans:
        changed, attempted, phase = 0, False, "revalidation"
        try:
            if revalidate is not False:
                check(plan, "revalidation")
            phase, attempted = "unmonitor", True
            unmonitor_movie(client, plan)
            changed = 1
            # Revalidating workflows repeat the read-only check after unmonitoring.
            if revalidate is not False:
                phase = "revalidation_before_delete"
                check(plan, "revalidation_before_delete")
            phase = "delete"
            client.del_movie_file(plan.file_id)
            results.append(operation_report(plan, "deleted", unmonitor_calls_confirmed=changed))
            for callback, error_key in (
                (on_deleted_record, "deletion_history_error"),
                (on_deleted, "history_state_error"),
            ):
                if callback is None:
                    continue
                try:
                    callback(plan)
                except Exception as error:
                    # The remote deletion is confirmed, so preserve that result.
                    # Stop before another plan if local post-delete state cannot be saved.
                    results[-1][error_key] = type(error).__name__
                    break
            if any(key in results[-1] for key in ("history_state_error", "deletion_history_error")):
                break
        except Exception as error:
            status = "unconfirmed" if attempted else "blocked"
            # Never expose raw SDK exceptions, URLs or authentication material.
            reason = (
                str(error)
                if isinstance(error, CleanupError)
                else "An API call failed or returned invalid data."
            )
            phase = getattr(error, "phase", None) or phase
            details = {}
            exception_type = getattr(error, "exception_type", None)
            if exception_type is None and not isinstance(error, CleanupError):
                exception_type = type(error).__name__
            if exception_type:
                details["exception_type"] = exception_type
            results.append(
                operation_report(
                    plan,
                    status,
                    phase=phase,
                    unmonitor_calls_confirmed=changed,
                    reason=f"{reason} Inspect remote state before another apply run.",
                    **details,
                )
            )
            break
    results.extend(operation_report(p, "not_attempted") for p in plans[len(results) :])
    return results
