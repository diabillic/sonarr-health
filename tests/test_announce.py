"""#announce posts (announce.py). Shared by the four Sonarr/Radarr agents: keep the copies identical
except the import line below."""

import copy
import json
import threading
from datetime import datetime

import pytest

from sonarr.announce import (AnnounceError, Announcer, View, airs, episode_code, human_size, render, run,
                                   view_from, view_from_item)

HOOK = "https://discord.com/api/webhooks/" + "1/tok"  # split so secret scanners don't flag it
AVATAR = "https://example.invalid/sonarr.png"
PUBLIC = "https://sonarr.example.invalid"

SERIES = {
    "id": 7, "title": "Mike Judges Beavis and Butt-Head", "year": 2022, "titleSlug": "mike-judges-beavis-and-butt-head",
    "network": "Paramount+", "runtime": 22, "overview": "Two teenage slackers, now middle-aged.",
    "added": "2026-12-01T12:00:00Z", "statistics": {"episodeFileCount": 3},
    "images": [
        {"coverType": "banner", "remoteUrl": "https://artworks.example.invalid/banner.jpg"},
        {"coverType": "poster", "url": "/MediaCover/7/poster.jpg?lastWrite=1",
         "remoteUrl": "https://artworks.example.invalid/poster.jpg"},
        {"coverType": "fanart", "remoteUrl": "https://artworks.example.invalid/fanart.jpg"},
    ],
}
EPISODE = {"id": 1901, "seasonNumber": 4, "episodeNumber": 19, "title": "Old Flames",
           "airDateUtc": "2026-12-04T03:30:00Z",
           "overview": "Middle-aged Beavis and Butt-Head try to recapture the magic with their high school crushes."}
GRAB = {
    "id": 100, "eventType": "grabbed", "date": "2026-12-04T04:00:00Z", "downloadId": "SABnzbd_nzo_abc",
    "episodeId": 1901, "seriesId": 7, "sourceTitle": "Beavis.and.Butt-Head.S04E19.1080p.WEB-DL.DDP5.1.H.264-NTb",
    "quality": {"quality": {"name": "WEBDL-1080p"}}, "languages": [{"id": 1, "name": "English"}],
    "data": {"indexer": "NZBFinder (Prowlarr)", "size": "1288490188", "releaseGroup": "NTb",
             "downloadUrl": "http://prowlarr:9696/6/download?apikey=SECRETKEY",
             "guid": "https://nzbfinder.example.invalid/details/x", "nzbInfoUrl": "https://nzbfinder.example.invalid/details/x"},
    "series": SERIES, "episode": EPISODE,
}
IMPORT = {
    "id": 105, "eventType": "downloadFolderImported", "date": "2026-12-04T04:10:00Z", "downloadId": "SABnzbd_nzo_abc",
    "episodeId": 1901, "seriesId": 7, "sourceTitle": GRAB["sourceTitle"], "quality": {"quality": {"name": "WEBDL-1080p"}},
    "data": {"droppedPath": "/downloads/tv/x", "importedPath": "/tv/x", "size": "1288490188", "downloadClientName": "SAB"},
    "series": SERIES, "episode": EPISODE,
}
MOVIE = {
    "id": 31, "title": "Planes, Trains and Automobiles", "year": 1987, "titleSlug": "planes-trains-and-automobiles-2609",
    "studio": "Paramount Pictures", "runtime": 93, "hasFile": True, "overview": "A man must struggle to travel home for Thanksgiving.",
    "added": "2026-12-01T12:00:00Z",
    "images": [{"coverType": "poster", "remoteUrl": "https://image.example.invalid/poster.jpg"},
               {"coverType": "fanart", "remoteUrl": "https://image.example.invalid/fanart.jpg"}],
}
RGRAB = {
    "id": 900, "eventType": "grabbed", "date": "2026-12-04T04:00:00Z", "downloadId": "SABnzbd_nzo_mov", "movieId": 31,
    "sourceTitle": "Planes.Trains.and.Automobiles.1987.720p.BluRay.DTS.x264-nmd", "quality": {"quality": {"name": "Bluray-720p"}},
    "data": {"indexer": "omgwtfnzb (Prowlarr)", "size": "6401864809",
             "downloadUrl": "http://prowlarr:9696/19/download?apikey=SECRETKEY"},
    "movie": MOVIE,
}
RFAILED = {
    "id": 905, "eventType": "downloadFailed", "date": "2026-12-04T05:00:00Z", "downloadId": "SABnzbd_nzo_mov", "movieId": 31,
    "sourceTitle": RGRAB["sourceTitle"], "quality": {"quality": {"name": "Bluray-720p"}},
    "data": {"message": "Manually marked as failed", "size": "6401864809", "indexer": "omgwtfnzb (Prowlarr)"},
    "movie": MOVIE,
}


def embed(view, name="Sonarr", public_url=PUBLIC):
    payload = render(view, name, AVATAR, public_url)
    assert payload["username"] == name and payload["avatar_url"] == AVATAR
    assert payload["allowed_mentions"] == {"parse": []}
    [e] = payload["embeds"]
    return e


def fields(e):
    return {f["name"]: f["value"] for f in e["fields"]}


def pack(n=12, imported=0):
    view = view_from("sonarr", GRAB)
    view.episodes = [{"id": 2000 + i, "season": 1, "number": i, "title": f"Part {i}", "air": "", "overview": ""}
                     for i in range(1, n + 1)]
    view.imported = [2000 + i for i in range(1, imported + 1)]
    return view


def test_human_size():
    assert human_size(528805705) == "504.3 MB"
    assert human_size(6401864809) == "6.0 GB"
    assert human_size(1288490188) == "1.2 GB"
    assert human_size(0) == "0 B"


def test_airs(monkeypatch):
    monkeypatch.delenv("TZ", raising=False)
    assert airs("2026-12-04T03:30:00Z") == "Thu. 10:30 PM"  # Dec 3, Eastern
    assert airs("2026-07-05T16:05:00Z") == "Sun. 12:05 PM"  # daylight time
    assert airs("") == ""


def test_episode_code():
    assert episode_code([(4, 19)]) == "S04E19"
    assert episode_code([(1, 1), (1, 2), (1, 10)]) == "S01E01–E10"
    assert episode_code([(1, 9), (2, 1)]) == "S01–S02"


def test_sonarr_grab_layout():
    e = embed(view_from("sonarr", GRAB))
    assert e["author"] == {"name": "Grabbed", "icon_url": AVATAR}
    assert e["color"] == 0xF1C40F
    assert e["title"] == "New release grabbed: Mike Judges Beavis and Butt-Head (S04E19)"
    assert e["url"] == PUBLIC + "/series/mike-judges-beavis-and-butt-head"
    assert [f["name"] for f in e["fields"]] == ["Episodes", "Airs", "Network", "Size", "Quality", "Audio", "E19 Overview"]
    f = fields(e)
    assert f["Episodes"] == "Old Flames" and f["Airs"] == "Thu. 10:30 PM" and f["Network"] == "Paramount+"
    assert (f["Size"], f["Quality"], f["Audio"]) == ("1.2 GB", "WEBDL-1080p", "English")  # parsed from the release
    assert [x["inline"] for x in e["fields"] if x["name"] in ("Size", "Quality", "Audio")] == [True, True, True]
    assert "Beavis.and.Butt-Head.S04E19" not in json.dumps(e) and "NZBFinder" not in json.dumps(e)
    assert f["E19 Overview"].startswith("Middle-aged Beavis")
    assert e["thumbnail"] == {"url": "https://artworks.example.invalid/poster.jpg"}
    assert e["image"] == {"url": "https://artworks.example.invalid/fanart.jpg"}
    assert e["timestamp"] == "2026-12-04T04:00:00Z"


