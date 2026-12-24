"""Thin client for the Sonarr API at /api/v3: Sonarr v4, and v5 (which still serves it, as deprecated)."""

from __future__ import annotations

import time
from typing import Any

import requests


class SonarrError(RuntimeError):
    pass


def _require_int_id(value: Any, name: str) -> int:
    """Validate that an API identifier is a strictly positive int (rejecting bool)."""
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


def _require_bool(value: Any, name: str) -> bool:
    """Validate that a flag is an explicit bool."""
    if type(value) is not bool:
        raise ValueError(f"{name} must be a boolean, got {value!r}")
    return value


class Sonarr:
    def __init__(self, base_url: str, api_key: str, timeout: float = 30.0):
        self.base = base_url.rstrip("/") + "/api/v3"
        self.session = requests.Session()
        self.session.headers.update({"X-Api-Key": api_key, "Accept": "application/json"})
        self.timeout = timeout

    def _req(self, method: str, path: str, **kw: Any) -> Any:
        resp = self.session.request(method, self.base + path, timeout=self.timeout, **kw)
        if resp.status_code >= 400:
            raise SonarrError(f"{method} {path} -> {resp.status_code}: {resp.text[:500]}")
        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            return resp.text

    # --- read ---

    def status(self) -> dict:
        return self._req("GET", "/system/status")

    def health(self) -> list[dict]:
        return self._req("GET", "/health") or []

    def queue(self) -> list[dict]:
        records: list[dict] = []
        page = 1
        while True:
            data = self._req(
                "GET",
                "/queue",
                params={
                    "page": page,
                    "pageSize": 200,
                    "includeUnknownSeriesItems": "true",
                    "includeSeries": "true",
                    "includeEpisode": "true",
                },
            )
            batch = data.get("records", [])
            records.extend(batch)
            if not batch or len(records) >= data.get("totalRecords", 0):
                return records
            page += 1

    def history_page(self, page: int, size: int = 100) -> dict:
        """One page of history, newest first, with the series and episode of each record."""
        return self._req("GET", "/history", params={
            "page": page, "pageSize": size, "sortKey": "id", "sortDirection": "descending",
            "includeSeries": "true", "includeEpisode": "true"}) or {}

    def media_file(self, file_id: int) -> dict:
        """One episode file, with its media info (codecs, audio and subtitle languages)."""
        return self._req("GET", f"/episodefile/{int(file_id)}") or {}

    def quality_ranks(self) -> dict[str, int]:
        """Each quality's place in the app's own order, worst first."""
        found = self._req("GET", "/qualitydefinition") or []
        return {d["quality"]["name"]: int(d["weight"]) for d in found}

    def library(self) -> list[dict]:
        """Every series."""
        return self._req("GET", "/series") or []

    def import_lists(self) -> list[dict]:
        return self._req("GET", "/importlist") or []

    def import_list(self, list_id: int) -> dict:
        list_id = _require_int_id(list_id, "list_id")
        return self._req("GET", f"/importlist/{list_id}")

    def manual_import_candidates(self, download_id: str) -> list[dict]:
        return self._req(
            "GET", "/manualimport", params={"downloadId": download_id, "filterExistingFiles": "true"}
        ) or []

    def grabs(self, download_id: str) -> list[dict]:
        """The grab records of one download, with the series each was for (null once it's deleted)."""
        data = self._req("GET", "/history", params={"downloadId": download_id, "pageSize": 200, "includeSeries": "true", "includeEpisode": "true"}) or {}
        return [r for r in data.get("records") or [] if r.get("eventType") == "grabbed"
                and str(r.get("downloadId") or "").lower() == download_id.lower()]

    def recheck_import(self, file: dict) -> dict:
        """Sonarr's verdict on one file for the series it names, as when picking it by hand. Imports nothing."""
        found = self._req("POST", "/manualimport", json=[{"id": 1, **file}]) or []
        return found[0] if found else {}

    def logs(self, level: str = "error", count: int = 50) -> list[dict]:
        data = self._req(
            "GET",
            "/log",
            params={"page": 1, "pageSize": count, "sortKey": "time", "sortDirection": "descending", "level": level},
        )
        return data.get("records", []) if isinstance(data, dict) else []

    def disk_space(self) -> list[dict]:
        return self._req("GET", "/diskspace") or []

    def download_clients(self) -> list[dict]:
        return self._req("GET", "/downloadclient") or []

    def remote_path_mappings(self) -> list[dict]:
        return self._req("GET", "/remotepathmapping") or []

    def root_folders(self) -> list[dict]:
        return self._req("GET", "/rootfolder") or []

    def test_import_list(self, resource: dict) -> tuple[bool, list[str]]:
        """Run Sonarr's provider test. Returns (ok, failure messages)."""
        resp = self.session.post(self.base + "/importlist/test", json=resource, timeout=self.timeout)
        if resp.status_code < 400:
            return True, []
        try:
            body = resp.json()
            msgs = [e.get("errorMessage", str(e)) for e in body] if isinstance(body, list) else [str(body)]
        except ValueError:
            msgs = [resp.text[:300]]
        return False, msgs

    # --- write ---

    def update_import_list(self, resource: dict, force: bool = True) -> dict:
        if not isinstance(resource, dict):
            raise ValueError("resource must be a dict")
        list_id = _require_int_id(resource.get("id"), "resource['id']")
        force = _require_bool(force, "force")
        return self._req(
            "PUT", f"/importlist/{list_id}", params={"forceSave": str(force).lower()}, json=resource
        )

    def command(self, name: str, **body: Any) -> dict:
        return self._req("POST", "/command", json={"name": name, **body})

    def wait_command(self, command_id: int, timeout: float = 180.0) -> dict:
        command_id = _require_int_id(command_id, "command_id")
        deadline = time.monotonic() + timeout
        while True:
            cmd = self._req("GET", f"/command/{command_id}")
            if cmd.get("status") in {"completed", "failed", "aborted", "cancelled", "orphaned"}:
                return cmd
            if time.monotonic() > deadline:
                return cmd
            time.sleep(3)

    def remove_queue_item(
        self, queue_id: int, *, remove_from_client: bool, blocklist: bool, skip_redownload: bool
    ) -> None:
        queue_id = _require_int_id(queue_id, "queue_id")
        remove_from_client = _require_bool(remove_from_client, "remove_from_client")
        blocklist = _require_bool(blocklist, "blocklist")
        skip_redownload = _require_bool(skip_redownload, "skip_redownload")
        self._req(
            "DELETE",
            f"/queue/{queue_id}",
            params={
                "removeFromClient": str(remove_from_client).lower(),
                "blocklist": str(blocklist).lower(),
                "skipRedownload": str(skip_redownload).lower(),
            },
        )

    def monitor_series(self, series_id: int) -> None:
        """Monitor the series and every season and episode except specials."""
        series_id = _require_int_id(series_id, "series_id")
        self._req("GET", f"/series/{series_id}")  # seasonpass answers a missing series with a vague 500
        self._req("POST", "/seasonpass", json={
            "series": [{"id": series_id, "monitored": True}],
            "monitoringOptions": {"monitor": "all"},
        })

    def search_series(self, series_id: int) -> None:
        self.command("SeriesSearch", seriesId=_require_int_id(series_id, "series_id"))

    def delete_series(self, series_id: int, *, delete_files: bool, add_exclusion: bool) -> None:
        series_id = _require_int_id(series_id, "series_id")
        self._req("DELETE", f"/series/{series_id}", params={
            "deleteFiles": str(_require_bool(delete_files, "delete_files")).lower(),
            "addImportListExclusion": str(_require_bool(add_exclusion, "add_exclusion")).lower(),
        })

    def add_import_list_exclusion(self, tvdb_id: int, title: str) -> dict:
        tvdb_id = _require_int_id(tvdb_id, "tvdb_id")
        return self._req(
            "POST",
            "/importlistexclusion",
            json={"tvdbId": tvdb_id, "title": str(title or "")},
        ) or {}

    def manual_import(self, files: list[dict], import_mode: str = "auto") -> dict:
        return self.command("ManualImport", files=files, importMode=import_mode)


def field_value(resource: dict, name: str) -> Any:
    for f in resource.get("fields", []):
        if f.get("name") == name:
            return f.get("value")
    return None


def set_field(resource: dict, name: str, value: Any) -> None:
    for f in resource.get("fields", []):
        if f.get("name") == name:
            f["value"] = value
            return
    resource.setdefault("fields", []).append({"name": name, "value": value})
