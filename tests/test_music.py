"""Tests for music download capability: search, payload inspection, MusicBrainz,
Jellyfin music tools, and music mover tools.

No network: external APIs and pyackett are replaced by fakes.
"""

from datetime import datetime
from pathlib import Path

import pytest
from pyackett.core.models import IndexerSearchStatus, ReleaseInfo, SearchReport

from media_box import config, musicbrainz, server, torrents
from media_box.indexer_health import IndexerHealth
from media_box.mover import inspect_payload


# ---------------------------------------------------------------------------
# Payload inspection for music
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("names,category,verdict", [
    (["Album/01 - Track.flac", "Album/cover.jpg", "Album/album.log"], "music", "ok"),
    (["Album/01 - Track.mp3", "Album/02 - Track.mp3"], "", "ok"),
    (["Album/01 - Track.opus"], "music", "ok"),
    (["Album/01 - Track.flac", "Album/installer.exe"], "music", "reject"),
    (["Album/album.zip"], "music", "warn"),
    (["Album/readme.txt", "Album/cover.jpg"], "music", "reject"),
    (["Movie/Movie.2020.mkv"], "music", "reject"),
    (["Album/01 - Track.flac"], "movies", "reject"),
    (["Album/01 - Track.flac"], "tv", "reject"),
    (["Movie/Movie.2020.mkv"], "movies", "ok"),
])
def test_inspect_payload_music(names, category, verdict):
    assert inspect_payload([{"name": n} for n in names], category=category)[0] == verdict


# ---------------------------------------------------------------------------
# Torrent search with music category
# ---------------------------------------------------------------------------

class _FakePyackett:
    def __init__(self, releases):
        self.releases = releases
        self.calls = []

    async def search_detailed(self, query, indexer_ids=None, deadline=None, **kw):
        self.calls.append((query, list(indexer_ids or [])))
        rep = SearchReport()
        for iid in indexer_ids or []:
            rep.statuses[iid] = IndexerSearchStatus(
                iid, "ok", result_count=len(self.releases)
            )
        rep.results.extend(self.releases)
        return rep


async def test_music_search_uses_audio_category_and_skips_tv_parsing(tmp_path, monkeypatch):
    releases = [
        ReleaseInfo(
            title=f"Vivaldi - Four Seasons Season 1 FLAC #{i}",
            info_hash=f"{i}" * 40,
            magnet_uri=f"magnet:?xt=urn:btih:{i}" * 1,
            seeders=10 + i,
            peers=15,
            size=400_000_000,
            origin_id="tpb",
            origin_name="TPB",
            publish_date=datetime(2024, 1, 1),
        )
        for i in range(1, 5)
    ]
    fake = _FakePyackett(releases)
    imdb_called = False

    async def fail_if_called(title, timeout=4.0):
        nonlocal imdb_called
        imdb_called = True
        return "tt9999999"

    monkeypatch.setattr(torrents, "_pyackett_instance", fake)
    monkeypatch.setattr(torrents, "_indexer_ids", ["tpb", "eztv-api"])
    monkeypatch.setattr(torrents, "_health", IndexerHealth(tmp_path / "health.json"))
    monkeypatch.setattr(torrents, "resolve_imdb", fail_if_called)

    assert torrents.CATEGORY_MAP["music"] == 3000
    out = await torrents.search("Vivaldi Season 1 FLAC", category=torrents.CATEGORY_MAP["music"])

    assert not imdb_called
    assert len(out.results) == 4
    q, ids = fake.calls[0]
    assert q.categories == [3000]
    assert q.season is None and q.episode is None
    assert q.search_term == "Vivaldi Season 1 FLAC"
    assert ids == ["tpb"]
    assert {o.id: o.status for o in out.outcomes}["eztv-api"] == "skipped"


# ---------------------------------------------------------------------------
# MusicBrainz helpers & tools
# ---------------------------------------------------------------------------

def test_format_artist_credit():
    credits = [
        {"name": "Daft Punk", "joinphrase": " feat. "},
        {"name": "Pharrell Williams", "joinphrase": ""},
    ]
    assert musicbrainz.format_artist_credit(credits) == "Daft Punk feat. Pharrell Williams"
    assert musicbrainz.format_artist_credit([]) == ""