def test_no_public_url_no_link():
    assert "url" not in embed(view_from("sonarr", GRAB), public_url="")


def test_sonarr_import_turns_green():
    view = view_from("sonarr", IMPORT)
    assert view.stage == "imported" and view.imported == [1901]
    e = embed(view)
    assert e["author"]["name"] == "New episode available" and e["color"] == 0x2ECC71
    assert "description" not in e


def test_upgrade_shows_old_and_new_quality():
    view = view_from("sonarr", IMPORT)
    view.stage, view.old_quality = "upgraded", "WEBDL-720p"
    e = embed(view)
    assert e["author"]["name"] == "Episode upgraded" and e["color"] == 0x3498DB
    assert fields(e)["Quality"] == "WEBDL-720p → WEBDL-1080p"


def test_pack_lists_ten_then_more():
    e = embed(pack(12))
    f = fields(e)
    assert e["title"] == "New release grabbed: Mike Judges Beavis and Butt-Head (S01E01–E12)"
    assert f["Episodes"].splitlines() == [f"E{i:02} Part {i}" for i in range(1, 11)] + ["+2 more"]
    assert "Airs" not in f and "E19 Overview" not in f
    assert f["Overview"] == "Two teenage slackers, now middle-aged."


def test_pack_counts_imports_and_turns_green_when_all_in():
    view = pack(12, imported=4)
    view.stage = "imported"
    e = embed(view)
    assert e["description"] == "4 of 12 imported" and e["color"] == 0xF1C40F
    assert e["author"]["name"] == "New episode available"
    view.imported = [2000 + i for i in range(1, 13)]
    e = embed(view)
    assert "description" not in e and e["color"] == 0x2ECC71 and e["author"]["name"] == "New episode available"


def test_radarr_layout():
    e = embed(view_from("radarr", RGRAB), name="Radarr", public_url="https://radarr.example.invalid")
    assert e["title"] == "New release grabbed: Planes, Trains and Automobiles (1987)"
    assert e["url"] == "https://radarr.example.invalid/movie/planes-trains-and-automobiles-2609"
    assert [f["name"] for f in e["fields"]] == ["Size", "Quality", "Studio", "Runtime", "Overview"]
    f = fields(e)
    assert (f["Size"], f["Studio"], f["Runtime"]) == ("6.0 GB", "Paramount Pictures", "93 min")
    assert e["author"]["name"] == "Grabbed"


def test_radarr_import_and_upgrade_titles():
    view = view_from("radarr", {**RGRAB, "eventType": "downloadFolderImported"})
    assert embed(view)["author"]["name"] == "New movie available"
    view.stage = "upgraded"
    assert embed(view)["author"]["name"] == "Movie upgraded"


def test_failed_is_red_with_reason():
    e = embed(view_from("radarr", RFAILED), name="Radarr")
    assert e["author"]["name"] == "Download failed" and e["color"] == 0xE74C3C
    assert fields(e)["Reason"] == "Manually marked as failed"


def test_added_item():
    e = embed(view_from_item("sonarr", SERIES))
    assert e["author"]["name"] == "New series added" and e["color"] == 0x9B59B6
    assert e["title"] == "New series added: Mike Judges Beavis and Butt-Head (2022)"
    assert fields(e)["Network"] == "Paramount+"
    e = embed(view_from_item("radarr", MOVIE), name="Radarr")
    assert e["author"]["name"] == "New movie added" and e["title"] == "New movie added: Planes, Trains and Automobiles (1987)"


@pytest.mark.parametrize("stage", ["grabbed", "imported", "upgraded", "failed"])
@pytest.mark.parametrize("flavour,rec", [("sonarr", GRAB), ("radarr", RGRAB)])
def test_never_renders_secrets(flavour, rec, stage):
    view = view_from(flavour, rec)
    view.stage = stage
    text = json.dumps(render(view, "X", AVATAR, PUBLIC)) + json.dumps(View.load(json.loads(json.dumps(view.__dict__))).__dict__)
    assert "apikey" not in text and "SECRETKEY" not in text and "9696" not in text and "nzbfinder.example" not in text


def test_view_round_trips_through_json():
    view = view_from("sonarr", GRAB)
    again = View.load(json.loads(json.dumps(view.__dict__)) | {"unknown_later_field": 1})
    assert again == view


def test_long_text_fits():
    rec = copy.deepcopy(GRAB)
    rec["episode"]["overview"] = "x" * 5000
    rec["series"]["title"] = "T" * 400
    e = embed(view_from("sonarr", rec))
    assert len(e["title"]) <= 256
    assert all(len(f["value"]) <= 1024 for f in e["fields"])


# --- the announcer: polling history, one evolving message per download ---

T0 = datetime.fromisoformat("2026-12-04T04:00:00+00:00").timestamp()


def at(minutes: float) -> str:
    return datetime.fromtimestamp(T0 + minutes * 60).astimezone().isoformat()


def ep(i, season=1):
    return {"id": 3000 + i, "seasonNumber": season, "episodeNumber": i, "title": f"Part {i}",
            "airDateUtc": "2026-12-01T01:00:00Z", "overview": f"Overview {i}"}


def rec(rid, event, minutes, dl="dl-1", episode=None, quality="WEBDL-1080p", **data):
    r = {"id": rid, "eventType": event, "date": at(minutes), "sourceTitle": "Show.S01.1080p.WEB-DL-GRP",
         "quality": {"quality": {"name": quality}}, "series": SERIES, "seriesId": 7,
         "data": {"indexer": "NZBFinder (Prowlarr)", "size": "1288490188",
                  "downloadUrl": "http://prowlarr:9696/1/download?apikey=SECRETKEY", **data}}
    if dl:
        r["downloadId"] = dl
    if episode:
        r["episode"], r["episodeId"] = episode, episode["id"]
    return r


class FakeClient:
    def __init__(self, records=(), items=()):
        self.records, self.items, self.calls, self.down = list(records), list(items), 0, False

    def history_page(self, page, size=100):
        self.calls += 1
        if self.down:
            raise RuntimeError("GET /history -> 503")
        ordered = sorted(self.records, key=lambda r: -r["id"])
        return {"page": page, "pageSize": size, "totalRecords": len(ordered),
                "records": copy.deepcopy(ordered[(page - 1) * size:page * size])}

    files: dict = {}
    asked: list = []

    def media_file(self, file_id):
        self.asked = self.asked + [file_id]
        found = self.files.get(file_id, {})
        if isinstance(found, Exception):
            raise found
        return copy.deepcopy(found)

    ranks: dict = {"CAM": 3, "WEBDL-480p": 11, "WEBDL-720p": 15, "Bluray-720p": 16, "HDTV-1080p": 17,
                   "WEBDL-1080p": 18, "WEBRip-1080p": 18, "Bluray-1080p": 19}

    def quality_ranks(self):
        if isinstance(self.ranks, Exception):
            raise self.ranks
        return dict(self.ranks)

    def library(self):
        if self.down:
            raise RuntimeError("GET /series -> 503")
        return copy.deepcopy(self.items)


class FakeWebhook:
    def __init__(self):
        self.posts, self.edits, self.fail, self.messages, self.next_id = [], [], None, {}, 1
        self.deleted, self.fail_delete = [], None

    def post(self, payload):
        if self.fail:
            raise AnnounceError(self.fail)
        mid = str(self.next_id)
        self.next_id += 1
        self.posts.append((mid, payload))
        self.messages[mid] = payload
        return mid

    def edit(self, message_id, payload):
        if self.fail:
            raise AnnounceError(self.fail)
        if message_id not in self.messages:
            raise AnnounceError("no message")
        self.edits.append((message_id, payload))
        self.messages[message_id] = payload

    def delete(self, message_id):
        if self.fail_delete:
            raise AnnounceError(self.fail_delete)
        if self.messages.pop(message_id, None) is None:
            raise AnnounceError("no message")
        self.deleted.append(message_id)


