import importlib
import json
import sys
from dataclasses import replace
from unittest.mock import Mock

import pytest

from cleanup_plan import attach_file_metadata, execute_plans, plan_movie
from delete_watched_movies import discover_jellyfin, get_last_played_date, main, retention_days


def movie(id=5, tmdb=99, file=10):
    return {"id": id, "tmdbId": tmdb, "hasFile": True, "movieFileId": file}


def plans_for(client, radarr_data):
    plans, _ = plan_movie(5, radarr_data["movies"][0], 99)
    return attach_file_metadata(client, plans)[0]


def apply(client, plans, **kwargs):
    return execute_plans(client, plans, apply=True, revalidate=lambda p: True, **kwargs)


def test_preview_has_no_api_calls():
    plans, _ = plan_movie(5, movie(), 99)
    client = Mock()
    report = execute_plans(client, plans)
    assert report[0]["status"] == "preview"
    assert report[0]["tmdb_id"] == 99
    assert report[0]["file_id"] == 10
    assert report[0]["reason"]
    assert client.mock_calls == []


def test_movie_requires_eligible_watch_evidence():
    plans, reasons = plan_movie(5, movie(), 100)
    assert not plans and reasons


def test_movie_file_is_deleted_once(client, radarr_data):
    assert apply(client, plans_for(client, radarr_data))[0]["status"] == "deleted"
    client.del_movie_file.assert_called_once_with(10)
    client.upd_movie.assert_called_once()
    assert client.upd_movie.call_args.args[0]["monitored"] is False
    client.del_movie_file.assert_called_once_with(10)


def test_stale_membership_blocks_deletion(client, radarr_data):
    plans = plans_for(client, radarr_data)
    original = client.get_movie.side_effect

    def get_movie(id_=None, tmdb=False):
        result = original(id_, tmdb=tmdb)
        if id_ == 5 and not tmdb:
            result["movieFileId"] = 11
        return result

    client.get_movie.side_effect = get_movie
    report = apply(client, plans)[0]
    assert report["status"] == "blocked"
    client.del_movie_file.assert_not_called()
    client.upd_movie.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", None),
        ("tmdbId", None),
        ("movieFileId", 0),
        ("movieFileId", True),
        ("hasFile", 1),
        ("hasFile", None),
        ("hasFile", False),
        ("id", 6),
    ],
)
def test_missing_or_inconsistent_identifiers_fail_closed(field, value):
    item = movie()
    item[field] = value
    plans, reasons = plan_movie(5, item, 99)
    assert not plans and reasons


def test_no_file_movie_is_retained_without_invalidating_cleanup():
    assert plan_movie(5, {**movie(), "hasFile": False, "movieFileId": 0}, 99) == ([], [])


def test_no_file_movie_with_inconsistent_file_id_fails_closed():
    item = {**movie(), "hasFile": False}
    assert not plan_movie(5, item, 99)[0]


def test_duplicate_or_wrong_tmdb_fails_closed():
    assert not plan_movie(5, movie(tmdb=100), 99)[0]


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", 11),
        ("movieId", 6),
        ("path", None),
        ("dateAdded", ""),
        ("dateAdded", "bad"),
        ("dateAdded", "2025-01-01T00:00:00"),
        ("path", "relative.mkv"),
        ("size", -1),
        ("size", True),
        ("size", "1000"),
    ],
)
def test_invalid_file_fingerprint_is_excluded(client, radarr_data, field, value):
    client.get_movie_file.return_value[field] = value
    plans, _ = plan_movie(5, radarr_data["movies"][0], 99)
    selected, reasons = attach_file_metadata(client, plans)
    assert not selected and reasons


@pytest.mark.parametrize(
    "field,value",
    [("path", "/replacement.mkv"), ("size", 2000), ("dateAdded", "2026-01-01T00:00:00Z")],
)
def test_replaced_file_blocks_deletion(client, radarr_data, field, value):
    plans = plans_for(client, radarr_data)
    client.get_movie_file.return_value[field] = value
    assert apply(client, plans)[0]["status"] == "blocked"
    client.upd_movie.assert_not_called()
    client.del_movie_file.assert_not_called()


