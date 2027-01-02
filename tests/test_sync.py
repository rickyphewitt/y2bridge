"""The player client and the sync, against a local stand-in for the player."""
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import call

from app import tags
from app.damaged import DamagedFiles
from app.fixes import FixedCovers
from app.library import Upload, fingerprint, on_card_spelling, plan_uploads, target_paths
from app.sync import Busy, Job, card_check, run_removal, run_sync
from app.y2 import RECORD_DIR, RECORD_PATH, Y2Client, Y2Error, Y2Full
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
        self.assertEqual(state["failures"][0]["kind"], "source_damaged")
        self.assertEqual((state["unsent"], self.fake.files()), ([], []))
        self.assertEqual(self.damaged.all()["1"]["plays"], 3)

    def test_different_short_results_are_a_cut_off_transfer(self):
        emby = FakeEmby(MP3_FRAME * 400, MP3_FRAME * 100, MP3_FRAME * 200)
        state = self.send(self.long_song(), emby=emby)
        self.assertIn("cut off", state["failures"][0]["error"])
        self.assertEqual(state["failures"][0]["kind"], "failed")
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
        self.assertEqual(state["failures"][0]["kind"], "card_full")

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
        planned = plan_uploads([upload.song], {upload.song.id: upload.path}, record, self.y2.files(RECORD_DIR),
                               card_check(self.y2), {upload.song.id})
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
        self.assertEqual([f["kind"] for f in state["failures"]], ["failed"])

    def test_removal_names_the_record_it_could_not_write(self):
        self.send(self.upload())
        self.fake.replace_fails = RECORD_PATH
        state = {"done": 0, "failures": [], "current": ""}
        run_removal(state, [f"{FOLDER}/01 Title.mp3"], self.y2)
        self.assertEqual([(f["kind"], f["error"]) for f in state["failures"]], [
            ("file_not_written", f"The Y2 could not write {RECORD_PATH}. Y2 said: Could not replace file")])

    def test_a_cover_that_cannot_be_written_gets_no_advice_about_playback(self):
        folder = "SD Card/Music/A/B"
        self.fake.replace_fails = f"{folder}/cover.jpg"
        upload = self.upload()
        upload.path = f"{folder}/01 Title.mp3"
        state = self.send(upload)
        self.assertEqual(state["failures"], [{
            "item": "Artist - Title", "kind": "file_not_written",
            "error": "The Y2 could not write SD Card/Music/A/B/cover.jpg. Y2 said: Could not replace file",
        }])

    def test_a_record_that_cannot_be_written_gets_no_advice_about_playback(self):
        self.fake.replace_fails = RECORD_PATH
        state = self.send(self.upload())
        self.assertEqual([f["error"] for f in state["failures"]],
                         [f"The Y2 could not write {RECORD_PATH}. Y2 said: Could not replace file"])

    def test_a_cover_listed_under_another_spelling_keeps_one_record_entry(self):
        self.fake.case_insensitive = True
        cover = f"{FOLDER}/Cover.jpg"
        self.y2.upload(cover, b"old")
        self.y2.write_record({f"{FOLDER}/cover.jpg": {
            "kind": "cover", "id": "a1", "size": 3, **fingerprint(io.BytesIO(b"old"))}})
        self.assertEqual(self.send(self.upload())["failures"], [])
        self.assertEqual(sorted(self.y2.read_record()), [f"{FOLDER}/01 Title.mp3", cover])


LOWBORN = "SD Card/Music/Anberlin/Lowborn"


