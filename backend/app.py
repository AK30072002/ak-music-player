"""
AK Music Player — a self-hosted, ad-free music player for links.

Paste a YouTube / Instagram / SoundCloud / Vimeo / TikTok / Bandcamp / ... link
(anything yt-dlp understands), play it, build playlists, and download tracks.

Run:  uvicorn app:app --host 0.0.0.0 --port 8000   (from the backend folder)
"""
from __future__ import annotations

import io
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Optional


class _LazyYtDlp:
    """yt-dlp is loaded the first time it's needed (or by the warm-up after start), not at app start:
    loading its ~100 modules takes seconds on a budget phone, and the player can show before that."""
    _mod = None
    _lock = threading.Lock()

    def __getattr__(self, name):
        if _LazyYtDlp._mod is None:
            with _LazyYtDlp._lock:
                if _LazyYtDlp._mod is None:
                    import yt_dlp as m
                    _LazyYtDlp._mod = m
        return getattr(_LazyYtDlp._mod, name)


yt_dlp = _LazyYtDlp()


def ytdlp_version() -> str:
    """yt-dlp's version without loading yt-dlp."""
    if _LazyYtDlp._mod is not None:
        return _LazyYtDlp._mod.version.__version__
    try:
        import importlib.util
        spec = importlib.util.find_spec("yt_dlp")           # finds the package without importing it
        path = os.path.join(list(spec.submodule_search_locations)[0], "version.py")
        try:
            src = spec.loader.get_data(path).decode()
        except Exception:
            src = open(path, encoding="utf-8").read()
        m = re.search(r"^__version__\s*=\s*['\"]([^'\"]+)", src, re.M)
        return m.group(1) if m else "unknown"
    except Exception:
        return "unknown"


def warm_up():
    """Load yt-dlp in the background right after start, so the first link opens quickly."""
    try:
        yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}).close()
    except Exception:
        pass

import musiclinks
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ---------------------------------------------------------------- paths & config
BASE = Path(__file__).resolve().parent.parent
FRONTEND = Path(os.environ.get("AK_FRONTEND", BASE / "frontend")).resolve()
DATA = Path(os.environ.get("AK_DATA", BASE / "data")).resolve()
AUDIO_DIR = DATA / "audio"
COVER_DIR = DATA / "covers"
EXPORT_DIR = DATA / "exports"
WAVE_DIR = DATA / "waves"
DB_PATH = DATA / "ak-music.db"
for d in (DATA, AUDIO_DIR, COVER_DIR, EXPORT_DIR, WAVE_DIR):
    d.mkdir(parents=True, exist_ok=True)

COOKIES_FILE = os.environ.get("AK_COOKIES")              # path to a cookies.txt (Netscape format)
COOKIES_BROWSER = os.environ.get("AK_COOKIES_BROWSER")   # e.g. "chrome", "firefox"
MP3_BITRATE = os.environ.get("AK_MP3_BITRATE", "320k")
ON_ANDROID = os.environ.get("AK_PLATFORM") == "android"   # running inside the Android app
HAS_FFMPEG = shutil.which("ffmpeg") is not None
HAS_FFPROBE = shutil.which("ffprobe") is not None
APP_VERSION = "3.2.0"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"

AUDIO_TYPES = {
    ".m4a": "audio/mp4", ".mp4": "audio/mp4", ".aac": "audio/aac", ".mp3": "audio/mpeg",
    ".webm": "audio/webm", ".opus": "audio/ogg", ".ogg": "audio/ogg", ".flac": "audio/flac",
    ".wav": "audio/wav",
}


