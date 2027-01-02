# y2bridge

Put music from your [Emby](https://emby.media) server on an Innioasis Y2 running the [Classy](https://github.com/ClassyPlayer/Classy) firmware, over Wi-Fi. No cable and no card removal.

![The library view, with made-up songs](docs/screenshot.png)

## What it does

- Browses your Emby library by artist, album and song, with search and album art.
- Sends and removes music. Files above 320 kbps, lossless included, and formats Classy cannot play are sent as MP3 320 made by Emby.
- Shows what is on the SD card. Music you copied by hand can be matched to Emby songs or removed.
- Flags missing tags and covers. Fixes are saved in Emby and reach the player on the next send.
- Finds damaged source files while sending, and lists them to be ripped again.

It never touches your music files. It works through Emby's API.

## You need

- An Innioasis Y2 with an SD card, running Classy `20261124-beta.4` or later.
- An Emby server, an administrator user and a separate API key named `y2bridge` (dashboard, **Advanced**, **API Keys**). A separate key can be revoked without affecting other applications. Tested with Emby 4.10.2.0.
- Docker, on a machine that can reach both.

## Run it

Create a folder with these two files.

`compose.yaml`:

```yaml
services:
  y2bridge:
    image: ghcr.io/rickyphewitt/y2bridge:0.1.0
    environment:
      EMBY_URL: ${EMBY_URL}
      EMBY_API_KEY: ${EMBY_API_KEY}
    ports:
      - "192.168.1.10:8330:8330"
    volumes:
      - data:/data
    restart: unless-stopped

volumes:
  data:
```

`.env`:

```ini
EMBY_URL=http://192.168.1.10:8096
EMBY_API_KEY=your-key
```

Then run `docker compose up -d`.

## Use it

1. On the player, turn on **Settings → Connectivity → Web Server**.
2. Open `http://<this machine>:8330` and type the address the player shows.
3. Tick music and press **Send to Y2**.
4. Turn the Web Server off so the player rescans its library.

## Settings

| Variable | Meaning |
| --- | --- |
| `EMBY_URL` | Emby address. It must also work in your browser, for the links to Emby |
| `EMBY_API_KEY` | Emby API key |
| `ALLOWED_HOSTS` | Extra host names you open the app with, comma separated |
| `DATA_DIR` | Where the app keeps its small files (default `/data`) |

IP addresses and local names (`nas`, `nas.local`, `.lan`, `.internal`, `.home.arpa`) always work. Any other name, such as a reverse proxy domain, must be in `ALLOWED_HOSTS`.

## Safety

- **There is no login.** Anyone who can reach port 8330 can change your Emby metadata and the files on your player. Keep it on a network you trust, and do not expose it to the internet.
- The player's web server has no password either.

## Limits

- Fixes live in Emby's database. Rebuilding the Emby library loses them.
- A missing title cannot be flagged, because Emby shows the file name instead.
- Damaged files are found only among songs that are transcoded.
- A hand-copied file that you matched is replaced if that song changes in Emby.
- y2bridge recognizes the files it sent by their content, and reads a file only right before it would write over or delete it. A file that you changed or replaced under the same name still shows as on the Y2 until then. It is then left where it is, and the job says so. Ticking a file on the SD card page removes it, whatever it holds.
- A file that you renamed, other than by changing its case, is listed as added by hand.
- For files sent by an earlier version, and for matched files, only the name and size can be compared. y2bridge writes over or deletes such a file only if the name matches exactly, including case. If only the case differs, the song still counts as on the Y2; when it changes in Emby, remove the old copy on the SD card page, then send it again.
- One source (Emby) and one firmware (Classy) so far.

## Develop

Python 3.12:

```bash
pip install -r requirements.txt
python -m unittest
docker build -t y2bridge .
```

The tests use a stand-in for the player, so no hardware is needed. Issues and pull requests are welcome.

## License

[GPL-3.0-or-later](LICENSE). Copyright (C) 2026 the y2bridge contributors.

This is an independent project. It is not affiliated with or endorsed by Apple, Emby, Innioasis or the Classy project.
