"""Tag writing and the list of fixed covers."""
import struct
import tempfile
import unittest
from pathlib import Path

from app import mp3, tags
from app.fixes import FixedCovers
from tests.helpers import JPEG, MP3_FRAME, write_flac, write_mp3


class TempDirTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()


class TagsTest(TempDirTest):
    def test_round_trip_keeps_audio(self):
        values = {"title": "T", "artist": "A", "album": "B", "track": "3", "year": "1999", "genre": "Jazz"}
        for extension, make in (("mp3", write_mp3), ("flac", write_flac)):
            with self.subTest(extension):
                path = make(self.root / f"a.{extension}")
                tags.write(path, extension, values, JPEG)
                stored, cover = tags.read(path, extension)
                self.assertEqual({k: stored[k] for k in values}, values)
                self.assertEqual(cover, JPEG)
        self.assertIn(MP3_FRAME * 40, (self.root / "a.mp3").read_bytes())

    def test_only_given_fields_change(self):
        path = write_mp3(self.root / "a.mp3")
        tags.write(path, "mp3", {"title": "Keep", "album": "Old"})
        tags.write(path, "mp3", {"album": "New", "title": " ", "bogus": "x"})
        stored, _ = tags.read(path, "mp3")
        self.assertEqual(stored, {"title": "Keep", "album": "New"})

    def test_rejects_a_file_that_is_not_audio(self):
        path = self.root / "a.flac"
        path.write_bytes(b"nope")
        with self.assertRaises(tags.TagError):
            tags.read(path, "flac")

    def test_picture_size_and_type(self):
        self.assertEqual(tags.jpeg_or_png_size(JPEG), (800, 600))
        self.assertIsNone(tags.jpeg_or_png_size(b"GIF89a"))
        self.assertEqual(tags.image_mime(JPEG), "image/jpeg")
        with self.assertRaises(tags.TagError):
            tags.image_mime(b"GIF89a")


class DifferencesTest(unittest.TestCase):
    def test_matching_tags_need_no_change(self):
        stored = {"title": "T", "track": "3/12", "year": "1999-05-01", "genre": "Rock; Pop", "artist": "AC/DC"}
        wanted = {"title": "t", "track": "3", "year": "1999", "genre": "Pop", "artist": "AC/DC",
                  "album_artist": "AC/DC"}
        self.assertEqual(tags.differences(stored, wanted), {})

    def test_title_taken_from_the_file_name_is_not_written(self):
        self.assertEqual(tags.differences({}, {"title": "01 Song"}, "01 Song"), {})

    def test_changed_and_new_values_are_returned(self):
        wanted = {"title": "New", "year": "2001", "genre": "Jazz"}
        self.assertEqual(tags.differences({"title": "Old", "year": "1999"}, wanted), wanted)


class Mp3LengthTest(TempDirTest):
    seconds_per_frame = 1152 / 44100

    def streamed(self, frames: int) -> Path:
        """An MP3 whose length header was never filled in, as sent during a transcode."""
        header = (MP3_FRAME[:4] + b"\x00" * 32 + b"Xing" + struct.pack(">III", 3, 0, 0)).ljust(len(MP3_FRAME), b"\x00")
        path = self.root / "a.mp3"
        path.write_bytes(header + MP3_FRAME * frames)
        return path

    def test_counts_the_frames_and_fills_in_the_header(self):
        path = self.streamed(400)
        self.assertAlmostEqual(mp3.finish(path), 400 * self.seconds_per_frame)
        self.assertIn(b"Xing" + struct.pack(">III", 3, 400, 401 * len(MP3_FRAME)), path.read_bytes())
        self.assertAlmostEqual(tags.open_audio(path, "mp3").info.length, 400 * self.seconds_per_frame, delta=0.1)

    def test_a_cut_off_file_measures_short(self):
        path = self.streamed(400)
        path.write_bytes(path.read_bytes()[:len(MP3_FRAME) * 11 + 100])
        self.assertAlmostEqual(mp3.finish(path), 10 * self.seconds_per_frame)

    def test_skips_the_tag_in_front_of_the_audio(self):
        path = write_mp3(self.root / "a.mp3", frames=40)
        tags.write(path, "mp3", {"title": "T"}, JPEG)
        self.assertAlmostEqual(mp3.finish(path), 40 * self.seconds_per_frame)

    def test_something_else_has_no_length(self):
        path = self.root / "a.mp3"
        path.write_bytes(b"<html>error</html>")
        self.assertEqual(mp3.finish(path), 0)


class FixedCoversTest(TempDirTest):
    def test_remembers_songs_across_restarts(self):
        covers = FixedCovers(self.root / "data")
        self.assertNotIn("1", covers)
        covers.add(["1", "2"])
        covers.add(["3"])
        again = FixedCovers(self.root / "data")
        self.assertTrue(all(i in again for i in ("1", "2", "3")))


if __name__ == "__main__":
    unittest.main()
