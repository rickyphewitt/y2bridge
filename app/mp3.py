"""Measures an MP3 by its frames and completes the length header of a streamed one."""
import struct
from pathlib import Path

# MPEG version bits to (bit rates in kbps, sample rates, samples per frame, side info for stereo and mono).
_MPEG1 = ((0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
          (44100, 48000, 32000), 1152, (32, 17))
_MPEG2 = ((0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
          (22050, 24000, 16000), 576, (17, 9))
_LAYER_3 = 1


def _frame(data: bytes, at: int) -> tuple[int, int, int, int] | None:
    """Size, samples, sample rate and side info size of the layer III frame starting at `at`."""
    if at + 4 > len(data) or data[at] != 0xFF or data[at + 1] & 0xE0 != 0xE0:
        return None
    version, layer = (data[at + 1] >> 3) & 3, (data[at + 1] >> 1) & 3
    bitrate_index, rate_index = data[at + 2] >> 4, (data[at + 2] >> 2) & 3
    if version == 1 or layer != _LAYER_3 or bitrate_index in (0, 15) or rate_index == 3:
        return None
    bitrates, rates, samples, side = _MPEG1 if version == 3 else _MPEG2
    rate = rates[rate_index] // (1 if version != 0 else 2)
    padding = (data[at + 2] >> 1) & 1
    size = samples // 8 * bitrates[bitrate_index] * 1000 // rate + padding
    return size, samples, rate, side[data[at + 3] >> 6 == 3]


def _audio_start(data: bytes) -> int:
    if data[:3] != b"ID3" or len(data) < 10:
        return 0
    size = 0
    for byte in data[6:10]:
        size = size << 7 | byte & 0x7F
    return 10 + size


def finish(path: Path) -> float:
    """Returns the seconds of audio in the file, counted frame by frame.

    A transcode that is sent while it is being made declares a length of zero, because the encoder cannot
    go back to fill it in. The player and the tag reader trust that header, so it is filled in here.
    """
    data = bytearray(path.read_bytes())
    at = start = _audio_start(data)
    header = None
    seconds, frames = 0.0, 0
    while frame := _frame(data, at):
        size, samples, rate, side = frame
        if at + size > len(data):
            break
        tag = at + 4 + side
        if at == start and data[tag:tag + 4] in (b"Xing", b"Info"):
            header = tag
        else:
            seconds += samples / rate
            frames += 1
        at += size
    if header is not None:
        flags = struct.unpack_from(">I", data, header + 4)[0]
        field = header + 8
        changed = False
        for bit, value in ((1, frames), (2, at - start)):
            if flags & bit:
                if struct.unpack_from(">I", data, field)[0] == 0:
                    struct.pack_into(">I", data, field, value)
                    changed = True
                field += 4
        if changed:
            path.write_bytes(data)
    return seconds
