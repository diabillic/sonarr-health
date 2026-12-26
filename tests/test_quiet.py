from datetime import datetime

import pytest

from sonarr import quiet


def at(h, m):
    return datetime(2026, 12, 26, h, m)


def test_window_edges():
    spans = quiet.windows("05:00-05:30")
    assert [quiet.active(spans, at(*t)) for t in ((4, 59), (5, 0), (5, 29), (5, 30))] == [False, True, True, False]


def test_window_over_midnight():
    spans = quiet.windows("23:50-00:20, 05:00-05:30")
    assert quiet.active(spans, at(23, 55)) and quiet.active(spans, at(0, 19)) and quiet.active(spans, at(5, 1))
    assert not quiet.active(spans, at(0, 20))


def test_unset_is_never_quiet(monkeypatch):
    monkeypatch.delenv("QUIET_WINDOWS", raising=False)
    assert quiet.windows() == [] and not quiet.active(quiet.windows(), at(5, 1))


def test_bad_value_stops_startup():
    with pytest.raises(SystemExit):
        quiet.windows("5-5:30")


def test_cycle_is_skipped_in_a_window(monkeypatch):
    from sonarr import __main__ as main

    calls = []
    monkeypatch.setattr(main, "run_cycle", lambda *a, **k: calls.append(1) or [])
    runner = type("R", (), dict(sonarr=None, state=None, notifier=None, instance=None))()
    monkeypatch.setattr(main.quiet, "active", lambda spans: True)
    assert main.run_all_cycles(None, [runner]) == [] and calls == []
    monkeypatch.setattr(main.quiet, "active", lambda spans: False)
    main.run_all_cycles(None, [runner])
    assert calls == [1]