@pytest.fixture
def world(tmp_path):
    class W:
        client, hook, alerts = FakeClient(), FakeWebhook(), []
        path = str(tmp_path / "announce.json")

        def make(self, flavour="sonarr"):
            return Announcer(self.client, flavour, self.hook, self.path, "Sonarr", AVATAR, PUBLIC, 24,
                             lambda level, text: self.alerts.append((level, text)))
    w = W()
    w.announcer = w.make()
    return w


def started(w, newest=0):
    """First poll: remembers the newest id, posts nothing."""
    if newest:
        w.client.records.append(rec(newest, "episodeFileRenamed", 0, dl=None))
    assert w.announcer.poll(T0) == 0


def author(payload):
    return payload["embeds"][0]["author"]["name"]


def test_first_poll_posts_nothing_and_remembers_newest(world):
    world.client.records += [rec(10, "grabbed", 0, episode=ep(1)), rec(11, "downloadFolderImported", 1, episode=ep(1))]
    assert world.announcer.poll(T0) == 0
    assert world.hook.posts == [] and world.hook.edits == []
    world.client.records.append(rec(12, "grabbed", 2, dl="dl-2", episode=ep(2)))
    assert world.announcer.poll(T0 + 180) == 1
    assert [author(p) for _, p in world.hook.posts] == ["Grabbed"]


def test_grab_then_import_leaves_one_message(world):
    started(world, 10)
    world.client.records.append(rec(11, "grabbed", 1, episode=ep(1)))
    world.announcer.poll(T0 + 60)
    world.client.records.append(rec(12, "downloadFolderImported", 5, episode=ep(1)))
    world.announcer.poll(T0 + 360)
    [payload] = world.hook.messages.values()  # the grab's message was replaced
    assert author(payload) == "New episode available"


def test_pack_one_message_counts_imports(world):
    started(world, 10)
    world.client.records += [rec(11 + i, "grabbed", 1, episode=ep(i + 1)) for i in range(4)]
    world.announcer.poll(T0 + 60)
    assert len(world.hook.posts) == 1
    assert world.hook.posts[0][1]["embeds"][0]["title"].endswith("(S01E01–E04)")
    for n, poll in enumerate(([20, 21], [22], [23])):
        world.client.records += [rec(rid, "downloadFolderImported", 5 + n, episode=ep(rid - 19)) for rid in poll]
        world.announcer.poll(T0 + 600 + n * 60)
    assert len(world.hook.posts) == 2 and len(world.hook.edits) == 2  # the first import notifies, the rest edit it
    assert {mid for mid, _ in world.hook.edits} == {world.hook.posts[1][0]} == set(world.hook.messages)
    descriptions = [p["embeds"][0].get("description") for _, p in world.hook.posts[1:] + world.hook.edits]
    assert descriptions == ["2 of 4 imported", "3 of 4 imported", None]
    assert author(world.hook.edits[-1][1]) == "New episode available"


def test_upgrade_across_polls(world):
    started(world, 10)
    world.client.records.append(rec(11, "grabbed", 1, episode=ep(1)))
    world.announcer.poll(T0 + 60)
    world.client.records.append(rec(12, "episodeFileDeleted", 5, dl=None, episode=ep(1), quality="WEBDL-720p",
                                    reason="Upgrade"))
    world.announcer.poll(T0 + 300)
    world.client.records.append(rec(13, "downloadFolderImported", 6, episode=ep(1)))
    world.announcer.poll(T0 + 360)
    payload = world.hook.posts[-1][1]
    assert author(payload) == "Episode upgraded"
    assert fields(payload["embeds"][0])["Quality"] == "WEBDL-720p → WEBDL-1080p"


def test_delete_without_upgrade_reason_is_not_an_upgrade(world):
    started(world, 10)
    world.client.records += [rec(11, "episodeFileDeleted", 5, dl=None, episode=ep(1), reason="Manual"),
                             rec(12, "downloadFolderImported", 6, episode=ep(1))]
    world.announcer.poll(T0 + 360)
    assert author(world.hook.posts[-1][1]) == "New episode available"


def test_discord_down_then_back(world):
    started(world, 10)
    world.hook.fail = "failed"
    for n in range(4):
        world.client.records.append(rec(11 + n, "grabbed", n, dl=f"dl-{n}", episode=ep(n + 1)))
        world.announcer.poll(T0 + n * 60)
    assert world.hook.posts == []
    assert [level for level, _ in world.alerts] == ["error"]
    world.hook.fail = None
    world.announcer.poll(T0 + 600)
    assert [p["embeds"][0]["title"][-7:-1] for _, p in world.hook.posts] == ["S01E01", "S01E02", "S01E03", "S01E04"]
    assert [level for level, _ in world.alerts] == ["error", "ok"]
    world.announcer.poll(T0 + 660)
    assert len(world.hook.posts) == 4


def test_instance_down_alerts_after_three(world):
    started(world, 10)
    world.client.down = True
    for n in range(3):
        world.announcer.poll(T0 + n * 60)
    assert [level for level, _ in world.alerts] == ["error"]
    assert all("SECRETKEY" not in text for _, text in world.alerts)


def test_import_without_grab_posts_new(world):
    started(world, 10)
    world.client.records.append(rec(11, "downloadFolderImported", 1, dl=None, episode=ep(1)))
    world.announcer.poll(T0 + 60)
    assert [author(p) for _, p in world.hook.posts] == ["New episode available"]


def test_deleted_message_posts_new(world):
    started(world, 10)
    world.client.records.append(rec(11, "grabbed", 1, episode=ep(1)))
    world.announcer.poll(T0 + 60)
    world.hook.messages.clear()  # deleted in Discord
    world.client.records.append(rec(12, "downloadFolderImported", 5, episode=ep(1)))
    world.announcer.poll(T0 + 360)
    assert [author(p) for _, p in world.hook.posts] == ["Grabbed", "New episode available"]


def test_failed_replaces_the_grab_in_red(world):
    started(world, 10)
    world.client.records.append(rec(11, "grabbed", 1, episode=ep(1)))
    world.announcer.poll(T0 + 60)
    world.client.records.append(rec(12, "downloadFailed", 5, episode=ep(1), message="Unpacking failed"))
    world.announcer.poll(T0 + 360)
    payload = world.hook.posts[-1][1]
    assert author(payload) == "Download failed" and fields(payload["embeds"][0])["Reason"] == "Unpacking failed"


def test_webhook_gone_skips_and_alerts(world):
    started(world, 10)
    world.hook.fail = "gone"
    world.client.records += [rec(11, "grabbed", 1, dl="a", episode=ep(1)), rec(12, "grabbed", 1, dl="b", episode=ep(2))]
    world.announcer.poll(T0 + 60)
    assert [level for level, _ in world.alerts] == ["error"]  # once, not per record
    world.hook.fail = None
    world.announcer.poll(T0 + 120)
    assert world.hook.posts == []  # skipped, never replayed


def test_old_records_skipped_and_old_messages_not_edited(world):
    started(world, 10)
    world.client.records += [rec(11, "grabbed", -60 * 30, dl="old", episode=ep(1)),
                             rec(12, "grabbed", 0, dl="new", episode=ep(2))]
    world.announcer.poll(T0 + 60)
    assert len(world.hook.posts) == 1
    world.client.records.append(rec(13, "downloadFolderImported", 60 * 25, dl="new", episode=ep(2)))
    world.announcer.poll(T0 + 25 * 3600 + 60)
    assert world.hook.edits == [] and len(world.hook.posts) == 2


