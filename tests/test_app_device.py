import time
from datetime import datetime, timezone

import pytest
from synthetic import fix, points

import recorder
import track_cache
import wrapped

DAY = 86400
APP = "whib-iphone"
PHONE_LAT, APP_LAT = 10.0, 20.0


def day_fixes(day_start, lat, count=5):
    return [fix(day_start + 3600 * (i + 1), lat, 0.0) for i in range(count)]


@pytest.fixture
def history(monkeypatch, tmp_path):
    """devices -> recorder points; tests append to the lists."""
    store = {"phone": [], APP: []}
    monkeypatch.setattr(track_cache, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(track_cache, "_entries", {})
    monkeypatch.setattr(track_cache, "_indexes", {})
    monkeypatch.setattr(track_cache, "MIN_REFRESH_SECONDS", 0)

    def list_rec_months(user, device):
        return sorted({(d.year, d.month) for d in (
            datetime.fromtimestamp(p["tst"], timezone.utc) for p in store[device])})

    def fetch_points(user, device, a, b):
        return [p for p in store[device] if a.timestamp() <= p["tst"] <= b.timestamp()]

    def last_fixes(user):
        return [{"device": d, "tst": pts[-1]["tst"]} for d, pts in store.items() if pts]

    monkeypatch.setattr(recorder, "list_rec_months", list_rec_months)
    monkeypatch.setattr(recorder, "fetch_points", fetch_points)
    monkeypatch.setattr(recorder, "last_fixes", last_fixes)
    return store


def lats(entry):
    return sorted({round(gy * track_cache.track.HEATMAP_CELL_DEG) for _, gy in entry.cells})


def settled_heatmap():
    spec = track_cache.Spec("heatmap", "alice", ["phone", APP])
    for _ in range(200):
        status, value = track_cache.get_or_compute(spec)
        if status != "computing":
            assert status == "ok", value
            return value
        time.sleep(0.02)
    raise AssertionError("compute never settled")


def test_app_device_sorts_first():
    assert recorder.app_devices_first(["ipad", "Whib-phone", "phone"]) == ["Whib-phone", "ipad", "phone"]


def test_app_device_wins_its_days_and_fallback_keeps_the_rest(history):
    d0 = (int(time.time()) // DAY - 5) * DAY
    history["phone"] += points(day_fixes(d0, PHONE_LAT) + day_fixes(d0 + DAY, PHONE_LAT))
    history[APP] += points(day_fixes(d0 + DAY, APP_LAT))

    entry = settled_heatmap()
    assert sum(entry.cells.values()) == 10
    assert lats(entry) == [PHONE_LAT, APP_LAT]
    assert entry.fallback_buckets == {d0 // DAY}


def test_open_entry_rebuilds_when_app_covers_a_folded_day(history):
    d0 = (int(time.time()) // DAY - 5) * DAY
    history["phone"] += points(day_fixes(d0, PHONE_LAT))
    entry = settled_heatmap()
    assert sum(entry.cells.values()) == 5
    assert entry.fallback_buckets == {d0 // DAY}

    # A late upload from the app for that same day: the phone's fixes there
    # are already counted, so the entry has to start over.
    history[APP] += points(day_fixes(d0, APP_LAT, count=3))
    history[APP].append(points([fix(d0 + DAY + 60, APP_LAT, 0.0)])[0])
    value = settled_heatmap()
    assert lats(value) == [APP_LAT]
    assert sum(value.cells.values()) == 4
    assert value.fallback_buckets == set()


def test_wrapped_drops_fallback_points_on_app_days(history, monkeypatch):
    year = 2026
    d0 = int(datetime(year, 6, 1, tzinfo=timezone.utc).timestamp())
    history["phone"] += points(day_fixes(d0, PHONE_LAT) + day_fixes(d0 + DAY, PHONE_LAT))
    history[APP] += points(day_fixes(d0 + DAY, APP_LAT))
    seen = {}

    def summarize(streams, *a, **k):
        seen.update({s.name: [p.fix.lat for p in s.pts] for s in streams})
        return {"coverage": {}}, []

    monkeypatch.setattr(wrapped, "summarize", summarize)
    wrapped.compute_personal("alice", ["phone", APP], [], "", year)
    assert seen["phone"] == [PHONE_LAT] * 5
    assert seen[APP] == [APP_LAT] * 5