def test_limit_checked_before_any_mutation(client, radarr_data):
    plan = plans_for(client, radarr_data)[0]
    plans = [plan, replace(plan, file_id=11)]
    client.reset_mock()
    with pytest.raises(ValueError, match="limit"):
        apply(client, plans, max_files=1)
    assert client.mock_calls == []


def test_byte_limit_checked_before_any_mutation(client, radarr_data):
    plans = plans_for(client, radarr_data)
    client.reset_mock()
    with pytest.raises(ValueError, match="limit"):
        apply(client, plans, max_bytes=999)
    assert client.mock_calls == []


@pytest.mark.parametrize("limit", [True, False, -1, 1.5])
def test_invalid_limits_rejected(limit):
    with pytest.raises(ValueError):
        execute_plans(Mock(), [], max_files=limit)
    with pytest.raises(ValueError):
        execute_plans(Mock(), [], max_bytes=limit)


def test_duplicate_operations_rejected(client, radarr_data):
    plan = plans_for(client, radarr_data)[0]
    with pytest.raises(ValueError, match="Duplicate"):
        apply(client, [plan, plan])
    client.upd_movie.assert_not_called()


def test_apply_requires_revalidator_and_fingerprint(client, radarr_data):
    plans = plans_for(client, radarr_data)
    with pytest.raises(ValueError, match="revalidation"):
        execute_plans(client, plans, apply=True)
    with pytest.raises(ValueError, match="fingerprint"):
        apply(client, [replace(plans[0], identity=None)])


def test_snapshot_execution_skips_per_file_metadata_revalidation(client, radarr_data):
    plans = plans_for(client, radarr_data)
    client.reset_mock()

    results = execute_plans(client, plans, apply=True, revalidate=False)

    assert results[0]["status"] == "deleted"
    client.get_movie_file.assert_not_called()
    client.del_movie_file.assert_called_once_with(10)


@pytest.mark.parametrize("fresh", [False, None, 1])
def test_changed_watch_state_blocks_all_mutation(client, radarr_data, fresh):
    plans = plans_for(client, radarr_data)
    results = execute_plans(client, plans, apply=True, revalidate=lambda p: fresh)
    assert results[0]["status"] == "blocked"
    client.upd_movie.assert_not_called()
    client.del_movie_file.assert_not_called()


def test_changed_watch_state_after_unmonitor_blocks_delete(client, radarr_data):
    plans = plans_for(client, radarr_data)
    revalidate = Mock(side_effect=[True, False])
    results = execute_plans(client, plans, apply=True, revalidate=revalidate)
    assert results[0]["status"] == "unconfirmed"
    assert results[0]["unmonitor_calls_confirmed"] == 1
    assert results[0]["phase"] == "revalidation_before_delete_eligibility"
    client.del_movie_file.assert_not_called()


@pytest.mark.parametrize(
    "when,expected_phase",
    [
        ("before_unmonitor", "revalidation_eligibility"),
        ("before_delete", "revalidation_before_delete_eligibility"),
    ],
)
def test_revalidation_failure_reports_safe_phase_and_exception_type(
    client, radarr_data, when, expected_phase
):
    plans = plans_for(client, radarr_data)
    failure = TimeoutError("sensitive token and URL")
    revalidate = Mock(side_effect=[True, failure] if when == "before_delete" else failure)

    results = execute_plans(client, plans, apply=True, revalidate=revalidate)
    report = results[0]

    assert report["status"] == ("unconfirmed" if when == "before_delete" else "blocked")
    assert report["phase"] == expected_phase
    assert report["exception_type"] == "TimeoutError"
    assert "sensitive token" not in json.dumps(report)
    assert "https://" not in json.dumps(report)
    client.del_movie_file.assert_not_called()


