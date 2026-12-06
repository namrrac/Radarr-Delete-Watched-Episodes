import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

import delete_watched_episodes as runner
from run_logging import configure_logging, report_events


def preview(env, client):
    return runner.main(
        ["--json"],
        env=env,
        discover=lambda env: {99: {101, 102}},
        client_factory=lambda *args: client,
    )


@pytest.mark.parametrize("apply", [False, True])
def test_activity_logs_actions_and_metadata_without_routine_retention(env, client, capsys, apply):
    eligible = runner.Eligibility()
    eligible[99] = {101, 102}
    diagnostic = (
        "Skipping Jellyfin episode 'Pilot' in series 'Fixture': missing episode TVDB identifier."
    )
    routine = [
        "Plex series 99, episode 101 retained: genre policy.",
        "Plex series 99, episode 101 retained: unwatched, in progress or inside retention.",
        "Jellyfin series 99, episode 101 retained: ambiguous, protected, in progress or outside watch policy.",
        "Jellyfin series 99, episode 101 retained: missing user metadata.",
        "Series 5, file 11 retained: not every episode has eligible watch evidence.",
    ]
    eligible.exclusions = [diagnostic, diagnostic, *routine]
    assert (
        runner.main(
            ["--apply"] if apply else [],
            env=env,
            discover=lambda env: eligible,
            client_factory=lambda *args: client,
        )
        == 0
    )
    output = capsys.readouterr().out
    contents = Path(env["LOG_FILE"]).read_text()
    action = "Deleted and unmonitored" if apply else "Would delete and unmonitor"
    for text in (output, contents):
        assert text.count(diagnostic) == 1
        assert f"{action}: Fixture Show [episode.mkv] (1000 bytes)." in text
        assert all(reason not in text for reason in routine)
        assert '"exclusions"' not in text and '"results"' not in text
        assert env["SONARR_KEY"] not in text and env["PLEX_TOKEN"] not in text
    if apply:
        client.del_episode_file.assert_called_once_with(10)
        assert "Cleanup complete: deleted 1 file(s)" in output
    else:
        assert "Dry run complete: 1 file(s) would be deleted" in output
        client.upd_episode.assert_not_called()
        client.del_episode_file.assert_not_called()


def test_json_report_is_opt_in_and_never_dumped_to_file_log(env, client, capsys):
    assert preview(env, client) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["mode"] == "preview" and report["planned_bytes"] == 1000
    assert '"results"' not in Path(env["LOG_FILE"]).read_text()


def test_partial_failure_is_logged_without_raw_sdk_credentials(env, client, capsys):
    client.del_episode_file.side_effect = TimeoutError("fixture-secret-token")
    assert (
        runner.main(
            ["--apply", "--json"],
            env=env,
            discover=lambda env: {99: {101, 102}},
            client_factory=lambda *args: client,
        )
        == 1
    )
    report = json.loads(capsys.readouterr().out)
    contents = Path(env["LOG_FILE"]).read_text()
    assert report["results"][0]["status"] == "unconfirmed"
    assert (
        "[ERROR] Cleanup unconfirmed: Fixture Show [episode.mkv]; phase delete; 2 unmonitor calls confirmed."
        in contents
    )
    assert "Deleted and unmonitored" not in contents
    assert "fixture-secret-token" not in contents
    assert env["SONARR_KEY"] not in contents and env["PLEX_TOKEN"] not in contents


def test_configuration_error_is_logged_before_network(env, capsys):
    env["DAYS_TO_DELETE"] = "invalid"
    discover = Mock()
    assert runner.main(["--json"], env=env, discover=discover) == 1
    report = json.loads(capsys.readouterr().out)
    contents = Path(env["LOG_FILE"]).read_text()
    assert "[ERROR] Cleanup stopped: " + report["reason"] in contents
    discover.assert_not_called()


@pytest.mark.parametrize("level", ["ERROR", "warning"])
def test_log_level_filters_file_messages_without_filtering_stdout(env, client, capsys, level):
    env["LOG_LEVEL"] = level
    assert preview(env, client) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "preview"
    assert Path(env["LOG_FILE"]).read_text() == ""
    env["DAYS_TO_DELETE"] = "invalid"
    assert preview(env, client) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "stopped"
    assert "[ERROR]" in Path(env["LOG_FILE"]).read_text()


@pytest.mark.parametrize(
    "field,value",
    [
        ("LOG_FILE", ""),
        ("LOG_LEVEL", "unknown"),
        ("LOG_RETENTION_WEEKS", "bad"),
        ("LOG_RETENTION_WEEKS", "-1"),
        ("LOCAL_TIMEZONE", "Not/A_Timezone"),
    ],
)
def test_invalid_logging_configuration_stops_before_network(env, capsys, field, value):
    env[field] = value
    discover, factory = Mock(), Mock()
    assert runner.main(["--json"], env=env, discover=discover, client_factory=factory) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "stopped" and field in report["reason"]
    discover.assert_not_called()
    factory.assert_not_called()


