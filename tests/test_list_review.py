import pathlib
import re
from unittest.mock import MagicMock

import pytest

from sonarr.config import Config
from sonarr.sonarr import Sonarr


def test_config_list_review_defaults_and_parsing(monkeypatch):
    monkeypatch.setenv("SONARR_URL", "http://sonarr:8989")
    monkeypatch.setenv("SONARR_API_KEY", "k")
    for k in ("SONARR_INSTANCES", "DISCORD_BOT_TOKEN", "LIST_REVIEW_CHANNEL_ID", "DISCORD_ALLOWED_USERS"):
        monkeypatch.delenv(k, raising=False)
    c = Config.from_env()
    assert not c.list_review_enabled
    assert c.discord_allowed_users == frozenset()
    assert c.list_review_path.endswith("list-review.json")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "bot-tok")
    monkeypatch.setenv("LIST_REVIEW_CHANNEL_ID", "987654321098765432")
    monkeypatch.setenv("DISCORD_ALLOWED_USERS", "10, 20\n30")
    c2 = Config.from_env()
    assert c2.list_review_enabled
    assert c2.list_review_channel_id == 987654321098765432
    assert c2.discord_allowed_users == frozenset({10, 20, 30})


@pytest.mark.parametrize("var,val", [("LIST_REVIEW_CHANNEL_ID", "bad"), ("DISCORD_ALLOWED_USERS", "10,bad")])
def test_config_list_review_rejects_bad_ids(monkeypatch, var, val):
    monkeypatch.setenv("SONARR_URL", "http://sonarr:8989")
    monkeypatch.setenv("SONARR_API_KEY", "k")
    monkeypatch.delenv("SONARR_INSTANCES", raising=False)
    monkeypatch.setenv(var, val)
    with pytest.raises(SystemExit):
        Config.from_env()


def test_sonarr_delete_series_and_add_exclusion_requests():
    client = Sonarr("http://sonarr:8989", "key")
    resp = MagicMock(status_code=200, content=b"")
    client.session.request = MagicMock(return_value=resp)
    client.delete_series(12, delete_files=True, add_exclusion=True)
    client.session.request.assert_called_once_with(
        "DELETE",
        "http://sonarr:8989/api/v3/series/12",
        timeout=30.0,
        params={"deleteFiles": "true", "addImportListExclusion": "true"},
    )
    resp2 = MagicMock(status_code=201, content=b'{"id": 7}')
    resp2.json.return_value = {"id": 7}
    client.session.request = MagicMock(return_value=resp2)
    assert client.add_import_list_exclusion(79168, "Friends") == {"id": 7}
    client.session.request.assert_called_once_with(
        "POST",
        "http://sonarr:8989/api/v3/importlistexclusion",
        timeout=30.0,
        json={"tvdbId": 79168, "title": "Friends"},
    )
    with pytest.raises(ValueError):
        client.delete_series(0, delete_files=True, add_exclusion=True)
    with pytest.raises(ValueError):
        client.add_import_list_exclusion(0, "Bad")


@pytest.mark.parametrize("path", [".github/workflows/deploy.yml", ".public/overlay/.github/workflows/deploy.yml"])
def test_deploy_workflows_include_list_review_vars_and_canaries(path):
    wf_path = pathlib.Path(__file__).resolve().parent.parent / path
    if not wf_path.exists():
        pytest.skip(f"{path} is not present (e.g. in public mirror)")
    wf = wf_path.read_text(encoding="utf-8")
    step = wf.split("- name: Render agent.env", 1)[1].split("- name:", 1)[0]
    env_block, run_block = step.split("run: |", 1)
    given = set(re.findall(r"^\s+([A-Z_]+): \$\{\{ (?:vars|secrets)\.", env_block, re.M))
    written = set(re.findall(r"[A-Z_]+", re.search(r"for v in (.*?); do", run_block, re.S).group(1)))
    for var in ("DISCORD_BOT_TOKEN", "LIST_REVIEW_CHANNEL_ID", "DISCORD_ALLOWED_USERS"):
        assert var in given and var in written
    if "sync-public" in wf:
        sync = wf.split("sync-public:", 1)[1]
        canaries = set(re.search(r"CANARY_VARS: (.*)", sync).group(1).split())
        split_vars = set(re.search(r"CANARY_SPLIT_VARS: (.*)", sync).group(1).split())
        assert {"DISCORD_BOT_TOKEN", "LIST_REVIEW_CHANNEL_ID", "DISCORD_ALLOWED_USERS"} <= canaries
        assert "DISCORD_ALLOWED_USERS" in split_vars