# ---------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    id TEXT PRIMARY KEY,
    source_url TEXT NOT NULL,
    platform TEXT,
    title TEXT,
    artist TEXT,
    album TEXT,
    duration REAL,
    thumbnail TEXT,
    status TEXT DEFAULT 'new',        -- new | ready | error
    error TEXT,
    file TEXT,
    liked INTEGER DEFAULT 0,
    liked_at REAL,
    play_count INTEGER DEFAULT 0,
    added_at REAL,
    last_played REAL
);
CREATE TABLE IF NOT EXISTS playlists (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT DEFAULT '',
    source_url TEXT,
    pinned INTEGER DEFAULT 0,
    created_at REAL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS playlist_tracks (
    playlist_id TEXT NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    added_at REAL,
    PRIMARY KEY (playlist_id, track_id)
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    played_at REAL
);
CREATE INDEX IF NOT EXISTS idx_history_time ON history(played_at DESC);
CREATE INDEX IF NOT EXISTS idx_pt_pos ON playlist_tracks(playlist_id, position);
CREATE TABLE IF NOT EXISTS saved (            -- songs saved to the phone's Music folder, by their link
    source_url TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    title TEXT,
    artist TEXT,
    saved_at REAL,
    old_id TEXT                               -- the library song it was (it can still play by that id)
);
"""


@contextmanager
def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    try:
        yield con
        con.commit()
    finally:
        con.close()


with db() as _c:
    _c.execute("PRAGMA journal_mode = WAL")
    _c.executescript(SCHEMA)
    if "old_id" not in [r[1] for r in _c.execute("PRAGMA table_info(saved)")]:     # 3.1.0 databases
        _c.execute("ALTER TABLE saved ADD COLUMN old_id TEXT")
    _c.execute("CREATE INDEX IF NOT EXISTS idx_saved_old ON saved(old_id)")


def dump(model) -> dict:
    return model.model_dump() if hasattr(model, "model_dump") else model.dict()


def row(r):
    return dict(r) if r else None


def track_out(r) -> dict:
    t = dict(r)
    t["liked"] = bool(t.get("liked"))
    t["cover"] = f"/api/tracks/{t['id']}/cover" if (t.get("thumbnail") or _cover_path(t["id"])) else None
    f = t.pop("file", None)
    t["ext"] = Path(f).suffix if f else None
    return t


# ---------------------------------------------------------------- yt-dlp helpers
JS_RUNTIMES = {name: {"path": p} for name, exe in
               (("deno", "deno"), ("node", "node"), ("bun", "bun"), ("quickjs", "qjs"))
               if (p := shutil.which(exe))}


def ydl_base_opts() -> dict:
    o = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "http_headers": {"User-Agent": UA},
        "socket_timeout": 30,
        "retries": 3,
    }
    if JS_RUNTIMES:
        o["js_runtimes"] = dict(JS_RUNTIMES)
    if ON_ANDROID:
        # if a self-updated yt-dlp needs a newer YouTube solver than the one bundled, fetch it from yt-dlp's GitHub
        o["remote_components"] = ["ejs:github"]
    if COOKIES_FILE and Path(COOKIES_FILE).exists() and Path(COOKIES_FILE).stat().st_size > 40:
        o["cookiefile"] = COOKIES_FILE
    if COOKIES_BROWSER:
        o["cookiesfrombrowser"] = (COOKIES_BROWSER,)
    return o


def safe_id(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", s)[:120]


PLATFORM_NAMES = {
    "youtube": "YouTube", "youtubetab": "YouTube", "instagram": "Instagram", "soundcloud": "SoundCloud",
    "tiktok": "TikTok", "vimeo": "Vimeo", "bandcamp": "Bandcamp", "facebook": "Facebook",
    "twitter": "X", "reddit": "Reddit", "dailymotion": "Dailymotion", "mixcloud": "Mixcloud",
    "audiomack": "Audiomack", "generic": "Web", "upload": "Upload",
}


def platform_of(extractor: str) -> str:
    key = (extractor or "generic").lower()
    for k, v in PLATFORM_NAMES.items():
        if key.startswith(k):
            return v
    return extractor.split(":")[0].capitalize() if extractor else "Web"


def best_thumb(info: dict) -> Optional[str]:
    if info.get("thumbnail"):
        return info["thumbnail"]
    thumbs = info.get("thumbnails") or []
    thumbs = [t for t in thumbs if t.get("url")]
    if not thumbs:
        return None
    thumbs.sort(key=lambda t: (t.get("preference") or 0, (t.get("width") or 0) * (t.get("height") or 0)))
    return thumbs[-1]["url"]


def split_title(info: dict) -> tuple[str, str]:
    """Best guess at (title, artist)."""
    title = info.get("track") or info.get("title") or "Untitled"
    artist = info.get("artist") or info.get("creator") or ""
    if isinstance(artist, list):
        artist = ", ".join(artist)
    if not artist and not info.get("track") and " - " in title:
        a, t = title.split(" - ", 1)
        if 0 < len(a) < 60:
            artist, title = a.strip(), t.strip()
    if not artist:
        artist = info.get("uploader") or info.get("channel") or ""
    artist = re.sub(r"\s*-\s*Topic$", "", artist or "").strip()
    # strip common noise from titles
    title = re.sub(r"\s*[\(\[](official\s*(music\s*)?(video|audio|lyric video|visualizer)|lyrics?|hd|4k|audio)[\)\]]",
                   "", title, flags=re.I).strip() or title
    return title, artist


_LINK_RE = re.compile(r"https?://[^\s<>\"'“”‘’]+", re.I)
_BARE_LINK_RE = re.compile(r"(?:^|[\s(])((?:www\.|m\.|music\.|open\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\."
                           r"(?:com|in|be|link|to|app|co|net|org|me|fm|io|watch)/[^\s<>\"'“”‘’]*)", re.I)


def extract_link(text: str) -> Optional[str]:
    """The link inside shared text like "Check out this song! https://…" (also without https://)."""
    t = re.sub(r"[\u200b-\u200d\ufeff]", " ", text or "").strip()
    m = _LINK_RE.search(t)
    url = m.group(0) if m else None
    if not url:
        m = _BARE_LINK_RE.search(t)
        url = "https://" + m.group(1) if m else None
    return re.sub(r"[)\].,;:!?…»。、]+$", "", url) if url else None


# links that only redirect to the real page (yt-dlp can't read them directly)
_REDIRECT_LINKS = re.compile(r"^https?://(?:www\.)?(?:instagram\.com/share/|fb\.watch/|facebook\.com/share/|"
                             r"pin\.it/|amzn\.(?:in|to|eu|asia)/|a\.co/)", re.I)


def expand_share_link(url: str) -> str:
    if not _REDIRECT_LINKS.match(url):
        return url
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            final = r.geturl()
        if final and final.startswith("http") and "/accounts/login" not in final:
            return final
    except Exception:
        pass
    return url


def single_from_mix(url: str) -> str:
    """A YouTube link to a song inside a "Mix" or radio (list=RD…) means that song, not an endless mix."""
    try:
        u = urllib.parse.urlsplit(url)
        if not re.search(r"(^|\.)(youtube\.com|youtu\.be)$", u.hostname or ""):
            return url
        q = urllib.parse.parse_qs(u.query)
        lst = (q.get("list") or [""])[0]
        has_video = "v" in q or u.hostname.endswith("youtu.be")
        if has_video and (lst.startswith(("RD", "UL")) or "start_radio" in q):
            keep = [(k, v) for k, vs in q.items() for v in vs if k not in ("list", "start_radio", "index", "pp")]
            return urllib.parse.urlunsplit((u.scheme, u.netloc, u.path, urllib.parse.urlencode(keep), ""))
    except Exception:
        pass
    return url


def upsert_track(con, info: dict, source_url: str) -> dict:
    extractor = info.get("extractor_key") or info.get("ie_key") or info.get("extractor") or "generic"
    vid = info.get("id") or uuid.uuid5(uuid.NAMESPACE_URL, source_url).hex
    tid = safe_id(f"{extractor}-{vid}".lower())
    existing = con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
    if existing:
        return track_out(existing)
    title, artist = split_title(info)
    con.execute(
        """INSERT INTO tracks (id, source_url, platform, title, artist, album, duration, thumbnail, status, added_at)
           VALUES (?,?,?,?,?,?,?,?, 'new', ?)""",
        (tid, source_url, platform_of(extractor), title, artist, info.get("album") or "",
         info.get("duration"), best_thumb(info), time.time()),
    )
    return track_out(con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone())


def entry_url(entry: dict) -> Optional[str]:
    url = entry.get("webpage_url") or entry.get("url")
    if not url:
        return None
    if not url.startswith("http"):
        ie = (entry.get("ie_key") or "").lower()
        if ie.startswith("youtube"):
            return f"https://www.youtube.com/watch?v={url}"
        return None
    return url


# ---------------------------------------------------------------- audio fetching
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def lock_for(tid: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(tid, threading.Lock())


def find_audio(tid: str) -> Optional[Path]:
    for p in AUDIO_DIR.glob(f"{tid}.*"):
        if p.suffix.lower() in AUDIO_TYPES and not p.name.endswith(".part"):
            return p
    return None


def _cover_path(tid: str) -> Optional[Path]:
    for p in COVER_DIR.glob(f"{tid}.*"):
        if ".small." not in p.name:
            return p
    return None


def cache_cover(tid: str, url: Optional[str]):
    if not url or _cover_path(tid):
        return
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            ctype = r.headers.get("Content-Type", "image/jpeg").split(";")[0]
            data = r.read(5_000_000)
        ext = mimetypes.guess_extension(ctype) or ".jpg"
        if ext == ".jpe":
            ext = ".jpg"
        tmp = COVER_DIR / f".{tid}{ext}"
        tmp.write_bytes(data)
        tmp = shrink_cover(tmp)
        os.replace(tmp, COVER_DIR / f"{tid}{tmp.suffix}")
    except Exception:
        pass


def ensure_audio(tid: str) -> Path:
    """Download the audio for a track into the cache (once) and return its path."""
    with db() as con:
        t = con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
    if not t:
        raise HTTPException(404, "Track not found")
    if t["file"] and os.path.isabs(t["file"]):          # a song that lives on the phone itself
        p = Path(t["file"])
        if p.exists():
            return p
        raise HTTPException(404, "This song is no longer on the phone")
    existing = find_audio(tid)
    if existing:
        return existing
    with lock_for(tid):
        existing = find_audio(tid)
        if existing:
            return existing
        source = _real_source(tid, t["source_url"])
        try:
            path, info = _download_audio(tid, source)
        except HTTPException as e:
            with db() as con:
                con.execute("UPDATE tracks SET status='error', error=? WHERE id=?", (e.detail, tid))
            log_problem("download", e.detail, t["title"])
            raise
        dur = (info or {}).get("duration") or t["duration"] or probe_duration(path)
        with db() as con:
            con.execute("UPDATE tracks SET status='ready', error=NULL, file=?, duration=? WHERE id=?",
                        (path.name, dur, tid))
        cache_cover(tid, t["thumbnail"] or best_thumb(info or {}))
        threading.Thread(target=trim_cache, args=(tid,), daemon=True).start()
        return path


# ---------------------------------------------------------------- streaming long songs
# A 2-hour mix is 100+ MB: downloading all of it before the first note takes minutes on a phone (and YouTube
# slows down big downloads). Long songs are streamed instead: the player gets the audio straight from the
# site, a piece at a time, through this server (so seeking works), and nothing big is stored on the phone.
LONG_SONG = float(os.environ.get("AK_LONG_SONG", 10 * 60))     # seconds; longer songs are streamed
STREAM_CHUNK = 4 * 1024 * 1024                                  # bytes per request to the site (big ones get throttled)
STREAM_MAX_AGE = 4 * 3600                                       # the sites' links expire after a few hours
STREAM_FORMAT = ("bestaudio[ext=m4a][protocol^=http][protocol!*=dash]/"
                 "bestaudio[acodec^=mp4a][protocol^=http][protocol!*=dash]/"
                 "bestaudio[protocol^=http][protocol!*=dash]/18/best[protocol^=http][protocol!*=dash]")
STREAM_TYPES = {"m4a": "audio/mp4", "mp4": "video/mp4", "webm": "audio/webm", "mp3": "audio/mpeg",
                "ogg": "audio/ogg", "opus": "audio/ogg", "aac": "audio/aac", "flac": "audio/flac"}
_streams: dict[str, dict] = {}


def _local_audio(t) -> Optional[Path]:
    """The song's file if it's already on the phone / in the cache."""
    if t["file"] and os.path.isabs(t["file"]):
        p = Path(t["file"])
        return p if p.exists() else None
    return find_audio(t["id"])


def _real_source(tid: str, source: str) -> str:
    if source.startswith(MUSIC_SEARCH):          # a song shared from Spotify, Apple Music, …
        q = urllib.parse.parse_qs(source[len(MUSIC_SEARCH):])
        want = (q.get("d") or [""])[0]
        try:
            return find_youtube((q.get("q") or [""])[0], float(want) if want else None)
        except HTTPException as e:
            with db() as con:
                con.execute("UPDATE tracks SET status='error', error=? WHERE id=?", (e.detail, tid))
            raise
    return source


def should_stream(t) -> bool:
    src = t["source_url"] or ""
    return (bool(t["duration"]) and float(t["duration"]) > LONG_SONG and src.startswith(("http", MUSIC_SEARCH))
            and _local_audio(t) is None)


def _upstream(st: dict, start: int, end: int, timeout: float = 30):
    headers = dict(st["headers"])
    headers["Range"] = f"bytes={start}-{end}"
    headers.setdefault("User-Agent", UA)
    return urllib.request.urlopen(urllib.request.Request(st["url"], headers=headers), timeout=timeout)


def resolve_stream(tid: str, fresh: bool = False) -> Optional[dict]:
    """The direct audio link for a long song (cached for a few hours), or None if it can't be streamed."""
    st = _streams.get(tid)
    if st and not fresh and time.time() - st["at"] < STREAM_MAX_AGE:
        return st
    with db() as con:
        t = con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
    if not t:
        raise HTTPException(404, "Track not found")
    with lock_for("stream-" + tid):
        st = _streams.get(tid)
        if st and not fresh and time.time() - st["at"] < STREAM_MAX_AGE:
            return st
        source = _real_source(tid, t["source_url"])
        opts = ydl_base_opts()
        opts.update({"format": STREAM_FORMAT, "skip_download": True})
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(source, download=False) or {}
        except Exception as e:
            msg = clean_err(e)
            log_problem("stream", msg, t["title"])
            raise HTTPException(502, msg)
        url, proto = info.get("url"), str(info.get("protocol") or "")
        if not url or info.get("requested_formats") or info.get("is_live") or proto not in ("http", "https"):
            return None
        st = {"url": url, "headers": dict(info.get("http_headers") or {}), "at": time.time(),
              "mime": STREAM_TYPES.get(str(info.get("ext") or "").lower(), "audio/mp4"),
              "size": int(info.get("filesize") or 0)}
        # ask for 2 bytes: tells the real size and whether the site lets us jump around in the file
        try:
            with _upstream(st, 0, 1, timeout=20) as r:
                m = re.match(r"bytes \d+-\d+/(\d+)", r.headers.get("Content-Range") or "")
                if r.status != 206 or not m:
                    return None
                st["size"] = int(m.group(1))
                ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip()
                if ctype.startswith(("audio/", "video/")):
                    st["mime"] = ctype.replace("video/", "audio/") if ctype == "video/webm" else ctype
        except Exception as e:
            log_problem("stream", f"the site didn't answer ({e})", t["title"])
            return None
        _streams[tid] = st
        dur = info.get("duration")
        with db() as con:
            con.execute("UPDATE tracks SET status='ready', error=NULL, duration=COALESCE(?, duration) WHERE id=?",
                        (dur, tid))
        threading.Thread(target=cache_cover, args=(tid, t["thumbnail"] or best_thumb(info)), daemon=True).start()
        return st


def stream_response(request: Request, tid: str, st: dict):
    size = st["size"]
    start, end = 0, size - 1
    rng = request.headers.get("range")
    if rng:
        m = re.match(r"bytes=(\d*)-(\d*)", rng)
        if not m:
            raise HTTPException(416, "Bad range")
        a, b = m.groups()
        if a == "":
            start = max(0, size - int(b or 0))
        else:
            start = int(a)
            end = min(int(b), size - 1) if b else size - 1
        if start > end or start >= size:
            return JSONResponse({"detail": "Range not satisfiable"}, status_code=416,
                                headers={"Content-Range": f"bytes */{size}"})
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-store", "Content-Length": str(end - start + 1)}
    if rng:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    def body():
        pos, fails, s = start, 0, st
        while pos <= end:
            stop = min(end, pos + STREAM_CHUNK - 1)
            try:
                with _upstream(s, pos, stop) as r:
                    if r.status != 206:
                        raise OSError(f"the site answered {r.status}")
                    while pos <= stop:
                        data = r.read(min(64 * 1024, stop - pos + 1))
                        if not data:
                            break
                        pos += len(data)
                        fails = 0
                        yield data
            except GeneratorExit:
                raise
            except Exception as e:
                fails += 1
                if fails > 4:
                    log_problem("stream", f"stopped at {pos * 100 // max(size, 1)}% ({e})")
                    return
                time.sleep(min(2 * fails, 6))
                if fails >= 2 or "403" in str(e) or "410" in str(e):
                    try:                                  # the link expired: get a new one (same file only)
                        n = resolve_stream(tid, fresh=True)
                        if n and n["size"] == size:
                            s = n
                    except Exception:
                        pass
    return StreamingResponse(body(), status_code=206 if rng else 200, media_type=st["mime"], headers=headers)


def ffmpeg_info(path: Path) -> dict:
    """Duration and tags using only ffmpeg (Android ships ffmpeg without ffprobe)."""
    out = {"duration": None, "title": "", "artist": ""}
    if not HAS_FFMPEG:
        return out
    r = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(path)], capture_output=True, text=True, errors="replace")
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr)
    if m:
        out["duration"] = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])
    for key in ("title", "artist"):
        t = re.search(rf"^\s+{key}\s*:\s*(.+)$", r.stderr, re.M | re.I)
        if t:
            out[key] = t[1].strip()
    return out


