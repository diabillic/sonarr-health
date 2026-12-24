"""Queue remediation: orphaned downloads, blocked imports, stuck failures, stalled downloads.

Queue records are grouped by downloadId, because a season pack shows up as one
record per episode but is a single download to act on.
"""

from __future__ import annotations

import logging
from datetime import datetime

from .config import Config
from .findings import Finding
from .sonarr import Sonarr, SonarrError
from .state import State

log = logging.getLogger(__name__)

STALL_STATUSES = {"downloading", "warning"}

# Permanent rejections that mean the release is simply not wanted, so removing and
# blocklisting it is safe. Anything else (parse/mapping failures) goes to escalation.
DISCARDABLE_REJECTIONS = (
    "not an upgrade",
    "not a custom format upgrade",
    "not a quality revision upgrade",
    "not wanted in profile",
    "sample",
    "already imported",
)

# Sonarr can't reach the download's files (deleted or moved): the item never clears on its own.
MISSING_PATH = "does not exist or is not accessible"

# Download finished with no video files Sonarr can import (empty folder, unextracted, or junk/sample only).
NO_ELIGIBLE_FILES = "no files found are eligible for import"

# Episode metadata is still TBA/TBD, so Sonarr delays import until the title updates upstream.
TBA_TITLE_MARKERS = (
    "episode has a tba title",
    "episode title is tba",
    "episode title required",
    "episode has a tbd title",
    "episode title is tbd",
)


def _messages(rec: dict) -> list[str]:
    out = [f"{m.get('title', '')}: {', '.join(m.get('messages') or [])}".strip(": ") for m in rec.get("statusMessages") or []]
    if rec.get("errorMessage"):
        out.append(rec["errorMessage"])
    return out


def _is_tba_message(text: str) -> bool:
    low = text.lower()
    return any(marker in low for marker in TBA_TITLE_MARKERS)


def _series_ids(records: list[dict]) -> list[int]:
    ids: set[int] = set()
    for r in records:
        sid = r.get("seriesId")
        if sid is None and isinstance(r.get("series"), dict):
            sid = r["series"].get("id")
        if type(sid) is int and sid > 0:
            ids.add(sid)
    return sorted(ids)


