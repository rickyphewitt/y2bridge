"""Stand-ins shared by the tests: songs, small audio files and a local player."""
import http.server
import json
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


class FakeY2:
    """Serves the routes of Classy's web server from a temporary folder, including its recursive delete."""

    def __init__(self, root: Path):
        self.root = root
        self.requests: list[str] = []
        self.full = False
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body=b"OK"):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def handle_route(self):
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                route = f"{self.command} {url.path}"
                fake.requests.append(route)
                if route == "GET /api/list":
                    folder = fake.path(query["dir"])
                    entries = sorted(folder.iterdir()) if folder.is_dir() else []
                    listing = [{"name": e.name, "isDir": e.is_dir()} for e in entries]
                    return self.reply(200, json.dumps(listing).encode())
                if route in ("GET /api/download", "GET /api/file"):
                    target = fake.path(query["path"])
                    return self.reply(200, target.read_bytes()) if target.is_file() else self.reply(404)
                if route == "POST /api/upload":
                    if fake.full:
                        # Like the player: answer at once, leave the body unread and hang up.
                        self.close_connection = True
                        return self.reply(400, b"Bad Request: write failed: ENOSPC (No space left on device)")
                    folder = fake.path(query["dir"])
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / query["name"]).write_bytes(self.rfile.read(int(self.headers["Content-Length"])))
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
        return self.root / web_path.removeprefix("SD Card").lstrip("/")

    def files(self) -> list[str]:
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file())

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
