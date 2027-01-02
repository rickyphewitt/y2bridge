"""HTTP routes of the web app."""
import ipaddress
import logging
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders

from . import config, library, tags
from .emby import EmbyClient, EmbyError
from .damaged import DamagedFiles
from .fixes import FixedCovers
from .sync import Busy, Job, card_check, run_removal, run_sync
from .y2 import RECORD_DIR, RECORD_PATHS, Y2Client, Y2Error, player_url

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

STATIC = Path(__file__).parent / "static"
MAX_BODY_BYTES = 5 * 1024 * 1024
MAX_COVER_BYTES = 10 * 1024 * 1024
MAX_COVER_REQUEST_BYTES = 11 * 1024 * 1024
MIN_COVER_SIDE = 600
LOCAL_SUFFIXES = (".local", ".lan", ".internal", ".home.arpa")
CONTENT_SECURITY_POLICY = ("default-src 'self'; script-src 'self'; style-src 'self'; "
                           "img-src 'self' https: http:; object-src 'none'; base-uri 'none'; "
                           "form-action 'self'; frame-ancestors 'none'")

settings = config.load()
emby = EmbyClient(settings.emby_url, settings.emby_api_key)
fixed_covers = FixedCovers(settings.data_dir)
damaged_files = DamagedFiles(settings.data_dir)
job = Job()
app = FastAPI(title="y2bridge", docs_url=None, redoc_url=None, openapi_url=None)

_songs: dict[str, library.Song] = {}
_songs_lock = threading.Lock()
_server_id = ""


def songs(reload: bool = False) -> dict[str, library.Song]:
    with _songs_lock:
        if reload:
            found = emby.songs()
            _songs.clear()
            _songs.update({s.id: s for s in found})
        return dict(_songs)


def pick(ids: list[str]) -> list[library.Song]:
    known = songs()
    if not ids:
        raise HTTPException(400, "No songs given")
    if any(i not in known for i in ids):
        raise HTTPException(404, "Some songs are no longer in Emby. Reload the library.")
    return [known[i] for i in ids]


def player(x_y2_url: str = Header("")) -> Y2Client:
    """The player at the address the page sends with each request."""
    try:
        return Y2Client(player_url(x_y2_url))
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


def album_tracks(album_id: str) -> list[library.Song]:
    tracks = [s for s in songs().values() if s.album_id == album_id]
    if not tracks:
        raise HTTPException(404, "Unknown album")
    return sorted(tracks, key=lambda s: (s.disc or 0, s.track or 0, s.title))


def trusted_host(header: str) -> bool:
    """Whether the name the browser used cannot belong to a stranger.

    A web site can point its own domain at this machine and then talk to the app as if it were the same
    origin. It can do that only with a public domain, so addresses and local names are safe.
    """
    try:
        name = (urlsplit(f"//{header}").hostname or "").rstrip(".")
    except ValueError:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return bool(name) and ("." not in name or name.endswith(LOCAL_SUFFIXES) or name in settings.allowed_hosts)


@app.middleware("http")
async def same_origin(request: Request, call_next):
    if not trusted_host(request.headers.get("host", "")):
        return JSONResponse({"detail": "Unknown host name. Add it to ALLOWED_HOSTS to use it."}, 403)
    # The app has no login, so refuse writes that another web page makes through the user's browser.
    origin = request.headers.get("origin")
    if request.method != "GET" and origin and urlsplit(origin).netloc != request.headers.get("host"):
        return JSONResponse({"detail": "Cross-origin request refused"}, 403)
    return await call_next(request)


@app.middleware("http")
async def limit_request_body(request: Request, call_next):
    limit = (MAX_COVER_REQUEST_BYTES
             if request.method == "POST" and request.url.path == "/api/fix/cover" else MAX_BODY_BYTES)
    length = request.headers.get("content-length")
    if length:
        try:
            if int(length) > limit:
                return JSONResponse({"detail": "Request body too large"}, 413)
        except ValueError:
            pass
    else:
        chunks = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                return JSONResponse({"detail": "Request body too large"}, 413)
            chunks.append(chunk)
        request._body = b"".join(chunks)
    return await call_next(request)


