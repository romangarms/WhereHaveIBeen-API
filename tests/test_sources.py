import time
from datetime import datetime, timezone

import pytest
from synthetic import KM_LAT, fix, points

import aggregate
import recorder
import track_cache
import wrapped

DAY = 86400
HOUR = 3600
APP = "whib-iphone"
PHONE_LAT, APP_LAT = 10.0, 20.0


def hourly(h0, lat, count, step=60, acc=10.0):
    """count fixes inside the hour starting at h0."""
    return points([fix(h0 + step * (i + 1), lat, 0.0, acc=acc) for i in range(count)])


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
        return [{"device": d, "tst": max(p["tst"] for p in pts)} for d, pts in store.items() if pts]

    monkeypatch.setattr(recorder, "list_rec_months", list_rec_months)
    monkeypatch.setattr(recorder, "fetch_points", fetch_points)
    monkeypatch.setattr(recorder, "last_fixes", last_fixes)
    return store


def new_entry(kind="heatmap", from_ts=None, to_ts=None):
    return track_cache.Entry(track_cache.Spec(kind, "alice", ["phone", APP], from_ts, to_ts, 500))


def counts(entry):
    """{latitude: fixes} as served."""
    out = {}
    for _, gy, n in track_cache.payload(entry)["cells"]:
        lat = round(gy * track_cache.track.HEATMAP_CELL_DEG)
        out[lat] = out.get(lat, 0) + n
    return out


def settled(kind="heatmap"):
    spec = track_cache.Spec(kind, "alice", ["phone", APP], buffer_m=500)
    for _ in range(200):
        status, value = track_cache.get_or_compute(spec)
        if status != "computing":
            assert status == "ok", value
            return value
        time.sleep(0.02)
    raise AssertionError("compute never settled")