def test_pick_best_release_prefers_official_cd_earliest():
    releases = [
        {
            "id": "bootleg",
            "status": "Bootleg",
            "date": "1972-01-01",
            "media": [{"format": "CD", "tracks": [{"title": "A"}]}],
        },
        {
            "id": "vinyl",
            "status": "Official",
            "date": "1973-03-01",
            "media": [{"format": "12\" Vinyl", "tracks": [{"title": "A"}]}],
        },
        {
            "id": "cd-reissue",
            "status": "Official",
            "date": "2011-09-26",
            "media": [{"format": "CD", "tracks": [{"title": "A"}]}],
        },
        {
            "id": "cd-orig",
            "status": "Official",
            "date": "1984-01-01",
            "media": [{"format": "CD", "tracks": [{"title": "A"}]}],
        },
    ]
    best = musicbrainz.pick_best_release(releases)
    assert best is not None and best["id"] == "cd-orig"


async def test_musicbrainz_tracks_tool_multi_disc(monkeypatch):
    class _FakeMB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def get_album_releases(self, rg_id):
            return [
                {
                    "id": "rel-1",
                    "title": "The Wall",
                    "status": "Official",
                    "date": "1979-11-30",
                    "artist-credit": [{"name": "Pink Floyd", "joinphrase": ""}],
                    "media": [
                        {
                            "position": 1,
                            "format": "CD",
                            "tracks": [
                                {"number": "1", "title": "In the Flesh?", "length": 199000},
                                {"number": "2", "title": "The Thin Ice", "length": 147000},
                            ],
                        },
                        {
                            "position": 2,
                            "format": "CD",
                            "tracks": [
                                {"number": "1", "title": "Hey You", "length": 280000},
                            ],
                        },
                    ],
                }
            ]

    monkeypatch.setattr(server, "MusicBrainzClient", _FakeMB)
    text = await server.musicbrainz_tracks("rg-wall")
    assert "Pink Floyd — The Wall (1979) [2 discs]" in text
    assert "1-01" in text and "In the Flesh?" in text and "3:19" in text
    assert "2-01" in text and "Hey You" in text and "4:40" in text


# ---------------------------------------------------------------------------
# Jellyfin music tools
# ---------------------------------------------------------------------------

async def test_jellyfin_music_tools(monkeypatch):
    captured = {}

    class _FakeJF:
        def __init__(self, url, key):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def search_items(self, query, item_types=""):
            captured["item_types"] = item_types
            return [
                {
                    "Name": "The Dark Side of the Moon",
                    "AlbumArtist": "Pink Floyd",
                    "Type": "MusicAlbum",
                    "ProductionYear": 1973,
                    "Id": "alb-1",
                }
            ]

        async def get_albums(self, artist_id):
            return [{"Name": "Wish You Were Here", "ProductionYear": 1975, "Id": "alb-2"}]

        async def get_tracks(self, album_id):
            return [
                {
                    "Name": "Speak to Me",
                    "IndexNumber": 1,
                    "ParentIndexNumber": 1,
                    "RunTimeTicks": 670_000_000,
                    "Id": "tr-1",
                }
            ]

    monkeypatch.setattr(server, "JellyfinClient", _FakeJF)
    monkeypatch.setattr(server, "_jellyfin_config", lambda: ("http://jf", "key"))

    res = await server.jellyfin_search("Dark Side", type="album")
    assert captured["item_types"] == "MusicAlbum"
    assert "Pink Floyd — The Dark Side of the Moon" in res

    albums_res = await server.jellyfin_albums("art-1")
    assert "Wish You Were Here" in albums_res and "1975" in albums_res

    tracks_res = await server.jellyfin_tracks("alb-1")
    assert "01" in tracks_res and "Speak to Me" in tracks_res and "1:07" in tracks_res


# ---------------------------------------------------------------------------
# Music mover tools
# ---------------------------------------------------------------------------

