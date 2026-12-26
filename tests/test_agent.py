import json
import copy
from datetime import datetime, timedelta, timezone

import pytest

from sonarr.config import Config, SonarrInstance, parse_instances, slugify
from sonarr.escalate import _build_tools, _redact, escalate, run_agent
from sonarr.importlists import BACKDATED_EXPIRY, check_import_lists, parse_dt
from sonarr.queue import check_queue
from sonarr.sonarr import field_value
from sonarr.state import State

NOW = datetime(2026, 10, 23, 12, 0, tzinfo=timezone.utc)


class FakeSonarr:
    def __init__(self, queue=(), lists=(), candidates=None, renew_ok=True, test_ok=True):
        self._queue = list(queue)
        self._lists = {l["id"]: l for l in lists}
        self._candidates = candidates or {}
        self.renew_ok = renew_ok
        self.test_ok = test_ok
        self.calls = []
        self.grabbed = {}  # download id -> its grab records
        self.rechecked = []  # files re-evaluated against a named title
        self.recheck = {"rejections": []}

    def queue(self):
        return self._queue

    def grabs(self, dl_id):
        return self.grabbed.get(dl_id, [])

    def recheck_import(self, file):
        self.rechecked.append(file)
        if isinstance(self.recheck, Exception):
            raise self.recheck
        return copy.deepcopy(self.recheck)

    def import_lists(self):
        return list(self._lists.values())

    def import_list(self, list_id):
        return self._lists[list_id]

    def manual_import_candidates(self, dl_id):
        return self._candidates.get(dl_id, [])

    def test_import_list(self, resource):
        return (self.test_ok, [] if self.test_ok else ["401 Unauthorized"])

    def update_import_list(self, resource, force=True):
        self.calls.append(("update_import_list", field_value(resource, "expires"), force))
        self._lists[resource["id"]] = copy.deepcopy(resource)

    def command(self, name, **body):
        self.calls.append(("command", name, body))
        if name == "ImportListSync" and self.renew_ok:
            lst = self._lists[body["definitionId"]]
            for f in lst["fields"]:
                if f["name"] == "expires":
                    f["value"] = (NOW + timedelta(days=1)).isoformat().replace("+00:00", "Z")
            self.test_ok = True
        return {"id": 1}

    def wait_command(self, cid, timeout=180):
        return {"status": "completed"}

    def remove_queue_item(self, qid, **kw):
        self.calls.append(("remove", qid, kw))

    def manual_import(self, files, import_mode="auto"):
        self.calls.append(("manual_import", files))
        return {"id": 2}


def cfg(tmp_path, **kw):
    c = Config(sonarr_url="http://sonarr:8989", sonarr_api_key="k", state_path=str(tmp_path / "s.json"), dry_run=False)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def trakt_list(expires, access="at", refresh="rt"):
    return {
        "id": 3, "name": "Trakt Watchlist", "implementation": "TraktUserImport",
        "fields": [
            {"name": "accessToken", "value": access},
            {"name": "refreshToken", "value": refresh},
            {"name": "expires", "value": expires},
        ],
    }


def q(id_, dl, **kw):
    rec = {"id": id_, "downloadId": dl, "title": f"Show {dl}", "status": "downloading",
           "trackedDownloadState": "downloading", "sizeleft": 1000, "seriesId": 1}
    rec.update(kw)
    return rec


# --- import lists ---

def test_parse_dt_handles_dotnet_precision():
    assert parse_dt("2026-10-23T12:00:00.1234567Z") == datetime(2026, 10, 23, 12, 0, 0, 123456, tzinfo=timezone.utc)
    assert parse_dt(None) is None


def test_expired_trakt_token_is_backdated_and_resynced(tmp_path):
    s = FakeSonarr(lists=[trakt_list("2026-10-01T00:00:00Z")])
    c = cfg(tmp_path)
    [f] = check_import_lists(s, State(c.state_path), c, [], NOW)
    assert f.resolved and "Renewed" in f.summary
    assert ("update_import_list", BACKDATED_EXPIRY, True) in s.calls
    assert ("command", "ImportListSync", {"definitionId": 3}) in s.calls


def test_flagged_list_with_valid_expiry_but_failing_test_is_renewed(tmp_path):
    s = FakeSonarr(lists=[trakt_list("2027-01-01T00:00:00Z")], test_ok=False)
    c = cfg(tmp_path)
    health = [{"source": "ImportListStatusCheck", "type": "warning", "message": "Lists unavailable due to failures: Trakt Watchlist"}]
    [f] = check_import_lists(s, State(c.state_path), c, health, NOW)
    assert f.resolved


def test_flagged_list_that_passes_test_is_left_alone(tmp_path):
    s = FakeSonarr(lists=[trakt_list("2027-01-01T00:00:00Z")], test_ok=True)
    c = cfg(tmp_path)
    health = [{"source": "ImportListStatusCheck", "type": "warning", "message": "All import lists are unavailable"}]
    assert check_import_lists(s, State(c.state_path), c, health, NOW) == []
    assert s.calls == []


def test_dead_refresh_token_asks_for_reauth_and_backs_off(tmp_path):
    s = FakeSonarr(lists=[trakt_list("2026-10-01T00:00:00Z")], renew_ok=False)
    c = cfg(tmp_path)
    st = State(c.state_path)
    [f] = check_import_lists(s, st, c, [], NOW)
    assert not f.resolved and "Authenticate with Trakt" in f.summary
    s.calls.clear()
    [f2] = check_import_lists(s, st, c, [], NOW + timedelta(hours=1))
    assert "already tried" in f2.summary and s.calls == []


def test_dry_run_makes_no_changes(tmp_path):
    s = FakeSonarr(lists=[trakt_list("2026-10-01T00:00:00Z")], queue=[q(1, "a", trackedDownloadState="failedPending")])
    c = cfg(tmp_path, dry_run=True, failed_pending_minutes=0)
    st = State(c.state_path)
    fs = check_import_lists(s, st, c, [], NOW) + check_queue(s, st, c, [], NOW)
    assert all(f.summary.startswith("[dry run]") for f in fs) and len(fs) == 2
    assert s.calls == []


# --- queue ---

def test_stalled_download_blocklisted_after_threshold(tmp_path):
    c = cfg(tmp_path, stall_minutes=60)
    st = State(c.state_path)
    s = FakeSonarr(queue=[q(1, "a")])
    assert check_queue(s, st, c, [], NOW) == []
    assert check_queue(s, st, c, [], NOW + timedelta(minutes=30)) == []
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert f.resolved
    assert s.calls == [("remove", 1, {"remove_from_client": True, "blocklist": True, "skip_redownload": False})]


def test_progress_resets_stall_timer(tmp_path):
    c = cfg(tmp_path, stall_minutes=60)
    st = State(c.state_path)
    check_queue(FakeSonarr(queue=[q(1, "a", sizeleft=1000)]), st, c, [], NOW)
    s = FakeSonarr(queue=[q(1, "a", sizeleft=500)])
    assert check_queue(s, st, c, [], NOW + timedelta(minutes=61)) == []


def test_mass_stall_escalates_instead_of_blocklisting(tmp_path):
    c = cfg(tmp_path, stall_minutes=60, mass_stall_threshold=3)
    st = State(c.state_path)
    s = FakeSonarr(queue=[q(i, f"d{i}") for i in range(3)])
    check_queue(s, st, c, [], NOW)
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert f.escalate and f.key == "queue:mass-stall"
    assert s.calls == []


def test_season_pack_records_handled_once(tmp_path):
    c = cfg(tmp_path, failed_pending_minutes=0)
    recs = [q(i, "pack", trackedDownloadState="failedPending") for i in (1, 2, 3)]
    s = FakeSonarr(queue=recs)
    fs = check_queue(s, State(c.state_path), c, [], NOW)
    assert len(fs) == 1 and [x[0] for x in s.calls] == ["remove"]


def test_import_blocked_with_clean_candidates_is_imported(tmp_path):
    c = cfg(tmp_path)
    cand = {"path": "/downloads/tv/x/ep.mkv", "series": {"id": 9, "title": "X"}, "episodes": [{"id": 77}],
            "rejections": [], "quality": {"quality": {"name": "WEBDL-1080p"}}, "languages": [{"id": 1}]}
    sample = {"path": "/downloads/tv/x/sample.mkv", "series": {"id": 9}, "episodes": [{"id": 77}],
              "rejections": [{"reason": "Sample", "type": "permanent"}]}
    s = FakeSonarr(queue=[q(1, "a", status="completed", trackedDownloadState="importBlocked")],
                   candidates={"a": [cand, sample]})
    [f] = check_queue(s, State(c.state_path), c, [], NOW)
    assert f.resolved and "1 rejected" in f.summary
    [(name, files)] = s.calls
    assert name == "manual_import" and files[0]["seriesId"] == 9 and files[0]["episodeIds"] == [77]


def test_import_blocked_not_an_upgrade_is_removed_without_research(tmp_path):
    c = cfg(tmp_path)
    cand = {"path": "/d/ep.mkv", "series": {"id": 9}, "episodes": [{"id": 77}],
            "rejections": [{"reason": "Not an upgrade for existing episode file(s)", "type": "permanent"}]}
    s = FakeSonarr(queue=[q(1, "a", status="completed", trackedDownloadState="importBlocked")], candidates={"a": [cand]})
    [f] = check_queue(s, State(c.state_path), c, [], NOW)
    assert f.resolved
    assert s.calls == [("remove", 1, {"remove_from_client": True, "blocklist": True, "skip_redownload": True})]


def test_import_blocked_unknown_reason_escalates(tmp_path):
    c = cfg(tmp_path)
    cand = {"path": "/d/ep.mkv", "series": {"id": 9}, "episodes": [],
            "rejections": [{"reason": "Unable to identify correct episode(s) using release name", "type": "permanent"}]}
    s = FakeSonarr(queue=[q(1, "a", status="completed", trackedDownloadState="importBlocked")], candidates={"a": [cand]})
    [f] = check_queue(s, State(c.state_path), c, [], NOW)
    assert f.escalate and not f.resolved and s.calls == []


def test_import_blocked_no_files_escalates_as_path_problem(tmp_path):
    c = cfg(tmp_path)
    s = FakeSonarr(queue=[q(1, "a", status="completed", trackedDownloadState="importBlocked")])
    [f] = check_queue(s, State(c.state_path), c, [], NOW)
    assert f.escalate and "remote path mapping" in f.summary


def test_missing_path_removed_from_queue_only_after_grace(tmp_path):
    c = cfg(tmp_path, import_pending_minutes=30)
    st = State(c.state_path)
    msg = [{"title": "x.mkv", "messages": ["Import failed, path does not exist or is not accessible by Sonarr: /data/x"]}]
    s = FakeSonarr(queue=[q(1, "a", status="warning", trackedDownloadState="importPending", statusMessages=msg)])
    assert check_queue(s, st, c, [], NOW) == []
    assert s.calls == []
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=31))
    assert f.resolved and "Sonarr queue" in f.summary
    assert s.calls == [("remove", 1, {"remove_from_client": False, "blocklist": False, "skip_redownload": True})]


def test_missing_path_dry_run_changes_nothing(tmp_path):
    c = cfg(tmp_path, import_pending_minutes=0, dry_run=True)
    msg = [{"title": "", "messages": ["Path does not exist or is not accessible"]}]
    s = FakeSonarr(queue=[q(1, "a", status="completed", trackedDownloadState="importBlocked", statusMessages=msg)])
    [f] = check_queue(s, State(c.state_path), c, [], NOW)
    assert f.summary.startswith("[dry run]") and s.calls == []


def test_no_eligible_files_waits_8_hours_then_removes_and_blocklists(tmp_path):
    c = cfg(tmp_path, no_eligible_files_hours=8)
    st = State(c.state_path)
    msg = [{"title": "Show.S01", "messages": ["No files found are eligible for import in /downloads/tv/Show.S01"]}]
    s = FakeSonarr(queue=[q(10, "pack1", status="completed", trackedDownloadState="importPending", statusMessages=msg)])
    # First detected: starts timer, does nothing yet
    assert check_queue(s, st, c, [], NOW) == []
    assert s.calls == []
    assert "dl:pack1|no_eligible" in st["first_seen"]
    # Just before 8 hours: still waits
    assert check_queue(s, st, c, [], NOW + timedelta(hours=7, minutes=59)) == []
    assert s.calls == []
    # After 8 hours: deletes from client, blocklists, and re-searches
    [f] = check_queue(s, st, c, [], NOW + timedelta(hours=8, minutes=1))
    assert f.resolved and "no files eligible for import" in f.summary
    assert s.calls == [("remove", 10, {"remove_from_client": True, "blocklist": True, "skip_redownload": False})]


