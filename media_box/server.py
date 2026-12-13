import argparse
import asyncio
import json
import secrets
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Optional

import anyio
from mcp.server.fastmcp import Context, FastMCP

from . import config
from .formatting import (
    format_progress,
    format_size,
    format_table,
    strip_html,
    truncate,
)
from .jellyfin import JellyfinClient
from .torrent_client import (
    TorrentClient,
    STATE_MAP,
    get_client as get_torrent_client,
    shutdown as shutdown_torrent_client,
)
from . import torrents as search_engine
from .torrents import CATEGORY_MAP, SEARCH_DIR
from .tvmaze import TVMazeClient
from .musicbrainz import MusicBrainzClient, format_artist_credit, pick_best_release
from .mover import MEDIA_EXTENSIONS, MUSIC_EXTENSIONS, inspect_payload as _inspect_payload

mcp = FastMCP(
    "media-box",
    instructions=Path(__file__).with_name("SKILL.md").read_text(),
)

# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------


def _jellyfin_config() -> tuple[str, str]:
    return tuple(config.require_env("JELLYFIN_URL", "JELLYFIN_API_KEY"))  # type: ignore[return-value]


def _torrent_client() -> TorrentClient:
    save_path = config.get_env("TEMP_DOWNLOAD_LOCATION", "TEMPORARY_DOWNLOAD_LOCATION")
    return get_torrent_client(default_save_path=save_path)


# Start the torrent client eagerly so libtorrent begins listening immediately.
_torrent_client()


# ---------------------------------------------------------------------------
# Server-push events
#
# Events are ROUTED, not broadcast: a client only receives events for torrents
# it registered interest in — automatically when it adds one via
# torrent_download, or explicitly via torrent_watch. Interest is keyed by
# client identity (clientInfo.name from the MCP handshake), so it survives
# reconnects: delivery goes to that client's most recently subscribed session
# (subscribe_events), falling back to the session that registered interest.
#
# Event types: torrent_healthy / torrent_stalled fire during the download and
# LEAVE interest in place (a torrent can stall, recover, stall again); only
# torrent_finished is terminal — it CONSUMES the interest, which also dedupes
# libtorrent recheck/restart re-fires. Requires stateful sessions
# (MCP_STATELESS=false) — stateless sessions don't outlive a request.
# ---------------------------------------------------------------------------

_subscriber_sessions: dict = {}  # client name -> latest subscribed session
_torrent_interest: dict = {}     # torrent hash -> {client name: session at registration}


def _client_name(ctx: Context) -> str:
    try:
        return ctx.session.client_params.clientInfo.name or "unknown"
    except Exception:
        return "unknown"


def _register_interest(ctx: Context, t_hash: str) -> None:
    if ctx is not None:
        _torrent_interest.setdefault(t_hash.lower(), {})[_client_name(ctx)] = ctx.session


async def _deliver_event(data: dict, interested: dict) -> None:
    for client, fallback_session in interested.items():
        session = _subscriber_sessions.get(client, fallback_session)
        try:
            await session.send_log_message(level="notice", data=data, logger="events")
        except Exception:
            pass  # client gone; interest was already consumed


_TERMINAL_EVENTS = {"torrent_finished", "torrent_dead"}


def _on_torrent_event(event_type: str, data: dict) -> None:
    # called from the alert pump / status loop (already on the event loop)
    data = {"event": event_type, **data}   # always carry the type in the payload
    key = str(data.get("hash", "")).lower()
    if event_type in _TERMINAL_EVENTS:
        interested = _torrent_interest.pop(key, None)  # terminal: consume
    else:
        interested = _torrent_interest.get(key)        # progress: leave in place
    if not interested:
        return  # nobody asked about this torrent
    try:
        asyncio.get_running_loop().create_task(_deliver_event(data, interested))
    except RuntimeError:
        pass  # no loop (e.g. during shutdown) — nothing to deliver to anyway


_torrent_client().on_torrent_event = _on_torrent_event


@mcp.tool()
async def subscribe_events(ctx: Context) -> str:
    """Register this session as your delivery channel for server events.

    Events are per-torrent and routed: you receive events only for torrents you
    added (torrent_download) or asked to watch (torrent_watch). They arrive as
    MCP log notifications with logger="events" and a JSON payload {"event", …}.
    Event types: "torrent_healthy" (downloading with seeders), "torrent_stalled"
    (progress dried up — may recover and re-announce healthy), "torrent_finished"
    (complete; includes "save_path"), "torrent_dead" (downloaded nothing for
    hours and was removed with its files). Call this after connecting (and again
    after reconnecting); repeat calls are harmless.
    """
    if mcp.settings.stateless_http:
        return ("Cannot subscribe: the server is running stateless "
                "(MCP_STATELESS=true), so sessions don't outlive a request and "
                "events can't be delivered. Set MCP_STATELESS=false and restart.")
    _subscriber_sessions[_client_name(ctx)] = ctx.session
    return ("Subscribed: completion events for torrents you add or watch will "
            "be delivered to this session.")


# ---------------------------------------------------------------------------
# Jellyfin tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def jellyfin_search(query: str, type: str = "") -> str:
    """Search the Jellyfin media library.

    Args:
        query: Search term
        type: Filter by type — "movie", "series", "episode", "artist", "album",
              "song"/"track"/"audio", or "music". Omit to search all.
    """
    url, key = _jellyfin_config()
    type_map = {
        "movie": "Movie",
        "series": "Series",
        "episode": "Episode",
        "artist": "MusicArtist",
        "album": "MusicAlbum",
        "song": "Audio",
        "track": "Audio",
        "audio": "Audio",
        "music": "MusicArtist,MusicAlbum,Audio",
    }
    default_types = "Movie,Series,Episode,MusicArtist,MusicAlbum,Audio"
    item_types = type_map.get(type.strip().lower(), default_types) if type else default_types

    async with JellyfinClient(url, key) as client:
        items = await client.search_items(query, item_types=item_types)

    rows = []
    for it in items:
        name = it.get("Name", "")
        artist = it.get("AlbumArtist", "")
        if artist and it.get("Type") in ("MusicAlbum", "Audio"):
            name = f"{artist} — {name}"
        rows.append({
            "name": name,
            "type": it.get("Type", ""),
            "year": str(it.get("ProductionYear", "")),
            "id": it.get("Id", ""),
        })
    return format_table(rows, [
        ("Name", "name", 45),
        ("Type", "type", 12),
        ("Year", "year", 6),
        ("ID", "id", 36),
    ])


@mcp.tool()
async def jellyfin_libraries() -> str:
    """List all Jellyfin media libraries."""
    url, key = _jellyfin_config()
    async with JellyfinClient(url, key) as client:
        libs = await client.get_libraries()

    rows = []
    for lib in libs:
        rows.append({
            "name": lib.get("Name", ""),
            "type": lib.get("CollectionType", ""),
            "id": lib.get("Id", ""),
        })
    return format_table(rows, [
        ("Name", "name", 30),
        ("Type", "type", 15),
        ("ID", "id", 36),
    ])


@mcp.tool()
async def jellyfin_episodes(series_id: str, season: int = 0) -> str:
    """List episodes for a Jellyfin series.

    Args:
        series_id: The Jellyfin series ID
        season: Filter to a specific season number. 0 means all seasons.
    """
    url, key = _jellyfin_config()
    async with JellyfinClient(url, key) as client:
        episodes = await client.get_episodes(series_id, season=season or None)

    rows = []
    for ep in episodes:
        s = ep.get("ParentIndexNumber") or ep.get("SeasonNumber") or ""
        e = ep.get("IndexNumber", "")
        rows.append({
            "se": f"S{s:02d}E{e:02d}" if isinstance(s, int) and isinstance(e, int) else f"S{s}E{e}",
            "name": ep.get("Name", ""),
            "id": ep.get("Id", ""),
        })
    return format_table(rows, [
        ("Ep", "se", 8),
        ("Name", "name", 45),
        ("ID", "id", 36),
    ])


def _format_duration_ms(ms: Optional[int]) -> str:
    if not ms or ms <= 0:
        return ""
    total_secs = int(round(ms / 1000))
    m, s = divmod(total_secs, 60)
    return f"{m}:{s:02d}"


