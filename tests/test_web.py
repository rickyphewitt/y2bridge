"""Settings, the Emby client and the request checks of the web app."""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

from app import config, emby
from app.damaged import DamagedFiles
from app.fixes import FixedCovers
from app.library import fingerprint
from app.sync import run_sync
from app.y2 import RECORD_PATH, RECORD_PATHS, Y2Client, Y2Error, player_url
from tests.helpers import MP3_FRAME, FakeY2, asgi_request, make_song
from tests.test_sync import FakeEmby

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

    def test_signature_ignores_the_modification_date(self):
        dated = [emby._song({**EmbyTest.item, "DateModified": f"2027-01-0{day}T00:00:00Z"}) for day in (1, 2)]
        self.assertEqual(dated[0].source_sig, dated[1].source_sig)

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


class SecurityMiddlewareTest(unittest.TestCase):
    def test_every_response_has_browser_security_headers(self):
        expected = {
            "x-frame-options": "DENY",
            "x-content-type-options": "nosniff",
            "referrer-policy": "no-referrer",
        }
        for path in ("/", "/api/job", "/missing"):
            with self.subTest(path=path):
                response = asgi_request(main.app, path)
                self.assertEqual({name: response["headers"].get(name) for name in expected}, expected)

    def test_html_has_the_exact_content_security_policy(self):
        response = asgi_request(main.app, "/")
        expected = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' https: http:; "
                    "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        self.assertEqual(response["headers"].get("content-security-policy"), expected)

    def test_unhandled_error_has_browser_security_headers(self):
        def fail():
            raise RuntimeError("boom")

        api = main.app.app
        api.add_api_route("/unhandled-error", fail)
        self.addCleanup(api.router.routes.remove, api.router.routes[-1])

        async def server(scope, receive, send):
            # The error still reaches the server, which logs it, after the 500 has been sent.
            with self.assertRaisesRegex(RuntimeError, "boom"):
                await main.app(scope, receive, send)

        response = asgi_request(server, "/unhandled-error")
        self.assertEqual(response["status"], 500)
        expected = {
            "x-frame-options": "DENY",
            "x-content-type-options": "nosniff",
            "referrer-policy": "no-referrer",
        }
        self.assertEqual({name: response["headers"].get(name) for name in expected}, expected)

    def test_large_requests_are_refused(self):
        response = asgi_request(main.app, "/api/sync", "POST", b"x" * (6 * 1024 * 1024),
                                include_content_length=False)
        self.assertEqual(response["status"], 413)
        response = asgi_request(main.app, "/api/fix/cover", "POST", b"x" * (12 * 1024 * 1024))
        self.assertEqual(response["status"], 413)


class LibraryRouteTest(unittest.TestCase):
    def test_reload_query_does_not_read_from_emby(self):
        saved = dict(main._songs)
        self.addCleanup(lambda: (main._songs.clear(), main._songs.update(saved)))
        main._songs.clear()
        main._songs["1"] = make_song()
        with mock.patch.object(main.emby, "songs") as read_songs, \
                mock.patch.object(main.emby, "server_id") as read_server:
            response = asgi_request(main.app, "/api/library?reload=true")
        self.assertEqual(response["status"], 200)
        self.assertEqual(json.loads(response["body"])["songs"][0]["id"], "1")
        read_songs.assert_not_called()
        read_server.assert_not_called()


