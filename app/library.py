"""Pure rules: the music model, device paths, transcoding, missing information and sync plans."""
import hashlib
import re
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import BinaryIO

MUSIC_ROOT = "SD Card/Music"
BITRATE_LIMIT = 320_000
MAX_FILE_BYTES = 2**31 - 1
FINGERPRINT_BYTES = 65_536
PLAYABLE = {"mp3", "flac", "wav", "aiff", "aif", "ogg", "oga", "opus", "m4a", "m4b", "mp4", "aac"}
PLAYABLE_CODECS = {"", "mp3", "flac", "vorbis", "opus", "alac", "aac"}
UNKNOWN_ARTIST = "Unknown Artist"
UNKNOWN_ALBUM = "Unknown Album"


@dataclass
class Song:
    id: str
    title: str
    artist: str
    album_artist: str
    album: str
    album_id: str
    track: int | None
    disc: int | None
    year: int | None
    genre: str
    path: str
    container: str
    codec: str
    bitrate: int
    size: int
    duration: float
    source_sig: str = ""
    missing: list[str] = field(default_factory=list)
    # The values Emby holds, without the placeholders used for display.
    tag_values: dict[str, str] = field(default_factory=dict)
    cover_id: str | None = None
    artist_id: str | None = None

    @property
    def extension(self) -> str:
        name = self.path.rsplit("/", 1)[-1]
        return name.rsplit(".", 1)[-1].lower() if "." in name else self.container


@dataclass
class Upload:
    song: Song
    path: str
    replaces: list[str]
    takes_over: str | None = None  # The copy of a song Emby no longer has, which this one is written over.


class Claim(Enum):
    """What a record entry says about a card file.

    Only OURS is true, so asking `if claim` never lets a file be written over or deleted by mistake.
    """
    OURS = "ours"  # The app's copy: it may be written over or deleted.
    HELD = "held"  # The song is on the player, but the file and its entry are left as they are.
    FOREIGN = "foreign"  # Not what the entry describes.

    def __bool__(self) -> bool:
        return self is Claim.OURS


# Reads the start of a card file: path, expected length, number of bytes. None when the length differs.
ReadStart = Callable[[str, int, int], bytes | None]
# What the entry recorded at `recorded` says about the card file `listed`.
Proves = Callable[[str, str, dict], Claim]


def fingerprint(stream: BinaryIO) -> dict[str, str]:
    """What a record entry holds to recognize the bytes of an uploaded file."""
    start = stream.read(FINGERPRINT_BYTES)
    head, whole = hashlib.sha256(start), hashlib.sha256(start)
    while chunk := stream.read(1024 * 1024):
        whole.update(chunk)
    return {"head": head.hexdigest(), "sha256": whole.hexdigest()}


def matches_card(entry: dict, recorded: str, listed: str, read_start: ReadStart, content: bool = True) -> Claim:
    """What the entry says about the card file `listed`, which `recorded` names ignoring case.

    An entry without a fingerprint has only a name and a length to go by. If the name differs in case, a file of
    that length counts as the song being on the player, but is not the app's to change.

    Without `content` no bytes are read, so a fingerprint is taken on trust. That is enough to show or plan,
    never to write over or delete a file.
    """
    fingerprinted = "head" in entry
    start = read_start(listed, entry.get("size"), FINGERPRINT_BYTES if fingerprinted and content else 0)
    if start is None or (fingerprinted and content and hashlib.sha256(start).hexdigest() != entry["head"]):
        return Claim.FOREIGN
    return Claim.OURS if fingerprinted or recorded == listed else Claim.HELD


def may_be_taken_over(entry: dict) -> bool:
    """Whether a song that arrives under a new id may be written over the file this entry describes.

    Only a fingerprint can show that the app sent those bytes. A file the user matched by hand is theirs.
    """
    return "head" in entry and not entry.get("matched")


def needs_transcode(song: Song) -> bool:
    codec_ok = song.codec in PLAYABLE_CODECS or song.codec.startswith("pcm")
    return song.bitrate > BITRATE_LIMIT or song.extension not in PLAYABLE or not codec_ok


def estimated_size(song: Song) -> int:
    return int(song.duration * BITRATE_LIMIT / 8) if needs_transcode(song) else song.size


