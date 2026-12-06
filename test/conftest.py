import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def sonarr_data():
    return json.loads((FIXTURES / "sonarr.json").read_text())


@pytest.fixture
def jellyfin_data():
    return json.loads((FIXTURES / "jellyfin.json").read_text())


@pytest.fixture
def env(tmp_path):
    return {
        "SONARR_URL": "https://sonarr.invalid",
        "SONARR_KEY": "fixture-key",
        "MEDIA_SERVICE": "plex",
        "WATCH_POLICY": "selected-user",
        "PLEX_URL": "https://plex.invalid",
        "PLEX_TOKEN": "fixture-token",
        "PLEX_HISTORY_STATE_FILE": str(tmp_path / "plex-history-state.json"),
        "JELLYFIN_URL": "https://jellyfin.invalid",
        "JELLYFIN_TOKEN": "fixture-token",
        "JELLYFIN_USER_ID": "a" * 32,
        "LOG_FILE": str(tmp_path / "output" / "log.txt"),
        "DELETION_HISTORY_FILE": str(tmp_path / "output" / "deletion-history.csv"),
    }


@pytest.fixture
def client(sonarr_data):
    client = Mock()
    client.get_series.return_value = deepcopy(sonarr_data["series"])
    episodes = deepcopy(sonarr_data["episodes"])

    def get_episode(id_, series=False):
        if series:
            return deepcopy(episodes)
        return deepcopy(next((item for item in episodes if item["id"] == id_), {}))

    def update_episode(id_, payload):
        item = next(item for item in episodes if item["id"] == id_)
        item.update(payload)
        return {"id": id_, **payload}

    client.get_episode.side_effect = get_episode
    client.get_episode_file.return_value = deepcopy(sonarr_data["file"])
    client.upd_episode.side_effect = update_episode
    return client
