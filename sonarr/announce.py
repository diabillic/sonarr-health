"""#announce posts: the instance's grabs, imports, upgrades, failures and added titles, with the size
and the file's media info (audio and subtitle languages).

One Discord message per download: posted on grab, edited as it imports, upgrades or fails. A View is
what a message shows, built only from an allow-list of history fields: history records also carry
indexer download links with the Prowlarr API key in them, which never reach a post.

The same file is shared by the four Sonarr/Radarr agents: keep the copies identical.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

import requests

from . import health

log = logging.getLogger(__name__)

YELLOW, GREEN, BLUE, RED, PURPLE = 0xF1C40F, 0x2ECC71, 0x3498DB, 0xE74C3C, 0x9B59B6
STAGES = {  # stage -> (author line, colour); {noun} episode/movie, {thing} series/movie
    "grabbed": ("Grabbed", YELLOW),
    "imported": ("New {noun} available", GREEN),
    "upgraded": ("{Noun} upgraded", BLUE),
    "failed": ("Download failed", RED),
    "added": ("New {thing} added", PURPLE),
}
EVENTS = {"grabbed": "grabbed", "downloadFolderImported": "imported", "downloadFailed": "failed"}
PACK_TITLES = 10  # episode titles listed before "+N more"
NAMES = {"sonarr": "Sonarr", "sonarr-anime-agent": "Sonarr Anime", "radarr": "Radarr",
         "radarr4k-agent": "Radarr 4K"}  # who posts, by agent (ANNOUNCE_NAME overrides)
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
TZ = "America/New_York"


@dataclass
class View:
    """What one message shows. JSON-able: kept in announce.json so a later event can re-render it."""
    flavour: str = "sonarr"  # sonarr | radarr
    stage: str = "grabbed"
    title: str = ""
    year: int = 0
    slug: str = ""
    poster: str = ""
    fanart: str = ""
    size: int = 0
    quality: str = ""
    old_quality: str = ""
    audio_codec: str = ""  # "AAC 2.0": from the imported file
    audio_langs: list[str] = field(default_factory=list)  # parsed from the release on grab, the file's on import
    subtitles: list[str] = field(default_factory=list)
    overview: str = ""  # the series' or the movie's
    network: str = ""  # network (Sonarr) or studio (Radarr)
    runtime: int = 0
    episodes: list[dict] = field(default_factory=list)  # id, season, number, title, air, overview
    imported: list[int] = field(default_factory=list)  # episode ids imported so far
    failure: str = ""
    first_at: str = ""

    @classmethod
    def load(cls, d: dict) -> "View":
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in names})

    def dump(self) -> dict:
        return asdict(self)


BOT_NAME = "Release Bot"  # who every #announce post comes from


def default_name(agent: str) -> str:
    return NAMES.get(agent) or agent.removesuffix("-agent").replace("-", " ").title()


def human_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    value = float(n)
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
    return f"{n} B"  # unreachable


def _zone(name: str):
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):  # unknown zone name
        return timezone.utc


def airs(air_date_utc: str, tz: str = "") -> str:
    """'Thu. 10:30 PM' in local time (TZ, else the image's default); built by hand, since Windows'
    strftime has no %-I."""
    if not air_date_utc:
        return ""
    try:
        t = datetime.fromisoformat(air_date_utc.replace("Z", "+00:00")).astimezone(_zone(tz or os.environ.get("TZ") or TZ))
    except ValueError:
        return ""
    hour = t.hour % 12 or 12
    return f"{DAYS[t.weekday()]}. {hour}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


def episode_code(eps: list[tuple[int, int]]) -> str:
    seasons = sorted({s for s, _ in eps})
    if len(seasons) > 1:
        return f"S{seasons[0]:02d}–S{seasons[-1]:02d}"
    numbers = sorted(n for _, n in eps)
    if len(numbers) == 1:
        return f"S{seasons[0]:02d}E{numbers[0]:02d}"
    return f"S{seasons[0]:02d}E{numbers[0]:02d}–E{numbers[-1]:02d}"


def _image(item: dict, kind: str) -> str:
    for img in item.get("images") or []:
        if img.get("coverType") == kind and str(img.get("remoteUrl", "")).startswith("https://"):
            return img["remoteUrl"]
    return ""


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _item_fields(flavour: str, item: dict) -> dict:
    """The allow-listed series/movie fields."""
    return {
        "title": str(item.get("title") or ""), "year": _int(item.get("year")), "slug": str(item.get("titleSlug") or ""),
        "poster": _image(item, "poster"), "fanart": _image(item, "fanart"), "overview": str(item.get("overview") or ""),
        "network": str(item.get("network" if flavour == "sonarr" else "studio") or ""),
        "runtime": _int(item.get("runtime")),
    }


def episode_entry(ep: dict) -> dict:
    return {"id": _int(ep.get("id")), "season": _int(ep.get("seasonNumber")), "number": _int(ep.get("episodeNumber")),
            "title": str(ep.get("title") or ""), "air": str(ep.get("airDateUtc") or ""),
            "overview": str(ep.get("overview") or "")}


LANGS = {  # ISO 639-2 codes as Sonarr/Radarr report them
    "eng": "English", "jpn": "Japanese", "spa": "Spanish", "fre": "French", "fra": "French", "ger": "German",
    "deu": "German", "ita": "Italian", "por": "Portuguese", "rus": "Russian", "chi": "Chinese", "zho": "Chinese",
    "kor": "Korean", "ara": "Arabic", "hin": "Hindi", "dut": "Dutch", "nld": "Dutch", "swe": "Swedish",
    "nor": "Norwegian", "nob": "Norwegian", "nno": "Norwegian", "dan": "Danish", "fin": "Finnish", "pol": "Polish",
    "tur": "Turkish", "gre": "Greek", "ell": "Greek", "heb": "Hebrew", "hun": "Hungarian", "cze": "Czech",
    "ces": "Czech", "tha": "Thai", "vie": "Vietnamese", "ind": "Indonesian", "may": "Malay", "msa": "Malay",
    "fil": "Filipino", "tgl": "Tagalog", "ukr": "Ukrainian", "rum": "Romanian", "ron": "Romanian",
    "bul": "Bulgarian", "hrv": "Croatian", "srp": "Serbian", "slo": "Slovak", "slk": "Slovak", "slv": "Slovenian",
    "est": "Estonian", "lav": "Latvian", "lit": "Lithuanian", "ice": "Icelandic", "isl": "Icelandic",
    "per": "Persian", "fas": "Persian", "ben": "Bengali", "tam": "Tamil", "tel": "Telugu", "cat": "Catalan",
    "baq": "Basque", "eus": "Basque", "glg": "Galician", "mal": "Malayalam", "kan": "Kannada", "mar": "Marathi",
    "urd": "Urdu", "lat": "Latin",
}
NO_LANGUAGE = {"", "und", "unknown", "mis", "zxx", "mul"}
LIST_LANGS = 8  # languages listed before "+N more"
MEDIA_FILES = 5  # files read for one post's media info


def language_names(value: Any) -> list[str]:
    """Language names from "jpn/eng" (media info) or [{"name": ...}] (parsed), deduplicated, in order."""
    raw = ([str((v or {}).get("name") or "") for v in value] if isinstance(value, list)
           else str(value or "").split("/"))
    out: list[str] = []
    for code in (c.strip() for c in raw):
        if code.lower() in NO_LANGUAGE:
            continue
        name = LANGS.get(code.lower(), code.upper() if len(code) == 3 else code)
        if name not in out:
            out.append(name)
    return out


def _channels(value: Any) -> str:
    try:
        return f"{float(value):.1f}" if value else ""
    except (TypeError, ValueError):
        return ""


def media_from_files(files: list[dict]) -> dict:
    """The audio codec from the first file; languages from all of them (a pack's files)."""
    if not files:
        return {}
    info = files[0].get("mediaInfo") or {}
    audio = " ".join(x for x in (str(info.get("audioCodec") or ""), _channels(info.get("audioChannels"))) if x)
    langs: list[str] = []
    subs: list[str] = []
    for f in files:
        mi = f.get("mediaInfo") or {}
        langs += [n for n in language_names(mi.get("audioLanguages")) if n not in langs]
        subs += [n for n in language_names(mi.get("subtitles")) if n not in subs]
    return {"audio_codec": audio, "audio_langs": langs, "subtitles": subs}


def _list_langs(names: list[str]) -> str:
    more = len(names) - LIST_LANGS
    return ", ".join(names[:LIST_LANGS]) + (f" +{more} more" if more > 0 else "")


def view_from(flavour: str, rec: dict) -> View:
    """A View from one history record. Only the allow-listed fields are read."""
    data = rec.get("data") or {}
    item = rec.get("series" if flavour == "sonarr" else "movie") or {}
    view = View(flavour=flavour, stage=EVENTS.get(rec.get("eventType", ""), "grabbed"), **_item_fields(flavour, item),
                size=_int(data.get("size")),
                quality=str(((rec.get("quality") or {}).get("quality") or {}).get("name") or ""),
                audio_langs=language_names(rec.get("languages")),
                failure=str(data.get("message") or "") if rec.get("eventType") == "downloadFailed" else "",
                first_at=str(rec.get("date") or ""))
    if flavour == "sonarr" and rec.get("episode"):
        view.episodes = [episode_entry(rec["episode"])]
        if view.stage == "imported":
            view.imported = [view.episodes[0]["id"]]
    return view


def view_from_item(flavour: str, item: dict) -> View:
    """A View for a newly added series or movie."""
    return View(flavour=flavour, stage="added", **_item_fields(flavour, item), first_at=str(item.get("added") or ""))


_LINK = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.I)
_SECRET = re.compile(r"\b(api[_-]?key|apikey|token|passkey|password|secret)=[^\s&)\]]+", re.I)


def scrub(text: str) -> str:
    """Free text from a download client, with links and key=value secrets taken out."""
    return _SECRET.sub(r"\1=[hidden]", _LINK.sub("[link]", text))


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _complete(view: View) -> bool:
    ids = {e["id"] for e in view.episodes}
    return not ids or ids <= set(view.imported)


def render(view: View, name: str, avatar: str, public_url: str, icon: str = "") -> dict:
    """The webhook payload for a View: one embed, posted under `name` with `avatar`; `icon` (else the avatar)
    sits beside the event line, so the app a post came from stays visible."""
    sonarr = view.flavour == "sonarr"
    noun, thing = ("episode", "series") if sonarr else ("movie", "movie")
    stage = view.stage
    partial = stage in ("imported", "upgraded") and not _complete(view)
    label, colour = STAGES[stage if stage in STAGES else "grabbed"]
    if partial:  # what's in is available: the count says how much, yellow says it isn't all there yet
        colour = STAGES["grabbed"][1]
    label = label.format(noun=noun, Noun=noun.capitalize(), thing=thing)

    if sonarr and view.episodes and stage != "added":
        title = f"{view.title} ({episode_code([(e['season'], e['number']) for e in view.episodes])})"
    else:
        title = f"{view.title} ({view.year})" if view.year else view.title
    out: list[dict] = []

    def add(fname: str, value: str, inline: bool = False) -> None:
        if value:
            out.append({"name": fname, "value": _cut(value, 1024), "inline": inline})

    single = view.episodes[0] if sonarr and len(view.episodes) == 1 else None
    if sonarr and view.episodes:
        if single:
            add("Episodes", single["title"] or "TBA")
            add("Airs", airs(single["air"]))
        else:
            lines = [f"E{e['number']:02d} {e['title'] or 'TBA'}" for e in view.episodes[:PACK_TITLES]]
            if len(view.episodes) > PACK_TITLES:
                lines.append(f"+{len(view.episodes) - PACK_TITLES} more")
            add("Episodes", "\n".join(lines))
    if sonarr:
        add("Network", view.network)  # the series' network, on every Sonarr post
    if view.size:
        add("Size", human_size(view.size), True)
    quality = f"{view.old_quality} → {view.quality}" if stage == "upgraded" and view.old_quality else view.quality
    add("Quality", quality, True)
    add("Audio", " · ".join(x for x in (_list_langs(view.audio_langs), view.audio_codec) if x), True)
    add("Subtitles", _list_langs(view.subtitles), True)
    if stage == "failed":
        add("Reason", view.failure)
    if sonarr:
        if single:
            add(f"E{single['number']} Overview", single["overview"])
        else:
            add("Overview", view.overview)
    else:
        add("Studio", view.network, True)
        add("Runtime", f"{view.runtime} min" if view.runtime else "", True)
        add("Overview", view.overview)

    e: dict = {"author": {"name": label}, "title": _cut(title, 256), "color": colour, "fields": out}
    if icon or avatar:
        e["author"]["icon_url"] = icon or avatar
    if public_url and view.slug:
        e["url"] = f"{public_url.rstrip('/')}/{'series' if sonarr else 'movie'}/{view.slug}"
    if partial:
        e["description"] = f"{len(set(view.imported))} of {len(view.episodes)} imported"
    if view.poster:
        e["thumbnail"] = {"url": view.poster}
    if view.fanart:
        e["image"] = {"url": view.fanart}
    if view.first_at:
        e["timestamp"] = view.first_at
    return {"username": name[:80], "avatar_url": avatar, "allowed_mentions": {"parse": []}, "embeds": [e]}


# --- delivery ---

class AnnounceError(RuntimeError):
    """kind: "gone" (the webhook was deleted), "no message" (the message was), "rejected" (Discord refused this
    payload: retrying won't help), "invalid" (ANNOUNCE_WEBHOOK_URL isn't a webhook URL), or "failed" (try again)."""

    def __init__(self, kind: str, detail: str = ""):
        super().__init__(f"{kind} ({detail})" if detail else kind)
        self.kind = kind


WEBHOOK_URL = re.compile(r"^https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+$")


class Webhook:
    """Posts and edits the webhook's own messages."""

    def __init__(self, url: str, session: Any = None, sleep: Callable[[float], None] = time.sleep):
        self.url = url.split("?", 1)[0].rstrip("/")
        self.session = session or requests.Session()
        self.sleep = sleep
        self.problem = "" if WEBHOOK_URL.match(self.url) else (
            "ANNOUNCE_WEBHOOK_URL isn't a Discord webhook URL (https://discord.com/api/webhooks/<id>/<token>)")

    def post(self, payload: dict) -> str:
        return str(self._send("POST", self.url, payload).get("id", ""))

    def edit(self, message_id: str, payload: dict) -> None:
        body = {k: v for k, v in payload.items() if k not in ("username", "avatar_url")}  # an edit keeps the poster
        self._send("PATCH", f"{self.url}/messages/{message_id}", body)

    def _send(self, method: str, url: str, payload: dict) -> dict:
        if self.problem:
            raise AnnounceError("invalid", self.problem)
        for _ in range(3):
            try:
                r = self.session.request(method, url, json=payload, timeout=15,
                                         params={"wait": "true"} if method == "POST" else None)
            except requests.RequestException as exc:
                raise AnnounceError("failed", type(exc).__name__) from None
            if r.status_code == 429:  # rate limited: wait as told, then retry
                try:
                    wait = float(r.json().get("retry_after", 1))
                except (ValueError, TypeError, AttributeError):
                    wait = 2.0
                self.sleep(min(wait, 30))
                continue
            if r.status_code in (401, 404):
                try:
                    code = r.json().get("code")
                except (ValueError, AttributeError):
                    code = None
                raise AnnounceError("no message" if code == 10008 else "gone", f"HTTP {r.status_code}")
            if 400 <= r.status_code < 500:  # Discord's reason names the field, never the webhook's token
                raise AnnounceError("rejected", f"HTTP {r.status_code} {str(getattr(r, 'text', ''))[:200]}".strip())
            if r.status_code >= 300:
                raise AnnounceError("failed", f"HTTP {r.status_code}")
            try:
                return r.json() or {}
            except ValueError:
                return {}
        raise AnnounceError("failed", "rate limited")


# --- the announcer ---

DELETED = ("episodeFileDeleted", "movieFileDeleted")
MAX_PAGES = 20  # 2000 records a poll at most: a longer outage is past ANNOUNCE_MAX_AGE_HOURS anyway
ALERT_AFTER = 3


def _epoch(value: Any, default: float) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return default


def _quality(rec: dict) -> str:
    return str(((rec.get("quality") or {}).get("quality") or {}).get("name") or "")


class Announcer:
    """Reads the instance's history and keeps #announce in step: one message per download."""

    def __init__(self, client: Any, flavour: str, webhook: Any, path: str, name: str, avatar: str, public_url: str,
                 max_age_hours: int = 24, alert: Callable[[str, str], None] | None = None, icon: str = ""):
        self.client, self.flavour, self.webhook, self.path = client, flavour, webhook, path
        self.name, self.avatar, self.public_url, self.icon = name, avatar, public_url, icon
        self.max_age = max(1, max_age_hours) * 3600  # 0 or less would silently turn posts off
        self.alert = alert or (lambda level, text: None)
        self.failures, self.alerted, self.gone_alerted, self.rejected_alerted = 0, False, False, False
        self.beat: Callable[[], None] = lambda: None  # run() sets the health heartbeat
        self.state: dict[str, Any] = {"last_id": None, "messages": {}, "upgrades": {}, "known": None,
                                      "pending": {}}  # pending: added with nothing downloaded yet (id -> seen at)
        if getattr(webhook, "problem", ""):
            log.error("announce: %s; nothing will be posted", webhook.problem)
        try:
            with open(path, encoding="utf-8") as fh:
                self.state.update({k: v for k, v in json.load(fh).items() if k in self.state})
        except (OSError, ValueError, AttributeError):
            pass  # no state yet (or unreadable): start fresh, posting nothing old

    def _save(self) -> None:
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".announce-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh, indent=1, sort_keys=True)
        os.replace(tmp, self.path)

    # --- outcomes ---

    def _failed(self, text: str) -> None:
        self.failures += 1
        log.warning("announce: %s", text)
        if self.failures >= ALERT_AFTER and not self.alerted:
            self.alert("error", f"#announce posts are failing: {text}. They catch up once it's back.")
            self.alerted = True

    def _ok(self) -> None:
        self.failures = 0
        if self.alerted and not self.gone_alerted:  # skipping isn't recovering: wait for a post that goes through
            self.alert("ok", "#announce posts recovered and caught up.")
            self.alerted = False

    def _gone(self) -> None:
        log.warning("announce: the webhook is gone; skipping")
        if not self.gone_alerted:
            self.alert("error", "The #announce webhook is gone (deleted in Discord?). Posts are skipped until "
                                "ANNOUNCE_WEBHOOK_URL is replaced.")
            self.gone_alerted = True

    def _rejected(self, detail: str) -> None:
        log.warning("announce: Discord rejected a post, skipped: %s", detail)
        if not self.rejected_alerted:
            self.alert("error", f"Discord rejected a #announce post, which was skipped: {detail}")
            self.rejected_alerted = True

    def _refused(self, exc: AnnounceError) -> None:
        """A post that won't ever go through: skip it."""
        if exc.kind == "rejected":
            self._rejected(str(exc))
        elif exc.kind == "invalid":
            log.warning("announce: %s; skipping", exc)
            if not self.gone_alerted:
                self.alert("error", f"{exc}. #announce posts are skipped until it's fixed.")
                self.gone_alerted = True
        else:
            self._gone()

    # --- history ---

    def _item_id(self, rec: dict) -> int:
        return int(rec.get("episodeId" if self.flavour == "sonarr" else "movieId") or 0)

    def _new_records(self) -> list[dict] | None:
        """New records, oldest first; None on the first start (which only records the newest id)."""
        last = self.state["last_id"]
        if last is None:
            records = self.client.history_page(1, 1).get("records") or []
            self.state["last_id"] = int(records[0]["id"]) if records else 0
            self._save()
            return None
        found: list[dict] = []
        for page in range(1, MAX_PAGES + 1):
            records = self.client.history_page(page, 100).get("records") or []
            found += [r for r in records if int(r["id"]) > last]
            # Read on while the page ends in new records: an instance that sorts by date can list ids a little
            # out of order, so one old record mid-page doesn't mean the rest are old.
            if len(records) < 100 or int(records[-1]["id"]) <= last:
                break
        else:
            log.warning("announce: over %d new history records since the last poll; older ones are skipped",
                        MAX_PAGES * 100)
        return sorted({int(r["id"]): r for r in found}.values(), key=lambda r: int(r["id"]))

    def _media(self, run_: list[dict]) -> list[dict]:
        """The media info of the run's imported files; none if the instance can't say."""
        read = getattr(self.client, "media_file", None)
        ids: list[int] = []
        for r in run_:
            fid = _int((r.get("data") or {}).get("fileId"))
            if fid and fid not in ids:
                ids.append(fid)
        files: list[dict] = []
        for fid in ids[:MEDIA_FILES] if read else []:
            try:
                found = read(fid)
            except Exception as exc:  # posting goes on without it
                log.warning("announce: media info for file %s unreadable (%s)", fid, type(exc).__name__)
                continue
            if isinstance(found, dict) and found:
                files.append(found)
        return files

    def _runs(self, records: list[dict]) -> list[list[dict]]:
        """Consecutive records of one event for one download become one run: a pack's grab is one post."""
        def key(r: dict) -> tuple:
            # A manual import has no download: one series' (or movie's) consecutive imports are one post.
            return r.get("eventType"), r.get("downloadId") or f"item:{r.get('seriesId') or r.get('movieId') or ''}"

        runs: list[list[dict]] = []
        for r in records:
            k = key(r)
            if runs and k[0] in EVENTS and not k[1].endswith(":") and key(runs[-1][0]) == k:
                runs[-1].append(r)
            else:
                runs.append([r])
        return runs

    def poll(self, now: float | None = None) -> int:
        """Handle new history records; returns how many. Stops at the first post Discord didn't take, so the
        next poll starts there."""
        now = now or time.time()
        try:
            records = self._new_records()
        except Exception as exc:  # the instance is unreachable: try again next poll
            self._failed(f"{self.flavour} history unreadable ({type(exc).__name__})")
            return 0
        if records is None:
            return 0
        handled = 0
        try:
            for run_ in self._runs(records):
                self.beat()  # a long catch-up keeps the container healthy
                posted = self._handle(run_, now)
                self.state["last_id"] = int(run_[-1]["id"])
                handled += len(run_)
                if posted:  # saved right after each post or edit, so a restart never repeats one
                    self._save()
        except AnnounceError as exc:
            self._failed(f"Discord didn't take a post ({exc})")
            self._save()
            return handled
        self._prune(now)
        self._save()
        self._ok()
        return handled

    def _handle(self, run_: list[dict], now: float) -> bool:
        """Announce one run; True if a message was posted or edited."""
        first = run_[0]
        event = first.get("eventType", "")
        if _epoch(first.get("date"), now) < now - self.max_age:
            return False  # too old to announce
        if event in DELETED:
            if (first.get("data") or {}).get("reason") == "Upgrade":
                for r in run_:
                    if self._item_id(r):
                        self.state["upgrades"][str(self._item_id(r))] = {"quality": _quality(r), "at": now}
            return False
        stage = EVENTS.get(event)
        if not stage:
            return False
        download = str(first.get("downloadId") or "")
        entry = self.state["messages"].get(download) if download else None
        if entry and entry.get("at", 0) < now - self.max_age:
            entry = None  # too old to edit: a new message
        view = View.load(entry["view"]) if entry else view_from(self.flavour, first)
        if not entry and stage == "imported" and len(run_) > 1:  # each file once: a grab's size is the release's
            files = {str((r.get("data") or {}).get("importedPath") or r.get("id")): _int((r.get("data") or {}).get("size"))
                     for r in run_}
            view.size = sum(files.values())
        known = {e["id"] for e in view.episodes}
        for r in run_:
            if r.get("episode") and _int(r["episode"].get("id")) not in known:
                view.episodes.append(episode_entry(r["episode"]))
                known.add(_int(r["episode"].get("id")))
        view.episodes.sort(key=lambda e: (e["season"], e["number"]))
        items = [self._item_id(r) for r in run_ if self._item_id(r)]
        upgraded = set(entry.get("upgraded", [])) if entry else set()
        if stage == "grabbed":
            view.stage = "grabbed"
        elif stage == "imported":
            if self.flavour == "sonarr":
                view.imported = sorted(set(view.imported) | set(items))
            marks = [i for i in items if str(i) in self.state["upgrades"]]
            if marks:
                view.old_quality = self.state["upgrades"][str(marks[0])]["quality"]
            upgraded |= set(marks)
            done = set(view.imported) if self.flavour == "sonarr" else set(items)
            view.stage = "upgraded" if done and done <= upgraded else "imported"
            view.quality = _quality(first) or view.quality
            media = media_from_files(self._media(run_))
            if media:
                had_file = bool(view.audio_codec or view.subtitles)  # a pack's earlier file: add to its languages
                for key in ("audio_langs", "subtitles"):
                    old = getattr(view, key) if had_file else []
                    media[key] = old + [n for n in media[key] if n not in old]
                for key, value in media.items():
                    if value or key in ("audio_langs", "subtitles"):
                        setattr(view, key, value)
        else:
            view.stage = "failed"
            view.failure = scrub(str((first.get("data") or {}).get("message") or ""))
        payload = render(view, self.name, self.avatar, self.public_url, self.icon)
        if entry:
            try:
                self.webhook.edit(entry["id"], payload)
            except AnnounceError as exc:
                if exc.kind in ("gone", "rejected", "invalid"):
                    self._refused(exc)
                    return False
                if exc.kind != "no message":
                    raise
                entry = None  # deleted in Discord: post it again
        if not entry:
            try:
                entry = {"id": self.webhook.post(payload), "at": now}
            except AnnounceError as exc:
                if exc.kind != "failed":
                    self._refused(exc)
                    return False
                raise
        self.gone_alerted = self.rejected_alerted = False
        if stage == "imported":
            for i in items:  # used only now that the post went through
                self.state["upgrades"].pop(str(i), None)
        entry["view"], entry["upgraded"] = view.dump(), sorted(upgraded)
        if download:
            self.state["messages"][download] = entry
        return True

    def _prune(self, now: float) -> None:
        cut = now - self.max_age
        self.state["messages"] = {k: v for k, v in self.state["messages"].items() if v.get("at", 0) >= cut}
        self.state["upgrades"] = {k: v for k, v in self.state["upgrades"].items() if v.get("at", 0) >= cut}

    # --- added series/movies ---

    def check_library(self, now: float | None = None) -> int:
        """Post titles added since the last check; the first check only records what's there."""
        now = now or time.time()
        try:
            items = [i for i in self.client.library() if i.get("id") is not None]
        except Exception as exc:
            self._failed(f"{self.flavour} library unreadable ({type(exc).__name__})")
            return 0
        ids = {int(i["id"]) for i in items}
        if self.state["known"] is None:
            self.state["known"] = sorted(ids)
            self._save()
            return 0
        known, posted = set(self.state["known"]), 0
        pending = {k: v for k, v in self.state["pending"].items() if int(k) in ids}
        for item in sorted(items, key=lambda i: int(i["id"])):
            iid = int(item["id"])
            waiting = str(iid) in pending
            if iid in known and not waiting:
                continue
            due = waiting or _epoch(item.get("added"), now) >= now - self.max_age
            if due and not _has_files(self.flavour, item):
                pending.setdefault(str(iid), now)  # added from a list, say: announced at its first download
                known.add(iid)
                continue
            if due:
                try:
                    self.webhook.post(render(view_from_item(self.flavour, item), self.name, self.avatar,
                                             self.public_url, self.icon))
                    posted += 1
                except AnnounceError as exc:
                    if exc.kind == "failed":
                        self._failed(f"Discord didn't take a post ({exc})")
                        break  # not known yet: tried again next check
                    self._refused(exc)
            pending.pop(str(iid), None)
            known.add(iid)
        self.state["known"], self.state["pending"] = sorted(known & ids), pending
        self._save()
        return posted


def _has_files(flavour: str, item: dict) -> bool:
    stats = item.get("statistics") or {}
    if flavour == "sonarr":
        return _int(stats.get("episodeFileCount")) > 0
    return bool(item.get("hasFile")) or _int(stats.get("movieFileCount")) > 0


def run(announcer: Any, seconds: int, library_every: int, stop: threading.Event | None = None,
        wait: Callable[[float], bool] | None = None) -> None:
    """Poll every `seconds`, check the library every `library_every` polls (first at start), until `stop`."""
    stop = stop or threading.Event()
    wait = wait or stop.wait
    announcer.beat = lambda: health.beat("announce", seconds * 3 + 60)
    n = 0
    while not stop.is_set():
        health.beat("announce", seconds * 3 + 60)
        steps = [announcer.poll] + ([announcer.check_library] if n % max(1, library_every) == 0 else [])
        for step in steps:
            try:
                step(time.time())
            except Exception as exc:  # keep posting alive; the next poll may succeed
                log.error("announce: %s crashed (%s)", getattr(step, "__name__", "step"), type(exc).__name__)
        n += 1
        if wait(seconds):
            return
