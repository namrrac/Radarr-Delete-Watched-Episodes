import json
import xml.etree.ElementTree as ET
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

import delete_watched_movies as runner
from cleanup_plan import attach_file_metadata, execute_plans, plan_movie, positive_id
from radarr_client import create_radarr_client

NOW = datetime(2026, 1, 3, 12, tzinfo=timezone.utc)


def positive_id_for_test(value):
    return positive_id(value)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(runner, "datetime", Clock)


@pytest.fixture
def plex_client(monkeypatch):
    from plexapi.video import Movie

    root = ET.parse(Path(__file__).parent / "fixtures" / "plex.xml").getroot()
    server = Mock()
    server.extra_movies = []
    movies = [Movie(server, item, initpath=item.get("key")) for item in root]
    for movie in movies:
        # The fixture XML is the movie's full metadata response.
        movie._initpath = movie._details_key
    library = server.library.section.return_value
    library.key = 2

    def history(**kwargs):
        assert kwargs["librarySectionID"] == 2
        events = []
        for movie in movies:
            try:
                viewed_at = int(movie._data.attrib["lastViewedAt"])
            except (KeyError, TypeError, ValueError):
                # Keep the history event valid while allowing metadata validation
                # to reject an invalid or missing lastViewedAt value.
                viewed_at = int(NOW.timestamp())
            events.append(
                Mock(
                    ratingKey=positive_id_for_test(movie.ratingKey),
                    viewedAt=viewed_at,
                )
            )
        return events

    def fetch_item(rating_key):
        rating_key = int(rating_key)
        for movie in movies:
            if int(movie.ratingKey) == rating_key:
                return movie
        for item in getattr(server, "extra_movies", []):
            if int(item.ratingKey) == rating_key:
                return item
        raise KeyError(rating_key)

    server.history.side_effect = history
    server.fetchItem.side_effect = fetch_item
    factory = Mock(return_value=server)
    monkeypatch.setattr("plexapi.server.PlexServer", factory)
    return server, movies, factory


def keep_genre(movie):
    return type(movie.genres[0])(movie._server, ET.fromstring('<Genre tag="Keep" />'), parent=movie)


def test_plex_xml_fixture_uses_scoped_history(env, plex_client):
    server, _, factory = plex_client
    assert runner.discover_plex(env, 2) == {99, 100}
    factory.assert_called_once_with("https://plex.invalid", "fixture-token", timeout=30)
    server.history.assert_called_once_with(librarySectionID=2)
    server.library.section.return_value.search.assert_not_called()


def test_plex_multiple_movie_libraries_union_history(env, plex_client):
    server, movies, _ = plex_client
    first = server.library.section.return_value
    first.key = 2
    first.type = "movie"
    second = Mock(key=5, type="movie")
    server.library.section.side_effect = lambda name: {
        "Movies": first,
        "Standup Comedy": second,
    }[name]

    calls = []

    def history(**kwargs):
        calls.append(kwargs)
        movie = movies[0] if kwargs["librarySectionID"] == 2 else movies[1]
        return [
            Mock(
                ratingKey=positive_id_for_test(movie.ratingKey),
                viewedAt=int(movie._data.attrib["lastViewedAt"]),
            )
        ]

    server.history.side_effect = history
    env["PLEX_LIBRARY"] = "Movies, Standup Comedy"

    assert runner.discover_plex(env, 2) == {99, 100}
    assert calls == [{"librarySectionID": 2}, {"librarySectionID": 5}]
    state = json.loads(Path(env["PLEX_HISTORY_STATE_FILE"]).read_text())
    assert state["checkpoints"] == {"2": 1735732800, "5": 1735732800}


def test_plex_rejects_non_movie_library(env, plex_client):
    server, _, _ = plex_client
    server.library.section.return_value.type = "show"
    env["PLEX_LIBRARY"] = "TV Shows"

    with pytest.raises(runner.CleanupError, match="not a movie library"):
        runner.discover_plex(env, 2)


@pytest.mark.parametrize(
    "age,qualifies",
    [(timedelta(days=2, seconds=1), True), (timedelta(days=2), False), (timedelta(days=1), False)],
)
def test_plex_retention_uses_movie_timestamp(env, plex_client, age, qualifies):
    _, movies, _ = plex_client
    movies[0]._data.set("lastViewedAt", str(int((NOW - age).timestamp())))
    eligible = runner.discover_plex(env, 2)
    assert (99 in eligible) is qualifies


