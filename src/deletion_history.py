"""Append confirmed movie-file deletions to a durable CSV audit trail."""

import csv
import os
from datetime import datetime, timezone
from pathlib import Path

COLUMNS = (
    "deleted_at",
    "movie_title",
    "year",
    "tmdb_id",
    "imdb_id",
    "file_path",
    "file_size_bytes",
    "radarr_file_id",
    "radarr_movie_id",
)


def append_deletion(
    path,
    *,
    movie_title,
    year,
    tmdb_id,
    imdb_id,
    file_path,
    file_size,
    file_id,
    movie_id,
    deleted_at=None,
):
    """Append one row per confirmed physical file deletion."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    stamp = deleted_at or datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    row = {
        "deleted_at": stamp,
        "movie_title": movie_title or f"Radarr movie {movie_id}",
        "year": year if isinstance(year, int) and not isinstance(year, bool) else "",
        "tmdb_id": tmdb_id,
        "imdb_id": imdb_id or "",
        "file_path": file_path,
        "file_size_bytes": file_size,
        "radarr_file_id": file_id,
        "radarr_movie_id": movie_id,
    }
    is_new = not target.exists() or target.stat().st_size == 0
    with target.open("a", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=COLUMNS, extrasaction="ignore")
        if is_new:
            writer.writeheader()
        writer.writerow(row)
        stream.flush()
        os.fsync(stream.fileno())
