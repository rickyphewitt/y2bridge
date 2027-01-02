import time
import unittest

from app import library
from tests.helpers import make_song


def proven(recorded, listed, entry):
    """Stands for a card file that holds exactly what the entry describes."""
    return True


class TranscodeRuleTest(unittest.TestCase):
    def test_high_bitrate_or_unplayable_is_transcoded(self):
        for changes in ({"bitrate": 320_001}, {"path": "/m/a.wma"}, {"codec": "wmav2"}):
            with self.subTest(changes):
                self.assertTrue(library.needs_transcode(make_song(**changes)))

    def test_playable_at_or_below_limit_is_kept(self):
        for changes in ({"bitrate": 320_000}, {"path": "/m/a.wav", "codec": "pcm_s16le"},
                        {"path": "/m/a.m4a", "codec": "alac"}):
            with self.subTest(changes):
                self.assertFalse(library.needs_transcode(make_song(**changes)))

    def test_estimate_uses_duration_only_when_transcoding(self):
        self.assertEqual(library.estimated_size(make_song(bitrate=900_000, duration=10)), 400_000)
        self.assertEqual(library.estimated_size(make_song(size=1234)), 1234)


class MissingFieldsTest(unittest.TestCase):
    def test_reports_each_empty_field_and_cover(self):
        self.assertEqual(library.missing_fields({"title": "t", "artist": "a", "album": "b"}, False),
                         ["track", "year", "genre", "cover"])


class PathTest(unittest.TestCase):
    def test_safe_name_replaces_characters_fat_rejects(self):
        self.assertEqual(library.safe_name('a<b>:c"/\\|?*d. '), "a_b__c______d")
        self.assertEqual(library.safe_name(".."), "_")
        self.assertEqual(len(library.safe_name("x" * 300)), 100)

    def test_layout_and_disc_prefix(self):
        songs = [make_song(id="1", disc=1), make_song(id="2", disc=2, title="Other")]
        paths = library.target_paths(songs)
        self.assertEqual(paths["1"], "SD Card/Music/Artist/Album/1-01 Title.mp3")
        self.assertEqual(paths["2"], "SD Card/Music/Artist/Album/2-01 Other.mp3")

    def test_names_differing_only_in_case_do_not_collide(self):
        paths = library.target_paths([make_song(id="1"), make_song(id="2", title="TITLE")])
        self.assertEqual(len({p.casefold() for p in paths.values()}), 2)

    def test_transcoded_song_gets_mp3_extension(self):
        path = library.target_paths([make_song(path="/m/a.flac", bitrate=900_000)])["1"]
        self.assertTrue(path.endswith("01 Title.mp3"))


class PlanTimeTest(unittest.TestCase):
    def test_planning_many_songs_for_a_full_card_is_quick(self):
        record = {f"SD Card/Music/Old/{n}.mp3": {"kind": "song", "id": f"old{n}", "source": "s1", "head": "x"}
                  for n in range(14_000)}
        songs = [make_song(id=f"new{n}") for n in range(500)]
        targets = {song.id: f"SD Card/Music/New/{song.id}.mp3" for song in songs}
        files, known = set(record), {song.id for song in songs} | {e["id"] for e in record.values()}
        start = time.perf_counter()
        uploads = library.plan_uploads(songs, targets, library.on_card_paths(record, files, proven), files, known)
        elapsed = time.perf_counter() - start
        self.assertEqual(len(uploads), 500)
        # Far above what an index takes, and far below a scan of the card for every song.
        self.assertLess(elapsed, 1.0)


class PlanTest(unittest.TestCase):
    target = "SD Card/Music/Artist/Album/01 Title.mp3"

    def plan(self, record, files, **changes):
        song = make_song(**changes)
        return library.plan_uploads([song], {song.id: self.target}, record, files, {song.id})

    def entry(self, **changes):
        return {"kind": "song", "id": "1", "source": "s1", **changes}

    def test_sends_a_new_song(self):
        self.assertEqual([u.path for u in self.plan({}, set())], [self.target])

    def test_skips_a_song_already_sent(self):
        self.assertEqual(self.plan({self.target: self.entry()}, {self.target}), [])

    def test_resends_when_missing_or_changed(self):
        self.assertEqual(len(self.plan({self.target: self.entry()}, set())), 1)
        self.assertEqual(len(self.plan({self.target: self.entry(source="old")}, {self.target})), 1)

    def test_a_changed_song_is_written_over_its_file_in_the_cards_spelling(self):
        listed = "SD Card/Music/Artist/Album/01 title.mp3"
        upload = self.plan({listed: self.entry(source="old")}, {listed})[0]
        self.assertEqual((upload.path, upload.replaces), (listed, []))

    def test_replaces_the_copy_at_an_old_path(self):
        old = "SD Card/Music/Artist/Album/01 Old.mp3"
        upload = self.plan({old: self.entry(source="old")}, {old})[0]
        self.assertEqual(upload.replaces, [old])

    def test_does_not_replace_recorded_paths_outside_the_music_tree(self):
        for old in ("SD Card/Notes/keep.mp3", "SD Card/Music/../keep.mp3", "SD Card/Music/./keep.mp3"):
            with self.subTest(old=old):
                upload = self.plan({old: self.entry(source="old")}, {old})[0]
                self.assertEqual(upload.replaces, [])

    def test_never_overwrites_a_file_it_did_not_send(self):
        upload = self.plan({}, {self.target})[0]
        self.assertTrue(upload.path.endswith("01 Title (1).mp3"))


