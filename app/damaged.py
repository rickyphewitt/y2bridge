"""Songs whose source file only partly plays, kept so that they can be ripped again."""
import json
import os
import threading
import time
from pathlib import Path

from .library import Song


class DamagedFiles:
    def __init__(self, data_dir: Path):
        self._file = data_dir / "damaged.json"
        self._lock = threading.Lock()

    def all(self) -> dict[str, dict]:
        """Song id to what was found."""
        try:
            return json.loads(self._file.read_text())
        except FileNotFoundError:
            return {}

    def add(self, song: Song, plays: float) -> None:
        self._change(song.id, {
            "artist": song.album_artist, "album": song.album, "title": song.title, "track": song.track,
            "path": song.path, "size": song.size, "plays": round(plays), "expected": round(song.duration),
            "found": int(time.time()),
        })

    def remove(self, song_id: str) -> None:
        if song_id in self.all():
            self._change(song_id, None)

    def current(self, songs: dict[str, Song]) -> dict[str, dict]:
        """Entries that still describe the file Emby has. A replaced file has another size."""
        return {i: entry for i, entry in self.all().items() if i in songs and songs[i].size == entry["size"]}

    def _change(self, song_id: str, entry: dict | None) -> None:
        with self._lock:
            entries = self.all()
            if entry:
                entries[song_id] = entry
            else:
                entries.pop(song_id, None)
            self._file.parent.mkdir(parents=True, exist_ok=True)
            partial = self._file.with_suffix(".part")
            partial.write_text(json.dumps(entries))
            os.replace(partial, self._file)