# --- Task 5: Sonarr ListReviewManager ---

import logging
import threading
from datetime import datetime, timedelta, timezone

from sonarr.config import SonarrInstance
from sonarr.sonarr import SonarrError

ALLOWED_USER = 111111111111111111
OTHER_USER = 999999999999999999
T0 = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


def _series(sid, tvdb, title="Example Show", year=2026, added=None, tags=(), **kw):
    s = {
        "id": sid,
        "tvdbId": tvdb,
        "title": title,
        "year": year,
        "titleSlug": f"{title.lower().replace(' ', '-')}-{year}",
        "added": (added or T0 + timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
        "network": "HBO",
        "runtime": 55,
        "overview": "A great show.",
        "tags": list(tags),
        "images": [{"coverType": "poster", "remoteUrl": "https://img.example/show.jpg"}],
    }
    s.update(kw)
    return s


class FakeSonarrListClient:
    def __init__(self, series=(), lists=(), queue=(), delete_err=None, excl_err=None, queue_rm_err=None):
        self._series = list(series)
        self._lists = list(lists)
        self._queue = list(queue)
        self.delete_err = delete_err
        self.excl_err = excl_err
        self.queue_rm_err = queue_rm_err
        self.calls = []
        self.delete_hook = None
        self.monitor_err = None
        self.search_err = None

    def library(self):
        return list(self._series)

    def import_lists(self):
        return list(self._lists)

    def queue(self):
        return list(self._queue)

    def remove_queue_item(self, qid, **kw):
        self.calls.append(("remove_queue_item", qid, kw))
        if self.queue_rm_err is not None:
            raise self.queue_rm_err

    def delete_series(self, series_id, *, delete_files, add_exclusion):
        self.calls.append(("delete_series", series_id, delete_files, add_exclusion))
        if self.delete_hook:
            self.delete_hook()
        if self.delete_err is not None:
            raise self.delete_err

    def monitor_series(self, item_id):
        self.calls.append(("monitor_series", item_id))
        if self.monitor_err is not None:
            raise self.monitor_err

    def search_series(self, item_id):
        self.calls.append(("search_series", item_id))
        if self.search_err is not None:
            raise self.search_err

    def add_import_list_exclusion(self, tvdb_id, title):
        self.calls.append(("add_import_list_exclusion", tvdb_id, title))
        if self.excl_err is not None:
            raise self.excl_err
        return {"id": 99}


class FakeChat:
    def __init__(self, post_ok=True):
        self.post_ok = post_ok
        self.posted = []
        self.messages = {}

    def post(self, pid, embed, controls):
        if not self.post_ok:
            return None
        msg_id = str(2000 + len(self.posted) + 1)
        self.posted.append((pid, msg_id, embed, controls))
        self.messages[msg_id] = (embed, controls)
        return msg_id

    def edit(self, pid, message_id, embed, controls):
        assert message_id in self.messages
        self.messages[message_id] = (embed, controls)
        return True


def _make_cfg(tmp_path, *, dry_run=False, allowed=frozenset({ALLOWED_USER}), instances=None):
    insts = instances or [
        SonarrInstance(name="Sonarr", slug="sonarr", url="http://sonarr:8989", api_key="k1", public_url="https://sonarr.example")
    ]
    return Config(
        instances=insts,
        state_path=str(tmp_path / "state.json"),
        dry_run=dry_run,
        discord_bot_token="tok",
        list_review_channel_id=12345,
        discord_allowed_users=allowed,
    )


def test_first_run_baselines_without_posting(tmp_path):
    from sonarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    mgr = ListReviewManager(cfg, chat=chat, clock=lambda: T0.timestamp())
    client = FakeSonarrListClient(
        series=[_series(1, 100, added=T0 - timedelta(days=2), tags=[5])],
        lists=[{"id": 1, "name": "Trakt Shows", "enableAutomaticAdd": True, "tags": [5]}],
    )
    assert mgr.check_instance(cfg.instances[0], client, T0) == 0
    assert chat.posted == []


def test_matches_enabled_auto_add_import_list_tags_and_deduplicates(tmp_path):
    from sonarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    mgr = ListReviewManager(cfg, chat=chat, clock=lambda: T0.timestamp())
    client = FakeSonarrListClient(
        lists=[
            {"id": 1, "name": "Trakt Trending", "enableAutomaticAdd": True, "tags": [5, 6]},
            {"id": 2, "name": "Trakt Anticipated", "enableAutomaticAdd": True, "tags": [6]},
            {"id": 3, "name": "Disabled List", "enableAutomaticAdd": False, "tags": [9]},
            {"id": 4, "name": "Explicitly Off", "enabled": False, "enableAutomaticAdd": True, "tags": [10]},
        ]
    )
    mgr.check_instance(cfg.instances[0], client, T0)

    client._series = [
        _series(2, 200, title="Multi Match", added=T0 + timedelta(minutes=5), tags=[5, 6]),
        _series(3, 300, title="Disabled Match", added=T0 + timedelta(minutes=5), tags=[9]),
        _series(4, 400, title="Off Match", added=T0 + timedelta(minutes=5), tags=[10]),
        _series(5, 500, title="Manual Show", added=T0 + timedelta(minutes=5), tags=[]),
    ]
    assert mgr.check_instance(cfg.instances[0], client, T0 + timedelta(minutes=10)) == 1
    assert len(chat.posted) == 1
    _, _, embed, controls = chat.posted[0]
    assert embed["title"] == "Added by list: Multi Match (2026)"
    assert embed["url"] == "https://sonarr.example/series/multi-match-2026"
    assert any(f["name"] == "Import list" and f["value"] == "Trakt Anticipated, Trakt Trending" for f in embed["fields"])
    assert any(f["name"] == "Network" and f["value"] == "HBO" for f in embed["fields"])
    assert controls == [("add", "Add", "success"), ("remove", "Remove", "danger")]


def test_untagged_enabled_import_list_logs_warning_once_per_instance(tmp_path, caplog):
    from sonarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    mgr = ListReviewManager(cfg, chat=FakeChat(), clock=lambda: T0.timestamp())
    client = FakeSonarrListClient(
        lists=[{"id": 1, "name": "Untagged Trakt", "enableAutomaticAdd": True, "tags": []}]
    )
    with caplog.at_level(logging.WARNING):
        mgr.check_instance(cfg.instances[0], client, T0)
        mgr.check_instance(cfg.instances[0], client, T0 + timedelta(minutes=10))
    warnings = [r.message for r in caplog.records if "Untagged Trakt" in r.message]
    assert len(warnings) == 1


def test_multi_instance_anime_tag_and_target_client(tmp_path):
    from sonarr.list_review import ListReviewManager

    insts = [
        SonarrInstance(name="Sonarr", slug="sonarr", url="http://sonarr:8989", api_key="k1"),
        SonarrInstance(name="Anime", slug="anime", url="http://anime:8990", api_key="k2", public_url="https://anime.example", announce_tag="Anime"),
    ]
    cfg = _make_cfg(tmp_path, instances=insts)
    chat = FakeChat()
    created_for = []
    client_anime = FakeSonarrListClient(
        lists=[{"id": 3, "name": "AniList", "enableAutomaticAdd": True, "tags": [11]}],
    )

    def factory(url, key):
        created_for.append((url, key))
        return client_anime

    mgr = ListReviewManager(cfg, chat=chat, client_factory=factory, clock=lambda: T0.timestamp())
    mgr.check_instance(insts[1], client_anime, T0)
    client_anime._series.append(_series(77, 7777, title="Frieren", added=T0 + timedelta(minutes=5), tags=[11]))
    mgr.check_instance(insts[1], client_anime, T0 + timedelta(minutes=10))

    pid, _, embed, _ = chat.posted[0]
    assert embed["author"]["name"] == "Sonarr · Added by import list"
    assert embed["title"] == "Added by list: Frieren (2026) [Anime]"
    assert embed["url"] == "https://anime.example/series/frieren-2026"
    ans = mgr.click("remove", pid, ALLOWED_USER, "Bill")
    assert "Removed Frieren (2026)" in ans
    assert created_for == [("http://anime:8990", "k2")]
    assert ("delete_series", 77, True, True) in client_anime.calls


def test_bulk_safety_cap_alerts_once_without_flooding(tmp_path):
    from sonarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    alerts = []
    mgr = ListReviewManager(cfg, chat=chat, report=alerts.append, clock=lambda: T0.timestamp())
    client = FakeSonarrListClient(lists=[{"id": 1, "name": "Huge", "enableAutomaticAdd": True, "tags": [1]}])
    mgr.check_instance(cfg.instances[0], client, T0)

    client._series = [_series(i, 1000 + i, title=f"Show {i}", added=T0 + timedelta(minutes=5), tags=[1]) for i in range(1, 17)]
    assert mgr.check_instance(cfg.instances[0], client, T0 + timedelta(minutes=10)) == 0
    assert chat.posted == []
    assert len(alerts) == 1 and "16" in alerts[0].title
    assert mgr.check_instance(cfg.instances[0], client, T0 + timedelta(minutes=20)) == 0
    assert len(alerts) == 1


def test_delivery_retry_alert_and_recovery(tmp_path):
    from sonarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat(post_ok=False)
    alerts = []
    mgr = ListReviewManager(cfg, chat=chat, report=alerts.append, clock=lambda: T0.timestamp())
    client = FakeSonarrListClient(lists=[{"id": 1, "name": "Trakt", "enableAutomaticAdd": True, "tags": [1]}])
    mgr.check_instance(cfg.instances[0], client, T0)
    client._series = [_series(2, 200, title="Retry Show", added=T0 + timedelta(minutes=5), tags=[1])]
    mgr.check_instance(cfg.instances[0], client, T0 + timedelta(minutes=10))
    assert alerts == []
    mgr.deliver()
    assert alerts == []
    mgr.deliver()
    assert len(alerts) == 1 and alerts[0].level == "error"
    chat.post_ok = True
    assert mgr.deliver() == 1
    assert len(alerts) == 2 and alerts[1].level == "ok"


def test_add_button_monitors_searches_and_clears_buttons(tmp_path):
    from sonarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    mgr = ListReviewManager(cfg, chat=chat, client_factory=lambda u, k: client, clock=lambda: T0.timestamp())
    client = FakeSonarrListClient(lists=[{"id": 1, "name": "Trakt", "enableAutomaticAdd": True, "tags": [1]}])
    mgr.check_instance(cfg.instances[0], client, T0)
    client._series = [_series(2, 200, title="Keep Show", added=T0 + timedelta(minutes=5), tags=[1])]
    mgr.check_instance(cfg.instances[0], client, T0 + timedelta(minutes=10))

    pid, msg_id, _, _ = chat.posted[0]
    assert "Added Keep Show (2026)" in mgr.click("add", pid, ALLOWED_USER, "Bill")
    embed, controls = chat.messages[msg_id]
    assert embed["color"] == 0x2ECC71
    assert controls == []
    assert mgr.click("add", pid, ALLOWED_USER, "Bill").startswith("Already done:")
    assert client.calls == [("monitor_series", 2), ("search_series", 2)]


def _pending_card(tmp_path, client, **cfg_kw):
    from sonarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path, **cfg_kw)
    chat = FakeChat()
    mgr = ListReviewManager(cfg, chat=chat, client_factory=lambda u, k: client, clock=lambda: T0.timestamp())
    mgr.check_instance(cfg.instances[0], client, T0)
    client._series = [_series(2, 200, title="Pick Me", added=T0 + timedelta(minutes=5), tags=[1])]
    mgr.check_instance(cfg.instances[0], client, T0 + timedelta(minutes=10))
    pid, msg_id, _, _ = chat.posted[0]
    return mgr, chat, pid, msg_id