def missing_fields(values: dict, has_cover: bool) -> list[str]:
    names = ("title", "artist", "album", "track", "year", "genre")
    missing = [name for name in names if not values.get(name)]
    if not has_cover:
        missing.append("cover")
    return missing


def safe_name(text: str, fallback: str = "_") -> str:
    """A single path segment that the FAT file system on the SD card accepts."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", text or "").strip()
    cleaned = cleaned[:100].rstrip(". ")
    return cleaned or fallback


def with_id(path: str, song_id: str) -> str:
    stem, extension = path.rsplit(".", 1)
    return f"{stem} ({safe_name(song_id)}).{extension}"


def target_paths(songs: list[Song]) -> dict[str, str]:
    """Device path for each song. Stable for a given library, and unique even ignoring case."""
    discs: dict[str, set[int]] = {}
    for song in songs:
        discs.setdefault(song.album_id, set()).add(song.disc or 1)
    paths: dict[str, str] = {}
    taken: set[str] = set()
    for song in sorted(songs, key=lambda s: s.id):
        number = f"{song.track:02d}" if song.track is not None else ""
        if len(discs[song.album_id]) > 1:
            number = f"{song.disc or 1}-{number or '00'}"
        stem = safe_name(f"{number} {song.title}".strip())
        folder = (f"{MUSIC_ROOT}/{safe_name(song.album_artist, UNKNOWN_ARTIST)}/"
                  f"{safe_name(song.album, UNKNOWN_ALBUM)}")
        extension = "mp3" if needs_transcode(song) else song.extension
        path = f"{folder}/{stem}.{extension}"
        if path.casefold() in taken:
            path = with_id(path, song.id)
        taken.add(path.casefold())
        paths[song.id] = path
    return paths


def folders_above(path: str) -> list[str]:
    """Every folder that holds `path`, from just below the storage down to its parent."""
    parts = path.split("/")
    return ["/".join(parts[:end]) for end in range(2, len(parts))]


def on_card_spelling(targets: dict[str, str], folders: set[str]) -> dict[str, str]:
    """Target paths that use the card's spelling for folders it already has, and one spelling for new ones.

    The card ignores case, so writing `Artist` where it holds `artist` means the same folder, and the player
    can fail to create a folder below the other spelling.
    """
    existing = {folder.casefold(): folder for folder in folders}
    spelled_paths = {}
    for song_id, path in targets.items():
        storage, *segments, name = path.split("/")
        spelled = storage
        for segment in segments:
            wanted = f"{spelled}/{segment}"
            spelled = wanted if wanted in folders else existing.setdefault(wanted.casefold(), wanted)
        spelled_paths[song_id] = f"{spelled}/{name}"
    return spelled_paths


def blocking_file(path: str, files: set[str]) -> tuple[str, str] | None:
    """The first folder `path` needs that a file is in the way of, ignoring case, and that file's name."""
    existing = {file.casefold(): file for file in files}
    for folder in folders_above(path):
        found = existing.get(folder.casefold())
        if found:
            return folder, found.rsplit("/", 1)[1]
    return None


def in_music(path: str) -> bool:
    """Whether a path is below the music folder, whose name the card may spell in another case."""
    return path.casefold().startswith(f"{MUSIC_ROOT}/".casefold())


def listed_as(path: str, files: set[str]) -> str | None:
    """The card file `path` names. The card ignores case, so it may be spelled differently."""
    if path in files:
        return path
    # Not casefold(): it also equates names such as "ß" and "ss", which the card keeps apart.
    return next((file for file in files if file.lower() == path.lower()), None)


def on_card(record: dict, files: set[str]) -> dict[str, str]:
    """The card file each record path names, for the paths the card lists in any spelling."""
    # Not casefold(): see listed_as().
    lowered = {file.lower(): file for file in files}
    return {path: path if path in files else lowered[path.lower()]
            for path in record if path in files or path.lower() in lowered}


