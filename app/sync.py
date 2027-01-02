"""Sends and removes files on the player, one at a time, keeping the record on the SD card current."""
import io
import logging
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path

import mutagen

from . import mp3, tags
from .damaged import DamagedFiles
from .emby import EmbyClient
from .fixes import FixedCovers
from .library import (MAX_FILE_BYTES, Claim, Proves, Song, Upload, blocking_file, fingerprint, folders_above, forget,
                      listed_as, matches_card, may_be_taken_over, needs_transcode, on_card_paths, with_id)
from .y2 import (RECORD_DIR, RECORD_PATHS, FileNotWritten, FolderNotCreated, ParentsNotCreated, PathBlocked,
                 WriteRefused, Y2Client, Y2Error, Y2Full)

log = logging.getLogger("y2bridge")


class Busy(Exception):
    pass


class Job:
    """At most one background sync or removal at a time, with progress for the page."""

    def __init__(self):
        self._lock = threading.Lock()
        self.state = {"running": False, "done": 0, "total": 0, "current": "", "failures": [], "unsent": []}

    def start(self, total: int, work) -> None:
        with self._lock:
            if self.state["running"]:
                raise Busy("A sync is already running")
            self.state = {"running": True, "done": 0, "total": total, "current": "", "failures": [], "unsent": []}

        def run():
            try:
                work(self.state)
            except Exception as error:
                log.exception("Job stopped")
                self.state["failures"].append(_failure(self.state["current"], error))
            finally:
                self.state["running"] = False
                self.state["current"] = ""

        threading.Thread(target=run, daemon=True).start()


class SourceDamaged(Exception):
    """The source file plays for less time than it says it lasts."""

    def __init__(self, plays: float, expected: float):
        super().__init__(f"The source file is damaged: only {plays:.0f}s of {expected:.0f}s play. Rip it again.")
        self.plays = plays


class NotOurs(Exception):
    """The file about to be written over is not the one the app sent."""

    def __init__(self, path: str):
        super().__init__(f"Left alone: {path} is not the copy y2bridge sent")


def card_check(y2: Y2Client, content: bool = True) -> Proves:
    """Checks record entries against the files on this player, by length alone without `content`."""
    def proves(recorded: str, listed: str, entry: dict) -> Claim:
        claim = matches_card(entry, recorded, listed, y2.read_start, content)
        results = {Claim.OURS: "matches the record" if content else "has the recorded size", Claim.HELD: "matches only by size and by name ignoring case",
                   Claim.FOREIGN: "does not match the record"}
        log.debug("Checked %s: %s", listed, results[claim])
        return claim

    return proves


# What the page acts on. Any other error is of kind "failed"; a song left out of the job is "skipped".
FAILURE_KINDS = (
    (Y2Full, "card_full"),
    (FolderNotCreated, "folder_not_created"),
    (FileNotWritten, "file_not_written"),
    (PathBlocked, "path_blocked"),
    (SourceDamaged, "source_damaged"),
)


def _write_failure(error: WriteRefused, upload: Upload | None) -> str:
    """What to tell the user. The player refuses writes to folders of the artist it is playing.

    Only a refused song gets the advice to stop playback, not a cover or the record.
    """
    if upload is None or error.path != upload.path:
        return f"The Y2 could not write {error.path}. Y2 said: {error.reply}"
    failed = (f"create the folder {error.path.rsplit('/', 1)[0]}" if isinstance(error, FolderNotCreated)
              else f"write {error.path}")
    return (f"The Y2 could not {failed}. If the Y2 is playing music by {upload.song.album_artist}, stop playback, "
            f"then press Retry failed. Y2 said: {error.reply}")


def _failure(item: str, error: Exception, upload: Upload | None = None) -> dict:
    """One entry of a job's failures. `upload` is the song being sent, if there is one."""
    kind = next((name for type_, name in FAILURE_KINDS if isinstance(error, type_)), "failed")
    message = _write_failure(error, upload) if isinstance(error, WriteRefused) else str(error)
    return {"item": item, "error": message, "kind": kind}


def _left_alone(item: str, path: str) -> dict:
    """The job's report of a file it did not touch, while the rest of the item went ahead."""
    return {"item": item, "error": str(NotOurs(path)), "kind": "left_alone"}


def _in_the_way(path: str, record: dict, files: set[str], proves: Proves, takeover: bool) -> str | None:
    """The card file `path` names, if it must not be written over. An entry that fails the check is forgotten."""
    there = listed_as(path, files)
    if not there:
        return None
    if there in record and proves(there, there, record[there]):
        return there if takeover and not may_be_taken_over(record[there]) else None
    record.pop(there, None)
    return there


def _transcode(song: Song, file: Path, emby: EmbyClient) -> None:
    """Transcodes a song and checks that all of it arrived.

    A connection that drops cuts the file at a different place each time, a damaged source at the same one.
    So a short result is made a second time before the source is blamed.
    """
    lengths = []
    for _ in range(2):
        emby.transcode(song, file)
        lengths.append(mp3.finish(file))
        if not song.duration or lengths[-1] >= song.duration - max(3, song.duration * 0.02):
            return
    if lengths[0] > 0 and abs(lengths[0] - lengths[1]) < 1:
        raise SourceDamaged(lengths[1], song.duration)
    raise ValueError(f"Emby returned a cut off file: {lengths[1]:.0f}s of {song.duration:.0f}s, "
                     f"{file.stat().st_size / 1e6:.1f} MB")