@mcp.tool()
async def jellyfin_albums(artist_id: str) -> str:
    """List albums for a Jellyfin music artist.

    Args:
        artist_id: The Jellyfin MusicArtist ID (from jellyfin_search)
    """
    url, key = _jellyfin_config()
    async with JellyfinClient(url, key) as client:
        albums = await client.get_albums(artist_id)

    rows = []
    for alb in albums:
        rows.append({
            "name": alb.get("Name", ""),
            "year": str(alb.get("ProductionYear", "")),
            "id": alb.get("Id", ""),
        })
    return format_table(rows, [
        ("Album", "name", 45),
        ("Year", "year", 6),
        ("ID", "id", 36),
    ])


@mcp.tool()
async def jellyfin_tracks(album_id: str) -> str:
    """List tracks for a Jellyfin music album.

    Args:
        album_id: The Jellyfin MusicAlbum ID (from jellyfin_search or jellyfin_albums)
    """
    url, key = _jellyfin_config()
    async with JellyfinClient(url, key) as client:
        tracks = await client.get_tracks(album_id)

    multi_disc = len({t.get("ParentIndexNumber") or 1 for t in tracks}) > 1
    rows = []
    for tr in tracks:
        disc = tr.get("ParentIndexNumber") or 1
        num = tr.get("IndexNumber")
        if isinstance(num, int):
            pos = f"{disc}-{num:02d}" if multi_disc else f"{num:02d}"
        else:
            pos = ""
        ticks = tr.get("RunTimeTicks") or 0
        dur = _format_duration_ms(ticks // 10_000) if ticks else ""
        rows.append({
            "num": pos,
            "name": tr.get("Name", ""),
            "dur": dur,
            "id": tr.get("Id", ""),
        })
    return format_table(rows, [
        ("#", "num", 6),
        ("Track", "name", 45),
        ("Time", "dur", 6),
        ("ID", "id", 36),
    ])


@mcp.tool()
async def jellyfin_refresh() -> str:
    """Trigger a Jellyfin library scan to detect newly added or removed files."""
    url, key = _jellyfin_config()
    async with JellyfinClient(url, key) as client:
        await client.scan_library()
    return "Library scan triggered"


@mcp.tool()
async def jellyfin_devices() -> str:
    """List Jellyfin devices that support remote playback control.

    Only shows devices with an active Jellyfin app session that can receive
    play commands. Use the session ID from this list with jellyfin_play and
    jellyfin_command.
    """
    url, key = _jellyfin_config()
    async with JellyfinClient(url, key) as client:
        sessions = await client.get_sessions()

    # Only include sessions that actually accept commands
    controllable = [
        s for s in sessions
        if s.get("Capabilities", {}).get("SupportsMediaControl")
        and s.get("Capabilities", {}).get("SupportedCommands")
    ]

    if not controllable:
        return "No controllable devices found. Ensure a Jellyfin client app is open on the target device."

    rows = []
    for s in controllable:
        now_playing = s.get("NowPlayingItem")
        playing_str = now_playing.get("Name", "?") if now_playing else ""
        rows.append({
            "device": s.get("DeviceName", "?"),
            "client": s.get("Client", "?"),
            "session_id": s.get("Id", ""),
            "playing": playing_str,
        })
    return format_table(rows, [
        ("Device", "device", 25),
        ("Client", "client", 25),
        ("Session ID", "session_id", 36),
        ("Now Playing", "playing", 30),
    ])


@mcp.tool()
async def jellyfin_play(session_id: str, item_id: str) -> str:
    """Start playing a Jellyfin item on a remote device.

    Use jellyfin_devices to find the session_id and jellyfin_search to find
    the item_id.

    Args:
        session_id: Target device session ID from jellyfin_devices
        item_id: Jellyfin item ID to play (movie, episode, etc.)
    """
    url, key = _jellyfin_config()
    async with JellyfinClient(url, key) as client:
        await client.play_on_session(session_id, [item_id])

        # Poll for playback confirmation (transcoding can delay startup)
        device_name = "?"
        for attempt in range(5):
            await asyncio.sleep(2)
            sessions = await client.get_sessions()
            for s in sessions:
                if s["Id"] == session_id:
                    device_name = s.get("DeviceName", "?")
                    now_playing = s.get("NowPlayingItem")
                    if now_playing:
                        ps = s.get("PlayState", {})
                        state = "paused" if ps.get("IsPaused") else "playing"
                        method = ps.get("PlayMethod", "?")
                        return f"Now {state}: {now_playing.get('Name', '?')} on {device_name} ({method})"

    return f"Play command sent to {device_name} but playback not confirmed after 10s. The device may not have responded."


# Jellyfin splits remote control across two endpoints: playstate commands go to
# /Sessions/{id}/Playing/{cmd}, volume/mute are general commands sent to
# /Sessions/{id}/Command. Map lowercase input to the canonical enum name.
PLAYSTATE_COMMANDS = {
    c.lower(): c for c in (
        "PlayPause", "Pause", "Unpause", "Stop", "NextTrack", "PreviousTrack",
        "Rewind", "FastForward",
    )
}
GENERAL_COMMANDS = {
    c.lower(): c for c in (
        "SetVolume", "VolumeUp", "VolumeDown", "Mute", "Unmute", "ToggleMute",
    )
}


@mcp.tool()
async def jellyfin_command(session_id: str, command: str, volume: int = -1) -> str:
    """Send a playback command to a Jellyfin device.

    Args:
        session_id: Target device session ID from jellyfin_devices
        command: One of: PlayPause, Pause, Unpause, Stop, NextTrack,
                 PreviousTrack, Rewind, FastForward, SetVolume, VolumeUp,
                 VolumeDown, Mute, Unmute, ToggleMute
        volume: Volume level 0-100 — required for SetVolume, ignored otherwise
    """
    key_ = command.strip().lower()
    if key_ not in PLAYSTATE_COMMANDS and key_ not in GENERAL_COMMANDS:
        valid = sorted([*PLAYSTATE_COMMANDS.values(), *GENERAL_COMMANDS.values()])
        return f"Unknown command '{command}'. Valid commands: {', '.join(valid)}"

    arguments = None
    if key_ == "setvolume":
        if not 0 <= volume <= 100:
            return "Error: SetVolume needs volume between 0 and 100"
        arguments = {"Volume": str(volume)}

    url, key = _jellyfin_config()
    async with JellyfinClient(url, key) as client:
        if key_ in PLAYSTATE_COMMANDS:
            name = PLAYSTATE_COMMANDS[key_]
            await client.send_playback_command(session_id, name)
        else:
            name = GENERAL_COMMANDS[key_]
            await client.send_general_command(session_id, name, arguments)
    suffix = f" ({volume})" if arguments else ""
    return f"Sent {name}{suffix} to session {session_id[:12]}..."


# ---------------------------------------------------------------------------
# torrent client tools
# ---------------------------------------------------------------------------


def _format_eta(seconds: int) -> str:
    if seconds <= 0 or seconds >= 8640000:
        return "∞" if seconds >= 8640000 else "—"
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def _match_torrents(torrents: list[dict], query: str) -> list[dict]:
    """Torrents matching *query*: hash-prefix matches if any, else name substring.

    An empty query matches nothing — "" is a prefix of every hash, so it used
    to resolve to whichever torrent came first.
    """
    q = query.strip().lower()
    if not q:
        return []
    by_hash = [t for t in torrents if t.get("hash", "").lower().startswith(q)]
    if by_hash:
        return by_hash
    return [t for t in torrents if q in t.get("name", "").lower()]


def _find_torrent(torrents: list[dict], query: str) -> Optional[dict]:
    matches = _match_torrents(torrents, query)
    return matches[0] if matches else None


def _find_unique_torrent(torrents: list[dict], query: str) -> tuple[Optional[dict], str]:
    """For destructive operations: exactly one match, or (None, error message)."""
    matches = _match_torrents(torrents, query)
    if not matches:
        return None, f"No torrent matching '{query}'"
    if len(matches) > 1:
        listing = "\n".join(f"  {t['hash'][:12]}  {t.get('name', '')}" for t in matches[:10])
        return None, (
            f"'{query}' matches {len(matches)} torrents — use a hash prefix to pick one:\n{listing}"
        )
    return matches[0], ""


_DONE_STATES = {"uploading", "stalledUP", "pausedUP", "queuedUP"}
_QUEUED_STATE = "queuedDL"
_ERROR_STATES = {"error", "missingFiles"}
_NO_SEEDERS_TIMEOUT = int(config.get_env("TORRENT_STALL_TIMEOUT") or 120)
# Most recent search per client (keyed like event interest, by
# clientInfo.name), so torrent_download(n) without a search_id picks from
# the caller's own search, not whichever client searched last. Stateless
# HTTP carries no client identity (all callers are "unknown"), so there the
# fallback is still shared — which is why torrent_search tells the model to
# pass search_id explicitly.
_last_search_by_client: dict[str, str] = {}


def _cleanup_stale_searches(max_age_secs: int = 1800) -> None:
    if not SEARCH_DIR.exists():
        return
    import time
    cutoff = time.time() - max_age_secs
    for f in SEARCH_DIR.glob("*.json"):
        if f.stat().st_mtime < cutoff:
            f.unlink(missing_ok=True)


def _save_search(search_id: str, query: str, results: list[dict], client: str = "unknown") -> None:
    SEARCH_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_searches()
    (SEARCH_DIR / f"{search_id}.json").write_text(
        json.dumps({"query": query, "results": results})
    )
    _last_search_by_client[client] = search_id


def _load_search(search_id: str) -> dict:
    path = SEARCH_DIR / f"{search_id}.json"
    if not path.exists():
        raise ValueError(f"Search '{search_id}' not found. Run torrent_search first.")
    return json.loads(path.read_text())


# ---------------------------------------------------------------------------
# Torrent tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def torrent_search(
    query: str,
    category: str = "",
    limit: int = 0,
    sort: str = "seeders",
    imdb: str = "",
    ctx: Context = None,
) -> str:
    """Search for torrents across all configured indexers. Returns a numbered list.
    Use torrent_download with a result number to start downloading.

    Duplicates across indexers are merged (the Indexer column shows "+N" when
    several carry the same torrent). Indexers that are failing are benched
    automatically; the status line under the table shows what each returned.
    If results are thin, simpler query variants are tried automatically.
    The Note column flags suspicious results (archive, executable, too small
    for the stated resolution) — prefer clean results.

    Args:
        query: Search term (e.g. "The Matrix 1999", "Breaking Bad S03E07", "Pink Floyd Dark Side of the Moon FLAC")
        category: Filter by category — "movies", "tv", or "music"
        limit: Maximum number of results to return. 0 means default (50).
        sort: Sort results by "seeders" (default) or "size"
        imdb: Optional IMDb ID (e.g. "tt0903747") for ID-based sources. For TV
            it's looked up automatically from the show name.
    """
    cat_id = CATEGORY_MAP.get(category) if category else None
    search_limit = limit or 50

    out = await search_engine.search(query, category=cat_id, limit=max(search_limit, 50),
                                     imdb=imdb or None)
    results = out.results
    results.sort(
        key=lambda r: r.get("Seeders" if sort == "seeders" else "Size", 0) or 0,
        reverse=True,
    )
    results = results[:search_limit]

    search_id = secrets.token_hex(3)
    _save_search(search_id, query, results, client=_client_name(ctx))

    rows = []
    for i, r in enumerate(results):
        rows.append({
            "num": str(i + 1),
            "title": r.get("Title", ""),
            "size": format_size(r.get("Size")),
            "seeders": str(r.get("Seeders", 0)),
            "indexer": r.get("Tracker", "") or "",
            "note": r.get("Note", "") or "",
        })
    table = format_table(rows, [
        ("#", "num", 4),
        ("Title", "title", 55),
        ("Size", "size", 10),
        ("S", "seeders", 5),
        ("Indexer", "indexer", 18),
        ("Note", "note", 22),
    ])

    lines = [table, ""]
    lines.append(f"{len(results)} results (search id: {search_id}). "
                 f"Download with torrent_download(number, search_id=\"{search_id}\").")
    lines.append("Indexers: " + " · ".join(
        f"{o.id} {o.summary}" + (" [probe]" if o.probe else "") for o in out.outcomes))
    if out.variants:
        lines.append("Also tried: " + "; ".join(out.variants))
    searched = [o for o in out.outcomes if o.status not in ("benched", "skipped")]
    failed = [o for o in searched if o.status not in ("ok", "empty")]
    if searched and len(failed) * 2 >= len(searched):
        lines.append(f"WARNING: search is degraded — {len(failed)} of {len(searched)} indexers "
                     f"failed. Few/no results may not mean the release doesn't exist; "
                     f"retry later or check torrent_indexers.")
    for note in out.notes:
        lines.append(f"Health: {note}")
    return "\n".join(lines)


