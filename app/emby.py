"""Client for the parts of the Emby HTTP API the app uses."""
import base64
import hashlib
import json
import shutil
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import quote, urlencode

from .library import BITRATE_LIMIT, UNKNOWN_ALBUM, UNKNOWN_ARTIST, Song, missing_fields

DEVICE_ID = "y2bridge"


class EmbyError(Exception):
    pass


class EmbyClient:
    def __init__(self, url: str, api_key: str, timeout: float = 600):
        self._url, self._key, self._timeout = url, api_key, timeout

    def _open(self, method: str, path: str, params: dict | None = None,
              data: bytes | None = None, content_type: str = "application/json"):
        url = self._url + path + (f"?{urlencode(params)}" if params else "")
        headers = {"X-Emby-Token": self._key, "Accept": "*/*"}
        if data is not None:
            headers["Content-Type"] = content_type
        try:
            request = urllib.request.Request(url, data=data, headers=headers, method=method)
            return urllib.request.urlopen(request, timeout=self._timeout)
        except urllib.error.HTTPError as error:
            raise EmbyError(f"Emby answered {error.code} for {path}") from error
        except OSError as error:
            raise EmbyError("Cannot reach Emby") from error

    def _bytes(self, method: str, path: str, params=None, body=None) -> bytes:
        data = None if body is None else json.dumps(body).encode()
        with self._open(method, path, params, data) as response:
            return response.read()

    def _json(self, method: str, path: str, params=None, body=None):
        return json.loads(self._bytes(method, path, params, body))

    def server_id(self) -> str:
        """Emby's own id, which its web page addresses include."""
        return self._json("GET", "/System/Info/Public")["Id"]

    def songs(self) -> list[Song]:
        result = self._json("GET", "/Items", {
            "IncludeItemTypes": "Audio", "Recursive": "true",
            "Fields": "Path,MediaSources,Genres,ProductionYear,ParentId",
        })
        # Emby keeps a cover.jpg or folder.jpg on the folder, not always on the album.
        folders = self._json("GET", "/Items", {"IncludeItemTypes": "Folder", "Recursive": "true"})
        folder_covers = {str(f["Id"]): f["ImageTags"]["Primary"] for f in folders["Items"]
                         if f.get("ImageTags", {}).get("Primary")}
        return [_song(item, folder_covers) for item in result["Items"] if item.get("Path")]

    def download(self, item_id: str, destination: Path) -> None:
        """The original file, byte for byte."""
        self._save(f"/Items/{quote(item_id)}/Download", None, destination)

    def _save(self, path: str, params: dict | None, destination: Path) -> None:
        with self._open("GET", path, params) as response, destination.open("wb") as output:
            shutil.copyfileobj(response, output)

    def cover(self, item_id: str, width: int = 1000) -> bytes | None:
        try:
            return self._bytes("GET", f"/Items/{quote(item_id)}/Images/Primary",
                               {"MaxWidth": width, "Format": "jpg", "Quality": 90})
        except EmbyError:
            return None

    def transcode(self, song: Song, destination: Path) -> None:
        params = {
            "static": "false", "AudioCodec": "mp3", "AudioBitRate": BITRATE_LIMIT,
            "MediaSourceId": self._media_source(song.id), "DeviceId": DEVICE_ID,
            "PlaySessionId": uuid.uuid4().hex,
        }
        self._save(f"/Audio/{quote(song.id)}/stream.mp3", params, destination)

    def _media_source(self, item_id: str) -> str:
        items = self._json("GET", "/Items", {"Ids": item_id, "Fields": "MediaSources"})["Items"]
        if not items or not items[0].get("MediaSources"):
            raise EmbyError("Emby has no media for this song")
        return items[0]["MediaSources"][0]["Id"]

    def _user_id(self) -> str:
        users = self._json("GET", "/Users")
        admins = [u for u in users if u.get("Policy", {}).get("IsAdministrator")]
        if not admins:
            raise EmbyError("Emby has no administrator user")
        return admins[0]["Id"]

    def _item(self, item_id: str) -> dict:
        return self._json("GET", f"/Users/{self._user_id()}/Items/{quote(item_id)}")

    def set_provider_ids(self, item_id: str, ids: dict[str, str]) -> None:
        item = self._item(item_id)
        item["ProviderIds"] = {**item.get("ProviderIds", {}), **ids}
        self._bytes("POST", f"/Items/{quote(item_id)}", body=item)

    def update_item(self, item_id: str, values: dict) -> None:
        """Saves values in Emby's own database. An empty number or genre clears it."""
        item = self._item(item_id)
        if "title" in values:
            item["Name"] = values["title"]
        if "album" in values:
            item["Album"] = values["album"]
        if "artist" in values:
            item["Artists"] = [values["artist"]]
            item["ArtistItems"] = [{"Name": values["artist"]}]
        if "album_artist" in values:
            item["AlbumArtist"] = values["album_artist"]
            item["AlbumArtists"] = [{"Name": values["album_artist"]}]
        if "track" in values:
            item["IndexNumber"] = int(values["track"]) if values["track"] else None
        if "disc" in values:
            item["ParentIndexNumber"] = int(values["disc"]) if values["disc"] else None
        if "year" in values:
            item["ProductionYear"] = int(values["year"]) if values["year"] else None
        if "genre" in values:
            item["Genres"] = [values["genre"]] if values["genre"] else []
            item["GenreItems"] = [{"Name": g} for g in item["Genres"]]
        self._bytes("POST", f"/Items/{quote(item_id)}", body=item)

    def search_album(self, album_id: str, album: str, artist: str) -> list[dict]:
        results = self._json("POST", "/Items/RemoteSearch/MusicAlbum", body={
            "ItemId": int(album_id) if album_id.isdigit() else 0,
            "IncludeDisabledProviders": True,
            "SearchInfo": {"Name": album, "AlbumArtists": [artist]},
        })
        return [{"album": r.get("Name"), "album_artist": (r.get("AlbumArtist") or {}).get("Name"),
                 "year": r.get("ProductionYear"), "provider": r.get("SearchProviderName"),
                 "provider_ids": r.get("ProviderIds") or {}} for r in results]

    def remote_covers(self, album_id: str) -> list[dict]:
        result = self._json("GET", f"/Items/{quote(album_id)}/RemoteImages", {"Type": "Primary"})
        return [{"url": i["Url"], "thumb": i.get("ThumbnailUrl") or i["Url"], "provider": i.get("ProviderName")}
                for i in result.get("Images", []) if i.get("Url")]

    def use_remote_cover(self, album_id: str, url: str) -> None:
        self._bytes("POST", f"/Items/{quote(album_id)}/RemoteImages/Download",
                    {"Type": "Primary", "ImageUrl": url}, {})

    def set_cover(self, album_id: str, data: bytes, mime: str) -> None:
        path = f"/Items/{quote(album_id)}/Images/Primary"
        self._open("POST", path, data=base64.b64encode(data), content_type=mime).close()


