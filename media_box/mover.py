import re
from pathlib import Path

# ---------------------------------------------------------------------------
# Allowed extensions
# ---------------------------------------------------------------------------

VIDEO_EXTENSIONS = {
    ".mkv", ".mp4", ".avi", ".wmv", ".flv", ".mov", ".webm", ".ts", ".m4v",
}

SUBTITLE_EXTENSIONS = {
    ".srt", ".sub", ".ass", ".ssa", ".vtt",
}

AUDIO_EXTENSIONS = {
    ".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav",
    ".wma", ".aiff", ".aif", ".alac", ".ape", ".wv", ".dsf", ".dff", ".mpc",
}

MUSIC_COMPANION_EXTENSIONS = {
    ".lrc", ".jpg", ".jpeg", ".png", ".webp", ".cue", ".m3u", ".m3u8",
}

MEDIA_EXTENSIONS = VIDEO_EXTENSIONS | SUBTITLE_EXTENSIONS
MUSIC_EXTENSIONS = AUDIO_EXTENSIONS | MUSIC_COMPANION_EXTENSIONS


_EXEC_EXTENSIONS = {".exe", ".lnk", ".scr", ".bat", ".cmd", ".msi", ".pif", ".vbs"}
_ARCHIVE_RE = re.compile(r"\.(rar|zip|7z|tar|gz|r\d\d|\d{3})$", re.I)
_VIDEO_EXTENSIONS = VIDEO_EXTENSIONS


def inspect_payload(files: list[dict], category: str = "") -> tuple[str, str]:
    """Judge a torrent by its file list: ("ok"|"warn"|"reject", detail)."""
    names = [f.get("name", "") for f in files]
    exts = {Path(n).suffix.lower() for n in names}
    bad = sorted(exts & _EXEC_EXTENSIONS)
    if bad:
        return "reject", f"contains executable files ({', '.join(bad)})"

    cat = (category or "").strip().lower()
    if cat == "music":
        expected = AUDIO_EXTENSIONS
        kind = "audio"
    elif cat in ("movies", "tv"):
        expected = VIDEO_EXTENSIONS
        kind = "video"
    else:
        expected = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS
        kind = "video or audio"

    if exts & expected:
        return "ok", ""
    if any(_ARCHIVE_RE.search(n) for n in names):
        return "warn", (f"payload is an archive (no {kind} files) — it needs extracting "
                        "before the mover can import it")
    shown = ", ".join(sorted(e or "(none)" for e in exts)[:6])
    return "reject", f"no {kind} files in the torrent (found: {shown})"