def test_plex_unauthorized_recent_movie_reports_authorization_not_retention(env, plex_client):
    _, movies, _ = plex_client
    movies[0].genres = []
    movies[0]._data.set("lastViewedAt", str(int((NOW - timedelta(days=1)).timestamp())))

    eligible = runner.discover_plex(env, 2)

    assert 99 not in eligible
    assert "Plex movie 99 retained: authorization policy." in eligible.exclusions
    assert not any("inside retention" in reason for reason in eligible.exclusions)


def test_plex_authorized_recent_movie_still_reports_retention(env, plex_client):
    _, movies, _ = plex_client
    movies[0].genres = []
    movies[0]._data.set("lastViewedAt", str(int((NOW - timedelta(days=1)).timestamp())))

    eligible = runner.discover_plex(env, 2, radarr_tags={99: {"delete"}})

    assert 99 not in eligible
    assert "Plex movie Fixture Movie (2020) retained: inside retention." in eligible.exclusions


def test_plex_retention_warning_uses_movie_title(env, plex_client):
    _, movies, _ = plex_client
    movies[0]._data.set("lastViewedAt", str(int((NOW - timedelta(days=1)).timestamp())))

    eligible = runner.discover_plex(env, 2)

    assert "Plex movie Fixture Movie (2020) retained: inside retention." in eligible.exclusions


@pytest.mark.parametrize(
    "attribute,value", [("viewCount", "0"), ("viewOffset", "1000"), ("lastViewedAt", "bad")]
)
def test_plex_history_is_authoritative_over_view_count_and_offset(
    env, plex_client, attribute, value
):
    _, movies, _ = plex_client
    movies[0]._data.set(attribute, value)
    movies[0]._loadData(movies[0]._data)
    eligible = runner.discover_plex(env, 2)
    if attribute == "lastViewedAt":
        # The fixture history method uses NOW when lastViewedAt is invalid,
        # so this event is still within the retention period.
        assert 99 not in eligible
    else:
        # Plex returned a history event. Do not impose a second completion test.
        assert 99 in eligible


def test_plex_keep_genre_wins_even_with_delete(env, plex_client):
    _, movies, _ = plex_client
    movies[0].genres.append(keep_genre(movies[0]))
    assert 99 not in runner.discover_plex(env, 2)


def test_plex_opt_in_and_opt_out_genre_policy(env, plex_client):
    _, movies, _ = plex_client
    for movie in movies:
        movie.genres = []
    assert not runner.discover_plex(env, 2)
    env["DEFAULT_DELETE"] = "true"
    assert runner.discover_plex(env, 2) == {99, 100}


def test_plex_radarr_delete_tag_authorizes_movie(env, plex_client):
    _, movies, _ = plex_client
    for movie in movies:
        movie.genres = []
    assert runner.discover_plex(env, 2, radarr_tags={99: {"delete"}}) == {99}


def test_plex_radarr_keep_tag_overrides_delete_genre(env, plex_client):
    _, _, _ = plex_client
    assert 99 not in runner.discover_plex(env, 2, radarr_tags={99: {"keep"}})


def test_plex_keep_genre_overrides_radarr_delete_tag(env, plex_client):
    _, movies, _ = plex_client
    movies[0].genres.append(keep_genre(movies[0]))
    assert 99 not in runner.discover_plex(env, 2, radarr_tags={99: {"delete"}})


def test_plex_default_delete_still_respects_radarr_keep(env, plex_client):
    _, movies, _ = plex_client
    for movie in movies:
        movie.genres = []
    env["DEFAULT_DELETE"] = "true"
    assert 99 not in runner.discover_plex(env, 2, radarr_tags={99: {"keep"}})


def test_plex_pending_history_metadata_is_cached_between_previews(env, plex_client):
    server, movies, _ = plex_client
    for movie in movies:
        movie.genres = []

    assert runner.discover_plex(env, 2) == set()
    first_fetches = server.fetchItem.call_count
    state = json.loads(Path(env["PLEX_HISTORY_STATE_FILE"]).read_text())
    assert all("tmdb" in item for item in state["pending"].values())
    assert first_fetches == 2

    assert runner.discover_plex(env, 2) == set()
    # Movie identity is cached; genres are refreshed once per candidate.
    assert server.fetchItem.call_count == first_fetches + 2


def test_plex_radarr_delete_tag_authorizes_cached_pending_history(env, plex_client):
    server, movies, _ = plex_client
    for movie in movies:
        movie.genres = []
    assert runner.discover_plex(env, 2) == set()

    eligible = runner.discover_plex(env, 2, radarr_tags={99: {"delete"}})
    assert eligible == {99}
    assert server.library.section.return_value.search.call_count == 0