def _cover(song: Song, emby: EmbyClient) -> bytes | None:
    return emby.cover(song.cover_id) if song.cover_id else None


def _prepare(song: Song, file: Path, emby: EmbyClient, covers: FixedCovers) -> None:
    """Fetches the song from Emby and gives the copy the values Emby holds."""
    if needs_transcode(song):
        _transcode(song, file, emby)
        tags.write(file, "mp3", song.tag_values, _cover(song, emby))
        return
    emby.download(song.id, file)
    if file.stat().st_size != song.size:
        raise ValueError(f"Emby returned a cut off file: {file.stat().st_size} of {song.size} bytes")
    # An unchanged song is sent byte for byte, so write only what the file lacks.
    try:
        stored, _ = tags.read(file, song.extension)
        stem = song.path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        values = tags.differences(stored, song.tag_values, stem)
        cover = _cover(song, emby) if song.id in covers else None
        if values or cover:
            tags.write(file, song.extension, values, cover)
    except (tags.TagError, mutagen.MutagenError) as error:
        log.warning("Sending %s as it is, its tags cannot be written: %s", song.path, error)


def _make_folders(path: str, y2: Y2Client, folders: set[str]) -> str:
    """Creates the missing folders above `path` one at a time. `folders` are those already on the card.

    Returns what went wrong, or an empty string.
    """
    for folder in folders_above(path):
        if folder in folders:
            continue
        try:
            y2.create_folder(*folder.rsplit("/", 1))
        except Y2Error as error:
            return f"Creating {folder} failed: {str(error).rstrip('.')}."  # Nothing below it can be made.
    return ""


def _upload(path: str, file: Path, y2: Y2Client, folders: set[str]) -> None:
    """Uploads a file, making its folders first and trying once more if the player could not."""
    try:
        y2.upload(path, file)
    except (FolderNotCreated, ParentsNotCreated):
        create_failure = _make_folders(path, y2, folders)
        try:
            y2.upload(path, file)
        except WriteRefused as error:
            error.create_failure = create_failure
            raise


def _names_like(folder: str, y2: Y2Client) -> list[str]:
    """The names beside `folder` that the card would treat as the same name."""
    parent, name = folder.rsplit("/", 1)
    try:
        return [entry["name"] for entry in y2.list(parent) if entry["name"].casefold() == name.casefold()]
    except Y2Error:
        return []


def _send(upload: Upload, emby: EmbyClient, y2: Y2Client, covers: FixedCovers, workdir: Path,
          folders: set[str]) -> dict:
    """Puts one song on the player and returns the size and fingerprint of what was sent."""
    file = workdir / "song"
    try:
        _prepare(upload.song, file, emby, covers)
        size = file.stat().st_size
        if size > MAX_FILE_BYTES:
            raise ValueError("The file is larger than the player accepts")
        with file.open("rb") as stream:
            sent = {"size": size, **fingerprint(stream)}
        _upload(upload.path, file, y2, folders)
        return sent
    finally:
        file.unlink(missing_ok=True)


