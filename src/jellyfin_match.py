"""Conservative, read-only Radarr lookups for missing Jellyfin movie TMDB IDs."""

from pathlib import PurePosixPath, PureWindowsPath

from cleanup_plan import CleanupError, positive_id


def tmdb_id(value):
    try:
        return positive_id(value)
    except ValueError:
        return None


def imdb_id(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value.startswith("tt") or not value[2:].isascii() or not value[2:].isdigit():
        return None
    return value


def _path(value):
    if not isinstance(value, str) or not value.strip():
        return None
    posix, windows = PurePosixPath(value), PureWindowsPath(value)
    if posix.is_absolute():
        return posix
    if windows.is_absolute():
        return windows
    return None


def relative_path(path, root):
    if not isinstance(path, str) or not isinstance(root, str):
        return None
    path, root = PurePosixPath(path), PurePosixPath(root)
    if not path.is_absolute() or not root.is_absolute() or ".." in (*path.parts, *root.parts):
        return None
    try:
        relative = path.relative_to(root)
    except ValueError:
        return None
    return relative.as_posix() if relative.parts else None


def records(data):
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise CleanupError("Radarr fallback lookup returned incomplete metadata.")
    return data


class JellyfinMatcher:
    """Cache only within one discovery; every apply revalidation starts fresh."""

    def __init__(self, client):
        self.client = client
        self.catalog = None
        self.movie_cache = {}
        self.file_cache = {}

    def movie(self, item):
        if not isinstance(item, dict):
            return None
        providers = item.get("ProviderIds") or {}
        tmdb = tmdb_id(providers.get("Tmdb"))
        imdb = imdb_id(providers.get("Imdb"))
        key = (item["Id"], tmdb, imdb)
        if key in self.movie_cache:
            return self.movie_cache[key]
        if tmdb is not None or imdb is None:
            return None
        if self.catalog is None:
            self.catalog = records(self.client.get_movie())
        matches = [candidate for candidate in self.catalog if candidate.get("imdbId") == imdb]
        match = matches[0] if len(matches) == 1 else None
        if match is not None:
            try:
                positive_id(match.get("id"))
                positive_id(match.get("tmdbId"))
            except ValueError:
                match = None
            if match is not None and match.get("hasFile") is not True:
                match = None
        self.movie_cache[key] = match
        return match

    def match(self, item):
        """Require a unique IMDb match, a single local source and an exact file."""
        path = _path(item.get("Path"))
        if path is None:
            return None
        sources = item.get("MediaSources")
        if not isinstance(sources, list) or len(sources) != 1:
            return None
        source = sources[0]
        if (
            not isinstance(source, dict)
            or source.get("Path") != item.get("Path")
            or source.get("IsRemote") is not False
            or type(source.get("Size")) is not int
            or source["Size"] <= 0
        ):
            return None
        movie = self.movie(item)
        if movie is None:
            return None
        try:
            movie_id = positive_id(movie.get("id"))
            tmdb = positive_id(movie.get("tmdbId"))
            file_id = positive_id(movie.get("movieFileId"))
        except ValueError:
            return None
        if movie_id not in self.file_cache:
            file = self.client.get_movie_file(file_id)
            if (
                not isinstance(file, dict)
                or tmdb_id(file.get("id")) != file_id
                or tmdb_id(file.get("movieId")) != movie_id
                or type(file.get("size")) is not int
                or file["size"] != source["Size"]
            ):
                self.file_cache[movie_id] = None
            else:
                file_path = _path(file.get("path"))
                if file_path is None or file_path.name != path.name:
                    self.file_cache[movie_id] = None
                else:
                    self.file_cache[movie_id] = file
        file = self.file_cache[movie_id]
        if file is None or tmdb_id(file.get("id")) != file_id:
            return None
        if imdb_id((item.get("ProviderIds") or {}).get("Imdb")) != imdb_id(movie.get("imdbId")):
            return None
        return tmdb