def test_plex_genre_refresh_authorizes_cached_history(env, plex_client):
    server, movies, _ = plex_client
    delete_genres = [movie.genres[0] for movie in movies]
    for movie in movies:
        movie.genres = []
    assert runner.discover_plex(env, 2) == set()
    first_fetches = server.fetchItem.call_count

    movies[0].genres = [delete_genres[0]]
    assert runner.discover_plex(env, 2) == {99}
    assert server.fetchItem.call_count == first_fetches + 2


def test_plex_changed_movie_identity_warning_uses_title(env, plex_client):
    _, movies, _ = plex_client
    assert runner.discover_plex(env, 2) == {99, 100}

    movies[0].guids[0].id = "tmdb://999"
    eligible = runner.discover_plex(env, 2)

    assert 99 not in eligible
    assert (
        "Plex movie Fixture Movie (2020) retained: current movie identity changed or is ambiguous."
    ) in eligible.exclusions


def test_plex_genre_refresh_keep_overrides_cached_delete_authorization(env, plex_client):
    _, movies, _ = plex_client
    assert runner.discover_plex(env, 2) == {99, 100}
    movies[0].genres.append(keep_genre(movies[0]))

    assert 99 not in runner.discover_plex(env, 2)


def test_plex_rewatch_resets_pending_grace_period(env, plex_client):
    _, movies, _ = plex_client
    assert runner.discover_plex(env, 2) == {99, 100}

    rewatched_at = int(NOW.timestamp())
    movies[0]._data.set("lastViewedAt", str(rewatched_at))
    movies[0]._loadData(movies[0]._data)

    eligible = runner.discover_plex(env, 2)
    assert eligible == {100}
    state = json.loads(Path(env["PLEX_HISTORY_STATE_FILE"]).read_text())
    assert state["pending"]["1"]["viewed_at"] == rewatched_at


def test_plex_history_batch_does_not_advance_on_metadata_failure(env, plex_client):
    server, _, _ = plex_client
    server.fetchItem.side_effect = RuntimeError("fixture metadata failure")

    with pytest.raises(RuntimeError):
        runner.discover_plex(env, 2)

    assert not Path(env["PLEX_HISTORY_STATE_FILE"]).exists()


def test_plex_history_deduplicates_repeated_rating_keys(env, plex_client):
    server, movies, _ = plex_client
    server.history.side_effect = lambda **kwargs: [
        Mock(ratingKey=1, viewedAt=int(movies[0]._data.attrib["lastViewedAt"])),
        Mock(ratingKey=1, viewedAt=int(movies[0]._data.attrib["lastViewedAt"])),
        Mock(ratingKey=2, viewedAt=int(movies[1]._data.attrib["lastViewedAt"])),
    ]
    assert runner.discover_plex(env, 2) == {99, 100}


def test_plex_ambiguous_guid_is_retained(env, plex_client):
    _, movies, _ = plex_client
    movies[0].guids.append(
        type(movies[0].guids[0])(movies[0]._server, ET.fromstring('<Guid id="tmdb://999" />'))
    )
    radarr = _keyless_radarr()
    assert runner.discover_plex(env, 2, radarr_tags={99: {"delete"}}, radarr_client=radarr) == {100}
    radarr.get_movie.assert_not_called()


def test_radarr_movie_tags_maps_delete_and_keep_case_insensitively():
    client = Mock()
    client.get_tag.return_value = [
        {"id": 4, "label": "Delete"},
        {"id": 5, "label": "KEEP"},
        {"id": 3, "label": "HD-1080p"},
    ]
    client.get_movie.return_value = [
        {"tmdbId": 99, "tags": [4, 5, 3]},
        {"tmdbId": 100, "tags": [3]},
    ]

    assert runner.radarr_movie_tags(client) == {
        99: {"delete", "keep"},
        100: set(),
    }


def test_radarr_movie_tags_allows_missing_keep_tag():
    client = Mock()
    client.get_tag.return_value = [{"id": 4, "label": "Delete"}]
    client.get_movie.return_value = [{"tmdbId": 99, "tags": [4]}]

    assert runner.radarr_movie_tags(client) == {99: {"delete"}}


def test_radarr_movie_tags_excludes_duplicate_tmdb_ids():
    client = Mock()
    client.get_tag.return_value = [{"id": 4, "label": "Delete"}]
    client.get_movie.return_value = [
        {"tmdbId": 99, "tags": [4]},
        {"tmdbId": 99, "tags": []},
        {"tmdbId": 100, "tags": [4]},
    ]

    assert runner.radarr_movie_tags(client) == {100: {"delete"}}


def test_radarr_movie_tags_rejects_duplicate_tag_labels():
    client = Mock()
    client.get_tag.return_value = [
        {"id": 4, "label": "Delete"},
        {"id": 6, "label": "delete"},
    ]

    with pytest.raises(runner.CleanupError):
        runner.radarr_movie_tags(client)