def run_sync(state: dict, uploads: list[Upload], emby: EmbyClient, y2: Y2Client, fixed: FixedCovers,
             damaged: DamagedFiles) -> None:
    # Songs leave this list once recorded, so whatever remains can be retried, also if the job stops early.
    state["unsent"] = [upload.song.id for upload in uploads]
    record = y2.read_record()
    files, folders = y2.walk(RECORD_DIR)
    proves = card_check(y2)
    record = on_card_paths(record, files, proves)
    covered: set[str] = set()
    uncreated: set[str] = set()  # Folders the player could not create during this job.
    with tempfile.TemporaryDirectory() as workdir:
        for upload in uploads:
            song = upload.song
            state["current"] = f"{song.album_artist} - {song.title}"
            folder = upload.path.rsplit("/", 1)[0]
            if folder in uncreated:
                state["failures"].append(
                    {"item": state["current"], "error": f"Skipped: could not create {folder}", "kind": "skipped"})
                state["done"] += 1
                continue
            try:
                blocked = blocking_file(upload.path, files)
                if blocked:
                    raise PathBlocked(*blocked)
                there = _in_the_way(upload.path, record, files, proves, upload.takes_over is not None)
                if there:
                    state["failures"].append(_left_alone(state["current"], there))
                    upload = replace(upload, path=with_id(upload.path, song.id), takes_over=None)
                    there = _in_the_way(upload.path, record, files, proves, False)
                    if there:
                        raise NotOurs(there)
                sent = _send(upload, emby, y2, fixed, Path(workdir), folders)
                _keep(record, upload.path, {
                    "kind": "song", "id": song.id, **sent,
                    "format": upload.path.rsplit(".", 1)[-1], "sent": int(time.time()),
                    "source": song.source_sig,
                })
                files.add(upload.path)
                y2.write_record(record)
                state["unsent"].remove(song.id)
                damaged.remove(song.id)
                for old in upload.replaces:
                    if old.lower() == upload.path.lower():
                        continue  # The song was just written there.
                    if old in files and not (old in record and proves(old, old, record[old])):
                        state["failures"].append(_left_alone(state["current"], old))
                        if record.pop(old, None):
                            y2.write_record(record)
                        continue
                    cover = _delete(old, record, files, y2, proves)
                    if cover:
                        state["failures"].append(_left_alone(state["current"], cover))
                if folder not in covered:
                    cover = _send_folder_cover(folder, song, record, files, emby, y2, proves)
                    if cover:
                        state["failures"].append(_left_alone(state["current"], cover))
                    covered.add(folder)
            except Y2Full as error:
                log.warning("Stopped at %s: %s", song.path, error)
                state["failures"].append(_failure(state["current"], error))
                break
            except SourceDamaged as error:
                log.warning("Damaged file %s: %s", song.path, error)
                damaged.add(song, error.plays)
                state["failures"].append(_failure(state["current"], error))
                state["unsent"].remove(song.id)  # Sending it again cannot work.
            except FolderNotCreated as error:
                refused = error.path.rsplit("/", 1)[0]
                log.warning("Could not create the folder %s. The Y2 said: %s. %sNames like it beside it: %s",
                            refused, error.reply, f"{error.create_failure} " if error.create_failure else "",
                            _names_like(refused, y2))
                uncreated.add(refused)
                state["failures"].append(_failure(state["current"], error, upload))
            except WriteRefused as error:
                log.warning("Could not send %s: %s%s", song.path, error,
                            f". {error.create_failure}" if error.create_failure else "")
                state["failures"].append(_failure(state["current"], error, upload))
            except Exception as error:
                log.warning("Could not send %s: %s", song.path, error)
                state["failures"].append(_failure(state["current"], error))
            state["done"] += 1


def _keep(record: dict, path: str, entry: dict) -> None:
    """Records the file at `path`, dropping entries that name the same file in another spelling."""
    forget(record, path)
    record[path] = entry


def _send_folder_cover(folder: str, song: Song, record: dict, files: set[str],
                       emby: EmbyClient, y2: Y2Client, proves: Proves) -> str | None:
    """Puts the album's cover in `folder`. Returns a cover sent earlier that has changed and was left alone."""
    there = listed_as(f"{folder}/cover.jpg", files)
    if there:
        if record.get(there, {}).get("kind") != "cover":
            return None  # Someone else's picture.
        if not proves(there, there, record[there]):
            del record[there]
            y2.write_record(record)
            return there
    path = there or f"{folder}/cover.jpg"
    cover = _cover(song, emby)
    if cover:
        sent = {"size": len(cover), **fingerprint(io.BytesIO(cover))}
        y2.upload(path, cover)
        _keep(record, path, {"kind": "cover", "id": song.album_id, **sent, "sent": int(time.time())})
        files.add(path)
        y2.write_record(record)
    return None


def _delete(path: str, record: dict, files: set[str], y2: Y2Client, proves: Proves) -> str | None:
    """Deletes a file, and its folder's cover once that is all there is. Returns a changed cover left alone."""
    if not path.startswith(RECORD_DIR + "/") or path in RECORD_PATHS:
        raise ValueError("Only files on the SD card can be removed, and not the app's record")
    if path in files:
        y2.delete_file(path)
        files.discard(path)
        forget(record, path)  # Also an entry that only held this file under another spelling.
    record.pop(path, None)
    y2.write_record(record)
    # Take along the cover this app sent, once no other file is left beside it.
    folder = path.rsplit("/", 1)[0]
    cover = listed_as(f"{folder}/cover.jpg", files)
    if record.get(cover, {}).get("kind") == "cover" and [f for f in files if f.startswith(folder + "/")] == [cover]:
        if proves(cover, cover, record[cover]):
            return _delete(cover, record, files, y2, proves)
        del record[cover]
        y2.write_record(record)
        return cover  # The folder still holds it, so there is nothing to prune.
    y2.prune(path)
    return None


def run_removal(state: dict, paths: list[str], y2: Y2Client, ids: set[str] | None = None) -> None:
    """Deletes `paths`. With `ids`, only a file that still is the app's copy of one of those songs goes."""
    files = y2.files(RECORD_DIR)
    proves = card_check(y2)
    record = on_card_paths(y2.read_record(), files, proves)
    for path in paths:
        state["current"] = path
        try:
            left = None
            if ids is not None and path in files:
                passes = path in record and proves(path, path, record[path])
                if not (passes and record[path].get("kind") == "song" and record[path].get("id") in ids):
                    left = path
                    if not passes and record.pop(path, None):
                        y2.write_record(record)
            if not left:
                left = _delete(path, record, files, y2, proves)
            if left:
                state["failures"].append(_left_alone(path, left))
        except Exception as error:
            log.warning("Could not remove %s: %s", path, error)
            state["failures"].append(_failure(path, error))
        state["done"] += 1
