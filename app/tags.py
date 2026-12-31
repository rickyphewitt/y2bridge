"""Reading and writing tags and covers inside audio files."""
import base64
import re
import struct
from pathlib import Path

import mutagen
from mutagen.aiff import AIFF
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from mutagen.wave import WAVE

FIELDS = ("title", "artist", "album_artist", "album", "track", "disc", "year", "genre")
ID3_FRAMES = {"title": TIT2, "artist": TPE1, "album_artist": TPE2, "album": TALB,
              "track": TRCK, "disc": TPOS, "year": TDRC, "genre": TCON}
MP4_KEYS = {"title": "\xa9nam", "artist": "\xa9ART", "album_artist": "aART", "album": "\xa9alb",
            "year": "\xa9day", "genre": "\xa9gen"}
VORBIS_KEYS = {"title": "title", "artist": "artist", "album_artist": "albumartist", "album": "album",
               "track": "tracknumber", "disc": "discnumber", "year": "date", "genre": "genre"}
CLASSES = {"mp3": MP3, "flac": FLAC, "m4a": MP4, "m4b": MP4, "mp4": MP4, "ogg": OggVorbis,
           "oga": OggVorbis, "opus": OggOpus, "wav": WAVE, "aif": AIFF, "aiff": AIFF}


class TagError(Exception):
    pass


def open_audio(path: Path, extension: str):
    cls = CLASSES.get(extension)
    try:
        audio = cls(path) if cls else mutagen.File(path)
    except mutagen.MutagenError as error:
        raise TagError(f"Cannot read {path.name} as audio") from error
    if audio is None:
        raise TagError(f"Cannot read {path.name} as audio")
    return audio


def jpeg_or_png_size(data: bytes) -> tuple[int, int] | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    if data[:2] != b"\xff\xd8":
        return None
    index = 2
    while index + 9 <= len(data):
        if data[index] != 0xFF:
            return None
        marker = data[index + 1]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height, width = struct.unpack(">HH", data[index + 5:index + 9])
            return width, height
        index += 2 + struct.unpack(">H", data[index + 2:index + 4])[0]
    return None


def image_mime(data: bytes) -> str:
    if data[:2] == b"\xff\xd8":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    raise TagError("The cover must be a JPEG or PNG picture")


def write(path: Path, extension: str, values: dict, cover: bytes | None = None) -> None:
    """Changes only the given fields. The audio data is not re-encoded."""
    audio = open_audio(path, extension)
    values = {k: str(v) for k, v in values.items() if k in FIELDS and str(v).strip()}
    if audio.tags is None:
        audio.add_tags()
    if isinstance(audio.tags, ID3):
        for name, value in values.items():
            frame = ID3_FRAMES[name]
            audio.tags.setall(frame.__name__, [frame(encoding=3, text=value)])
        if cover:
            audio.tags.delall("APIC")
            audio.tags.add(APIC(encoding=3, mime=image_mime(cover), type=3, desc="Cover", data=cover))
    elif isinstance(audio, MP4):
        for name, value in values.items():
            if name in ("track", "disc"):
                key = "trkn" if name == "track" else "disk"
                total = (audio.tags.get(key) or [(0, 0)])[0][1]
                audio.tags[key] = [(int(value), total)]
            else:
                audio.tags[MP4_KEYS[name]] = [value]
        if cover:
            kind = MP4Cover.FORMAT_PNG if image_mime(cover) == "image/png" else MP4Cover.FORMAT_JPEG
            audio.tags["covr"] = [MP4Cover(cover, imageformat=kind)]
    else:
        for name, value in values.items():
            audio[VORBIS_KEYS[name]] = [value]
        if cover:
            picture = Picture()
            picture.type, picture.mime, picture.data = 3, image_mime(cover), cover
            picture.width, picture.height = jpeg_or_png_size(cover) or (0, 0)
            if isinstance(audio, FLAC):
                audio.clear_pictures()
                audio.add_picture(picture)
            else:
                audio["metadata_block_picture"] = [base64.b64encode(picture.write()).decode()]
    audio.save()


def differences(stored: dict, wanted: dict, filename_stem: str = "") -> dict:
    """The wanted values that the file does not already carry, allowing for how Emby reads tags."""
    changed = {}
    for name, value in wanted.items():
        have = stored.get(name, "")
        if name in ("track", "disc", "year"):
            number = re.match(r"\d+", have)
            same = bool(number) and int(number.group()) == int(value)
        elif have:
            # Emby splits "Rock; Pop" and keeps one of the parts.
            same = value.casefold() in [part.strip().casefold() for part in [have, *re.split(r"[;/|\x00]", have)]]
        else:
            # Emby fills these in itself when the tag is absent.
            same = (name == "title" and value == filename_stem
                    or name == "album_artist" and value == wanted.get("artist"))
        if not same:
            changed[name] = value
    return changed


def read(path: Path, extension: str) -> tuple[dict, bytes | None]:
    """The values stored in the file itself, and its embedded cover."""
    audio = open_audio(path, extension)
    values: dict = {}
    cover = None
    tags = audio.tags
    if isinstance(tags, ID3):
        for name, frame in ID3_FRAMES.items():
            found = tags.get(frame.__name__)
            if found and found.text:
                values[name] = "; ".join(map(str, found.text))
        pictures = tags.getall("APIC")
        cover = pictures[0].data if pictures else None
    elif isinstance(audio, MP4) and tags is not None:
        for name, key in MP4_KEYS.items():
            if tags.get(key):
                values[name] = "; ".join(map(str, tags[key]))
        for name, key in (("track", "trkn"), ("disc", "disk")):
            if tags.get(key) and tags[key][0][0]:
                values[name] = str(tags[key][0][0])
        cover = bytes(tags["covr"][0]) if tags.get("covr") else None
    elif tags is not None:
        for name, key in VORBIS_KEYS.items():
            if tags.get(key):
                values[name] = "; ".join(map(str, tags[key]))
        if isinstance(audio, FLAC):
            cover = audio.pictures[0].data if audio.pictures else None
        elif tags.get("metadata_block_picture"):
            cover = Picture(base64.b64decode(tags["metadata_block_picture"][0])).data
    return values, cover
