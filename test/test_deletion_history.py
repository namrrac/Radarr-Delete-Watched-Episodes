import csv
from datetime import datetime
from zoneinfo import ZoneInfo

from deletion_history import COLUMNS, append_deletion


def test_append_deletion_creates_header_and_quoted_rows(tmp_path):
    path = tmp_path / "output" / "deletion-history.csv"
    append_deletion(
        path,
        show_title="Parks and Recreation",
        episodes=[(2, 23, "The Master Plan"), (2, 24, 'Freddy, "Spaghetti"')],
        file_path="/tv/Parks and Recreation/Season 02/file, name.mkv",
        file_size=123456,
        file_id=10,
        series_id=5,
        deleted_at="2026-12-05T08:31:15-08:00",
    )
    append_deletion(
        path,
        show_title="Parks and Recreation",
        episodes=[(1, 1, "Pilot")],
        file_path="/tv/Parks and Recreation/Season 01/pilot.mkv",
        file_size=654321,
        file_id=11,
        series_id=5,
        deleted_at="2026-12-05T08:32:15-08:00",
    )

    with path.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))

    assert tuple(rows[0]) == COLUMNS
    assert len(rows) == 2
    assert rows[0]["episodes"] == 'S02E23 - The Master Plan; S02E24 - Freddy, "Spaghetti"'
    assert rows[0]["file_path"] == "/tv/Parks and Recreation/Season 02/file, name.mkv"
    assert rows[0]["file_size_bytes"] == "123456"
    assert rows[1]["episodes"] == "S01E01 - Pilot"


def test_append_deletion_uses_configured_local_timezone(tmp_path):
    path = tmp_path / "deletion-history.csv"
    append_deletion(
        path,
        show_title="Local Time Test",
        episodes=[],
        file_path="/tv/Local Time Test/file.mkv",
        file_size=1,
        file_id=12,
        series_id=6,
        timezone_name="America/Los_Angeles",
    )

    with path.open(newline="", encoding="utf-8") as stream:
        row = next(csv.DictReader(stream))

    recorded = datetime.fromisoformat(row["deleted_at"])
    expected_offset = datetime.now(ZoneInfo("America/Los_Angeles")).utcoffset()
    assert recorded.utcoffset() == expected_offset
