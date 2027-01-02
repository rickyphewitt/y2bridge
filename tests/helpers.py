"""Stand-ins shared by the tests: HTTP requests, songs, audio files and a local player."""
import asyncio
import http.server
import json
import select
import shutil
import struct
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from app.library import Song

# One silent MPEG-1 layer III frame: 128 kbps, 44.1 kHz.
MP3_FRAME = b"\xff\xfb\x90\x64" + b"\x00" * 413
# The smallest useful JPEG header: it declares a picture 800 wide and 600 high.
JPEG = b"\xff\xd8\xff\xc0\x00\x11\x08" + struct.pack(">HH", 600, 800) + b"\x03" + b"\x00" * 9 + b"\xff\xd9"


def make_song(**changes) -> Song:
    values = dict(id="1", title="Title", artist="Artist", album_artist="Artist", album="Album",
                  album_id="a1", track=1, disc=None, year=2000, genre="Rock", path="/music/one.mp3",
                  container="mp3", codec="mp3", bitrate=192_000, size=1000, duration=10.0, source_sig="s1")
    return Song(**{**values, **changes})


def write_mp3(path: Path, frames: int = 40) -> Path:
    path.write_bytes(MP3_FRAME * frames)
    return path


def write_flac(path: Path) -> Path:
    """A FLAC file with only its stream information block."""
    rate_channels_bits_samples = (44100 << 44) | (1 << 41) | (15 << 36) | 44100
    info = struct.pack(">HH", 4096, 4096) + b"\x00" * 6 + rate_channels_bits_samples.to_bytes(8, "big") + b"\x00" * 16
    path.write_bytes(b"fLaC" + b"\x80\x00\x00\x22" + info)
    return path


def asgi_request(application, target: str, method: str = "GET", body: bytes = b"",
                 headers: dict[str, str] | None = None, include_content_length: bool = True) -> dict:
    """Makes one HTTP request directly to an ASGI application."""
    async def exchange():
        parts = urlsplit(target)
        request_headers = {"host": "localhost", **(headers or {})}
        if include_content_length:
            request_headers.setdefault("content-length", str(len(body)))
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": method, "scheme": "http",
            "path": parts.path, "raw_path": parts.path.encode(), "query_string": parts.query.encode(),
            "headers": [(name.lower().encode(), value.encode()) for name, value in request_headers.items()],
            "client": ("127.0.0.1", 12345), "server": ("localhost", 80), "root_path": "",
        }
        received = False
        messages = []

        async def receive():
            nonlocal received
            if received:
                return {"type": "http.disconnect"}
            received = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            messages.append(message)

        await application(scope, receive, send)
        return messages

    messages = asyncio.run(exchange())
    start = next(message for message in messages if message["type"] == "http.response.start")
    response_headers = {name.decode().lower(): value.decode() for name, value in start["headers"]}
    response_body = b"".join(message.get("body", b"") for message in messages
                             if message["type"] == "http.response.body")
    return {"status": start["status"], "headers": response_headers, "body": response_body}


class FakeY2:
    """Serves the routes of Classy's web server from a temporary folder, including its recursive delete."""

    def __init__(self, root: Path):
        self.root = root
        self.requests: list[str] = []
        self.full = False
        self.list_response = None
        self.case_insensitive = False  # Names match ignoring case, as on a FAT card.
        self.mkdirs_fails = False  # An upload cannot make a folder that is not there yet.
        self.replace_fails = None  # The one path whose upload cannot be put in place.
        self.replace_reply = "Could not replace file"  # What is said about that upload.
        self.create_route = False
        self.file_reads: list[tuple[str, int]] = []  # Path and bytes taken by each GET /api/file.
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body=b"OK"):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def send_file(self, web_path):
                """Sends the first 64 KiB, and the rest only to a client that stays connected for it."""
                data = fake.path(web_path).read_bytes()
                start = data[:65_536]
                number = len(fake.file_reads)
                fake.file_reads.append((web_path, len(start)))
                self.close_connection = True
                try:
                    self.send_response(200)
                    self.send_header("Connection", "close")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(start)
                    # The client sends nothing more, so its socket turns readable only when it hangs up.
                    if len(data) > len(start) and not select.select([self.connection], [], [], 1)[0]:
                        fake.file_reads[number] = (web_path, len(data))
                        self.wfile.write(data[len(start):])
                except ConnectionError:
                    pass

            def handle_route(self):
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                route = f"{self.command} {url.path}"
                fake.requests.append(route)
                if route == "GET /api/list":
                    if fake.list_response is not None:
                        return self.reply(200, json.dumps(fake.list_response).encode())
                    folder = fake.path(query["dir"])
                    entries = sorted(folder.iterdir()) if folder.is_dir() else []
                    listing = [{"name": e.name, "isDir": e.is_dir()} for e in entries]
                    return self.reply(200, json.dumps(listing).encode())
                if route == "GET /api/file" and fake.path(query["path"]).is_file():
                    return self.send_file(query["path"])
                if route in ("GET /api/download", "GET /api/file"):
                    target = fake.path(query["path"])
                    return self.reply(200, target.read_bytes()) if target.is_file() else self.reply(404)
                if route == "POST /api/create" and fake.create_route:
                    folder = fake.path(f"{query['dir']}/{query['name']}")
                    if folder.is_file():
                        return self.reply(400, b"Bad Request: Could not create the folder")
                    folder.mkdir(parents=True, exist_ok=True)
                    return self.reply(200)
                if route == "POST /api/upload":
                    if fake.mkdirs_fails and not fake.path(query["dir"]).is_dir():
                        # Like the player: answer at once, leave the body unread and hang up.
                        self.close_connection = True
                        return self.reply(400, b"Bad Request: Could not create the folder")
                    if fake.replace_fails == f"{query['dir']}/{query['name']}":
                        self.rfile.read(int(self.headers["Content-Length"]))
                        return self.reply(400, f"Bad Request: {fake.replace_reply}".encode())
                    if fake.full:
                        # Like the player: answer at once, leave the body unread and hang up.
                        self.close_connection = True
                        return self.reply(400, b"Bad Request: write failed: ENOSPC (No space left on device)")
                    folder = fake.path(query["dir"])
                    folder.mkdir(parents=True, exist_ok=True)
                    fake.path(f"{query['dir']}/{query['name']}").write_bytes(self.rfile.read(int(self.headers["Content-Length"])))
                    return self.reply(200)
                if route == "POST /api/delete":
                    target = fake.path(query["path"])
                    shutil.rmtree(target) if target.is_dir() else target.unlink(missing_ok=True)
                    return self.reply(200)
                return self.reply(404)

            do_GET = do_POST = handle_route

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self._server.server_port}"

    def path(self, web_path: str) -> Path:
        relative = web_path.removeprefix("SD Card").lstrip("/")
        if not self.case_insensitive:
            return self.root / relative
        found = self.root
        for name in Path(relative).parts:
            entries = found.iterdir() if found.is_dir() else []
            found = next((e for e in entries if e.name.casefold() == name.casefold()), found / name)
        return found

    def files(self) -> list[str]:
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file())

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