def on_card_paths(record: dict, files: set[str], proves: Proves) -> dict:
    """The record keyed by each path as the card lists it, with at most one entry for each card file.

    An entry that is the only one for a file, in the card's spelling, is taken as it is; whoever writes over
    or deletes that file has to check it first. Otherwise only an entry that `proves` the file, or holds it,
    keeps it. One that proves it wins over one that holds it, then the one sent last. A held entry keeps its
    own spelling, so a key that differs from the card's marks a file to leave alone. A path the card does not
    list in any spelling stays as it is.
    """
    listed_by_path = on_card(record, files)
    claims: dict[str, list[str]] = {}
    spelled = {}
    for path, entry in record.items():
        if path in listed_by_path:
            claims.setdefault(listed_by_path[path], []).append(path)
        else:
            spelled[path] = entry
    for listed, paths in claims.items():
        if paths == [listed]:
            spelled[listed] = record[listed]
            continue
        found = {path: proves(path, listed, record[path]) for path in paths}
        kept = [path for path in paths if found[path] or found[path] is Claim.HELD]
        if kept:
            best = max(kept, key=lambda p: (bool(found[p]), record[p].get("sent", 0), p == listed))
            spelled[best if found[best] is Claim.HELD else listed] = record[best]
    return spelled


def forget(record: dict, path: str) -> None:
    """Drops every entry that names the file at `path`, in any spelling."""
    for old in [old for old in record if old.lower() == path.lower()]:
        del record[old]


def old_copies(selected: list[Song], record: dict, files: set[str]) -> list[str]:
    """Card files that keep a changed song from being sent, because the app may not write over them.

    `record` comes from on_card_paths().
    """
    listed = on_card(record, files)
    by_id: dict[str, list[str]] = {}
    for path in listed:
        if record[path].get("kind") == "song":
            by_id.setdefault(record[path]["id"], []).append(path)
    found = []
    for song in selected:
        paths = by_id.get(song.id, [])
        if paths and not any(p in files or record[p].get("source") == song.source_sig for p in paths):
            found.extend(listed[p] for p in paths)
    return sorted(found)


def recorded_spelling(path: str, recorded: Iterable[str], files: set[str]) -> str:
    """The spelling of `path` to write to: that of a recorded file on the card it names, else its own."""
    return next((old for old in recorded if old in files and old.lower() == path.lower()), path)


def _safe_replacement(path: str, entry: dict) -> bool:
    return (entry.get("kind") == "song" and in_music(path)
            and all(segment not in (".", "..") for segment in path.split("/")))


def path_index(*groups: Iterable[str]) -> dict[str, list[str]]:
    """The paths in `groups` under each name the card could take for the same one, in the order given."""
    index: dict[str, list[str]] = {}
    for path in dict.fromkeys(path for group in groups for path in group):
        index.setdefault(path.casefold(), []).append(path)
    return index


def plan_uploads(selected: list[Song], targets: dict[str, str], record: dict, files: set[str],
                 known: Collection[str]) -> list[Upload]:
    """Songs that are not on the device in their current form.

    `record` comes from on_card_paths(), `files` holds every file now on the device and `known` the ids of
    every song Emby has. A file on the device that this app did not send is never planned to be written over.
    Nothing is read from the device here: the job checks a file before it writes over or deletes it.
    """
    record = dict(record)
    # Entries whose file is listed in another spelling: their songs are on the player, but must be left alone.
    held = {path for path, listed in on_card(record, files).items() if path != listed}
    by_id: dict[str, list[str]] = {}
    for path, entry in record.items():
        if entry.get("kind") == "song" and isinstance(entry.get("id"), str):
            by_id.setdefault(entry["id"], []).append(path)
    named = path_index(record, files)
    uploads = []
    for song in selected:
        sent = by_id.get(song.id, [])
        if any((p in files or p in held) and record.get(p, {}).get("source") == song.source_sig for p in sent):
            continue
        if any(p in held for p in sent) and not any(p in files for p in sent):
            continue  # A changed song whose only copy may not be written over: old_copies() reports it.
        sent = [p for p in sent if p not in held and p in record]
        # Writing under another spelling of a file sent before would give that one file two entries.
        target = recorded_spelling(targets[song.id], sent, files)
        takes_over = None
        # A file ripped again can arrive under a new id. Its old copy is then written over, not kept beside it.
        left_behind = next((p for p in named.get(target.casefold(), []) if p.lower() == target.lower()
                            and p in record and p not in held and record[p].get("kind") == "song"
                            and record[p].get("id") not in known), None)
        if left_behind and left_behind not in files:
            del record[left_behind]  # Nothing to write over; the planned spelling suits the card's folders.
        elif left_behind and may_be_taken_over(record[left_behind]):
            target = takes_over = left_behind
        if not takes_over:
            same_name = named.get(target.casefold(), [])
            foreign = any(p in files and p not in record for p in same_name)
            others = any(p in record and record[p].get("id") != song.id for p in same_name)
            if foreign or others:
                target = with_id(target, song.id)
        replaces = [p for p in sent if p.casefold() != target.casefold()
                    and _safe_replacement(p, record[p])]
        uploads.append(Upload(song, target, replaces, takes_over))
    return uploads