def jellyfin_client(monkeypatch, data_by_user):
    client = Mock()
    client.config.data = {"auth.server": "https://jellyfin.invalid"}

    def get(path, params):
        user = path.split("/")[1]
        data = data_by_user[user]
        assert params["IncludeItemTypes"] == "Movie"
        return deepcopy(data["movies"])

    client.jellyfin._get.side_effect = get
    monkeypatch.setattr("jellyfin_apiclient_python.JellyfinClient", Mock(return_value=client))
    return client


def radarr_mock(radarr_data):
    client = Mock()
    movies = deepcopy(radarr_data["movies"])
    files = deepcopy(radarr_data["files"])

    def get_movie(id_=None, tmdb=False):
        if tmdb:
            return deepcopy([movie for movie in movies if movie["tmdbId"] == id_])
        if id_ is not None:
            return deepcopy(next((movie for movie in movies if movie["id"] == id_), {}))
        return deepcopy(movies)

    def update_movie(data):
        movie = next((item for item in movies if item["id"] == data.get("id")), None)
        if movie is None:
            return {}
        movie.update(deepcopy(data))
        return deepcopy(movie)

    def get_movie_file(file_id):
        return deepcopy(next((item for item in files if item["id"] == file_id), {}))

    client.get_movie.side_effect = get_movie
    client.upd_movie.side_effect = update_movie
    client.get_movie_file.side_effect = get_movie_file
    client.del_movie_file.return_value = None
    client.get_tag.return_value = deepcopy(radarr_data["tags"])
    return client, movies, files


@pytest.fixture
def fallback_library(env, radarr_data, jellyfin_data, monkeypatch):
    env["MEDIA_SERVICE"] = "jellyfin"
    client, movies, files = radarr_mock(radarr_data)
    movie = jellyfin_data["movies"]["Items"][0]
    movie["ProviderIds"].pop("Tmdb", None)
    movie["ProviderIds"]["Imdb"] = "tt0000099"
    movie.update(
        Path="/jellyfin/Fixture Movie (2020)/fixture.mkv",
        MediaSources=[
            {
                "Path": "/jellyfin/Fixture Movie (2020)/fixture.mkv",
                "Size": 1000,
                "IsRemote": False,
            }
        ],
    )
    jellyfin_client(monkeypatch, {"a" * 32: jellyfin_data})
    return jellyfin_data, movies, files, client


def test_jellyfin_fallback_preview_matches_files_across_container_roots(
    env, fallback_library, capsys
):
    _, _, _, client = fallback_library
    assert runner.main(["--json"], env=env, client_factory=lambda *args: client) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["planned_files"] == 2
    assert {r["file_id"] for r in report["results"]} == {10, 11}
    assert all(r["status"] == "preview" for r in report["results"])
    assert not report["exclusions"]
    client.upd_movie.assert_not_called()
    client.del_movie_file.assert_not_called()


@pytest.mark.parametrize(
    "problem",
    [
        "size",
        "path",
        "imdb-duplicate",
        "file-size",
        "missing-imdb",
        "conflicting-imdb",
    ],
)
def test_jellyfin_fallback_refuses_incomplete_or_ambiguous_identity(
    env, fallback_library, capsys, problem
):
    data, radarr_movies, files, client = fallback_library
    movie = data["movies"]["Items"][0]
    data["movies"]["Items"][1]["UserData"]["Played"] = False
    if problem == "size":
        movie["MediaSources"][0]["Size"] += 1
    elif problem == "path":
        movie["Path"] = movie["MediaSources"][0]["Path"] = "/jellyfin/other.mkv"
    elif problem == "imdb-duplicate":
        radarr_movies.append({**radarr_movies[0], "id": 6})
    elif problem == "file-size":
        files[0]["size"] += 1
    elif problem == "missing-imdb":
        movie["ProviderIds"].pop("Imdb", None)
    else:
        movie["ProviderIds"]["Imdb"] = "tt9999999"
    assert runner.main(["--json", "--apply"], env=env, client_factory=lambda *args: client) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["planned_files"] == 0
    assert report["results"] == []
    client.upd_movie.assert_not_called()
    client.del_movie_file.assert_not_called()


def test_jellyfin_fallback_unwatched_duplicate_blocks_deletion(env, fallback_library, capsys):
    data, _, _, client = fallback_library
    data["movies"]["Items"][1]["UserData"]["Played"] = False
    duplicate = deepcopy(data["movies"]["Items"][0])
    duplicate["Id"] = "duplicate-item"
    duplicate["UserData"]["Played"] = False
    data["movies"]["Items"].append(duplicate)
    data["movies"]["TotalRecordCount"] = 3
    assert runner.main(["--json", "--apply"], env=env, client_factory=lambda *args: client) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["planned_files"] == 0
    assert any("duplicate" in reason for reason in report["exclusions"])
    client.upd_movie.assert_not_called()
    client.del_movie_file.assert_not_called()


