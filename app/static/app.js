"use strict";

const $ = (selector) => document.querySelector(selector);
const selected = new Set();
const open = new Set();
let songs = [];
let pickedArtist = null;
let pickedAlbum = null;
let sortBy = "artist";
let sortDown = false;
let shownSongs = [];
let lastTicked = null;
let previewAlbum = null;
// Reused between renders, so pictures do not flicker when the lists are rebuilt.
const pictures = new Map();
let retryIds = [];
let failures = [];
let cardFiles = [];
let damagedList = [];
const cardSelected = new Set();
let y2Address = "";
let embyServer = null;
let currentView = "library";

const VIEW_NAMES = { library: "Library", card: "SD card", damaged: "Damaged files" };

function removalTarget(view, songIds, cardPaths) {
  return view === "card"
    ? { page: VIEW_NAMES[view], ids: [], paths: [...cardPaths] }
    : { page: VIEW_NAMES[view], ids: [...songIds], paths: null };
}

// Remembered in the browser only, to save typing next time.
const stored = () => { try { return localStorage.getItem("y2Address") || ""; } catch { return ""; } };
const remember = (value) => { try { localStorage.setItem("y2Address", value); } catch { /* private mode */ } };
// The player does not report its card size, so the user can type it to see the free space.
const cardSize = () => { try { return Number(localStorage.getItem("y2CardGb")) || 0; } catch { return 0; } };
const rememberCard = (value) => { try { localStorage.setItem("y2CardGb", value); } catch { /* private mode */ } };

const gigabytes = (bytes) => `${(bytes / 1e9).toFixed(2)} GB`;

async function showSpace() {
  $("#space").textContent = "Adding up space…";
  $("#capacity").hidden = true;
  try {
    const { used } = await api("/api/space");
    const total = cardSize() * 1e9;
    $("#space").textContent = `SD card: ${gigabytes(used)} used`
      + (total ? `, about ${gigabytes(Math.max(total - used, 0))} free` : "");
    if (total) {
      const percent = Math.min(100, (used / total) * 100);
      $("#capacity span").style.width = `${percent}%`;
      $("#capacity").setAttribute("aria-label", `${Math.round(percent)}% of the SD card used`);
      $("#capacity").hidden = false;
    }
  } catch {
    $("#space").textContent = "";
  }
}

function embyLink(id, name) {
  if (!embyServer || !/^\d+$/.test(id || "")) return null;
  const href = `${embyServer.url}/web/index.html#!/item?id=${id}&serverId=${encodeURIComponent(embyServer.server_id)}`;
  const link = el("a", { href, target: "_blank", rel: "noopener", className: "emby", textContent: "Emby ↗" });
  link.setAttribute("aria-label", `Open ${name} in Emby`);
  link.addEventListener("click", (event) => event.stopPropagation());
  return link;
}

function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((child) => child !== null && child !== undefined && child !== false));
  return node;
}