def test_monitor_and_search_requests():
    client = Sonarr("http://sonarr:8989", "key")
    client.session.request = MagicMock(return_value=MagicMock(status_code=200, content=b""))
    client.monitor_series(12)
    client.search_series(12)
    base = "http://sonarr:8989/api/v3"
    assert [(c.args, c.kwargs.get("json")) for c in client.session.request.call_args_list] == [
        (("GET", f"{base}/series/12"), None),
        (("POST", f"{base}/seasonpass"),
         {"series": [{"id": 12, "monitored": True}], "monitoringOptions": {"monitor": "all"}}),
        (("POST", f"{base}/command"), {"name": "SeriesSearch", "seriesId": 12}),
    ]
    with pytest.raises(ValueError):
        client.monitor_series(0)
    with pytest.raises(ValueError):
        client.search_series(0)


@pytest.mark.parametrize("step", ["monitor_err", "search_err"])
def test_add_keeps_card_pending_on_error_then_retries(tmp_path, step):
    client = FakeSonarrListClient(lists=[{"id": 1, "name": "Trakt", "enableAutomaticAdd": True, "tags": [1]}])
    mgr, chat, pid, msg_id = _pending_card(tmp_path, client)
    setattr(client, step, SonarrError("POST /x -> 500: boom"))
    assert "try again" in mgr.click("add", pid, ALLOWED_USER, "Bill").lower()
    assert len(chat.messages[msg_id][1]) == 2
    setattr(client, step, None)
    assert "Added Pick Me (2026)" in mgr.click("add", pid, ALLOWED_USER, "Bill")
    assert chat.messages[msg_id][1] == []


