"""Append confirmed file deletions to a durable CSV audit trail."""

import csv
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


COLUMNS = (
    "deleted_at",
    "show_title",
    "episodes",
    "file_path",
    "file_size_bytes",
    "sonarr_file_id",
    "sonarr_series_id",
)


def append_deletion(
    path,
    *,
    show_title,
    episodes,
    file_path,
    file_size,
    file_id,
    series_id,
    deleted_at=None,
    timezone_name="America/Los_Angeles",
):
    """Append one row per confirmed physical file deletion."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    stamp = deleted_at or datetime.now(ZoneInfo(timezone_name)).isoformat(timespec="seconds")
    episode_text = "; ".join(
        f"S{season:02d}E{number:02d} - {title or 'Untitled'}"
        for season, number, title in episodes
    )
    row = {
        "deleted_at": stamp,
        "show_title": show_title or f"Sonarr series {series_id}",
        "episodes": episode_text,
        "file_path": file_path,
        "file_size_bytes": file_size,
        "sonarr_file_id": file_id,
        "sonarr_series_id": series_id,
    }
    is_new = not target.exists() or target.stat().st_size == 0
    with target.open("a", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=COLUMNS, extrasaction="ignore")
        if is_new:
            writer.writeheader()
        writer.writerow(row)
        stream.flush()
        os.fsync(stream.fileno())