def test_no_eligible_files_dry_run_changes_nothing(tmp_path):
    c = cfg(tmp_path, no_eligible_files_hours=8, dry_run=True)
    st = State(c.state_path)
    msg = [{"title": "Show.S01", "messages": ["No files found are eligible for import in /downloads/tv/Show.S01"]}]
    s = FakeSonarr(queue=[q(10, "pack1", status="completed", trackedDownloadState="importPending", statusMessages=msg)])
    assert check_queue(s, st, c, [], NOW) == []
    [f] = check_queue(s, st, c, [], NOW + timedelta(hours=8, minutes=5))
    assert f.summary.startswith("[dry run]") and f.resolved and s.calls == []


def test_no_eligible_files_disabled_when_zero(tmp_path):
    c = cfg(tmp_path, no_eligible_files_hours=0, import_pending_minutes=30)
    st = State(c.state_path)
    msg = [{"title": "Show.S01", "messages": ["No files found are eligible for import in /downloads/tv/Show.S01"]}]
    s = FakeSonarr(queue=[q(10, "pack1", status="completed", trackedDownloadState="importPending", statusMessages=msg)])
    assert check_queue(s, st, c, [], NOW) == []
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=31))
    assert ("command", "RefreshMonitoredDownloads", {}) in s.calls
    assert all(call[0] != "remove" for call in s.calls)


def test_no_eligible_files_timer_resets_when_message_clears(tmp_path):
    c = cfg(tmp_path, no_eligible_files_hours=8)
    st = State(c.state_path)
    msg = [{"title": "Show.S01", "messages": ["No files found are eligible for import in /downloads/tv/Show.S01"]}]
    s_stuck = FakeSonarr(queue=[q(10, "pack1", status="completed", trackedDownloadState="importPending", statusMessages=msg)])
    assert check_queue(s_stuck, st, c, [], NOW) == []
    assert "dl:pack1|no_eligible" in st["first_seen"]
    # Message clears while item is still in queue (e.g. unpacking finished)
    s_ok = FakeSonarr(queue=[q(10, "pack1", status="downloading", trackedDownloadState="downloading")])
    check_queue(s_ok, st, c, [], NOW + timedelta(hours=4))
    assert "dl:pack1|no_eligible" not in st["first_seen"]
    # Re-entering the state starts a fresh 8h timer
    assert check_queue(s_stuck, st, c, [], NOW + timedelta(hours=5)) == []
    assert check_queue(s_stuck, st, c, [], NOW + timedelta(hours=12, minutes=59)) == []
    assert s_stuck.calls == []


def test_no_eligible_files_season_pack_removes_once(tmp_path):
    c = cfg(tmp_path, no_eligible_files_hours=8)
    st = State(c.state_path)
    msg = [{"title": "Pack.S01", "messages": ["No files found are eligible for import in /downloads/tv/Pack.S01"]}]
    pack = [
        q(101, "pack1", status="completed", trackedDownloadState="importPending", statusMessages=msg),
        q(102, "pack1", status="completed", trackedDownloadState="importPending", statusMessages=msg),
        q(103, "pack1", status="completed", trackedDownloadState="importPending", statusMessages=msg),
    ]
    s = FakeSonarr(queue=pack)
    assert check_queue(s, st, c, [], NOW) == []
    [f] = check_queue(s, st, c, [], NOW + timedelta(hours=8, minutes=1))
    assert f.resolved and len(s.calls) == 1 and s.calls[0][1] == 101


def test_tba_title_refreshes_series_then_downloads_and_respects_cooldown(tmp_path):
    c = cfg(tmp_path, tba_refresh_minutes=60, tba_escalate_hours=48)
    st = State(c.state_path)
    msg = [{"title": "Show.S01E05.mkv", "messages": ["Episode has a TBA title and recently aired"]}]
    s = FakeSonarr(queue=[q(11, "tba1", seriesId=42, status="completed", trackedDownloadState="importBlocked", statusMessages=msg)])

    # First detection: refreshes series metadata, then refreshes monitored downloads, sends one info finding
    [f] = check_queue(s, st, c, [], NOW)
    assert f.resolved and not f.escalate and "TBA" in f.summary
    assert s.calls == [
        ("command", "RefreshSeries", {"seriesId": 42}),
        ("command", "RefreshMonitoredDownloads", {}),
    ]

    # Within 60 min cooldown: silent no-op
    s.calls.clear()
    assert check_queue(s, st, c, [], NOW + timedelta(minutes=30)) == []
    assert s.calls == []

    # After 60 min cooldown: refreshes again silently (no Discord spam)
    assert check_queue(s, st, c, [], NOW + timedelta(minutes=61)) == []
    assert s.calls == [
        ("command", "RefreshSeries", {"seriesId": 42}),
        ("command", "RefreshMonitoredDownloads", {}),
    ]

    # Past 48h escalation threshold: refreshes AND escalates
    s.calls.clear()
    [f_esc] = check_queue(s, st, c, [], NOW + timedelta(hours=49))
    assert f_esc.escalate and not f_esc.resolved and "TBA" in f_esc.summary
    assert s.calls == [
        ("command", "RefreshSeries", {"seriesId": 42}),
        ("command", "RefreshMonitoredDownloads", {}),
    ]


def test_tba_title_detected_from_manual_import_rejections(tmp_path):
    c = cfg(tmp_path, tba_refresh_minutes=60)
    st = State(c.state_path)
    cand = {
        "path": "/d/Show.S01E05.mkv",
        "series": {"id": 55, "title": "Show"},
        "episodes": [{"id": 901, "title": "TBA"}],
        "rejections": [{"reason": "Episode has a TBA title", "type": "temporary"}],
    }
    s = FakeSonarr(
        queue=[q(12, "tba2", status="completed", trackedDownloadState="importBlocked", seriesId=None)],
        candidates={"tba2": [cand]},
    )
    [f] = check_queue(s, st, c, [], NOW)
    assert f.resolved and not f.escalate
    assert s.calls == [
        ("command", "RefreshSeries", {"seriesId": 55}),
        ("command", "RefreshMonitoredDownloads", {}),
    ]


def test_tba_title_deduplicates_series_refresh_in_same_cycle(tmp_path):
    c = cfg(tmp_path, tba_refresh_minutes=60)
    st = State(c.state_path)
    msg = [{"title": "ep.mkv", "messages": ["Episode has a TBA title and recently aired"]}]
    s = FakeSonarr(queue=[
        q(21, "tba_a", seriesId=42, status="completed", trackedDownloadState="importBlocked", statusMessages=msg),
        q(22, "tba_b", seriesId=42, status="completed", trackedDownloadState="importBlocked", statusMessages=msg),
        q(23, "tba_c", seriesId=99, status="completed", trackedDownloadState="importPending", statusMessages=msg),
    ])
    fs = check_queue(s, st, c, [], NOW)
    assert len(fs) == 3 and all(f.resolved for f in fs)
    assert s.calls == [
        ("command", "RefreshSeries", {"seriesId": 42}),
        ("command", "RefreshSeries", {"seriesId": 99}),
        ("command", "RefreshMonitoredDownloads", {}),
    ]


def test_tba_title_dry_run_makes_no_changes(tmp_path):
    c = cfg(tmp_path, tba_refresh_minutes=60, dry_run=True)
    st = State(c.state_path)
    msg = [{"title": "ep.mkv", "messages": ["Episode has a TBA title"]}]
    s = FakeSonarr(queue=[q(31, "tba_dry", seriesId=42, status="completed", trackedDownloadState="importBlocked", statusMessages=msg)])
    [f] = check_queue(s, st, c, [], NOW)
    assert f.summary.startswith("[dry run]") and f.resolved and s.calls == []


def test_tba_title_disabled_when_zero(tmp_path):
    c = cfg(tmp_path, tba_refresh_minutes=0)
    st = State(c.state_path)
    msg = [{"title": "ep.mkv", "messages": ["Episode has a TBA title"]}]
    cand = {
        "path": "/d/ep.mkv",
        "series": {"id": 42, "title": "Show"},
        "episodes": [{"id": 1}],
        "rejections": [{"reason": "Episode has a TBA title", "type": "temporary"}],
    }
    s = FakeSonarr(
        queue=[q(32, "tba_off", seriesId=42, status="completed", trackedDownloadState="importBlocked", statusMessages=msg)],
        candidates={"tba_off": [cand]},
    )
    [f] = check_queue(s, st, c, [], NOW)
    assert f.escalate and s.calls == []


def test_tba_title_ignores_still_downloading_and_clears_state_when_resolved(tmp_path):
    c = cfg(tmp_path, tba_refresh_minutes=60)
    st = State(c.state_path)
    msg = [{"title": "ep.mkv", "messages": ["Episode has a TBA title"]}]
    s_dl = FakeSonarr(queue=[q(41, "dl_tba", seriesId=42, status="downloading", trackedDownloadState="downloading", statusMessages=msg)])
    assert check_queue(s_dl, st, c, [], NOW) == []
    assert s_dl.calls == []

    s_blk = FakeSonarr(queue=[q(41, "dl_tba", seriesId=42, status="completed", trackedDownloadState="importBlocked", statusMessages=msg)])
    [f] = check_queue(s_blk, st, c, [], NOW)
    assert f.resolved and "dl:dl_tba|tba" in st["first_seen"] and "dl:dl_tba|tba_refresh" in st["attempts"]

    # Once title updates and item leaves queue, state keys are pruned
    assert check_queue(FakeSonarr(queue=[]), st, c, [], NOW + timedelta(minutes=10)) == []
    assert "dl:dl_tba|tba" not in st["first_seen"]
    assert "dl:dl_tba|tba_refresh" not in st["attempts"]


def test_tba_title_waits_for_refresh_series_before_refreshing_downloads(tmp_path):
    c = cfg(tmp_path, tba_refresh_minutes=60)
    st = State(c.state_path)
    msg = [{"title": "ep.mkv", "messages": ["Episode has a TBA title and recently aired"]}]
    s = FakeSonarr(queue=[q(51, "tba_wait", seriesId=77, status="completed", trackedDownloadState="importBlocked", statusMessages=msg)])
    order = []
    orig_cmd = s.command

    def tracking_cmd(name, **body):
        order.append(("command", name, body))
        return orig_cmd(name, **body)

    def tracking_wait(cid, timeout=180):
        order.append(("wait_command", cid))
        return {"status": "completed"}

    s.command = tracking_cmd
    s.wait_command = tracking_wait

    [f] = check_queue(s, st, c, [], NOW)
    assert f.resolved
    assert order == [
        ("command", "RefreshSeries", {"seriesId": 77}),
        ("wait_command", 1),
        ("command", "RefreshMonitoredDownloads", {}),
    ]


def test_tba_config_from_env(monkeypatch):
    monkeypatch.setenv("SONARR_URL", "http://sonarr:8989")
    monkeypatch.setenv("SONARR_API_KEY", "testkey")
    monkeypatch.delenv("SONARR_INSTANCES", raising=False)
    monkeypatch.setenv("TBA_REFRESH_MINUTES", "45")
    monkeypatch.setenv("TBA_ESCALATE_HOURS", "24")
    c = Config.from_env()
    assert c.tba_refresh_minutes == 45 and c.tba_escalate_hours == 24

    monkeypatch.setenv("TBA_REFRESH_MINUTES", "-5")
    monkeypatch.setenv("TBA_ESCALATE_HOURS", "-1")
    c2 = Config.from_env()
    assert c2.tba_refresh_minutes == 0 and c2.tba_escalate_hours == 0


def test_import_pending_nudged_then_escalated(tmp_path):
    c = cfg(tmp_path, import_pending_minutes=30)
    st = State(c.state_path)
    s = FakeSonarr(queue=[q(1, "a", status="completed", trackedDownloadState="importPending")])
    assert check_queue(s, st, c, [], NOW) == []
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=31))
    assert f.resolved and ("command", "RefreshMonitoredDownloads", {}) in s.calls
    assert check_queue(s, st, c, [], NOW + timedelta(minutes=60)) == []
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=91))
    assert f.escalate


def orphan(id_, dl, **kw):
    """A finished download whose series is no longer in Sonarr (as the API returns it: seriesId and series both null)."""
    return q(id_, dl, status="completed", trackedDownloadState="importBlocked", sizeleft=0, seriesId=None, series=None,
             statusMessages=[{"title": "x", "messages": ["Unknown Series"]}], **kw)


def unmatched(*dls):
    """Manual-import candidates that Sonarr can't map to any series in the library."""
    return {dl: [{"path": f"/d/{dl}.mkv", "series": None, "episodes": [],
                  "rejections": [{"reason": "Unknown Series", "type": "permanent"}]}]
            for dl in dls}


REMOVE_ONLY = {"remove_from_client": True, "blocklist": False, "skip_redownload": True}