def test_add_says_so_when_item_is_gone_and_never_searches(tmp_path):
    client = FakeSonarrListClient(lists=[{"id": 1, "name": "Trakt", "enableAutomaticAdd": True, "tags": [1]}])
    mgr, chat, pid, msg_id = _pending_card(tmp_path, client)
    client.monitor_err = SonarrError("GET /series/2 -> 404: NotFound")
    assert "no longer in Sonarr" in mgr.click("add", pid, ALLOWED_USER, "Bill")
    assert client.calls == [("monitor_series", 2)]
    assert len(chat.messages[msg_id][1]) == 2


def test_add_under_dry_run_changes_nothing(tmp_path):
    client = FakeSonarrListClient(lists=[{"id": 1, "name": "Trakt", "enableAutomaticAdd": True, "tags": [1]}])
    mgr, chat, pid, msg_id = _pending_card(tmp_path, client, dry_run=True)
    assert "[dry run]" in mgr.click("add", pid, ALLOWED_USER, "Bill")
    assert client.calls == []
    assert len(chat.messages[msg_id][1]) == 2


def test_remove_button_cancels_queue_deletes_series_with_exclusion(tmp_path):
    from sonarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    client = FakeSonarrListClient(
        lists=[{"id": 1, "name": "Trakt", "enableAutomaticAdd": True, "tags": [1]}],
        queue=[{"id": 5, "seriesId": 2}, {"id": 6, "seriesId": 99}],
        queue_rm_err=SonarrError("DELETE /queue/5 -> 404: Not Found"),
    )
    mgr = ListReviewManager(cfg, chat=chat, client_factory=lambda u, k: client, clock=lambda: T0.timestamp())
    mgr.check_instance(cfg.instances[0], client, T0)
    client._series = [_series(2, 200, title="Drop Show", added=T0 + timedelta(minutes=5), tags=[1])]
    mgr.check_instance(cfg.instances[0], client, T0 + timedelta(minutes=10))

    pid, msg_id, _, _ = chat.posted[0]
    ans = mgr.click("remove", pid, ALLOWED_USER, "Bill")
    assert "Removed Drop Show (2026)" in ans
    assert ("remove_queue_item", 5, {"remove_from_client": True, "blocklist": False, "skip_redownload": True}) in client.calls
    assert all(c[1] != 6 for c in client.calls if c[0] == "remove_queue_item")
    assert ("delete_series", 2, True, True) in client.calls
    embed, controls = chat.messages[msg_id]
    assert embed["color"] == 0xE74C3C
    assert controls == []


