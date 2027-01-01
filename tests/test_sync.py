"""The player client and the sync, against a local stand-in for the player."""
import tempfile
import unittest
from pathlib import Path

from app import tags
from app.damaged import DamagedFiles
from app.fixes import FixedCovers
from app.library import Upload, plan_uploads
from app.sync import Busy, Job, run_removal, run_sync
from app.y2 import RECORD_DIR, Y2Client, Y2Error, Y2Full
from tests.helpers import JPEG, MP3_FRAME, FakeY2, make_song, write_mp3

FOLDER = "SD Card/Music/Artist/Album"


class FakeEmby:
    def __init__(self, original: bytes = MP3_FRAME * 400, *transcoded: bytes):
        # Each transcode returns the next one given, and the last one from then on.
        self.original, self.transcoded = original, list(transcoded) or [MP3_FRAME * 400]

    def cover(self, item_id, width=1000):
        return JPEG

    def download(self, item_id, destination):
        destination.write_bytes(self.original)

    def transcode(self, song, destination):
        destination.write_bytes(self.transcoded.pop(0) if len(self.transcoded) > 1 else self.transcoded[0])


class PlayerTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        (root / "sd").mkdir()
        self.work = root
        self.fixed = FixedCovers(root / "data")
        self.damaged = DamagedFiles(root / "data")
        self.fake = FakeY2(root / "sd")
        self.addCleanup(self.fake.close)
        self.y2 = Y2Client(self.fake.url)

    def send(self, *uploads, emby=None):
        state = {"done": 0, "failures": [], "current": ""}
        run_sync(state, list(uploads), emby or FakeEmby(), self.y2, self.fixed, self.damaged)
        return state

    def upload(self, name="01 Title.mp3", replaces=(), **changes):
        song = make_song(**{"size": len(MP3_FRAME * 400), "cover_id": "a1", **changes})
        return Upload(song, f"{FOLDER}/{name}", list(replaces))

    def sent_tags(self, name="01 Title.mp3"):
        copy = self.work / "copy.mp3"
        copy.write_bytes(self.fake.path(f"{FOLDER}/{name}").read_bytes())
        return tags.read(copy, "mp3")


class Y2ClientTest(PlayerTest):
    def test_names_with_reserved_characters_survive(self):
        path = f"{FOLDER}/Què A+B & C #1 %.mp3"
        self.y2.upload(path, b"data")
        self.assertEqual(self.y2.files(), {path})

    def test_record_is_empty_then_round_trips(self):
        self.assertEqual(self.y2.read_record(), {})
        self.y2.write_record({"a": {"id": "1"}})
        self.assertEqual(self.y2.read_record(), {"a": {"id": "1"}})

    def test_record_under_the_old_name_is_read_then_replaced(self):
        self.y2.upload("SD Card/classyipod-record.json", b'{"files": {"a": {"id": "1"}}}')
        self.assertEqual(self.y2.read_record(), {"a": {"id": "1"}})
        self.y2.write_record({"b": {"id": "2"}})
        self.assertEqual(self.fake.files(), ["y2bridge-record.json"])
        self.assertEqual(self.y2.read_record(), {"b": {"id": "2"}})

    def test_damaged_record_is_not_treated_as_empty(self):
        self.y2.upload("SD Card/y2bridge-record.json", b"{broken")
        with self.assertRaises(Y2Error):
            self.y2.read_record()

    def test_used_space_counts_every_file(self):
        self.y2.upload(f"{FOLDER}/a.mp3", b"12345")
        self.y2.upload("SD Card/Videos/b.bin", b"123")
        self.assertEqual(self.y2.used_bytes({}), 8)

    def test_used_space_takes_known_sizes_from_the_record(self):
        self.y2.upload(f"{FOLDER}/a.mp3", b"12345")
        self.assertEqual(self.y2.used_bytes({f"{FOLDER}/a.mp3": {"size": 5}}), 5)
        self.assertNotIn("GET /api/file", self.fake.requests)

    def test_full_card_is_named_even_when_the_player_hangs_up_mid_upload(self):
        self.fake.full = True
        with self.assertRaisesRegex(Y2Full, "full"):
            self.y2.upload(f"{FOLDER}/a.mp3", b"x" * 5_000_000)

    def test_unreachable_player_names_the_setting(self):
        self.fake.close()
        with self.assertRaisesRegex(Y2Error, "Web Server"):
            self.y2.check()