class FolderFailureTest(PlayerTest):
    def lowborn(self, number=1, album="Lowborn"):
        return make_song(id=f"{album}{number}", title=f"Song {number}", artist="Anberlin", album_artist="Anberlin",
                         album=album, album_id=album, track=number, size=len(MP3_FRAME * 400))

    def send_songs(self, *songs):
        files, folders = self.y2.walk(RECORD_DIR)
        targets = on_card_spelling(target_paths(list(songs)), folders)
        return self.send(*plan_uploads(list(songs), targets, self.y2.read_record(), files, card_check(self.y2),
                                       {song.id for song in songs}))

    def put_folder(self, path):
        self.fake.path(path).mkdir(parents=True)

    def test_card_spelling_of_a_folder_is_used_and_recorded(self):
        self.fake.case_insensitive = True
        self.put_folder("SD Card/Music/anberlin")
        state = self.send_songs(self.lowborn())
        path = "SD Card/Music/anberlin/Lowborn/01 Song 1.mp3"
        self.assertEqual(state["failures"], [])
        self.assertIn(path, self.y2.files())
        self.assertIn(path, self.y2.read_record())

    def test_a_file_in_the_way_of_a_folder_stops_the_upload(self):
        self.put_folder("SD Card/Music/Anberlin")
        self.fake.path(LOWBORN).write_bytes(b"x")
        state = self.send_songs(self.lowborn())
        self.assertEqual([f["error"] for f in state["failures"]],
                         [f"A file named Lowborn is in the way of the folder {LOWBORN}"])
        self.assertEqual(state["failures"][0]["kind"], "path_blocked")
        self.assertEqual(state["unsent"], ["Lowborn1"])
        self.assertNotIn("POST /api/upload", self.fake.requests)

    def test_a_file_differing_only_in_case_is_in_the_way_too(self):
        self.fake.case_insensitive = True
        self.put_folder("SD Card/Music/Anberlin")
        self.fake.path("SD Card/Music/Anberlin/lowborn").write_bytes(b"x")
        state = self.send_songs(self.lowborn())
        self.assertEqual(state["failures"][0]["error"],
                         f"A file named lowborn is in the way of the folder {LOWBORN}")
        self.assertNotIn("POST /api/upload", self.fake.requests)

    def test_missing_folder_is_created_and_the_upload_tried_again(self):
        self.fake.mkdirs_fails = self.fake.create_route = True
        self.put_folder("SD Card/Music/Anberlin")
        state = self.send_songs(self.lowborn())
        self.assertEqual(state["failures"], [])
        self.assertTrue(self.fake.path(f"{LOWBORN}/01 Song 1.mp3").is_file())
        self.assertEqual(self.fake.requests.count("POST /api/create"), 1)

    def test_a_folder_that_cannot_be_made_fails_once_and_the_rest_of_it_is_skipped(self):
        self.fake.mkdirs_fails = True
        self.put_folder("SD Card/Music/Anberlin/Other")
        songs = [self.lowborn(1), self.lowborn(2), self.lowborn(3), self.lowborn(1, album="Other")]
        state = self.send_songs(*songs)
        errors = [f["error"] for f in state["failures"]]
        self.assertEqual(len(errors), 3)
        self.assertIn("Could not create the folder", errors[0])
        self.assertEqual(errors[1:], [f"Skipped: could not create {LOWBORN}"] * 2)
        self.assertEqual([f["kind"] for f in state["failures"]], ["folder_not_created", "skipped", "skipped"])
        self.assertTrue(self.fake.path("SD Card/Music/Anberlin/Other/01 Song 1.mp3").is_file())
        self.assertEqual(state["unsent"], ["Lowborn1", "Lowborn2", "Lowborn3"])
        self.assertEqual(state["done"], 4)
        # The upload and its retry for the failed folder, then the other song and the record.
        self.assertEqual(self.fake.requests.count("POST /api/upload"), 4)

    def test_folder_failure_names_the_artist_and_quotes_the_player(self):
        self.fake.mkdirs_fails = True
        state = self.send_songs(self.lowborn())
        self.assertEqual(state["failures"], [{
            "item": "Anberlin - Song 1", "kind": "folder_not_created",
            "error": f"The Y2 could not create the folder {LOWBORN}. If the Y2 is playing music by Anberlin, "
                     "stop playback, then press Retry failed. Y2 said: Could not create the folder",
        }])

    def test_a_file_that_cannot_be_replaced_is_named(self):
        path = f"{LOWBORN}/01 Song 1.mp3"
        self.fake.replace_fails = path
        state = self.send_songs(self.lowborn(1), self.lowborn(2))
        self.assertEqual([f["error"] for f in state["failures"]], [
            f"The Y2 could not write {path}. If the Y2 is playing music by Anberlin, stop playback, "
            "then press Retry failed. Y2 said: Could not replace file"])
        self.assertEqual(state["failures"][0]["kind"], "file_not_written")
        self.assertEqual(state["unsent"], ["Lowborn1"])
        self.assertNotIn("POST /api/create", self.fake.requests)

    def test_missing_parent_folders_are_retried_then_reported_as_a_write_failure(self):
        path = f"{LOWBORN}/01 Song 1.mp3"
        self.fake.replace_fails = path
        self.fake.replace_reply = "Could not create parent directories"
        state = self.send_songs(self.lowborn())
        self.assertEqual(self.fake.requests.count("POST /api/upload"), 2)
        self.assertEqual([(f["kind"], f["error"]) for f in state["failures"]], [(
            "file_not_written",
            f"The Y2 could not write {path}. If the Y2 is playing music by Anberlin, stop playback, "
            "then press Retry failed. Y2 said: Could not create parent directories")])

    def test_missing_folder_levels_are_created_from_the_top_down(self):
        self.fake.mkdirs_fails = self.fake.create_route = True
        self.put_folder("SD Card/Music")
        with mock.patch.object(self.y2, "create_folder", wraps=self.y2.create_folder) as create:
            state = self.send_songs(self.lowborn())
        self.assertEqual(state["failures"], [])
        self.assertEqual(create.call_args_list,
                         [call("SD Card/Music", "Anberlin"), call("SD Card/Music/Anberlin", "Lowborn")])
        self.assertTrue(self.fake.path(f"{LOWBORN}/01 Song 1.mp3").is_file())

    def test_folder_failure_logs_one_warning_with_the_level_that_failed(self):
        self.fake.mkdirs_fails = True
        self.put_folder("SD Card/Music")
        refusal = Y2Error("The Y2 refused the request (400): Bad Request: Could not create the folder")
        with mock.patch.object(self.y2, "create_folder", side_effect=refusal), \
                self.assertLogs("y2bridge", "WARNING") as logs:
            self.send_songs(self.lowborn(1), self.lowborn(2))
        self.assertEqual(logs.output, [
            f"WARNING:y2bridge:Could not create the folder {LOWBORN}. The Y2 said: Could not create the folder. "
            f"Creating SD Card/Music/Anberlin failed: {refusal}. Names like it beside it: []"])

    def test_folder_failure_logs_one_warning_with_the_names_beside_it(self):
        self.fake.mkdirs_fails = self.fake.create_route = True
        self.put_folder("SD Card/Music/Anberlin/LOWBORN")
        upload = Upload(self.lowborn(), f"{LOWBORN}/01 Song 1.mp3", [])
        with mock.patch.object(self.y2, "create_folder"), self.assertLogs("y2bridge", "WARNING") as logs:
            self.send(upload)
        self.assertEqual(logs.output, [
            f"WARNING:y2bridge:Could not create the folder {LOWBORN}. The Y2 said: Could not create the folder. "
            "Names like it beside it: ['LOWBORN']"])

    def test_removal_clears_folders_under_a_differently_spelled_music_folder(self):
        self.put_folder("SD Card/music")
        self.send_songs(self.lowborn())
        path = "SD Card/music/Anberlin/Lowborn/01 Song 1.mp3"
        self.assertIn(path, self.y2.files("SD Card"))
        state = {"done": 0, "failures": [], "current": ""}
        run_removal(state, [path], self.y2)
        self.assertEqual(state["failures"], [])
        self.assertFalse(self.fake.path("SD Card/music/Anberlin").exists())
        self.assertTrue(self.fake.path("SD Card/music").is_dir())

    def test_songs_that_spell_a_new_folder_differently_share_one_spelling(self):
        targets = {"1": "SD Card/Music/Anberlin/A/1.mp3", "2": "SD Card/Music/anberlin/B/2.mp3"}
        self.assertEqual(on_card_spelling(targets, set()),
                         {"1": "SD Card/Music/Anberlin/A/1.mp3", "2": "SD Card/Music/Anberlin/B/2.mp3"})

    def test_an_old_copy_is_replaced_when_the_card_spells_the_music_folder_differently(self):
        old = "SD Card/music/Anberlin/Lowborn/old.mp3"
        song = self.lowborn()
        record = {old: {"kind": "song", "id": song.id, "source": "earlier"}}
        target = "SD Card/music/Anberlin/Lowborn/01 Song 1.mp3"
        uploads = plan_uploads([song], {song.id: target}, record, {old}, lambda *entry: True, {song.id})
        self.assertEqual(uploads[0].replaces, [old])


class JobTest(unittest.TestCase):
    def test_only_one_job_at_a_time(self):
        job = Job()
        job.state["running"] = True
        with self.assertRaises(Busy):
            job.start(1, lambda state: None)


if __name__ == "__main__":
    unittest.main()