def test_remove_falls_back_to_exclusion_on_404_and_ignores_400_duplicate(tmp_path):
    from sonarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    client = FakeSonarrListClient(
        lists=[{"id": 1, "name": "Trakt", "enableAutomaticAdd": True, "tags": [1]}],
        delete_err=SonarrError("DELETE /series/2 -> 404: Not Found"),
        excl_err=SonarrError("POST /importlistexclusion -> 400: Already excluded"),
    )
    mgr = ListReviewManager(cfg, chat=chat, client_factory=lambda u, k: client, clock=lambda: T0.timestamp())
    mgr.check_instance(cfg.instances[0], client, T0)
    client._series = [_series(2, 79168, title="Friends", added=T0 + timedelta(minutes=5), tags=[1])]
    mgr.check_instance(cfg.instances[0], client, T0 + timedelta(minutes=10))

    pid, msg_id, _, _ = chat.posted[0]
    assert "Removed Friends (2026)" in mgr.click("remove", pid, ALLOWED_USER, "Bill")
    assert ("add_import_list_exclusion", 79168, "Friends") in client.calls
    assert chat.messages[msg_id][1] == []


def test_remove_transient_error_and_dry_run(tmp_path):
    from sonarr.list_review import ListReviewManager

    cfg_dry = _make_cfg(tmp_path, dry_run=True)
    chat = FakeChat()
    client = FakeSonarrListClient(
        lists=[{"id": 1, "name": "Trakt", "enableAutomaticAdd": True, "tags": [1]}],
        delete_err=SonarrError("DELETE /series/2 -> 500: boom"),
    )
    mgr_dry = ListReviewManager(cfg_dry, chat=chat, client_factory=lambda u, k: client, clock=lambda: T0.timestamp())
    mgr_dry.check_instance(cfg_dry.instances[0], client, T0)
    client._series = [_series(2, 200, title="Flaky Show", added=T0 + timedelta(minutes=5), tags=[1])]
    mgr_dry.check_instance(cfg_dry.instances[0], client, T0 + timedelta(minutes=10))
    pid, msg_id, _, _ = chat.posted[0]
    assert "[dry run]" in mgr_dry.click("remove", pid, ALLOWED_USER, "Bill")
    assert client.calls == []

    cfg_live = _make_cfg(tmp_path, dry_run=False)
    mgr_live = ListReviewManager(cfg_live, chat=chat, client_factory=lambda u, k: client, clock=lambda: T0.timestamp())
    assert "try again" in mgr_live.click("remove", pid, ALLOWED_USER, "Bill").lower()
    assert len(chat.messages[msg_id][1]) == 2