@mcp.tool()
async def torrent_download(
    number: int,
    timeout: int = 120,
    category: str = "",
    tag: str = "",
    search_id: str = "",
    ctx: Context = None,
) -> str:
    """Download a torrent from the most recent search results.
    Resolves the download link, adds to the torrent client, and monitors it
    until its health is known — typically 10-20 seconds, up to ~2 minutes
    for slow starters.

    Returns as soon as the torrent is either:
    - Healthy and downloading (seeders connected, progress advancing) —
      tell the user it's downloading and they can check back later with
      torrent_list / torrent_info
    - Complete (small/fast torrents may finish within the window)
    - Dead (no seeders found) — auto-removed, suggest trying the next result
    - Errored — report the error

    IMPORTANT: Before downloading, ALWAYS check Jellyfin first (jellyfin_search)
    to confirm the movie/episode/album is not already in the library. Do not download duplicates.

    Args:
        number: Result number from torrent_search (e.g. 1, 2, 3)
        timeout: Max seconds to wait for health check (default 120, i.e. 2 minutes)
        category: Category tag for organizing (e.g. "tv", "movies", "music")
        tag: Custom tag for tracking this download
        search_id: Search id from the torrent_search output. Always pass it:
            omitted, it falls back to your most recent search, which on a
            stateless server may be another client's.
    """
    sid = search_id or _last_search_by_client.get(_client_name(ctx))
    if not sid:
        return "Error: no search results. Run torrent_search first (and pass its search_id)."

    idx = number - 1
    if idx < 0:
        return "Error: number must be >= 1"

    try:
        data = _load_search(sid)
    except ValueError as e:
        return str(e)

    results = data["results"]
    if idx >= len(results):
        return f"Error: #{number} out of range (search has {len(results)} results)"

    result = results[idx]
    title = result.get("Title", "unknown")

    # Resolve download source — a magnet if any source has one, else each
    # source's link in turn (a dead details page falls back to the next)
    if not (result.get("MagnetUri") or result.get("Link") or result.get("Sources")):
        return f"Error: #{number} has no download link"
    try:
        resolved, _via = await search_engine.resolve_any(result)
    except Exception as e:
        return f"Error resolving download for #{number} (tried every source): {e}"
    if isinstance(resolved, str):
        source = resolved
    else:
        tmp_path = SEARCH_DIR / f"{sid}_{idx}.torrent"
        tmp_path.write_bytes(resolved)
        source = str(tmp_path)

    # Add to torrent client
    save_path = config.get_env("TEMP_DOWNLOAD_LOCATION", "TEMPORARY_DOWNLOAD_LOCATION")
    if not save_path:
        save_path = str(Path(tempfile.gettempdir()) / "media-box" / "downloads")
        Path(save_path).mkdir(parents=True, exist_ok=True)

    client = _torrent_client()
    t_hash = await client.add_torrent(
        source, save_path=save_path, category=category, tag=tag,
    )
    # the caller added it, so they're interested: route the completion event
    # to them (delivered if they subscribe_events; silently dropped otherwise)
    _register_interest(ctx, t_hash)

    # Monitor torrent health — wait up to timeout to see if it's viable
    timeout = min(max(timeout, 30), 300)
    payload_warning = [""]

    async def _monitor() -> str:
        payload_checked = False
        queued_for = 0
        interval = 5
        elapsed = 0
        name = title
        ever_had_seeders = False
        last_status = ""
        prev_progress = -1.0

        while True:
            torrents = await client.get_torrents()
            torrent = _find_torrent(torrents, t_hash)
            if not torrent:
                if elapsed < 15:
                    await asyncio.sleep(5)
                    elapsed += 5
                    continue
                return f"ERROR: Torrent not found after adding: {name}"

            state = torrent.get("state", "")
            progress = torrent.get("progress", 0)
            dlspeed = torrent.get("dlspeed", 0)
            eta = torrent.get("eta", 0)
            num_seeds = torrent.get("num_seeds", 0)
            name = torrent.get("name", name)

            if num_seeds > 0:
                ever_had_seeders = True

            # Once metadata arrives, look at the file list: executables or no
            # expected media at all = fake/unusable -> remove now; archive-only -> warn
            if not payload_checked:
                files = await client.get_torrent_files(t_hash)
                if files:
                    payload_checked = True
                    verdict, detail = _inspect_payload(files, category=category)
                    if verdict == "reject":
                        await client.delete_torrent(t_hash, delete_files=True)
                        return (
                            f"REJECTED (removed): {name} ({t_hash[:12]}) — {detail}. "
                            f"Looks fake or unusable; try another search result."
                        )
                    if verdict == "warn":
                        payload_warning[0] = detail

            last_status = (
                f"{format_progress(progress)}  "
                f"{format_size(dlspeed)}/s  "
                f"ETA {_format_eta(eta)}  "
                f"Seeds {num_seeds}"
            )

            # Already finished (small/fast torrent)
            if state in _DONE_STATES and (ever_had_seeders or progress >= 1.0):
                save = torrent.get("save_path", save_path)
                return (
                    f"Complete: {name} ({t_hash[:12]})\n{last_status}\n"
                    f"Save path: {save}"
                )

            if state in _ERROR_STATES:
                error_detail = torrent.get("error", "")
                error_msg = f"ERROR: {name} ({t_hash[:12]})"
                if error_detail:
                    error_msg += f"\nReason: {error_detail}"
                else:
                    error_msg += f"\nState: {STATE_MAP.get(state, state)}"
                error_msg += "\nCheck save_path is writable and has enough disk space. Use torrent_logs() for more detail."
                return error_msg

            # Waiting for a download slot (libtorrent's queue): it has no peers
            # because it hasn't started — not dead. Report it rather than
            # sitting out the stall timeout and deleting a good torrent.
            if state == _QUEUED_STATE:
                queued_for += interval
                if queued_for >= 10:  # not a momentary queue-manager blip
                    n_dl = sum(1 for t in torrents if t.get("state") in ("downloading", "stalledDL", "metaDL"))
                    n_q = sum(1 for t in torrents if t.get("state") == _QUEUED_STATE)
                    return (
                        f"QUEUED: {name} ({t_hash[:12]})\n"
                        f"Waiting for a download slot — {n_dl} downloading, {n_q} queued. "
                        f"It starts automatically when a slot frees up (you'll get a "
                        f"torrent_healthy event if subscribed). This is not a dead torrent: "
                        f"don't delete or replace it. Tell the user it's queued."
                    )

            # Seeders connected and progress advanced between two polls — it's
            # demonstrably healthy, so return now instead of making the caller
            # sit out the rest of the window.
            if num_seeds > 0 and 0 <= prev_progress < progress:
                return (
                    f"DOWNLOADING: {name} ({t_hash[:12]})\n{last_status}\n"
                    f"Healthy — {num_seeds} seeder(s) connected and progress advancing. "
                    f"The download continues in the background. Tell the user it's in "
                    f"progress; check later with torrent_info or torrent_list. If they'd "
                    f"prefer a different result, use torrent_delete to remove this one first."
                )
            prev_progress = progress

            # No seeders after the stall timeout (time spent queued doesn't
            # count) — dead torrent, remove it
            if (elapsed - queued_for >= _NO_SEEDERS_TIMEOUT and not ever_had_seeders
                    and progress < 1.0 and state != _QUEUED_STATE):
                await client.delete_torrent(t_hash, delete_files=True)
                return (
                    f"DEAD TORRENT (removed): {name} — no seeders after {_NO_SEEDERS_TIMEOUT}s ({t_hash[:12]}). "
                    f"Try the next search result, or re-search with a different indexer."
                )

            # Checks above run once more at elapsed == timeout: with the default
            # timeout == stall timeout (120s), a `while elapsed < timeout` loop
            # exited just before the dead-torrent check could ever fire.
            if elapsed >= timeout:
                break
            await asyncio.sleep(interval)
            elapsed += interval

        # Health check window expired — torrent is alive but never proved itself
        if ever_had_seeders:
            return (
                f"DOWNLOADING: {name} ({t_hash[:12]})\n{last_status}\n"
                f"The torrent is healthy and downloading. Tell the user it's in progress "
                f"and they can check status with torrent_info or torrent_list. "
                f"If they'd prefer a different result, use torrent_delete to remove this one first."
            )
        else:
            return (
                f"SLOW START: {name} ({t_hash[:12]})\n{last_status}\n"
                f"No seeders found yet but still searching. Ask the user: wait it out, "
                f"or try the next search result? Use torrent_delete to remove if switching."
            )


    msg = await _monitor()
    if payload_warning[0]:
        msg += f"\nWARNING: {payload_warning[0]}"
    return msg