def test_unwritable_log_path_stops_before_network(env, tmp_path, capsys):
    parent = tmp_path / "not-a-directory"
    parent.write_text("fixture")
    env["LOG_FILE"] = str(parent / "log.txt")
    discover, factory = Mock(), Mock()
    assert runner.main(["--json"], env=env, discover=discover, client_factory=factory) == 1
    assert "Cannot create" in json.loads(capsys.readouterr().out)["reason"]
    discover.assert_not_called()
    factory.assert_not_called()


def test_repeated_runs_close_handlers_without_duplicate_records(env, client, capsys, monkeypatch):
    loggers = []

    def configure(env):
        pair = configure_logging(env)
        loggers.append(pair)
        return pair

    monkeypatch.setattr(runner, "configure_logging", configure)
    root_handlers = list(logging.getLogger().handlers)
    for _ in range(2):
        assert preview(env, client) == 0
        json.loads(capsys.readouterr().out)
    contents = Path(env["LOG_FILE"]).read_text()
    assert contents.count("Cleanup preview started.") == 2
    assert contents.count("Dry run complete:") == 2
    assert all(not logger.handlers and handler.stream is None for logger, handler in loggers)
    assert logging.getLogger().handlers == root_handlers


@pytest.mark.parametrize("retention", [0, 2])
def test_weekly_rotation_preserves_records_and_honours_backup_retention(env, retention):
    env["LOG_RETENTION_WEEKS"] = str(retention)
    logger, handler = configure_logging(env)
    path = Path(env["LOG_FILE"])
    try:
        for suffix in ("2010-01-04", "2010-01-11", "2010-01-18"):
            path.with_name(f"{path.name}.{suffix}").write_text("old backup")
        logger.info("Before rotation.")
        handler.doRollover()
        logger.info("After rotation.")
        backups = list(path.parent.glob(f"{path.name}.*"))
        assert len(backups) == (4 if retention == 0 else retention)
        assert any("Before rotation." in backup.read_text() for backup in backups)
        assert "After rotation." in path.read_text()
        assert "Before rotation." not in path.read_text()
    finally:
        logger.removeHandler(handler)
        handler.close()


def test_imports_create_no_log_files_or_handlers(tmp_path):
    source = Path(__file__).resolve().parents[1] / "src"
    log_file = tmp_path / "output" / "log.txt"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import logging, sys; before = list(logging.getLogger().handlers); "
                "import run_logging, delete_watched_episodes; "
                "assert logging.getLogger().handlers == before; "
                "assert not {'plexapi', 'pyarr', 'jellyfin_apiclient_python'} & set(sys.modules)"
            ),
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(source), "LOG_FILE": str(log_file)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert not log_file.parent.exists()


def test_help_does_not_create_logs(env, capsys):
    with pytest.raises(SystemExit) as result:
        runner.main(["--help"], env=env)
    assert result.value.code == 0
    assert "--apply" in capsys.readouterr().out
    assert not Path(env["LOG_FILE"]).parent.exists()



def test_authorization_policy_exclusions_are_summarized():
    exclusions = [
        f"Series 10, episode {number} retained: authorization policy."
        for number in range(25)
    ]
    events = list(report_events({
        "mode": "preview",
        "planned_files": 0,
        "planned_bytes": 0,
        "results": [],
        "exclusions": exclusions,
    }))
    messages = [message for _, message in events]
    assert messages.count(
        "25 episode(s) retained by authorization policy; individual routine exclusions are summarized."
    ) == 1
    assert not any("Series 10" in message for message in messages)
    assert any("Dry run complete: 0 file(s)" in message for message in messages)


def test_deletion_log_uses_consistent_show_and_episode_names():
    report = {
        "mode": "apply",
        "planned_files": 1,
        "planned_bytes": 1000,
        "exclusions": [],
        "results": [{
            "status": "deleted",
            "file_id": 10,
            "identity": {"path": "/tv/Generic/S01E01.mkv", "size": 1000},
            "display": {
                "show_title": "In The City",
                "episodes": [{
                    "season": 1,
                    "number": 1,
                    "title": "A New Perspective",
                }],
            },
        }],
    }
    messages = [message for _, message in report_events(report)]
    assert (
        "Deleted and unmonitored: In The City - S01E01 - A New Perspective "
        "[S01E01.mkv] (1000 bytes)." in messages
    )


def test_log_timestamps_use_configured_local_timezone(env):
    previous_tz = os.environ.get("TZ")
    logger, handler = configure_logging({
        **env,
        "LOCAL_TIMEZONE": "America/Los_Angeles",
    })
    try:
        logger.info("Timezone check.")
        line = Path(env["LOG_FILE"]).read_text().splitlines()[-1]
        raw_timestamp = line.split("]", 1)[0].lstrip("[")
        logged = datetime.strptime(raw_timestamp, "%Y-%m-%d %H:%M:%S,%f")
        expected = datetime.now(ZoneInfo("America/Los_Angeles")).replace(tzinfo=None)
        assert abs((logged - expected).total_seconds()) < 5
    finally:
        logger.removeHandler(handler)
        handler.close()
        if previous_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous_tz
        time.tzset()