class SecurityHeaders:
    """Adds the browser security headers to every HTTP response of the application it wraps.

    It has to surround the whole application: FastAPI builds the 500 for an unhandled error outside every
    middleware registered on it, so a registered middleware never sees that response.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Frame-Options"] = "DENY"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Referrer-Policy"] = "no-referrer"
                if headers.get("content-type", "").partition(";")[0].strip().lower() == "text/html":
                    headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
            await send(message)

        await self.app(scope, receive, send_with_headers)


@app.exception_handler(EmbyError)
@app.exception_handler(Y2Error)
@app.exception_handler(tags.TagError)
def upstream_error(_request: Request, error: Exception):
    return JSONResponse({"detail": str(error)}, 502)


@app.exception_handler(Busy)
def busy(_request: Request, error: Busy):
    return JSONResponse({"detail": str(error)}, 409)


class Ids(BaseModel):
    ids: list[str]


class Paths(BaseModel):
    paths: list[str]


class Link(BaseModel):
    path: str
    id: str


class Links(BaseModel):
    links: list[Link]


class Fix(BaseModel):
    ids: list[str]
    values: dict[str, str] = {}
    cover_url: str | None = None


class Match(BaseModel):
    provider_ids: dict[str, str]


@app.get("/api/library")
def get_library(x_y2_url: str = Header("")):
    known = songs()
    device_error = None
    record, files = {}, set()
    try:
        y2 = player(x_y2_url)
        y2.check()
        files = y2.files(RECORD_DIR)
        record = library.on_card_paths(y2.read_record(), files, card_check(y2))
    except HTTPException as error:
        device_error = error.detail
    except Y2Error as error:
        device_error = str(error)
    on_device = library.sent_songs(record, files)
    damaged = damaged_files.current(known)
    listed = [{
        "id": s.id, "title": s.title, "artist": s.album_artist, "album": s.album, "album_id": s.album_id,
        "track": s.track, "disc": s.disc, "missing": s.missing, "artist_id": s.artist_id,
        "duration": s.duration, "genre": s.genre, "year": s.year, "size": s.size,
        # Empty without a picture. It changes with the song or its cover, so the browser can cache by it.
        "art": s.source_sig if s.cover_id else "",
        "damaged": s.id in damaged,
        "status": None if device_error else ("on" if s.id in on_device else "off"),
        "outdated": s.id in on_device and all(record[p].get("source") != s.source_sig for p in on_device[s.id]),
    } for s in known.values()]
    return {"songs": listed, "device_error": device_error,
            "emby": {"url": settings.emby_url, "server_id": _server_id}}


@app.post("/api/library/refresh")
def refresh_library():
    global _server_id
    known = songs(reload=True)
    try:
        server_id = emby.server_id()
    except EmbyError:
        server_id = ""
    with _songs_lock:
        _server_id = server_id
    return {"songs": len(known)}


@app.get("/api/card")
def card(y2: Y2Client = Depends(player)):
    y2.check()
    files = y2.files(RECORD_DIR) - RECORD_PATHS
    record = library.on_card_paths(y2.read_record(), files, card_check(y2))
    return {"files": library.card_files(record, files, list(songs().values()))}


@app.post("/api/match")
def match(body: Links, y2: Y2Client = Depends(player)):
    """Records hand-copied files as songs already on the player, so they are not sent again."""
    if job.state["running"]:
        raise Busy("Wait for the sync to finish")
    if not body.links:
        raise HTTPException(400, "Nothing to match")
    chosen = {s.id: s for s in pick([link.id for link in body.links])}
    y2.check()
    files = y2.files(RECORD_DIR)
    record = library.on_card_paths(y2.read_record(), files, card_check(y2))
    for link in body.links:
        if link.path not in files or not library.is_audio(link.path):
            raise HTTPException(400, f"Not a music file on the player: {link.path}")
        library.forget(record, link.path)  # The user's choice replaces an entry under another spelling.
        record[link.path] = {
            "kind": "song", "id": link.id, "size": y2.size(link.path), "format": link.path.rsplit(".", 1)[-1],
            "sent": int(time.time()), "source": chosen[link.id].source_sig, "matched": True,
        }
    y2.write_record(record)
    return {"matched": len(body.links)}


@app.get("/api/damaged")
def damaged():
    entries = damaged_files.current(songs()).values()
    return {"files": sorted(entries, key=lambda e: (e["artist"], e["album"], e["track"] or 0, e["title"]))}


@app.get("/api/space")
def space(y2: Y2Client = Depends(player)):
    y2.check()
    return {"used": y2.used_bytes(y2.read_record())}


def plan(ids: list[str], y2: Y2Client) -> list[library.Upload]:
    return plan_send(ids, y2)[0]


def plan_send(ids: list[str], y2: Y2Client) -> tuple[list[library.Upload], list[str]]:
    """The uploads for these songs, and the old copies the user has to remove before the rest can be sent."""
    # Read Emby again, so that edits made there since the page loaded are sent.
    songs(reload=True)
    selected = pick(ids)
    y2.check()
    record = y2.read_record()
    files, folders = y2.walk(RECORD_DIR)
    known = songs()
    targets = library.on_card_spelling(library.target_paths(list(known.values())), folders)
    proves = card_check(y2)
    uploads = library.plan_uploads(selected, targets, record, files, proves, known)
    return uploads, library.old_copies(selected, library.on_card_paths(record, files, proves), files)


@app.post("/api/sync/preview")
def preview(body: Ids, y2: Y2Client = Depends(player)):
    uploads, old_copies = plan_send(body.ids, y2)
    damaged = damaged_files.current(songs())
    return {
        "add": [{"damaged": u.song.id in damaged, "path": u.path, "transcode": library.needs_transcode(u.song),
                 "from": u.song.extension, "to": u.path.rsplit(".", 1)[-1],
                 "missing": u.song.missing, "takes_over": u.takes_over} for u in uploads],
        "remove": [p for u in uploads for p in u.replaces],
        "notes": [f"Remove the old copy at {p} on the SD card page to send the new one" for p in old_copies],
        "bytes": sum(library.estimated_size(u.song) for u in uploads),
    }


@app.post("/api/sync")
def sync(body: Ids, y2: Y2Client = Depends(player)):
    uploads = plan(body.ids, y2)
    job.start(len(uploads), lambda state: run_sync(state, uploads, emby, y2, fixed_covers, damaged_files))
    return {"total": len(uploads)}


@app.post("/api/remove/preview")
def remove_preview(body: Ids, y2: Y2Client = Depends(player)):
    pick(body.ids)
    y2.check()
    files = y2.files(RECORD_DIR)
    proves = card_check(y2)
    record = library.on_card_paths(y2.read_record(), files, proves)
    on_device = library.sent_songs(record, files)
    # Only files that still hold what was sent are offered for removal. A path the card spells differently is
    # never offered: the card would answer for it, but that file is not the app's to delete.
    sent = (p for i in body.ids for p in on_device.get(i, []))
    return {"paths": sorted(p for p in sent if p in files and proves(p, p, record[p]))}


@app.post("/api/remove")
def remove(body: Paths, y2: Y2Client = Depends(player)):
    if any(path in RECORD_PATHS for path in body.paths):
        raise HTTPException(400, "The app's record cannot be removed")
    y2.check()
    files = y2.files(RECORD_DIR) - RECORD_PATHS
    unknown = [p for p in body.paths if p not in files]
    if unknown:
        raise HTTPException(400, f"Not a file on the SD card: {unknown[0]}")
    job.start(len(body.paths), lambda state: run_removal(state, body.paths, y2))
    return {"total": len(body.paths)}


@app.get("/api/job")
def job_state():
    return job.state


@app.get("/api/albums/{album_id:path}/info")
def album_info(album_id: str):
    """What Emby lacks for one album."""
    tracks = album_tracks(album_id)
    cover_id = next((s.cover_id for s in tracks if s.cover_id), None)
    picture = emby.cover(cover_id, 4000) if cover_id else None
    size = tags.jpeg_or_png_size(picture) if picture else None
    small = ["cover of at least 600x600"] if size and min(size) < MIN_COVER_SIDE else []
    result = [{"id": s.id, "title": s.title, "missing": s.missing + small} for s in tracks]
    return {"songs": result, "cover_size": size, "has_cover": picture is not None}


@app.get("/api/albums/{album_id:path}/cover")
def album_cover(album_id: str, size: int = Query(300, ge=32, le=600), v: str = ""):
    cover_id = next((s.cover_id for s in album_tracks(album_id) if s.cover_id), None)
    data = emby.cover(cover_id, size) if cover_id else None
    if not data:
        raise HTTPException(404, "No cover")
    # Only an address that names a version may be kept, or a fixed cover would not show.
    cache = "private, max-age=86400" if v else "no-cache"
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": cache})


@app.get("/api/albums/{album_id:path}/search")
def album_search(album_id: str):
    first = album_tracks(album_id)[0]
    return {"matches": emby.search_album(album_id, first.album, first.album_artist), "covers": covers_for(album_id)}


def covers_for(album_id: str) -> list[dict]:
    try:
        return emby.remote_covers(album_id)[:24]
    except EmbyError:
        return []


@app.post("/api/albums/{album_id:path}/match")
def album_match(album_id: str, body: Match):
    """Links the album to the chosen online entry, which is what lets Emby find its covers."""
    album_tracks(album_id)
    ids = {k: v for k, v in body.provider_ids.items() if k.startswith("MusicBrainz")}
    if not ids:
        raise HTTPException(400, "The match has no MusicBrainz id")
    emby.set_provider_ids(album_id, ids)
    return {"covers": covers_for(album_id)}


def checked_values(values: dict[str, str], count: int) -> dict[str, str]:
    cleaned = {k: v.strip() for k, v in values.items() if v.strip()}
    unknown = set(cleaned) - set(tags.FIELDS)
    if unknown:
        raise HTTPException(400, f"Unknown field: {unknown.pop()}")
    for name in ("track", "disc", "year"):
        if name in cleaned and not (cleaned[name].isdecimal() and len(cleaned[name]) <= 4):
            raise HTTPException(400, f"{name} must be a number")
    if count > 1 and ("title" in cleaned or "track" in cleaned):
        raise HTTPException(400, "Title and track number can only be set for one song at a time")
    return cleaned


def apply_fix(chosen: list[library.Song], values: dict[str, str], set_cover=None) -> dict:
    """Saves the approved values, and a cover when `set_cover(item_id)` is given, in Emby."""
    failures, saved = [], []
    for song in chosen:
        try:
            if values:
                emby.update_item(song.id, values)
            saved.append(song)
        except (EmbyError, ValueError) as error:
            failures.append({"item": song.title, "error": str(error)})
    if set_cover and saved:
        # A new album name moves songs to another album, so look up where they are now.
        known = songs(reload=True)
        targets: dict[str, list[library.Song]] = {}
        for song in saved:
            now = known.get(song.id, song)
            targets.setdefault(now.album_id if now.album_id.isdigit() else now.id, []).append(now)
        for item_id, group in targets.items():
            try:
                set_cover(item_id)
                fixed_covers.add([s.id for s in group])
            except (EmbyError, OSError) as error:
                failures += [{"item": s.title, "error": str(error)} for s in group]
                saved = [s for s in saved if s.id not in {g.id for g in group}]
    songs(reload=True)
    return {"changed": len(saved), "failures": failures}


@app.post("/api/fix")
def fix(body: Fix):
    chosen = pick(body.ids)
    values = checked_values(body.values, len(chosen))
    set_cover = None
    if body.cover_url:
        album_ids = {song.album_id for song in chosen}
        allowed_urls = {cover.get("url") for album_id in album_ids for cover in emby.remote_covers(album_id)
                        if isinstance(cover, dict)}
        if body.cover_url not in allowed_urls:
            raise HTTPException(400, "Pick a cover from the list")
        set_cover = lambda item_id: emby.use_remote_cover(item_id, body.cover_url)
    if not values and not set_cover:
        raise HTTPException(400, "Nothing to change")
    return apply_fix(chosen, values, set_cover)


@app.post("/api/fix/cover")
async def upload_cover(request: Request):
    ids = request.query_params.getlist("id")
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_COVER_BYTES:
            raise HTTPException(413, "The picture is larger than 10 MB")

    def work():
        picture = bytes(data)
        mime = tags.image_mime(picture)
        return apply_fix(pick(ids), {}, lambda item_id: emby.set_cover(item_id, picture, mime))

    return await run_in_threadpool(work)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
# Wrapped last, after every route is registered on the FastAPI object. The server runs the wrapper.
app = SecurityHeaders(app)