@pytest.mark.parametrize("second_state", ["watched", "unwatched", "missing"])
def test_jellyfin_fallback_all_selected_requires_every_user(
    env, fallback_library, monkeypatch, capsys, second_state
):
    data, _, _, client = fallback_library
    data["movies"]["Items"][1]["UserData"]["Played"] = False
    second = deepcopy(data)
    second["movies"]["Items"][0]["UserData"]["Played"] = second_state != "unwatched"
    if second_state == "missing":
        second["movies"]["Items"].pop(0)
        second["movies"]["TotalRecordCount"] = 1
    env.pop("JELLYFIN_USER_ID")
    env.update(WATCH_POLICY="all-selected", JELLYFIN_USER_IDS=f"{'a' * 32},{'b' * 32}")
    jellyfin_client(monkeypatch, {"a" * 32: data, "b" * 32: second})
    assert runner.main(["--json"], env=env, client_factory=lambda *args: client) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["planned_files"] == int(second_state == "watched")
    client.upd_movie.assert_not_called()
    client.del_movie_file.assert_not_called()


@pytest.mark.parametrize("when", ["before-unmonitor", "before-delete"])
def test_jellyfin_fallback_revalidates_file_evidence_before_each_mutation(
    env, fallback_library, capsys, when
):
    data, _, _, client = fallback_library
    movie = data["movies"]["Items"][0]
    data["movies"]["Items"][1]["UserData"]["Played"] = False
    if when == "before-unmonitor":
        original_get = client.get_movie_file.side_effect

        def get_file(file_id):
            result = original_get(file_id)
            movie["MediaSources"][0]["Size"] += 1
            return result

        client.get_movie_file.side_effect = get_file
    else:
        original_update = client.upd_movie.side_effect

        def update(data):
            movie["MediaSources"][0]["Size"] += 1
            return original_update(data)

        client.upd_movie.side_effect = update

    assert runner.main(["--json", "--apply"], env=env, client_factory=lambda *args: client) == 1
    report = json.loads(capsys.readouterr().out)
    result = report["results"][0]
    assert result["status"] == ("blocked" if when == "before-unmonitor" else "unconfirmed")
    client.del_movie_file.assert_not_called()
    if when == "before-unmonitor":
        client.upd_movie.assert_not_called()
    else:
        assert result["unmonitor_calls_confirmed"] == 1


def test_jellyfin_fixture_and_user_specific_query(env, jellyfin_data, monkeypatch):
    client = jellyfin_client(monkeypatch, {"a" * 32: jellyfin_data})
    assert runner.discover_jellyfin(env, 2) == {99, 100}
    for call in client.jellyfin._get.call_args_list:
        assert call.args[0] == f"Users/{'a' * 32}/Items"
        assert call.kwargs["params"]["EnableUserData"] == "true"
    client.http.stop_session.assert_called_once()
    movie = jellyfin_data["movies"]["Items"][0]
    movie.update(Name="Fixture Movie", ProductionYear=2020)
    movie["ProviderIds"].pop("Tmdb")
    eligible = runner.discover_jellyfin(env, 2)
    assert eligible == {100}
    assert any(
        "'Fixture Movie (2020)'" in reason and "missing movie TMDB identifier" in reason
        for reason in eligible.exclusions
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("Played", False),
        ("Played", None),
        ("IsFavorite", True),
        ("IsFavorite", None),
        ("PlaybackPositionTicks", 50),
        ("PlaybackPositionTicks", None),
        ("PlaybackPositionTicks", False),
        ("LastPlayedDate", "2026-01-01T12:00:00Z"),
        ("LastPlayedDate", "2025-01-01T12:00:00"),
        ("LastPlayedDate", "bad"),
    ],
)
def test_jellyfin_conservative_watch_metadata(env, jellyfin_data, monkeypatch, field, value):
    jellyfin_data["movies"]["Items"][0]["UserData"][field] = value
    jellyfin_client(monkeypatch, {"a" * 32: jellyfin_data})
    assert runner.discover_jellyfin(env, 2) == {100}
    jellyfin_data["movies"]["Items"][0]["ProviderIds"].pop("Tmdb")
    eligible = runner.discover_jellyfin(env, 2)
    assert eligible == {100}
    assert not any("missing movie TMDB identifier" in reason for reason in eligible.exclusions)