def test_radarr_revalidation_lookup_reports_which_read_failed(client, radarr_data):
    plans = plans_for(client, radarr_data)
    original = client.get_movie.side_effect

    def get_movie(id_=None, tmdb=False):
        if id_ == 5 and not tmdb:
            raise RuntimeError("private response details")
        return original(id_, tmdb=tmdb)

    client.get_movie.side_effect = get_movie

    report = apply(client, plans)[0]

    assert report["status"] == "blocked"
    assert report["phase"] == "revalidation_radarr_movie_lookup"
    assert report["exception_type"] == "RuntimeError"
    assert "private response details" not in json.dumps(report)
    client.upd_movie.assert_not_called()
    client.del_movie_file.assert_not_called()


def test_deleted_callback_runs_before_next_plan_revalidation(client, radarr_data):
    movies = radarr_data["movies"]
    files = radarr_data["files"]
    client.get_movie.side_effect = lambda id_=None, tmdb=False: (
        [item for item in movies if item["tmdbId"] == id_]
        if tmdb
        else next((item.copy() for item in movies if item["id"] == id_), {})
    )
    client.upd_movie.side_effect = lambda data: next(
        item.update(data) or data for item in movies if item["id"] == data["id"]
    )
    client.get_movie_file.side_effect = lambda file_id: next(
        item.copy() for item in files if item["id"] == file_id
    )
    plans, reasons = plan_movie(5, movies[0], 99)
    assert not reasons
    plans = attach_file_metadata(client, plans)[0]
    events = []
    revalidate = Mock(side_effect=lambda plan: events.append(("revalidate", plan.file_id)) or True)
    on_deleted = Mock(side_effect=lambda plan: events.append(("deleted", plan.file_id)))

    results = execute_plans(
        client,
        plans,
        apply=True,
        revalidate=revalidate,
        on_deleted=on_deleted,
    )

    assert [item["status"] for item in results] == ["deleted"]
    assert events == [
        ("revalidate", 10),
        ("revalidate", 10),
        ("deleted", 10),
    ]


def test_history_state_callback_failure_stops_after_confirmed_deletion(client, radarr_data):
    plans = plans_for(client, radarr_data)
    on_deleted = Mock(side_effect=OSError("private state path"))

    results = execute_plans(
        client,
        [plans[0], replace(plans[0], file_id=11)],
        apply=True,
        revalidate=lambda plan: True,
        on_deleted=on_deleted,
    )

    assert [item["status"] for item in results] == ["deleted", "not_attempted"]
    assert results[0]["history_state_error"] == "OSError"
    assert client.del_movie_file.call_count == 1
    assert on_deleted.call_count == 1


def test_deletion_history_callback_failure_stops_after_confirmed_deletion(client, radarr_data):
    plans = plans_for(client, radarr_data)
    callback = Mock(side_effect=OSError("audit file unavailable"))

    results = execute_plans(
        client,
        [plans[0], replace(plans[0], file_id=11)],
        apply=True,
        revalidate=False,
        on_deleted_record=callback,
    )

    assert [item["status"] for item in results] == ["deleted", "not_attempted"]
    assert results[0]["deletion_history_error"] == "OSError"
    assert client.del_movie_file.call_count == 1
    assert callback.call_count == 1


def test_partial_failure_stops_remaining_operations(client, radarr_data):
    plan = plans_for(client, radarr_data)[0]
    plans = [plan, replace(plan, file_id=11)]
    client.del_movie_file.side_effect = TimeoutError("sensitive token")
    results = apply(client, plans)
    assert [r["status"] for r in results] == ["unconfirmed", "not_attempted"]
    assert results[0]["unmonitor_calls_confirmed"] == 1
    assert "sensitive token" not in json.dumps(results)
    client.del_movie_file.assert_called_once()


