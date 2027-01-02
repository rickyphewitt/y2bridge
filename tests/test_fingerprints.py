"""A card file is the app's only when its bytes are the ones the record says were sent."""
import hashlib
import io
import os
import tempfile
import unittest
from unittest import mock

from app.library import Claim, Upload, fingerprint, matches_card
from app.sync import run_removal, run_sync
from app.y2 import RECORD_DIR
from tests.helpers import JPEG, MP3_FRAME, make_song
from tests.test_sync import FakeEmby, PlayerTest



def left_alone(path):
    return f"Left alone: {path} is not the copy y2bridge sent"


ENVIRONMENT = {"EMBY_URL": "http://emby.test/", "EMBY_API_KEY": "key", "DATA_DIR": tempfile.gettempdir()}

with mock.patch.dict(os.environ, ENVIRONMENT):
    from app import main

SENT = MP3_FRAME * 400
OTHER = b"x" * len(SENT)  # Somebody else's file of the same length.
FOLDER = "SD Card/Music/A/B"
PATH = f"{FOLDER}/01 T.mp3"
HAND = "SD Card/Music/a/B/01 T.mp3"


def entry(data=SENT, song_id="1", sent=1, **changes):
    return {"kind": "song", "id": song_id, "size": len(data), "sent": sent, "source": "s1",
            **fingerprint(io.BytesIO(data)), **changes}


def legacy(song_id="1", **changes):
    return {"kind": "song", "id": song_id, "size": len(SENT), "sent": 1, "source": "s1", **changes}


def song(song_id="1", **changes):
    return make_song(**{"id": song_id, "title": "T", "artist": "A", "album_artist": "A", "album": "B",
                        "size": len(SENT), "cover_id": "a1", **changes})