class SyncTest(PlayerTest):
    def test_sends_file_unchanged_with_cover_and_record(self):
        state = self.send(self.upload())
        self.assertEqual(state["failures"], [])
        self.assertEqual(self.fake.path(f"{FOLDER}/01 Title.mp3").read_bytes(), MP3_FRAME * 400)
        self.assertEqual(sorted(self.y2.read_record()), [f"{FOLDER}/01 Title.mp3", f"{FOLDER}/cover.jpg"])

    def long_song(self):
        return self.upload(bitrate=900_000, duration=10.4)  # MP3_FRAME * 400 lasts 10.4 seconds.

    def test_same_short_result_twice_means_a_damaged_source(self):
        state = self.send(self.long_song(), emby=FakeEmby(MP3_FRAME * 400, MP3_FRAME * 100))
        self.assertTrue(state["failures"][0]["damaged"])
        self.assertEqual((state["unsent"], self.fake.files()), ([], []))
        self.assertEqual(self.damaged.all()["1"]["plays"], 3)

    def test_different_short_results_are_a_cut_off_transfer(self):
        emby = FakeEmby(MP3_FRAME * 400, MP3_FRAME * 100, MP3_FRAME * 200)
        state = self.send(self.long_song(), emby=emby)
        self.assertIn("cut off", state["failures"][0]["error"])
        self.assertEqual((state["unsent"], self.damaged.all()), (["1"], {}))

    def test_a_second_complete_result_is_sent(self):
        state = self.send(self.long_song(), emby=FakeEmby(MP3_FRAME * 400, MP3_FRAME * 100, MP3_FRAME * 400))
        self.assertEqual(state["failures"], [])
        self.assertIn(f"{FOLDER}/01 Title.mp3", self.y2.files())

    def test_a_song_that_sends_again_leaves_the_damaged_list(self):
        self.damaged.add(self.long_song().song, 3)
        self.send(self.long_song())
        self.assertEqual(self.damaged.all(), {})

    def test_a_replaced_file_is_no_longer_listed(self):
        song = self.long_song().song
        self.damaged.add(song, 3)
        self.assertIn("1", self.damaged.current({"1": song}))
        song.size += 1
        self.assertEqual(self.damaged.current({"1": song}), {})

    def test_value_fixed_in_emby_is_written_into_the_copy(self):
        self.send(self.upload(tag_values={"genre": "Jazz"}))
        self.assertEqual(self.sent_tags(), ({"genre": "Jazz"}, None))

    def test_fixed_cover_is_embedded(self):
        self.fixed.add(["1"])
        self.send(self.upload())
        self.assertEqual(self.sent_tags()[1], JPEG)

    def test_cut_off_download_is_not_sent(self):
        state = self.send(self.upload(size=10_000_000))
        self.assertIn("cut off", state["failures"][0]["error"])
        self.assertEqual(self.fake.files(), [])

    def test_one_failure_does_not_stop_the_rest(self):
        bad = self.upload("02 Bad.mp3", id="2", size=1)
        state = self.send(bad, self.upload())
        self.assertEqual((len(state["failures"]), state["done"]), (1, 2))
        self.assertIn(f"{FOLDER}/01 Title.mp3", self.y2.files())

    def test_full_card_stops_the_job_and_keeps_the_rest_to_retry(self):
        self.fake.full = True
        state = self.send(self.upload(), self.upload("02 Two.mp3", id="2"))
        self.assertEqual((len(state["failures"]), state["done"], state["unsent"]), (1, 0, ["1", "2"]))

    def test_only_failed_songs_are_left_to_retry(self):
        bad = self.upload("02 Bad.mp3", id="2", size=1)
        self.assertEqual(self.send(bad, self.upload())["unsent"], ["2"])

    def test_a_job_that_stops_early_leaves_every_song_to_retry(self):
        self.fake.close()
        state = {"done": 0, "failures": [], "current": ""}
        with self.assertRaises(Y2Error):
            run_sync(state, [self.upload()], FakeEmby(), self.y2, self.fixed, self.damaged)
        self.assertEqual(state["unsent"], ["1"])

    def test_replaced_copy_is_removed_after_the_new_one_arrives(self):
        self.send(self.upload("01 Old.mp3"))
        self.send(self.upload(replaces=[f"{FOLDER}/01 Old.mp3"]))
        self.assertEqual(self.y2.files(), {f"{FOLDER}/01 Title.mp3", f"{FOLDER}/cover.jpg"})

    def test_resending_keeps_a_recorded_copy_outside_the_music_tree(self):
        old = "SD Card/Notes/keep.mp3"
        self.y2.upload(old, b"keep")
        upload = self.upload()
        record = {old: {"kind": "song", "id": upload.song.id, "source": "old"}}
        self.y2.write_record(record)
        planned = plan_uploads([upload.song], {upload.song.id: upload.path}, record, self.y2.files(RECORD_DIR))
        state = self.send(*planned)
        self.assertEqual(state["failures"], [])
        self.assertIn(old, self.y2.files(RECORD_DIR))

    def test_removal_takes_the_cover_and_empty_folders(self):
        self.send(self.upload())
        state = {"done": 0, "failures": [], "current": ""}
        run_removal(state, [f"{FOLDER}/01 Title.mp3"], self.y2)
        self.assertEqual(state["failures"], [])
        self.assertEqual(self.fake.files(), ["y2bridge-record.json"])
        self.assertFalse(self.fake.path("SD Card/Music/Artist").exists())

    def test_removal_keeps_other_files_in_the_folder(self):
        self.send(self.upload())
        self.y2.upload(f"{FOLDER}/mine.mp3", b"x")
        run_removal({"done": 0, "failures": [], "current": ""}, [f"{FOLDER}/01 Title.mp3"], self.y2)
        self.assertEqual(self.y2.files(), {f"{FOLDER}/mine.mp3", f"{FOLDER}/cover.jpg"})

    def test_removal_reaches_files_anywhere_on_the_card(self):
        self.y2.upload("SD Card/Downloads/mine.mp3", b"x")
        state = {"done": 0, "failures": [], "current": ""}
        run_removal(state, ["SD Card/Downloads/mine.mp3"], self.y2)
        self.assertEqual((state["failures"], self.y2.files("SD Card")), ([], {"SD Card/y2bridge-record.json"}))

    def test_removal_never_takes_the_record(self):
        state = {"done": 0, "failures": [], "current": ""}
        run_removal(state, ["SD Card/y2bridge-record.json"], self.y2)
        self.assertEqual(len(state["failures"]), 1)


class JobTest(unittest.TestCase):
    def test_only_one_job_at_a_time(self):
        job = Job()
        job.state["running"] = True
        with self.assertRaises(Busy):
            job.start(1, lambda state: None)


if __name__ == "__main__":
    unittest.main()
