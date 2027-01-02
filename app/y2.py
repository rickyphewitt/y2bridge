"""Client for the Classy web server on the player."""
import http.client
import ipaddress
import json
import logging
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit

from .library import MUSIC_ROOT, in_music

RECORD_DIR = "SD Card"
RECORD_NAME = "y2bridge-record.json"
RECORD_PATH = f"{RECORD_DIR}/{RECORD_NAME}"
# The name used before the project was renamed. It is read, then replaced at the next write.
OLD_RECORD_PATH = f"{RECORD_DIR}/classyipod-record.json"
RECORD_PATHS = {RECORD_PATH, OLD_RECORD_PATH}
UNREACHABLE = ("Cannot reach the Y2. On the player turn on Settings > Connectivity > Web Server, "
               "and check that the SD card is in.")
NOT_CLASSY = "This address is not a Y2 running Classy"
log = logging.getLogger("y2bridge")


class Y2Error(Exception):
    pass


class Y2Full(Y2Error):
    """The SD card has no room, so further uploads would fail too."""


class WriteRefused(Y2Error):
    """The player could not put the file `path` on the card. `reply` is what it said."""

    def __init__(self, message: str, path: str, reply: str):
        super().__init__(message)
        self.path = path
        self.reply = reply
        self.create_failure = ""  # Why the folders above `path` could not be made beforehand, if they were tried.


class FolderNotCreated(WriteRefused):
    """The folder for the file could not be made."""


class FileNotWritten(WriteRefused):
    """The file could not be put in place."""


class ParentsNotCreated(FileNotWritten):
    """The file could not be put in place because the folders above it could not be made."""


class PathBlocked(Y2Error):
    """A file has the name of a folder that is needed."""

    def __init__(self, path: str, name: str):
        super().__init__(f"A file named {name} is in the way of the folder {path}")


# The player's own words for the uploads it refuses.
WRITE_REFUSALS = {
    "Could not create the folder": FolderNotCreated,
    "Could not replace file": FileNotWritten,
    "Could not create parent directories": ParentsNotCreated,
}


def player_url(text: str) -> str:
    """The address typed by the user, accepted only when it is a machine on the local network.

    The server connects wherever this points, so anything but a private address is refused. The returned
    address holds the number that was checked, so a name cannot resolve differently later.
    """
    text = text.strip()
    try:
        parts = urlsplit(text if "//" in text else f"//{text}", scheme="http")
        port = parts.port or 8080
        if parts.scheme != "http" or not parts.hostname or parts.username or parts.path not in ("", "/"):
            raise ValueError
        address = ipaddress.ip_address(socket.getaddrinfo(parts.hostname, port, socket.AF_INET)[0][4][0])
    except (ValueError, OSError) as error:
        raise ValueError("Enter the address on the Y2 Web Server screen, like 192.168.1.50:8080") from error
    if not address.is_private or address.is_loopback or address.is_link_local or address.is_unspecified:
        raise ValueError("The Y2 must be on your home network")
    return f"http://{address}:{port}"