@pytest.mark.parametrize("watched", [False, True])
@pytest.mark.parametrize("problem", ["missing-tmdb", "duplicate-tmdb"])
def test_jellyfin_activity_warns_only_for_watch_eligible_movies(
    env, client, jellyfin_data, monkeypatch, capsys, watched, problem
):
    env["MEDIA_SERVICE"] = "jellyfin"
    for movie in jellyfin_data["movies"]["Items"]:
        movie["UserData"]["Played"] = watched
    if problem == "missing-tmdb":
        jellyfin_data["movies"]["Items"][0]["ProviderIds"].pop("Tmdb")
        jellyfin_data["movies"]["Items"][0]["ProviderIds"].pop("Imdb", None)
        warning = "missing movie TMDB identifier"
    else:
        duplicate = deepcopy(jellyfin_data["movies"]["Items"][0])
        duplicate["Id"] = "duplicate-movie"
        jellyfin_data["movies"]["Items"].append(duplicate)
        jellyfin_data["movies"]["TotalRecordCount"] = 3
        warning = "duplicate TMDB mapping"
    jellyfin_client(monkeypatch, {"a" * 32: jellyfin_data})
    assert runner.main([], env=env, client_factory=lambda *args: client) == 0
    for output in (capsys.readouterr().out, Path(env["LOG_FILE"]).read_text()):
        assert (warning in output) is watched
        assert ("[WARNING]" in output) is watched
        assert "Dry run complete:" in output
    client.upd_movie.assert_not_called()
    client.del_movie_file.assert_not_called()


def test_jellyfin_movie_favourite_protects_playback(env, jellyfin_data, monkeypatch):
    jellyfin_data["movies"]["Items"][0]["UserData"]["IsFavorite"] = True
    jellyfin_client(monkeypatch, {"a" * 32: jellyfin_data})
    assert 99 not in runner.discover_jellyfin(env, 2)


def test_jellyfin_duplicate_tmdb_movie_mapping_is_retained(env, jellyfin_data, monkeypatch):
    duplicate = deepcopy(jellyfin_data["movies"]["Items"][0])
    duplicate["Id"] = "duplicate-movie"
    duplicate["UserData"]["Played"] = False
    jellyfin_data["movies"]["Items"].append(duplicate)
    jellyfin_data["movies"]["TotalRecordCount"] = 3
    jellyfin_client(monkeypatch, {"a" * 32: jellyfin_data})
    eligible = runner.discover_jellyfin(env, 2)
    assert eligible == {100}
    assert any("duplicate TMDB mapping" in reason for reason in eligible.exclusions)


@pytest.mark.parametrize("protected", ["unwatched", "favourite", "invisible"])
def test_jellyfin_all_selected_requires_every_user(env, jellyfin_data, monkeypatch, protected):
    second = deepcopy(jellyfin_data)
    if protected == "unwatched":
        second["movies"]["Items"][0]["UserData"]["Played"] = False
    elif protected == "favourite":
        second["movies"]["Items"][0]["UserData"]["IsFavorite"] = True
    else:
        second["movies"]["Items"].pop(0)
        second["movies"]["TotalRecordCount"] = 1
    env.pop("JELLYFIN_USER_ID")
    env.update(WATCH_POLICY="all-selected", JELLYFIN_USER_IDS=f"{'a' * 32},{'b' * 32}")
    jellyfin_client(monkeypatch, {"a" * 32: jellyfin_data, "b" * 32: second})
    assert runner.discover_jellyfin(env, 2) == {100}


def test_jellyfin_all_selected_happy_path(env, jellyfin_data, monkeypatch):
    env.pop("JELLYFIN_USER_ID")
    env.update(WATCH_POLICY="all-selected", JELLYFIN_USER_IDS=f"{'a' * 32},{'b' * 32}")
    jellyfin_client(monkeypatch, {"a" * 32: jellyfin_data, "b" * 32: jellyfin_data})
    assert runner.discover_jellyfin(env, 2) == {99, 100}


@pytest.mark.parametrize(
    "users,policy",
    [
        ("bad", "selected-user"),
        (f"{'a' * 32},{'a' * 32}", "all-selected"),
        (f"{'a' * 32},{'b' * 32}", "selected-user"),
        ("a" * 32 + ",", "all-selected"),
    ],
)
def test_invalid_jellyfin_user_policy(env, users, policy):
    env.pop("JELLYFIN_USER_ID")
    env.update(JELLYFIN_USER_IDS=users, WATCH_POLICY=policy)
    with pytest.raises(ValueError):
        runner.jellyfin_users(env)


