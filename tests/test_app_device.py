import time
from datetime import datetime, timezone

import pytest
from synthetic import fix, points

import recorder
import track_cache
import wrapped

DAY = 86400
HOUR = 3600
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


def hours(day_start, *offsets):
    return {day_start // HOUR + o for o in offsets}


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


def test_app_device_wins_its_hours_and_fallback_keeps_the_rest(history):
    d0 = (int(time.time()) // DAY - 5) * DAY
    history["phone"] += points(day_fixes(d0, PHONE_LAT) + day_fixes(d0 + DAY, PHONE_LAT))
    history[APP] += points(day_fixes(d0 + DAY, APP_LAT))

    entry = settled_heatmap()
    assert sum(entry.cells.values()) == 10
    assert lats(entry) == [PHONE_LAT, APP_LAT]
    assert entry.fallback_hours == hours(d0, 1, 2, 3, 4, 5)


def test_fallback_fills_the_hours_of_a_day_the_app_stopped(history):
    # The app records the first two hours, then is killed; OwnTracks keeps
    # going and its later hours stay on the map.
    d0 = (int(time.time()) // DAY - 5) * DAY
    history["phone"] += points(day_fixes(d0, PHONE_LAT))
    history[APP] += points(day_fixes(d0, APP_LAT, count=2))

    entry = settled_heatmap()
    assert sum(entry.cells.values()) == 5
    assert lats(entry) == [PHONE_LAT, APP_LAT]
    assert entry.fallback_hours == hours(d0, 3, 4, 5)


def test_open_entry_rebuilds_when_app_covers_a_folded_hour(history):
    d0 = (int(time.time()) // DAY - 5) * DAY
    history["phone"] += points(day_fixes(d0, PHONE_LAT))
    entry = settled_heatmap()
    assert sum(entry.cells.values()) == 5
    assert entry.fallback_hours == hours(d0, 1, 2, 3, 4, 5)

    # A late upload from the app for hours already folded from the phone:
    # those fixes are counted, so the entry has to start over.
    history[APP] += points(day_fixes(d0, APP_LAT, count=3))
    history[APP].append(points([fix(d0 + DAY + 60, APP_LAT, 0.0)])[0])
    value = settled_heatmap()
    assert lats(value) == [PHONE_LAT, APP_LAT]
    assert sum(value.cells.values()) == 6
    assert value.fallback_hours == hours(d0, 4, 5)


def test_fallback_waits_for_the_hour_to_settle(history):
    # OwnTracks uploads at the top of the hour, the app a few minutes later.
    # Deciding the phone's fix right away would race the app and force a
    # rebuild; it is held until the hour is APP_SETTLE_S past its end.
    h0 = (int(time.time()) // HOUR - 10) * HOUR
    history[APP] += points([fix(h0 - 600, APP_LAT, 0.0)])
    history["phone"] += points([fix(h0 + 20, PHONE_LAT, 0.0)])
    spec = track_cache.Spec("heatmap", "alice", ["phone", APP])
    entry = track_cache.Entry(spec)

    track_cache.update(entry, h0 + 60)
    assert lats(entry) == [APP_LAT]
    assert entry.fallback_through == h0 - HOUR

    history[APP].append(points([fix(h0 + 200, APP_LAT, 0.0)])[0])
    track_cache.update(entry, h0 + 300)
    track_cache.update(entry, h0 + HOUR + track_cache.APP_SETTLE_S)
    assert lats(entry) == [APP_LAT]
    assert sum(entry.cells.values()) == 2
    assert entry.fallback_hours == set()
    assert entry.fallback_through == h0 + HOUR


def test_fallback_hour_without_app_folds_once_settled(history):
    h0 = (int(time.time()) // HOUR - 10) * HOUR
    history[APP] += points([fix(h0 - 600, APP_LAT, 0.0)])
    history["phone"] += points([fix(h0 + 20, PHONE_LAT, 0.0), fix(h0 + 900, PHONE_LAT, 0.0)])
    spec = track_cache.Spec("heatmap", "alice", ["phone", APP])
    entry = track_cache.Entry(spec)

    track_cache.update(entry, h0 + 1000)
    assert lats(entry) == [APP_LAT]
    track_cache.update(entry, h0 + HOUR + track_cache.APP_SETTLE_S)
    assert lats(entry) == [PHONE_LAT, APP_LAT]
    assert sum(entry.cells.values()) == 3
    assert entry.fallback_hours == {h0 // HOUR}


def test_probe_reports_a_settled_fallback_hour(history, monkeypatch):
    # Nothing newer than latest_tst has arrived, but the phone's held fix
    # can now be decided, so the freshness probe must not skip the update.
    now = int(time.time())
    h0 = (now // HOUR - 1) * HOUR
    history["phone"] += points([fix(h0 - 300, PHONE_LAT, 0.0)])
    history[APP] += points([fix(h0 - 100, APP_LAT, 0.0)])
    spec = track_cache.Spec("heatmap", "alice", ["phone", APP])
    entry = track_cache.Entry(spec)
    track_cache.update(entry, h0 - 50)
    assert lats(entry) == [APP_LAT]
    monkeypatch.setattr(track_cache.time, "time", lambda: h0 - 50)
    assert not track_cache._recorder_has_newer(entry)
    monkeypatch.setattr(track_cache.time, "time", lambda: h0 + HOUR + track_cache.APP_SETTLE_S)
    assert track_cache._recorder_has_newer(entry)


def test_closed_range_decides_fallback_immediately(history):
    h0 = (int(time.time()) // HOUR - 3) * HOUR
    history["phone"] += points([fix(h0 + 20, PHONE_LAT, 0.0)])
    history[APP] += points([fix(h0 - 600, APP_LAT, 0.0)])
    spec = track_cache.Spec("heatmap", "alice", ["phone", APP], h0 - HOUR, h0 + HOUR)
    entry = track_cache.Entry(spec)
    track_cache.update(entry, h0 + 60)
    assert lats(entry) == [PHONE_LAT, APP_LAT]
    assert entry.fallback_through is None


def test_wrapped_drops_fallback_points_in_app_hours(history, monkeypatch):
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


def test_wrapped_keeps_fallback_hours_the_app_missed(history, monkeypatch):
    year = 2026
    d0 = int(datetime(year, 6, 1, tzinfo=timezone.utc).timestamp())
    history["phone"] += points(day_fixes(d0, PHONE_LAT))
    history[APP] += points(day_fixes(d0, APP_LAT, count=2))
    seen = {}

    def summarize(streams, *a, **k):
        seen.update({s.name: [p.fix.tst for p in s.pts] for s in streams})
        return {"coverage": {}}, []

    monkeypatch.setattr(wrapped, "summarize", summarize)
    wrapped.compute_personal("alice", ["phone", APP], [], "", year)
    assert seen["phone"] == [d0 + 3 * HOUR, d0 + 4 * HOUR, d0 + 5 * HOUR]
