"""#announce posts: the instance's grabs, imports, upgrades, failures and added titles, with the size
and the file's media info (audio and subtitle languages).

One Discord message per download: the grab's is replaced by a new one when it imports, upgrades or fails,
since Discord notifies on a new message but not on an edit. The title leads with the status: a
notification shows the title, not the event line above it. A View is what a message shows, built only
from an allow-list of history fields: history records also carry indexer download links with the Prowlarr
API key in them, which never reach a post.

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
TITLES = {  # stage -> what the title leads with
    "grabbed": "New release grabbed", "imported": "Imported", "upgraded": "Upgrade imported",
    "failed": "Download failed", "added": "New {thing} added",
}
# A grab the app chose itself: an upgrade by its own rules, which can score a lower quality higher.
AUTOMATIC = {"Rss", "Search", "UserInvokedSearch", "ReleasePush"}
EVENTS = {"grabbed": "grabbed", "downloadFolderImported": "imported", "downloadFailed": "failed"}
TITLE_LIMIT = 256  # Discord's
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
    upgrade: bool = False  # a grab that will replace a file
    automatic: bool = False  # chosen by the app, not picked by a person
    lower: bool = False  # the file it replaces is of better quality, so it's not called an upgrade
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
                automatic=data.get("releaseSource") in AUTOMATIC,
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


def cut(text: str, limit: int) -> str:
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
    if stage == "upgraded" and view.lower:
        label = "{Noun} replaced"
    label = label.format(noun=noun, Noun=noun.capitalize(), thing=thing)

    if sonarr and view.episodes and stage != "added":
        title = f"{view.title} ({episode_code([(e['season'], e['number']) for e in view.episodes])})"
    else:
        title = f"{view.title} ({view.year})" if view.year else view.title
    status = TITLES[stage if stage in TITLES else "grabbed"].format(thing=thing)
    if partial:
        status = "Partly imported"
    elif stage == "grabbed" and view.upgrade:
        status = "Replacement grabbed" if view.lower else "Upgrade grabbed"
    elif stage == "upgraded" and view.lower:
        status = "Replacement imported"
    title = f"{status}: {title}"
    out: list[dict] = []

    def add(fname: str, value: str, inline: bool = False) -> None:
        if value:
            out.append({"name": fname, "value": cut(value, 1024), "inline": inline})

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
    replaces = stage == "upgraded" or (stage == "grabbed" and view.upgrade)
    quality = f"{view.old_quality} → {view.quality}" if replaces and view.old_quality else view.quality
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

    e: dict = {"author": {"name": label}, "title": cut(title, TITLE_LIMIT), "color": colour, "fields": out}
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
    """Posts, edits and deletes the webhook's own messages."""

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

    def delete(self, message_id: str) -> None:
        self._send("DELETE", f"{self.url}/messages/{message_id}", None)

    def _send(self, method: str, url: str, payload: dict | None) -> dict:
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
        self.ranks: dict[str, int] = {}  # the app's order of qualities, read when first needed
        self.state: dict[str, Any] = {"last_id": None, "messages": {}, "upgrades": {}, "known": None,
                                      "pending": {},  # added with nothing downloaded yet (id -> seen at)
                                      "announced": {},  # titles with an import posted (id -> when)
                                      "stale": []}  # grab messages an outcome replaced, still to be deleted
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
        """Consecutive records of one event for one download become one run: a pack's grab is one post. The
        deletes between a pack's imports (an upgrade logs delete, import, delete, import) join the run."""
        def key(r: dict) -> tuple:
            # A manual import has no download: one series' (or movie's) consecutive imports are one post.
            return r.get("eventType"), r.get("downloadId") or f"item:{r.get('seriesId') or r.get('movieId') or ''}"

        runs: list[list[dict]] = []
        for r in records:
            k = key(r)
            i = len(runs) - 1
            while i >= 0 and EVENTS.get(k[0]) == "imported" and runs[i][0].get("eventType") in DELETED:
                i -= 1
            if i >= 0 and k[0] in EVENTS and not k[1].endswith(":") and key(runs[i][0]) == k:
                runs[i:] = [[x for run_ in runs[i:] for x in run_] + [r]]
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
                posted = self._handle(run_, now, records)
                self.state["last_id"] = int(run_[-1]["id"])
                handled += len(run_)
                if posted:  # saved right after each post or edit, so a restart never repeats one
                    self._save()
        except AnnounceError as exc:
            self._failed(f"Discord didn't take a post ({exc})")
            self._save()
            return handled
        self._sweep()
        self._prune(now)
        self._save()
        self._ok()
        return handled

    def _sweep(self) -> None:
        """Delete the grab messages an outcome replaced; one Discord didn't take is tried again next poll."""
        left: list[str] = []
        for mid in self.state["stale"]:
            try:
                self.webhook.delete(mid)
            except AnnounceError as exc:
                if exc.kind == "failed":
                    log.warning("announce: a replaced message wasn't deleted (%s)", exc)
                    left.append(mid)
        self.state["stale"] = left

    def _over(self, run_: list[dict], records: list[dict]) -> bool:
        """Whether a grab's download has already imported or failed, in the records just read."""
        download = run_[0].get("downloadId")
        return bool(download) and any(
            r.get("downloadId") == download and int(r["id"]) > int(run_[-1]["id"])
            and EVENTS.get(r.get("eventType", "")) in ("imported", "failed") for r in records)

    def _replaced_file(self, rec: dict, records: list[dict]) -> tuple[bool, int, str]:
        """Whether a grab replaces a file: (it does, the file's id if it's still there, its quality if known).

        The movie or episode comes with today's file id, so a grab read after its import would see its own
        file: what history says happened next comes first."""
        item = self._item_id(rec)
        for r in records:
            if int(r["id"]) <= int(rec["id"]) or self._item_id(r) != item:
                continue
            if r.get("eventType") in DELETED and (r.get("data") or {}).get("reason") == "Upgrade":
                return True, 0, _quality(r)
            if EVENTS.get(r.get("eventType", "")) == "imported":
                return False, 0, ""
        file_id = _int((rec.get("episode") or {}).get("episodeFileId") if self.flavour == "sonarr"
                       else (rec.get("movie") or {}).get("movieFileId"))
        return bool(file_id), file_id, ""

    def _mark_upgrade(self, view: View, run_: list[dict], records: list[dict]) -> None:
        """Say on a grab's View whether it's an upgrade: like an import, only if every file is replaced."""
        found = [self._replaced_file(r, records) for r in run_]
        view.upgrade, view.lower = all(replaces for replaces, _, _ in found), False
        if not view.upgrade:
            return
        _, file_id, quality = found[0]
        if file_id and not quality:
            try:
                quality = _quality(self.client.media_file(file_id) or {})
            except Exception as exc:  # posting goes on without it
                log.warning("announce: file %s unreadable (%s)", file_id, type(exc).__name__)
        view.old_quality = quality
        view.lower = self._lower(view)

    def _lower(self, view: View) -> bool:
        """Whether a person put a file in place of a better one, by the app's own order of qualities."""
        if view.automatic or not view.old_quality or view.old_quality == view.quality:
            return False
        if not self.ranks:
            try:
                self.ranks = self.client.quality_ranks()
            except Exception as exc:  # posting goes on without them; the next one asks again
                log.warning("announce: quality ranks unreadable (%s)", type(exc).__name__)
        old, new = self.ranks.get(view.old_quality), self.ranks.get(view.quality)
        return old is not None and new is not None and new < old

    def _mark_deleted(self, run_: list[dict], now: float) -> None:
        """Remember the files deleted for an upgrade: the import that follows is one."""
        for r in run_:
            if (r.get("data") or {}).get("reason") == "Upgrade" and self._item_id(r):
                self.state["upgrades"][str(self._item_id(r))] = {"quality": _quality(r), "at": now}

    def _handle(self, run_: list[dict], now: float, records: list[dict]) -> bool:
        """Announce one run; True if a message was posted or edited."""
        first = run_[0]
        event = first.get("eventType", "")
        if _epoch(first.get("date"), now) < now - self.max_age:
            return False  # too old to announce
        self._mark_deleted([r for r in run_ if r.get("eventType") in DELETED], now)
        run_ = [r for r in run_ if r.get("eventType") not in DELETED]
        if not run_:
            return False
        stage = EVENTS.get(event)
        if not stage:
            return False
        download = str(first.get("downloadId") or "")
        entry = self.state["messages"].get(download) if download else None
        if entry and entry.get("at", 0) < now - self.max_age:
            entry = None  # too old to edit: a new message
        view = View.load(entry["view"]) if entry else view_from(self.flavour, first)
        before = view.stage if entry else ""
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
        if stage == "grabbed" and not entry and self._over(run_, records):
            # Only its outcome is posted, a moment from now; what was grabbed is kept for a pack's count.
            self.state["messages"][download] = {"id": "", "at": now, "view": view.dump(), "upgraded": []}
            return True
        if stage == "grabbed":
            view.stage = "grabbed"
            if not entry or view.upgrade:  # a pack's later grab can only make it less of an upgrade
                self._mark_upgrade(view, run_, records)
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
            view.lower = view.stage == "upgraded" and self._lower(view)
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
        # An outcome is a new message, so it notifies; a pack's later imports only edit it.
        done = ("imported", "upgraded")
        replaced = ""
        outcome = view.stage != "grabbed" and before != view.stage and not (before in done and view.stage in done)
        if entry and (outcome or not entry["id"]):  # no id: a grab that wasn't posted
            replaced, entry = entry["id"], None
            view.first_at = str(first.get("date") or view.first_at)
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
        if replaced:
            self.state["stale"].append(replaced)
        if stage == "imported":
            title_id = _int(first.get("seriesId" if self.flavour == "sonarr" else "movieId"))
            if title_id:
                self.state["announced"][str(title_id)] = now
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
        self.state["announced"] = {k: at for k, at in self.state["announced"].items() if at >= cut}

    # --- added series/movies ---

    def check_library(self, now: float | None = None) -> int:
        """Post titles added since the last check, unless their import was posted already; the first check
        only records what's there."""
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
            if due and str(iid) not in self.state["announced"]:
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