class Y2Client:
    def __init__(self, url: str, timeout: float = 120):
        parts = urlsplit(url)
        self._host, self._port = parts.hostname, parts.port or 8080
        self._timeout = timeout

    def _request(self, method: str, path: str, body=None, length: int = 0) -> tuple[int, bytes]:
        connection = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        try:
            headers = {"Content-Length": str(length), "Connection": "close"}
            try:
                connection.request(method, path, body=body, headers=headers)
            except ConnectionError:
                # The player answers a failed upload and hangs up without reading the rest, so its
                # reason is still waiting to be read. With no connection at all this raises again below.
                if connection.sock is None:
                    raise
            response = connection.getresponse()
            return response.status, response.read()
        except (OSError, http.client.HTTPException) as error:
            raise Y2Error(UNREACHABLE) from error
        finally:
            connection.close()

    def _checked(self, method: str, path: str, body=None, length: int = 0, writing: str = "") -> bytes:
        """The reply to a request that must succeed. `writing` is the card path of an upload."""
        status, data = self._request(method, path, body, length)
        if status != 200:
            if b"ENOSPC" in data:
                raise Y2Full("The SD card on the Y2 is full. Remove some files, then retry.")
            text = data[:200].decode(errors="replace")
            message = f"The Y2 refused the request ({status}): {text}"
            reply = text.removeprefix("Bad Request: ")
            if writing and reply in WRITE_REFUSALS:
                raise WRITE_REFUSALS[reply](message, writing, reply)
            raise Y2Error(message)
        return data

    def list(self, folder: str) -> list[dict]:
        try:
            return json.loads(self._checked("GET", f"/api/list?dir={quote(folder, safe='')}"))
        except ValueError as error:
            raise Y2Error("The Y2 sent a folder list that cannot be read") from error

    def files(self, folder: str = MUSIC_ROOT) -> set[str]:
        """Every file below `folder`."""
        return self.walk(folder)[0]

    def walk(self, folder: str = MUSIC_ROOT) -> tuple[set[str], set[str]]:
        """Every file and every folder below `folder`, read in one pass."""
        found: set[str] = set()
        folders: set[str] = set()
        pending = [folder]
        while pending:
            current = pending.pop()
            for entry in self.list(current):
                path = f"{current}/{entry['name']}"
                if entry["isDir"]:
                    pending.append(path)
                    folders.add(path)
                else:
                    found.add(path)
        return found, folders

    @contextmanager
    def _file(self, path: str) -> Iterator[tuple[int, http.client.HTTPResponse]]:
        """A file's length and its content, unread. Leaving closes the connection, whatever was not read."""
        connection = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        response = None
        try:
            connection.request("GET", f"/api/file?path={quote(path, safe='')}", headers={"Connection": "close"})
            response = connection.getresponse()
            if response.status != 200:
                raise Y2Error(f"Cannot read {path} on the Y2 ({response.status})")
            yield int(response.getheader("Content-Length", "0")), response
        except (OSError, http.client.HTTPException, ValueError) as error:
            raise Y2Error(UNREACHABLE) from error
        finally:
            # The response owns the socket once the player has said it will close the connection.
            if response:
                response.close()
            connection.close()

    def size(self, path: str) -> int:
        """A file's length. The player has no call for this, so ask for the file and read only the headers."""
        with self._file(path) as (length, _):
            return length

    def read_start(self, path: str, size: int, count: int) -> bytes | None:
        """The first `count` bytes of a file that is `size` bytes long, or None if its length differs."""
        with self._file(path) as (length, response):
            if length != size:
                return None
            wanted = min(count, length)
            data = response.read(wanted) if wanted else b""
            if len(data) != wanted:
                raise Y2Error(UNREACHABLE)
            return data

    def used_bytes(self, record: dict) -> int:
        """The total size of every file on the SD card. Sizes of files this app sent come from the record."""
        return sum(record[p]["size"] if "size" in record.get(p, {}) else self.size(p)
                   for p in self.files(RECORD_DIR))

    def check(self) -> None:
        """Fails when the address does not answer like Classy's folder-list route."""
        try:
            entries = self.list(RECORD_DIR)
        except Y2Error as error:
            if str(error) == "The Y2 sent a folder list that cannot be read":
                raise Y2Error(NOT_CLASSY) from error
            raise
        if not isinstance(entries, list) or any(
                not isinstance(entry, dict)
                or not isinstance(entry.get("name"), str)
                or not isinstance(entry.get("isDir"), bool)
                for entry in entries):
            raise Y2Error(NOT_CLASSY)

    def upload(self, path: str, source: Path | bytes) -> None:
        folder, name = path.rsplit("/", 1)
        url = f"/api/upload?dir={quote(folder, safe='')}&name={quote(name, safe='')}"
        if isinstance(source, bytes):
            self._checked("POST", url, source, len(source), writing=path)
        else:
            with source.open("rb") as stream:
                self._checked("POST", url, stream, source.stat().st_size, writing=path)

    def create_folder(self, parent: str, name: str) -> None:
        """Makes one folder. The player also accepts a folder that is already there."""
        self._checked("POST", f"/api/create?dir={quote(parent, safe='')}&name={quote(name, safe='')}")

    def delete_file(self, path: str) -> None:
        self._checked("POST", f"/api/delete?path={quote(path, safe='')}")

    def prune(self, path: str) -> None:
        """Removes the folders above a deleted file that are now empty."""
        folder = path.rsplit("/", 1)[0]
        # The player deletes folders recursively, so each one is listed right before its removal.
        while in_music(folder) and not self.list(folder):
            self.delete_file(folder)
            folder = folder.rsplit("/", 1)[0]

    def read_record(self) -> dict:
        for path in (RECORD_PATH, OLD_RECORD_PATH):
            status, data = self._request("GET", f"/api/download?path={quote(path, safe='')}")
            if status == 404:
                continue
            if status != 200:
                raise Y2Error(f"Cannot read the record on the Y2 ({status})")
            try:
                files = json.loads(data)["files"]
                if not isinstance(files, dict):
                    raise ValueError
            except (ValueError, KeyError, TypeError) as error:
                raise Y2Error(f"{path} is damaged. Delete it to start over.") from error
            clean = {}
            skipped = 0
            for file_path, entry in files.items():
                if not isinstance(entry, dict) or (entry.get("kind") == "song"
                                                   and not isinstance(entry.get("id"), str)):
                    skipped += 1
                    continue
                clean[file_path] = entry
            if skipped:
                log.warning("Skipped %d invalid entries in the Y2 record", skipped)
            return clean
        return {}

    def write_record(self, files: dict) -> None:
        self.upload(RECORD_PATH, json.dumps({"version": 1, "files": files}).encode())
        if any(entry["name"] == OLD_RECORD_PATH.rsplit("/", 1)[1] for entry in self.list(RECORD_DIR)):
            self.delete_file(OLD_RECORD_PATH)