def _song(item: dict, folder_covers: dict[str, str] | None = None) -> Song:
    source = (item.get("MediaSources") or [{}])[0]
    audio = next((s for s in source.get("MediaStreams", []) if s.get("Type") == "Audio"), {})
    artists = item.get("Artists") or []
    artist = artists[0] if artists else ""
    album_artist = item.get("AlbumArtist") or artist or UNKNOWN_ARTIST
    genres = item.get("Genres") or []
    album = item.get("Album") or ""
    album_id = str(item.get("AlbumId") or f"{album_artist}/{album}")
    parent = str(item.get("ParentId"))
    if item.get("AlbumPrimaryImageTag"):
        cover_id, cover_tag = album_id, item["AlbumPrimaryImageTag"]
    elif (item.get("ImageTags") or {}).get("Primary"):
        cover_id, cover_tag = str(item["Id"]), item["ImageTags"]["Primary"]
    elif parent in (folder_covers or {}):
        cover_id, cover_tag = parent, folder_covers[parent]
    else:
        cover_id, cover_tag = None, ""
    values = {"title": item.get("Name"), "artist": artist, "album": album, "album_artist": item.get("AlbumArtist"),
              "track": item.get("IndexNumber"), "disc": item.get("ParentIndexNumber"),
              "year": item.get("ProductionYear"), "genre": genres[0] if genres else ""}
    tag_values = {name: str(value) for name, value in values.items() if value not in (None, "")}
    size = source.get("Size") or item.get("Size") or 0
    # Changes when Emby's values, cover or file change, which marks the player's copy as out of date.
    signature = hashlib.sha256(json.dumps([tag_values, size, cover_tag], sort_keys=True).encode()).hexdigest()[:16]
    return Song(
        id=str(item["Id"]), title=item.get("Name") or "Untitled", artist=artist or UNKNOWN_ARTIST,
        album_artist=album_artist, album=album or UNKNOWN_ALBUM,
        album_id=album_id,
        track=item.get("IndexNumber"), disc=item.get("ParentIndexNumber"),
        year=item.get("ProductionYear"), genre=genres[0] if genres else "",
        path=item["Path"], container=(source.get("Container") or "").lower(),
        codec=(audio.get("Codec") or "").lower(),
        bitrate=audio.get("BitRate") or source.get("Bitrate") or 0,
        size=size,
        duration=(item.get("RunTimeTicks") or 0) / 10_000_000,
        missing=missing_fields(values, cover_id is not None),
        tag_values=tag_values,
        artist_id=next((str(a["Id"]) for a in item.get("AlbumArtists") or item.get("ArtistItems") or []
                        if a.get("Id")), None),
        cover_id=cover_id,
        source_sig=signature,
    )
