import asyncio
from typing import Any, Optional

import aiohttp


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class MusicBrainzClient:
    BASE_URL = "https://musicbrainz.org/ws/2"
    USER_AGENT = "media-box-mcp/0.4.5 (https://github.com/dmarkey/media-box)"

    def __init__(self, rate_limit_delay: float = 1.1):
        self.session: Optional[aiohttp.ClientSession] = None
        self._delay = rate_limit_delay
        self._last_req: float = 0

    async def __aenter__(self):
        self.session = aiohttp.ClientSession(
            headers={
                "User-Agent": self.USER_AGENT,
                "Accept": "application/json",
            }
        )
        return self

    async def __aexit__(self, *exc):
        if self.session:
            await self.session.close()

    async def _get(
        self, endpoint: str, params: Optional[dict[str, Any]] = None, _retries: int = 2
    ) -> Any:
        now = asyncio.get_event_loop().time()
        wait = self._delay - (now - self._last_req)
        if wait > 0:
            await asyncio.sleep(wait)

        query_params = {"fmt": "json", **(params or {})}
        url = f"{self.BASE_URL}{endpoint}"
        async with self.session.get(url, params=query_params) as r:
            self._last_req = asyncio.get_event_loop().time()
            if r.status == 404:
                return None
            if r.status in (429, 503) and _retries > 0:
                await asyncio.sleep(2)
                return await self._get(endpoint, params, _retries=_retries - 1)
            r.raise_for_status()
            return await r.json()

    async def search_artists(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        result = await self._get("/artist", {"query": query, "limit": limit})
        return (result or {}).get("artists", [])

    async def search_albums(
        self, query: str, artist: Optional[str] = None, limit: int = 15
    ) -> list[dict[str, Any]]:
        q = f'releasegroup:"{query}" AND artist:"{artist}"' if artist else query
        result = await self._get("/release-group", {"query": q, "limit": limit})
        return (result or {}).get("release-groups", [])

    async def get_artist_albums(
        self, artist_id: str, limit: int = 100
    ) -> list[dict[str, Any]]:
        result = await self._get(
            "/release-group",
            {"artist": artist_id, "type": "album|ep", "limit": limit},
        )
        return (result or {}).get("release-groups", [])

    async def get_album_releases(
        self, release_group_id: str, limit: int = 15
    ) -> list[dict[str, Any]]:
        result = await self._get(
            "/release",
            {
                "release-group": release_group_id,
                "inc": "recordings+media+artist-credits",
                "limit": limit,
            },
        )
        return (result or {}).get("releases", [])

    async def get_release(self, release_id: str) -> Optional[dict[str, Any]]:
        return await self._get(
            f"/release/{release_id}",
            {"inc": "recordings+media+artist-credits+release-groups"},
        )


def pick_best_release(releases: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Pick the most standard official release from a release-group's releases."""
    if not releases:
        return None

    # Sort descending on (has_tracks, official, pref_fmt), ascending on date
    def _sort_key(rel: dict[str, Any]) -> tuple[int, int, int, str]:
        official = 1 if (rel.get("status") or "").lower() == "official" else 0
        media = rel.get("media") or []
        has_tracks = 1 if any(m.get("tracks") for m in media) else 0
        formats = {(m.get("format") or "").lower() for m in media}
        pref_fmt = 1 if formats & {"digital media", "cd", "enhanced cd"} else 0
        date = rel.get("date") or "9999-99-99"
        return (-has_tracks, -official, -pref_fmt, date)

    return min(releases, key=_sort_key)


def format_artist_credit(credits: Optional[list[dict[str, Any]]]) -> str:
    """Format a MusicBrainz artist-credit list into a display string."""
    if not credits:
        return ""
    parts = []
    for c in credits:
        name = c.get("name") or (c.get("artist") or {}).get("name") or ""
        parts.append(name + (c.get("joinphrase") or ""))
    return "".join(parts).strip()