def test_jellyfin_pagination_uses_actual_page_length():
    client = Mock()
    client.jellyfin._get.side_effect = [
        {"Items": [{"Id": "a"}, {"Id": "b"}], "TotalRecordCount": 3, "StartIndex": 0},
        {"Items": [{"Id": "c"}], "TotalRecordCount": 3, "StartIndex": 2},
    ]
    assert len(list(runner.jellyfin_items(client, "user", {}))) == 3
    assert client.jellyfin._get.call_args.kwargs["params"]["StartIndex"] == "2"


@pytest.mark.parametrize(
    "pages",
    [
        [None],
        [{"Items": [], "TotalRecordCount": 1}],
        [{"Items": [], "TotalRecordCount": True}],
        [{"Items": [{"Id": "a"}], "TotalRecordCount": 0}],
        [{"Items": [{"Id": "a"}], "TotalRecordCount": 1, "StartIndex": 2}],
        [
            {"Items": [{"Id": "a"}], "TotalRecordCount": 2},
            {"Items": [{"Id": "a"}], "TotalRecordCount": 2},
        ],
        [
            {"Items": [{"Id": "a"}], "TotalRecordCount": 2},
            {"Items": [{"Id": "b"}], "TotalRecordCount": 3},
        ],
    ],
)
def test_jellyfin_inconsistent_pagination_stops(pages):
    client = Mock()
    client.jellyfin._get.side_effect = pages
    with pytest.raises(ValueError):
        list(runner.jellyfin_items(client, "user", {}))


def response(data, status=200):
    result = requests.Response()
    result.status_code = status
    result.headers.update(
        {"Content-Type": "application/json", "Date": "Sat, 03 Jan 2026 12:00:00 GMT"}
    )
    result._content = json.dumps(data).encode() if status != 204 else b""
    if status == 204:
        result.headers.pop("Content-Type")
    return result


def test_radarr_sdk_contract_applies_one_movie_file(monkeypatch, radarr_data):
    calls = []
    movies = deepcopy(radarr_data["movies"])

    def request(session, method, url, **kwargs):
        calls.append((method, url, kwargs))
        assert kwargs["timeout"] == (5, 30)
        assert kwargs["allow_redirects"] is False

        if method == "GET" and url.endswith("/movie") and kwargs.get("params") == {"tmdbid": 99}:
            return response([movies[0]])

        if method == "GET" and url.endswith("/movie/5"):
            return response(movies[0])

        if method == "GET" and url.endswith("/moviefile/10"):
            return response(radarr_data["files"][0])

        if method == "PUT" and url.endswith("/movie/5"):
            movies[0].update(kwargs["json"])
            return response(movies[0])

        if method == "DELETE" and url.endswith("/moviefile/10"):
            return response(None, status=204)

        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    monkeypatch.setattr(requests.Session, "request", request)
    client = create_radarr_client("https://radarr.invalid", "fixture-key")
    assert runner.radarr_match(client, 99) == 5
    plans, _ = plan_movie(5, client.get_movie(5), 99)
    plans, _ = attach_file_metadata(client, plans)
    results = execute_plans(client, plans, apply=True, revalidate=lambda p: True)

    assert results[0]["status"] == "deleted"
    mutations = [(method, url) for method, url, _ in calls if method != "GET"]
    assert mutations == [
        ("PUT", "https://radarr.invalid/api/v3/movie/5"),
        ("DELETE", "https://radarr.invalid/api/v3/moviefile/10"),
    ]


@pytest.mark.parametrize("status", [202, 206, 302, 409, 429, 503, 504])
def test_radarr_unhandled_sdk_http_statuses_are_rejected(monkeypatch, status):
    transport = Mock(return_value=response({}, status=status))
    monkeypatch.setattr(requests.Session, "request", transport)
    client = create_radarr_client("https://radarr.invalid", "fixture-key")
    with pytest.raises(requests.HTTPError):
        client.del_movie_file(10)
    assert transport.call_count == 1
    assert client.session.get_adapter("https://").max_retries.total == 0


def test_jellyfin_sdk_user_page_contract(monkeypatch, jellyfin_data):
    from jellyfin_apiclient_python import JellyfinClient

    client = JellyfinClient(allow_multiple_clients=True)
    client.config.data.update(
        {
            "auth.server": "https://jellyfin.invalid",
            "auth.token": "fixture-token",
            "http.timeout": 30,
        }
    )
    transport = Mock(return_value=response(jellyfin_data["movies"]))
    monkeypatch.setattr(requests, "get", transport)
    items = list(runner.jellyfin_items(client, "a" * 32, {"IncludeItemTypes": "Movie"}))
    assert len(items) == 2
    params = transport.call_args.kwargs["params"]
    assert params["EnableUserData"] == "true" and params["StartIndex"] == "0"
    assert transport.call_args.kwargs["url"] == f"https://jellyfin.invalid/Users/{'a' * 32}/Items"


