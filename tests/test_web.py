"""Settings, the Emby client and the request checks of the web app."""
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

from app import config, emby
from app.y2 import RECORD_PATHS, Y2Client, player_url
from tests.helpers import FakeY2

ENVIRONMENT = {"EMBY_URL": "http://emby.test/", "EMBY_API_KEY": "key", "DATA_DIR": tempfile.gettempdir()}

with mock.patch.dict(os.environ, ENVIRONMENT):
    from app import main


class ConfigTest(unittest.TestCase):
    def test_loads_and_trims(self):
        with mock.patch.dict(os.environ, ENVIRONMENT, clear=True):
            self.assertEqual(config.load().emby_url, "http://emby.test")

    def test_refuses_missing_or_bad_values(self):
        for changes in ({"EMBY_API_KEY": ""}, {"EMBY_URL": "ftp://emby"}, {"EMBY_URL": "emby"}):
            with self.subTest(changes), mock.patch.dict(os.environ, {**ENVIRONMENT, **changes}, clear=True):
                with self.assertRaises(SystemExit):
                    config.load()


class EmbyTest(unittest.TestCase):
    item = {"Id": 7, "Name": "Song", "Path": "/m/a.flac", "Artists": ["A"], "Album": "B", "AlbumId": "9",
            "IndexNumber": 2, "RunTimeTicks": 100_000_000,
            "MediaSources": [{"Container": "flac", "Bitrate": 1_000_000, "Size": 5,
                              "MediaStreams": [{"Type": "Audio", "Codec": "flac", "BitRate": 900_000}]}]}

    def test_maps_an_item_to_a_song(self):
        song = emby._song(self.item)
        self.assertEqual((song.id, song.album_artist, song.bitrate, song.duration), ("7", "A", 900_000, 10.0))
        self.assertEqual(song.missing, ["year", "genre", "cover"])

    def test_sends_the_key_as_a_header_not_in_the_address(self):
        with mock.patch("urllib.request.urlopen", side_effect=lambda *a, **k: io.BytesIO(b'{"Items": []}')) as urlopen:
            emby.EmbyClient("http://emby.test", "secret").songs()
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_header("X-emby-token"), "secret")
        self.assertNotIn("secret", request.full_url)

    def test_unreachable_server_is_reported(self):
        with mock.patch("urllib.request.urlopen", side_effect=OSError):
            with self.assertRaisesRegex(emby.EmbyError, "Cannot reach Emby"):
                emby.EmbyClient("http://emby.test", "k").songs()


class EmbyCoverTest(unittest.TestCase):
    def test_folder_picture_counts_as_a_cover(self):
        item = {**EmbyTest.item, "ParentId": "3"}
        song = emby._song(item, {"3": "tag"})
        self.assertEqual(song.cover_id, "3")
        self.assertNotIn("cover", song.missing)

    def test_keeps_the_artist_id_for_links(self):
        self.assertEqual(emby._song({**EmbyTest.item, "AlbumArtists": [{"Name": "A", "Id": 4}]}).artist_id, "4")
        self.assertIsNone(emby._song(EmbyTest.item).artist_id)

    def test_signature_follows_values_and_cover(self):
        base = emby._song(EmbyTest.item).source_sig
        self.assertNotEqual(emby._song({**EmbyTest.item, "Name": "Other"}).source_sig, base)
        self.assertNotEqual(emby._song({**EmbyTest.item, "AlbumPrimaryImageTag": "t"}).source_sig, base)
        self.assertEqual(emby._song(dict(EmbyTest.item)).source_sig, base)


class PlayerAddressTest(unittest.TestCase):
    def test_accepts_a_home_network_address_and_adds_the_port(self):
        self.assertEqual(player_url(" 192.168.1.50 "), "http://192.168.1.50:8080")
        self.assertEqual(player_url("http://10.0.0.7:9000/"), "http://10.0.0.7:9000")

    def test_refuses_everything_else(self):
        for text in ("", "8.8.8.8", "127.0.0.1", "169.254.169.254", "https://192.168.1.5", "192.168.1.5/x",
                     "user@192.168.1.5", "192.168.1.5:99999"):
            with self.subTest(text), self.assertRaises(ValueError):
                player_url(text)


