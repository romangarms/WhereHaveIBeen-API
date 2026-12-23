import time
from datetime import datetime, timedelta, timezone

import pytest
from test_sources import APP, DAY, history, hourly, new_entry  # noqa: F401

import point_cache
import recorder
import track_cache


def month_ago(n):
    d = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    for _ in range(n):
        d = (d - timedelta(days=1)).replace(day=1)
    return int(d.timestamp())


@pytest.fixture
def old(history, monkeypatch):  # noqa: F811
    for n in (4, 3, 2):
        history["phone"] += hourly(month_ago(n), 10.0, 5) + hourly(month_ago(n) + 9 * DAY, 10.0, 5)
    history["phone"] += hourly(int(time.time()) - 3 * 3600, 10.0, 5)
    calls = []
    fetch = recorder.fetch_points
    monkeypatch.setattr(recorder, "fetch_points",
                        lambda u, d, a, b: calls.append((d, a, b)) or fetch(u, d, a, b))
    history["calls"] = calls
    monkeypatch.setattr(recorder, "last_fixes", lambda user: [
        {"device": d, "tst": max(p["tst"] for p in history[d])}
        for d in ("phone", APP) if history[d]])
    return history


def build(**k):
    entry = new_entry(**k)
    track_cache.update(entry, time.time())
    return entry


def old_fetches(store):
    """Downloads of the stored months; the margin day before them is always fetched."""
    out = [c for c in store["calls"] if month_ago(4) < c[2].timestamp() - DAY < month_ago(1)]
    store["calls"].clear()
    return out


def test_second_build_reads_finished_months_from_disk(old):
    first = build()
    assert old_fetches(old)
    second = build()
    assert not old_fetches(old)
    assert first.cells == second.cells
    assert sum(first.cells.values()) + len(first.pending) == 35


def test_range_starting_mid_month_uses_the_stored_month(old):
    build()
    old_fetches(old)
    entry = build(from_ts=month_ago(3) + 5 * DAY, to_ts=month_ago(2) + 5 * DAY)
    assert not old_fetches(old)
    assert sum(entry.cells.values()) == 10


def test_expired_and_cleared_months_are_refetched(old, monkeypatch):
    build()
    old_fetches(old)
    point_cache.clear(track_cache._user_dir("alice"))
    build()
    assert old_fetches(old)
    monkeypatch.setattr(track_cache, "CLOSED_TTL_SECONDS", 0)
    build()
    assert old_fetches(old)


def test_backlog_of_a_lagging_device_is_not_hidden(old):
    old[APP] += hourly(month_ago(3), 20.0, 8)
    before = build()
    old[APP] += hourly(month_ago(3) + 9 * DAY, 20.0, 8)
    after = build()
    assert sum(after.cells.values()) == sum(before.cells.values()) + 3


def test_unknown_newest_fix_bypasses_the_cache(old, monkeypatch):
    monkeypatch.setattr(recorder, "last_fixes", lambda user: [])
    build()
    old_fetches(old)
    build()
    assert old_fetches(old)


def test_refresh_clears_stored_months(old):
    build()
    old_fetches(old)
    spec = track_cache.Spec("heatmap", "alice", ["phone", APP], month_ago(3), month_ago(2))
    assert track_cache.get_or_compute(spec, refresh=True)[0] == "ok"
    assert old_fetches(old)