def removal_offer(ids: set[str], record: dict, files: set[str]) -> tuple[list[str], bool]:
    """The card files to offer for removing these songs, judged without reading any of them.

    The second value says that nothing is offered because every one of the songs is on the card only under
    another spelling of its recorded name, which the app may not delete.
    """
    offered: set[str] = set()
    held: set[str] = set()
    for path, listed in on_card(record, files).items():
        entry = record[path]
        if entry.get("kind") != "song" or entry.get("id") not in ids:
            continue
        claim = matches_card(entry, path, listed, lambda *_: b"", content=False)
        if claim:
            offered.add(listed)
        elif claim is Claim.HELD:
            held.add(entry["id"])
    return sorted(offered), not offered and bool(ids) and held == ids


def sent_songs(record: dict, files: set[str]) -> dict[str, list[str]]:
    """Song id to the recorded paths that still exist on the device. `record` comes from on_card_paths()."""
    listed = on_card(record, files)
    found: dict[str, list[str]] = {}
    for path, entry in record.items():
        if entry.get("kind") == "song" and path in listed:
            found.setdefault(entry["id"], []).append(path)
    return found


def is_audio(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    # Files starting with a dot are leftovers such as macOS "._" companions.
    return not name.startswith(".") and name.rsplit(".", 1)[-1].lower() in PLAYABLE


def _plain(text: str) -> str:
    return "".join(c for c in text.casefold() if c.isalnum())


def guess_songs(paths: list[str], songs: list[Song]) -> dict[str, str]:
    """For each hand-copied file, the one song it most likely is.

    The title must end the file name, and the artist or album must appear in the path. Files that fit two
    songs equally well get no guess, so that the user chooses.
    """
    titles: dict[str, list[Song]] = {}
    for song in songs:
        if _plain(song.title):
            titles.setdefault(_plain(song.title), []).append(song)
    guesses = {}
    for path in paths:
        stem = _plain(path.rsplit("/", 1)[-1].rsplit(".", 1)[0])
        whole = _plain(path)
        scored = []
        for start in range(len(stem)):
            for song in titles.get(stem[start:], []):
                score = sum(bool(_plain(t)) and _plain(t) in whole for t in (song.album_artist, song.album))
                if score:
                    scored.append((score, len(stem) - start, song.id))
        scored.sort(reverse=True)
        if scored and (len(scored) == 1 or scored[0][:2] != scored[1][:2]):
            guesses[path] = scored[0][2]
    return guesses


def card_files(record: dict, files: set[str], songs: list[Song]) -> list[dict]:
    """Every file on the card with how it relates to the sync.

    `state` is "synced" for a song still in Emby, "cover" for a picture the app sent, and "other" for the
    rest. Only "other" audio files carry a guess. `record` comes from on_card_paths().
    """
    known = {s.id for s in songs}
    entries = {file: record[path] for path, file in on_card(record, files).items()}
    listed = []
    for path in sorted(files):
        entry = entries.get(path, {})
        if entry.get("kind") == "song" and entry.get("id") in known:
            listed.append({"path": path, "state": "synced", "id": entry["id"]})
        elif entry.get("kind") == "cover":
            listed.append({"path": path, "state": "cover", "id": None})
        else:
            listed.append({"path": path, "state": "other", "id": None, "audio": is_audio(path)})
    loose = [f["path"] for f in listed if f["state"] == "other" and f["audio"]]
    guesses = guess_songs(loose, songs)
    for item in listed:
        item["guess"] = guesses.get(item["path"])
    return listed
