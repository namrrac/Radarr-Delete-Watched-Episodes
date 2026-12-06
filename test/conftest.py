import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def radarr_data():
    return json.loads((FIXTURES / "radarr.json").read_text())


@pytest.fixture
def jellyfin_data():
    return json.loads((FIXTURES / "jellyfin.json").read_text())


@pytest.fixture
def env(tmp_path):
    return {
        "RADARR_URL": "https://radarr.invalid",
        "RADARR_KEY": "fixture-key",
        "MEDIA_SERVICE": "plex",
        "WATCH_POLICY": "selected-user",
        "PLEX_URL": "https://plex.invalid",
        "PLEX_TOKEN": "fixture-token",
        "PLEX_LIBRARY": "Movies",
        "PLEX_HISTORY_STATE_FILE": str(tmp_path / "plex-history-state.json"),
        "JELLYFIN_URL": "https://jellyfin.invalid",
        "JELLYFIN_TOKEN": "fixture-token",
        "JELLYFIN_USER_ID": "a" * 32,
        "LOG_FILE": str(tmp_path / "output" / "log.txt"),
        "DELETION_HISTORY_FILE": str(tmp_path / "output" / "deletion-history.csv"),
    }


@pytest.fixture
def client(radarr_data):
    client = Mock()
    movies = deepcopy(radarr_data["movies"])
    files = deepcopy(radarr_data["files"])
    client.get_tag.return_value = deepcopy(radarr_data["tags"])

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

    client.get_movie.side_effect = get_movie
    client.upd_movie.side_effect = update_movie
    client.get_movie_file.return_value = deepcopy(files[0])
    client.get_movie_file.side_effect = lambda file_id: client.get_movie_file.return_value
    client.del_movie_file.return_value = None
    return client