def test_authorization_and_in_flight_double_click_guard(tmp_path):
    from sonarr.list_review import ListReviewManager

    mgr_empty = ListReviewManager(_make_cfg(tmp_path, allowed=frozenset()), chat=FakeChat(), clock=lambda: T0.timestamp())
    assert "No users are authorized" in mgr_empty.click("add", "abcdef", ALLOWED_USER, "Bill")

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    entered, release = threading.Event(), threading.Event()
    client = FakeSonarrListClient(lists=[{"id": 1, "name": "Trakt", "enableAutomaticAdd": True, "tags": [1]}])

    def hook():
        entered.set()
        release.wait(timeout=5)

    client.delete_hook = hook
    mgr = ListReviewManager(cfg, chat=chat, client_factory=lambda u, k: client, clock=lambda: T0.timestamp())
    assert "DISCORD_ALLOWED_USERS" in mgr.click("add", "abcdef", OTHER_USER, "Stranger")
    mgr.check_instance(cfg.instances[0], client, T0)
    client._series = [_series(2, 200, title="Race Show", added=T0 + timedelta(minutes=5), tags=[1])]
    mgr.check_instance(cfg.instances[0], client, T0 + timedelta(minutes=10))

    pid = chat.posted[0][0]
    out = []
    t = threading.Thread(target=lambda: out.append(mgr.click("remove", pid, ALLOWED_USER, "Bill")))
    t.start()
    assert entered.wait(timeout=5)
    assert "Already processing" in mgr.click("remove", pid, ALLOWED_USER, "Bill")
    release.set()
    t.join(timeout=5)
    assert "Removed Race Show (2026)" in out[0]
    assert sum(1 for c in client.calls if c[0] == "delete_series") == 1


def test_card_title_says_added_by_list():
    from sonarr.list_review import render_embed

    assert render_embed({"title": "Dune", "year": 2026})["title"] == "Added by list: Dune (2026)"
    long = render_embed({"title": "x" * 300, "year": 2026})["title"]
    assert long.startswith("Added by list: x") and len(long) == 256


def test_embed_sanitizes_urls_and_truncates_overview():
    from sonarr.list_review import render_embed

    embed = render_embed({
        "instance": "sonarr",
        "instance_name": "Sonarr",
        "announce_tag": "",
        "title": "Long Show",
        "year": 2026,
        "slug": "long-show-2026",
        "public_url": "ftp://bad",
        "poster": "/MediaCover/1/poster.jpg",
        "network": "",
        "runtime": 0,
        "overview": "y" * 500,
        "lists": ["Trakt"],
        "status": "pending",
        "by": "",
    })
    assert "url" not in embed
    assert "thumbnail" not in embed
    ov = next(f["value"] for f in embed["fields"] if f["name"] == "Overview")
    assert len(ov) <= 300 and ov.endswith("…")


def test_state_survives_restart_and_prunes_after_14_days(tmp_path):
    from sonarr.list_review import KEEP_POSTS, ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    now = [T0.timestamp()]
    mgr = ListReviewManager(cfg, chat=chat, clock=lambda: now[0])
    client = FakeSonarrListClient(lists=[{"id": 1, "name": "Trakt", "enableAutomaticAdd": True, "tags": [1]}])
    mgr.check_instance(cfg.instances[0], client, T0)
    client._series = [_series(2, 200, title="Persist Show", added=T0 + timedelta(minutes=5), tags=[1])]
    mgr.check_instance(cfg.instances[0], client, T0 + timedelta(minutes=10))
    pid = chat.posted[0][0]

    mgr2 = ListReviewManager(cfg, chat=chat, client_factory=lambda u, k: client, clock=lambda: now[0])
    assert "Added Persist Show (2026)" in mgr2.click("add", pid, ALLOWED_USER, "Bill")
    now[0] = T0.timestamp() + KEEP_POSTS + 10
    mgr2.check_instance(cfg.instances[0], client, T0 + timedelta(seconds=KEEP_POSTS + 10))
    assert "too old" in mgr2.click("add", pid, ALLOWED_USER, "Bill").lower()


# --- Task 6: Sonarr Release Bot adapter and __main__ wiring ---

import sys
from types import SimpleNamespace