@mcp.tool()
async def torrent_list(
    filter: str = "",
    category: str = "",
    state: str = "",
) -> str:
    """List active and completed torrents.

    Args:
        filter: Filter by name substring
        category: Filter by category
        state: Filter by state (Downloading, Completed, Stalled, Paused, Error)
    """
    client = _torrent_client()
    torrents = await client.get_torrents(category=category or None)

    if filter:
        filt = filter.lower()
        torrents = [t for t in torrents if filt in t.get("name", "").lower()]

    if state:
        state_filter = state.lower()
        if state_filter == "completed":
            completed_states = {"seeding", "completed"}
            torrents = [
                t for t in torrents
                if STATE_MAP.get(t.get("state", ""), t.get("state", "")).lower() in completed_states
            ]
        else:
            torrents = [
                t for t in torrents
                if STATE_MAP.get(t.get("state", ""), t.get("state", "")).lower() == state_filter
            ]

    rows = []
    for t in torrents:
        seeds = f"{t.get('num_seeds', 0)}/{t.get('num_seeds_swarm', 0)}"
        peers = f"{t.get('num_peers', 0)}/{t.get('num_peers_swarm', 0)}"
        rows.append({
            "name": t.get("name", ""),
            "size": format_size(t.get("size")),
            "progress": format_progress(t.get("progress", 0)),
            "state": STATE_MAP.get(t.get("state", ""), t.get("state", "")),
            "seeds": seeds,
            "peers": peers,
            "hash": t.get("hash", "")[:12],
        })
    return format_table(rows, [
        ("Name", "name", 0),
        ("Size", "size", 10),
        ("Progress", "progress", 28),
        ("State", "state", 12),
        ("Seeds", "seeds", 7),
        ("Peers", "peers", 7),
        ("Hash", "hash", 12),
    ])


@mcp.tool()
async def torrent_info(query: str) -> str:
    """Get detailed info about a torrent — progress, speed, ETA, save path, files.

    Args:
        query: Torrent hash prefix or name substring
    """
    client = _torrent_client()
    torrents = await client.get_torrents()
    torrent = _find_torrent(torrents, query)
    if not torrent:
        return f"No torrent matching '{query}'"

    h = torrent["hash"]
    files = await client.get_torrent_files(h)

    state = STATE_MAP.get(torrent.get("state", ""), torrent.get("state", ""))
    progress = torrent.get("progress", 0)
    save_path = torrent.get("save_path", "")

    lines = [
        f"Name:       {torrent.get('name')}",
        f"Hash:       {h[:12]}",
        f"State:      {state}",
        f"Progress:   {format_progress(progress)}",
        f"Size:       {format_size(torrent.get('size'))}",
        f"Speed:      {format_size(torrent.get('dlspeed', 0))}/s ↓  {format_size(torrent.get('upspeed', 0))}/s ↑",
        f"ETA:        {_format_eta(torrent.get('eta', 0))}",
        f"Seeds:      {torrent.get('num_seeds', 0)} connected, {torrent.get('num_seeds_swarm', 0)} in swarm",
        f"Peers:      {torrent.get('num_peers', 0)} connected, {torrent.get('num_peers_swarm', 0)} in swarm",
        f"Ratio:      {torrent.get('ratio', 0):.2f}",
        f"Save path:  {save_path}",
    ]

    # Tracker info
    trackers = await client.get_torrent_trackers(h)
    if trackers:
        lines.append(f"\nTrackers ({len(trackers)}):")
        for tr in trackers:
            msg = f"  {tr['url']}  (seeds: {tr['seeds']}, peers: {tr['peers']})"
            if tr.get("message"):
                msg += f"  [{tr['message']}]"
            lines.append(msg)

    if files:
        lines.append(f"\nFiles ({len(files)}):")
        for f in files:
            pct = f.get("progress", 0) * 100
            lines.append(f"  {pct:5.1f}%  {format_size(f.get('size')):>10s}  {f.get('name', '')}")

    return "\n".join(lines)