class QueueChecker:
    def __init__(self, sonarr: Sonarr, state: State, cfg: Config, health: list[dict], now: datetime):
        self.sonarr, self.state, self.cfg, self.health = sonarr, state, cfg, health
        self.now = now.timestamp()
        self.refresh_sent = False
        self.refreshed_series: set[int] = set()
        self._tba_needs_download_refresh = False
        self._tba_active: set[str] = set()

    def run(self) -> list[Finding]:
        groups: dict[str, list[dict]] = {}
        for rec in self.sonarr.queue():
            groups.setdefault(rec.get("downloadId") or f"queue-{rec['id']}", []).append(rec)

        live = set(groups)
        self.state.prune("progress", "", live)
        self.state.prune("first_seen", "dl:", live)
        self.state.prune("attempts", "dl:", live)

        findings: list[Finding] = []
        stalled: list[tuple[str, dict]] = []
        orphans: list[tuple[str, dict]] = []
        for dl_id, recs in groups.items():
            rec = recs[0]
            tstate = rec.get("trackedDownloadState")
            files = [] if _series_ids(recs) else self._unmatched(dl_id)
            grabs = [g for g in self.sonarr.grabs(dl_id) if (g.get("series") or {}).get("id")] if files else []
            if files and not grabs:
                orphans.append((dl_id, rec))
                continue
            self.state["first_seen"].pop(f"dl:{dl_id}|orphan", None)
            if files and tstate in ("importBlocked", "importPending"):
                f = self._lost_match(dl_id, recs, files, grabs)
                if f:
                    findings.append(f)
                continue
            all_msgs = [m.lower() for r in recs for m in _messages(r)]
            has_no_eligible = any(NO_ELIGIBLE_FILES in m for m in all_msgs)
            has_tba = tstate in ("importBlocked", "importPending") and any(_is_tba_message(m) for m in all_msgs)
            if not has_no_eligible:
                self.state["first_seen"].pop(f"dl:{dl_id}|no_eligible", None)
            if any(MISSING_PATH in m for m in all_msgs):
                f = self._missing_path(dl_id, rec)
                if f:
                    findings.append(f)
            elif self.cfg.no_eligible_files_hours > 0 and has_no_eligible:
                f = self._no_eligible_files(dl_id, rec)
                if f:
                    findings.append(f)
            elif self.cfg.tba_refresh_minutes > 0 and has_tba:
                f = self._tba_title(dl_id, recs)
                if f:
                    findings.append(f)
            elif tstate == "importBlocked":
                f = self._blocked(dl_id, recs)
                if f:
                    findings.append(f)
            elif tstate in ("importPending", "importing"):
                f = self._pending(dl_id, rec, tstate)
                if f:
                    findings.append(f)
            elif tstate == "failedPending":
                f = self._failed_pending(dl_id, rec)
                if f:
                    findings.append(f)
            elif rec.get("status") in STALL_STATUSES and self._is_stalled(dl_id, rec):
                stalled.append((dl_id, rec))
            elif rec.get("status") == "downloadClientUnavailable":
                pass  # reported via health (DownloadClientStatusCheck)

        for dl_id in live - self._tba_active:
            self.state["first_seen"].pop(f"dl:{dl_id}|tba", None)
            self.state["attempts"].pop(f"dl:{dl_id}|tba_refresh", None)

        if self._tba_needs_download_refresh and not self.cfg.dry_run:
            self.sonarr.command("RefreshMonitoredDownloads")
            self.refresh_sent = True

        findings.extend(self._handle_orphans(orphans))
        findings.extend(self._handle_stalled(stalled))
        return findings

    # --- orphaned downloads (series no longer in Sonarr) ---

    def _unmatched(self, dl_id: str) -> list[dict]:
        """The download's finished files, if none of them maps to a series in the library; else none.

        A queue item can lack a series just because its release name didn't match; manual import still
        maps those, so they are handled (imported) as usual. Unfinished downloads have no candidates.
        """
        candidates = self.sonarr.manual_import_candidates(dl_id)
        return [] if any(c.get("series") for c in candidates) else candidates

    def _lost_match(self, dl_id: str, recs: list[dict], files: list[dict], grabs: list[dict]) -> Finding | None:
        """A download whose series is in the library, though Sonarr no longer matches it by name: a grab under
        another title is matched by ID until a series refresh drops that. Import it as what it was grabbed for
        when that's plain (one file, one episode), else ask. Never remove it as an orphan."""
        series = grabs[0]["series"]
        episode_ids = sorted({g["episodeId"] for g in grabs if g.get("episodeId")})
        if len(files) == 1 and len(episode_ids) == 1:
            file = {**files[0], "series": series, "episodes": [{"id": episode_ids[0]}]}
            try:
                verdict = self.sonarr.recheck_import(_import_file(file, dl_id))
            except SonarrError as exc:
                log.warning("Couldn't recheck '%s': %s", recs[0].get("title", dl_id), exc)
            else:
                if verdict:  # no verdict isn't a yes
                    return self._blocked(dl_id, recs, [{**file, "rejections": verdict.get("rejections") or []}])
        rec = recs[0]
        return Finding(
            f"dl:{dl_id}",
            f"'{rec.get('title', dl_id)}' was grabbed for '{series.get('title')}', which is in Sonarr, but Sonarr no longer "
            f"matches it and its {len(files)} file(s) need importing by hand. Nothing was removed.",
            escalate=True,
            details={"downloadId": dl_id, "queueId": rec["id"], "seriesId": series["id"], "episodeIds": episode_ids,
                     "files": [c.get("relativePath") or c.get("path") for c in files[:20]]},
        )

    def _handle_orphans(self, orphans: list[tuple[str, dict]]) -> list[Finding]:
        due = [
            (dl_id, rec) for dl_id, rec in orphans
            if (self.now - self.state.first_seen(f"dl:{dl_id}|orphan", self.now)) / 60 >= self.cfg.orphan_minutes
        ]
        if not due:
            return []
        if len(due) > self.cfg.max_orphans_per_cycle:
            # Many at once suggests Sonarr's library or its mapping is broken, not real orphans.
            return [Finding(
                "queue:mass-orphan",
                f"{len(due)} download(s) have had no series in Sonarr for {self.cfg.orphan_minutes}+ min. "
                "That many at once looks like a Sonarr problem, so nothing was removed.",
                severity="error",
                escalate=True,
                details={"titles": [r.get("title") for _, r in due][:20]},
            )]
        return [
            self._remove(dl_id, rec, blocklist=False, redownload=False,
                         why=f"its series is not in Sonarr (orphaned for {self.cfg.orphan_minutes}+ min)")
            for dl_id, rec in due
        ]

    # --- import blocked ---

    def _blocked(self, dl_id: str, recs: list[dict], candidates: list[dict] | None = None) -> Finding | None:
        rec = recs[0]
        title = rec.get("title", dl_id)
        key = f"dl:{dl_id}"
        msgs = _messages(rec)
        attempt_key = f"dl:{dl_id}|import"
        if attempt_key in self.state["attempts"]:
            return Finding(
                key, f"'{title}' is still import-blocked after an automatic import attempt.",
                escalate=True, details={"downloadId": dl_id, "queueId": rec["id"], "messages": msgs},
            )

        if candidates is None:
            candidates = self.sonarr.manual_import_candidates(dl_id)
        if not candidates:
            return Finding(
                key,
                f"'{title}' is import-blocked and Sonarr sees no importable files "
                "(often a remote path mapping or permissions problem).",
                escalate=True,
                details={"downloadId": dl_id, "queueId": rec["id"], "outputPath": rec.get("outputPath"), "messages": msgs},
            )

        importable = [c for c in candidates if c.get("series") and c.get("episodes") and not c.get("rejections")]
        rejected = [c for c in candidates if c.get("rejections")]

        if importable:
            note = f" ({len(rejected)} rejected file(s) left behind)" if rejected else ""
            if self.cfg.dry_run:
                return Finding(key, f"[dry run] Would manually import {len(importable)} file(s) for '{title}'{note}.", "info", resolved=True)
            self.sonarr.manual_import([_import_file(c, dl_id) for c in importable])
            self.state.mark("attempts", attempt_key, self.now)
            return Finding(key, f"Triggered manual import of {len(importable)} file(s) for '{title}'{note}.", "info", resolved=True)

        reasons = sorted({r.get("reason", "") for c in rejected for r in c["rejections"]})
        if (
            self.cfg.tba_refresh_minutes > 0
            and rejected
            and len(rejected) == len(candidates)
            and reasons
            and all(_is_tba_message(reason) for reason in reasons)
        ):
            return self._tba_title(dl_id, recs, extra_series_ids=_series_ids(candidates))

        discardable = (
            len(rejected) == len(candidates)
            and all(r.get("type") == "permanent" for c in rejected for r in c["rejections"])
            and all(any(d in reason.lower() for d in DISCARDABLE_REJECTIONS) for reason in reasons)
        )
        if discardable and self.cfg.remove_rejected:
            return self._remove(dl_id, rec, blocklist=True, redownload=False, why=f"every file rejected ({'; '.join(reasons)})")

        return Finding(
            key, f"'{title}' is import-blocked and needs a decision: {'; '.join(reasons) or '; '.join(msgs)}",
            escalate=True,
            details={
                "downloadId": dl_id,
                "queueId": rec["id"],
                "messages": msgs,
                "candidates": [
                    {
                        "path": c.get("relativePath") or c.get("path"),
                        "series": (c.get("series") or {}).get("title"),
                        "episodes": len(c.get("episodes") or []),
                        "rejections": c.get("rejections"),
                    }
                    for c in candidates[:20]
                ],
            },
        )

    # --- TBA episode title ---

    def _tba_title(self, dl_id: str, recs: list[dict], extra_series_ids: list[int] | None = None) -> Finding | None:
        self._tba_active.add(dl_id)
        rec = recs[0]
        title = rec.get("title", dl_id)
        key = f"dl:{dl_id}"
        first_ts = self.state.first_seen(f"dl:{dl_id}|tba", self.now)
        age_hours = (self.now - first_ts) / 3600
        refresh_key = f"dl:{dl_id}|tba_refresh"
        series_ids = sorted(set(_series_ids(recs)) | set(extra_series_ids or ()))
        first_refresh = refresh_key not in self.state["attempts"]
        due = not self.state.within("attempts", refresh_key, self.cfg.tba_refresh_minutes / 60, self.now)
        overdue = self.cfg.tba_escalate_hours > 0 and age_hours >= self.cfg.tba_escalate_hours

        if due:
            if self.cfg.dry_run:
                if overdue:
                    return Finding(
                        key,
                        f"'{title}' has been waiting on a TBA episode title for {age_hours:.1f} h.",
                        escalate=True,
                        details={"downloadId": dl_id, "queueId": rec["id"], "seriesIds": series_ids, "messages": _messages(rec)},
                    )
                return Finding(
                    key,
                    f"[dry run] Would refresh series metadata for '{title}' (episode title is TBA; rechecking every {self.cfg.tba_refresh_minutes} min).",
                    "info",
                    resolved=True,
                )

            for sid in series_ids:
                if sid not in self.refreshed_series:
                    cmd = self.sonarr.command("RefreshSeries", seriesId=sid)
                    if isinstance(cmd, dict) and type(cmd.get("id")) is int and cmd["id"] > 0:
                        self.sonarr.wait_command(cmd["id"], timeout=60.0)
                    self.refreshed_series.add(sid)
            self._tba_needs_download_refresh = True
            self.state.mark("attempts", refresh_key, self.now)
            if first_refresh and not overdue:
                return Finding(
                    key,
                    f"Refreshed series metadata for '{title}' (episode title is TBA; rechecking every {self.cfg.tba_refresh_minutes} min).",
                    "info",
                    resolved=True,
                )
            log.info("Refreshed series metadata for '%s' (still TBA after %.1f h)", title, age_hours)

        if overdue:
            return Finding(
                key,
                f"'{title}' has been waiting on a TBA episode title for {age_hours:.1f} h despite periodic metadata refreshes.",
                escalate=True,
                details={"downloadId": dl_id, "queueId": rec["id"], "seriesIds": series_ids, "messages": _messages(rec)},
            )
        return None

    # --- import pending / importing ---

    def _pending(self, dl_id: str, rec: dict, tstate: str) -> Finding | None:
        age_min = (self.now - self.state.first_seen(f"dl:{dl_id}|{tstate}", self.now)) / 60
        if age_min < self.cfg.import_pending_minutes:
            return None
        title = rec.get("title", dl_id)
        nudge_key = f"dl:{dl_id}|nudge"
        if nudge_key not in self.state["attempts"]:
            self.state.mark("attempts", nudge_key, self.now)
            if not self.cfg.dry_run and not self.refresh_sent:
                self.sonarr.command("RefreshMonitoredDownloads")
                self.refresh_sent = True
            prefix = "[dry run] Would refresh" if self.cfg.dry_run else "Refreshed"
            return Finding(f"dl:{dl_id}", f"{prefix} monitored downloads: '{title}' has been {tstate} for {age_min:.0f} min.", "info", resolved=True)
        if age_min >= 3 * self.cfg.import_pending_minutes:
            return Finding(
                f"dl:{dl_id}", f"'{title}' has been {tstate} for {age_min:.0f} min despite a refresh.",
                escalate=True, details={"downloadId": dl_id, "queueId": rec["id"], "messages": _messages(rec)},
            )
        return None

    # --- failed pending ---

    def _failed_pending(self, dl_id: str, rec: dict) -> Finding | None:
        age_min = (self.now - self.state.first_seen(f"dl:{dl_id}|failedPending", self.now)) / 60
        if age_min < self.cfg.failed_pending_minutes:
            return None
        return self._remove(dl_id, rec, blocklist=True, redownload=True, why=f"failed in download client ({'; '.join(_messages(rec)) or 'no detail'})")

    # --- files gone ---

    def _missing_path(self, dl_id: str, rec: dict) -> Finding | None:
        age_min = (self.now - self.state.first_seen(f"dl:{dl_id}|missing", self.now)) / 60
        if age_min < self.cfg.import_pending_minutes:
            return None  # give a share that dropped out briefly time to come back
        # Queue only: the client keeps the job, in case the path is a mapping problem.
        return self._remove(dl_id, rec, blocklist=False, redownload=False, client=False,
                            why=f"path does not exist or is not accessible for {age_min:.0f} min")

    # --- no files eligible for import ---

    def _no_eligible_files(self, dl_id: str, rec: dict) -> Finding | None:
        age_hours = (self.now - self.state.first_seen(f"dl:{dl_id}|no_eligible", self.now)) / 3600
        if age_hours < self.cfg.no_eligible_files_hours:
            return None
        return self._remove(
            dl_id,
            rec,
            blocklist=True,
            redownload=True,
            why=f"no files eligible for import for {age_hours:.1f} h",
        )

    # --- stalled downloads ---

    def _is_stalled(self, dl_id: str, rec: dict) -> bool:
        sizeleft = rec.get("sizeleft") or 0
        prog = self.state["progress"].get(dl_id)
        if prog is None or sizeleft < prog["sizeleft"]:
            self.state["progress"][dl_id] = {"sizeleft": sizeleft, "since": self.now}
            return False
        return (self.now - prog["since"]) / 60 >= self.cfg.stall_minutes

    def _handle_stalled(self, stalled: list[tuple[str, dict]]) -> list[Finding]:
        if not stalled:
            return []
        client_trouble = [
            h for h in self.health
            if h.get("source", "").startswith("DownloadClient") and h.get("type") in ("warning", "error")
        ]
        if len(stalled) >= self.cfg.mass_stall_threshold or client_trouble:
            # Many stalls at once means SABnzbd itself is paused/broken; blocklisting would destroy good releases.
            return [Finding(
                "queue:mass-stall",
                f"{len(stalled)} download(s) have made no progress for {self.cfg.stall_minutes}+ min. "
                "Looks like a download client problem (SABnzbd paused, disk full, news server down), "
                "so nothing was blocklisted.",
                severity="error",
                escalate=True,
                details={"titles": [r.get("title") for _, r in stalled][:20], "client_health": client_trouble},
            )]
        return [
            self._remove(dl_id, rec, blocklist=True, redownload=True, why=f"no progress for {self.cfg.stall_minutes}+ min")
            for dl_id, rec in stalled
        ]

    # --- shared ---

    def _remove(self, dl_id: str, rec: dict, *, blocklist: bool, redownload: bool, why: str, client: bool = True) -> Finding:
        title = rec.get("title", dl_id)
        verb = "blocklisted and re-searched" if redownload else ("removed and blocklisted" if blocklist else "removed")
        if not client:
            verb = "removed from the Sonarr queue"
        if self.cfg.dry_run:
            return Finding(f"dl:{dl_id}", f"[dry run] '{title}' would be {verb}: {why}.", "info", resolved=True)
        self.sonarr.remove_queue_item(rec["id"], remove_from_client=client, blocklist=blocklist, skip_redownload=not redownload)
        self.state["progress"].pop(dl_id, None)
        return Finding(f"dl:{dl_id}", f"'{title}' {verb}: {why}.", "info", resolved=True)


def _import_file(c: dict, dl_id: str) -> dict:
    return {
        "path": c["path"],
        "folderName": c.get("folderName"),
        "seriesId": c["series"]["id"],
        "episodeIds": [e["id"] for e in c["episodes"]],
        "episodeFileId": c.get("episodeFileId"),
        "quality": c.get("quality"),
        "languages": c.get("languages"),
        "releaseGroup": c.get("releaseGroup"),
        "indexerFlags": c.get("indexerFlags", 0),
        "releaseType": c.get("releaseType", "unknown"),
        "downloadId": c.get("downloadId") or dl_id,
    }


def check_queue(sonarr: Sonarr, state: State, cfg: Config, health: list[dict], now: datetime) -> list[Finding]:
    return QueueChecker(sonarr, state, cfg, health, now).run()