def test_parse_custom_id_matches_only_sonarr_list_prefix():
    from sonarr.list_bot import parse_custom_id

    assert parse_custom_id("sonarr_list:add:a1b2c3") == ("add", "a1b2c3")
    assert parse_custom_id("sonarr_list:remove:00ff99") == ("remove", "00ff99")
    for other in (
        "rss:keep:a1b2c3",
        "radarr_list:remove:a1b2c3",
        "nzb:discard:a1b2c3",
        "sonarr_list:other:a1b2c3",
        "sonarr_list:add:short",
        "",
    ):
        assert parse_custom_id(other) is None


def test_handle_interaction_ignores_other_prefixes_and_routes_matching_clicks():
    from sonarr.list_bot import handle_component_interaction

    calls = []

    class FakeMgr:
        def click(self, action, pid, uid, name):
            calls.append((action, pid, uid, name))
            return "Kept Show (2026) in Sonarr."

    class FakeResponse:
        def __init__(self):
            self.deferred = []

        async def defer(self, *, ephemeral, thinking):
            self.deferred.append((ephemeral, thinking))

    class FakeFollowup:
        def __init__(self):
            self.sent = []

        async def send(self, content, *, ephemeral):
            self.sent.append((content, ephemeral))

    def make_interaction(custom_id):
        return SimpleNamespace(
            data={"custom_id": custom_id},
            user=SimpleNamespace(id=ALLOWED_USER, display_name="Bill"),
            response=FakeResponse(),
            followup=FakeFollowup(),
        )

    def _run_coro(coro):
        try:
            coro.send(None)
        except StopIteration as stop:
            return stop.value
        raise AssertionError("Coroutine yielded unexpectedly")

    async def _run_sync(fn, *args):
        return fn(*args)

    other = make_interaction("radarr_list:remove:a1b2c3")
    _run_coro(handle_component_interaction(other, FakeMgr(), run_sync=_run_sync))
    assert other.response.deferred == []
    assert other.followup.sent == []
    assert calls == []

    mine = make_interaction("sonarr_list:add:a1b2c3")
    _run_coro(handle_component_interaction(mine, FakeMgr(), run_sync=_run_sync))
    assert mine.response.deferred == [(True, True)]
    assert mine.followup.sent == [("Kept Show (2026) in Sonarr.", True)]
    assert calls == [("add", "a1b2c3", ALLOWED_USER, "Bill")]


def test_run_cycle_invokes_list_review_and_catches_errors(tmp_path):
    from sonarr.__main__ import run_cycle
    from sonarr.list_review import ListReviewManager
    from sonarr.notify import Notifier
    from sonarr.state import State

    cfg = _make_cfg(tmp_path, dry_run=False)
    state = State(cfg.state_path)
    chat = FakeChat()
    mgr = ListReviewManager(cfg, chat=chat, clock=lambda: T0.timestamp())

    class CycleClient(FakeSonarrListClient):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.fail_library = False

        def status(self):
            return {"version": "4.0"}

        def health(self):
            return []

        def library(self):
            if self.fail_library:
                raise SonarrError("GET /series -> 503: down")
            return super().library()

    client = CycleClient(lists=[{"id": 1, "name": "Trakt", "enableAutomaticAdd": True, "tags": [1]}])
    notifier = Notifier([], 12, state, dry_run=True)
    run_cycle(cfg, client, state, notifier, instance=cfg.instances[0], list_review=mgr)

    now_added = datetime.now(timezone.utc) + timedelta(seconds=1)
    client._series = [_series(10, 1010, title="New Tagged Show", added=now_added, tags=[1])]
    run_cycle(cfg, client, state, notifier, instance=cfg.instances[0], list_review=mgr)
    assert [embed["title"] for _, _, embed, _ in chat.posted] == ["Added by list: New Tagged Show (2026)"]

    client.fail_library = True
    findings = run_cycle(cfg, client, state, notifier, instance=cfg.instances[0], list_review=mgr)
    assert any(f.key == "check:list review" for f in findings)


