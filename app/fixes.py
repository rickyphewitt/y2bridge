"""Which songs had their cover fixed here, so their player copies get the new picture inside them."""
import json
import os
import threading
from pathlib import Path


class FixedCovers:
    def __init__(self, data_dir: Path):
        self._file = data_dir / "fixed-covers.json"
        self._lock = threading.Lock()

    def _read(self) -> set[str]:
        try:
            return set(json.loads(self._file.read_text()))
        except FileNotFoundError:
            return set()

    def __contains__(self, song_id: str) -> bool:
        return song_id in self._read()

    def add(self, song_ids: list[str]) -> None:
        with self._lock:
            known = self._read() | set(song_ids)
            self._file.parent.mkdir(parents=True, exist_ok=True)
            partial = self._file.with_suffix(".part")
            partial.write_text(json.dumps(sorted(known)))
            os.replace(partial, self._file)