class CoverRouteTest(unittest.TestCase):
    def cover(self, **arguments):
        song = emby._song({**EmbyTest.item, "AlbumPrimaryImageTag": "t"})
        with mock.patch.object(main, "album_tracks", return_value=[song]), \
                mock.patch.object(main.emby, "cover", return_value=b"jpg") as fetch:
            response = main.album_cover(song.album_id, **arguments)
        return response, fetch.call_args.args

    def test_fetches_the_asked_size(self):
        self.assertEqual(self.cover(size=80, v="")[1], ("9", 80))

    def test_only_versioned_addresses_are_cached(self):
        self.assertIn("max-age", self.cover(size=80, v="abc")[0].headers["cache-control"])
        self.assertEqual(self.cover(size=80, v="")[0].headers["cache-control"], "no-cache")


class HostCheckTest(unittest.TestCase):
    def test_addresses_and_local_names_are_trusted(self):
        for host in ("192.168.1.5:8330", "[::1]:8330", "localhost:8330", "nas:8330", "nas.local", "box.home.arpa"):
            with self.subTest(host):
                self.assertTrue(main.trusted_host(host))

    def test_public_names_are_refused_unless_listed(self):
        for host in ("evil.example:8330", "evil.example.", "nas.local.evil.example", ""):
            with self.subTest(host):
                self.assertFalse(main.trusted_host(host))
        listed = config.Config("http://e", "k", None, frozenset({"music.example.com"}))
        with mock.patch.object(main, "settings", listed):
            self.assertTrue(main.trusted_host("music.example.com:443"))


class RemovalRouteTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        (root / "sd").mkdir()
        self.fake = FakeY2(root / "sd")
        self.addCleanup(self.fake.close)
        self.y2 = Y2Client(self.fake.url)

    def test_remove_refuses_either_record_before_deleting_any_file(self):
        music = "SD Card/Music/a.mp3"
        self.y2.upload(music, b"music")
        for record in sorted(RECORD_PATHS):
            with self.subTest(record=record):
                self.y2.upload(record, b'{"version": 1, "files": {}}')
                self.fake.requests.clear()
                with self.assertRaises(HTTPException) as raised:
                    main.remove(main.Paths(paths=[music, record]), self.y2)
                self.assertEqual((raised.exception.status_code, raised.exception.detail),
                                 (400, "The app's record cannot be removed"))
                self.assertTrue({music, record}.issubset(self.y2.files("SD Card")))
                self.assertNotIn("POST /api/delete", self.fake.requests)

    def test_card_listing_hides_both_record_files(self):
        music = "SD Card/Music/a.mp3"
        self.y2.upload(music, b"music")
        for record in RECORD_PATHS:
            self.y2.upload(record, b'{"version": 1, "files": {}}')
        with mock.patch.object(main, "songs", return_value={}):
            listed = main.card(self.y2)["files"]
        self.assertEqual([item["path"] for item in listed], [music])


class RequestCheckTest(unittest.TestCase):
    def test_values_are_trimmed_and_empty_ones_dropped(self):
        self.assertEqual(main.checked_values({"title": " T ", "genre": ""}, 1), {"title": "T"})

    def test_bad_values_are_refused(self):
        for values, count in (({"path": "x"}, 1), ({"year": "19x9"}, 1), ({"year": "12345"}, 1),
                              ({"title": "T"}, 2), ({"track": "1"}, 2)):
            with self.subTest(values=values, count=count), self.assertRaises(HTTPException):
                main.checked_values(values, count)


if __name__ == "__main__":
    unittest.main()
