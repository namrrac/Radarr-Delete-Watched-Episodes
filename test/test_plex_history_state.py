import json

import pytest

from cleanup_plan import CleanupError
from plex_history_state import (
    commit_history_batch,
    complete_pending,
    load_state,
)


def test_missing_state_starts_empty(tmp_path):
    state = load_state(tmp_path / "history.json")

    assert state == {
        "version": 1,
        "checkpoint": None,
        "pending": {},
        "completed": {},
    }


def test_batch_records_pending_and_checkpoint_together(tmp_path):
    path = tmp_path / "history.json"

    state = commit_history_batch(
        path,
        [
            {"rating_key": 101, "viewed_at": 1000},
            {"rating_key": 102, "viewed_at": 1200},
        ],
    )

    assert state["checkpoint"] == 1200
    assert state["pending"] == {
        "101": {"rating_key": 101, "viewed_at": 1000},
        "102": {"rating_key": 102, "viewed_at": 1200},
    }
    assert load_state(path) == state


def test_pending_metadata_is_cached_and_refreshed_for_same_playback(tmp_path):
    path = tmp_path / "history.json"
    metadata = {
        "series_tvdb": 99,
        "episode_tvdb": 101,
        "genres": ["Delete"],
        "show_rating_key": 5,
        "complete": True,
    }
    state = commit_history_batch(
        path,
        [{"rating_key": 101, "viewed_at": 1000, **metadata}],
    )
    assert state["pending"]["101"] == {
        "rating_key": 101,
        "viewed_at": 1000,
        **metadata,
    }

    updated = {**metadata, "genres": ["Keep", "Delete"]}
    state = commit_history_batch(
        path,
        [{"rating_key": 101, "viewed_at": 1000, **updated}],
    )
    assert state["pending"]["101"]["genres"] == ["Keep", "Delete"]


def test_new_playback_without_valid_metadata_discards_old_cache(tmp_path):
    path = tmp_path / "history.json"
    metadata = {
        "series_tvdb": 99,
        "episode_tvdb": 101,
        "genres": ["Delete"],
        "show_rating_key": 5,
        "complete": True,
    }
    commit_history_batch(
        path,
        [{"rating_key": 101, "viewed_at": 1000, **metadata}],
    )

    state = commit_history_batch(
        path,
        [{"rating_key": 101, "viewed_at": 2000}],
    )
    assert state["pending"]["101"] == {"rating_key": 101, "viewed_at": 2000}


def test_duplicate_events_keep_latest_viewed_at(tmp_path):
    path = tmp_path / "history.json"

    state = commit_history_batch(
        path,
        [
            {"rating_key": 101, "viewed_at": 1000},
            {"rating_key": 101, "viewed_at": 1300},
            {"rating_key": 101, "viewed_at": 1100},
        ],
    )

    assert state["checkpoint"] == 1300
    assert state["pending"]["101"]["viewed_at"] == 1300


def test_overlapping_batch_does_not_move_checkpoint_backwards(tmp_path):
    path = tmp_path / "history.json"
    commit_history_batch(path, [{"rating_key": 101, "viewed_at": 1500}])

    state = commit_history_batch(
        path,
        [{"rating_key": 102, "viewed_at": 1400}],
    )

    assert state["checkpoint"] == 1500
    assert "102" in state["pending"]


def test_completed_event_is_not_reopened_by_same_or_older_history(tmp_path):
    path = tmp_path / "history.json"
    commit_history_batch(path, [{"rating_key": 101, "viewed_at": 1000}])

    assert complete_pending(path, 101, 1000, 2000)

    state = commit_history_batch(
        path,
        [
            {"rating_key": 101, "viewed_at": 1000},
            {"rating_key": 101, "viewed_at": 900},
        ],
    )

    assert "101" not in state["pending"]
    assert state["completed"]["101"]["viewed_at"] == 1000


def test_newer_rewatch_reopens_completed_episode(tmp_path):
    path = tmp_path / "history.json"
    commit_history_batch(path, [{"rating_key": 101, "viewed_at": 1000}])
    assert complete_pending(path, 101, 1000, 2000)

    state = commit_history_batch(
        path,
        [{"rating_key": 101, "viewed_at": 3000}],
    )

    assert state["pending"]["101"]["viewed_at"] == 3000
    assert state["completed"]["101"]["viewed_at"] == 1000


def test_completion_requires_exact_pending_playback(tmp_path):
    path = tmp_path / "history.json"
    commit_history_batch(path, [{"rating_key": 101, "viewed_at": 1000}])

    assert not complete_pending(path, 101, 999, 2000)
    assert "101" in load_state(path)["pending"]

    assert complete_pending(path, 101, 1000, 2000)
    assert "101" not in load_state(path)["pending"]


def test_invalid_batch_does_not_change_existing_state(tmp_path):
    path = tmp_path / "history.json"
    original = commit_history_batch(
        path,
        [{"rating_key": 101, "viewed_at": 1000}],
    )

    with pytest.raises(CleanupError):
        commit_history_batch(
            path,
            [
                {"rating_key": 102, "viewed_at": 1100},
                {"rating_key": 103, "viewed_at": "invalid"},
            ],
        )

    assert load_state(path) == original


@pytest.mark.parametrize(
    "contents",
    [
        "{not json",
        json.dumps({"version": 99, "checkpoint": None, "pending": {}, "completed": {}}),
        json.dumps({"version": 1, "checkpoint": "bad", "pending": {}, "completed": {}}),
        json.dumps({
            "version": 1,
            "checkpoint": None,
            "pending": {"101": {"rating_key": 101}},
            "completed": {},
        }),
    ],
)
def test_corrupt_or_unsupported_state_fails_closed(tmp_path, contents):
    path = tmp_path / "history.json"
    path.write_text(contents, encoding="utf-8")

    with pytest.raises(CleanupError):
        load_state(path)