def test_library_first_check_records_then_posts_new(world):
    world.client.items = [dict(SERIES, id=1, added=at(-90000)), dict(SERIES, id=2, added=at(-90000))]
    assert world.announcer.check_library(T0) == 0
    world.client.items.append(dict(SERIES, id=3, title="Brand New", added=at(0)))
    assert world.announcer.check_library(T0 + 600) == 1
    assert author(world.hook.posts[0][1]) == "New series added"
    assert world.announcer.check_library(T0 + 1200) == 0


def test_library_retries_a_failed_post(world):
    world.client.items = [dict(SERIES, id=1)]
    world.announcer.check_library(T0)
    world.client.items.append(dict(SERIES, id=3, added=at(0)))
    world.hook.fail = "failed"
    world.announcer.check_library(T0 + 600)
    world.hook.fail = None
    assert world.announcer.check_library(T0 + 1200) == 1


def test_state_survives_restart(world):
    started(world, 10)
    world.client.records.append(rec(11, "grabbed", 1, episode=ep(1)))
    world.announcer.poll(T0 + 60)
    world.announcer = world.make()
    world.client.records.append(rec(12, "downloadFolderImported", 5, episode=ep(1)))
    assert world.announcer.poll(T0 + 360) == 1
    assert len(world.hook.posts) == 2 and len(world.hook.messages) == 1  # it still knew the grab's message


def test_pages_until_last_id(world):
    started(world, 10)
    world.client.records += [rec(11 + i, "episodeFileRenamed", 1, dl=None) for i in range(250)]
    world.client.records.append(rec(300, "grabbed", 2, episode=ep(1)))
    calls = world.client.calls
    assert world.announcer.poll(T0 + 120) == 251
    assert world.client.calls - calls == 3
    assert len(world.hook.posts) == 1


def test_radarr_grab_and_import(world):
    world.announcer = world.make("radarr")
    world.client.records.append(dict(RGRAB, id=10))
    world.announcer.poll(T0)
    world.client.records.append(dict(RGRAB, id=11, date=at(1)))
    world.announcer.poll(T0 + 60)
    world.client.records += [dict(RGRAB, id=12, date=at(2), eventType="movieFileDeleted", downloadId=None,
                                  quality={"quality": {"name": "WEBDL-480p"}}, data={"reason": "Upgrade"}),
                             dict(RGRAB, id=13, date=at(3), eventType="downloadFolderImported")]
    world.announcer.poll(T0 + 300)
    assert author(world.hook.posts[0][1]) == "Grabbed"
    payload = world.hook.posts[-1][1]
    assert author(payload) == "Movie upgraded"
    assert fields(payload["embeds"][0])["Quality"] == "WEBDL-480p → Bluray-720p"
    assert "SECRETKEY" not in json.dumps(world.hook.messages)


def test_run_polls_and_checks_library_then_stops(world):
    stop = threading.Event()
    seen = []

    class Probe:
        def poll(self, now):
            seen.append("poll")
            if seen.count("poll") == 2:
                stop.set()
            return 0

        def check_library(self, now):
            seen.append("library")
            return 0

    run(Probe(), 30, 2, stop, wait=lambda s: stop.is_set())
    assert seen == ["poll", "library", "poll"]


class Resp:
    def __init__(self, status, body=None):
        self.status_code, self.body = status, body if body is not None else {}

    def json(self):
        return self.body


def test_webhook_post_edit_and_errors():
    from sonarr.announce import Webhook
    sent, answers, slept = [], [], []

    class Session:
        def request(self, method, url, **kw):
            sent.append((method, url, kw.get("params"), kw["json"]))
            return answers.pop(0)

    hook = Webhook(HOOK + "?thread_id=5", Session(), sleep=slept.append)
    answers[:] = [Resp(429, {"retry_after": 1.5}), Resp(200, {"id": "777"})]
    payload = {"username": "Sonarr", "avatar_url": AVATAR, "embeds": [{"title": "x"}]}
    assert hook.post(payload) == "777" and slept == [1.5]
    assert sent[-1][:3] == ("POST", HOOK, {"wait": "true"})
    answers[:] = [Resp(200, {"id": "777"})]
    hook.edit("777", payload)
    assert sent[-1][:2] == ("PATCH", HOOK + "/messages/777")
    assert "username" not in sent[-1][3] and sent[-1][3]["embeds"] == [{"title": "x"}]
    for status, body, kind in ((404, {"code": 10008}, "no message"), (404, {"code": 10015}, "gone"),
                               (401, {"code": 50027}, "gone"), (500, {}, "failed")):
        answers[:] = [Resp(status, body)]
        with pytest.raises(AnnounceError) as err:
            hook.edit("777", payload)
        assert err.value.kind == kind


def test_default_name_by_agent():
    from sonarr.announce import default_name
    assert [default_name(a) for a in ("sonarr", "sonarr-anime-agent", "radarr", "radarr4k-agent")] == [
        "Sonarr", "Sonarr Anime", "Radarr", "Radarr 4K"]
    assert default_name("something-else") == "Something Else"


# --- final review fixes ---

def test_pack_size_is_the_release_size(world):
    started(world, 10)
    world.client.records += [rec(11 + i, "grabbed", 1, episode=ep(i + 1), size="4294967296") for i in range(4)]
    world.announcer.poll(T0 + 60)
    assert fields(world.hook.posts[0][1]["embeds"][0])["Size"] == "4.0 GB"


def test_import_without_grab_sizes_each_file_once(world):
    started(world, 10)
    world.client.records += [  # a two-episode file, then another file: 2 GB + 1 GB
        rec(11, "downloadFolderImported", 1, dl="m", episode=ep(1), size="2147483648", importedPath="/tv/a.mkv"),
        rec(12, "downloadFolderImported", 1, dl="m", episode=ep(2), size="2147483648", importedPath="/tv/a.mkv"),
        rec(13, "downloadFolderImported", 1, dl="m", episode=ep(3), size="1073741824", importedPath="/tv/b.mkv")]
    world.announcer.poll(T0 + 60)
    assert fields(world.hook.posts[0][1]["embeds"][0])["Size"] == "3.0 GB"


def test_upgrade_mark_survives_a_failed_post(world):
    started(world, 10)
    world.client.records.append(rec(11, "grabbed", 1, episode=ep(1)))
    world.announcer.poll(T0 + 60)
    world.client.records += [rec(12, "episodeFileDeleted", 5, dl=None, episode=ep(1), quality="WEBDL-720p",
                                 reason="Upgrade"), rec(13, "downloadFolderImported", 6, episode=ep(1))]
    world.hook.fail = "failed"
    world.announcer.poll(T0 + 360)
    world.hook.fail = None
    world.announcer = world.make()  # and a restart in between
    world.announcer.poll(T0 + 420)
    payload = world.hook.posts[-1][1]
    assert author(payload) == "Episode upgraded"
    assert fields(payload["embeds"][0])["Quality"] == "WEBDL-720p → WEBDL-1080p"


def test_rejected_post_is_skipped_and_explained(world):
    started(world, 10)
    world.client.records += [rec(11, "grabbed", 1, dl="a", episode=ep(1)), rec(12, "grabbed", 1, dl="b", episode=ep(2))]

    real_post = world.hook.post
    calls = []

    def post(payload):
        calls.append(payload)
        if len(calls) == 1:
            raise AnnounceError("rejected", 'HTTP 400 {"embeds": ["0"]}')
        return real_post(payload)
    world.hook.post = post
    world.announcer.poll(T0 + 60)
    assert [p["embeds"][0]["title"][-7:-1] for _, p in world.hook.posts] == ["S01E02"]
    [(level, text)] = world.alerts
    assert level == "error" and "HTTP 400" in text and '"embeds"' in text