class DeviceViewTest(unittest.TestCase):
    def test_sent_songs_ignores_vanished_files(self):
        record = {"a": {"kind": "song", "id": "1"}, "b": {"kind": "song", "id": "2"}}
        self.assertEqual(library.sent_songs(record, {"a"}), {"1": ["a"]})

    def test_a_recorded_path_counts_when_the_card_spells_it_differently(self):
        record = {"SD Card/Music/Artist/a.mp3": {"kind": "song", "id": "1", "matched": True}}
        files = {"SD Card/Music/artist/a.mp3"}
        spelled = library.on_card_paths(record, files, proven)
        self.assertEqual(library.sent_songs(spelled, files), {"1": ["SD Card/Music/artist/a.mp3"]})
        self.assertEqual(spelled,
                         {"SD Card/Music/artist/a.mp3": {"kind": "song", "id": "1", "matched": True}})
        self.assertEqual(list(record), ["SD Card/Music/Artist/a.mp3"])
        self.assertEqual(library.card_files(spelled, files, [make_song()])[0]["state"], "synced")

    def test_two_entries_for_one_file_leave_the_one_sent_last(self):
        record = {"SD Card/A.mp3": {"id": "1", "sent": 2}, "SD Card/a.mp3": {"id": "2", "sent": 1}}
        self.assertEqual(library.on_card_paths(record, {"SD Card/a.mp3"}, proven),
                         {"SD Card/a.mp3": {"id": "1", "sent": 2}})

    def test_two_entries_for_one_file_leave_only_the_one_that_proves_it(self):
        record = {"SD Card/A.mp3": {"id": "1", "sent": 2}, "SD Card/a.mp3": {"id": "2", "sent": 1}}
        spelled = library.on_card_paths(record, {"SD Card/a.mp3"}, lambda recorded, listed, entry: entry["id"] == "2")
        self.assertEqual(spelled, {"SD Card/a.mp3": {"id": "2", "sent": 1}})

    def test_names_the_card_keeps_apart_are_not_matched(self):
        record = {"SD Card/Straße.mp3": {"kind": "song", "id": "1"}}
        self.assertEqual(library.on_card_paths(record, {"SD Card/Strasse.mp3"}, proven), record)

    def test_card_files_are_labelled_by_how_they_relate_to_the_sync(self):
        record = {"SD Card/a.mp3": {"kind": "song", "id": "1"}, "SD Card/gone.mp3": {"kind": "song", "id": "9"},
                  "SD Card/cover.jpg": {"kind": "cover", "id": "a1"}}
        found = library.card_files(record, {*record, "SD Card/notes.txt"}, [make_song()])
        self.assertEqual([(f["path"], f["state"]) for f in found],
                         [("SD Card/a.mp3", "synced"), ("SD Card/cover.jpg", "cover"),
                          ("SD Card/gone.mp3", "other"), ("SD Card/notes.txt", "other")])


class GuessTest(unittest.TestCase):
    songs = [make_song(id="1", title="Boiled Frogs", album_artist="Alexisonfire", album="Crisis"),
             make_song(id="2", title="Frogs", album_artist="Other", album="Pond")]

    def guess(self, path, songs=None):
        return library.guess_songs([path], songs or self.songs).get(path)

    def test_matches_names_with_prefixes_and_separators(self):
        self.assertEqual(self.guess("SD Card/x/Alexisonfire-04.Boiled_Frogs.flac"), "1")
        self.assertEqual(self.guess("SD Card/Alexisonfire/Crisis/04 Boiled Frogs.mp3"), "1")

    def test_needs_the_artist_or_album_in_the_path(self):
        self.assertIsNone(self.guess("SD Card/Music/Boiled Frogs.mp3"))

    def test_leaves_a_tie_for_the_user(self):
        twin = make_song(id="3", title="Boiled Frogs", album_artist="Alexisonfire", album="Crisis")
        self.assertIsNone(self.guess("SD Card/Crisis/Boiled Frogs.mp3", [*self.songs, twin]))

    def test_leftover_and_non_music_files_are_not_audio(self):
        self.assertFalse(library.is_audio("SD Card/._song.mp3"))
        self.assertFalse(library.is_audio("SD Card/video.mkv"))


if __name__ == "__main__":
    unittest.main()
