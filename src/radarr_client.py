"""Bounded Radarr HTTP calls without mutation retries or redirects."""

from cleanup_plan import CleanupError, positive_id


def create_radarr_client(url, key):
    import requests
    from pyarr import RadarrAPI

    class CheckedSession(requests.Session):
        def request(self, method, url, **kwargs):
            kwargs["timeout"] = (5, 30)
            kwargs["allow_redirects"] = False
            response = super().request(method, url, **kwargs)
            # pyarr 5.2.0 only rejects selected HTTP error codes. Reject every
            # unexpected status before the SDK can treat a DELETE as successful.
            expected = {200, 204} if method.upper() == "DELETE" else {200}
            if response.status_code not in expected:
                raise requests.HTTPError("Unexpected Radarr HTTP status.", response=response)
            return response

    client = RadarrAPI(url, key)
    client.session.close()
    client.session = CheckedSession()

    def update_movie(data):
        """PUT the complete movie object without pyarr's stdout diagnostic."""
        if not isinstance(data, dict):
            raise CleanupError("Radarr movie update requires a complete movie object.")
        movie_id = positive_id(data.get("id"))
        response = client.session.put(
            f"{client.host_url}/api{client.ver_uri}/movie/{movie_id}",
            headers={"X-Api-Key": client.api_key},
            json=data,
            auth=client.auth,
        )
        return response.json() if response.content else {}

    # pyarr 5.2.0's upd_movie() prints "<class 'dict'>" and targets the
    # collection endpoint. Use the per-movie endpoint instead.
    client.upd_movie = update_movie
    return client
