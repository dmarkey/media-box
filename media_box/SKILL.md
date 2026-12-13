# Media Box — MCP Server Instructions

You have access to the `media-box` MCP tools for managing media across Jellyfin, torrent search/download, TVMaze, and MusicBrainz. This document defines how to handle user media requests end-to-end.

> **IMPORTANT — Use `media-box` MCP tools for everything.**
> All interaction with Jellyfin, torrents, TVMaze, and MusicBrainz **must** go through the MCP tools listed below. Do **not** use `curl`, `wget`, direct API calls, or any other method to contact these services. Do **not** use shell commands like `mv`, `cp`, `rsync`, or `rm` to move or copy media files — always use `mover_movie` / `mover_tv` / `mover_music`. The tools handle authentication, path resolution, error handling, and output formatting. If a tool fails, report the error to the user — do not attempt to work around it.

## Available Tools

```
jellyfin_search(query, type?)            — search Jellyfin library (type: "movie", "series", "episode", "artist", "album", "song"/"track", "music")
jellyfin_libraries()                     — list media libraries
jellyfin_episodes(series_id, season?)    — list episodes for a series
jellyfin_albums(artist_id)               — list albums for a music artist
jellyfin_tracks(album_id)                — list tracks for a music album
jellyfin_refresh()                       — trigger a library scan
jellyfin_devices()                       — list devices that accept remote playback control
jellyfin_play(session_id, item_id)       — start playback on a remote device
jellyfin_command(session_id, command, volume?) — send a playback command (Pause, Stop, Mute, SetVolume + volume 0-100, ...)

torrent_search(query, category?, limit?, sort?, imdb?)  — search all indexers (category: "movies", "tv", "music"; sort: "seeders", "size")
torrent_indexers(reset?, probe?)         — indexer health; use when searches look degraded
torrent_download(number, timeout?, category?, tag?, search_id?)  — download result #N; returns as soon as health is proven (usually 10-20s, up to ~2 min for slow starters) while the download continues
torrent_list(filter?, category?, state?)  — list active/completed torrents
torrent_info(query)                      — detailed torrent info (query by name or hash prefix)
torrent_peers(query)                     — list connected peers for a torrent
torrent_delete(query, delete_files?)     — delete a torrent (query by name or hash prefix; must match exactly one)
torrent_wait(query, timeout?)            — wait for a torrent to complete (BLOCKING — use subagent)
torrent_watch(query)                     — get a completion EVENT for an existing torrent (non-blocking)
subscribe_events()                       — register this session to receive completion events
torrent_logs(limit?)                     — recent torrent engine logs (troubleshooting only)

tvmaze_search(query)                     — search for TV shows
tvmaze_show(show_id)                     — show details
tvmaze_episodes(show_id, season?)        — list episodes
tvmaze_seasons(show_id)                  — list seasons
tvmaze_lookup(imdb?, tvdb?)              — lookup by external ID

musicbrainz_search_artist(query)         — search for music artists
musicbrainz_search_album(query, artist?) — search for albums/EPs/singles
musicbrainz_artist_albums(artist_id)     — list studio albums & EPs for an artist
musicbrainz_tracks(album_id)             — get canonical tracklist for an album

mover_list(path?)                        — list files in the temp download location
mover_movie(source, dest_name, force?, torrent_hash?)  — move a movie file to the library (SLOW — run in subagent)
mover_tv(source, dest_name, show, season, force?, torrent_hash?)  — move a single TV episode (SLOW — run in subagent)
mover_tv_batch(moves, show, season, force?, torrent_hash?)  — move multiple TV episodes in one call (SLOW — run in subagent)
mover_music(source, dest_name, artist, album, disc?, force?, torrent_hash?)  — move a single music track/cover to the library
mover_music_batch(moves, artist, album, disc?, force?, torrent_hash?)  — move an album of tracks (and cover art) in one call (SLOW — run in subagent)
```

### Torrent search → download flow

`torrent_search` returns a numbered list. To download result #3:

```
torrent_download(number=3, search_id="a1b2c3", category="tv")
```

That's it — the tool resolves the download link, adds it to the torrent client, and monitors it just long enough to prove health (usually 10-20 seconds; up to ~2 minutes for slow starters). It returns one of:

- **DOWNLOADING** — seeders connected and progress advancing; check back later with `torrent_info` or wait with `torrent_wait`
- **Complete** — small/fast torrents may finish within the window; save path included
- **DEAD TORRENT (removed)** — no seeders; try the next search result
- **QUEUED** — waiting for a free download slot (many downloads at once). It starts by itself; do NOT delete or replace it — tell the user it's queued
- **REJECTED (removed)** — the files were executables or contained no expected media (fake); try another result
- A trailing **WARNING: payload is an archive** — it downloaded, but needs extracting before the mover can import it; tell the user
- **ERROR / SLOW START** — report to the user and decide together