def past_hour(hours_ago):
    return (int(time.time()) // HOUR - hours_ago) * HOUR


@pytest.mark.parametrize("phone,app,expected", [
    (10, 3, {PHONE_LAT: 10}),
    (3, 10, {APP_LAT: 10}),
    (5, 5, {APP_LAT: 5}),
    (0, 1, {APP_LAT: 1}),
    (1, 0, {PHONE_LAT: 1}),
])
def test_device_with_more_fixes_wins_the_hour(history, phone, app, expected):
    h0 = past_hour(50)
    history["phone"] += hourly(h0, PHONE_LAT, phone)
    history[APP] += hourly(h0, APP_LAT, app)
    assert counts(settled()) == expected


def test_inaccurate_and_repeated_fixes_do_not_count():
    good = hourly(0, PHONE_LAT, 3)
    bad = hourly(0, APP_LAT, 9, acc=500.0)
    repeated = hourly(0, APP_LAT, 1) * 9

    def pick(other):
        merged = recorder.merge_sources({"phone": good, APP: other}, lambda p: p["tst"],
                                        lambda p: p["acc"] < 100)
        return {p["lat"] for p in merged}

    assert pick(bad) == {PHONE_LAT}
    assert pick(repeated) == {PHONE_LAT}


def test_other_device_fills_the_hours_one_goes_dark(history):
    h0 = past_hour(60)
    for h in range(20):
        history["phone"] += hourly(h0 + h * HOUR, PHONE_LAT, 4)
        if not 3 <= h < 15:
            history[APP] += hourly(h0 + h * HOUR, APP_LAT, 10)
    assert counts(settled()) == {PHONE_LAT: 12 * 4, APP_LAT: 8 * 10}


def test_track_follows_the_other_device_through_a_dark_stretch(history):
    # An L-shaped drive the app records only the ends of: OwnTracks' corner is
    # drawn, with no straight line across it and no distance counted twice.
    h0 = past_hour(60)
    leg = [fix(h0 + i * 360, i * KM_LAT, 0.0, vel=10) for i in range(30)]
    leg += [fix(h0 + (30 + i) * 360, 29 * KM_LAT, (i + 1) * KM_LAT, vel=10) for i in range(30)]
    history["phone"] += points(leg)
    history[APP] += points([f for f in leg if not HOUR <= f.tst - h0 < 5 * HOUR])
    stats = track_cache.payload(settled("track"))["stats"]["driving"]
    assert stats["distance_km"] == pytest.approx(59, abs=0.3)


def test_current_hour_shows_right_away_and_can_still_change_hands(history):
    h0 = past_hour(10)
    history["phone"] += hourly(h0, PHONE_LAT, 3)
    entry = new_entry()
    track_cache.update(entry, h0 + 1000)
    assert counts(entry) == {PHONE_LAT: 3}
    assert not entry.sources and len(entry.pending) == 3

    history[APP] += hourly(h0, APP_LAT, 8)
    track_cache.update(entry, h0 + 1100)
    assert counts(entry) == {APP_LAT: 8}

    track_cache.update(entry, h0 + HOUR + track_cache.SETTLE_S)
    assert counts(entry) == {APP_LAT: 8}
    assert list(entry.sources) == [h0 // HOUR] and not entry.pending


def test_pending_fixes_survive_the_disk_round_trip(history):
    h0 = past_hour(10)
    history["phone"] += hourly(h0, PHONE_LAT, 3)
    entry = new_entry("track")
    track_cache.update(entry, h0 + 1000)
    restored = track_cache.Entry.from_disk(entry.spec, entry.to_disk())
    assert track_cache.payload(restored) == track_cache.payload(entry)


def test_incremental_updates_match_one_pass(history):
    h0 = past_hour(40)
    for h in range(12):
        history["phone"] += hourly(h0 + h * HOUR, h * KM_LAT, 3 + h % 3)
        history[APP] += hourly(h0 + h * HOUR, h * KM_LAT + 0.001, 4)
    full = {d: list(p) for d, p in history.items()}
    step = new_entry("track")
    for now in range(h0 + 1800, h0 + 15 * HOUR, 2400):
        for d in history:
            history[d][:] = [p for p in full[d] if p["tst"] <= now]
        track_cache.update(step, now)
    once = new_entry("track")
    track_cache.update(once, h0 + 15 * HOUR)
    assert step.sources == once.sources
    a, b = (track_cache.payload(e)["stats"]["driving"] for e in (step, once))
    assert a["distance_km"] == b["distance_km"]
    assert a["area_km2"] == pytest.approx(b["area_km2"], rel=0.01)


def test_late_backlog_that_wins_a_decided_hour_rebuilds(history):
    h0 = past_hour(200)
    for h in range(100):
        history["phone"] += hourly(h0 + h * HOUR, PHONE_LAT, 2)
    history[APP] += hourly(h0, APP_LAT, 5)
    before = settled()
    etag = track_cache.etag(before)
    assert counts(before) == {PHONE_LAT: 198, APP_LAT: 5}

    # The app was offline for days and uploads everything at once. Its newest
    # fix is still older than the phone's.
    for h in range(1, 90):
        history[APP] += hourly(h0 + h * HOUR, APP_LAT, 5)
    after = settled()
    assert counts(after) == {PHONE_LAT: 20, APP_LAT: 450}
    assert track_cache.etag(after) != etag


def test_late_upload_that_loses_its_hour_keeps_the_entry(history):
    h0 = past_hour(50)
    history["phone"] += hourly(h0, PHONE_LAT, 5)
    entry = settled()
    history[APP] += hourly(h0, APP_LAT, 2)
    again = settled()
    assert again.created_at == entry.created_at
    assert counts(again) == {PHONE_LAT: 5}
    assert not track_cache._recorder_has_newer(again)


def test_failed_update_is_retried(history, monkeypatch):
    h0 = past_hour(50)
    history["phone"] += hourly(h0, PHONE_LAT, 5)
    entry = settled()
    history["phone"] += hourly(h0 + HOUR, PHONE_LAT, 5)
    history[APP] += hourly(h0 + HOUR, APP_LAT, 9)
    fetch = recorder.fetch_points

    def flaky(user, device, a, b):
        if device == APP:
            raise recorder.RecorderError("down")
        return fetch(user, device, a, b)

    monkeypatch.setattr(recorder, "fetch_points", flaky)
    with pytest.raises(recorder.RecorderError):
        track_cache.update(entry, time.time())
    assert track_cache._recorder_has_newer(entry)
    monkeypatch.setattr(recorder, "fetch_points", fetch)
    assert counts(settled()) == {PHONE_LAT: 5, APP_LAT: 9}


def test_probe_ignores_a_device_silent_since_before_the_range(history):
    h0 = past_hour(50)
    history["phone"] += hourly(h0 - 30 * DAY, PHONE_LAT, 5)
    history[APP] += hourly(h0, APP_LAT, 5)
    entry = new_entry(from_ts=h0 - DAY)
    track_cache.update(entry, time.time())
    assert not track_cache._recorder_has_newer(entry)


def test_closed_range_decides_immediately(history):
    h0 = past_hour(3)
    history["phone"] += hourly(h0, PHONE_LAT, 5)
    history[APP] += hourly(h0 - HOUR, APP_LAT, 5)
    entry = new_entry(from_ts=h0 - HOUR, to_ts=h0 + HOUR)
    track_cache.update(entry, h0 + HOUR)
    assert counts(entry) == {PHONE_LAT: 5, APP_LAT: 5}
    assert not entry.pending


def test_wrapped_uses_one_merged_timeline(history, monkeypatch):
    year = 2026
    d0 = int(datetime(year, 6, 1, tzinfo=timezone.utc).timestamp())
    history["phone"] += hourly(d0, PHONE_LAT, 5) + hourly(d0 + HOUR, PHONE_LAT, 2)
    history[APP] += hourly(d0, APP_LAT, 2) + hourly(d0 + HOUR, APP_LAT, 5)
    seen = []

    def summarize(streams, *a, **k):
        seen.extend([p.fix.lat for p in s.pts] for s in streams)
        return {"coverage": {}}, []

    monkeypatch.setattr(wrapped, "summarize", summarize)
    wrapped.compute_personal("alice", ["phone", APP], [], "", year)
    assert seen == [[PHONE_LAT] * 5 + [APP_LAT] * 5]


def test_aggregate_counts_the_same_drive_once(history, monkeypatch):
    d0 = int(datetime(2026, 6, 1, tzinfo=timezone.utc).timestamp())
    drive = points([fix(d0 + i * 60, i * KM_LAT, 0.0) for i in range(50)])
    history["phone"] += drive
    monkeypatch.setattr(recorder, "list_users", lambda: ["alice"])
    monkeypatch.setattr(recorder, "list_devices", lambda user: ["phone"])
    alone = aggregate.compute_union()[0]["properties"]
    history[APP] += drive[::2]
    monkeypatch.setattr(recorder, "list_devices", lambda user: ["phone", APP])
    assert aggregate.compute_union()[0]["properties"] == alone