def test_unmonitor_must_be_confirmed(client, radarr_data):
    plans = plans_for(client, radarr_data)
    client.upd_movie.side_effect = None
    client.upd_movie.return_value = {}
    assert apply(client, plans)[0]["status"] == "unconfirmed"
    client.del_movie_file.assert_not_called()


@pytest.mark.parametrize("value", ["-1", "bad", "", "1.5", "36501"])
def test_invalid_retention_is_rejected(value):
    with pytest.raises(ValueError):
        retention_days({"DAYS_TO_DELETE": value})


def test_timestamp_without_timezone_is_not_evidence():
    assert get_last_played_date({"LastPlayedDate": "2026-01-01T12:00:00"}) is None
    assert str(get_last_played_date({"LastPlayedDate": "2026-01-01T12:00:00Z"})) == "2026-01-01"


def test_jellyfin_requires_explicit_user_before_client_import():
    with pytest.raises(ValueError, match="JELLYFIN_USER_ID"):
        discover_jellyfin({}, 2)


def test_cli_defaults_to_preview(capsys, env, client):
    assert (
        main(
            ["--json"],
            env=env,
            discover=lambda env: {99},
            client_factory=lambda *args: client,
        )
        == 0
    )
    client.del_movie_file.assert_not_called()
    client.upd_movie.assert_not_called()
    report = json.loads(capsys.readouterr().out)
    assert report["mode"] == "preview"
    assert report["planned_bytes"] == 1000
    assert report["results"][0]["identity"]["path"]


def test_cli_apply_uses_one_discovery_snapshot(capsys, env, client):
    discover = Mock(return_value={99})
    assert (
        main(["--json", "--apply"], env=env, discover=discover, client_factory=lambda *args: client)
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["results"][0]["status"] == "deleted"
    assert discover.call_count == 1
    client.del_movie_file.assert_called_once_with(10)


def test_cli_uses_initial_radarr_mapping_for_queue(capsys, env, client):
    assert (
        main(
            ["--json", "--apply"],
            env=env,
            discover=lambda env: {99},
            client_factory=lambda *args: client,
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["results"][0]["status"] == "deleted"
    client.get_movie.assert_any_call(id_=99, tmdb=True)
    client.del_movie_file.assert_called_once_with(10)


@pytest.mark.parametrize(
    "field,value",
    [
        ("RADARR_URL", "ftp://bad"),
        ("PLEX_URL", "https://user:password@host"),
        ("WATCH_POLICY", ""),
        ("WATCH_POLICY", "any-user"),
        ("DEFAULT_DELETE", "yes"),
        ("MEDIA_SERVICE", "unknown"),
        ("DAYS_TO_DELETE", "invalid"),
    ],
)
def test_invalid_configuration_stops_before_network(env, client, capsys, field, value):
    env[field] = value
    discover = Mock()
    factory = Mock(return_value=client)
    assert (
        main(
            ["--json"],
            env=env,
            discover=discover,
            client_factory=factory,
        )
        == 1
    )
    assert json.loads(capsys.readouterr().out)["status"] == "stopped"
    discover.assert_not_called()
    factory.assert_not_called()


def test_no_unique_radarr_match_is_excluded(capsys, env, client, radarr_data):
    original = client.get_movie.side_effect

    def get_movie(id_=None, tmdb=False):
        if tmdb:
            return [radarr_data["movies"][0], radarr_data["movies"][0]]
        return original(id_, tmdb=tmdb)

    client.get_movie.side_effect = get_movie
    assert (
        main(
            ["--json"],
            env=env,
            discover=lambda env: {99},
            client_factory=lambda *args: client,
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["results"] == [] and report["exclusions"]


def test_import_does_not_load_network_sdks():
    before = set(sys.modules)
    importlib.reload(sys.modules["delete_watched_movies"])
    assert not ({"plexapi", "pyarr", "jellyfin_apiclient_python"} & (set(sys.modules) - before))