def _keyless_radarr(*, movies=None):
    client = Mock()
    client.get_movie.return_value = (
        [
            {
                "id": 5,
                "tmdbId": 99,
                "title": "Fixture Movie",
                "year": 2020,
                "hasFile": True,
                "movieFileId": 10,
                "alternateTitles": [],
            }
        ]
        if movies is None
        else movies
    )
    return client


def _keyless_plex_event(history_key, *, title="Fixture Movie", year="2020", viewed_at=None):
    event = Mock(ratingKey=None, viewedAt=viewed_at or int((NOW - timedelta(days=3)).timestamp()))
    event._data = type(
        "PlexHistoryData",
        (),
        {
            "attrib": {
                "historyKey": history_key,
                "librarySectionID": "2",
                "type": "movie",
                "title": title,
                "year": year,
            }
        },
    )()
    return event


def test_keyless_plex_history_matches_radarr_by_title_and_year(env, plex_client):
    server, _, _ = plex_client
    server.history.side_effect = lambda **kwargs: [
        _keyless_plex_event("/status/sessions/history/9001")
    ]
    radarr = _keyless_radarr()
    eligible = runner.discover_plex(env, 2, radarr_tags={99: {"delete"}}, radarr_client=radarr)
    assert eligible == {99}
    state = json.loads(Path(env["PLEX_HISTORY_STATE_FILE"]).read_text())
    assert state["keyless"]["pending"]["99"]["title"] == "Fixture Movie"


def test_keyless_plex_history_matches_radarr_alternate_title(env, plex_client):
    server, _, _ = plex_client
    server.history.side_effect = lambda **kwargs: [
        _keyless_plex_event("/status/sessions/history/9002")
    ]
    radarr = _keyless_radarr(
        movies=[
            {
                "id": 5,
                "tmdbId": 99,
                "title": "Canonical Fixture Name",
                "year": 2020,
                "hasFile": True,
                "movieFileId": 10,
                "alternateTitles": [{"title": "Fixture Movie"}],
            }
        ]
    )
    eligible = runner.discover_plex(env, 2, radarr_tags={99: {"delete"}}, radarr_client=radarr)
    assert eligible == {99}


def test_keyless_plex_history_without_radarr_file_is_recorded_as_already_removed(env, plex_client):
    server, _, _ = plex_client
    server.history.side_effect = lambda **kwargs: [
        _keyless_plex_event("/status/sessions/history/9003")
    ]
    radarr = _keyless_radarr(
        movies=[
            {
                "id": 5,
                "tmdbId": 99,
                "title": "Fixture Movie",
                "year": 2020,
                "hasFile": False,
                "movieFileId": 0,
                "alternateTitles": [],
            }
        ]
    )
    eligible = runner.discover_plex(env, 2, radarr_tags={99: {"delete"}}, radarr_client=radarr)
    assert not eligible
    state = json.loads(Path(env["PLEX_HISTORY_STATE_FILE"]).read_text())
    assert state["keyless"]["resolved"]["/status/sessions/history/9003"]["status"] == "no_file"
    assert state["keyless"]["pending"] == {}


def test_keyless_plex_history_without_year_remains_unresolved(env, plex_client):
    server, _, _ = plex_client
    server.history.side_effect = lambda **kwargs: [
        _keyless_plex_event("/status/sessions/history/9004", year=None)
    ]
    radarr = _keyless_radarr()
    eligible = runner.discover_plex(env, 2, radarr_tags={99: {"delete"}}, radarr_client=radarr)
    assert not eligible
    state = json.loads(Path(env["PLEX_HISTORY_STATE_FILE"]).read_text())
    assert "/status/sessions/history/9004" in state["keyless"]["unresolved"]


def test_keyless_plex_history_without_radarr_movie_is_persisted_for_retry(env, plex_client):
    server, _, _ = plex_client
    server.history.side_effect = lambda **kwargs: [
        _keyless_plex_event("/status/sessions/history/9005")
    ]
    radarr = _keyless_radarr(movies=[])
    assert not runner.discover_plex(env, 2, radarr_client=radarr)
    state = json.loads(Path(env["PLEX_HISTORY_STATE_FILE"]).read_text())
    assert "/status/sessions/history/9005" in state["keyless"]["unresolved"]

    radarr.get_movie.return_value = [
        {
            "id": 5,
            "tmdbId": 99,
            "title": "Fixture Movie",
            "year": 2020,
            "hasFile": True,
            "movieFileId": 10,
            "alternateTitles": [],
        }
    ]
    eligible = runner.discover_plex(env, 2, radarr_tags={99: {"delete"}}, radarr_client=radarr)
    assert eligible == {99}