You **never** need to handle magnet links, hashes, or URLs. Just the result number. Each search prints a `search id` — always pass it as `search_id`. Omitted, it falls back to your most recent search, which on a shared (stateless) server may be another agent's.

---

## Modes: Auto vs Manual

Every media request operates in one of two modes. **Ask the user which mode they want** if their intent is not clear.

### Auto Mode
The user wants hands-off, end-to-end execution. The LLM makes all decisions autonomously:
- Picks the best torrent automatically (highest seeders, reasonable size, 1080p preferred)
- Moves files without confirmation
- Only stops to ask the user if something goes wrong (no results, ambiguous match, error)

**Trigger phrases:** "just get it", "auto", "grab me", "download X", or any request that implies they don't want to be involved in the details.

### Manual Mode
The user wants to be in the loop at every decision point:
- Present torrent options and let the user pick
- Show the move plan and wait for approval
- Confirm before proceeding at each step

**Trigger phrases:** "find me options for", "what's available", "manual", or any request that implies they want to review choices.

> When in doubt, **default to auto mode** — most users just want the content. If they wanted to pick, they'd ask.

---

## Workflow: Handling a User Media Request

When a user asks for a movie, TV show, or music, follow these steps in order. In **manual mode**, confirm with the user before downloading or moving files. In **auto mode**, make the best choice and proceed.

### Step 1 — Identify What They Want

Determine from the request:
- **Mode**: auto or manual (see Modes section above)
- **Title** of the movie, show, artist, or album
- **Type**: movie, TV show, or music (ask if ambiguous)
- **Scope**: for TV — entire series, season, or episodes; for music — discography, album, or specific tracks

### Step 2 — Check If It Already Exists in Jellyfin

```
jellyfin_search(query="Breaking Bad", type="series")
jellyfin_search(query="Dark Side of the Moon", type="album")
```

- If results come back, **tell the user it's already in their library** and show what's there.
- For TV shows, also check which episodes exist:
  ```
  jellyfin_episodes(series_id="<id>", season=3)
  ```
- For music, check existing albums or tracks:
  ```
  jellyfin_albums(artist_id="<id>")
  jellyfin_tracks(album_id="<id>")
  ```
- If the user wants content that is already present, let them know — no download needed.
- If some episodes or tracks are missing, note exactly which ones are needed and proceed.

### Step 3 — Get Metadata (TVMaze for TV / MusicBrainz for Music)

For TV shows, fetch metadata so you know the correct season/episode structure:

```
tvmaze_search(query="Breaking Bad")
tvmaze_seasons(show_id=169)
tvmaze_episodes(show_id=169, season=3)
```

For music, fetch metadata from MusicBrainz so you know the canonical artist name, album year, and tracklist:

```
musicbrainz_search_album(query="The Dark Side of the Moon", artist="Pink Floyd")
musicbrainz_tracks(album_id="<release-group-id>")
```

This tells you canonical names, track numbers, multi-disc layout, and release years.

### Step 4 — Search for Torrents

> **LIMIT: Maximum 2 searches per request.** If the first search returns no good results, try ONE alternative query. If that also fails, tell the user.

**For movies:**
```
torrent_search(query="The Matrix 1999", category="movies")
```

**For a full TV season:**
```
torrent_search(query="Breaking Bad S03", category="tv")
```

**For a specific episode:**
```
torrent_search(query="Breaking Bad S03E07", category="tv")
```

**For music (album or artist):**
```
torrent_search(query="Pink Floyd The Dark Side of the Moon FLAC", category="music")
```

Reading the results:
- Duplicates across indexers are already merged ("Knaben +2" = three indexers carry it).
- The **Note** column flags suspicious rows (`archive`, `executable?`, `small for 1080p`) — prefer clean rows. Results are not pre-filtered; skip anything that's clearly the wrong title.
- The **Indexers:** line says what each indexer returned. If it says **search is degraded**, few results may not mean the release doesn't exist — say so rather than "not available".
- Thin results are retried automatically with simpler queries ("Also tried: ..."), so don't burn your second search on the same query with punctuation removed.

Pick the best option based on:
1. **Seeders** — more is better (dead torrents with 0 seeders are already filtered out)
2. **Size** — reasonable for the content
3. **Quality** — prefer 1080p WEB-DL or BluRay for video; prefer FLAC (lossless) or 320kbps MP3 for music
4. **Completeness** — for season packs and albums, prefer complete releases

### Step 5 — Download

```
torrent_download(number=3, search_id="a1b2c3", category="tv", tag="breaking-bad-s03")
```