def test_webhook_names_a_rejection_with_discords_reason():
    from sonarr.announce import Webhook

    class Session:
        def request(self, method, url, **kw):
            r = Resp(400, {"embeds": ["0"]})
            r.text = '{"embeds": ["0"]}'
            return r
    with pytest.raises(AnnounceError) as err:
        Webhook(HOOK, Session()).post({"embeds": []})
    assert err.value.kind == "rejected" and '{"embeds": ["0"]}' in str(err.value)


def test_catch_up_keeps_the_health_beat(world):
    started(world, 10)
    world.client.records += [rec(11 + i, "grabbed", 1, dl=f"d{i}", episode=ep(i + 1)) for i in range(5)]
    beats = []
    world.announcer.beat = lambda: beats.append(1)
    world.announcer.poll(T0 + 60)
    assert len(beats) >= 5


def test_airs_follows_tz(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/London")
    assert airs("2026-12-04T03:30:00Z") == "Fri. 3:30 AM"
    monkeypatch.setenv("TZ", "Not/AZone")
    assert airs("2026-12-04T03:30:00Z") == "Fri. 3:30 AM"  # unknown zone: UTC
    monkeypatch.delenv("TZ")
    assert airs("2026-12-04T03:30:00Z") == "Thu. 10:30 PM"  # no TZ: the image's default, New York


# --- deferred minors ---

def test_pager_reads_on_while_a_page_ends_new(world):
    started(world, 10)
    world.client.records += [rec(11, "grabbed", 1, dl="first", episode=ep(1))]
    world.client.records += [rec(12 + i, "episodeFileRenamed", 1, dl=None) for i in range(189)]
    ordered = sorted(world.client.records, key=lambda r: -r["id"])
    old = next(r for r in ordered if r["id"] == 10)
    ordered.remove(old)
    ordered.insert(50, old)  # date order: an old record mid-page, the page's last record still new

    def history_page(page, size=100):
        return {"records": copy.deepcopy(ordered[(page - 1) * size:page * size])}
    world.client.history_page = history_page
    assert world.announcer.poll(T0 + 60) == 190
    assert len(world.hook.posts) == 1


def test_too_many_new_records_warns(world, caplog, monkeypatch):
    import sonarr.announce as announce
    started(world, 10)
    monkeypatch.setattr(announce, "MAX_PAGES", 1)
    world.client.records += [rec(11 + i, "episodeFileRenamed", 1, dl=None) for i in range(150)]
    with caplog.at_level("WARNING"):
        world.announcer.poll(T0 + 60)
    assert any("older" in r.getMessage() and r.levelname == "WARNING" for r in caplog.records)


def test_max_age_is_at_least_an_hour(world):
    world.announcer = Announcer(world.client, "sonarr", world.hook, world.path, "Sonarr", AVATAR, PUBLIC, 0)
    started(world, 10)
    world.client.records.append(rec(11, "grabbed", 1, episode=ep(1)))
    world.announcer.poll(T0 + 120)
    assert len(world.hook.posts) == 1


def test_webhook_refuses_a_url_that_isnt_discords():
    from sonarr.announce import Webhook
    asked = []

    class Session:
        def request(self, method, url, **kw):
            asked.append(url)
    for url in ("discord://1/t", "https://example.invalid/api/webhooks/1/t", ""):
        with pytest.raises(AnnounceError) as err:
            Webhook(url, Session()).post({"embeds": []})
        assert err.value.kind == "invalid" and "ANNOUNCE_WEBHOOK_URL" in str(err.value)
    assert asked == []
    assert Webhook(HOOK, Session()).problem == ""


def test_bad_webhook_url_is_logged_at_start_and_alerted_once(world, caplog):
    from sonarr.announce import Webhook
    with caplog.at_level("ERROR"):
        world.announcer = Announcer(world.client, "sonarr", Webhook("discord://1/t"), world.path, "Sonarr", AVATAR,
                                    PUBLIC, 24, lambda level, text: world.alerts.append((level, text)))
    assert any("ANNOUNCE_WEBHOOK_URL" in r.getMessage() for r in caplog.records if r.levelname == "ERROR")
    started(world, 10)
    world.client.records += [rec(11, "grabbed", 1, dl="a", episode=ep(1)), rec(12, "grabbed", 1, dl="b", episode=ep(2))]
    world.announcer.poll(T0 + 60)
    [(level, text)] = world.alerts
    assert level == "error" and "ANNOUNCE_WEBHOOK_URL" in text


def test_partial_pack_says_available_not_grabbed():
    view = pack(10, imported=9)
    view.stage = "imported"
    e = embed(view)
    assert e["author"]["name"] == "New episode available" and e["description"] == "9 of 10 imported"
    assert e["color"] == 0xF1C40F  # yellow until every episode is in
    view.stage = "upgraded"
    assert embed(view)["author"]["name"] == "Episode upgraded"


def test_manual_season_import_is_one_post(world):
    started(world, 10)
    world.client.records += [rec(11 + i, "downloadFolderImported", 1, dl=None, episode=ep(i + 1),
                                 importedPath=f"/tv/e{i + 1}.mkv") for i in range(3)]
    world.announcer.poll(T0 + 60)
    [(_, payload)] = world.hook.posts
    assert payload["embeds"][0]["title"].endswith("(S01E01–E03)") and author(payload) == "New episode available"


def test_no_recovered_note_while_the_webhook_is_gone(world):
    started(world, 10)
    world.hook.fail = "failed"
    for n in range(3):
        world.client.records.append(rec(11 + n, "grabbed", n, dl=f"dl-{n}", episode=ep(n + 1)))
        world.announcer.poll(T0 + n * 60)
    world.hook.fail = "gone"
    world.announcer.poll(T0 + 300)
    assert [level for level, _ in world.alerts] == ["error", "error"]  # failing, then gone: no "recovered"
    world.hook.fail = None
    world.client.records.append(rec(20, "grabbed", 6, dl="new", episode=ep(9)))
    world.announcer.poll(T0 + 420)
    assert [level for level, _ in world.alerts] == ["error", "error", "ok"]


def test_failure_reason_is_scrubbed(world):
    started(world, 10)
    world.client.records.append(rec(11, "downloadFailed", 1, episode=ep(1),
                                    message="Couldn't fetch https://idx.example.invalid/get?id=1&apikey=SECRET2 "
                                            "(token=SECRET3), retrying later"))
    world.announcer.poll(T0 + 60)
    text = json.dumps(world.hook.posts[0][1])
    assert "SECRET2" not in text and "SECRET3" not in text and "idx.example" not in text
    assert "retrying later" in text


# --- media info ---

ANIME_FILE = {"id": 55, "relativePath": "Season 1/A Wild Last Boss Appeared! - S01E07.mkv",
              "path": "/anime/A Wild Last Boss Appeared!/Season 1/x.mkv",
              "mediaInfo": {"audioChannels": 2, "audioCodec": "AAC", "audioLanguages": "jpn", "videoBitDepth": 8,
                            "videoCodec": "x264", "videoDynamicRangeType": "", "subtitles": "ara/eng",
                            "resolution": "1920x1080"}}
UHD_FILE = {"id": 56, "relativePath": "Movie (2024).mp4",
            "mediaInfo": {"audioChannels": 7.1, "audioCodec": "TrueHD Atmos", "audioLanguages": "eng/fre/eng",
                          "videoBitDepth": 10, "videoCodec": "x265", "videoDynamicRangeType": "DV HDR10",
                          "subtitles": "eng/eng/spa/und/xyz"}}


def test_media_from_a_file():
    from sonarr.announce import media_from_files
    assert media_from_files([ANIME_FILE]) == {"audio_codec": "AAC 2.0",
                                              "audio_langs": ["Japanese"], "subtitles": ["Arabic", "English"]}
    assert media_from_files([UHD_FILE]) == {"audio_codec": "TrueHD Atmos 7.1", "audio_langs": ["English", "French"],
                                            "subtitles": ["English", "Spanish", "XYZ"]}
    assert media_from_files([]) == {}


def test_media_fields_render_after_import():
    view = view_from("sonarr", IMPORT)
    for k, v in {"audio_codec": "AAC 2.0", "audio_langs": ["Japanese"],
                 "subtitles": ["Arabic", "English"]}.items():
        setattr(view, k, v)
    e = embed(view)
    names = [f["name"] for f in e["fields"]]
    assert names[names.index("Size"):names.index("Size") + 4] == ["Size", "Quality", "Audio", "Subtitles"]
    assert "Container" not in names and "Video" not in names
    f = fields(e)
    assert (f["Audio"], f["Subtitles"]) == ("Japanese · AAC 2.0", "Arabic, English")
    assert all(x["inline"] for x in e["fields"] if x["name"] in ("Size", "Quality", "Audio", "Subtitles"))
    view.subtitles = [f"L{i}" for i in range(12)]
    assert fields(embed(view))["Subtitles"] == "L0, L1, L2, L3, L4, L5, L6, L7 +4 more"


def test_import_reads_the_files_media_info(world):
    started(world, 10)
    world.client.files = {55: ANIME_FILE, 56: {**ANIME_FILE, "mediaInfo": {**ANIME_FILE["mediaInfo"], "subtitles": "eng/por"}}}
    world.client.records.append(rec(11, "grabbed", 1, dl="p", episode=ep(1)))
    world.announcer.poll(T0 + 60)
    world.client.records += [rec(12, "downloadFolderImported", 2, dl="p", episode=ep(1), fileId=55)]
    world.announcer.poll(T0 + 120)
    f = fields(world.hook.posts[-1][1]["embeds"][0])
    assert (f["Audio"], f["Subtitles"]) == ("Japanese · AAC 2.0", "Arabic, English")
    assert "Container" not in f and "Video" not in f
    world.client.records += [rec(13, "downloadFolderImported", 3, dl="p", episode=ep(2), fileId=56)]
    world.announcer.poll(T0 + 180)  # a pack's next file adds its subtitles
    assert fields(world.hook.edits[-1][1]["embeds"][0])["Subtitles"] == "Arabic, English, Portuguese"
    assert world.client.asked == [55, 56]


def test_unreadable_media_info_still_posts(world):
    started(world, 10)
    world.client.files = {55: RuntimeError("GET /episodefile/55 -> 500")}
    world.client.records.append(rec(11, "downloadFolderImported", 1, dl="q", episode=ep(1), fileId=55))
    world.announcer.poll(T0 + 60)
    f = fields(world.hook.posts[0][1]["embeds"][0])
    assert "Subtitles" not in f and author(world.hook.posts[0][1]) == "New episode available"


def test_pack_and_import_show_the_network():
    e = embed(pack(12))
    assert [f["name"] for f in e["fields"]][:2] == ["Episodes", "Network"]
    assert fields(embed(view_from("sonarr", IMPORT)))["Network"] == "Paramount+"
    assert "Network" not in fields(embed(view_from("radarr", RGRAB), name="Radarr"))


def test_added_without_files_waits_for_the_first_download(world):
    world.client.items = [dict(SERIES, id=1)]
    world.announcer.check_library(T0)
    empty = dict(SERIES, id=4, title="Vought Rising", added=at(0), statistics={"episodeFileCount": 0})
    world.client.items.append(empty)
    assert world.announcer.check_library(T0 + 600) == 0  # added from a list, nothing downloaded
    world.announcer = world.make()  # still waiting after a restart
    assert world.announcer.check_library(T0 + 1200) == 0
    world.client.items[-1] = dict(empty, statistics={"episodeFileCount": 1})
    assert world.announcer.check_library(T0 + 30 * 86400) == 1  # whenever the first file lands
    assert world.hook.posts[0][1]["embeds"][0]["title"] == "New series added: Vought Rising (2022)"
    assert world.announcer.check_library(T0 + 30 * 86400 + 600) == 0


def test_waiting_title_removed_from_the_library_is_forgotten(world):
    world.client.items = [dict(SERIES, id=1)]
    world.announcer.check_library(T0)
    world.client.items.append(dict(SERIES, id=4, added=at(0), statistics={"episodeFileCount": 0}))
    world.announcer.check_library(T0 + 600)
    assert "4" in world.announcer.state["pending"]
    world.client.items.pop()
    world.announcer.check_library(T0 + 1200)
    assert world.announcer.state["pending"] == {}


def test_radarr_movie_without_file_waits(world):
    world.announcer = world.make("radarr")
    world.client.items = [dict(MOVIE, id=1)]
    world.announcer.check_library(T0)
    world.client.items.append(dict(MOVIE, id=2, added=at(0), hasFile=False))
    assert world.announcer.check_library(T0 + 600) == 0
    world.client.items[-1] = dict(MOVIE, id=2, added=at(0), hasFile=True)
    assert world.announcer.check_library(T0 + 1200) == 1
    assert author(world.hook.posts[0][1]) == "New movie added"


# --- Release Bot ---

def test_posts_as_release_bot_with_the_apps_icon_as_avatar_and_beside_the_event():
    from sonarr import announce
    from sonarr.announce import BOT_NAME
    assert BOT_NAME == "Release Bot" and not hasattr(announce, "BOT_AVATAR")  # no Tux: each app's own icon
    payload = render(view_from("sonarr", GRAB), BOT_NAME, AVATAR, PUBLIC, icon=AVATAR)
    assert payload["username"] == "Release Bot" and payload["avatar_url"] == AVATAR
    assert payload["embeds"][0]["author"] == {"name": "Grabbed", "icon_url": AVATAR}


def test_announcer_posts_as_the_bot_with_the_apps_icon(world):
    tux = "https://example.invalid/tux.png"
    world.announcer = Announcer(world.client, "sonarr", world.hook, world.path, "Release Bot", tux, PUBLIC, 24,
                                icon=AVATAR)
    started(world, 10)
    world.client.records.append(rec(11, "grabbed", 1, episode=ep(1)))
    world.announcer.poll(T0 + 60)
    world.client.items = [dict(SERIES, id=1)]
    world.announcer.check_library(T0 + 60)
    world.client.items.append(dict(SERIES, id=2, added=at(1)))
    world.announcer.check_library(T0 + 120)
    for _, p in world.hook.posts:
        assert (p["username"], p["avatar_url"], p["embeds"][0]["author"]["icon_url"]) == ("Release Bot", tux, AVATAR)
    assert len(world.hook.posts) == 2



# --- the status in the title, and an outcome that notifies ---

def title(payload):
    return payload["embeds"][0]["title"]


def current(world):
    """What the channel shows, oldest first."""
    return [title(p) for p in world.hook.messages.values()]


def radarr_world(world, *records):
    """A Radarr announcer that has seen nothing yet, then the records."""
    world.announcer = world.make("radarr")
    world.client.records.append(dict(RGRAB, id=10))
    world.announcer.poll(T0)
    world.client.records += list(records)


def movie(file_id):
    return dict(MOVIE, movieFileId=file_id)


def test_titles_lead_with_the_status():
    view = view_from("radarr", RGRAB)
    name = "Planes, Trains and Automobiles (1987)"
    for stage, upgrade, status in (("grabbed", False, "New release grabbed"), ("grabbed", True, "Upgrade grabbed"),
                                   ("imported", False, "Imported"), ("upgraded", False, "Upgrade imported"),
                                   ("failed", False, "Download failed")):
        view.stage, view.upgrade = stage, upgrade
        assert embed(view)["title"] == f"{status}: {name}"
    assert embed(view_from_item("radarr", MOVIE))["title"] == f"New movie added: {name}"
    assert embed(view_from_item("sonarr", SERIES))["title"].startswith("New series added: ")
    half = pack(4, imported=2)
    half.stage = "imported"
    assert embed(half)["title"].startswith("Partly imported: ")


def test_grab_of_a_movie_with_a_file_is_an_upgrade(world):
    radarr_world(world, dict(RGRAB, id=11, date=at(1), movie=movie(55)))
    world.client.files = {55: {"quality": {"quality": {"name": "WEBDL-480p"}}}}
    world.announcer.poll(T0 + 60)
    [(_, p)] = world.hook.posts
    assert title(p).startswith("Upgrade grabbed: ")
    assert fields(p["embeds"][0])["Quality"] == "WEBDL-480p → Bluray-720p"


def grab_over(world, old, new, source="InteractiveSearch", ranks=None):
    """The post for a grab of `new`, picked by `source`, while the movie has an `old` file."""
    radarr_world(world, dict(RGRAB, id=11, date=at(1), movie=movie(55), quality={"quality": {"name": new}},
                             data=dict(RGRAB["data"], releaseSource=source)))
    world.client.files = {55: {"quality": {"quality": {"name": old}}}}
    if ranks is not None:
        world.client.ranks = ranks
    world.announcer.poll(T0 + 60)
    [(_, p)] = world.hook.posts
    assert fields(p["embeds"][0])["Quality"] == f"{old} → {new}"
    return title(p).split(":")[0]


def test_picking_a_worse_copy_is_a_replacement(world):
    assert grab_over(world, "HDTV-1080p", "CAM") == "Replacement grabbed"
    assert world.announcer.state["messages"]["SABnzbd_nzo_mov"]["view"]["lower"] is True


@pytest.mark.parametrize("old,new", [("CAM", "HDTV-1080p"), ("WEBDL-1080p", "WEBRip-1080p"),
                                     ("WEBDL-1080p", "WEBDL-1080p"), ("HDTV-1080p", "Made up")])
def test_picking_a_better_or_equal_copy_is_an_upgrade(world, old, new):
    assert grab_over(world, old, new) == "Upgrade grabbed"


@pytest.mark.parametrize("source", ["Rss", "Search", "UserInvokedSearch", "ReleasePush"])
def test_what_the_app_chose_is_an_upgrade_by_its_own_rules(world, source):
    """It can score a lower quality higher, by the profile's custom formats."""
    assert grab_over(world, "Bluray-1080p", "WEBDL-1080p", source) == "Upgrade grabbed"


def test_without_the_ranks_it_still_posts_and_asks_again(world, caplog):
    assert grab_over(world, "HDTV-1080p", "CAM", ranks=RuntimeError("GET /qualitydefinition -> 500")) == "Upgrade grabbed"
    assert "ranks" in caplog.text
    del world.client.ranks
    world.client.records.append(dict(RGRAB, id=12, date=at(2), movie=movie(55), downloadId="next",
                                     quality={"quality": {"name": "CAM"}}))
    world.announcer.poll(T0 + 120)
    assert current(world)[-1].startswith("Replacement grabbed: ")


@pytest.mark.parametrize("source,status,line", [("InteractiveSearch", "Replacement imported", "Episode replaced"),
                                                ("Rss", "Upgrade imported", "Episode upgraded")])
def test_a_worse_copy_that_imports_says_so_too(world, source, status, line):
    started(world, 10)
    world.client.records.append(rec(11, "grabbed", 1, episode=ep(1), quality="WEBDL-720p", releaseSource=source))
    world.announcer.poll(T0 + 60)
    world.client.records += [
        rec(12, "episodeFileDeleted", 5, dl=None, episode=ep(1), quality="WEBDL-1080p", reason="Upgrade"),
        rec(13, "downloadFolderImported", 5, episode=ep(1), quality="WEBDL-720p")]
    world.announcer.poll(T0 + 360)
    [p] = world.hook.messages.values()
    assert title(p).startswith(f"{status}: ") and author(p) == line
    assert fields(p["embeds"][0])["Quality"] == "WEBDL-1080p → WEBDL-720p"


def test_what_came_in_decides_not_what_was_expected(world):
    """Radarr can read a file as better than its release name."""
    started(world, 10)
    world.client.records.append(rec(11, "grabbed", 1, episode=dict(ep(1), episodeFileId=70), quality="CAM",
                                    releaseSource="InteractiveSearch"))
    world.client.files = {70: {"quality": {"quality": {"name": "WEBDL-720p"}}}}
    world.announcer.poll(T0 + 60)
    assert current(world)[0].startswith("Replacement grabbed: ")
    world.client.records += [
        rec(12, "episodeFileDeleted", 5, dl=None, episode=ep(1), quality="WEBDL-720p", reason="Upgrade"),
        rec(13, "downloadFolderImported", 5, episode=ep(1), quality="HDTV-1080p")]
    world.announcer.poll(T0 + 360)
    assert [t.split(":")[0] for t in current(world)] == ["Upgrade imported"]


def test_grab_of_a_movie_without_a_file_is_new(world):
    radarr_world(world, dict(RGRAB, id=11, date=at(1), movie=movie(0)))
    world.announcer.poll(T0 + 60)
    [(_, p)] = world.hook.posts
    assert title(p).startswith("New release grabbed: ") and world.client.asked == []


def test_unreadable_old_file_is_still_an_upgrade(world):
    radarr_world(world, dict(RGRAB, id=11, date=at(1), movie=movie(55)))
    world.client.files = {55: RuntimeError("GET /moviefile/55 -> 500")}
    world.announcer.poll(T0 + 60)
    [(_, p)] = world.hook.posts
    assert title(p).startswith("Upgrade grabbed: ") and fields(p["embeds"][0])["Quality"] == "Bluray-720p"


def test_grab_is_judged_by_history_before_todays_file(world):
    """The movie's file id is today's: another download may have brought that file since the grab."""
    done = movie(56)
    other = dict(RGRAB, id=12, date=at(2), movie=done, eventType="downloadFolderImported", downloadId="other")
    radarr_world(world, dict(RGRAB, id=11, date=at(1), movie=done), other)
    world.announcer.poll(T0 + 180)
    assert [title(p).split(":")[0] for _, p in world.hook.posts] == ["New release grabbed", "Imported"]


def test_grab_whose_replaced_file_is_gone_by_the_time_its_read(world):
    done = movie(56)
    radarr_world(world, dict(RGRAB, id=11, date=at(1), movie=done),
                 dict(RGRAB, id=12, date=at(2), movie=done, eventType="movieFileDeleted", downloadId=None,
                      quality={"quality": {"name": "WEBDL-480p"}}, data={"reason": "Upgrade"}))
    world.announcer.poll(T0 + 180)
    [(_, p)] = world.hook.posts
    assert title(p).startswith("Upgrade grabbed: ")
    assert fields(p["embeds"][0])["Quality"] == "WEBDL-480p → Bluray-720p"


@pytest.mark.parametrize("event,status", [("downloadFolderImported", "Imported"), ("downloadFailed", "Download failed")])
def test_download_over_before_its_read_notifies_once(world, event, status):
    started(world, 10)
    world.client.records += [rec(11, "grabbed", 1, episode=ep(1)), rec(12, event, 1, episode=ep(1))]
    world.announcer.poll(T0 + 90)
    [(_, p)] = world.hook.posts
    assert title(p).startswith(f"{status}: ") and world.hook.edits == [] and world.hook.deleted == []


def test_fast_upgrade_notifies_once_as_an_upgrade(world):
    started(world, 10)
    world.client.records += [
        rec(11, "grabbed", 1, episode=dict(ep(1), episodeFileId=70)),
        rec(12, "episodeFileDeleted", 1, dl=None, episode=ep(1), quality="WEBDL-720p", reason="Upgrade"),
        rec(13, "downloadFolderImported", 1, episode=ep(1))]
    world.announcer.poll(T0 + 90)
    [(_, p)] = world.hook.posts
    assert title(p).startswith("Upgrade imported: ") and fields(p["embeds"][0])["Quality"] == "WEBDL-720p → WEBDL-1080p"


def test_fast_start_of_a_pack_still_counts_all_its_episodes(world):
    started(world, 10)
    world.client.records += [rec(11 + i, "grabbed", 1, episode=ep(i + 1)) for i in range(4)]
    world.client.records += [rec(15, "downloadFolderImported", 1, episode=ep(1))]
    world.announcer.poll(T0 + 90)
    [(mid, p)] = world.hook.posts
    assert title(p).startswith("Partly imported: ") and p["embeds"][0]["description"] == "1 of 4 imported"
    world.client.records += [rec(16 + i, "downloadFolderImported", 2, episode=ep(i + 2)) for i in range(3)]
    world.announcer.poll(T0 + 150)
    assert len(world.hook.posts) == 1 and title(world.hook.messages[mid]).startswith("Imported: ")


def test_fast_download_is_posted_once_discord_is_back(world):
    started(world, 10)
    world.client.records += [rec(11 + i, "grabbed", 1, episode=ep(i + 1)) for i in range(2)]
    world.client.records += [rec(13, "downloadFolderImported", 1, episode=ep(1))]
    world.hook.fail = "failed"
    world.announcer.poll(T0 + 90)
    assert world.hook.posts == []
    world.hook.fail = None
    world.announcer = world.make()  # and a restart in between
    world.announcer.poll(T0 + 150)
    [(_, p)] = world.hook.posts
    assert p["embeds"][0]["description"] == "1 of 2 imported"


def test_unposted_grab_is_never_edited(world):
    """The outcome was refused, so there's no message; what comes next is posted."""
    started(world, 10)
    world.client.records += [rec(11, "grabbed", 1, episode=ep(1)), rec(12, "downloadFolderImported", 1, episode=ep(1))]
    world.hook.fail = "rejected"
    world.announcer.poll(T0 + 90)
    world.hook.fail = None
    world.client.records.append(rec(13, "grabbed", 3, episode=ep(2)))
    world.announcer.poll(T0 + 210)
    assert len(world.hook.posts) == 1 and world.hook.edits == [] and "" not in world.hook.deleted


def test_sonarr_grab_is_an_upgrade_only_if_every_episode_has_a_file(world):
    started(world, 10)
    has, lacks = dict(ep(1), episodeFileId=70), dict(ep(2), episodeFileId=0)
    world.client.records += [rec(11, "grabbed", 1, dl="a", episode=has), rec(12, "grabbed", 1, dl="b", episode=has),
                             rec(13, "grabbed", 1, dl="b", episode=lacks)]
    world.announcer.poll(T0 + 60)
    assert [t.split(":")[0] for t in current(world)] == ["Upgrade grabbed", "New release grabbed"]


@pytest.mark.parametrize("event,status", [("downloadFolderImported", "Imported"), ("downloadFailed", "Download failed")])
def test_outcome_is_a_new_message_and_the_grabs_goes(world, event, status):
    started(world, 10)
    world.client.records.append(rec(11, "grabbed", 1, episode=ep(1)))
    world.announcer.poll(T0 + 60)
    world.client.records.append(rec(12, event, 5, episode=ep(1)))
    world.announcer.poll(T0 + 360)
    assert len(world.hook.posts) == 2 and world.hook.edits == []
    assert world.hook.deleted == [world.hook.posts[0][0]]
    assert [t.split(":")[0] for t in current(world)] == [status]
    assert world.hook.posts[1][1]["embeds"][0]["timestamp"] == at(5)  # when it happened, not the grab


def test_grab_stays_until_its_outcome_is_posted(world):
    started(world, 10)
    world.client.records.append(rec(11, "grabbed", 1, episode=ep(1)))
    world.announcer.poll(T0 + 60)
    world.client.records.append(rec(12, "downloadFolderImported", 5, episode=ep(1)))
    world.hook.fail = "failed"
    world.announcer.poll(T0 + 360)
    assert world.hook.deleted == [] and len(world.hook.messages) == 1


def test_a_delete_discord_didnt_take_is_retried_after_a_restart(world):
    started(world, 10)
    world.client.records.append(rec(11, "grabbed", 1, episode=ep(1)))
    world.announcer.poll(T0 + 60)
    world.client.records.append(rec(12, "downloadFolderImported", 5, episode=ep(1)))
    world.hook.fail_delete = "failed"
    world.announcer.poll(T0 + 360)
    assert len(world.hook.messages) == 2 and world.alerts == []
    world.hook.fail_delete = None
    world.announcer = world.make()
    world.announcer.poll(T0 + 420)
    assert [t.split(":")[0] for t in current(world)] == ["Imported"] and len(world.hook.posts) == 2
    assert world.announcer.state["stale"] == []


def test_upgraded_season_pack_is_one_notification(world):
    """Sonarr logs delete, import, delete, import: the post covers them all, not "1 of 4"."""
    started(world, 10)
    world.client.records += [rec(11 + i, "grabbed", 1, episode=dict(ep(i + 1), episodeFileId=70 + i)) for i in range(4)]
    world.announcer.poll(T0 + 60)
    for i in range(4):
        world.client.records += [
            rec(20 + 2 * i, "episodeFileDeleted", 5, dl=None, episode=ep(i + 1), quality="WEBDL-720p", reason="Upgrade"),
            rec(21 + 2 * i, "downloadFolderImported", 5, episode=ep(i + 1))]
    world.announcer.poll(T0 + 360)
    assert len(world.hook.posts) == 2 and world.hook.edits == []
    assert [t.split(":")[0] for t in current(world)] == ["Upgrade imported"]
    assert world.announcer.state["upgrades"] == {} and world.announcer.state["last_id"] == 27


def test_a_later_downloads_upgrade_isnt_credited_to_the_one_before(world):
    started(world, 10)
    world.client.records += [
        rec(11, "downloadFolderImported", 1, dl="a", episode=ep(1), quality="WEBDL-720p"),
        rec(12, "episodeFileDeleted", 2, dl=None, episode=ep(1), quality="WEBDL-720p", reason="Upgrade"),
        rec(13, "downloadFolderImported", 2, dl="b", episode=ep(1))]
    world.announcer.poll(T0 + 180)
    assert [t.split(":")[0] for t in current(world)] == ["Imported", "Upgrade imported"]


def test_downloaded_title_gets_no_added_post_on_top(world):
    world.announcer = world.make("radarr")
    world.client.items = [dict(MOVIE, id=1)]
    world.client.records.append(dict(RGRAB, id=10))
    world.announcer.poll(T0)
    world.announcer.check_library(T0)
    world.client.items.append(dict(MOVIE, id=31, added=at(0), hasFile=False))
    world.announcer.check_library(T0 + 30)
    world.client.records.append(dict(RGRAB, id=11, date=at(1), eventType="downloadFolderImported"))
    world.announcer.poll(T0 + 90)
    world.client.items[-1] = dict(world.client.items[-1], hasFile=True)
    assert world.announcer.check_library(T0 + 120) == 0
    assert current(world) == ["Imported: Planes, Trains and Automobiles (1987)"]
    assert world.announcer.state["pending"] == {} and world.announcer.check_library(T0 + 90 * 86400) == 0


def test_webhook_delete():
    from sonarr.announce import Webhook
    sent = []

    class Session:
        def request(self, method, url, **kw):
            sent.append((method, url))
            return Resp(204)

    Webhook(HOOK, Session()).delete("777")
    assert sent == [("DELETE", HOOK + "/messages/777")]