class CoverSelectionTest(unittest.TestCase):
    def test_only_a_cover_from_the_current_remote_list_is_used(self):
        song = make_song(album_id="a1")
        approved = "https://img.example/a.jpg"

        def apply(_chosen, _values, set_cover):
            set_cover("a1")
            return {"changed": 1, "failures": []}

        with mock.patch.object(main, "pick", return_value=[song]), \
                mock.patch.object(main.emby, "remote_covers", return_value=[{"url": approved}]), \
                mock.patch.object(main.emby, "use_remote_cover") as use_cover, \
                mock.patch.object(main, "apply_fix", side_effect=apply):
            main.fix(main.Fix(ids=[song.id], cover_url=approved))
        use_cover.assert_called_once_with("a1", approved)

    def test_an_unlisted_cover_is_refused_before_a_fix(self):
        song = make_song(album_id="a1")
        with mock.patch.object(main, "pick", return_value=[song]), \
                mock.patch.object(main.emby, "remote_covers",
                                  return_value=[{"url": "https://img.example/a.jpg"}]), \
                mock.patch.object(main.emby, "use_remote_cover") as use_cover, \
                mock.patch.object(main, "apply_fix") as apply:
            with self.assertRaises(HTTPException) as raised:
                main.fix(main.Fix(ids=[song.id], values={"genre": "Rock"},
                                  cover_url="http://169.254.169.254/"))
        self.assertEqual((raised.exception.status_code, raised.exception.detail),
                         (400, "Pick a cover from the list"))
        use_cover.assert_not_called()
        apply.assert_not_called()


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

    def test_invalid_folder_list_blocks_uploads_and_deletes(self):
        self.fake.list_response = {"ok": 1}
        song = make_song()
        actions = (
            lambda: main.remove(main.Paths(paths=["SD Card/Music/a.mp3"]), self.y2),
            lambda: main.sync(main.Ids(ids=[song.id]), self.y2),
        )
        for action in actions:
            with self.subTest(action=action), mock.patch.object(main.emby, "songs", return_value=[song]):
                self.fake.requests.clear()
                with self.assertRaisesRegex(Y2Error, "This address is not a Y2 running Classy"):
                    action()
                self.assertFalse(any(request in ("POST /api/upload", "POST /api/delete")
                                     for request in self.fake.requests))

    def test_a_send_is_planned_with_the_card_spelling_of_its_folders(self):
        self.fake.case_insensitive = True
        self.fake.path("SD Card/Music/artist").mkdir(parents=True)
        song = make_song()
        with mock.patch.object(main.emby, "songs", return_value=[song]):
            planned = main.preview(main.Ids(ids=[song.id]), self.y2)["add"]
        self.assertEqual([item["path"] for item in planned], ["SD Card/Music/artist/Album/01 Title.mp3"])

    def test_card_listing_hides_both_record_files(self):
        music = "SD Card/Music/a.mp3"
        self.y2.upload(music, b"music")
        for record in RECORD_PATHS:
            self.y2.upload(record, b'{"version": 1, "files": {}}')
        with mock.patch.object(main, "songs", return_value={}):
            listed = main.card(self.y2)["files"]
        self.assertEqual([item["path"] for item in listed], [music])

    def test_card_listing_skips_invalid_record_entries_without_logging_them(self):
        paths = ["SD Card/private-a.mp3", "SD Card/private-b.mp3"]
        for path in paths:
            self.y2.upload(path, b"music")
        record = {"version": 1, "files": {
            paths[0]: "secret-entry-value",
            paths[1]: {"kind": "song"},
        }}
        self.y2.upload(RECORD_PATH, json.dumps(record).encode())
        with mock.patch.object(main, "songs", return_value={}), self.assertLogs("y2bridge", "WARNING") as logs:
            listed = main.card(self.y2)["files"]
        self.assertEqual([(item["path"], item["state"]) for item in listed],
                         [(paths[0], "other"), (paths[1], "other")])
        self.assertEqual(len(logs.output), 1)
        self.assertIn("2", logs.output[0])
        self.assertNotIn("private", logs.output[0])
        self.assertNotIn("secret-entry-value", logs.output[0])


class CardSpellingRouteTest(unittest.TestCase):
    recorded = "SD Card/Music/Anberlin/Lowborn/01 T.mp3"
    listed = "SD Card/Music/anberlin/Lowborn/01 T.mp3"

    def test_a_song_the_card_spells_differently_is_on_the_player_and_the_record_follows(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        (root / "sd").mkdir()
        fake = FakeY2(root / "sd")
        self.addCleanup(fake.close)
        fake.case_insensitive = True
        y2 = Y2Client(fake.url)
        details = dict(album_artist="Anberlin", album="Lowborn", size=len(MP3_FRAME * 400))
        song = make_song(id="1", title="T", **details)
        new = make_song(id="2", title="U", track=2, **details)
        entry = {"kind": "song", "id": "1", "source": song.source_sig, "size": 5, **fingerprint(io.BytesIO(b"music"))}
        y2.upload(self.listed, b"music")
        y2.write_record({self.recorded: entry})
        saved = dict(main._songs)
        self.addCleanup(lambda: (main._songs.clear(), main._songs.update(saved)))
        main._songs.clear()
        main._songs["1"] = song

        with mock.patch.object(main, "player", return_value=y2):
            shown = main.get_library("192.168.1.50")["songs"][0]
        self.assertEqual((shown["status"], shown["outdated"]), ("on", False))
        with mock.patch.object(main.emby, "songs", return_value=[song, new]):
            uploads = main.plan(["1", "2"], y2)
        self.assertEqual([u.song.id for u in uploads], ["2"])

        state = {"done": 0, "failures": [], "current": ""}
        run_sync(state, uploads, FakeEmby(), y2, FixedCovers(root / "data"), DamagedFiles(root / "data"))
        self.assertEqual(state["failures"], [])
        record = y2.read_record()
        self.assertEqual(record[self.listed], entry)
        self.assertNotIn(self.recorded, record)
        self.assertEqual(fake.files(), ["Music/anberlin/Lowborn/01 T.mp3", "Music/anberlin/Lowborn/02 U.mp3",
                                        "y2bridge-record.json"])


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