def probe_duration(path: Path) -> Optional[float]:
    if not HAS_FFPROBE:
        return ffmpeg_info(path)["duration"]
    r = subprocess.run(["ffprobe", "-v", "quiet", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return None


MUSIC_SEARCH = "music-search:"
_SKIP_WORDS = ("live", "cover", "karaoke", "remix", "8d", "slowed", "reverb", "nightcore", "instrumental",
               "sped up", "lofi", "lo-fi", "reaction", "tutorial", "lesson", "mashup", "bass boosted")


def find_youtube(query: str, duration: Optional[float] = None) -> str:
    """Best YouTube match for a song from a music app: early result, right length, not a cover/live/remix."""
    opts = ydl_base_opts()
    opts.update({"extract_flat": "in_playlist", "skip_download": True, "noplaylist": False})
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch8:{query}", download=False)
    except Exception as e:
        raise HTTPException(502, clean_err(e))
    entries = [e for e in (info or {}).get("entries") or [] if e and e.get("id")]
    if not entries:
        raise HTTPException(404, "Couldn't find this song on YouTube")
    q = query.lower()

    def score(item):
        i, e = item
        title = (e.get("title") or "").lower()
        s = i * 3.0
        s += sum(25 for w in _SKIP_WORDS if w in title and w not in q)
        if duration and e.get("duration"):
            s += min(abs(float(e["duration"]) - duration), 180) / 3
        if "official audio" in title or (e.get("channel") or e.get("uploader") or "").endswith(" - Topic"):
            s -= 4
        return s

    best = min(enumerate(entries), key=score)[1]
    return best.get("url") if str(best.get("url", "")).startswith("http") else f"https://www.youtube.com/watch?v={best['id']}"


PROBLEMS: "list[dict]" = []


def log_problem(where: str, message: str, song: str = ""):
    """Recent problems, shown in Settings so they can be screenshotted and reported."""
    PROBLEMS.append({"time": time.time(), "where": where, "message": str(message)[:500], "song": song or ""})
    del PROBLEMS[:-40]


def clean_err(e: Exception) -> str:
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
    msg = msg.replace("ERROR: ", "").strip()
    low = msg.lower()
    youtube = "[youtube" in low
    if youtube and ("not a bot" in low or "confirm you" in low and "bot" in low):
        return ("YouTube asked to confirm you're not a robot. Wait a few minutes and try again, or switch between "
                "Wi-Fi and mobile data. (The app updates its YouTube support every day.)")
    if youtube and ("age" in low and ("confirm" in low or "restricted" in low or "inappropriate" in low)):
        return "This YouTube video is age-restricted, so it can't be played without a YouTube account."
    if "unsupported url" in low:
        return "That link isn't supported. Paste a link to a song, video, reel or playlist page."
    if "private" in low and ("video" in low or "account" in low):
        return "That post or video is private, so it can't be played."
    # sites that need a login (Instagram says "not available, rate-limit reached or login required")
    if "login" in low or "log in" in low or "cookies" in low or "rate-limit" in low or "sign in" in low:
        return ("This post needs you to be signed in to the site. "
                + ("Sign in under Settings → Accounts, then try again." if ON_ANDROID
                   else "Set AK_COOKIES to a cookies.txt file (see README)."))
    if "http error 403" in low or "forbidden" in low:
        return ("The site refused the download. Try again in a minute; if it keeps happening, the app will pick up "
                "a fix with its daily update.")
    if "http error 404" in low or "not found" in low:
        return "Nothing was found at that link. It may have been removed. Check the link and try again."
    if any(k in low for k in ("failed to establish", "unable to download webpage", "getaddrinfo",
                              "name or service not known", "timed out", "network is unreachable", "connection reset")):
        return "Couldn't reach that site. Check the link and your internet connection, then try again."
    if "not available" in low or "unavailable" in low:
        return "That video isn't available (it may be removed, private or blocked in your country)."
    return msg[:400]


FORMAT_BEST = "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best"
FORMAT_SAFE = "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/18/bestaudio/best"   # 18 = MP4 with AAC, plays everywhere


def _download_audio(tid: str, source: str, fmt: str = FORMAT_BEST) -> tuple[Path, dict]:
    """Download into a private folder, check the result, then move it into place in one step.
    The player never sees a half-downloaded or half-converted file."""
    work = AUDIO_DIR / f".dl-{tid}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        opts = ydl_base_opts()
        opts.update({"format": fmt, "outtmpl": str(work / "audio.%(ext)s")})
        if HAS_FFMPEG:
            # keeps the original audio stream (no re-encode) and drops any video
            opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "best"}]
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(source, download=True) or {}
        except Exception as e:
            raise HTTPException(502, clean_err(e))
        files = [p for p in work.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_TYPES and not p.name.endswith(".part")]
        if not files:
            raise HTTPException(502, "No playable audio found in that link")
        got = max(files, key=lambda p: p.stat().st_size)
        problem = check_audio_file(got, info.get("duration"))
        if problem:
            raise HTTPException(502, problem)
        for old in AUDIO_DIR.glob(f"{tid}.*"):
            old.unlink(missing_ok=True)
        final = AUDIO_DIR / f"{tid}{got.suffix.lower()}"
        os.replace(got, final)
        return final, info
    finally:
        shutil.rmtree(work, ignore_errors=True)


def check_audio_file(path: Path, expected: Optional[float] = None) -> Optional[str]:
    """None if the file looks like complete, playable audio; otherwise what's wrong."""
    size = path.stat().st_size if path.exists() else 0
    if size < 16 * 1024:
        return "The downloaded audio was empty or cut off. Please try again."
    if HAS_FFMPEG:
        d = probe_duration(path)
        if not d or d < 0.5:
            return "The downloaded audio couldn't be read. Please try again."
        if expected and expected > 30 and d < expected * 0.8:
            return f"The download stopped early ({int(d)} of {int(expected)} seconds). Please try again."
    return None


def transcode_compatible(src: Path, dst: Path):
    """Re-encode to plain AAC in an MP4 file with the index at the front: the format every phone plays."""
    _run_ffmpeg(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-map", "0:a:0", "-vn", "-c:a", "aac", "-b:a", "192k",
                 "-ac", "2", "-movflags", "+faststart", str(dst)])


def range_response(request: Request, path: Path, media_type: str, filename: Optional[str] = None,
                   cache: bool = True):
    size = path.stat().st_size
    # songs are played from this phone's own server: storing a second copy in the browser cache only fills storage
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, max-age=86400" if cache else "no-store"}
    if filename:
        headers["Content-Disposition"] = content_disposition(filename)
    rng = request.headers.get("range")
    if not rng:
        headers["Content-Length"] = str(size)
        return StreamingResponse(_iter_file(path, 0, size - 1), media_type=media_type, headers=headers)
    m = re.match(r"bytes=(\d*)-(\d*)", rng)
    if not m:
        raise HTTPException(416, "Bad range")
    start_s, end_s = m.groups()
    if start_s == "":
        length = int(end_s)
        start, end = max(0, size - length), size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else size - 1
    end = min(end, size - 1)
    if start > end or start >= size:
        return JSONResponse({"detail": "Range not satisfiable"}, status_code=416,
                            headers={"Content-Range": f"bytes */{size}"})
    headers.update({"Content-Range": f"bytes {start}-{end}/{size}", "Content-Length": str(end - start + 1)})
    return StreamingResponse(_iter_file(path, start, end), status_code=206, media_type=media_type, headers=headers)