@pytest.fixture
def music_dirs(tmp_path, monkeypatch):
    temp_dir = tmp_path / "downloads"
    music_dir = tmp_path / "music"
    temp_dir.mkdir()
    music_dir.mkdir()
    monkeypatch.setitem(config._file_config, "TEMP_DOWNLOAD_LOCATION", str(temp_dir))
    monkeypatch.setitem(config._file_config, "MUSIC_SAVE_LOCATION", str(music_dir))
    return temp_dir, music_dir


async def test_mover_music_single_and_multidisc(music_dirs):
    temp_dir, music_dir = music_dirs
    src = temp_dir / "album" / "01.flac"
    src.parent.mkdir()
    src.write_bytes(b"fLaC-data")

    out = await server.mover_music(
        source="album/01.flac",
        dest_name="01 - Speak to Me.flac",
        artist="Pink Floyd",
        album="The Dark Side of the Moon (1973)",
    )
    dest = music_dir / "Pink Floyd" / "The Dark Side of the Moon (1973)" / "01 - Speak to Me.flac"
    assert "Copied:" in out
    assert dest.read_bytes() == b"fLaC-data"

    # Multi-disc
    out2 = await server.mover_music(
        source="album/01.flac",
        dest_name="01 - Hey You.flac",
        artist="Pink Floyd",
        album="The Wall (1979)",
        disc=2,
    )
    dest2 = music_dir / "Pink Floyd" / "The Wall (1979)" / "Disc 2" / "01 - Hey You.flac"
    assert "Copied:" in out2
    assert dest2.read_bytes() == b"fLaC-data"


async def test_mover_music_rejects_bad_extensions_and_traversal(music_dirs):
    temp_dir, _ = music_dirs
    vid = temp_dir / "video.mkv"
    vid.write_bytes(b"mkv")

    err = await server.mover_music("video.mkv", "01.mkv", "Artist", "Album")
    assert "unrecognised music extension" in err

    err2 = await server.mover_music("video.mkv", "../escape.flac", "Artist", "Album")
    assert "path separators" in err2

    err3 = await server.mover_music("video.mkv", "01.flac", "../Artist", "Album")
    assert "path separators" in err3


async def test_mover_music_batch_with_cover_and_cleanup(music_dirs, monkeypatch):
    temp_dir, music_dir = music_dirs
    src_dir = temp_dir / "pf"
    src_dir.mkdir()
    (src_dir / "01.flac").write_bytes(b"t1")
    (src_dir / "02.flac").write_bytes(b"t2")
    (src_dir / "cover.jpg").write_bytes(b"jpg")

    cleaned = []

    async def fake_cleanup(h):
        cleaned.append(h)
        return f"Deleted torrent {h[:12]} and remaining files"

    monkeypatch.setattr(server, "_cleanup_torrent", fake_cleanup)

    out = await server.mover_music_batch(
        moves=[
            {"source": "pf/01.flac", "dest_name": "01 - Speak to Me.flac", "disc": 1},
            {"source": "pf/02.flac", "dest_name": "01 - Hey You.flac", "disc": 2},
            {"source": "pf/cover.jpg", "dest_name": "cover.jpg"},
        ],
        artist="Pink Floyd",
        album="The Wall (1979)",
        torrent_hash="deadbeef1234",
    )
    assert "3/3 files moved" in out
    assert cleaned == ["deadbeef1234"]
    assert (music_dir / "Pink Floyd" / "The Wall (1979)" / "Disc 1" / "01 - Speak to Me.flac").is_file()
    assert (music_dir / "Pink Floyd" / "The Wall (1979)" / "Disc 2" / "01 - Hey You.flac").is_file()
    assert (music_dir / "Pink Floyd" / "The Wall (1979)" / "cover.jpg").is_file()

    # Without force=True, existing destination causes error and skips cleanup
    cleaned.clear()
    out_dup = await server.mover_music_batch(
        moves=[{"source": "pf/cover.jpg", "dest_name": "cover.jpg"}],
        artist="Pink Floyd",
        album="The Wall (1979)",
        torrent_hash="deadbeef1234",
    )
    assert "already exists" in out_dup
    assert "0/1 files moved" in out_dup
    assert "Torrent cleanup skipped" in out_dup
    assert cleaned == []