@mcp.tool()
async def torrent_peers(query: str) -> str:
    """List connected peers for a torrent — shows IP, client, speed, and flags.

    Args:
        query: Torrent hash prefix or name substring
    """
    client = _torrent_client()
    torrents = await client.get_torrents()
    torrent = _find_torrent(torrents, query)
    if not torrent:
        return f"No torrent matching '{query}'"

    h = torrent["hash"]
    peers = await client.get_torrent_peers(h)
    if not peers:
        return f"No connected peers for {torrent.get('name', h[:12])}"

    rows = []
    for p in peers:
        rows.append({
            "ip": p["ip"],
            "client": p.get("client", "")[:20],
            "progress": format_progress(p.get("progress", 0)),
            "down": f"{format_size(p.get('down_speed', 0))}/s",
            "up": f"{format_size(p.get('up_speed', 0))}/s",
            "flags": p.get("flags", ""),
        })
    return format_table(rows, [
        ("IP", "ip", 15),
        ("Client", "client", 20),
        ("Progress", "progress", 28),
        ("Down", "down", 12),
        ("Up", "up", 12),
        ("Flags", "flags", 0),
    ])


@mcp.tool()
async def torrent_delete(query: str, delete_files: bool = False) -> str:
    """Delete a torrent by hash prefix or name.

    Args:
        query: Torrent hash prefix or name substring
        delete_files: Also delete downloaded files from disk
    """
    client = _torrent_client()
    torrents = await client.get_torrents()
    torrent, err = _find_unique_torrent(torrents, query)
    if not torrent:
        return err

    h = torrent["hash"]
    name = torrent.get("name", h[:12])
    await client.delete_torrent(h, delete_files=delete_files)
    action = "Deleted with files" if delete_files else "Deleted"
    return f"{action}: {name} ({h[:12]})"


@mcp.tool()
async def torrent_wait(query: str, timeout: int = 1800) -> str:
    """Wait for a torrent to finish downloading.

    IMPORTANT: This tool blocks until the download completes (can take minutes
    to hours). ALWAYS call this from a subagent/background task, never in the
    main conversation thread — it will freeze the chat.

    Args:
        query: Torrent hash prefix or name substring
        timeout: Max seconds to wait (default 1800)
    """
    client = _torrent_client()
    timeout = min(max(timeout, 60), 1800)
    interval = 10

    torrents = await client.get_torrents()
    torrent = _find_torrent(torrents, query)
    if not torrent:
        return f"No torrent matching '{query}'"

    t_hash = torrent["hash"]
    name = torrent.get("name", t_hash[:12])
    elapsed = 0
    queued_for = 0  # time spent waiting for a download slot
    ever_had_seeders = False
    last_status = ""

    while True:
        torrents = await client.get_torrents()
        torrent = _find_torrent(torrents, t_hash)
        if not torrent:
            return f"ERROR: Torrent disappeared: {name}"

        state = torrent.get("state", "")
        progress = torrent.get("progress", 0)
        dlspeed = torrent.get("dlspeed", 0)
        eta = torrent.get("eta", 0)
        num_seeds = torrent.get("num_seeds", 0)

        if num_seeds > 0:
            ever_had_seeders = True

        last_status = (
            f"{format_progress(progress)}  "
            f"{format_size(dlspeed)}/s  "
            f"ETA {_format_eta(eta)}  "
            f"Seeds {num_seeds}"
        )

        if state in _DONE_STATES and (ever_had_seeders or progress >= 1.0):
            save = torrent.get("save_path", "")
            return f"Complete: {name} ({t_hash[:12]})\n{last_status}\nSave path: {save}"

        if state in _ERROR_STATES:
            error_detail = torrent.get("error", "")
            error_msg = f"ERROR: {name} ({t_hash[:12]})"
            if error_detail:
                error_msg += f"\nReason: {error_detail}"
            else:
                error_msg += f"\nState: {STATE_MAP.get(state, state)}"
            error_msg += "\nCheck save_path is writable and has enough disk space. Use torrent_logs() for more detail."
            return error_msg

        if state == _QUEUED_STATE:
            queued_for += interval
        elif (elapsed - queued_for >= _NO_SEEDERS_TIMEOUT and not ever_had_seeders
                and progress < 1.0):
            await client.delete_torrent(t_hash, delete_files=True)
            return (
                f"DEAD TORRENT (removed): {name} — no seeders after {_NO_SEEDERS_TIMEOUT}s ({t_hash[:12]}). "
                f"Try the next search result, or re-search with a different indexer."
            )

        if elapsed >= timeout:   # final check ran at elapsed == timeout
            break
        await asyncio.sleep(interval)
        elapsed += interval

    return f"TIMEOUT after {timeout}s: {name} ({t_hash[:12]})\n{last_status}"


@mcp.tool()
async def torrent_watch(query: str, ctx: Context = None) -> str:
    """Get a completion event when an existing torrent finishes downloading.

    Torrents you add via torrent_download are watched automatically — use this
    for one that is already downloading (see torrent_list). The event is
    delivered to your subscribed session (see subscribe_events); unlike
    torrent_wait, this returns immediately instead of blocking.

    Args:
        query: Torrent hash prefix or name substring
    """
    client = _torrent_client()
    torrents = await client.get_torrents()
    torrent = _find_torrent(torrents, query)
    if not torrent:
        return f"No torrent matching '{query}'"
    name = torrent.get("name", torrent["hash"][:12])
    if torrent.get("state") in _DONE_STATES:
        return f"Already complete: {name} — no event will fire."
    _register_interest(ctx, torrent["hash"])
    return f"Watching {name} — a completion event will be delivered when it finishes."


@mcp.tool()
async def torrent_logs(limit: int = 100) -> str:
    """Show recent libtorrent engine logs for diagnosing torrent issues
    (connectivity, port mapping, peer errors, etc.). Only use when the user
    asks to troubleshoot torrent problems.

    Args:
        limit: Number of recent log entries to return (default 100)
    """
    client = _torrent_client()
    client._process_alerts()
    entries = client.get_logs(limit=limit)
    if not entries:
        return "No log entries yet."
    return "\n".join(entries)