def _iter_file(path: Path, start: int, end: int, chunk: int = 256 * 1024):
    with open(path, "rb") as f:
        f.seek(start)
        remaining = end - start + 1
        while remaining > 0:
            data = f.read(min(chunk, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data


def content_disposition(filename: str) -> str:
    ascii_name = re.sub(r'[^\x20-\x7e]', "_", filename).replace('"', "'")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{urllib.parse.quote(filename)}"


def nice_filename(t, ext: str) -> str:
    base = f"{t['artist']} - {t['title']}" if t["artist"] else t["title"]
    base = re.sub(r'[\\/:*?"<>|]+', " ", base).strip()[:150] or t["id"]
    return f"{base}{ext}"


def build_export(t, fmt: str) -> tuple[Path, str]:
    """Return (path, media_type) for a downloadable file in the requested format."""
    src = ensure_audio(t["id"])
    if fmt == "original" or not HAS_FFMPEG:
        return src, AUDIO_TYPES.get(src.suffix.lower(), "application/octet-stream")
    ext = {"mp3": ".mp3", "m4a": ".m4a", "flac": ".flac", "wav": ".wav", "opus": ".opus"}.get(fmt)
    if not ext:
        raise HTTPException(400, "Unknown format")
    out = EXPORT_DIR / f"{t['id']}{ext}"
    if out.exists() and out.stat().st_mtime >= src.stat().st_mtime:
        return out, AUDIO_TYPES[ext]
    cover = _cover_path(t["id"])
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src)]
    embed_cover = cover is not None and fmt in ("mp3", "m4a", "flac") and cover.suffix.lower() in (".jpg", ".jpeg", ".png")
    if embed_cover:
        cmd += ["-i", str(cover), "-map", "0:a", "-map", "1:v", "-disposition:v", "attached_pic"]
        cmd += ["-c:v", "mjpeg" if fmt != "flac" else "png"]
    else:
        cmd += ["-map", "0:a", "-vn"]
    if fmt == "mp3":
        cmd += ["-c:a", "libmp3lame", "-b:a", MP3_BITRATE, "-id3v2_version", "3"]
    elif fmt == "m4a":
        cmd += ["-c:a", "aac", "-b:a", "256k"]
    elif fmt == "flac":
        cmd += ["-c:a", "flac"]
    elif fmt == "wav":
        cmd += ["-c:a", "pcm_s16le"]
    elif fmt == "opus":
        cmd += ["-c:a", "libopus", "-b:a", "160k"]
    cmd += ["-metadata", f"title={t['title'] or ''}", "-metadata", f"artist={t['artist'] or ''}",
            "-metadata", f"album={t['album'] or ''}", "-metadata", "comment=Saved with AK Music Player", str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 and embed_cover:
        # retry without cover art (some thumbnails are webp/odd formats)
        cmd2 = [c for c in cmd]
        i = cmd2.index(str(cover))
        cmd2 = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-map", "0:a", "-vn"] + \
               cmd[cmd.index("-c:a", i):]
        r = subprocess.run(cmd2, capture_output=True, text=True)
    if r.returncode != 0:
        raise HTTPException(500, f"Conversion failed: {r.stderr[-300:]}")
    return out, AUDIO_TYPES[ext]


# ---------------------------------------------------------------- storage (keeps a budget phone from filling up)
SETTINGS_FILE = DATA / "settings.json"
DEFAULT_CACHE_MB = int(os.environ.get("AK_CACHE_MB", 2048))


def server_settings() -> dict:
    try:
        return {"cache_limit_mb": DEFAULT_CACHE_MB, **json.loads(SETTINGS_FILE.read_text())}
    except (OSError, ValueError):
        return {"cache_limit_mb": DEFAULT_CACHE_MB}


def _redownloadable(source: str) -> bool:
    return (source or "").startswith(("http://", "https://", MUSIC_SEARCH))


def _cached_files() -> list[tuple[str, Path, int, float]]:
    out = []
    for p in AUDIO_DIR.iterdir():
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in AUDIO_TYPES:
            st = p.stat()
            out.append((p.stem, p, st.st_size, st.st_mtime))
    return out


def storage_usage() -> dict:
    with db() as con:
        sources = {r["id"]: r["source_url"] for r in con.execute("SELECT id, source_url FROM tracks")}
    cache = own = n = 0
    for tid, _, size, _ in _cached_files():
        if _redownloadable(sources.get(tid, "")):
            cache += size
            n += 1
        else:
            own += size
    exports = sum(f.stat().st_size for f in EXPORT_DIR.iterdir() if f.is_file())
    waves = sum(f.stat().st_size for f in WAVE_DIR.iterdir() if f.is_file())
    covers = sum(f.stat().st_size for f in COVER_DIR.iterdir() if f.is_file())
    return {"cache_bytes": cache, "cache_songs": n, "own_bytes": own, "temp_bytes": exports + waves,
            "cover_bytes": covers, "limit_mb": server_settings()["cache_limit_mb"],
            "audio": cache + own, "covers": covers, "exports": exports}


IN_USE: dict[str, float] = {}       # songs the player opened recently: never removed while they may be playing


def _evict(tid: str, path: Path) -> bool:
    if time.time() - IN_USE.get(tid, 0) < 15 * 60:
        return False
    lk = lock_for(tid)
    if not lk.acquire(blocking=False):            # being downloaded or repaired right now
        return False
    try:
        path.unlink(missing_ok=True)
        for f in EXPORT_DIR.glob(f"{tid}.*"):
            f.unlink(missing_ok=True)
        with db() as con:
            con.execute("UPDATE tracks SET status='new', file=NULL WHERE id=? AND file=?", (tid, path.name))
        return True
    finally:
        lk.release()


def trim_cache(keep: Optional[str] = None, limit_mb: Optional[int] = None) -> int:
    """Songs from links are kept for offline replay up to the storage limit; past it, the songs played
    longest ago are removed (they download again when played). Liked songs go last. Returns bytes freed."""
    limit_mb = server_settings()["cache_limit_mb"] if limit_mb is None else limit_mb
    clean_temp()
    if limit_mb <= 0:
        return 0
    with db() as con:
        rows = {r["id"]: r for r in con.execute("SELECT id, source_url, liked, last_played, added_at FROM tracks")}
    files = [f for f in _cached_files() if f[0] in rows and _redownloadable(rows[f[0]]["source_url"])]
    total = sum(f[2] for f in files)
    limit, freed = limit_mb * 1024 * 1024, 0
    now = time.time()
    files.sort(key=lambda f: (bool(rows[f[0]]["liked"]), rows[f[0]]["last_played"] or rows[f[0]]["added_at"] or 0))
    for tid, path, size, mtime in files:
        if total <= limit:
            break
        if tid == keep or now - mtime < 120:
            continue
        if _evict(tid, path):
            total -= size
            freed += size
    return freed


def clean_temp(max_age: float = 86400):
    """Leftovers: converted downloads older than a day, half-finished downloads from a closed app, and the
    app's copies of songs that were saved to the phone (kept only while they were playing)."""
    now = time.time()
    try:
        with db() as con:
            ids = {r[0] for r in con.execute("SELECT id FROM tracks")}
        for folder in (AUDIO_DIR, COVER_DIR):
            for f in folder.iterdir():
                tid = f.name.rsplit(".", 1)[0]
                if f.is_file() and not f.name.startswith(".") and not ({tid, f.name.split(".")[0]} & ids) \
                        and now - IN_USE.get(tid, 0) > 30 * 60:
                    f.unlink(missing_ok=True)
                    _streams.pop(tid, None)
    except Exception:
        pass
    for f in EXPORT_DIR.iterdir():
        try:
            if f.is_file() and now - f.stat().st_mtime > max_age:
                f.unlink()
        except OSError:
            pass
    for f in AUDIO_DIR.iterdir():
        try:
            if f.name.startswith((".dl-", ".fix-")) and now - f.stat().st_mtime > 6 * 3600:
                shutil.rmtree(f, ignore_errors=True) if f.is_dir() else f.unlink()
        except OSError:
            pass


def shrink_cover(path: Path, side: int = 500) -> Path:
    """Covers from YouTube are 1280 px and up; 500 px looks the same on a phone and loads much faster."""
    if not HAS_FFMPEG or path.stat().st_size < 60 * 1024:
        return path
    out = path.with_name(path.stem + ".small.jpg")
    try:
        r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(path), "-vf",
                            f"scale='min({side},iw)':-2", "-frames:v", "1", "-q:v", "4", str(out)],
                           capture_output=True, timeout=30)
        if r.returncode == 0 and out.exists() and 0 < out.stat().st_size < path.stat().st_size:
            final = path.with_suffix(".jpg")
            path.unlink(missing_ok=True)
            os.replace(out, final)
            return final
    except Exception:
        pass
    out.unlink(missing_ok=True)
    return path


# ---------------------------------------------------------------- app
app = FastAPI(title="AK Music Player", version=APP_VERSION)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


class AddLink(BaseModel):
    url: str
    as_playlist: bool = True       # if the link is a playlist, save it as a playlist too
    playlist_id: Optional[str] = None  # add the resulting tracks to this playlist


class TrackPatch(BaseModel):
    title: Optional[str] = None
    artist: Optional[str] = None
    album: Optional[str] = None
    liked: Optional[bool] = None


class PlaylistIn(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    pinned: Optional[bool] = None


class TrackIds(BaseModel):
    track_ids: list[str]


@app.get("/api/health")
def health():
    return {"ok": True, "app": "ak-music-player", "version": APP_VERSION, "ffmpeg": HAS_FFMPEG,
            "android": ON_ANDROID, "formats": ["mp3", "m4a", "flac", "original"] if HAS_FFMPEG else ["original"],
            "editing": HAS_FFMPEG, "tools": json.loads(os.environ.get("AK_TOOLS", "{}")),
            "yt_dlp": ytdlp_version(), "js_runtime": next(iter(JS_RUNTIMES), None),
            "cookies": bool(COOKIES_BROWSER or (COOKIES_FILE and Path(COOKIES_FILE).exists()))}


# ---------- adding links
@app.post("/api/add")
def add_link(body: AddLink):
    url = extract_link(body.url)
    if not url:
        raise HTTPException(400, "There's no link in what you pasted. Copy the link from the app's Share button and paste it here.")
    url = single_from_mix(expand_share_link(url))
    if musiclinks.service_of(url):
        return _add_music_link(body, url)
    opts = ydl_base_opts()
    opts.update({"extract_flat": "in_playlist", "noplaylist": False, "skip_download": True})
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        msg = clean_err(e)
        log_problem("link", f"{msg} ({url[:120]})")
        raise HTTPException(422, msg)
    if not info:
        raise HTTPException(422, "Nothing playable found at that link")

    tracks, playlist = [], None
    with db() as con:
        if info.get("_type") in ("playlist", "multi_video") and info.get("entries") is not None:
            entries = [e for e in info["entries"] if e][:500]
            for e in entries:
                u = entry_url(e)
                if not u:
                    continue
                e.setdefault("ie_key", e.get("ie_key") or info.get("extractor_key"))
                tracks.append(upsert_track(con, e, u))
            if body.as_playlist and len(tracks) > 1 and not body.playlist_id:
                pid = uuid.uuid4().hex[:12]
                now = time.time()
                con.execute("INSERT INTO playlists (id,name,description,source_url,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                            (pid, info.get("title") or "Imported playlist",
                             f"Imported from {platform_of(info.get('extractor_key') or '')}", url, now, now))
                for i, t in enumerate(tracks):
                    con.execute("INSERT OR IGNORE INTO playlist_tracks VALUES (?,?,?,?)", (pid, t["id"], i, now))
                playlist = playlist_summary(con, pid)
        else:
            tracks.append(upsert_track(con, info, info.get("webpage_url") or url))
        if body.playlist_id:
            _add_to_playlist(con, body.playlist_id, [t["id"] for t in tracks])
    if not tracks:
        raise HTTPException(422, "No playable items found at that link")
    for t in tracks[:1]:
        threading.Thread(target=cache_cover, args=(t["id"], t.get("thumbnail")), daemon=True).start()
    return {"tracks": tracks, "playlist": playlist}