async function request(url, options = {}) {
  const headers = { ...options.headers, "X-Y2-Url": encodeURI(y2Address) };
  const response = await fetch(url, { ...options, headers });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Error ${response.status}`);
  return data;
}

function api(url, body) {
  return request(url, body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
}

function say(text, kind = "info") {
  const message = $("#message");
  message.textContent = kind === "info" || !text ? text : `⚠ ${text}`;
  message.className = text ? kind : "";
  message.setAttribute("role", kind === "info" ? "status" : "alert");
  const lcd = message.closest(".lcd");
  lcd.classList.remove("warning-flash");
  if (kind === "warning" && text) {
    void lcd.offsetWidth;
    lcd.classList.add("warning-flash");
  }
}

function warnNothingTicked() {
  say(`Nothing is ticked on the ${VIEW_NAMES[currentView]} page`, "warning");
}

// Errors show inside the dialog when one is open, since it covers the page.
const guard = (action) => async (...args) => {
  try {
    await action(...args);
  } catch (error) {
    say(error.message, "error");
    if ($("#dialog").open) window.alert(error.message);
  }
};

const ACTIONS = ["#sync", "#remove", "#retry", "#reload", "#match-all"];

// percent is null while the length of the wait is unknown.
function progress(percent) {
  const bar = $("#progress");
  bar.hidden = false;
  bar.classList.toggle("unknown", percent === null);
  bar.firstElementChild.style.width = percent === null ? "100%" : `${percent}%`;
  if (percent === null) bar.removeAttribute("aria-valuenow"); else bar.setAttribute("aria-valuenow", Math.round(percent));
}

function setBusy(busy) {
  ACTIONS.forEach((id) => { $(id).disabled = busy; });
  document.body.classList.toggle("busy", busy);
  if (!busy) $("#progress").hidden = true;
}

async function whileBusy(text, action) {
  say(text);
  setBusy(true);
  progress(null);
  try {
    await action();
  } finally {
    setBusy(false);
  }
}

function badge(text, kind = "") {
  return el("span", { className: `badge ${kind}`, textContent: text });
}

function group(list, key) {
  const groups = new Map();
  for (const item of list) {
    if (!groups.has(item[key])) groups.set(item[key], []);
    groups.get(item[key]).push(item);
  }
  return groups;
}

const ROW = 20;
const COLUMNS = [["name", "Name"], ["time", "Time"], ["artist", "Artist"], ["album", "Album"],
  ["genre", "Genre"], ["year", "Year"], ["status", "On Y2"], ["missing", "Missing"]];
const SORT_KEYS = {
  name: (s) => s.title, time: (s) => s.duration, artist: (s) => s.artist, album: (s) => s.album,
  genre: (s) => s.genre, year: (s) => s.year || 0, status: (s) => (s.outdated ? 1 : s.status === "on" ? 2 : 0),
  missing: (s) => s.missing.length,
};

const compare = (a, b) => (typeof a === "number" ? a - b : String(a).localeCompare(String(b)));
const albumOrder = (a, b) => a.artist.localeCompare(b.artist) || a.album.localeCompare(b.album)
  || (a.disc - b.disc) || (a.track - b.track) || a.title.localeCompare(b.title);
const clock = (seconds) => `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;

function tick(list, on) {
  list.forEach((s) => (on ? selected.add(s.id) : selected.delete(s.id)));
}

// A cover picture, or a note symbol when the album has none.
function artwork(tracks, size) {
  const song = tracks.find((s) => s.art);
  const blank = () => el("span", { className: "no-art", textContent: "♪", title: "No cover" });
  if (!song) return blank();
  const url = `/api/albums/${encodeURIComponent(song.album_id)}/cover?size=${size}&v=${encodeURIComponent(song.art)}`;
  if (!pictures.has(url)) {
    const image = el("img", { src: url, alt: `Cover of ${song.album}`, loading: "lazy" });
    image.addEventListener("error", () => { image.replaceWith(blank()); pictures.delete(url); });
    pictures.set(url, image);
  }
  return pictures.get(url);
}

function showArtwork() {
  const tracks = songs.filter((s) => s.album_id === (pickedAlbum ?? previewAlbum));
  const frame = $("#art-frame");
  const caption = $("#art-caption");
  if (!tracks.length) {
    frame.replaceChildren(el("span", { className: "no-art", textContent: "♪" }));
    caption.textContent = "Nothing selected";
    return;
  }
  frame.replaceChildren(artwork(tracks, 600));
  caption.replaceChildren(el("strong", { textContent: tracks[0].album }), el("span", { textContent: tracks[0].artist }));
}

function paneItem(label, current, choose, ...extra) {
  const item = el("li", { tabIndex: 0 }, el("span", { className: "label", textContent: label }), ...extra);
  if (current) item.setAttribute("aria-current", "true");
  item.addEventListener("click", choose);
  item.addEventListener("keydown", (event) => { if (event.key === "Enter") choose(); });
  return item;
}

function renderBrowser(matching) {
  const artists = [...group(matching, "artist")].sort((a, b) => a[0].localeCompare(b[0]));
  if (!artists.some(([name]) => name === pickedArtist)) pickedArtist = null;
  $("#artists").replaceChildren(
    paneItem(`All (${artists.length} artists)`, pickedArtist === null, () => { pickedArtist = pickedAlbum = null; render(true); }),
    ...artists.map(([name, list]) => paneItem(name, pickedArtist === name,
      () => { pickedArtist = name; pickedAlbum = null; render(true); }, embyLink(list[0].artist_id, name))));

  const inArtist = matching.filter((s) => pickedArtist === null || s.artist === pickedArtist);
  const albums = [...group(inArtist, "album_id")].sort((a, b) => a[1][0].album.localeCompare(b[1][0].album));
  if (!albums.some(([id]) => id === pickedAlbum)) pickedAlbum = null;
  $("#albums").replaceChildren(
    paneItem(`All (${albums.length} albums)`, pickedAlbum === null, () => { pickedAlbum = null; render(true); }),
    ...albums.map(([id, list]) => {
      const info = el("button", { textContent: "Info", onclick: guard(async (event) => {
        event.stopPropagation();
        await whileBusy("Reading the album…", () => showAlbum(id));
        say("");
      }) });
      const item = paneItem(list[0].album, pickedAlbum === id, () => { pickedAlbum = id; render(true); },
        info, embyLink(id, list[0].album));
      item.className = "album";
      item.prepend(artwork(list, 80));
      return item;
    }));
}

function renderHead() {
  const all = el("input", { type: "checkbox", title: "Tick every song in the list" });
  const count = shownSongs.filter((s) => selected.has(s.id)).length;
  all.checked = count > 0 && count === shownSongs.length;
  all.indeterminate = count > 0 && count < shownSongs.length;
  all.addEventListener("change", () => { tick(shownSongs, all.checked); renderSongs(); });
  $("#head").replaceChildren(all, ...COLUMNS.map(([key, label]) => {
    const arrow = sortBy === key ? (sortDown ? " ▼" : " ▲") : "";
    return el("button", { textContent: label + arrow, onclick: () => {
      sortDown = sortBy === key ? !sortDown : false;
      sortBy = key;
      render();
    } });
  }));
}

function songRow(song, index) {
  const box = el("input", { type: "checkbox", checked: selected.has(song.id) });
  box.setAttribute("aria-label", `Tick ${song.title}`);
  const state = song.damaged ? ["⚠", "Damaged file: rip it again", "missing"]
    : song.outdated ? ["↻", "Changed since sent", "partial"]
    : song.status === "on" ? ["✓", "On the Y2", "on"] : ["", "", ""];
  const cells = [clock(song.duration), song.artist, song.album, song.genre, song.year || ""];
  const row = el("div", { className: `tr${index % 2 ? " odd" : ""}${selected.has(song.id) ? " picked" : ""}` },
    box,
    el("span", { className: "name" }, el("span", { className: "label", textContent: song.title, title: song.title }),
      embyLink(song.id, song.title)),
    ...cells.map((text) => el("span", { textContent: text, title: text })),
    el("span", { textContent: state[0], title: state[1], className: state[2] }),
    el("span", { className: "missing", textContent: song.missing.join(", "), title: song.missing.join(", ") }));
  row.addEventListener("click", (event) => {
    if (event.target.closest("a")) return;
    const on = event.target === box ? box.checked : !selected.has(song.id);
    // Shift ticks everything between this row and the last one ticked.
    if (event.shiftKey && lastTicked !== null) {
      tick(shownSongs.slice(Math.min(lastTicked, index), Math.max(lastTicked, index) + 1), on);
    } else {
      tick([song], on);
    }
    lastTicked = index;
    previewAlbum = song.album_id;
    renderSongs();
  });
  return row;
}

// Only the rows in sight exist, which keeps a large library responsive.
function renderRows() {
  const view = $("#tracks");
  const first = Math.max(0, Math.floor(view.scrollTop / ROW) - 10);
  const last = first + Math.ceil(view.clientHeight / ROW) + 20;
  view.querySelector(".sizer").style.height = `${shownSongs.length * ROW}px`;
  const rows = view.querySelector(".window-rows");
  rows.style.transform = `translateY(${first * ROW}px)`;
  rows.replaceChildren(...shownSongs.slice(first, last).map((song, i) => songRow(song, first + i)));
}

function summary() {
  const seconds = shownSongs.reduce((total, s) => total + s.duration, 0);
  const bytes = shownSongs.reduce((total, s) => total + s.size, 0);
  const hours = seconds / 3600;
  return `${shownSongs.length} songs, ${hours.toFixed(1)} hours, ${gigabytes(bytes)} in Emby`;
}

// Ticking changes no list, so the artist and album panes are left alone. Rebuilding them is slow.
function renderSongs() {
  renderHead();
  renderRows();
  showCount();
  showArtwork();
}

function render(toTop = false) {
  const query = $("#search").value.toLowerCase();
  const matching = songs.filter((s) => !query || `${s.artist}\n${s.album}\n${s.title}\n${s.genre}`.toLowerCase().includes(query));
  renderBrowser(matching);
  const key = SORT_KEYS[sortBy];
  shownSongs = matching
    .filter((s) => (pickedArtist === null || s.artist === pickedArtist) && (pickedAlbum === null || s.album_id === pickedAlbum))
    .sort((a, b) => (sortDown ? -1 : 1) * compare(key(a), key(b)) || albumOrder(a, b));
  if (toTop) { $("#tracks").scrollTop = 0; lastTicked = null; }
  renderSongs();
}

function damagedText(entry) {
  return `${entry.artist} - ${entry.album} - ${entry.title}: ${entry.plays}s of ${entry.expected}s play`;
}

function renderDamaged() {
  const query = $("#search").value.toLowerCase();
  const rows = [];
  let album = null;
  for (const entry of damagedList) {
    if (!`${damagedText(entry)} ${entry.path}`.toLowerCase().includes(query)) continue;
    const heading = `${entry.artist} - ${entry.album}`;
    if (heading !== album) rows.push(el("li", { className: "group", textContent: heading }));
    album = heading;
    const text = `${entry.title}: ${entry.plays}s of ${entry.expected}s play. ${entry.path}`;
    rows.push(el("li", {}, el("span", { className: "label", textContent: text, title: entry.path })));
  }
  if (!rows.length) rows.push(el("li", { textContent: damagedList.length ? "No match" : "None found so far" }));
  $("#damaged").replaceChildren(...rows);
}

async function loadDamaged() {
  damagedList = (await api("/api/damaged")).files;
  const button = $('.source[data-view="damaged"]');
  button.textContent = damagedList.length ? `Damaged files (${damagedList.length})` : "Damaged files";
  $("#save-list").hidden = $("#view-damaged").hidden || !damagedList.length;
  renderDamaged();
}

function saveList() {
  const text = damagedList.map((e) => `${damagedText(e)}\n  ${e.path}`).join("\n");
  const link = el("a", { href: URL.createObjectURL(new Blob([`${text}\n`], { type: "text/plain" })),
    download: "damaged-files.txt" });
  link.click();
  URL.revokeObjectURL(link.href);
}

function showCount() {
  if (!$("#view-damaged").hidden) $("#count").textContent = `${damagedList.length} damaged files`;
  else if (!$("#view-card").hidden) $("#count").textContent = `${cardSelected.size} files ticked`;
  else $("#count").textContent = `${selected.size} ticked. ${summary()}`;
}

async function load() {
  say("Loading…");
  const data = await api("/api/library");
  songs = data.songs;
  embyServer = data.emby;
  const known = new Set(songs.map((s) => s.id));
  [...selected].filter((id) => !known.has(id)).forEach((id) => selected.delete(id));
  lastTicked = null;
  render();
  say(data.device_error || `${songs.length} songs in Emby`, data.device_error ? "error" : "info");
  // Not awaited: adding up a full card takes a while.
  if (data.device_error) {
    $("#space").textContent = "";
    $("#capacity").hidden = true;
  } else {
    showSpace();
  }
  cardFiles = [];
  cardSelected.clear();
  await loadDamaged();
  if (!$("#view-card").hidden) await loadCard();
  else renderCard();
}

async function reloadLibrary() {
  await api("/api/library/refresh", {});
  await load();
}

const songName = (id) => {
  const song = songs.find((s) => s.id === id);
  return song ? `${song.artist} - ${song.title}` : "";
};

async function link(links) {
  const { matched } = await api("/api/match", { links });
  if ($("#dialog").open) $("#dialog").close();
  await load();
  say(`Matched ${matched} files`);
}

function chooseSong(file) {
  const filter = el("input", { type: "search", placeholder: "Type part of the artist or title" });
  const list = el("select", { size: 10 });
  const fill = () => {
    const query = filter.value.toLowerCase();
    list.replaceChildren(...songs.filter((s) => `${s.artist} ${s.album} ${s.title}`.toLowerCase().includes(query))
      .slice(0, 100).map((s) => el("option", { value: s.id, textContent: `${s.artist} - ${s.album} - ${s.title}` })));
  };
  filter.addEventListener("input", fill);
  fill();
  dialog("Match to an Emby song",
    el("p", { textContent: file.path }),
    el("label", {}, el("span", { textContent: "Find" }), filter),
    el("label", {}, el("span", { textContent: "Song" }), list),
    el("button", { textContent: "Match", onclick: guard(async () => {
      if (!list.value) { window.alert("Choose a song first"); return; }
      await link([{ path: file.path, id: list.value }]);
    }) }));
}

function fileRow(file, label) {
  const box = el("input", { type: "checkbox", checked: cardSelected.has(file.path) });
  box.addEventListener("change", () => {
    if (box.checked) cardSelected.add(file.path); else cardSelected.delete(file.path);
    renderCard();
  });
  const name = label || file.path.slice(file.path.lastIndexOf("/") + 1);
  const row = el("li", {}, box, el("span", { className: "label", textContent: name, title: file.path }));
  if (file.state === "synced") row.append(badge("in sync", "on"));
  else if (file.state === "cover") row.append(badge("cover"));
  else if (file.audio) {
    row.append(badge("added by hand", "partial"));
    if (file.guess) {
      row.append(el("button", { textContent: `Match: ${songName(file.guess)}`,
        onclick: guard(() => link([{ path: file.path, id: file.guess }])) }));
    }
    row.append(el("button", { textContent: "Choose song", onclick: guard(() => chooseSong(file)) }));
  }
  return row;
}

function folderBranch(folder, files) {
  const key = `card:${folder}`;
  const box = el("input", { type: "checkbox" });
  const count = files.filter((f) => cardSelected.has(f.path)).length;
  box.checked = count === files.length;
  box.indeterminate = count > 0 && count < files.length;
  box.addEventListener("click", (event) => event.stopPropagation());
  box.addEventListener("change", () => {
    files.forEach((f) => (box.checked ? cardSelected.add(f.path) : cardSelected.delete(f.path)));
    renderCard();
  });
  const body = el("ul");
  const byHand = files.filter((f) => f.state === "other" && f.audio).length;
  const node = el("details", {}, el("summary", {}, box, el("span", { className: "folder", textContent: folder, title: folder }),
    el("span", { textContent: `(${files.length})` }),
    byHand > 0 && badge(`${byHand} added by hand`, "partial")), body);
  const fill = () => { if (node.open && !body.childElementCount) body.append(...files.map((f) => fileRow(f))); };
  node.addEventListener("toggle", () => {
    if (node.open) open.add(key); else open.delete(key);
    fill();
  });
  node.open = open.has(key);
  fill();
  return node;
}

function renderCard() {
  const query = $("#search").value.toLowerCase();
  const matching = cardFiles.filter((f) => f.path.toLowerCase().includes(query));
  if (query) {
    $("#card").replaceChildren(el("ul", { className: "flat" }, ...matching.map((f) => fileRow(f, f.path))));
  } else {
    const folders = group(matching.map((f) => ({ ...f, folder: f.path.slice(0, f.path.lastIndexOf("/")) })), "folder");
    $("#card").replaceChildren(...[...folders].map(([folder, files]) => folderBranch(folder, files)));
  }
  $("#collapse").hidden = $("#view-card").hidden || Boolean(query);
  $("#match-all").hidden = $("#view-card").hidden || !cardFiles.some((f) => f.guess);
  showCount();
}

async function loadCard() {
  $("#card").replaceChildren(el("p", { className: "loading", textContent: "Reading the SD card…" }));
  try {
    cardFiles = (await api("/api/card")).files;
  } catch (error) {
    $("#card").textContent = error.message;
    return;
  }
  renderCard();
}

function dialog(title, ...content) {
  const box = $("#dialog");
  box.replaceChildren(el("h2", { textContent: title }), ...content.filter(Boolean),
    el("button", { textContent: "Close", onclick: () => box.close() }));
  if (!box.open) box.showModal();
}

function showFailures(state) {
  failures = state.failures;
  retryIds = state.unsent || [];
  $("#failed").hidden = !failures.length && !retryIds.length;
  $("#retry").hidden = !retryIds.length;
  $("#retry").textContent = `Retry failed (${retryIds.length})`;
  $("#errors").hidden = !failures.length;
}

// What the LCD says when a job ends. It acts on each failure's `kind`; the error text is only for reading.
function jobSummary(state) {
  const first = (...kinds) => state.failures.find((f) => kinds.includes(f.kind));
  const full = first("card_full");
  // A refused write comes with what to do about it, so it is shown in full and before anything else.
  const refused = first("folder_not_created", "file_not_written");
  if (full) {
    return `Stopped after ${state.done} of ${state.total}. ${full.error}` + (refused ? ` ${refused.error}` : "");
  }
  const damaged = state.failures.filter((f) => f.kind === "source_damaged").length;
  // A file left alone is reported, but the song or removal it belongs to did not fail.
  const left = state.failures.filter((f) => f.kind === "left_alone").length;
  const failed = state.failures.length - left;
  return (refused ? `${refused.error}. ` : "")
    + `Finished ${state.done} of ${state.total}. ${failed ? `${failed} failed.` : "No failures."} `
    + (left ? `Left alone: ${left}. ` : "")
    + (damaged ? `${damaged} damaged, see Damaged files. ` : "")
    + "Turn the Web Server off on the Y2 to refresh its library.";
}

async function watch() {
  $("#failed").hidden = true;
  setBusy(true);
  let state;
  try {
    for (state = await api("/api/job"); state.running; state = await api("/api/job")) {
      say(`${state.done} of ${state.total}: ${state.current}`);
      progress(state.total ? (state.done / state.total) * 100 : null);
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
  } finally {
    setBusy(false);
  }
  await load();
  showFailures(state);
  say(jobSummary(state), state.failures.length ? "warning" : "info");
}

async function startSync(ids) {
  if ($("#dialog").open) $("#dialog").close();
  await whileBusy("Starting…", () => api("/api/sync", { ids }));
  await watch();
}

async function send() {
  const ids = [...selected];
  if (!ids.length) { warnNothingTicked(); return; }
  let plan;
  await whileBusy("Checking the Y2…", async () => { plan = await api("/api/sync/preview", { ids }); });
  if (!plan.add.length && !plan.notes.length) { say("All of this is already on the Y2"); return; }
  say("");
  const notes = plan.notes.map((note) => el("p", { textContent: note }));
  if (!plan.add.length) { dialog("Send to Y2", ...notes); return; }
  dialog("Send to Y2",
    el("p", { textContent: "Stop playback on the Y2 before you start: it cannot write to folders of the artist it is playing." }),
    el("p", { textContent: `${plan.add.length} files, about ${(plan.bytes / 1e6).toFixed(1)} MB. `
      + `${plan.add.filter((f) => f.transcode).length} will be made smaller.` }),
    ...notes,
    el("ul", {}, ...plan.add.map((f) => el("li", {},
      el("span", { className: "format", textContent: f.transcode
        ? `${f.from.toUpperCase()} → ${f.to.toUpperCase()}` : f.to.toUpperCase() }),
      f.path,
      f.takes_over && el("span", { textContent: ` Replaces the old copy at ${f.takes_over}` }),
      f.damaged && badge("damaged file", "missing"),
      f.missing.length > 0 && badge(`missing ${f.missing.join(", ")}`, "missing")))),
    plan.remove.length > 0 && el("p", { textContent: `Old copies to remove: ${plan.remove.join(", ")}` }),
    el("button", { textContent: "Start", onclick: guard(async (event) => {
      event.target.disabled = true;
      await startSync(ids);
    }) }));
}

async function removeFiles(paths, page, ids) {
  if (!paths.length) { say(`Nothing on the ${page} page is on the Y2`, "warning"); return; }
  const listed = paths.slice(0, 10).join("\n");
  const remaining = paths.length - 10;
  const more = remaining > 0 ? `\nand ${remaining} more` : "";
  if (!window.confirm(`Remove ${paths.length} files from the Y2?\n\n${listed}${more}`)) return;
  await whileBusy("Removing…", () => api("/api/remove", { paths, ids }));
  await watch();
}

async function finishChange(result) {
  $("#dialog").close();
  await load();
  const failures = result.failures.map((f) => `${f.item}: ${f.error}`).join("; ");
  say(`Saved ${result.changed} songs in Emby. ${failures}`, failures ? "warning" : "info");
}

function askForPlayer() {
  const address = el("input", { value: y2Address || stored(), placeholder: "192.168.1.50:8080", required: true });
  const card = el("input", { type: "number", min: "1", step: "any", value: cardSize() || "", placeholder: "optional" });
  const form = el("form", {}, el("label", {}, el("span", { textContent: "Y2 address" }), address),
    el("label", {}, el("span", { textContent: "SD card GB" }), card),
    el("button", { textContent: "Connect" }));
  form.addEventListener("submit", guard(async (event) => {
    event.preventDefault();
    y2Address = address.value.trim();
    remember(y2Address);
    rememberCard(card.value);
    $("#dialog").close();
    await whileBusy("Connecting…", () => load());
    if ((await api("/api/job")).running) await watch();
  }));
  dialog("Connect to your Y2",
    el("p", { textContent: "On the Y2 turn on Settings → Connectivity → Web Server. It shows the address." }),
    form);
}

async function showAlbum(albumId) {
  const base = `/api/albums/${encodeURIComponent(albumId)}`;
  const info = await api(`${base}/info`);
  const target = el("select", {}, el("option", { value: "", textContent: "Whole album" }),
    ...info.songs.map((s) => el("option", { value: s.id, textContent: s.title })));
  const ids = () => (target.value ? [target.value] : info.songs.map((s) => s.id));
  const fields = {};
  const form = ["title", "artist", "album_artist", "album", "track", "disc", "year", "genre"].map((name) => {
    fields[name] = el("input", { placeholder: "leave as is" });
    return el("label", {}, el("span", { textContent: name.replace("_", " ") }), fields[name]);
  });

  async function apply(coverUrl = null) {
    const chosen = ids();
    const values = Object.fromEntries(Object.entries(fields)
      .map(([name, input]) => [name, input.value.trim()]).filter(([, value]) => value));
    if (!window.confirm(`Save this in Emby for ${chosen.length} songs?`)) return;
    say("Saving…");
    await finishChange(await api("/api/fix", { ids: chosen, values, cover_url: coverUrl }));
  }

  const picture = el("input", { type: "file", accept: "image/jpeg,image/png" });
  picture.addEventListener("change", guard(async () => {
    const chosen = ids();
    if (!window.confirm(`Save this cover in Emby for ${chosen.length} songs?`)) return;
    const query = chosen.map((id) => `id=${encodeURIComponent(id)}`).join("&");
    await finishChange(await request(`/api/fix/cover?${query}`, { method: "POST", body: picture.files[0] }));
  }));

  const results = el("div");
  const coverGrid = el("div", { className: "covers" });
  const showCovers = (covers) => coverGrid.replaceChildren(...covers.map((c) => el("div", {},
    el("img", { src: c.thumb, alt: `Cover from ${c.provider}`, referrerPolicy: "no-referrer" }),
    el("button", { textContent: "Use", onclick: guard(() => apply(c.url)) }))));
  const search = el("button", { textContent: "Find online", onclick: guard(async () => {
    results.textContent = "Searching…";
    const found = await api(`${base}/search`);
    const matches = found.matches.map((m) => el("li", {},
      `${m.album_artist || ""} - ${m.album || ""} (${m.year || "?"}) ${m.provider || ""} `,
      el("button", { textContent: "Pick this one", onclick: guard(async () => {
        fields.album.value = m.album || "";
        fields.album_artist.value = m.album_artist || "";
        fields.year.value = m.year || "";
        const { covers } = await api(`${base}/match`, { provider_ids: m.provider_ids });
        showCovers(covers);
        if (!covers.length) window.alert("No covers found for this one");
      }) })));
    showCovers(found.covers);
    results.replaceChildren(el("ul", {}, ...matches), coverGrid,
      el("p", { textContent: matches.length ? "" : "Nothing found" }));
  }) });

  dialog(songs.find((s) => s.album_id === albumId).album,
    info.has_cover && el("img", { src: `${base}/cover?size=300`, alt: "Cover", width: 150 }),
    el("p", { textContent: info.cover_size ? `Cover ${info.cover_size[0]}×${info.cover_size[1]}` : "No cover" }),
    el("ul", {}, ...info.songs.map((s) => el("li", {}, s.title,
      s.missing.length ? badge(`missing ${s.missing.join(", ")}`, "missing") : badge("complete", "on")))),
    el("h3", { textContent: "Fix in Emby" }),
    el("label", {}, el("span", { textContent: "apply to" }), target),
    ...form,
    el("button", { textContent: "Save values", onclick: guard(() => apply()) }),
    search, results,
    el("label", {}, el("span", { textContent: "own cover" }), picture));
}

function showView(name) {
  currentView = name;
  for (const button of document.querySelectorAll(".source")) {
    const current = button.dataset.view === name;
    if (current) button.setAttribute("aria-current", "page"); else button.removeAttribute("aria-current");
    $(`#view-${button.dataset.view}`).hidden = !current;
  }
  $("#save-list").hidden = name !== "damaged" || !damagedList.length;
  renderCard();
  if (name === "library") render();
}

document.querySelectorAll(".source").forEach((button) =>
  button.addEventListener("click", guard(async () => {
    showView(button.dataset.view);
    if (button.dataset.view === "card" && !cardFiles.length) await loadCard();
  })));
$("#search").addEventListener("input", () => { render(true); renderCard(); renderDamaged(); });
$("#save-list").addEventListener("click", saveList);
$("#tracks").addEventListener("scroll", () => requestAnimationFrame(renderRows));
window.addEventListener("resize", renderRows);
$("#collapse").addEventListener("click", () => {
  [...open].filter((key) => key.startsWith("card:")).forEach((key) => open.delete(key));
  renderCard();
});
$("#retry").addEventListener("click", guard(() => startSync(retryIds)));
$("#errors").addEventListener("click", () => dialog("What failed",
  el("ul", {}, ...failures.map((f) => el("li", { textContent: `${f.item}: ${f.error}` })))));
$("#reload").addEventListener("click", guard(() => whileBusy("Loading…", reloadLibrary)));
$("#sync").addEventListener("click", guard(send));
$("#remove").addEventListener("click", guard(async () => {
  const target = removalTarget(currentView, [...selected], [...cardSelected]);
  if (target.paths !== null) {
    if (!target.paths.length) { warnNothingTicked(); return; }
    await removeFiles(target.paths, target.page);
    return;
  }
  if (!target.ids.length) { warnNothingTicked(); return; }
  let offer;
  await whileBusy("Checking the Y2…", async () => {
    offer = await api("/api/remove/preview", { ids: target.ids });
  });
  if (offer.other_spelling) {
    say("These songs are on the Y2 under another spelling. Remove them on the SD card page.", "warning");
    return;
  }
  await removeFiles(offer.paths, target.page, target.ids);
}));
$("#match-all").addEventListener("click", guard(async () => {
  const links = cardFiles.filter((f) => f.guess).map((f) => ({ path: f.path, id: f.guess }));
  const lines = links.map((l) => `${l.path} = ${songName(l.id)}`);
  if (!window.confirm(`Match ${links.length} files?\n${lines.join("\n")}`)) return;
  await link(links);
}));
$("#player").addEventListener("click", guard(askForPlayer));
guard(async () => {
  await whileBusy("Loading…", reloadLibrary);
  // A sync may still be running, or have failures, from before the page was reloaded.
  const state = await api("/api/job");
  if (!state.running) showFailures(state);
  askForPlayer();
})();