@mcp.tool()
async def torrent_indexers(reset: str = "", probe: bool = False) -> str:
    """Show torrent indexer health: which are active, benched (auto-skipped
    after repeated failures), success rate, latency and last result.

    Benched indexers come back on their own (a trial query after the
    cooldown, plus background probes). Use this when searches look degraded.

    Args:
        reset: Indexer id to un-bench now ("all" for every indexer)
        probe: Run a health probe of every indexer now (takes ~10-30s)
    """
    lines = []
    h = search_engine.health()
    if reset:
        done = h.reset(None if reset == "all" else reset)
        h.save()
        lines.append(f"Reset: {', '.join(done) or 'nothing to reset'}")
    if probe:
        notes = await search_engine.run_canaries()
        lines.append("Probe done." + ("" if not notes else " " + "; ".join(notes)))
    await search_engine._get_pyackett()
    ids = search_engine._indexer_ids
    rows = h.rows(ids)
    lines.append(format_table(rows, [
        ("Indexer", "id", 22),
        ("State", "state", 14),
        ("Success", "success", 12),
        ("Latency", "latency", 8),
        ("Last result", "last", 34),
    ]))
    reasons = [f"  {r['id']}: {r['reason']}" for r in rows if r["reason"]]
    if reasons:
        lines.append("Bench reasons:\n" + "\n".join(reasons))
    configured = set(search_engine.configured_indexer_ids())
    missing = sorted(configured - set(ids))
    if missing:
        lines.append(f"Not loaded (unknown id or failed to configure): {', '.join(missing)}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# TVMaze tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def tvmaze_search(query: str) -> str:
    """Search for TV shows on TVMaze.

    Args:
        query: Show name to search for
    """
    async with TVMazeClient() as client:
        results = await client.search_shows(query)

    rows = []
    for item in results:
        show = item.get("show", {})
        network = (show.get("network") or show.get("webChannel") or {}).get("name", "")
        rows.append({
            "id": str(show.get("id", "")),
            "name": show.get("name", ""),
            "year": (show.get("premiered") or "")[:4],
            "status": show.get("status", ""),
            "network": network,
            "score": f"{item.get('score', 0):.1f}",
        })
    return format_table(rows, [
        ("ID", "id", 7),
        ("Name", "name", 35),
        ("Year", "year", 6),
        ("Status", "status", 12),
        ("Network", "network", 18),
        ("Score", "score", 6),
    ])


@mcp.tool()
async def tvmaze_show(show_id: int) -> str:
    """Get detailed information about a TV show from TVMaze.

    Args:
        show_id: TVMaze show ID
    """
    async with TVMazeClient() as client:
        show = await client.get_show(show_id)

    if not show:
        return f"Show {show_id} not found"

    network = (show.get("network") or show.get("webChannel") or {}).get("name", "N/A")
    rating = show.get("rating", {}).get("average")
    genres = ", ".join(show.get("genres", [])) or "N/A"
    summary = strip_html(show.get("summary", ""))

    lines = [
        f"Name:      {show.get('name')}",
        f"ID:        {show.get('id')}",
        f"Status:    {show.get('status')}",
        f"Premiered: {show.get('premiered', 'N/A')}",
        f"Ended:     {show.get('ended', 'N/A')}",
        f"Network:   {network}",
        f"Rating:    {rating}/10" if rating else "Rating:    N/A",
        f"Genres:    {genres}",
        f"URL:       {show.get('url', 'N/A')}",
    ]
    if summary:
        lines.append(f"Summary:   {truncate(summary, 120)}")

    return "\n".join(lines)


@mcp.tool()
async def tvmaze_episodes(show_id: int, season: int = 0) -> str:
    """List episodes for a TV show from TVMaze.

    Args:
        show_id: TVMaze show ID
        season: Filter to a specific season number. 0 means all seasons.
    """
    async with TVMazeClient() as client:
        if season:
            seasons = await client.get_seasons(show_id)
            season_id = None
            for s in seasons:
                if s.get("number") == season:
                    season_id = s["id"]
                    break
            if season_id is None:
                return f"Season {season} not found"
            episodes = await client.get_season_episodes(season_id)
        else:
            episodes = await client.get_episodes(show_id)

    rows = []
    for ep in episodes:
        s = ep.get("season", "")
        e = ep.get("number", "")
        code = f"S{s:02d}E{e:02d}" if isinstance(s, int) and isinstance(e, int) else f"S{s}E{e}"
        rows.append({
            "ep": code,
            "name": ep.get("name", ""),
            "airdate": ep.get("airdate", "TBA"),
            "runtime": str(ep.get("runtime", "")) + "m" if ep.get("runtime") else "",
        })
    return format_table(rows, [
        ("Ep", "ep", 8),
        ("Name", "name", 40),
        ("Airdate", "airdate", 12),
        ("Runtime", "runtime", 8),
    ])


@mcp.tool()
async def tvmaze_seasons(show_id: int) -> str:
    """List seasons for a TV show from TVMaze.

    Args:
        show_id: TVMaze show ID
    """
    async with TVMazeClient() as client:
        seasons = await client.get_seasons(show_id)

    rows = []
    for s in seasons:
        num = s.get("number")
        if num is None:
            continue
        rows.append({
            "num": str(num),
            "episodes": str(s.get("episodeOrder", "?")),
            "premiere": s.get("premiereDate", "TBA"),
            "end": s.get("endDate", "TBA"),
            "id": str(s.get("id", "")),
        })
    return format_table(rows, [
        ("#", "num", 4),
        ("Episodes", "episodes", 10),
        ("Premiere", "premiere", 12),
        ("End", "end", 12),
        ("Season ID", "id", 10),
    ])


@mcp.tool()
async def tvmaze_lookup(imdb: str = "", tvdb: str = "") -> str:
    """Look up a TV show on TVMaze by external ID.

    Args:
        imdb: IMDB ID (e.g. "tt0903747")
        tvdb: TheTVDB numeric ID
    """
    if not imdb and not tvdb:
        return "Error: provide either imdb or tvdb"

    params = {}
    if imdb:
        params["imdb"] = imdb
    elif tvdb:
        params["thetvdb"] = tvdb

    async with TVMazeClient() as client:
        show = await client.lookup_show(**params)

    if not show:
        return "No show found for given ID"

    network = (show.get("network") or show.get("webChannel") or {}).get("name", "N/A")
    lines = [
        f"Name:      {show.get('name')}",
        f"ID:        {show.get('id')}",
        f"Status:    {show.get('status')}",
        f"Premiered: {show.get('premiered', 'N/A')}",
        f"Network:   {network}",
        f"URL:       {show.get('url', 'N/A')}",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# MusicBrainz tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def musicbrainz_search_artist(query: str) -> str:
    """Search for music artists on MusicBrainz.

    Args:
        query: Artist name to search for (e.g. "Pink Floyd", "Radiohead")
    """
    async with MusicBrainzClient() as client:
        artists = await client.search_artists(query)

    rows = []
    for a in artists:
        rows.append({
            "name": a.get("name", ""),
            "type": a.get("type", ""),
            "country": a.get("country", ""),
            "disambiguation": a.get("disambiguation", ""),
            "id": a.get("id", ""),
        })
    return format_table(rows, [
        ("Artist", "name", 30),
        ("Type", "type", 10),
        ("Country", "country", 8),
        ("Notes", "disambiguation", 25),
        ("ID", "id", 36),
    ])


@mcp.tool()
async def musicbrainz_search_album(query: str, artist: str = "") -> str:
    """Search for music albums/EPs/singles (release groups) on MusicBrainz.

    Args:
        query: Album title to search for (e.g. "The Dark Side of the Moon")
        artist: Optional artist name to narrow results (e.g. "Pink Floyd")
    """
    async with MusicBrainzClient() as client:
        albums = await client.search_albums(query, artist=artist or None)

    rows = []
    for rg in albums:
        rows.append({
            "title": rg.get("title", ""),
            "artist": format_artist_credit(rg.get("artist-credit")),
            "year": (rg.get("first-release-date") or "")[:4],
            "type": rg.get("primary-type", ""),
            "id": rg.get("id", ""),
        })
    return format_table(rows, [
        ("Album", "title", 35),
        ("Artist", "artist", 25),
        ("Year", "year", 6),
        ("Type", "type", 8),
        ("ID", "id", 36),
    ])


@mcp.tool()
async def musicbrainz_artist_albums(artist_id: str) -> str:
    """List studio albums and EPs for an artist on MusicBrainz.

    Args:
        artist_id: MusicBrainz artist ID (from musicbrainz_search_artist)
    """
    async with MusicBrainzClient() as client:
        albums = await client.get_artist_albums(artist_id)

    albums.sort(key=lambda rg: rg.get("first-release-date") or "9999")
    rows = []
    for rg in albums:
        rows.append({
            "title": rg.get("title", ""),
            "year": (rg.get("first-release-date") or "")[:4],
            "type": rg.get("primary-type", ""),
            "id": rg.get("id", ""),
        })
    return format_table(rows, [
        ("Album", "title", 42),
        ("Year", "year", 6),
        ("Type", "type", 8),
        ("ID", "id", 36),
    ])


@mcp.tool()
async def musicbrainz_tracks(album_id: str) -> str:
    """Get the canonical tracklist for an album from MusicBrainz.

    Args:
        album_id: MusicBrainz release-group ID (from musicbrainz_search_album or
                  musicbrainz_artist_albums) or a specific release ID
    """
    async with MusicBrainzClient() as client:
        releases = await client.get_album_releases(album_id)
        release = pick_best_release(releases) if releases else await client.get_release(album_id)

    if not release:
        return f"No release found for ID '{album_id}'"

    title = release.get("title", "")
    artist = format_artist_credit(release.get("artist-credit"))
    date = release.get("date", "")
    media_list = release.get("media") or []
    multi_disc = len(media_list) > 1

    rows = []
    for m_idx, medium in enumerate(media_list, 1):
        disc_pos = medium.get("position") or m_idx
        for tr in medium.get("tracks") or []:
            num = tr.get("number") or str(tr.get("position", ""))
            if str(num).isdigit():
                num_str = f"{int(num):02d}"
            else:
                num_str = str(num)
            pos = f"{disc_pos}-{num_str}" if multi_disc else num_str
            rows.append({
                "num": pos,
                "title": tr.get("title", ""),
                "dur": _format_duration_ms(tr.get("length")),
            })

    header = f"{artist} — {title}" if artist else title
    if date:
        header += f" ({date[:4]})"
    if multi_disc:
        header += f" [{len(media_list)} discs]"

    table = format_table(rows, [
        ("#", "num", 6),
        ("Track", "title", 50),
        ("Time", "dur", 6),
    ])
    return f"{header}\n\n{table}"


# ---------------------------------------------------------------------------
# Mover tools
# ---------------------------------------------------------------------------


def _normalize_unicode(s: str) -> str:
    """Normalize Unicode for filename matching.

    MCP JSON transport can mangle curly quotes (U+2018/2019) to straight
    quotes (U+0027), causing FileNotFoundError. This normalizes both sides
    so matching works regardless.
    """
    import unicodedata
    s = unicodedata.normalize("NFC", s)
    s = s.replace("\u2018", "'").replace("\u2019", "'")  # curly single quotes
    s = s.replace("\u201C", '"').replace("\u201D", '"')  # curly double quotes
    s = s.replace("\u2013", "-").replace("\u2014", "-")  # en/em dash
    return s


def _resolve_source(source: Path) -> Path:
    if source.is_absolute():
        resolved = source
    else:
        (temp_dir,) = config.require_env("TEMP_DOWNLOAD_LOCATION")
        resolved = Path(temp_dir) / source

    # If the exact path exists, use it
    if resolved.is_file():
        return resolved

    # Fuzzy match: the MCP JSON transport may have mangled Unicode characters
    # in the filename. List the parent directory and match after normalization.
    parent = resolved.parent
    if parent.is_dir():
        target = _normalize_unicode(resolved.name)
        for entry in parent.iterdir():
            if _normalize_unicode(entry.name) == target:
                return entry

    return resolved  # return as-is, _validate_source will report the error


def _validate_source(source: Path) -> Optional[str]:
    if not source.is_file():
        return f"Error: source file not found: {source}"
    if source.suffix.lower() not in MEDIA_EXTENSIONS:
        return (
            f"Error: unrecognised extension '{source.suffix}'. "
            f"Allowed: {', '.join(sorted(MEDIA_EXTENSIONS))}"
        )
    return None


def _validate_music_source(source: Path) -> Optional[str]:
    if not source.is_file():
        return f"Error: source file not found: {source}"
    if source.suffix.lower() not in MUSIC_EXTENSIONS:
        return (
            f"Error: unrecognised music extension '{source.suffix}'. "
            f"Allowed: {', '.join(sorted(MUSIC_EXTENSIONS))}"
        )
    return None


def _bad_name(value: str, what: str) -> Optional[str]:
    """Reject a library path component that could escape its folder.

    dest_name / show come from the model, often derived from torrent names
    (untrusted). Without this, "../../x.mkv" or an absolute path would write
    outside the media library.
    """
    if not value or not value.strip():
        return f"Error: {what} is empty"
    if "/" in value or "\\" in value or value in (".", "..") or "\0" in value:
        return f"Error: {what} must be a plain name with no path separators: {value!r}"
    return None


def _format_file_size(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024:
            return f"{size:.1f} {unit}" if unit != "B" else f"{size} {unit}"
        size /= 1024
    return f"{size:.1f} PB"


@mcp.tool()
async def mover_list(path: str = "") -> str:
    """List files in the temporary download location.

    Args:
        path: Subfolder to list (optional, relative to temp download dir)
    """
    (temp_dir,) = config.require_env("TEMP_DOWNLOAD_LOCATION")
    base = Path(temp_dir).resolve()
    target = (base / path).resolve() if path else base
    if not target.is_relative_to(base):
        return f"Error: path must be inside the download directory: {path}"

    if not target.exists():
        return f"Error: path not found: {target}"

    if target.is_file():
        return f"  {_format_file_size(target.stat().st_size):>10s}  {target.name}"

    entries = sorted(target.iterdir())
    if not entries:
        return "(empty)"

    lines = []
    for entry in entries:
        if entry.is_dir():
            lines.append(f"  {'[dir]':>10s}  {entry.name}/")
        else:
            lines.append(f"  {_format_file_size(entry.stat().st_size):>10s}  {entry.name}")
    return "\n".join(lines)


async def _copy_file(source: Path, dest: Path, *, force: bool = False) -> str:
    if dest.exists() and not force:
        return f"Error: destination already exists: {dest}\nUse force=true to overwrite."
    dest.parent.mkdir(parents=True, exist_ok=True)

    def _do_copy():
        try:
            shutil.copy2(str(source), str(dest))
        except BaseException:
            if dest.exists():
                dest.unlink()
            raise

    await asyncio.get_event_loop().run_in_executor(None, _do_copy)
    return f"Copied: {source}\n    -> {dest}"


async def _cleanup_torrent(torrent_hash: str) -> str:
    client = _torrent_client()
    torrents = await client.get_torrents()
    match, err = _find_unique_torrent(torrents, torrent_hash)
    if not match:
        return f"Torrent cleanup skipped — {err}"
    full_hash = match["hash"]
    await client.delete_torrent(full_hash, delete_files=True)
    return f"Deleted torrent {full_hash[:12]} and remaining files"


@mcp.tool()
async def mover_movie(
    source: str,
    dest_name: str,
    force: bool = False,
    torrent_hash: str = "",
) -> str:
    """Move a movie file to the Jellyfin movies library with proper naming.

    WARNING: This copies large files and can take minutes. Run in a subagent, not the main thread.

    Creates folder structure: Title (Year)/Title (Year).ext

    Args:
        source: Source file path (absolute, or relative to temp download dir)
        dest_name: Destination filename following Jellyfin convention (e.g. "The Matrix (1999).mkv")
        force: Overwrite if destination already exists
        torrent_hash: If provided, delete this torrent and its files after moving
    """
    (movies_dir,) = config.require_env("MOVIES_SAVE_LOCATION")
    err = _bad_name(dest_name, "dest_name")
    if err:
        return err
    source_path = _resolve_source(Path(source))

    err = _validate_source(source_path)
    if err:
        return err

    folder_name = Path(dest_name).stem
    dest = Path(movies_dir) / folder_name / dest_name

    result = await _copy_file(source_path, dest, force=force)

    if torrent_hash:
        cleanup_result = await _cleanup_torrent(torrent_hash)
        result += f"\n{cleanup_result}"

    return result


@mcp.tool()
async def mover_tv(
    source: str,
    dest_name: str,
    show: str,
    season: int,
    force: bool = False,
    torrent_hash: str = "",
) -> str:
    """Move a TV episode file to the Jellyfin TV library with proper naming.

    WARNING: This copies large files and can take minutes. Run in a subagent, not the main thread.

    Creates folder structure: Show Name/Season XX/Show Name - SXXEXX - Title.ext

    Args:
        source: Source file path (absolute, or relative to temp download dir)
        dest_name: Destination filename (e.g. "Breaking Bad - S03E07 - One Minute.mkv")
        show: Show name (used for the top-level folder)
        season: Season number (used for the Season XX subfolder)
        force: Overwrite if destination already exists
        torrent_hash: If provided, delete this torrent and its files after moving (use on last episode only)
    """
    (tv_dir,) = config.require_env("TV_SHOWS_SAVE_LOCATION")
    err = _bad_name(show, "show") or _bad_name(dest_name, "dest_name")
    if err:
        return err
    source_path = _resolve_source(Path(source))

    err = _validate_source(source_path)
    if err:
        return err

    season_folder = f"Season {season:02d}"
    dest = Path(tv_dir) / show / season_folder / dest_name

    result = await _copy_file(source_path, dest, force=force)

    if torrent_hash:
        cleanup_result = await _cleanup_torrent(torrent_hash)
        result += f"\n{cleanup_result}"

    return result


@mcp.tool()
async def mover_tv_batch(
    moves: list[dict],
    show: str,
    season: int,
    force: bool = False,
    torrent_hash: str = "",
) -> str:
    """Move multiple TV episode files to the Jellyfin TV library in one operation.

    WARNING: This copies large files and can take minutes. Run in a subagent, not the main thread.
    Use this instead of calling mover_tv repeatedly for each episode in a season.
    Creates folder structure: Show Name/Season XX/<dest_name>

    Args:
        moves: List of {"source": "<path>", "dest_name": "<filename>"} objects. Source paths can be relative to the temp download dir. Example: [{"source": "torrent-folder/ep01.mkv", "dest_name": "Breaking Bad - S03E01 - No Mas.mkv"}, ...]
        show: Show name (used for the top-level folder)
        season: Season number (used for the Season XX subfolder)
        force: Overwrite if destinations already exist
        torrent_hash: If provided, delete this torrent and its files after all moves complete
    """
    (tv_dir,) = config.require_env("TV_SHOWS_SAVE_LOCATION")
    err = _bad_name(show, "show")
    if err:
        return err
    season_folder = f"Season {season:02d}"
    lines: list[str] = []
    errors = 0

    for i, move in enumerate(moves):
        src = move.get("source", "")
        dest_name = move.get("dest_name", "")
        if not src or not dest_name:
            lines.append(f"#{i + 1}: SKIPPED — missing source or dest_name")
            errors += 1
            continue
        err = _bad_name(dest_name, "dest_name")
        if err:
            lines.append(f"#{i + 1}: {err}")
            errors += 1
            continue

        source_path = _resolve_source(Path(src))
        err = _validate_source(source_path)
        if err:
            lines.append(f"#{i + 1}: {err}")
            errors += 1
            continue

        dest = Path(tv_dir) / show / season_folder / dest_name
        try:
            result = await _copy_file(source_path, dest, force=force)
            lines.append(f"#{i + 1}: {result}")
        except Exception as e:
            lines.append(f"#{i + 1}: ERROR — {e}")
            errors += 1

    if torrent_hash and errors == 0:
        cleanup_result = await _cleanup_torrent(torrent_hash)
        lines.append(cleanup_result)
    elif torrent_hash and errors > 0:
        lines.append(f"Torrent cleanup skipped — {errors} error(s) occurred")

    lines.append(f"\n{len(moves) - errors}/{len(moves)} files moved")
    return "\n".join(lines)


@mcp.tool()
async def mover_music(
    source: str,
    dest_name: str,
    artist: str,
    album: str,
    disc: int = 0,
    force: bool = False,
    torrent_hash: str = "",
) -> str:
    """Move a single music track or companion file (cover art, lyrics) to the
    Jellyfin music library with proper naming.

    Creates folder structure:
        Artist/Album (Year)/01 - Track Title.flac
    or for multi-disc albums (disc > 0):
        Artist/Album (Year)/Disc 1/01 - Track Title.flac

    Args:
        source: Source file path (absolute, or relative to temp download dir)
        dest_name: Destination filename (e.g. "01 - Speak to Me.flac", "cover.jpg")
        artist: Artist name (top-level folder)
        album: Album folder name (e.g. "The Dark Side of the Moon (1973)")
        disc: Disc number for multi-disc albums (0 = single disc, no Disc subfolder)
        force: Overwrite if destination already exists
        torrent_hash: If provided, delete this torrent and its files after moving
    """
    (music_dir,) = config.require_env("MUSIC_SAVE_LOCATION")
    err = _bad_name(artist, "artist") or _bad_name(album, "album") or _bad_name(dest_name, "dest_name")
    if err:
        return err
    source_path = _resolve_source(Path(source))

    err = _validate_music_source(source_path)
    if err:
        return err

    base = Path(music_dir) / artist / album
    dest = base / f"Disc {disc}" / dest_name if disc > 0 else base / dest_name

    result = await _copy_file(source_path, dest, force=force)

    if torrent_hash and not result.startswith("Error:"):
        cleanup_result = await _cleanup_torrent(torrent_hash)
        result += f"\n{cleanup_result}"

    return result


@mcp.tool()
async def mover_music_batch(
    moves: list[dict],
    artist: str,
    album: str,
    disc: int = 0,
    force: bool = False,
    torrent_hash: str = "",
) -> str:
    """Move multiple music tracks (and optional cover art / lyrics) to the
    Jellyfin music library in one operation.

    WARNING: Copying lossless albums (FLAC) can take time. Run in a subagent, not the main thread.
    Use this instead of calling mover_music repeatedly for each track in an album.
    Creates folder structure:
        Artist/Album (Year)/<dest_name>
    or for multi-disc albums (disc > 0):
        Artist/Album (Year)/Disc <N>/<dest_name>

    Args:
        moves: List of {"source": "<path>", "dest_name": "<filename>"} objects
               (optional per-item "disc": <int> overrides the top-level disc).
               Source paths can be relative to the temp download dir.
               Example: [{"source": "album/01.flac", "dest_name": "01 - Speak to Me.flac"}, ...]
        artist: Artist name (top-level folder)
        album: Album folder name (e.g. "The Dark Side of the Moon (1973)")
        disc: Default disc number for multi-disc albums (0 = single disc, no Disc subfolder)
        force: Overwrite if destinations already exist
        torrent_hash: If provided, delete this torrent and its files after all moves complete
    """
    (music_dir,) = config.require_env("MUSIC_SAVE_LOCATION")
    err = _bad_name(artist, "artist") or _bad_name(album, "album")
    if err:
        return err

    base = Path(music_dir) / artist / album
    lines: list[str] = []
    errors = 0

    for i, move in enumerate(moves):
        src = move.get("source", "")
        dest_name = move.get("dest_name", "")
        if not src or not dest_name:
            lines.append(f"#{i + 1}: SKIPPED — missing source or dest_name")
            errors += 1
            continue
        err = _bad_name(dest_name, "dest_name")
        if err:
            lines.append(f"#{i + 1}: {err}")
            errors += 1
            continue

        source_path = _resolve_source(Path(src))
        err = _validate_music_source(source_path)
        if err:
            lines.append(f"#{i + 1}: {err}")
            errors += 1
            continue

        item_disc = move.get("disc", disc) or 0
        dest = base / f"Disc {item_disc}" / dest_name if item_disc > 0 else base / dest_name
        try:
            result = await _copy_file(source_path, dest, force=force)
            if result.startswith("Error:"):
                errors += 1
            lines.append(f"#{i + 1}: {result}")
        except Exception as e:
            lines.append(f"#{i + 1}: ERROR — {e}")
            errors += 1

    if torrent_hash and errors == 0:
        cleanup_result = await _cleanup_torrent(torrent_hash)
        lines.append(cleanup_result)
    elif torrent_hash and errors > 0:
        lines.append(f"Torrent cleanup skipped — {errors} error(s) occurred")

    lines.append(f"\n{len(moves) - errors}/{len(moves)} files moved")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

_TRANSPORT_ALIASES = {
    "http": "streamable-http",
    "streamable-http": "streamable-http",
    "sse": "sse",
    "stdio": "stdio",
}


def main():
    parser = argparse.ArgumentParser(
        description="media-box MCP server",
    )
    parser.add_argument(
        "--transport",
        choices=sorted(_TRANSPORT_ALIASES),
        default=config.get_env("MCP_TRANSPORT") or "http",
        help="MCP transport: http (streamable HTTP, default), sse, or stdio",
    )
    parser.add_argument(
        "--host",
        default=config.get_env("MCP_HOST") or "127.0.0.1",
        help="bind address for http/sse transports (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(config.get_env("MCP_PORT") or 8765),
        help="port for http/sse transports (default: 8765)",
    )
    args = parser.parse_args()

    # The default can come from the config file, which argparse doesn't validate
    transport = _TRANSPORT_ALIASES.get(args.transport)
    if transport is None:
        parser.error(
            f"invalid transport '{args.transport}' "
            f"(choose from {', '.join(sorted(_TRANSPORT_ALIASES))})"
        )

    if transport != "stdio":
        mcp.settings.host = args.host
        mcp.settings.port = args.port
        if args.host not in ("127.0.0.1", "localhost", "::1"):
            # FastMCP enables DNS-rebinding protection in its constructor,
            # based on the host it was built with (the 127.0.0.1 default) —
            # so changing the host afterwards left a localhost-only Host
            # allowlist in place and rejected every request addressed to the
            # LAN IP. A non-loopback bind is reachable from the network anyway.
            mcp.settings.transport_security = None
        if transport == "streamable-http":
            # Stateless by default: with server-side sessions, a server restart
            # invalidates every connected client's mcp-session-id and their next
            # request 404s until they re-initialize. Stateless requests are
            # self-contained, so agents keep working across restarts. BUT
            # server-push events (subscribe_events) need sessions that outlive
            # a request — set MCP_STATELESS=false to enable them; clients then
            # must re-initialize (and re-subscribe) after a server restart.
            mcp.settings.stateless_http = (config.MCP_STATELESS or "true").lower() in ("true", "1", "yes", "on")
        path = mcp.settings.streamable_http_path if transport == "streamable-http" else mcp.settings.sse_path
        print(f"media-box MCP server listening on http://{args.host}:{args.port}{path} ({transport})")

    runners = {
        "stdio": mcp.run_stdio_async,
        "sse": mcp.run_sse_async,
        "streamable-http": mcp.run_streamable_http_async,
    }

    async def _serve():
        # Start the torrent client's background loop now, not on the first
        # tool call: seeding limits, dead-torrent cleanup and completion
        # events must work even when no client has connected since a restart.
        _torrent_client().start_background()
        # warm up search (definitions, indexers) and run indexer health
        # probes / definition refreshes in the background
        maintenance = asyncio.get_running_loop().create_task(search_engine.maintenance_loop())
        try:
            await runners[transport]()
        finally:
            maintenance.cancel()

    try:
        anyio.run(_serve)
    except KeyboardInterrupt:
        # uvicorn has already shut down gracefully by the time asyncio
        # re-raises the Ctrl+C — don't dump a traceback over it
        pass
    finally:
        shutdown_torrent_client()
        # stderr: on stdio transport, stdout carries JSON-RPC only
        print("media-box MCP server stopped, torrent state saved", file=sys.stderr)


if __name__ == "__main__":
    main()