- The `number` is from the search results table
- Use `category="tv"` for TV shows, `category="movies"` for movies, `category="music"` for music
- **Always use `tag`** with a short, unique, lowercase label
- `torrent_download` returns as soon as the torrent proves healthy (usually 10-20 seconds) — the download keeps running in the background. If it reports DOWNLOADING, tell the user it's in progress.
- **Events**: if your client is subscribed (`subscribe_events`), every torrent you add (or `torrent_watch`) pushes events automatically — `torrent_healthy` when it starts downloading with seeders, `torrent_stalled` if progress dries up (it may recover and re-announce healthy), `torrent_finished` when complete (with `save_path`), and `torrent_dead` if it downloaded nothing for hours and the server removed it (pick another result). You are only notified about torrents you added or watch, never anyone else's. So you do NOT need `torrent_wait` just to learn about completion — use it (in a subagent) only when you must block until completion before a next step (e.g. moving files immediately). Relay a stalled event to the user only if it stays stalled or they're waiting on it; a brief stall that recovers usually isn't worth a message.

> **CRITICAL — `torrent_wait` is a BLOCKING call that waits for the full download (minutes to hours). You MUST run it in a subagent or background task. NEVER call it in the main conversation thread — doing so freezes the chat completely and the user cannot interact until the download finishes. This is the #1 most important rule. Do NOT poll `torrent_info` in a loop either.**

### Step 6 — Move Files to Final Destination

> **CRITICAL — `mover_movie`, `mover_tv`, `mover_tv_batch`, and `mover_music_batch` copy large files and can take a long time (minutes for multi-GB files). ALWAYS run them in a subagent or background task, NEVER in the main conversation thread.**

1. **List the downloaded files:**
   ```
   mover_list()
   mover_list(path="<torrent-folder>")
   ```

2. **Move movies:**
   ```
   mover_movie(source="torrent-folder/matrix.mkv", dest_name="The Matrix (1999).mkv", torrent_hash="<hash>")
   ```

3. **Move TV episodes** — use `mover_tv_batch` for season packs:
   ```
   mover_tv_batch(
     moves=[
       {"source": "torrent-folder/bb.s03e01.mkv", "dest_name": "Breaking Bad - S03E01 - No Mas.mkv"},
       {"source": "torrent-folder/bb.s03e02.mkv", "dest_name": "Breaking Bad - S03E02 - Caballo Sin Nombre.mkv"},
       ...
     ],
     show="Breaking Bad",
     season=3,
     torrent_hash="<hash>"
   )
   ```

4. **Move music albums** — use `mover_music_batch` for albums (include cover art like `cover.jpg` if present; pass `disc` for multi-disc albums):
   ```
   mover_music_batch(
     moves=[
       {"source": "album-folder/01.flac", "dest_name": "01 - Speak to Me.flac"},
       {"source": "album-folder/02.flac", "dest_name": "02 - Breathe (In the Air).flac"},
       {"source": "album-folder/cover.jpg", "dest_name": "cover.jpg"},
     ],
     artist="Pink Floyd",
     album="The Dark Side of the Moon (1973)",
     torrent_hash="<hash>"
   )
   ```

### Step 7 — Trigger Jellyfin Library Refresh

```
jellyfin_refresh()
```

### Step 8 — Verify

```
jellyfin_search(query="Breaking Bad", type="series")
```

---

## Important Rules

1. **Only use the MCP tools** — never use `curl`, `wget`, direct API calls, `mv`, `cp`, `rsync`, `rm`, or any other method.
2. **Always check Jellyfin first** — don't download what the user already has.
3. **In manual mode, confirm before downloading** — show the user what you found and let them pick.
4. **In manual mode, confirm before moving files** — show the planned file moves and destinations.
5. **Use TVMaze for episode titles** — Jellyfin expects episode titles in filenames for TV shows.
6. **Don't download unaired episodes** — check airdates from TVMaze.
7. **Prefer season packs** over individual episodes when the user wants a full season.
8. **Keep the user informed** — in manual mode, at every step. In auto mode, provide brief status updates.
9. **Handle errors gracefully** — if a search returns nothing, tell the user and suggest alternatives.
10. **Only use tools listed above** — do not invent or guess tool names.
11. **Never use `sleep` or manual loops** — `torrent_download` and `torrent_wait` handle waiting internally. If `torrent_wait` times out, call it again.
12. **NEVER call `torrent_wait` in the main conversation thread** — it blocks for minutes to hours. ALWAYS use a subagent or background task so the user can keep chatting. (`torrent_download` is fine in the main thread — it usually returns in seconds, ~2 minutes worst case.)
13. **NEVER call `mover_movie`, `mover_tv`, `mover_tv_batch`, or `mover_music_batch` in the main conversation thread** — file copies can take minutes for large files. Always use a subagent or background task.
14. **Maximum 2 searches per request** — if two searches return no usable results, stop and ask the user.
15. **Always check Jellyfin BEFORE downloading** — search Jellyfin for the title first. If the movie or episode already exists in the library, do NOT add the torrent. Tell the user it's already there. This avoids wasting bandwidth and disk space on duplicates.