def test_main_once_does_not_start_list_review_bot_and_never_logs_token(tmp_path, monkeypatch, caplog):
    from sonarr import __main__ as main_mod
    from sonarr import list_bot

    started = []
    monkeypatch.setattr(list_bot, "start_bot_thread", lambda *a, **kw: started.append(a))

    class StubSonarr:
        def __init__(self, url, api_key):
            pass

        def status(self):
            return {"version": "4.0"}

        def health(self):
            return []

        def queue(self):
            return []

        def import_lists(self):
            return []

        def library(self):
            return []

    secret_token = "SUPER_SECRET_SONARR_BOT_TOKEN_123456"
    monkeypatch.setenv("SONARR_URL", "http://sonarr:8989")
    monkeypatch.setenv("SONARR_API_KEY", "api-key-123")
    monkeypatch.delenv("SONARR_INSTANCES", raising=False)
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setenv("HEALTH_DIR", str(tmp_path / "health"))
    monkeypatch.setenv("DISCORD_BOT_TOKEN", secret_token)
    monkeypatch.setenv("LIST_REVIEW_CHANNEL_ID", "987654321098765432")
    monkeypatch.setenv("DISCORD_ALLOWED_USERS", str(ALLOWED_USER))
    monkeypatch.delenv("ANNOUNCE_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("AGENT_BUS_TOKEN", raising=False)
    monkeypatch.setattr(main_mod, "Sonarr", StubSonarr)
    monkeypatch.setattr(sys, "argv", ["sonarr", "--once"])

    with caplog.at_level(logging.INFO):
        main_mod.main()

    assert started == []
    assert secret_token not in caplog.text
    assert "list_review=False" in caplog.text


# --- Final review fixes ---

def test_sonarr_disabled_enable_key_list_is_ignored(tmp_path):
    from sonarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    chat = FakeChat()
    mgr = ListReviewManager(cfg, chat=chat, clock=lambda: T0.timestamp())
    client = FakeSonarrListClient(
        lists=[{"id": 5, "name": "Enable False", "enable": False, "enableAutomaticAdd": True, "tags": [12]}]
    )
    mgr.check_instance(cfg.instances[0], client, T0)
    client._series = [_series(12, 1212, title="Should Ignore", added=T0 + timedelta(minutes=5), tags=[12])]
    assert mgr.check_instance(cfg.instances[0], client, T0 + timedelta(minutes=10)) == 0
    assert chat.posted == []


def test_concurrent_deliver_does_not_post_duplicate_cards(tmp_path):
    from sonarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    entered, release = threading.Event(), threading.Event()
    posted = []

    class BlockingChat:
        def post(self, pid, embed, controls):
            posted.append(pid)
            entered.set()
            release.wait(timeout=5)
            return "9001"

        def edit(self, pid, msg_id, embed, controls):
            return True

    mgr = ListReviewManager(cfg, chat=None, clock=lambda: T0.timestamp())
    client = FakeSonarrListClient(lists=[{"id": 1, "name": "Trakt", "enableAutomaticAdd": True, "tags": [1]}])
    mgr.check_instance(cfg.instances[0], client, T0)
    client._series = [_series(2, 200, title="Once Only", added=T0 + timedelta(minutes=5), tags=[1])]
    mgr.check_instance(cfg.instances[0], client, T0 + timedelta(minutes=10))

    mgr.set_chat(BlockingChat())
    t1 = threading.Thread(target=mgr.deliver)
    t2 = threading.Thread(target=mgr.deliver)
    t1.start()
    assert entered.wait(timeout=5)
    t2.start()
    release.set()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert len(posted) == 1


def test_deliver_alerts_after_three_cycles_when_chat_is_none(tmp_path):
    from sonarr.list_review import ListReviewManager

    cfg = _make_cfg(tmp_path)
    alerts = []
    mgr = ListReviewManager(cfg, chat=None, report=alerts.append, clock=lambda: T0.timestamp())
    client = FakeSonarrListClient(lists=[{"id": 1, "name": "Trakt", "enableAutomaticAdd": True, "tags": [1]}])
    mgr.check_instance(cfg.instances[0], client, T0)
    client._series = [_series(2, 200, title="No Bot", added=T0 + timedelta(minutes=5), tags=[1])]
    mgr.check_instance(cfg.instances[0], client, T0 + timedelta(minutes=10))  # 1
    mgr.deliver()  # 2
    assert alerts == []
    mgr.deliver()  # 3
    assert len(alerts) == 1 and alerts[0].level == "error"


def test_bot_runner_retries_transient_errors_and_alerts_on_login_failure():
    from sonarr.list_bot import run_bot_with_backoff

    class FakeLoginFailure(Exception):
        pass

    attempts = []
    sleeps = []
    login_errors = []

    def start_once():
        attempts.append(1)
        if len(attempts) < 3:
            raise OSError("temporary DNS failure")
        raise FakeLoginFailure("bad token")

    run_bot_with_backoff(
        start_once,
        is_login_failure=lambda exc: isinstance(exc, FakeLoginFailure),
        on_login_failure=lambda exc: login_errors.append(exc),
        sleep=sleeps.append,
    )
    assert len(attempts) == 3
    assert sleeps == [5, 10]
    assert len(login_errors) == 1