class CardTest(PlayerTest):
    def setUp(self):
        super().setUp()
        self.fake.case_insensitive = True
        self.source = {}
        patches = (
            mock.patch.object(main.emby, "songs", side_effect=lambda: list(self.source.values())),
            mock.patch.object(main, "songs", side_effect=self.read_source),
            mock.patch.object(main, "player", return_value=self.y2),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def read_source(self, reload=False):
        return dict(self.source)

    def offer(self, *songs):
        self.source = {s.id: s for s in songs}

    def put(self, path, data, record=None):
        self.y2.upload(path, data)
        if record is not None:
            self.y2.write_record(record)

    def sync(self, *ids, leaving=()):
        state = self.send(*main.plan(list(ids), self.y2))
        self.assert_reported(state, leaving)

    def remove(self, *paths, ids=None, leaving=()):
        state = {"done": 0, "failures": [], "current": ""}
        run_removal(state, list(paths), self.y2, ids)
        self.assert_reported(state, leaving)

    def assert_reported(self, state, leaving):
        self.assertEqual([f["error"] for f in state["failures"]], [left_alone(path) for path in leaving])

    def read(self, path):
        return self.fake.path(path).read_bytes()

    def shown(self):
        return {s["id"]: (s["status"], s["outdated"]) for s in main.get_library("192.168.1.50")["songs"]}

    def offered_for_removal(self, *ids):
        return main.remove_preview(main.Ids(ids=list(ids)), self.y2)["paths"]

    def assert_fingerprint(self, item, data):
        self.assertEqual((item["size"], item["head"], item["sha256"]),
                         (len(data), hashlib.sha256(data[:65_536]).hexdigest(), hashlib.sha256(data).hexdigest()))


class FingerprintTest(unittest.TestCase):
    def test_covers_the_start_and_the_whole(self):
        for data in (b"", b"short", bytes(range(256)) * 10_000):
            with self.subTest(len(data)):
                self.assertEqual(fingerprint(io.BytesIO(data)), {
                    "head": hashlib.sha256(data[:65_536]).hexdigest(), "sha256": hashlib.sha256(data).hexdigest()})

    def test_without_a_fingerprint_only_the_exact_name_and_length_may_be_written(self):
        def read_start(path, size, count):
            self.assertEqual(count, 0)
            return b"" if size == len(SENT) else None

        self.assertIs(matches_card(legacy(), PATH, PATH, read_start), Claim.OURS)
        self.assertIs(matches_card(legacy(), PATH, HAND, read_start), Claim.HELD)
        self.assertIs(matches_card(legacy(size=1), PATH, PATH, read_start), Claim.FOREIGN)
        self.assertIs(matches_card(legacy(size=1), PATH, HAND, read_start), Claim.FOREIGN)


class SentRecordTest(CardTest):
    def test_songs_and_covers_are_recorded_with_what_was_sent_without_reading_them_back(self):
        self.offer(song())
        self.sync("1")
        record = self.y2.read_record()
        self.assertEqual(sorted(record), [PATH, f"{FOLDER}/cover.jpg"])
        for path, item in record.items():
            self.assert_fingerprint(item, self.read(path))
        self.assertEqual(self.fake.file_reads, [])

    def test_a_song_recorded_without_a_fingerprint_gains_one_when_sent_again(self):
        self.put(PATH, SENT, {PATH: legacy(source="old")})
        self.offer(song())
        self.sync("1")
        self.assert_fingerprint(self.y2.read_record()[PATH], SENT)


class HandCopyTest(CardTest):
    """The app's file was deleted by hand, and another copied under a folder that differs only in case."""

    def setUp(self):
        super().setUp()
        self.put(HAND, OTHER, {PATH: entry()})
        self.offer(song(source_sig="s2"))

    def test_is_listed_as_added_by_hand(self):
        listed = main.card(self.y2)["files"]
        self.assertEqual([(f["path"], f["state"]) for f in listed], [(HAND, "other")])
        self.assertEqual(self.shown(), {"1": ("off", False)})

    def test_is_not_deleted_by_a_removal_of_the_song(self):
        self.remove(*self.offered_for_removal("1"), ids={"1"}, leaving=[HAND])
        self.assertEqual(self.read(HAND), OTHER)

    def test_is_not_written_over_and_the_entry_is_dropped(self):
        self.sync("1", leaving=[HAND])
        self.assertEqual(self.read(HAND), OTHER)
        record = self.y2.read_record()
        self.assertNotIn(PATH, record)
        self.assertNotIn(HAND, record)
        self.assertIn("SD Card/Music/a/B/01 T (1).mp3", record)

    def test_a_check_reads_only_the_start_of_the_file(self):
        self.shown()
        main.card(self.y2)
        self.assertEqual(self.fake.file_reads, [(HAND, 65_536)] * 2)


class ExactPathTest(CardTest):
    def test_a_replaced_file_at_the_recorded_path_is_left_alone_and_forgotten(self):
        self.put(PATH, OTHER, {PATH: entry()})
        self.offer(song(source_sig="s2"))
        self.remove(*self.offered_for_removal("1"), ids={"1"}, leaving=[PATH])
        self.assertEqual(self.read(PATH), OTHER)
        self.assertNotIn(PATH, self.y2.read_record())
        self.put(PATH, OTHER, {PATH: entry()})
        self.sync("1", leaving=[PATH])
        self.assertEqual(self.read(PATH), OTHER)
        self.assertNotIn(PATH, self.y2.read_record())

    def test_a_file_that_changes_after_planning_is_not_written_over(self):
        self.put(PATH, SENT, {PATH: entry()})
        self.offer(song(source_sig="s2"))
        uploads = main.plan(["1"], self.y2)
        self.put(PATH, OTHER)
        self.assert_reported(self.send(*uploads), [PATH])
        self.assertEqual(self.read(PATH), OTHER)
        self.assertEqual(self.read(f"{FOLDER}/01 T (1).mp3"), SENT)

    def test_an_old_copy_that_is_no_longer_the_apps_is_not_deleted(self):
        old = f"{FOLDER}/old.mp3"
        self.put(old, OTHER, {old: entry(source="old")})
        self.assert_reported(self.send(Upload(song(), PATH, [old])), [old])
        self.assertEqual(self.read(old), OTHER)
        self.assertNotIn(old, self.y2.read_record())

    def test_each_check_is_logged_with_its_path_and_result(self):
        self.put(HAND, SENT, {PATH: entry()})
        self.offer(song())
        with self.assertLogs("y2bridge", "DEBUG") as logs:
            self.shown()
        self.put(HAND, OTHER)
        with self.assertLogs("y2bridge", "DEBUG") as changed:
            self.shown()
        self.assertEqual(logs.output + changed.output, [
            f"DEBUG:y2bridge:Checked {HAND}: matches the record",
            f"DEBUG:y2bridge:Checked {HAND}: does not match the record"])


class OtherSpellingWithoutFingerprintTest(CardTest):
    """An entry without a fingerprint, for a file the card lists in another case."""

    def setUp(self):
        super().setUp()
        self.put(HAND, SENT, {PATH: legacy()})
        self.offer(song(cover_id=None))
        patch = mock.patch.object(main.damaged_files, "current", return_value={})
        patch.start()
        self.addCleanup(patch.stop)

    def preview(self):
        return main.preview(main.Ids(ids=["1"]), self.y2)

    def assert_left_alone(self):
        self.assertEqual(self.y2.files(RECORD_DIR), {HAND, "SD Card/y2bridge-record.json"})
        self.assertEqual(self.read(HAND), SENT)
        self.assertEqual(self.y2.read_record(), {PATH: legacy()})

    def test_the_song_is_on_the_player_and_is_not_sent_again(self):
        with mock.patch.object(self.y2, "read_start", wraps=self.y2.read_start) as read_start:
            self.assertEqual(self.shown(), {"1": ("on", False)})
            self.assertEqual((self.preview()["add"], self.preview()["notes"]), ([], []))
            self.sync("1")
        self.assertEqual({count for _, _, count in (c.args for c in read_start.call_args_list)}, {0})
        self.assert_left_alone()

    def test_a_changed_song_asks_for_the_old_copy_to_be_removed(self):
        self.offer(song(cover_id=None, source_sig="s2"))
        self.assertEqual(self.shown(), {"1": ("on", True)})
        planned = self.preview()
        self.assertEqual((planned["add"], planned["remove"], planned["notes"]), (
            [], [], [f"Remove the old copy at {HAND} on the SD card page to send the new one"]))
        self.sync("1")
        self.assert_left_alone()

    def test_is_listed_as_the_song_and_not_offered_for_removal(self):
        self.assertEqual([(f["path"], f["state"], f["id"]) for f in main.card(self.y2)["files"]],
                         [(HAND, "synced", "1")])
        self.assertEqual(self.offered_for_removal("1"), [])

    def test_the_user_can_remove_it_and_then_send_the_new_one(self):
        self.offer(song(cover_id=None, source_sig="s2"))
        self.remove(HAND)
        self.assertEqual(self.y2.read_record(), {})
        self.sync("1")
        self.assertEqual(self.shown(), {"1": ("on", False)})

    def test_matching_it_makes_it_the_apps_copy(self):
        main.match(main.Links(links=[main.Link(path=HAND, id="1")]), self.y2)
        self.assertEqual(list(self.y2.read_record()), [HAND])
        self.assertEqual(self.offered_for_removal("1"), [HAND])

    def test_another_song_planned_at_that_name_does_not_write_over_it(self):
        self.offer(song("9", cover_id=None))
        self.sync("9")
        self.assertEqual(self.read(HAND), SENT)
        self.assertEqual(sorted(self.y2.read_record()), sorted([PATH, "SD Card/Music/a/B/01 T (9).mp3"]))


class TwoEntriesTest(CardTest):
    lower = f"{FOLDER}/01 t.mp3"

    def check(self, upper, lower, winner):
        self.put(PATH, SENT, {PATH: upper, self.lower: lower})
        self.offer(song("1"), song("2"))
        self.assertEqual({i for i, (status, _) in self.shown().items() if status == "on"}, {winner})
        self.remove(*self.offered_for_removal(winner))
        self.assertEqual(self.y2.read_record(), {})
        self.assertEqual(self.y2.files(RECORD_DIR), {"SD Card/y2bridge-record.json"})

    def test_only_the_entry_that_matches_the_bytes_remains(self):
        self.check(entry(OTHER, "1", sent=9), entry(SENT, "2", sent=1), "2")

    def test_when_both_match_the_one_sent_last_remains(self):
        self.check(entry(SENT, "1", sent=1), entry(SENT, "2", sent=9), "2")

    def test_sending_a_file_drops_other_spellings_of_its_name(self):
        self.y2.write_record({self.lower: entry()})
        self.assertEqual(self.send(Upload(song(cover_id=None), PATH, []))["failures"], [])
        self.assertEqual(list(self.y2.read_record()), [PATH])


class CoverTest(CardTest):
    listed = f"{FOLDER}/Cover.jpg"

    def put_album(self, cover: bytes):
        record = {PATH: entry(), f"{FOLDER}/cover.jpg": entry(JPEG, "a1", kind="cover")}
        self.put(PATH, SENT, record)
        self.put(self.listed, cover)

    def test_the_apps_cover_goes_with_the_last_song_in_any_spelling(self):
        self.put_album(JPEG)
        self.remove(PATH)
        self.assertEqual(self.y2.files(RECORD_DIR), {"SD Card/y2bridge-record.json"})
        self.assertEqual(self.y2.read_record(), {})

    def test_another_picture_of_the_same_length_stays(self):
        self.put_album(b"y" * len(JPEG))
        self.remove(PATH)
        self.assertIn(self.listed, self.y2.files(RECORD_DIR))
        self.assertEqual(self.y2.read_record(), {})

    def test_another_picture_is_not_written_over(self):
        for record in ({}, {f"{FOLDER}/cover.jpg": entry(JPEG, "a1", kind="cover")}):
            with self.subTest(recorded=bool(record)):
                self.put(self.listed, b"y" * len(JPEG), record)
                self.assertEqual(self.send(Upload(song(), PATH, []))["failures"], [])
                self.assertEqual(self.read(self.listed), b"y" * len(JPEG))
                self.assertEqual(list(self.y2.read_record()), [PATH])
                self.y2.delete_file(PATH)


class ReplacedCoverTest(CardTest):
    """Another picture of the same length was put where the app's cover was, under the same name."""
    cover = f"{FOLDER}/cover.jpg"
    picture = b"y" * len(JPEG)

    def setUp(self):
        super().setUp()
        self.put(PATH, SENT, {PATH: entry(), self.cover: entry(JPEG, "a1", kind="cover")})
        self.put(self.cover, self.picture)

    def assert_left_in_place(self):
        self.assertEqual(self.read(self.cover), self.picture)
        self.assertNotIn(self.cover, self.y2.read_record())

    def test_a_send_does_not_write_over_it(self):
        self.assert_reported(self.send(Upload(song(), PATH, [])), [self.cover])
        self.assert_left_in_place()

    def test_removing_the_last_song_does_not_delete_it(self):
        self.remove(PATH, ids={"1"}, leaving=[self.cover])
        self.assertNotIn(PATH, self.y2.files(RECORD_DIR))
        self.assert_left_in_place()


class BulkRemovalTest(CardTest):
    def test_the_preview_reads_nothing_and_the_job_reads_each_file_once(self):
        paths = [f"{FOLDER}/{n:03} T.mp3" for n in range(100)]
        ids = [str(n) for n in range(100)]
        for path in paths:
            self.put(path, SENT)
        self.put(paths[7], OTHER, {path: entry(song_id=i) for path, i in zip(paths, ids)})
        self.offer(*(song(i) for i in ids))
        self.assertEqual(self.offered_for_removal(*ids), paths)
        self.assertNotIn("GET /api/file", self.fake.requests)
        self.remove(*paths, ids=set(ids), leaving=[paths[7]])
        self.assertEqual(self.fake.file_reads, [(path, 65_536) for path in paths])
        self.assertEqual(self.y2.files(RECORD_DIR), {paths[7], "SD Card/y2bridge-record.json"})
        self.assertEqual(self.y2.read_record(), {})

    def test_a_file_recorded_for_another_song_is_not_deleted(self):
        self.put(PATH, SENT, {PATH: entry(song_id="2")})
        self.remove(PATH, ids={"1"}, leaving=[PATH])
        self.assertEqual(self.read(PATH), SENT)
        self.assertEqual(self.y2.read_record(), {PATH: entry(song_id="2")})

    def test_the_card_page_removes_a_file_whatever_it_holds(self):
        self.put(PATH, OTHER, {PATH: entry()})
        self.remove(PATH)
        self.assertNotIn(PATH, self.y2.files(RECORD_DIR))


class SendPreviewTest(CardTest):
    def test_a_preview_reads_no_file_contents(self):
        self.put(PATH, OTHER, {PATH: entry(), HAND.replace("01", "02"): entry(song_id="2")})
        self.put(HAND.replace("01", "02"), OTHER)
        self.offer(song("1", source_sig="s2"), song("2", source_sig="s2"))
        with mock.patch.object(self.y2, "read_start", wraps=self.y2.read_start) as read_start:
            main.plan(["1", "2"], self.y2)
        self.assertEqual([count for _, _, count in (c.args for c in read_start.call_args_list)], [0])


class RemovalAnswerTest(CardTest):
    def answer(self, *ids):
        return main.remove_preview(main.Ids(ids=list(ids)), self.y2)

    def test_says_when_every_song_is_there_only_under_another_spelling(self):
        self.put(HAND, SENT, {PATH: legacy()})
        self.offer(song("1"), song("2"))
        self.assertEqual(self.answer("1"), {"paths": [], "other_spelling": True})
        self.assertEqual(self.answer("1", "2"), {"paths": [], "other_spelling": False})
        self.assertEqual(self.answer("2"), {"paths": [], "other_spelling": False})


class DifferentlySpelledFolderTest(CardTest):
    def test_removal_forgets_the_entry_recorded_under_another_spelling(self):
        self.put(HAND, SENT, {PATH: entry()})
        self.remove(HAND)
        self.assertEqual(self.y2.read_record(), {})

    def test_matching_a_file_replaces_the_entry_recorded_under_another_spelling(self):
        self.put(HAND, SENT, {PATH: entry()})
        self.offer(song("2"))
        main.match(main.Links(links=[main.Link(path=HAND, id="2")]), self.y2)
        record = self.y2.read_record()
        self.assertEqual([(path, item["id"]) for path, item in record.items()], [(HAND, "2")])


class ReplacedSourceTest(CardTest):
    def test_a_changed_file_is_written_over_its_copy(self):
        self.offer(song(cover_id=None))
        self.sync("1")
        longer = MP3_FRAME * 500
        self.offer(song(cover_id=None, size=len(longer), source_sig="s2"))
        self.assertEqual(self.shown(), {"1": ("on", True)})
        state = self.send(*main.plan(["1"], self.y2), emby=FakeEmby(longer))
        self.assertEqual(state["failures"], [])
        self.assertEqual(self.y2.files(), {PATH})
        self.assert_fingerprint(self.y2.read_record()[PATH], longer)

    def test_a_song_back_under_a_new_id_takes_over_the_old_copy(self):
        self.put(PATH, SENT, {PATH: entry(song_id="7", source="old")})
        self.offer(song("9", cover_id=None))
        with mock.patch.object(main.damaged_files, "current", return_value={}):
            planned = main.preview(main.Ids(ids=["9"]), self.y2)["add"]
        self.assertEqual([(f["path"], f["takes_over"]) for f in planned], [(PATH, PATH)])
        self.sync("9")
        self.assertEqual(self.y2.files(), {PATH})
        self.assertEqual({p: e["id"] for p, e in self.y2.read_record().items()}, {PATH: "9"})

    def test_taking_over_never_writes_over_a_hand_copy(self):
        self.put(PATH, OTHER, {PATH: entry(song_id="7")})
        self.offer(song("9", cover_id=None))
        self.sync("9", leaving=[PATH])
        self.assertEqual(self.read(PATH), OTHER)
        self.assertEqual({p: e["id"] for p, e in self.y2.read_record().items()}, {f"{FOLDER}/01 T (9).mp3": "9"})

    def test_a_matched_file_and_one_without_a_fingerprint_are_not_taken_over(self):
        beside = f"{FOLDER}/01 T (9).mp3"
        for name, item in (("matched", legacy("7", matched=True)),
                           ("matched with a fingerprint", entry(song_id="7", matched=True)),
                           ("without a fingerprint", legacy("7"))):
            with self.subTest(name):
                self.put(PATH, OTHER, {PATH: item})
                self.offer(song("9", cover_id=None))
                uploads = main.plan(["9"], self.y2)
                self.assertEqual([(u.path, u.takes_over) for u in uploads], [(beside, None)])
                self.assert_reported(self.send(*uploads), [])
                self.assertEqual(self.read(PATH), OTHER)
                self.assertEqual(self.read(beside), SENT)
                self.y2.delete_file(beside)

    def test_a_missing_old_copy_needs_no_suffix(self):
        self.y2.write_record({PATH: entry(song_id="7")})
        self.offer(song("9", cover_id=None))
        uploads = main.plan(["9"], self.y2)
        self.assertEqual([(u.path, u.takes_over) for u in uploads], [(PATH, None)])
        self.assertEqual(self.send(*uploads)["failures"], [])
        self.assertEqual({p: e["id"] for p, e in self.y2.read_record().items()}, {PATH: "9"})


if __name__ == "__main__":
    unittest.main()
