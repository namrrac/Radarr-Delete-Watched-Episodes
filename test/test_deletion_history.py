import csv
import os
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from deletion_history import COLUMNS, append_deletion


def test_append_deletion_creates_header_and_quoted_rows(tmp_path):
    path = tmp_path / "output" / "deletion-history.csv"
    append_deletion(
        path,
        movie_title="Parks and Recreation",
        year=2020,
        tmdb_id=99,
        imdb_id="tt0000099",
        file_path="/movies/Parks and Recreation (2020)/file, name.mkv",
        file_size=123456,
        file_id=10,
        movie_id=5,
        deleted_at="2026-12-05T08:31:15-08:00",
    )
    append_deletion(
        path,
        movie_title="Second Movie",
        year=2021,
        tmdb_id=100,
        imdb_id=None,
        file_path="/movies/Second Movie (2021)/second.mkv",
        file_size=654321,
        file_id=11,
        movie_id=6,
        deleted_at="2026-12-05T08:32:15-08:00",
    )

    with path.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))

    assert tuple(rows[0]) == COLUMNS
    assert len(rows) == 2
    assert rows[0]["movie_title"] == "Parks and Recreation"
    assert rows[0]["year"] == "2020"
    assert rows[0]["tmdb_id"] == "99"
    assert rows[0]["imdb_id"] == "tt0000099"
    assert rows[0]["file_path"] == "/movies/Parks and Recreation (2020)/file, name.mkv"
    assert rows[0]["file_size_bytes"] == "123456"
    assert rows[0]["radarr_file_id"] == "10"
    assert rows[0]["radarr_movie_id"] == "5"
    assert rows[1]["imdb_id"] == ""


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="time.tzset is unavailable")
def test_append_deletion_uses_container_timezone(tmp_path):
    previous_tz = os.environ.get("TZ")
    os.environ["TZ"] = "America/Los_Angeles"
    time.tzset()
    path = tmp_path / "deletion-history.csv"
    try:
        append_deletion(
            path,
            movie_title="Local Time Test",
            year=2020,
            tmdb_id=99,
            imdb_id=None,
            file_path="/movies/Local Time Test/file.mkv",
            file_size=1,
            file_id=12,
            movie_id=6,
        )

        with path.open(newline="", encoding="utf-8") as stream:
            row = next(csv.DictReader(stream))

        recorded = datetime.fromisoformat(row["deleted_at"])
        expected = datetime.now(timezone.utc).astimezone()
        assert recorded.utcoffset() == expected.utcoffset()
        assert recorded.utcoffset() == datetime.now(ZoneInfo("America/Los_Angeles")).utcoffset()
    finally:
        if previous_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous_tz
        time.tzset()