def test_orphan_removed_after_grace_without_blocklist(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    s = FakeSonarr(queue=[orphan(1, "a")], candidates=unmatched("a"))
    assert check_queue(s, st, c, [], NOW) == []
    assert check_queue(s, st, c, [], NOW + timedelta(minutes=59)) == []
    assert s.calls == []
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert f.resolved and not f.escalate and "not in Sonarr" in f.summary
    assert s.calls == [("remove", 1, REMOVE_ONLY)]


def test_orphan_season_pack_removed_once(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    s = FakeSonarr(queue=[orphan(1, "a"), orphan(2, "a")], candidates=unmatched("a"))
    check_queue(s, st, c, [], NOW)
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert f.resolved and s.calls == [("remove", 1, REMOVE_ONLY)]


def test_pack_with_one_known_episode_is_not_an_orphan(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    s = FakeSonarr(queue=[orphan(1, "a"), q(2, "a", status="completed", trackedDownloadState="importBlocked", sizeleft=0, seriesId=7)],
                   candidates=unmatched("a"))
    check_queue(s, st, c, [], NOW)
    fs = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert not any("not in Sonarr" in f.summary for f in fs)
    assert not any(call[0] == "remove" for call in s.calls)


def test_no_series_in_queue_but_files_match_a_library_series_is_imported(tmp_path):
    c = cfg(tmp_path)
    cand = {"path": "/d/Show.S01E01.mkv", "series": {"id": 9}, "episodes": [{"id": 1}], "rejections": []}
    s = FakeSonarr(queue=[orphan(1, "a")], candidates={"a": [cand]})
    [f] = check_queue(s, State(c.state_path), c, [], NOW + timedelta(minutes=61))
    assert f.resolved and "manual import" in f.summary
    assert not any(call[0] == "remove" for call in s.calls)


def test_downloading_item_without_series_is_not_removed_as_orphan(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    s = FakeSonarr(queue=[q(1, "a", seriesId=None, series=None, sizeleft=500)])
    for minutes in (0, 30, 61):
        s._queue[0]["sizeleft"] -= 100  # still making progress
        assert check_queue(s, st, c, [], NOW + timedelta(minutes=minutes)) == []
    assert s.calls == []


def test_many_orphans_escalate_instead_of_removing(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    dls = [f"d{i}" for i in range(4)]
    s = FakeSonarr(queue=[orphan(i, d) for i, d in enumerate(dls)], candidates=unmatched(*dls))
    check_queue(s, st, c, [], NOW)
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert f.escalate and not f.resolved and "4" in f.summary
    assert s.calls == []


def test_three_orphans_are_still_removed(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    dls = [f"d{i}" for i in range(3)]
    s = FakeSonarr(queue=[orphan(i, d) for i, d in enumerate(dls)], candidates=unmatched(*dls))
    check_queue(s, st, c, [], NOW)
    fs = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert len(fs) == 3 and all(f.resolved for f in fs) and len(s.calls) == 3


def test_orphan_dry_run_reports_only(tmp_path):
    c = cfg(tmp_path, dry_run=True)
    st = State(c.state_path)
    s = FakeSonarr(queue=[orphan(1, "a")], candidates=unmatched("a"))
    check_queue(s, st, c, [], NOW)
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert f.summary.startswith("[dry run]") and s.calls == []


def test_orphan_grace_restarts_if_download_leaves_and_returns(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    check_queue(FakeSonarr(queue=[orphan(1, "a")], candidates=unmatched("a")), st, c, [], NOW)
    check_queue(FakeSonarr(queue=[]), st, c, [], NOW + timedelta(minutes=30))
    s = FakeSonarr(queue=[orphan(1, "a")], candidates=unmatched("a"))
    assert check_queue(s, st, c, [], NOW + timedelta(minutes=61)) == [] and s.calls == []


def grab(series=186, episode=7328):
    return {"eventType": "grabbed", "seriesId": series, "episodeId": episode, "series": {"id": series, "title": "Known Show"}}


def lost(*grabs, files=1):
    """A finished download Sonarr no longer matches by name (a romaji title, say), with what it was grabbed for."""
    s = FakeSonarr(queue=[orphan(1, "a")], candidates={"a": [dict(unmatched("a")["a"][0], path=f"/d/{i}.mkv") for i in range(files)]})
    s.grabbed = {"a": list(grabs)}
    return s


def test_download_grabbed_for_a_library_series_is_imported_not_removed(tmp_path):
    c = cfg(tmp_path)
    s = lost(grab())
    [f] = check_queue(s, State(c.state_path), c, [], NOW)  # no need to wait out the orphan hour
    assert f.resolved and "manual import" in f.summary
    [(name, [file])] = s.calls
    assert name == "manual_import" and (file["seriesId"], file["episodeIds"], file["path"]) == (186, [7328], "/d/0.mkv")
    assert file["downloadId"] == "a"
    [asked] = s.rechecked  # Sonarr judged the file against that series and episode first
    assert (asked["seriesId"], asked["episodeIds"], asked["downloadId"]) == (186, [7328], "a")


def test_lost_match_waits_for_a_tba_title(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    s = lost(grab())
    s.recheck = {"rejections": [{"reason": "Episode has a TBA title and recently aired", "type": "temporary"}]}
    [f] = check_queue(s, st, c, [], NOW)
    assert f.resolved and "TBA" in f.summary and ("command", "RefreshSeries", {"seriesId": 186}) in s.calls
    assert not any(call[0] in ("remove", "manual_import") for call in s.calls)
    s.recheck = {"rejections": []}  # the title is in
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=70))
    assert "manual import" in f.summary and not any(call[0] == "remove" for call in s.calls)


@pytest.mark.parametrize("files,episodes", [(2, 1), (1, 2), (3, 3)])
def test_lost_match_that_isnt_one_file_for_one_episode_alerts_and_keeps_it(tmp_path, files, episodes):
    c = cfg(tmp_path)
    st = State(c.state_path)
    s = lost(*[grab(episode=i) for i in range(1, episodes + 1)], files=files)
    for minutes in (0, 61, 300):
        [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=minutes))
        assert f.escalate and "Known Show" in f.summary and s.calls == []


@pytest.mark.parametrize("broken", [True, False])
def test_lost_match_that_cant_be_rechecked_alerts_and_keeps_it(tmp_path, broken):
    from sonarr.sonarr import SonarrError
    c = cfg(tmp_path)
    st = State(c.state_path)
    s = lost(grab())
    s.recheck = SonarrError("POST /manualimport -> 500") if broken else {}  # no verdict isn't a yes
    for minutes in (0, 61):
        [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=minutes))
        assert f.escalate and s.calls == []


def test_lost_match_still_there_after_the_import_alerts_and_keeps_it(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    s = lost(grab())
    check_queue(s, st, c, [], NOW)
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert f.escalate and "still import-blocked" in f.summary and [call[0] for call in s.calls] == ["manual_import"]


def test_lost_match_being_imported_is_left_alone(tmp_path):
    c = cfg(tmp_path)
    s = lost(grab())
    s._queue[0]["trackedDownloadState"] = "importing"
    assert check_queue(s, State(c.state_path), c, [], NOW) == [] and s.calls == []


def test_grab_of_a_series_since_deleted_is_still_an_orphan(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    s = lost({"eventType": "grabbed", "seriesId": 5, "episodeId": 6, "series": None})
    check_queue(s, st, c, [], NOW)
    [f] = check_queue(s, st, c, [], NOW + timedelta(minutes=61))
    assert "not in Sonarr" in f.summary and s.calls == [("remove", 1, REMOVE_ONLY)]


def test_grabs_keeps_only_this_downloads_grabs():
    from sonarr.sonarr import Sonarr
    s = Sonarr("http://sonarr:8989", "k")
    asked = []

    def req(method, path, **kw):
        asked.append((method, path, kw["params"]))
        return {"records": [{"eventType": "grabbed", "downloadId": "A", "seriesId": 1},
                            {"eventType": "downloadFailed", "downloadId": "a", "seriesId": 1},
                            {"eventType": "grabbed", "downloadId": "other", "seriesId": 2}]}

    s._req = req
    assert [r["seriesId"] for r in s.grabs("a")] == [1]
    assert asked[0][:2] == ("GET", "/history") and asked[0][2]["downloadId"] == "a"
    s._req = lambda method, path, **kw: [{"path": "/d/0.mkv", "rejections": []}] if kw["json"] == [{"id": 1, "path": "/d/0.mkv"}] else None
    assert s.recheck_import({"path": "/d/0.mkv"}) == {"path": "/d/0.mkv", "rejections": []}


def test_state_pruned_when_download_leaves_queue(tmp_path):
    c = cfg(tmp_path)
    st = State(c.state_path)
    check_queue(FakeSonarr(queue=[q(1, "a")]), st, c, [], NOW)
    assert "a" in st["progress"]
    check_queue(FakeSonarr(queue=[]), st, c, [], NOW)
    assert st["progress"] == {}


# --- escalation plumbing ---

def test_redact_masks_secrets():
    out = _redact({"msg": "GET http://sab:8080/api?apikey=abc123&mode=queue", "password": "hunter2"})
    assert "abc123" not in out and "hunter2" not in out


@pytest.mark.parametrize("actions,expected", [(False, 6), (True, 9)])
def test_tool_schemas_build(tmp_path, actions, expected):
    tools = _build_tools(FakeSonarr(), cfg(tmp_path, llm_actions=actions))
    assert len(tools) == expected
    for t in tools:
        fn = t.spec()["function"]
        assert fn["name"] and fn["parameters"]["type"] == "object"
        # every required param must exist as a real function argument
        assert set(fn["parameters"]["required"]) <= set(t.fn.__code__.co_varnames)


class ScriptedLLM:
    """Plays back chat-completions responses and records what was sent."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []

    def complete(self, messages, tools):
        self.sent.append(copy.deepcopy(messages))
        return {"choices": [self.replies.pop(0)]}


def test_agent_loop_runs_tools_and_returns_text(tmp_path):
    s = FakeSonarr(candidates={"a": [{"path": "/d/x.mkv", "series": {"title": "X"}, "episodes": [],
                                      "rejections": [{"reason": "Unknown Series", "type": "permanent"}]}]})
    llm = ScriptedLLM([
        {"finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "get_manual_import_candidates", "arguments": '{"download_id": "a"}'}},
            {"id": "c2", "type": "function", "function": {"name": "nope", "arguments": "{}"}},
        ]}},
        {"finish_reason": "stop", "message": {"role": "assistant", "content": "1. Fix the series mapping."}},
    ])
    out = run_agent(llm, _build_tools(s, cfg(tmp_path)), "problems")
    assert out == "1. Fix the series mapping."
    tool_msgs = [m for m in llm.sent[1] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["c1", "c2"]
    assert "Unknown Series" in tool_msgs[0]["content"] and "unknown tool" in tool_msgs[1]["content"]
    assert llm.sent[1][2]["tool_calls"][0]["id"] == "c1"  # assistant turn echoed back before results


def test_agent_loop_survives_bad_arguments(tmp_path):
    llm = ScriptedLLM([
        {"finish_reason": "tool_calls", "message": {"role": "assistant", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "get_recent_logs", "arguments": "{not json"}}]}},
        {"finish_reason": "stop", "message": {"role": "assistant", "content": "done"}},
    ])
    assert run_agent(llm, _build_tools(FakeSonarr(), cfg(tmp_path)), "p") == "done"
    assert "invalid arguments" in llm.sent[1][-1]["content"]


def test_get_health_tool_hides_ignored_sources(tmp_path):
    s = FakeSonarr()
    s.health = lambda: [{"source": "AllowedHostsCheck", "type": "warning", "message": "a"},
                        {"source": "IndexerStatusCheck", "type": "error", "message": "b"}]
    tools = {t.name: t for t in _build_tools(s, cfg(tmp_path, health_ignore=["AllowedHostsCheck"]))}
    out = tools["get_health"].fn()
    assert "IndexerStatusCheck" in out and "AllowedHostsCheck" not in out


def test_escalation_disabled_without_key(tmp_path):
    from sonarr.findings import Finding
    c = cfg(tmp_path)
    assert escalate(FakeSonarr(), State(c.state_path), c, [Finding("k", "x", escalate=True)]) is None


# --- agent bus (MCP endpoint for the Discord bot, alert hand-off) ---

class FakeOutbox:
    def __init__(self, sent, ok=True):
        self.sent, self.ok = sent, ok

    def __len__(self):
        return 1

    def send(self, msg):
        self.sent.append((msg.title, msg.markdown()))
        return self.ok


def test_approvals_codes_attempts_expiry_and_fail_closed():
    from sonarr.bus import Approvals, BusTool, schema
    ran = []
    tool = BusTool("remove_queue_item", "remove", schema(), lambda queue_id: ran.append(queue_id) or "removed", read_only=False)
    sent = []
    ap = Approvals("sonarr", [])
    assert ap.request(tool, {"queue_id": 1})["status"] == "refused"  # no approval channel: no actions
    ap.outbox = FakeOutbox(sent)
    req = ap.request(tool, {"queue_id": 1})
    code = sent[-1][0].split()[-1]
    assert len(code) == 6 and code.isdigit() and code not in json.dumps(req) and ran == []
    wrong = "000000" if code != "000000" else "111111"
    assert "2 attempt(s) left" in ap.confirm(req["action_id"], wrong)["reason"]
    assert "1 attempt(s) left" in ap.confirm(req["action_id"], wrong)["reason"]
    assert "cancelled" in ap.confirm(req["action_id"], wrong)["reason"] and "cancelled" in sent[-1][0]
    assert ap.confirm(req["action_id"], code)["status"] == "refused" and ran == []  # gone after 3 misses
    req = ap.request(tool, {"queue_id": 2})
    ap._pending[req["action_id"]].expires = 0  # expired
    assert ap.confirm(req["action_id"], sent[-1][0].split()[-1])["status"] == "refused" and ran == []
    req = ap.request(tool, {"queue_id": 3})
    assert ap.cancel(req["action_id"])["status"] == "cancelled"
    ap.outbox = FakeOutbox(sent, ok=False)  # code can't be delivered: nothing is queued
    assert ap.request(tool, {"queue_id": 4})["status"] == "refused" and not ap._pending


def _rpc(url, token, method, params=None, id_=1):
    import requests
    body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if id_ is not None:
        body["id"] = id_
    return requests.post(url, json=body, headers={"Authorization": f"Bearer {token}"}, timeout=5)


def test_bus_mcp_endpoint_end_to_end(tmp_path):
    from sonarr.__main__ import ACTION_TOOLS
    from sonarr.bus import Approvals, BusTool, Runtime, schema, serve_mcp
    from sonarr.findings import Finding

    rt = Runtime("sonarr", revision="abc123")
    rt.record([Finding("dl:x", "'Show' removed and blocklisted.", "info", resolved=True)], "1. do the thing")
    tools = rt.common_tools(check_is_destructive=True) + [
        BusTool("get_queue", "queue", schema(), lambda: [{"id": 1}]),
        BusTool("remove_queue_item", "remove", schema({"queue_id": {"type": "integer"}}, ["queue_id"]),
                lambda queue_id: f"removed {queue_id}", read_only=False),
        BusTool("boom", "fails", schema(), lambda: 1 / 0),
    ]
    approvals, sent = Approvals("sonarr", []), []
    approvals.outbox = FakeOutbox(sent)
    server = serve_mcp("127.0.0.1", 0, "s3cret", tools, "sonarr", approvals)
    url = f"http://127.0.0.1:{server.server_address[1]}/mcp"
    try:
        assert _rpc(url, "wrong", "tools/list").status_code == 401
        init = _rpc(url, "s3cret", "initialize", {"protocolVersion": "2025-06-18"}).json()["result"]
        assert init["serverInfo"]["name"] == "sonarr" and "tools" in init["capabilities"]
        assert _rpc(url, "s3cret", "notifications/initialized", id_=None).status_code == 202
        listed = {t["name"]: t["annotations"] for t in _rpc(url, "s3cret", "tools/list").json()["result"]["tools"]}
        assert listed["get_queue"]["readOnlyHint"] and listed["remove_queue_item"]["destructiveHint"]
        assert listed["agent_run_check"]["destructiveHint"]  # sonarr checks can apply fixes when not in dry run
        status = _rpc(url, "s3cret", "tools/call", {"name": "agent_status", "arguments": {}}).json()["result"]
        assert '"dl:x"' in status["content"][0]["text"] and not status["isError"]
        # A destructive call only queues the action; the code goes out of band, never to the caller.
        res = _rpc(url, "s3cret", "tools/call", {"name": "remove_queue_item", "arguments": {"queue_id": 7}}).json()["result"]
        pending = json.loads(res["content"][0]["text"])
        code = sent[-1][0].split()[-1]
        assert pending["status"] == "approval_required" and code not in res["content"][0]["text"]
        assert listed["confirm_action"]["destructiveHint"] and "cancel_action" in listed
        confirm = {"name": "confirm_action", "arguments": {"action_id": pending["action_id"], "code": code}}
        done = json.loads(_rpc(url, "s3cret", "tools/call", confirm).json()["result"]["content"][0]["text"])
        assert done == {"status": "approved", "action": "remove_queue_item(queue_id=7)", "result": "removed 7"}
        again = json.loads(_rpc(url, "s3cret", "tools/call", confirm).json()["result"]["content"][0]["text"])
        assert again["status"] == "refused"  # single use
        assert _rpc(url, "s3cret", "tools/call", {"name": "boom", "arguments": {}}).json()["result"]["isError"]
        assert _rpc(url, "s3cret", "tools/call", {"name": "get_queue", "arguments": {"x": 1}}).json()["result"]["isError"]
        assert _rpc(url, "s3cret", "tools/call", {"name": "remove_queue_item", "arguments": {"queue_id": "7"}}).json()["result"]["isError"]
        assert not approvals._pending
        import requests
        assert requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                             headers={"Authorization": "s3cret"}, timeout=5).status_code == 401
        assert "error" in _rpc(url, "s3cret", "tools/call", {"name": "nope"}).json()
        assert _rpc(url, "s3cret", "agent_run_check").json()["error"]["code"] == -32601
        _rpc(url, "s3cret", "tools/call", {"name": "agent_run_check", "arguments": {}})
        assert not rt.wake.is_set()  # a check that can apply fixes is gated too
    finally:
        server.shutdown()
    assert ACTION_TOOLS == {"remove_queue_item", "import_files", "run_command"}


def test_bus_tools_mark_sonarr_actions_destructive(tmp_path):
    from sonarr.__main__ import bus_tools
    from sonarr.bus import Runtime
    tools = {t.name: t for t in bus_tools(cfg(tmp_path), Runtime("sonarr"))}
    assert not tools["remove_queue_item"].read_only and not tools["import_files"].read_only
    assert tools["get_queue"].read_only and tools["agent_status"].read_only


def test_alerts_go_to_bot_first_then_fall_back(tmp_path, monkeypatch):
    from sonarr import notify
    from sonarr.findings import Finding
    sent, pushed = [], []
    st = State(str(tmp_path / "s.json"))
    n = notify.Notifier([], 12, st, bot_url="http://bot:8766/alert", bot_token="t")
    n.outbox = type("O", (), {"send": lambda s, msg: sent.append(msg.title) or True, "__len__": lambda s: 1})()
    monkeypatch.setattr(notify, "push_alert", lambda *a: pushed.append(a[2:5]) or True)
    n.send([Finding("k1", "broken", "error")])
    assert len(pushed) == 1 and pushed[0][0] == "sonarr" and sent == []
    monkeypatch.setattr(notify, "push_alert", lambda *a: False)  # bot down: webhook fallback
    n.send([Finding("k2", "also broken", "error")])
    assert len(sent) == 1


def test_deploy_renders_every_setting_it_is_given():
    """Every variable/secret passed to the 'Render agent.env' step must be written to agent.env.

    Guards against adding a setting to the step's env block but not to the loop, which silently
    drops it from the deployed config.
    """
    import pathlib
    import re
    wf = (pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows" / "deploy.yml").read_text(encoding="utf-8")
    step = wf.split("- name: Render agent.env", 1)[1].split("- name:", 1)[0]
    env_block, run_block = step.split("run: |", 1)
    given = set(re.findall(r"^\s+([A-Z_]+): \$\{\{ (?:vars|secrets)\.", env_block, re.M))
    loop = re.search(r"for v in (.*?); do", run_block, re.S).group(1)
    written = set(re.findall(r"[A-Z_]+", loop))
    assert given - written == set(), f"passed to the step but never written to agent.env: {sorted(given - written)}"


def test_client_approval_mode_runs_audited_and_fails_closed():
    from sonarr.bus import Approvals, BusTool, schema
    events = []
    tool = BusTool("remove_queue_item", "remove", schema(), lambda queue_id: events.append(("ran", queue_id)) or "removed",
                   read_only=False)

    class Recorder(FakeOutbox):
        def send(self, msg):
            events.append(("notice", msg.title))
            return self.ok

    ap = Approvals("sonarr", [], mode="client")
    assert ap.handle(tool, {"queue_id": 1})["status"] == "refused" and events == []  # no audit channel: no action
    ap.outbox = Recorder([])
    out = ap.handle(tool, {"queue_id": 2})
    assert out == {"status": "done", "action": "remove_queue_item(queue_id=2)", "result": "removed"}
    assert [e[0] for e in events] == ["notice", "ran", "notice"]  # announced BEFORE it runs, result after
    assert ap.tools() == []  # no code tools in client mode
    events.clear()
    ap.outbox = Recorder([], ok=False)  # can't announce: refuse without running
    assert ap.handle(tool, {"queue_id": 3})["status"] == "refused" and ("ran", 3) not in events
    boom = BusTool("run_command", "x", schema(), lambda: 1 / 0, read_only=False)
    ap.outbox = Recorder([])
    with pytest.raises(ZeroDivisionError):
        ap.handle(boom, {})
    assert "failed" in events[-1][1]
    with pytest.raises(ValueError):
        Approvals("sonarr", [], mode="yolo")


# --- Hermes plugin (integrations/hermes/homelab-approvals) ---

def _load_plugin(tmp_path, monkeypatch, bus_url):
    import importlib.util
    import pathlib
    home = tmp_path / "hermes"
    home.mkdir()
    (home / ".env").write_text("AGENT_BUS_TOKEN=s3cret\nAGENT_BUS_SERVERS=sonarr\n")
    (home / "config.yaml").write_text(
        f'mcp_servers:\n  sonarr:\n    url: "{bus_url}"\n    headers:\n      Authorization: "Bearer ${{AGENT_BUS_TOKEN}}"\n')
    monkeypatch.setenv("HERMES_HOME", str(home))
    path = pathlib.Path(__file__).resolve().parent.parent / "integrations" / "hermes" / "homelab-approvals" / "__init__.py"
    spec = importlib.util.spec_from_file_location("homelab_approvals_plugin", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_hermes_plugin_gates_only_destructive_agent_tools(tmp_path, monkeypatch):
    pytest.importorskip("yaml")
    from sonarr.bus import Approvals, BusTool, Runtime, schema, serve_mcp
    tools = Runtime("sonarr").common_tools(check_is_destructive=True) + [
        BusTool("get_queue", "q", schema(), lambda: []),
        BusTool("remove_queue_item", "r", schema(), lambda **a: "x", read_only=False)]
    server = serve_mcp("127.0.0.1", 0, "s3cret", tools, "sonarr", Approvals("sonarr", [], mode="client"))
    try:
        p = _load_plugin(tmp_path, monkeypatch, f"http://127.0.0.1:{server.server_address[1]}/mcp")
        assert p.pre_tool_call("mcp__sonarr__get_queue", {}) is None  # read-only: no prompt
        assert p.pre_tool_call("mcp__unraid__unraid_docker_restart", {"id": "plex"}) is None  # not watched here
        assert p.pre_tool_call("terminal", {"command": "ls"}) is None  # not an MCP tool
        d = p.pre_tool_call("mcp__sonarr__remove_queue_item", {"queue_id": 7, "blocklist": True})
        assert d["action"] == "approve" and "remove_queue_item(queue_id=7, blocklist=true)" in d["message"]
        d2 = p.pre_tool_call("mcp__sonarr__remove_queue_item", {"queue_id": 8, "blocklist": True})
        assert d["rule_key"] != d2["rule_key"]  # "Always" can't cover a different action
        assert p.pre_tool_call("mcp__sonarr__agent_run_check", {})["action"] == "approve"
    finally:
        server.shutdown()


def test_hermes_plugin_fails_closed_when_agent_unreachable(tmp_path, monkeypatch):
    pytest.importorskip("yaml")
    p = _load_plugin(tmp_path, monkeypatch, "http://127.0.0.1:9/mcp")
    d = p.pre_tool_call("mcp__sonarr__get_queue", {})
    assert d["action"] == "approve" and "every tool asks" in d["message"]


def test_hermes_plugin_asks_when_it_cannot_read_config(tmp_path, monkeypatch):
    # Hermes's runtime has no PyYAML; a missing reader once raised inside the hook instead of asking.
    p = _load_plugin(tmp_path, monkeypatch, "http://127.0.0.1:9/mcp")
    monkeypatch.setattr(p, "_load_config", lambda: (_ for _ in ()).throw(ImportError("No module named 'yaml'")))
    d = p.pre_tool_call("mcp__sonarr__get_queue", {})
    assert d["action"] == "approve" and "every tool asks" in d["message"]


def test_health_fails_when_a_loop_is_overdue_or_an_endpoint_is_down(tmp_path, monkeypatch):
    from sonarr import health

    monkeypatch.setenv("HEALTH_DIR", str(tmp_path / "health"))
    assert health.check()[0] == ["nothing has checked in yet"]
    health.beat("main", 60)
    problems, fine = health.check()
    assert not problems and fine[0].startswith("main ran")
    health.beat("slow", -5)
    assert health.check()[0][0].startswith("slow: overdue by 5s")
    health.reset()
    health.beat("main", 60)
    health.endpoint("bus", "http://127.0.0.1:9/health")  # nothing listens on the discard port
    problems, _ = health.check(timeout=2)
    assert len(problems) == 1 and problems[0].startswith("bus: ")


def test_discord_posts_are_sent_under_the_agents_own_name(monkeypatch):
    from sonarr import notice

    posted = []
    monkeypatch.setattr(notice, "_post_webhook", lambda url, payload: posted.append(payload) or True)
    url = "https://discord.com/api/webhooks/" + "1/fake-TOKEN"  # split so secret scanners don't flag it
    assert notice.Outbox([url]).send(notice.Message("hi"))
    notice.Outbox([url], username="Someone else").send(notice.Message("hi"))
    assert [p["username"] for p in posted] == ["sonarr", "Someone else"]
    assert posted[0]["avatar_url"].endswith("/png/sonarr.png")


def test_undelivered_digest_is_retried(tmp_path):
    from sonarr import notify
    from sonarr.findings import Finding
    st = State(str(tmp_path / "s.json"))
    n = notify.Notifier([], 12, st)
    sent, ok = [], [False]
    n.outbox = type("O", (), {"send": lambda s, msg: sent.append(msg.markdown()) or ok[0]})()
    stuck = Finding("queue:1", "stuck download", "warning")
    fixed = Finding("queue:2", "removed a stalled download", "info", resolved=True)
    n.send([stuck, fixed], "diagnosis text")  # the post fails
    assert st["notified"] == {}
    ok[0] = True
    n.send([stuck])  # the fix isn't found again, but it's still owed
    assert len(sent) == 2 and "removed a stalled download" in sent[1] and "diagnosis text" in sent[1]
    n.send([stuck])
    assert len(sent) == 2  # delivered: nothing is repeated


# --- P0 security hardening tests ---

def test_remove_queue_item_rejects_path_traversal_and_bool(tmp_path):
    from sonarr.sonarr import Sonarr

    calls = []

    class FakeResp:
        status_code = 200
        content = b'{"status": "completed"}'

        def json(self):
            return {"status": "completed"}

    client = Sonarr("http://sonarr:8989", "k")

    def spy_request(method, url, **kw):
        calls.append((method, url, kw))
        return FakeResp()

    client.session.request = spy_request

    for bad_id in ("../series/1?deleteFiles=true", "1", 0, -5, True, False, 1.5, None):
        with pytest.raises(ValueError):
            client.remove_queue_item(bad_id, remove_from_client=True, blocklist=False, skip_redownload=True)
        with pytest.raises(ValueError):
            client.import_list(bad_id)
        with pytest.raises(ValueError):
            client.update_import_list({"id": bad_id, "fields": []})
        with pytest.raises(ValueError):
            client.wait_command(bad_id)

    for bad_kw in (
        {"remove_from_client": "true", "blocklist": False, "skip_redownload": True},
        {"remove_from_client": True, "blocklist": "false", "skip_redownload": True},
        {"remove_from_client": True, "blocklist": 1, "skip_redownload": True},
        {"remove_from_client": True, "blocklist": False, "skip_redownload": 0},
    ):
        with pytest.raises(ValueError):
            client.remove_queue_item(7, **bad_kw)

    assert calls == []

    # Valid positive int + bool succeeds and issues HTTP call
    client.remove_queue_item(7, remove_from_client=True, blocklist=False, skip_redownload=True)
    client.import_list(3)
    client.update_import_list({"id": 3, "fields": []})
    client.wait_command(5)
    assert [c[0] for c in calls] == ["DELETE", "GET", "PUT", "GET"]
    assert calls[0][1] == "http://sonarr:8989/api/v3/queue/7"

    # Escalation wrappers validate before act() (even in dry_run=True) and before calling client
    calls.clear()
    for dry in (True, False):
        tools = {t.name: t for t in _build_tools(client, cfg(tmp_path, llm_actions=True, dry_run=dry))}
        for bad_id in ("../series/1?deleteFiles=true", 0, -5, True):
            with pytest.raises(ValueError):
                tools["remove_queue_item"].fn(bad_id, False, True)
        with pytest.raises(ValueError):
            tools["remove_queue_item"].fn(7, "false", True)
        with pytest.raises(ValueError):
            tools["remove_queue_item"].fn(7, False, "true")
        with pytest.raises(ValueError):
            tools["get_recent_logs"].fn(level="warn", count=True)
        with pytest.raises(ValueError):
            tools["get_recent_logs"].fn(level="warn", count=0)
    assert calls == []

    tools = {t.name: t for t in _build_tools(client, cfg(tmp_path, llm_actions=True, dry_run=False))}
    out = tools["remove_queue_item"].fn(7, False, True)
    assert "Done:" in out and len(calls) == 1

    # run_agent reports ValueError from bad tool arguments back to the LLM cleanly
    llm = ScriptedLLM([
        {"finish_reason": "tool_calls", "message": {"role": "assistant", "tool_calls": [
            {"id": "c1", "type": "function", "function": {
                "name": "remove_queue_item",
                "arguments": '{"queue_id": "../series/1", "blocklist": false, "search_again": true}',
            }},
        ]}},
        {"finish_reason": "stop", "message": {"role": "assistant", "content": "aborted"}},
    ])
    assert run_agent(llm, list(tools.values()), "p") == "aborted"
    assert "invalid arguments" in llm.sent[1][-1]["content"]


def test_homelab_approvals_allowlist_fails_closed(tmp_path, monkeypatch):
    import io
    import urllib.request

    def make_plugin(env_text, config_obj):
        import importlib.util
        import pathlib

        home = tmp_path / f"hermes_{len(list(tmp_path.iterdir()))}"
        home.mkdir()
        (home / ".env").write_text(env_text, encoding="utf-8")
        monkeypatch.setenv("HERMES_HOME", str(home))
        path = pathlib.Path(__file__).resolve().parent.parent / "integrations" / "hermes" / "homelab-approvals" / "__init__.py"
        spec = importlib.util.spec_from_file_location(f"homelab_approvals_test_{home.name}", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        monkeypatch.setattr(mod, "_load_config", lambda: config_obj)
        return mod

    def fake_urlopen_factory(responses):
        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.close()

        def _urlopen(req, timeout=5):
            payload = responses[req.full_url]
            if isinstance(payload, Exception):
                raise payload
            return _Resp(json.dumps({"jsonrpc": "2.0", "id": 1, "result": payload}).encode())

        return _urlopen

    # 1. Empty tools list fails closed (returns action == "approve")
    cfg_sonarr = {"mcp_servers": {"sonarr": {"url": "http://sonarr.local/mcp", "headers": {"Authorization": "Bearer t"}}}}
    p = make_plugin("AGENT_BUS_SERVERS=sonarr\n", cfg_sonarr)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen_factory({"http://sonarr.local/mcp": {"tools": []}}))
    assert p.read_only_tools("sonarr") is None
    assert p.pre_tool_call("mcp__sonarr__get_queue", {})["action"] == "approve"

    # 2 & 4. Allowlist: only confirmed readOnlyHint=True AND destructiveHint=False passes;
    # newly added / uncached / conflicting / half-annotated tools and DRY_RUN flips ask for approval.
    now = [1000.0]
    monkeypatch.setattr(p.time, "time", lambda: now[0])
    responses = {
        "http://sonarr.local/mcp": {
            "tools": [
                {"name": "get_queue", "annotations": {"readOnlyHint": True, "destructiveHint": False}},
                {"name": "agent_run_check", "annotations": {"readOnlyHint": True, "destructiveHint": False}},
                {"name": "conflicting_tool", "annotations": {"readOnlyHint": True, "destructiveHint": True}},
                {"name": "half_annotated", "annotations": {"readOnlyHint": True}},
                {"name": "remove_queue_item", "annotations": {"readOnlyHint": False, "destructiveHint": True}},
            ]
        }
    }
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen_factory(responses))
    assert p.CACHE_SECONDS == 60
    assert p.pre_tool_call("mcp__sonarr__get_queue", {}) is None
    assert p.pre_tool_call("mcp__sonarr__agent_run_check", {}) is None
    assert p.pre_tool_call("mcp__sonarr__remove_queue_item", {"queue_id": 7})["action"] == "approve"
    assert p.pre_tool_call("mcp__sonarr__new_destructive_tool", {})["action"] == "approve"
    assert p.pre_tool_call("mcp__sonarr__conflicting_tool", {})["action"] == "approve"
    assert p.pre_tool_call("mcp__sonarr__half_annotated", {})["action"] == "approve"

    # Simulate DRY_RUN flip after 60s TTL expires
    responses["http://sonarr.local/mcp"]["tools"][1]["annotations"] = {"readOnlyHint": False, "destructiveHint": True}
    now[0] += 61.0
    assert p.pre_tool_call("mcp__sonarr__agent_run_check", {})["action"] == "approve"

    # 3. Server name normalization (sonarr-anime vs sonarr_anime) and default gating of all configured mcp_servers
    cfg_multi = {
        "mcp_servers": {
            "sonarr-anime": {"url": "http://anime.local/mcp"},
            "radarr": {"url": "http://radarr.local/mcp"},
        }
    }
    p2 = make_plugin("", cfg_multi)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        fake_urlopen_factory({
            "http://anime.local/mcp": {
                "tools": [
                    {"name": "get_queue", "annotations": {"readOnlyHint": True, "destructiveHint": False}},
                    {"name": "remove_queue_item", "annotations": {"readOnlyHint": False, "destructiveHint": True}},
                ]
            },
            "http://radarr.local/mcp": {
                "tools": [
                    {"name": "remove_queue_item", "annotations": {"readOnlyHint": False, "destructiveHint": True}},
                ]
            },
        }),
    )
    assert p2.pre_tool_call("mcp__sonarr_anime__remove_queue_item", {"queue_id": 1})["action"] == "approve"
    assert p2.pre_tool_call("mcp__sonarr-anime__remove_queue_item", {"queue_id": 1})["action"] == "approve"
    assert p2.pre_tool_call("mcp__sonarr_anime__get_queue", {}) is None
    assert p2.pre_tool_call("mcp__radarr__remove_queue_item", {"queue_id": 1})["action"] == "approve"

    # AGENT_BUS_UNWATCHED_SERVERS excludes a server while keeping others gated
    monkeypatch.setenv("AGENT_BUS_UNWATCHED_SERVERS", "radarr")
    assert p2.pre_tool_call("mcp__radarr__remove_queue_item", {"queue_id": 1}) is None
    assert p2.pre_tool_call("mcp__sonarr_anime__remove_queue_item", {"queue_id": 1})["action"] == "approve"
    monkeypatch.delenv("AGENT_BUS_UNWATCHED_SERVERS")

    # Unreadable config with default watching still fails closed
    monkeypatch.setattr(p2, "_load_config", lambda: (_ for _ in ()).throw(ImportError("no yaml")))
    assert p2.pre_tool_call("mcp__radarr__get_queue", {})["action"] == "approve"


def test_bus_rejects_negative_content_length_and_wrong_arg_types():
    import io
    from sonarr.bus import Approvals, BusTool, MAX_BODY, make_handler, schema

    class _Buf(io.BytesIO):
        def close(self):
            pass

    class FakeSock:
        def __init__(self, raw: bytes):
            self._r = io.BytesIO(raw)
            self._w = _Buf()
            self.timeouts = []

        def settimeout(self, t):
            self.timeouts.append(t)

        def makefile(self, mode, *a, **kw):
            return self._r if "r" in mode else self._w

        def sendall(self, data):
            self._w.write(data)

    def call_handler(handler_cls, raw_req: bytes):
        sock = FakeSock(raw_req)
        handler_cls(sock, ("127.0.0.1", 12345), None)
        raw_resp = sock._w.getvalue().decode("utf-8")
        head, _, body = raw_resp.partition("\r\n\r\n")
        status = int(head.splitlines()[0].split()[1])
        return status, (json.loads(body) if body else None), sock.timeouts

    def post_req(body_bytes: bytes, *, auth: str = "Bearer s3cret", content_length: str | None = None):
        cl = str(len(body_bytes)) if content_length is None else content_length
        headers = (
            f"POST /mcp HTTP/1.1\r\n"
            f"Host: localhost\r\n"
            f"Connection: close\r\n"
            f"Authorization: {auth}\r\n"
            f"Content-Length: {cl}\r\n\r\n"
        ).encode("utf-8")
        return headers + body_bytes

    ran = []
    sent = []
    approvals = Approvals("sonarr", [])
    approvals.outbox = FakeOutbox(sent)

    remove_tool = BusTool(
        "remove_queue_item",
        "remove",
        schema({"queue_id": {"type": "integer"}, "blocklist": {"type": "boolean"}}, ["queue_id", "blocklist"]),
        lambda queue_id, blocklist: ran.append(("remove", queue_id, blocklist)) or "removed",
        read_only=False,
    )
    typed_tool = BusTool(
        "typed_read",
        "check all schema types",
        schema(
            {
                "i": {"type": "integer"},
                "b": {"type": "boolean"},
                "s": {"type": "string"},
                "a": {"type": "array", "items": {"type": "string"}},
                "o": {"type": "object"},
            },
            ["i", "b", "s", "a", "o"],
        ),
        lambda i, b, s, a, o: ran.append(("typed", i, b, s, a, o)) or "ok",
        read_only=True,
    )
    tools = {t.name: t for t in (remove_tool, typed_tool)}
    H = make_handler("s3cret", tools, "sonarr", "1.0", approvals)

    # Handler timeout = 30
    status, _, timeouts = call_handler(H, post_req(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()))
    assert status == 200 and timeouts == [30]

    # Authorization requires explicit "Bearer " scheme
    for bad_auth in ("s3cret", "Basic s3cret", "Token s3cret"):
        status, _, _ = call_handler(H, post_req(b"{}", auth=bad_auth))
        assert status == 401

    # Content-Length: -1, abc, > MAX_BODY
    for bad_cl in ("-1", "abc"):
        status, body, _ = call_handler(H, post_req(b"{}", content_length=bad_cl))
        assert status == 400 and "error" in body
    status, _, _ = call_handler(H, post_req(b"", content_length=str(MAX_BODY + 1)))
    assert status == 413

    # Non-dict JSON body []
    status, body, _ = call_handler(H, post_req(b"[]"))
    assert status == 400 and "error" in body

    # Non-dict arguments []
    status, body, _ = call_handler(
        H, post_req(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "remove_queue_item", "arguments": []}}).encode())
    )
    assert status == 200 and "error" in body
    assert not approvals._pending and not sent and not ran

    # Wrong arg types on destructive tool rejected at MCP schema layer BEFORE queuing/notifying
    for bad_args in (
        {"queue_id": "7", "blocklist": False},
        {"queue_id": True, "blocklist": False},
        {"queue_id": 7, "blocklist": "false"},
        {"queue_id": 7},
    ):
        status, body, _ = call_handler(
            H, post_req(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "remove_queue_item", "arguments": bad_args}}).encode())
        )
        assert status == 200 and body["result"]["isError"] is True
        assert not approvals._pending and not sent and not ran

    # Approvals direct handle/request also enforces input_schema
    for bad_args in ({"queue_id": "7", "blocklist": False}, {"queue_id": True, "blocklist": False}):
        with pytest.raises(ValueError):
            approvals.handle(remove_tool, bad_args)
        with pytest.raises(ValueError):
            approvals.request(remove_tool, bad_args)
    assert not approvals._pending and not sent and not ran

    # All 5 primitive types enforced on read-only tool
    valid_args = {"i": 1, "b": True, "s": "dl1", "a": ["x"], "o": {"k": 1}}
    for field, bad_val in [("i", "1"), ("i", True), ("b", 1), ("s", 123), ("a", "x"), ("a", [1]), ("o", [])]:
        bad = dict(valid_args, **{field: bad_val})
        status, body, _ = call_handler(
            H, post_req(json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "typed_read", "arguments": bad}}).encode())
        )
        assert status == 200 and body["result"]["isError"] is True
    assert ran == []

    status, body, _ = call_handler(
        H, post_req(json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "typed_read", "arguments": valid_args}}).encode())
    )
    assert status == 200 and body["result"]["isError"] is False and len(ran) == 1

    # _notify() on cancel after 3 wrong codes runs outside self._lock
    lock_free_during_notify = []

    class LockCheckOutbox(FakeOutbox):
        def send(self, msg):
            acquired = approvals._lock.acquire(blocking=False)
            lock_free_during_notify.append(acquired)
            if acquired:
                approvals._lock.release()
            return super().send(msg)

    approvals.outbox = LockCheckOutbox(sent)
    req = approvals.request(remove_tool, {"queue_id": 7, "blocklist": True})
    code = sent[-1][0].split()[-1]
    wrong = "000000" if code != "000000" else "111111"
    approvals.confirm(req["action_id"], wrong)
    approvals.confirm(req["action_id"], wrong)
    res = approvals.confirm(req["action_id"], wrong)
    assert "cancelled" in res["reason"] and lock_free_during_notify[-1] is True

    # _pending capped at 50
    approvals.outbox = FakeOutbox(sent)
    sent.clear()
    for n in range(1, 51):
        r = approvals.request(remove_tool, {"queue_id": n, "blocklist": False})
        assert r["status"] == "approval_required"
    assert len(approvals._pending) == 50 and len(sent) == 50
    overflow = approvals.request(remove_tool, {"queue_id": 51, "blocklist": False})
    assert overflow["status"] == "refused" and len(approvals._pending) == 50 and len(sent) == 50
    # Expired action is pruned before checking the cap
    first_id = next(iter(approvals._pending))
    approvals._pending[first_id].expires = 0
    repl = approvals.request(remove_tool, {"queue_id": 52, "blocklist": False})
    assert repl["status"] == "approval_required" and len(approvals._pending) == 50


# --- P1 hardening: escalation marking, deadline, error wrapper, notify fallback, prompt ---

def test_escalate_marks_only_when_diagnosis_returned(tmp_path, monkeypatch):
    from sonarr import escalate as esc
    from sonarr.findings import Finding
    c = cfg(tmp_path, opencode_api_key="k")
    st = State(c.state_path)
    pending = [Finding("k", "x", escalate=True)]
    fp = esc._fingerprint(pending)
    monkeypatch.setattr(esc, "OpenCodeGo", lambda c: None)
    monkeypatch.setattr(esc, "run_agent", lambda *a: None)
    assert esc.escalate(object(), st, c, pending) is None
    assert not st.within("escalated", fp, 24)
    monkeypatch.setattr(esc, "run_agent", lambda *a: "diagnosis")
    assert esc.escalate(object(), st, c, pending) == "diagnosis"
    assert st.within("escalated", fp, 24)


def test_run_agent_stops_at_deadline(monkeypatch):
    from sonarr import escalate as esc
    monkeypatch.setattr(esc, "DEADLINE_SECONDS", -1)
    llm = ScriptedLLM([{"finish_reason": "stop", "message": {"role": "assistant", "content": "late"}}])
    assert esc.run_agent(llm, [], "p") is None
    assert llm.sent == []


def test_tool_call_wrapper_survives_network_errors(tmp_path):
    import requests

    class Down:
        def health(self):
            raise requests.ConnectionError("boom")

    tools = {t.name: t for t in _build_tools(Down(), cfg(tmp_path))}
    assert tools["get_health"].fn().startswith("Error:")


def test_failed_bot_with_no_fallback_targets_is_not_delivered(tmp_path, monkeypatch):
    from sonarr import notify
    from sonarr.findings import Finding
    st = State(str(tmp_path / "s.json"))
    n = notify.Notifier([], 12, st, bot_url="http://bot:8766/alert", bot_token="t")
    monkeypatch.setattr(notify, "push_alert", lambda *a: False)
    n.send([Finding("k", "broken", "error")], diagnosis="why")
    assert n.unsent_diagnosis == "why"
    assert not st.within("notified", "k", 12)


def test_system_prompt_marks_tool_output_untrusted():
    from sonarr import escalate as esc
    assert "untrusted" in esc.SYSTEM_PROMPT


def test_history_page_and_library_requests():
    from sonarr.sonarr import Sonarr

    class Resp:
        status_code, content = 200, b"[]"

        def json(self):
            return []

    client, asked = Sonarr("http://sonarr:8989", "k"), []
    client.session.request = lambda method, url, **kw: asked.append((method, url, kw.get("params"))) or Resp()
    client.history_page(3, 50)
    client.library()
    client.media_file(55)
    assert asked[2][:2] == ("GET", "http://sonarr:8989/api/v3/episodefile/55")
    assert asked[0] == ("GET", "http://sonarr:8989/api/v3/history",
                        {"page": 3, "pageSize": 50, "sortKey": "id", "sortDirection": "descending",
                         "includeSeries": "true", "includeEpisode": "true"})
    assert asked[1][:2] == ("GET", "http://sonarr:8989/api/v3/series")


def test_quality_ranks_are_the_apps_order(monkeypatch):
    from sonarr.sonarr import Sonarr

    client = Sonarr("http://sonarr:1", "k")
    found = [{"quality": {"name": "CAM"}, "weight": 3}, {"quality": {"name": "HDTV-1080p"}, "weight": 17}]
    monkeypatch.setattr(client, "_req", lambda method, path, **kw: {("GET", "/qualitydefinition"): found}[method, path])
    assert client.quality_ranks() == {"CAM": 3, "HDTV-1080p": 17}


HOOK = "https://discord.com/api/webhooks/" + "1/t"  # split so secret scanners don't flag it
ANNOUNCE_SETTINGS = ("ANNOUNCE_WEBHOOK_URL", "ANNOUNCE_SECONDS", "ANNOUNCE_MAX_AGE_HOURS", "ANNOUNCE_NAME")


def test_config_announce_defaults(monkeypatch):
    monkeypatch.setenv("SONARR_URL", "http://sonarr:8989")
    monkeypatch.setenv("SONARR_API_KEY", "k")
    for name in ANNOUNCE_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    cfg = Config.from_env()
    assert (cfg.announce_webhook_url, cfg.announce_seconds, cfg.announce_max_age_hours, cfg.announce_name) == ("", 60, 24, "")
    monkeypatch.setenv("ANNOUNCE_SECONDS", "10")
    monkeypatch.setenv("ANNOUNCE_NAME", " Shows ")
    cfg = Config.from_env()
    assert cfg.announce_seconds == 30 and cfg.announce_name == "Shows"


def test_make_announcer(tmp_path, monkeypatch):
    from sonarr.__main__ import make_announcer
    cfg = Config(sonarr_url="http://sonarr:8989", sonarr_api_key="k", state_path=str(tmp_path / "state.json"),
                 announce_webhook_url=HOOK)
    a = make_announcer(cfg, client=object())
    assert (a.flavour, a.name, a.public_url, a.max_age) == ("sonarr", "Release Bot", "", 24 * 3600)
    from sonarr.notice import AVATAR as _icon
    assert a.avatar == _icon and a.icon == _icon  # posts show the app's icon, not Tux
    assert a.path == str(tmp_path / "announce.json") and a.webhook.url == HOOK
    cfg.sonarr_public_url, cfg.announce_name = "https://tv.example.invalid/", "Shows"
    a = make_announcer(cfg, client=object())
    assert (a.name, a.public_url) == ("Shows", "https://tv.example.invalid")


@pytest.mark.parametrize("path", [".github/workflows/deploy.yml", ".public/overlay/.github/workflows/deploy.yml"])
def test_deploy_workflows_render_announce(path):
    import pathlib
    import re
    wf = (pathlib.Path(__file__).resolve().parent.parent / path).read_text(encoding="utf-8")
    step = wf.split("- name: Render agent.env", 1)[1].split("- name:", 1)[0]
    env_block, run_block = step.split("run: |", 1)
    given = set(re.findall(r"^\s+([A-Z_]+): \$\{\{ (?:vars|secrets)\.", env_block, re.M))
    written = set(re.findall(r"[A-Z_]+", re.search(r"for v in (.*?); do", run_block, re.S).group(1)))
    assert set(ANNOUNCE_SETTINGS) <= given and given <= written
    if "sync-public" in wf:  # the private workflow: the publish scan must refuse the webhook's value
        sync = wf.split("sync-public:", 1)[1]
        assert "ANNOUNCE_WEBHOOK_URL" in re.search(r"CANARY_VARS: (.*)", sync).group(1).split()
        assert "ANNOUNCE_WEBHOOK_URL: ${{ secrets.ANNOUNCE_WEBHOOK_URL }}" in sync


def test_config_parses_multi_instance_env(monkeypatch, tmp_path):
    monkeypatch.delenv("SONARR_URL", raising=False)
    monkeypatch.delenv("SONARR_API_KEY", raising=False)
    monkeypatch.delenv("SONARR_PUBLIC_URL", raising=False)
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setenv(
        "SONARR_INSTANCES",
        "\n".join([
            "Main TV | http://sonarr-main:8989/ | KEY1 | https://tv.example.invalid/",
            "Anime | http://sonarr-anime:8990/ | KEY2 | | Anime ; Kids TV | https://kids.example.invalid:8991/ | KEY3",
        ]),
    )
    cfg = Config.from_env()
    assert len(cfg.instances) == 3
    assert cfg.instances == [
        SonarrInstance(
            name="Main TV",
            slug="main-tv",
            url="http://sonarr-main:8989",
            api_key="KEY1",
            public_url="https://tv.example.invalid",
            announce_tag="",
        ),
        SonarrInstance(
            name="Anime",
            slug="anime",
            url="http://sonarr-anime:8990",
            api_key="KEY2",
            public_url="",
            announce_tag="Anime",
        ),
        SonarrInstance(
            name="Kids TV",
            slug="kids-tv",
            url="https://kids.example.invalid:8991",
            api_key="KEY3",
            public_url="",
            announce_tag="",
        ),
    ]
    assert cfg.instances[0].link_base == "https://tv.example.invalid"
    assert cfg.instances[1].link_base == "http://sonarr-anime:8990"
    assert cfg.instances[2].link_base == "https://kids.example.invalid:8991"
    assert (cfg.sonarr_url, cfg.sonarr_api_key, cfg.sonarr_public_url) == (
        "http://sonarr-main:8989",
        "KEY1",
        "https://tv.example.invalid",
    )
    assert cfg.instance_state_path("main-tv", 0) == str(tmp_path / "state.json")
    assert cfg.instance_state_path("anime", 1) == str(tmp_path / "state-anime.json")
    assert cfg.instance_announce_path("main-tv", 0) == str(tmp_path / "announce.json")
    assert cfg.instance_announce_path("anime", 1) == str(tmp_path / "announce-anime.json")

    direct = Config(instances=[cfg.instances[1]])
    assert (direct.sonarr_url, direct.sonarr_api_key, direct.sonarr_public_url) == (
        "http://sonarr-anime:8990",
        "KEY2",
        "",
    )


def test_config_instances_placeholder_falls_back_to_legacy(monkeypatch):
    monkeypatch.setenv("SONARR_INSTANCES", "REPLACE_ME")
    monkeypatch.setenv("SONARR_URL", "http://sonarr:8989/")
    monkeypatch.setenv("SONARR_API_KEY", "legacy-key")
    monkeypatch.setenv("SONARR_PUBLIC_URL", "https://tv.example.invalid/")
    cfg = Config.from_env()
    assert cfg.instances == [
        SonarrInstance(
            name="Sonarr",
            slug="sonarr",
            url="http://sonarr:8989",
            api_key="legacy-key",
            public_url="https://tv.example.invalid",
        )
    ]
    assert (cfg.sonarr_url, cfg.sonarr_api_key, cfg.sonarr_public_url) == (
        "http://sonarr:8989",
        "legacy-key",
        "https://tv.example.invalid",
    )

    monkeypatch.setenv("SONARR_INSTANCES", "UNSET; \n REPLACE_ME")
    cfg2 = Config.from_env()
    assert len(cfg2.instances) == 1 and cfg2.instances[0].slug == "sonarr"

    monkeypatch.delenv("SONARR_URL")
    monkeypatch.delenv("SONARR_API_KEY")
    with pytest.raises(SystemExit):
        Config.from_env()


def test_config_instances_validation_never_leaks_api_key():
    secret = "SUPER_SECRET_KEY_VALUE_12345"
    bad_inputs = [
        f"OnlyTwo | {secret}",
        f"TooMany | http://sonarr:8989 | {secret} | https://tv.example.invalid | Tag | Extra",
        f"BadUrl | ftp://sonarr:8989 | {secret}",
        f"BadPublic | http://sonarr:8989 | {secret} | ftp://tv.example.invalid",
        f"MissingKey | http://sonarr:8989 | ",
        f" | http://sonarr:8989 | {secret}",
        f"Anime | http://sonarr:8989 | {secret}\nanime! | http://sonarr2:8990 | {secret}2",
    ]
    for raw in bad_inputs:
        with pytest.raises(SystemExit) as excinfo:
            parse_instances(raw)
        assert secret not in str(excinfo.value)

    assert slugify("  My Sonarr (4K)! ") == "my-sonarr-4k"
    with pytest.raises(SystemExit):
        slugify("!!!")


def test_notifier_uses_custom_author_and_agent_id(tmp_path, monkeypatch):
    from sonarr import notify
    from sonarr.findings import Finding

    pushed, sent_msgs = [], []
    st = State(str(tmp_path / "s.json"))
    n = notify.Notifier(
        [], 12, st,
        bot_url="http://bot:8766/alert", bot_token="t",
        author="Sonarr agent (Anime)", agent_id="sonarr-anime",
    )
    n.outbox = type("O", (), {"send": lambda s, msg: sent_msgs.append(msg) or True, "__len__": lambda s: 1})()

    monkeypatch.setattr(notify, "push_alert", lambda *a: pushed.append(a) or True)
    n.send([Finding("k1", "broken", "error")])
    assert len(pushed) == 1
    assert pushed[0][2] == "sonarr-anime"
    assert sent_msgs == []

    monkeypatch.setattr(notify, "push_alert", lambda *a: False)
    n.send([Finding("k2", "also broken", "error")])
    assert len(sent_msgs) == 1
    assert sent_msgs[0].author == "Sonarr agent (Anime)"


def test_escalate_includes_instance_name_in_prompt(tmp_path, monkeypatch):
    from sonarr import escalate as esc
    from sonarr.findings import Finding

    c = cfg(tmp_path, opencode_api_key="k")
    st = State(c.state_path)
    captured = []
    monkeypatch.setattr(esc, "OpenCodeGo", lambda c: None)
    monkeypatch.setattr(esc, "run_agent", lambda client, tools, problems: captured.append(problems) or "diagnosis")

    assert esc.escalate(object(), st, c, [Finding("k1", "x", escalate=True)], instance_name="Anime") == "diagnosis"
    assert len(captured) == 1
    assert captured[0].startswith("Instance: Anime\n")

    assert esc.escalate(object(), st, c, [Finding("k2", "y", escalate=True)]) == "diagnosis"
    assert len(captured) == 2
    assert "Instance:" not in captured[1]


def test_tagged_webhook_ends_the_title_with_the_tag_without_mutating_or_doubling():
    from sonarr.__main__ import _TaggedWebhook

    calls = []

    class FakeWebhook:
        url = HOOK
        problem = ""

        def post(self, payload):
            calls.append(("post", None, payload))
            return "msg-42"

        def edit(self, message_id, payload):
            calls.append(("edit", message_id, payload))

        def delete(self, message_id):
            calls.append(("delete", message_id, None))

    wh = _TaggedWebhook(FakeWebhook(), "  Anime  ")
    assert wh.url == HOOK and wh.problem == "" and wh.tag == "Anime"

    payload = {
        "username": "Release Bot",
        "embeds": [
            {"author": {"name": "Grabbed", "icon_url": "https://example.invalid/icon.png"}, "title": "Show"},
            {"author": {"name": ""}, "title": "Blank author"},
            {"title": "No author"},
        ],
    }
    orig_snapshot = copy.deepcopy(payload)

    msg_id = wh.post(payload)
    assert msg_id == "msg-42"
    assert payload == orig_snapshot  # caller's payload must never be mutated
    posted = calls[0][2]
    assert posted["embeds"][0]["title"] == "Show [Anime]"
    assert posted["embeds"][0]["author"] == {"name": "Grabbed", "icon_url": "https://example.invalid/icon.png"}
    assert posted["embeds"][1]["author"] == {"name": ""}
    assert "author" not in posted["embeds"][2]

    already_tagged = {"embeds": [{"author": {"name": "New episode available [Anime]"}}]}
    wh.edit("msg-42", already_tagged)
    assert calls[1][0] == "edit" and calls[1][1] == "msg-42"
    assert calls[1][2]["embeds"][0]["author"]["name"] == "New episode available [Anime]"

    fresh_edit = {"embeds": [{"author": {"name": "Download failed"}}]}
    wh.edit("msg-42", fresh_edit)
    assert calls[2][2]["embeds"][0]["author"]["name"] == "Download failed [Anime]"
    assert fresh_edit["embeds"][0]["author"]["name"] == "Download failed"

    wh.delete("msg-42")
    assert calls[3] == ("delete", "msg-42", None)

    titled = {"embeds": [{"title": "Imported: Show: Part Two (2026)"}, {"title": "Imported: " + "T" * 246}]}
    wh.post(titled)
    once = calls[4][2]
    assert once["embeds"][0]["title"] == "Imported: Show: Part Two (2026) [Anime]"  # where a notification shows it
    assert len(once["embeds"][1]["title"]) == 256  # Discord rejects a longer one
    assert once["embeds"][1]["title"].endswith("… [Anime]")  # the name is cut, never the tag
    wh.edit("msg-42", once)
    assert calls[5][2]["embeds"] == once["embeds"]


def test_multi_announcer_isolates_instance_failures():
    from sonarr.__main__ import _MultiAnnouncer

    events = []

    class FailingAnnouncer:
        name = "Release Bot"

        def __init__(self):
            self.beat = None

        def poll(self, now=None):
            raise RuntimeError("boom poll")

        def check_library(self, now=None):
            raise ValueError("boom library")

    class HealthyAnnouncer:
        name = "Release Bot"

        def __init__(self):
            self.beat = None

        def poll(self, now=None):
            events.append(("poll", now))
            return 3

        def check_library(self, now=None):
            events.append(("library", now))
            return 2

    a1, a2 = FailingAnnouncer(), HealthyAnnouncer()
    multi = _MultiAnnouncer([a1, a2])
    cb = lambda: events.append(("beat", None))
    multi.beat = cb
    assert multi.beat is cb and a1.beat is cb and a2.beat is cb

    assert multi.poll(100.0) == 3
    assert multi.check_library(200.0) == 2
    assert events == [("poll", 100.0), ("library", 200.0)]


def test_make_announcer_for_secondary_tagged_instance(tmp_path, monkeypatch):
    from sonarr import notice
    from sonarr.__main__ import _TaggedWebhook, make_announcer

    alerts = []

    class RecordingOutbox:
        def __init__(self, urls):
            self.urls = urls

        def send(self, msg):
            alerts.append((self.urls, msg))
            return True

    monkeypatch.setattr("sonarr.__main__.Outbox", RecordingOutbox)

    c = Config(
        instances=[
            SonarrInstance("Main TV", "main-tv", "http://sonarr-main:8989", "k1", "https://tv.example.invalid/"),
            SonarrInstance("Anime", "anime", "http://sonarr-anime:8990", "k2", "", "Anime"),
        ],
        state_path=str(tmp_path / "state.json"),
        notify_urls=["ntfy://ntfy.local/alerts"],
        announce_webhook_url=HOOK,
    )

    a0 = make_announcer(c, client=object(), instance=c.instances[0], index=0)
    assert a0.path == str(tmp_path / "announce.json")
    assert a0.public_url == "https://tv.example.invalid"
    assert not isinstance(a0.webhook, _TaggedWebhook)
    assert a0.webhook.url == HOOK
    a0.alert("warning", "disk full")
    assert alerts[-1][1].author == "Sonarr (Main TV) #announce"

    a1 = make_announcer(c, client=object(), instance=c.instances[1], index=1)
    assert a1.path == str(tmp_path / "announce-anime.json")
    assert a1.public_url == ""
    assert isinstance(a1.webhook, _TaggedWebhook)
    assert a1.webhook.tag == "Anime" and a1.webhook.url == HOOK
    a1.alert("error", "webhook gone")
    assert alerts[-1][1].author == "Sonarr (Anime) #announce"

    # Primary explicitly named "Sonarr" keeps the unsuffixed author label
    c_default_name = Config(
        instances=[SonarrInstance("Sonarr", "sonarr", "http://sonarr:8989", "k1")],
        state_path=str(tmp_path / "state2.json"),
        announce_webhook_url=HOOK,
    )
    a_primary = make_announcer(c_default_name, client=object(), instance=c_default_name.instances[0], index=0)
    a_primary.alert("info", "ok")
    assert alerts[-1][1].author == "Sonarr #announce"


def test_bus_tools_multi_instance_routing_and_single_instance_compat(tmp_path):
    import io
    from sonarr.__main__ import ACTION_TOOLS, bus_tools
    from sonarr.bus import Approvals, Runtime, make_handler

    # Single-instance compatibility: no "instance" property added
    single_cfg = cfg(tmp_path)
    single_tools = {t.name: t for t in bus_tools(single_cfg, Runtime("sonarr"))}
    assert "instance" not in single_tools["get_queue"].input_schema["properties"]
    assert "instance" not in single_tools["remove_queue_item"].input_schema["properties"]

    # Multi-instance routing
    s_main = FakeSonarr(queue=[q(1, "dl-main")])
    s_anime = FakeSonarr(queue=[q(2, "dl-anime")])
    s_main.health = lambda: [{"source": "MainHealth", "type": "warning", "message": "main warn"}]
    s_anime.health = lambda: [{"source": "AnimeHealth", "type": "error", "message": "anime err"}]

    multi_cfg = Config(
        instances=[
            SonarrInstance("Main TV", "main-tv", "http://sonarr-main:8989", "k1"),
            SonarrInstance("Anime", "anime", "http://sonarr-anime:8990", "k2"),
        ],
        state_path=str(tmp_path / "state.json"),
        dry_run=False,
    )
    tools = {
        t.name: t
        for t in bus_tools(multi_cfg, Runtime("sonarr"), clients={"main-tv": s_main, "anime": s_anime})
    }

    assert "instance" not in tools["agent_status"].input_schema["properties"]
    assert "instance" not in tools["agent_last_diagnosis"].input_schema["properties"]
    assert "instance" not in tools["agent_run_check"].input_schema["properties"]

    expected_domain = {
        "get_health", "get_queue", "get_manual_import_candidates", "get_recent_logs",
        "get_import_lists", "get_paths_and_storage", "remove_queue_item", "import_files", "run_command",
    }
    for name in expected_domain:
        sch = tools[name].input_schema
        assert sch["properties"]["instance"] == {
            "type": "string",
            "enum": ["main-tv", "anime"],
            "description": "Sonarr instance to query (default: main-tv).",
        }
        assert "instance" not in sch["required"]
        assert tools[name].read_only is (name not in ACTION_TOOLS)

    # Default routes to first instance; explicit instance routes to target
    default_q = json.loads(tools["get_queue"].fn())
    assert [r["downloadId"] for r in default_q] == ["dl-main"]

    none_q = json.loads(tools["get_queue"].fn(instance=None))
    assert [r["downloadId"] for r in none_q] == ["dl-main"]

    anime_q = json.loads(tools["get_queue"].fn(instance="anime"))
    assert [r["downloadId"] for r in anime_q] == ["dl-anime"]

    res_act = tools["remove_queue_item"].fn(queue_id=9, blocklist=True, search_again=False, instance="anime")
    assert res_act.startswith("Done:")
    assert s_main.calls == []
    assert s_anime.calls == [("remove", 9, {"remove_from_client": True, "blocklist": True, "skip_redownload": True})]

    err = tools["get_queue"].fn(instance="unknown-slug")
    assert err == "Error: unknown instance 'unknown-slug' (valid: main-tv, anime)"

    # Verify via MCP JSON-RPC handler (without loopback socket)
    class _Buf(io.BytesIO):
        def close(self):
            pass

    class FakeSock:
        def __init__(self, raw: bytes):
            self._r = io.BytesIO(raw)
            self._w = _Buf()

        def settimeout(self, t):
            pass

        def makefile(self, mode, *a, **kw):
            return self._r if "r" in mode else self._w

        def sendall(self, data):
            self._w.write(data)

    handler = make_handler("tok", tools, "sonarr", "1.0", Approvals("sonarr", []))
    body = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "get_health", "arguments": {"instance": "anime"}},
    }).encode("utf-8")
    req = (
        f"POST /mcp HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
        f"Authorization: Bearer tok\r\nContent-Length: {len(body)}\r\n\r\n"
    ).encode("utf-8") + body
    sock = FakeSock(req)
    handler(sock, ("127.0.0.1", 12345), None)
    resp_json = json.loads(sock._w.getvalue().decode("utf-8").partition("\r\n\r\n")[2])
    assert resp_json["result"]["isError"] is False
    assert "AnimeHealth" in resp_json["result"]["content"][0]["text"]


def test_multi_instance_cycle_and_runtime_snapshot(tmp_path, monkeypatch):
    import requests
    from sonarr import __main__ as main_mod
    from sonarr.bus import Runtime
    from sonarr.findings import Finding

    secret_1 = "SECRET_API_KEY_ONE_999"
    secret_2 = "SECRET_API_KEY_TWO_888"

    c = Config(
        instances=[
            SonarrInstance("Main TV", "main-tv", "http://sonarr-main:8989", secret_1),
            SonarrInstance("Anime", "anime", "http://sonarr-anime:8990", secret_2),
        ],
        state_path=str(tmp_path / "state.json"),
        dry_run=False,
    )

    class DownClient(FakeSonarr):
        def status(self):
            raise requests.ConnectionError("refused")

    class HealthyClient(FakeSonarr):
        def status(self):
            return {"version": "4.0"}

        def health(self):
            return [{"source": "IndexerStatusCheck", "type": "error", "message": "anime indexer down"}]

    clients = {
        "http://sonarr-main:8989": DownClient(),
        "http://sonarr-anime:8990": HealthyClient(),
    }
    runners = main_mod.build_runners(c, client_factory=lambda url, key: clients[url])
    assert len(runners) == 2
    assert runners[0].state.path == str(tmp_path / "state.json")
    assert runners[1].state.path == str(tmp_path / "state-anime.json")
    assert runners[0].notifier.author == "Sonarr agent (Main TV)" and runners[0].notifier.agent_id == "sonarr"
    assert runners[1].notifier.author == "Sonarr agent (Anime)" and runners[1].notifier.agent_id == "sonarr-anime"

    # Single-instance runner keeps default author & agent_id
    single_runners = main_mod.build_runners(
        Config(instances=[SonarrInstance("Anime", "anime", "http://sonarr-anime:8990", secret_2)], state_path=str(tmp_path / "s1.json")),
        client_factory=lambda url, key: HealthyClient(),
    )
    assert single_runners[0].notifier.author == "Sonarr agent" and single_runners[0].notifier.agent_id == "sonarr"

    escalations = []
    monkeypatch.setattr(
        main_mod,
        "escalate",
        lambda sonarr, state, cfg, findings, instance_name="": escalations.append((instance_name, [f.key for f in findings])) or (
            "Check anime indexer" if findings else None
        ),
    )

    rt = Runtime("sonarr", revision="abcdef1234567890")
    all_findings = main_mod.run_all_cycles(c, runners, rt)
    # Main TV returned [] (down, logged/notified/recorded), Anime returned 1 finding
    assert len(all_findings) == 1 and all_findings[0].key.startswith("health:IndexerStatusCheck")
    assert escalations == [("Anime", [all_findings[0].key])]

    snap = rt.snapshot()
    assert snap["agent"] == "sonarr" and snap["revision"] == "abcdef123456"
    assert snap["lastCycleSecondsAgo"] is not None
    assert [f["instance"] for f in snap["openFindings"]] == ["main-tv", "anime"]
    assert snap["openFindings"][0]["summary"] == "Main TV is unreachable at http://sonarr-main:8989: refused"
    assert secret_1 not in json.dumps(snap) and secret_2 not in json.dumps(snap)
    assert set(snap["instances"]) == {"main-tv", "anime"}
    assert snap["instances"]["main-tv"]["openFindings"][0]["key"] == "sonarr:down"
    assert snap["instances"]["anime"]["openFindings"][0]["key"] == all_findings[0].key

    diag = rt.diagnosis()
    assert diag["diagnosis"] == "Check anime indexer" and diag["secondsAgo"] is not None
    assert diag["instances"]["main-tv"] == {"diagnosis": None, "secondsAgo": None}
    assert diag["instances"]["anime"]["diagnosis"] == "Check anime indexer"
    assert diag["instances"]["anime"]["secondsAgo"] is not None

    # A subsequent record with diagnosis=None preserves prior diagnosis for that instance
    rt.record([], None, instance="anime")
    diag_after = rt.diagnosis()
    assert diag_after["instances"]["anime"]["diagnosis"] == "Check anime indexer"

    # Unhandled crash in one runner must not prevent subsequent runners from executing
    class CrashingClient(HealthyClient):
        def status(self):
            raise RuntimeError("unexpected crash")

    runners[0].sonarr = CrashingClient()
    escalations.clear()
    res_after_crash = main_mod.run_all_cycles(c, runners, rt)
    assert len(res_after_crash) == 1 and escalations == [("Anime", [all_findings[0].key])]

    # Single-instance Runtime.record backwards compatibility (no "instances" key)
    rt_single = Runtime("sonarr")
    rt_single.record([Finding("k", "broken")], "fix it")
    assert "instances" not in rt_single.snapshot()
    assert "instances" not in rt_single.diagnosis()
    assert "instance" not in rt_single.snapshot()["openFindings"][0]


def test_main_once_runs_all_instances_without_logging_secrets(tmp_path, monkeypatch, caplog):
    import logging
    import sys
    from sonarr import __main__ as main_mod

    secret_1 = "SECRET_MAIN_API_KEY_111"
    secret_2 = "SECRET_ANIME_API_KEY_222"
    seen_urls = []

    class StubSonarr(FakeSonarr):
        def __init__(self, url, api_key):
            super().__init__()
            seen_urls.append((url, api_key))

        def status(self):
            return {"version": "4.0"}

        def health(self):
            return []

    monkeypatch.setenv(
        "SONARR_INSTANCES",
        f"Main TV | http://sonarr-main:8989 | {secret_1}; Anime | http://sonarr-anime:8990 | {secret_2}",
    )
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setenv("HEALTH_DIR", str(tmp_path / "health"))
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.delenv("ANNOUNCE_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("AGENT_BUS_TOKEN", raising=False)
    monkeypatch.setattr(main_mod, "Sonarr", StubSonarr)
    monkeypatch.setattr(sys, "argv", ["sonarr", "--once"])

    with caplog.at_level(logging.INFO):
        main_mod.main()

    assert [u for u, _ in seen_urls] == ["http://sonarr-main:8989", "http://sonarr-anime:8990"]
    assert "Starting: 2 instance(s)" in caplog.text
    assert "main-tv=http://sonarr-main:8989" in caplog.text
    assert "anime=http://sonarr-anime:8990" in caplog.text
    assert secret_1 not in caplog.text
    assert secret_2 not in caplog.text


@pytest.mark.parametrize("path", [".github/workflows/deploy.yml", ".public/overlay/.github/workflows/deploy.yml"])
def test_deploy_workflows_render_sonarr_instances(path):
    import pathlib
    import re

    wf_path = pathlib.Path(__file__).resolve().parent.parent / path
    if not wf_path.exists():
        pytest.skip(f"{path} is not present (e.g. in public mirror)")
    wf = wf_path.read_text(encoding="utf-8")
    step = wf.split("- name: Render agent.env", 1)[1].split("- name:", 1)[0]
    env_block, run_block = step.split("run: |", 1)
    given = set(re.findall(r"^\s+([A-Z_]+): \$\{\{ (?:vars|secrets)\.", env_block, re.M))
    written = set(re.findall(r"[A-Z_]+", re.search(r"for v in (.*?); do", run_block, re.S).group(1)))
    assert "SONARR_INSTANCES" in given
    assert "SONARR_INSTANCES" in written
    assert given <= written
    assert "SONARR_INSTANCES=$(printf '%s' \"$SONARR_INSTANCES\" | tr '\\r\\n' ';;')" in run_block
    assert "REPLACE_ME" in run_block and "UNSET" in run_block
    if "sync-public" in wf:
        sync = wf.split("sync-public:", 1)[1]
        assert "SONARR_INSTANCES: ${{ secrets.SONARR_INSTANCES }}" in sync
        assert "SONARR_INSTANCES" in re.search(r"CANARY_VARS: (.*)", sync).group(1).split()
        assert "SONARR_INSTANCES" in re.search(r"CANARY_SPLIT_VARS: (.*)", sync).group(1).split()


def test_public_scan_splits_pipe_and_semicolon_canaries(monkeypatch):
    import importlib.util
    import pathlib

    scan_path = pathlib.Path(__file__).resolve().parent.parent / ".public" / "scan.py"
    if not scan_path.exists():
        pytest.skip(".public/scan.py is not present (e.g. in public mirror)")
    spec = importlib.util.spec_from_file_location("public_scan", scan_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    monkeypatch.setenv("CANARY_VARS", "SONARR_INSTANCES")
    monkeypatch.setenv("CANARY_SPLIT_VARS", "SONARR_INSTANCES")
    monkeypatch.setenv(
        "SONARR_INSTANCES",
        "Sonarr | http://sonarr.internal:8989 | secretkey1234567890;Anime | http://anime.internal:8990 | otherkey1234567890 | Anime",
    )
    vals = {val for name, val in mod.canaries() if name == "SONARR_INSTANCES"}
    assert "http://sonarr.internal:8989" in vals
    assert "http://anime.internal:8990" in vals
    assert "secretkey1234567890" in vals
    assert "otherkey1234567890" in vals
    assert "Sonarr" not in vals
    assert "Anime" not in vals