def _add_music_link(body: AddLink, url: str) -> dict:
    """Spotify, Apple Music, Amazon Music, Deezer, Tidal, Gaana, Wynk… → library songs played from YouTube."""
    import hashlib
    try:
        res = musiclinks.resolve(url)
    except musiclinks.LinkError as e:
        log_problem("music link", f"{e} ({url[:120]})")
        raise HTTPException(422, str(e))
    service = res["service"]
    if res["kind"] == "youtube_playlist":        # the whole album exists on YouTube Music
        out = add_link(AddLink(url=res["url"], as_playlist=body.as_playlist, playlist_id=body.playlist_id))
        if out.get("playlist") and res.get("title"):
            with db() as con:
                con.execute("UPDATE playlists SET name=?, description=?, source_url=? WHERE id=?",
                            (res["title"], f"Imported from {service}", url, out["playlist"]["id"]))
                out["playlist"] = playlist_summary(con, out["playlist"]["id"])
        return out
    tracks, playlist = [], None
    now = time.time()
    with db() as con:
        for t in res["tracks"]:
            key = t.get("id") or hashlib.sha1(f"{t['artist']}|{t['title']}".lower().encode()).hexdigest()[:16]
            tid = safe_id(f"{service}-{key}".lower().replace(" ", ""))
            row_ = con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
            if not row_:
                source = t.get("youtube") or MUSIC_SEARCH + urllib.parse.urlencode(
                    {"q": musiclinks.search_query(t), "d": round(t["duration"], 1) if t.get("duration") else ""})
                con.execute("""INSERT INTO tracks (id, source_url, platform, title, artist, album, duration, thumbnail, status, added_at)
                               VALUES (?,?,?,?,?,?,?,?, 'new', ?)""",
                            (tid, source, service, t["title"], t["artist"], t["album"], t["duration"], t["thumbnail"], now))
                row_ = con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
            tracks.append(track_out(row_))
        if res["kind"] == "collection" and body.as_playlist and len(tracks) > 1 and not body.playlist_id:
            pid = uuid.uuid4().hex[:12]
            con.execute("INSERT INTO playlists (id,name,description,source_url,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                        (pid, res.get("title") or f"{service} playlist", f"Imported from {service}", url, now, now))
            for i, t in enumerate(tracks):
                con.execute("INSERT OR IGNORE INTO playlist_tracks VALUES (?,?,?,?)", (pid, t["id"], i, now))
            playlist = playlist_summary(con, pid)
        if body.playlist_id:
            _add_to_playlist(con, body.playlist_id, [t["id"] for t in tracks])
    for t in tracks[:1]:
        threading.Thread(target=cache_cover, args=(t["id"], t.get("thumbnail")), daemon=True).start()
    return {"tracks": tracks, "playlist": playlist}


@app.post("/api/upload")
async def upload(file: UploadFile = File(...)):
    ext = Path(file.filename or "").suffix.lower()
    if ext not in AUDIO_TYPES:
        raise HTTPException(400, f"Unsupported file type {ext}. Use mp3, m4a, flac, wav, ogg, opus or webm.")
    tid = "upload-" + uuid.uuid4().hex[:12]
    dest = AUDIO_DIR / f"{tid}{ext}"
    with open(dest, "wb") as f:
        while chunk := await file.read(1024 * 1024):
            f.write(chunk)
    duration, title, artist = None, Path(file.filename).stem, ""
    if not HAS_FFPROBE:
        info = ffmpeg_info(dest)
        duration, title, artist = info["duration"], info["title"] or title, info["artist"]
    else:
        r = subprocess.run(["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", str(dest)],
                           capture_output=True, text=True)
        try:
            fmt = json.loads(r.stdout).get("format", {})
            duration = float(fmt.get("duration")) if fmt.get("duration") else None
            tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
            title = tags.get("title") or title
            artist = tags.get("artist") or ""
        except Exception:
            pass
    if not artist and " - " in title:
        artist, title = [s.strip() for s in title.split(" - ", 1)]
    with db() as con:
        con.execute("""INSERT INTO tracks (id, source_url, platform, title, artist, duration, status, file, added_at)
                       VALUES (?,?,?,?,?,?,'ready',?,?)""",
                    (tid, f"upload://{file.filename}", "Upload", title, artist, duration, dest.name, time.time()))
        t = track_out(con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone())
    return {"tracks": [t], "playlist": None}


# ---------- tracks
SORTS = {
    "added": "added_at DESC", "title": "title COLLATE NOCASE", "artist": "artist COLLATE NOCASE, title COLLATE NOCASE",
    "plays": "play_count DESC, last_played DESC", "recent": "last_played DESC", "duration": "duration DESC",
    "liked": "liked_at DESC",
}


@app.get("/api/tracks")
def list_tracks(q: str = "", sort: str = "added", liked: bool = False, platform: str = ""):
    sql, args = "SELECT * FROM tracks WHERE 1=1", []
    if q:
        sql += " AND (title LIKE ? OR artist LIKE ? OR album LIKE ?)"
        args += [f"%{q}%"] * 3
    if liked:
        sql += " AND liked=1"
    if platform:
        sql += " AND platform=?"
        args.append(platform)
    sql += f" ORDER BY {SORTS.get(sort, SORTS['added'])}"
    with db() as con:
        return [track_out(r) for r in con.execute(sql, args)]


@app.get("/api/tracks/{tid}")
def get_track(tid: str):
    with db() as con:
        r = con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
    if not r:
        raise HTTPException(404, "Track not found")
    return track_out(r)


@app.patch("/api/tracks/{tid}")
def patch_track(tid: str, body: TrackPatch):
    fields = {k: v for k, v in dump(body).items() if v is not None}
    if "liked" in fields:
        fields["liked"] = 1 if fields["liked"] else 0
        fields["liked_at"] = time.time() if fields["liked"] else None
    if fields:
        with db() as con:
            sets = ", ".join(f"{k}=?" for k in fields)
            con.execute(f"UPDATE tracks SET {sets} WHERE id=?", (*fields.values(), tid))
        for p in EXPORT_DIR.glob(f"{tid}.*"):   # tags changed → rebuild exports next time
            p.unlink(missing_ok=True)
    return get_track(tid)


@app.delete("/api/tracks/{tid}")
def delete_track(tid: str):
    with db() as con:
        con.execute("DELETE FROM tracks WHERE id=?", (tid,))
    for folder in (AUDIO_DIR, COVER_DIR, EXPORT_DIR):
        for p in folder.glob(f"{tid}.*"):
            p.unlink(missing_ok=True)       # only the app's own copies; songs on the phone are never touched here
    for p in (DATA / "waves").glob(f"{tid}-*.json"):
        p.unlink(missing_ok=True)
    return {"ok": True}


def _row(tid: str):
    with db() as con:
        t = con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
    if not t:
        raise HTTPException(404, "Track not found")
    return t


@app.post("/api/tracks/{tid}/prepare")
def prepare(tid: str, full: bool = False):
    """Get a song ready to play. Long songs are streamed (ready in seconds); full=1 downloads them
    anyway (the editor needs the whole file)."""
    t = _row(tid)
    if not full and should_stream(t):
        try:
            if resolve_stream(tid):
                out = get_track(tid)
                out.update(status="ready", streaming=True)
                return out
        except HTTPException as e:
            if e.status_code == 404:
                raise
            # fall back to downloading it
    ensure_audio(tid)
    return get_track(tid)


@app.get("/api/tracks/{tid}/audio")
def audio(tid: str, request: Request):
    IN_USE[tid] = time.time()
    with db() as con:
        t = con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
    if not t:                                     # saved to the phone and removed from the library
        s = _saved_for(tid)
        if not s:
            raise HTTPException(404, "Track not found")
        old = find_audio(tid)
        if old:
            return range_response(request, old, AUDIO_TYPES.get(old.suffix.lower(), "application/octet-stream"), cache=False)
        if tid in _streams:
            return stream_response(request, tid, _streams[tid])
        p = Path(s["path"])
        if not p.exists():
            raise HTTPException(404, "This song was deleted from your phone")
        return range_response(request, p, AUDIO_TYPES.get(p.suffix.lower(), "application/octet-stream"), cache=False)
    path = _local_audio(t)
    if not path and should_stream(t):
        st = None
        try:
            st = resolve_stream(tid)
        except HTTPException:
            pass
        if st:
            return stream_response(request, tid, st)
    path = path or ensure_audio(tid)
    return range_response(request, path, AUDIO_TYPES.get(path.suffix.lower(), "application/octet-stream"),
                          cache=False)


@app.get("/api/tracks/{tid}/cover")
def cover(tid: str):
    p = _cover_path(tid)
    if not p:
        with db() as con:
            r = con.execute("SELECT thumbnail FROM tracks WHERE id=?", (tid,)).fetchone()
        if r and r["thumbnail"]:
            cache_cover(tid, r["thumbnail"])
            p = _cover_path(tid)
            if not p:
                return RedirectResponse(r["thumbnail"])
    if not p:
        raise HTTPException(404, "No cover")
    return FileResponse(p, headers={"Cache-Control": "public, max-age=604800"})


@app.get("/api/tracks/{tid}/download")
def download(tid: str, request: Request, format: str = "mp3"):
    with db() as con:
        t = con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
    if not t:
        raise HTTPException(404, "Track not found")
    path, mtype = build_export(t, format)
    return range_response(request, path, mtype, filename=nice_filename(t, path.suffix))


@app.post("/api/tracks/{tid}/repair")
def repair(tid: str):
    """A song that won't play: re-download it (once) and convert it to the most compatible format."""
    with db() as con:
        t = con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
    if not t:
        raise HTTPException(404, "Track not found")
    if should_stream(t):                               # a long song that streams: get a fresh link to it
        _streams.pop(tid, None)
        try:
            if resolve_stream(tid, fresh=True):
                out = get_track(tid)
                out.update(status="ready", streaming=True)
                return out
        except HTTPException as e:
            log_problem("repair", e.detail, t["title"])
            raise
    with lock_for(tid):
        for folder in (EXPORT_DIR, WAVE_DIR):
            for f in folder.glob(f"{tid}*"):
                f.unlink(missing_ok=True)
        phone = bool(t["file"]) and os.path.isabs(t["file"])
        src = Path(t["file"]) if phone else find_audio(tid)
        if not phone:                                  # a fresh download fixes damaged or cut-off files
            source = t["source_url"]
            if source.startswith(("upload://", "edit://", "mix://")):
                if not src:
                    raise HTTPException(404, "This song's file is missing")
            else:
                if source.startswith(MUSIC_SEARCH):
                    q = urllib.parse.parse_qs(source[len(MUSIC_SEARCH):])
                    want = (q.get("d") or [""])[0]
                    source = find_youtube((q.get("q") or [""])[0], float(want) if want else None)
                try:
                    src, _ = _download_audio(tid, source, FORMAT_SAFE)
                except HTTPException as e:
                    log_problem("repair", e.detail, t["title"])
                    raise
        if HAS_FFMPEG and src and src.exists():
            tmp = AUDIO_DIR / f".fix-{tid}.m4a"
            try:
                try:
                    transcode_compatible(src, tmp)
                except HTTPException:
                    if phone or t["source_url"].startswith(("upload://", "edit://", "mix://")):
                        raise HTTPException(422, "This song's file is damaged, and there's no link to download it "
                                                 "again. Remove it and add the file again.")
                    raise
                for old in AUDIO_DIR.glob(f"{tid}.*"):
                    old.unlink(missing_ok=True)
                final = AUDIO_DIR / f"{tid}.m4a"
                os.replace(tmp, final)
                with db() as con:
                    con.execute("UPDATE tracks SET status='ready', error=NULL, file=? WHERE id=?", (final.name, tid))
            finally:
                tmp.unlink(missing_ok=True)
        else:
            with db() as con:
                con.execute("UPDATE tracks SET status='ready', error=NULL WHERE id=?", (tid,))
    return get_track(tid)


class ReplaceIn(BaseModel):
    original_id: str


@app.post("/api/tracks/{tid}/replace-original")
def replace_original(tid: str, body: ReplaceIn):
    """After an edit: the edited song takes the original's place (likes, plays, history, playlist spots),
    and the original leaves the library. A song stored on the phone itself is not deleted here: the app
    asks Android, which shows its own confirmation."""
    if tid == body.original_id:
        raise HTTPException(400, "That's the same song")
    with db() as con:
        new = con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
        old = con.execute("SELECT * FROM tracks WHERE id=?", (body.original_id,)).fetchone()
        if not new or not old:
            raise HTTPException(404, "Track not found")
        _take_place(con, old, tid)
        phone_path = old["file"] if old["file"] and os.path.isabs(old["file"]) else None
    _remove_own_copies(old["id"])
    return {"track": get_track(tid), "phone_path": phone_path, "original_ext": Path(old["file"] or "").suffix.lower()}


def _take_place(con, old, tid: str):
    """Track `tid` takes `old`'s place: likes, plays, history and playlist spots move over; `old` is removed."""
    con.execute("""UPDATE tracks SET liked=?, liked_at=?, play_count=play_count+?, last_played=COALESCE(?, last_played)
                   WHERE id=?""", (old["liked"], old["liked_at"], old["play_count"] or 0, old["last_played"], tid))
    for r in con.execute("SELECT playlist_id FROM playlist_tracks WHERE track_id=?", (old["id"],)).fetchall():
        has_new = con.execute("SELECT 1 FROM playlist_tracks WHERE playlist_id=? AND track_id=?",
                              (r["playlist_id"], tid)).fetchone()
        if has_new:
            con.execute("DELETE FROM playlist_tracks WHERE playlist_id=? AND track_id=?", (r["playlist_id"], old["id"]))
        else:
            con.execute("UPDATE playlist_tracks SET track_id=? WHERE playlist_id=? AND track_id=?",
                        (tid, r["playlist_id"], old["id"]))
    con.execute("UPDATE history SET track_id=? WHERE track_id=?", (tid, old["id"]))
    con.execute("DELETE FROM tracks WHERE id=?", (old["id"],))


def _remove_own_copies(tid: str):
    for folder in (AUDIO_DIR, COVER_DIR, EXPORT_DIR):        # the app's own copies only, never the phone's
        for f in folder.glob(f"{tid}.*"):
            f.unlink(missing_ok=True)
    for f in WAVE_DIR.glob(f"{tid}-*.json"):
        f.unlink(missing_ok=True)


# ---------------------------------------------------------------- saving songs to the phone
def _save_name(t) -> str:
    name = f"{t['artist']} - {t['title']}" if t["artist"] and t["artist"].lower() not in (t["title"] or "").lower() else (t["title"] or "Song")
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", name)
    return re.sub(r"\s+", " ", name).strip()[:120] or "Song"


@app.get("/api/tracks/{tid}/save-info")
def save_info(tid: str, format: str = "mp3"):
    """What to call the saved file, and whether this song (same link) is already saved on the phone."""
    t = _row(tid)
    if t["file"] and os.path.isabs(t["file"]):
        return {"filename": "", "already": t["file"] if os.path.exists(t["file"]) else None, "on_phone": True}
    with db() as con:
        s = con.execute("SELECT path FROM saved WHERE source_url=?", (t["source_url"],)).fetchone()
    already = s["path"] if s and os.path.exists(s["path"]) else None
    ext = {"mp3": ".mp3", "m4a": ".m4a", "flac": ".flac"}.get(format)
    if not ext or not HAS_FFMPEG:                      # the original file, as it came
        f = find_audio(tid)
        ext = f.suffix if f else (".m4a" if t["source_url"].startswith(("http", MUSIC_SEARCH)) else ".mp3")
    return {"filename": _save_name(t) + ext, "already": already, "on_phone": False}


class SavedIn(BaseModel):
    path: str
    remove: bool = True
    playing: bool = False          # it's playing right now: keep the app's copy until it has finished


@app.post("/api/tracks/{tid}/saved-to-phone")
def saved_to_phone(tid: str, body: SavedIn):
    """A song was saved into the phone's Music folder. The app's own copy is deleted to free space, and:
    - remove=True: the song leaves the library (it's now under "On this phone"). Songs in a playlist stay in
      the playlist, now playing the phone's copy;
    - remove=False: the library keeps it, now playing the phone's copy."""
    p = _check_device_path(body.path)
    with db() as con:
        t = con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
        if not t:
            raise HTTPException(404, "Track not found")
        con.execute("INSERT OR REPLACE INTO saved (source_url, path, title, artist, saved_at, old_id) VALUES (?,?,?,?,?,?)",
                    (t["source_url"], str(p), t["title"], t["artist"], time.time(), tid))
        in_playlist = con.execute("SELECT COUNT(*) FROM playlist_tracks WHERE track_id=?", (tid,)).fetchone()[0]
        keep = not body.remove or in_playlist > 0
        new = None
        if keep:
            nid = _device_id(str(p))
            if nid != tid:
                if not con.execute("SELECT 1 FROM tracks WHERE id=?", (nid,)).fetchone():
                    con.execute("""INSERT INTO tracks (id, source_url, platform, title, artist, album, duration, thumbnail,
                                   status, file, added_at) VALUES (?,?,?,?,?,?,?,?,'ready',?,?)""",
                                (nid, "file://" + str(p), "Phone", t["title"], t["artist"], t["album"], t["duration"],
                                 t["thumbnail"], str(p), t["added_at"] or time.time()))
                    cov = _cover_path(tid)
                    if cov:
                        shutil.copyfile(cov, COVER_DIR / f"{nid}{cov.suffix}")
                _take_place(con, t, nid)
            new = nid
        else:
            con.execute("DELETE FROM tracks WHERE id=?", (tid,))
    if body.playing:
        # the song leaves the library now; its file stays until it has played (cleaned up later)
        IN_USE[tid] = time.time()
    elif new != tid:
        _streams.pop(tid, None)
        _remove_own_copies(tid)
    return {"removed": tid, "kept": keep, "in_playlist": in_playlist > 0, "track": get_track(new) if new else None}


def _saved_for(tid: str):
    with db() as con:
        return con.execute("SELECT * FROM saved WHERE old_id=? ORDER BY saved_at DESC", (tid,)).fetchone()


@app.get("/api/saved")
def saved_list():
    with db() as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM saved ORDER BY saved_at DESC LIMIT 500")]
    for r in rows:
        r["exists"] = os.path.exists(r["path"])
    return rows


class ProblemIn(BaseModel):
    where: str = "player"
    message: str
    song: Optional[str] = None


@app.get("/api/problems")
def problems():
    return list(reversed(PROBLEMS))


@app.post("/api/problems")
def add_problem(body: ProblemIn):
    log_problem(body.where[:40], body.message, body.song or "")
    return {"ok": True}


@app.delete("/api/problems")
def clear_problems():
    PROBLEMS.clear()
    return {"ok": True}


class StorageIn(BaseModel):
    limit_mb: int


@app.get("/api/storage")
def storage():
    return storage_usage()


@app.post("/api/storage")
def set_storage(body: StorageIn):
    cur = server_settings()
    cur["cache_limit_mb"] = max(0, int(body.limit_mb))
    SETTINGS_FILE.write_text(json.dumps(cur))
    threading.Thread(target=trim_cache, daemon=True).start()
    return storage_usage()


@app.post("/api/storage/clear")
def clear_storage(keep: str = ""):
    """Removes the offline copies of songs from links (they download again when played) and temporary files.
    Songs on the phone, uploads and edited songs are never touched."""
    with db() as con:
        sources = {r["id"]: r["source_url"] for r in con.execute("SELECT id, source_url FROM tracks")}
    freed = 0
    for tid, path, size, _ in _cached_files():
        if tid != keep and _redownloadable(sources.get(tid, "")) and _evict(tid, path):
            freed += size
    for d in (EXPORT_DIR, WAVE_DIR):
        for f in d.iterdir():
            if f.is_file():
                freed += f.stat().st_size
                f.unlink(missing_ok=True)
    out = storage_usage()
    out["freed_bytes"] = freed
    return out


@app.post("/api/tracks/{tid}/played")
def played(tid: str):
    now = time.time()
    with db() as con:
        if not con.execute("UPDATE tracks SET play_count=play_count+1, last_played=? WHERE id=?", (now, tid)).rowcount:
            return {"ok": False}          # a song that was saved to the phone and left the library
        con.execute("INSERT INTO history (track_id, played_at) VALUES (?,?)", (tid, now))
    return {"ok": True}


# ---------- lyrics (via the free LRCLIB service)
@app.get("/api/tracks/{tid}/lyrics")
def lyrics(tid: str):
    with db() as con:
        t = con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
    if not t:
        raise HTTPException(404, "Track not found")
    params = {"track_name": t["title"] or "", "artist_name": t["artist"] or ""}
    attempts = []
    if t["duration"]:
        attempts.append(("https://lrclib.net/api/get", {**params, "duration": int(t["duration"])}))
    attempts.append(("https://lrclib.net/api/search", {"q": f"{t['artist'] or ''} {t['title'] or ''}".strip()}))
    for url, p in attempts:
        try:
            req = urllib.request.Request(f"{url}?{urllib.parse.urlencode(p)}",
                                         headers={"User-Agent": f"AKMusicPlayer/{APP_VERSION} (self-hosted music player)"})
            with urllib.request.urlopen(req, timeout=10) as r:
                data = json.loads(r.read())
            if isinstance(data, list):
                data = next((d for d in data if d.get("syncedLyrics")), data[0] if data else None)
            if data and (data.get("syncedLyrics") or data.get("plainLyrics")):
                return {"synced": data.get("syncedLyrics"), "plain": data.get("plainLyrics"),
                        "instrumental": data.get("instrumental", False)}
        except Exception:
            continue
    return {"synced": None, "plain": None, "instrumental": False}


# ---------- playlists
def playlist_summary(con, pid: str) -> Optional[dict]:
    p = con.execute("SELECT * FROM playlists WHERE id=?", (pid,)).fetchone()
    if not p:
        return None
    p = dict(p)
    agg = con.execute("""SELECT COUNT(*) n, COALESCE(SUM(t.duration),0) d FROM playlist_tracks pt
                         JOIN tracks t ON t.id=pt.track_id WHERE pt.playlist_id=?""", (pid,)).fetchone()
    covers = con.execute("""SELECT t.id FROM playlist_tracks pt JOIN tracks t ON t.id=pt.track_id
                            WHERE pt.playlist_id=? AND t.thumbnail IS NOT NULL ORDER BY pt.position LIMIT 4""", (pid,)).fetchall()
    p.update(track_count=agg["n"], duration=agg["d"], pinned=bool(p["pinned"]),
             covers=[f"/api/tracks/{c['id']}/cover" for c in covers])
    return p


def _add_to_playlist(con, pid: str, track_ids: list[str]) -> int:
    if not con.execute("SELECT 1 FROM playlists WHERE id=?", (pid,)).fetchone():
        raise HTTPException(404, "Playlist not found")
    pos = con.execute("SELECT COALESCE(MAX(position),-1)+1 FROM playlist_tracks WHERE playlist_id=?", (pid,)).fetchone()[0]
    added, now = 0, time.time()
    for tid in track_ids:
        cur = con.execute("INSERT OR IGNORE INTO playlist_tracks VALUES (?,?,?,?)", (pid, tid, pos, now))
        if cur.rowcount:
            pos += 1
            added += 1
    con.execute("UPDATE playlists SET updated_at=? WHERE id=?", (now, pid))
    return added


@app.get("/api/playlists")
def list_playlists():
    with db() as con:
        ids = [r["id"] for r in con.execute("SELECT id FROM playlists ORDER BY pinned DESC, updated_at DESC")]
        return [playlist_summary(con, i) for i in ids]


@app.post("/api/playlists")
def create_playlist(body: PlaylistIn):
    pid, now = uuid.uuid4().hex[:12], time.time()
    with db() as con:
        con.execute("INSERT INTO playlists (id,name,description,pinned,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                    (pid, (body.name or "New playlist").strip()[:120], body.description or "", int(bool(body.pinned)), now, now))
        return playlist_summary(con, pid)


@app.get("/api/playlists/{pid}")
def get_playlist(pid: str):
    with db() as con:
        p = playlist_summary(con, pid)
        if not p:
            raise HTTPException(404, "Playlist not found")
        p["tracks"] = [track_out(r) for r in con.execute(
            """SELECT t.* FROM playlist_tracks pt JOIN tracks t ON t.id=pt.track_id
               WHERE pt.playlist_id=? ORDER BY pt.position""", (pid,))]
        return p


@app.patch("/api/playlists/{pid}")
def patch_playlist(pid: str, body: PlaylistIn):
    fields = {k: v for k, v in dump(body).items() if v is not None}
    if "pinned" in fields:
        fields["pinned"] = int(fields["pinned"])
    fields["updated_at"] = time.time()
    with db() as con:
        con.execute(f"UPDATE playlists SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?", (*fields.values(), pid))
        return playlist_summary(con, pid)


@app.delete("/api/playlists/{pid}")
def delete_playlist(pid: str):
    with db() as con:
        con.execute("DELETE FROM playlists WHERE id=?", (pid,))
    return {"ok": True}


@app.post("/api/playlists/{pid}/tracks")
def add_tracks(pid: str, body: TrackIds):
    with db() as con:
        n = _add_to_playlist(con, pid, body.track_ids)
        return {"added": n, "playlist": playlist_summary(con, pid)}


@app.delete("/api/playlists/{pid}/tracks/{tid}")
def remove_track(pid: str, tid: str):
    with db() as con:
        con.execute("DELETE FROM playlist_tracks WHERE playlist_id=? AND track_id=?", (pid, tid))
        con.execute("UPDATE playlists SET updated_at=? WHERE id=?", (time.time(), pid))
    return {"ok": True}


@app.put("/api/playlists/{pid}/order")
def reorder(pid: str, body: TrackIds):
    with db() as con:
        for i, tid in enumerate(body.track_ids):
            con.execute("UPDATE playlist_tracks SET position=? WHERE playlist_id=? AND track_id=?", (i, pid, tid))
        con.execute("UPDATE playlists SET updated_at=? WHERE id=?", (time.time(), pid))
    return {"ok": True}


@app.post("/api/playlists/{pid}/duplicate")
def duplicate_playlist(pid: str):
    src = get_playlist(pid)
    new = create_playlist(PlaylistIn(name=f"{src['name']} (copy)", description=src["description"]))
    with db() as con:
        _add_to_playlist(con, new["id"], [t["id"] for t in src["tracks"]])
        return playlist_summary(con, new["id"])


@app.get("/api/playlists/{pid}/download")
def download_playlist(pid: str, format: str = "mp3"):
    p = get_playlist(pid)
    if not p["tracks"]:
        raise HTTPException(400, "This playlist is empty")
    zpath = EXPORT_DIR / f"playlist-{pid}-{format}.zip"
    failed = []
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_STORED) as z:
        for i, t in enumerate(p["tracks"], 1):
            try:
                with db() as con:
                    full = con.execute("SELECT * FROM tracks WHERE id=?", (t["id"],)).fetchone()
                path, _ = build_export(full, format)
                z.write(path, f"{i:02d}. {nice_filename(full, path.suffix)}")
            except HTTPException as e:
                failed.append(f"{t['title']}: {e.detail}")
        if failed:
            z.writestr("_could_not_download.txt", "\n".join(failed))
    name = re.sub(r'[\\/:*?"<>|]+', " ", p["name"]).strip() or "playlist"
    return FileResponse(zpath, media_type="application/zip", filename=f"{name}.zip")


# ---------- version 2: song editor, combining songs, songs already on the phone
DEVICE_ROOTS = ("/storage/", "/sdcard/", "/mnt/sdcard/")


def _need_ffmpeg():
    if not HAS_FFMPEG:
        raise HTTPException(501, "Editing needs FFmpeg, which isn't available on this device.")


def _duration_of(t, path: Path) -> float:
    d = t["duration"] or probe_duration(path)
    if not d:
        raise HTTPException(422, "Couldn't read the length of this song")
    return float(d)


@app.get("/api/tracks/{tid}/waveform")
def waveform(tid: str, points: int = 800):
    """Peak levels (0–1) for drawing the song in the editor."""
    import array
    points = max(50, min(int(points), 3000))
    cache = WAVE_DIR / f"{tid}-{points}.json"
    if cache.exists():
        return JSONResponse(json.loads(cache.read_text()))
    _need_ffmpeg()
    with db() as con:
        t = con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
    if not t:
        raise HTTPException(404, "Track not found")
    src = ensure_audio(tid)
    # read the decoded audio a piece at a time: a 2-hour song would otherwise need 100+ MB of memory
    known = t["duration"] or probe_duration(src) or 0
    rate = 4000 if known <= 1200 else 1000
    step = max(1, int(known * rate / points)) if known else 0
    proc = subprocess.Popen(["ffmpeg", "-v", "error", "-i", str(src), "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    peaks, n, pending, cur, inb = [], 0, b"", 0, 0
    fine = []                                    # when the length is unknown: 100 peaks a second, merged at the end
    blk = step or rate // 100
    try:
        while True:
            data = proc.stdout.read(256 * 1024)
            if not data:
                break
            data = pending + data
            cut = len(data) // 2 * 2
            pending = data[cut:]
            a = array.array("h")
            a.frombytes(data[:cut])
            if sys.byteorder == "big":
                a.byteswap()
            n += len(a)
            i = 0
            while i < len(a):
                take = min(blk - inb, len(a) - i)
                part = a[i:i + take]
                cur = max(cur, max(part), -min(part))
                inb += take
                i += take
                if inb == blk:
                    (peaks if step else fine).append(cur)
                    cur, inb = 0, 0
    finally:
        proc.stdout.close()
        rc = proc.wait()
    if inb:
        (peaks if step else fine).append(cur)
    if rc != 0 or not n:
        raise HTTPException(500, "Couldn't read the audio for the waveform")
    if not step:
        k = max(1, len(fine) // points)
        peaks = [max(fine[j:j + k]) for j in range(0, len(fine), k)]
    peaks = [p / 32768 for p in peaks]
    top = max(peaks) or 1
    data = {"duration": n / rate, "peaks": [round(p / top, 3) for p in peaks[:points]]}
    with db() as con:
        if not t["duration"]:
            con.execute("UPDATE tracks SET duration=? WHERE id=?", (data["duration"], tid))
    cache.write_text(json.dumps(data))
    return data


class TrimIn(BaseModel):
    track_id: str
    start: float = 0
    end: Optional[float] = None
    cuts: list[list[float]] = []       # parts to remove from the middle: [[from, to], ...]
    fade_in: float = 0
    fade_out: float = 0
    title: Optional[str] = None
    duration: Optional[float] = None   # length measured by the phone, if the server couldn't read it


def keep_segments(duration: float, start: float, end: Optional[float], cuts: list) -> list[tuple[float, float]]:
    """The parts of the song that stay, after trimming the ends and removing the cuts."""
    end = duration if end is None else end
    start, end = max(0.0, float(start)), min(float(duration), float(end))
    if end - start < 0.5:
        raise HTTPException(400, "The part you keep must be at least half a second long")
    ranges = sorted((max(start, min(a, b)), min(end, max(a, b))) for a, b in (c[:2] for c in cuts if len(c) >= 2))
    merged: list[list[float]] = []
    for a, b in ranges:
        if b - a < 0.05:
            continue
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    keep, pos = [], start
    for a, b in merged:
        if a - pos > 0.02:
            keep.append((pos, a))
        pos = max(pos, b)
    if end - pos > 0.02:
        keep.append((pos, end))
    if sum(b - a for a, b in keep) < 0.5:
        raise HTTPException(400, "That would remove the whole song. Keep at least half a second.")
    return keep


def _save_new_track(tid: str, out: Path, title: str, artist: str, album: str, platform: str,
                    source: str, cover_from: Optional[str] = None, duration: Optional[float] = None) -> dict:
    duration = probe_duration(out) or duration
    with db() as con:
        con.execute("""INSERT INTO tracks (id, source_url, platform, title, artist, album, duration, status, file, added_at)
                       VALUES (?,?,?,?,?,?,?,'ready',?,?)""",
                    (tid, source, platform, title, artist, album, duration, out.name, time.time()))
        if cover_from:   # reuse the original artwork
            src = _cover_path(cover_from)
            if src:
                shutil.copy(src, COVER_DIR / f"{tid}{src.suffix}")
        return track_out(con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone())


def _run_ffmpeg(cmd: list[str]):
    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    if r.returncode != 0:
        why = (r.stderr.strip().splitlines() or [f"exit code {r.returncode}"])[-1][:300]
        log_problem("ffmpeg", why)
        raise HTTPException(500, "Processing the audio failed: " + why)


def _trim_plan(body: "TrimIn") -> dict:
    with db() as con:
        t = con.execute("SELECT * FROM tracks WHERE id=?", (body.track_id,)).fetchone()
    if not t:
        raise HTTPException(404, "Track not found")
    src = ensure_audio(t["id"])
    dur = t["duration"] or body.duration or probe_duration(src)
    if not dur:
        raise HTTPException(422, "Couldn't read the length of this song")
    keep = keep_segments(float(dur), body.start, body.end, body.cuts)
    total = sum(b - a for a, b in keep)
    return {"t": t, "src": src, "keep": keep, "total": total,
            "fi": max(0.0, min(float(body.fade_in), total / 2)), "fo": max(0.0, min(float(body.fade_out), total / 2)),
            "title": (body.title or f"{t['title']} (edit)").strip()[:200]}


@app.post("/api/edit/trim")
def edit_trim(body: TrimIn):
    """Trim the start/end and cut parts out of the middle. Saves a NEW song; the original is untouched."""
    _need_ffmpeg()
    p = _trim_plan(body)
    t, src, keep, total, fi, fo, title = p["t"], p["src"], p["keep"], p["total"], p["fi"], p["fo"], p["title"]
    n = len(keep)
    parts, labels = [f"[0:a]asplit={n}" + "".join(f"[s{i}]" for i in range(n))], []
    for i, (a, b) in enumerate(keep):
        f = f"[s{i}]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS"
        if n > 1:   # tiny fades at the joins so the cuts don't click
            seg = b - a
            d = min(0.008, seg / 4)
            if i > 0:
                f += f",afade=t=in:d={d:.4f}"
            if i < n - 1:
                f += f",afade=t=out:st={seg - d:.4f}:d={d:.4f}"
        parts.append(f + f"[k{i}]")
        labels.append(f"[k{i}]")
    chain = "".join(labels) + (f"concat=n={n}:v=0:a=1" if n > 1 else "anull")
    if fi > 0:
        chain += f",afade=t=in:st=0:d={fi:.3f}"
    if fo > 0:
        chain += f",afade=t=out:st={total - fo:.3f}:d={fo:.3f}"
    parts.append(chain + "[out]")
    tid = f"edit-{uuid.uuid4().hex[:12]}"
    out = AUDIO_DIR / f"{tid}.m4a"
    _run_ffmpeg(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-filter_complex", ";".join(parts),
                 "-map", "[out]", "-vn", "-c:a", "aac", "-b:a", "256k",
                 "-metadata", f"title={title}", "-metadata", f"artist={t['artist'] or ''}", str(out)])
    return _save_new_track(tid, out, title, t["artist"] or "", t["album"] or "", "Edited",
                           f"edit://{t['id']}", cover_from=t["id"])


class MergeIn(BaseModel):
    track_ids: list[str]
    crossfade: float = 0      # seconds of overlap between songs
    gap: float = 0            # seconds of silence between songs (when not crossfading)
    title: Optional[str] = None


def _merge_plan(body: MergeIn) -> dict:
    if len(body.track_ids) < 2:
        raise HTTPException(400, "Choose at least two songs to combine")
    if len(body.track_ids) > 30:
        raise HTTPException(400, "You can combine up to 30 songs at a time")
    rows, paths, durs = [], [], []
    for tid in body.track_ids:
        with db() as con:
            t = con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
        if not t:
            raise HTTPException(404, "One of the songs is no longer in your library")
        p = ensure_audio(tid)
        rows.append(t)
        paths.append(p)
        durs.append(t["duration"] or probe_duration(p))
    known = [d for d in durs if d]
    xf = max(0.0, min(float(body.crossfade), 10.0, (min(known) / 2 - 0.1) if known else 10.0))
    gap = 0.0 if xf > 0 else max(0.0, min(float(body.gap), 10.0))
    artists = []
    for t in rows:
        if t["artist"] and t["artist"] not in artists:
            artists.append(t["artist"])
    n = len(rows)
    title = (body.title or " + ".join(t["title"] for t in rows[:3]) + (" …" if n > 3 else "")).strip()[:200]
    artist = ", ".join(artists[:3]) + (" & more" if len(artists) > 3 else "")
    return {"rows": rows, "paths": paths, "durs": durs, "xf": xf, "gap": gap, "title": title, "artist": artist}


@app.post("/api/edit/merge")
def edit_merge(body: MergeIn):
    """Join songs one after another into a NEW song."""
    _need_ffmpeg()
    p = _merge_plan(body)
    paths, xf, gap, n = p["paths"], p["xf"], p["gap"], len(p["paths"])
    if any(d is None for d in p["durs"]):
        raise HTTPException(422, "Couldn't read the length of one of the songs")
    cmd = ["ffmpeg", "-y", "-v", "error"]
    for path in paths:
        cmd += ["-i", str(path)]
    f = []
    for i in range(n):
        pad = f",apad=pad_dur={gap:.3f}" if gap > 0 and i < n - 1 else ""
        f.append(f"[{i}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo{pad}[a{i}]")
    if xf > 0:
        prev = "a0"
        for i in range(1, n):
            nxt = "out" if i == n - 1 else f"x{i}"
            f.append(f"[{prev}][a{i}]acrossfade=d={xf:.3f}:c1=tri:c2=tri[{nxt}]")
            prev = nxt
    else:
        f.append("".join(f"[a{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[out]")
    tid = f"mix-{uuid.uuid4().hex[:12]}"
    out = AUDIO_DIR / f"{tid}.m4a"
    _run_ffmpeg(cmd + ["-filter_complex", ";".join(f), "-map", "[out]", "-vn", "-c:a", "aac", "-b:a", "256k",
                       "-metadata", f"title={p['title']}", "-metadata", f"artist={p['artist']}", str(out)])
    return _save_new_track(tid, out, p["title"], p["artist"], "Combined songs", "Mix",
                           "mix://" + ",".join(body.track_ids), cover_from=p["rows"][0]["id"])


# ---------- the built-in Android editor (used when FFmpeg can't run on a phone):
# the server plans the edit, the phone does the sound processing, then the server files the result.
_PENDING_EDITS: dict[str, dict] = {}


@app.get("/api/tracks/{tid}/source")
def track_source(tid: str):
    path = ensure_audio(tid)
    with db() as con:
        t = con.execute("SELECT duration FROM tracks WHERE id=?", (tid,)).fetchone()
    return {"path": str(path), "duration": t["duration"] if t else None}


@app.post("/api/edit/plan-trim")
def plan_trim(body: TrimIn):
    p = _trim_plan(body)
    t = p["t"]
    tid = f"edit-{uuid.uuid4().hex[:12]}"
    out = AUDIO_DIR / f"{tid}.m4a"
    _PENDING_EDITS[tid] = {"out": out, "title": p["title"], "artist": t["artist"] or "", "album": t["album"] or "",
                           "platform": "Edited", "source": f"edit://{t['id']}", "cover_from": t["id"]}
    return {"id": tid, "src": str(p["src"]), "out": str(out), "keep": p["keep"],
            "fade_in": p["fi"], "fade_out": p["fo"], "total": p["total"]}


@app.post("/api/edit/plan-merge")
def plan_merge(body: MergeIn):
    p = _merge_plan(body)
    tid = f"mix-{uuid.uuid4().hex[:12]}"
    out = AUDIO_DIR / f"{tid}.m4a"
    _PENDING_EDITS[tid] = {"out": out, "title": p["title"], "artist": p["artist"], "album": "Combined songs",
                           "platform": "Mix", "source": "mix://" + ",".join(body.track_ids), "cover_from": p["rows"][0]["id"]}
    return {"id": tid, "srcs": [str(x) for x in p["paths"]], "out": str(out), "crossfade": p["xf"], "gap": p["gap"]}


class FinishIn(BaseModel):
    id: str
    duration: Optional[float] = None


@app.post("/api/edit/finish")
def edit_finish(body: FinishIn):
    job = _PENDING_EDITS.pop(body.id, None)
    if not job:
        raise HTTPException(404, "That edit has expired. Please save it again.")
    out = job["out"]
    if not out.exists() or out.stat().st_size < 1000:
        raise HTTPException(500, "The edited song wasn't saved. Please try again.")
    return _save_new_track(body.id, out, job["title"], job["artist"], job["album"], job["platform"],
                           job["source"], cover_from=job["cover_from"], duration=body.duration)


class DeviceItem(BaseModel):
    path: str
    title: Optional[str] = None
    artist: Optional[str] = None
    album: Optional[str] = None
    duration: Optional[float] = None


class DeviceLink(BaseModel):
    items: list[DeviceItem]


class DevicePaths(BaseModel):
    paths: list[str]


def _device_id(path: str) -> str:
    import hashlib
    return "phone-" + hashlib.sha1(path.encode("utf-8", "replace")).hexdigest()[:16]


def _check_device_path(path: str) -> Path:
    if not ON_ANDROID and not os.environ.get("AK_ALLOW_DEVICE"):
        raise HTTPException(403, "Songs on the phone are only available in the Android app")
    p = Path(path)
    if not p.is_absolute() or not any(str(p).startswith(r) for r in DEVICE_ROOTS) or ".." in p.parts:
        raise HTTPException(400, "That file isn't in the phone's shared storage")
    return p


@app.post("/api/device/link")
def device_link(body: DeviceLink):
    """Make songs that are already on the phone playable in AK Music Player — without copying them."""
    out = []
    with db() as con:
        for it in body.items[:2000]:
            p = _check_device_path(it.path)
            tid = _device_id(str(p))
            title = (it.title or p.stem).strip() or p.stem
            existing = con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()
            if existing:
                con.execute("UPDATE tracks SET file=?, status='ready' WHERE id=?", (str(p), tid))
            else:
                con.execute("""INSERT INTO tracks (id, source_url, platform, title, artist, album, duration, status, file, added_at)
                               VALUES (?,?,?,?,?,?,?,'ready',?,?)""",
                            (tid, "file://" + str(p), "Phone", title, (it.artist or "").replace("<unknown>", ""),
                             (it.album or ""), it.duration, str(p), time.time()))
            out.append(track_out(con.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()))
    return out


@app.post("/api/device/forget")
def device_forget(body: DevicePaths):
    """After a phone file is deleted, remove it from the library too."""
    ids = [_device_id(str(Path(p))) for p in body.paths]
    with db() as con:
        for tid in ids:
            con.execute("DELETE FROM tracks WHERE id=?", (tid,))
    for tid in ids:
        for folder in (COVER_DIR, EXPORT_DIR, WAVE_DIR):
            for f in folder.glob(f"{tid}*"):
                f.unlink(missing_ok=True)
    return {"ok": True, "removed": len(ids), "ids": ids}


# ---------- home / history / stats
@app.get("/api/home")
def home():
    with db() as con:
        recent = [track_out(r) for r in con.execute(
            """SELECT t.* FROM tracks t JOIN (SELECT track_id, MAX(played_at) m FROM history GROUP BY track_id) h
               ON h.track_id=t.id ORDER BY h.m DESC LIMIT 12""")]
        added = [track_out(r) for r in con.execute("SELECT * FROM tracks ORDER BY added_at DESC LIMIT 12")]
        top = [track_out(r) for r in con.execute(
            "SELECT * FROM tracks WHERE play_count>0 ORDER BY play_count DESC, last_played DESC LIMIT 12")]
        stats = con.execute("""SELECT COUNT(*) tracks, COALESCE(SUM(liked),0) liked,
                               COALESCE(SUM(play_count),0) plays FROM tracks""").fetchone()
        listened = con.execute("""SELECT COALESCE(SUM(t.duration),0) FROM history h JOIN tracks t ON t.id=h.track_id""").fetchone()[0]
        artists = [dict(r) for r in con.execute(
            """SELECT artist, SUM(play_count) plays, COUNT(*) tracks FROM tracks WHERE artist<>''
               GROUP BY artist ORDER BY plays DESC, tracks DESC LIMIT 8""")]
    return {"recent": recent, "added": added, "top": top, "artists": artists,
            "stats": {**dict(stats), "minutes": round((listened or 0) / 60)}}


@app.get("/api/history")
def history(limit: int = 200):
    with db() as con:
        out = []
        for r in con.execute("""SELECT t.*, h.played_at h_played FROM history h JOIN tracks t ON t.id=h.track_id
                                ORDER BY h.played_at DESC LIMIT ?""", (limit,)):
            d = track_out(r)
            d["played_at"] = d.pop("h_played")
            out.append(d)
        return out


@app.delete("/api/history")
def clear_history():
    with db() as con:
        con.execute("DELETE FROM history")
    return {"ok": True}


@app.delete("/api/storage/exports")
def clear_exports():
    for p in EXPORT_DIR.glob("*"):
        p.unlink(missing_ok=True)
    return {"ok": True}


# ---------- backup / restore
@app.get("/api/backup")
def backup():
    with db() as con:
        data = {
            "app": "ak-music-player", "version": 1, "exported_at": time.time(),
            "tracks": [dict(r) for r in con.execute("SELECT * FROM tracks")],
            "playlists": [dict(r) for r in con.execute("SELECT * FROM playlists")],
            "playlist_tracks": [dict(r) for r in con.execute("SELECT * FROM playlist_tracks")],
        }
    for t in data["tracks"]:
        t["file"], t["status"] = None, "new"
    buf = io.BytesIO(json.dumps(data, indent=1).encode())
    return StreamingResponse(buf, media_type="application/json",
                             headers={"Content-Disposition": 'attachment; filename="ak-music-backup.json"'})


@app.post("/api/restore")
async def restore(file: UploadFile = File(...)):
    try:
        data = json.loads(await file.read())
        assert data.get("app") == "ak-music-player"
    except Exception:
        raise HTTPException(400, "That file isn't an AK Music Player backup")
    with db() as con:
        for t in data["tracks"]:
            if t["id"].startswith(("upload-", "edit-", "mix-", "phone-")):
                continue  # these songs' audio files aren't in the backup
            cols = [c for c in t if c in ("id", "source_url", "platform", "title", "artist", "album", "duration",
                                          "thumbnail", "liked", "liked_at", "play_count", "added_at", "last_played")]
            con.execute(f"INSERT OR IGNORE INTO tracks ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                        [t[c] for c in cols])
        for p in data["playlists"]:
            cols = list(p.keys())
            con.execute(f"INSERT OR IGNORE INTO playlists ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                        [p[c] for c in cols])
        for pt in data["playlist_tracks"]:
            con.execute("INSERT OR IGNORE INTO playlist_tracks SELECT ?,?,?,? WHERE EXISTS (SELECT 1 FROM tracks WHERE id=?)",
                        (pt["playlist_id"], pt["track_id"], pt["position"], pt["added_at"], pt["track_id"]))
    return {"ok": True, "tracks": len(data["tracks"]), "playlists": len(data["playlists"])}


# ---------- frontend
@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=getattr(exc, "headers", None))


class PlayerFiles(StaticFiles):
    """Serves the player and makes the app's browser re-check it on every start, so updates show up at once."""
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/", PlayerFiles(directory=FRONTEND, html=True), name="frontend")

try:
    clean_temp()
except Exception:
    pass
