import json
from zoneinfo import ZoneInfo

import pytest
from conftest import basic
from shapely.geometry import box

import places
import wrapped

UTC = ZoneInfo("UTC")
KM = 1 / 111.0  # degrees of latitude per km
T0 = 1767225600 + 10 * 86400  # 2026-01-11 00:00 UTC


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@pytest.fixture
def route(tmp_path):
    """A straight north-south road: 30 km of 'south' side up to the finish at
    the equator, 11 km of 'north' side beyond it."""
    line = {"type": "Feature", "properties": {},
            "geometry": {"type": "LineString", "coordinates": [[0, -30 * KM], [0, 11 * KM]]}}
    (tmp_path / "line.geojson").write_text(json.dumps(line))
    cfg = {"id": "r", "name": "Test Road", "line": "line.geojson",
           "finish": {"name": "Top", "lat": 0.0, "lon": 0.0},
           "sides": [{"id": "south", "name": "South", "lat": -12 * KM, "lon": 0},
                     {"id": "north", "name": "North", "lat": 10 * KM, "lon": 0}],
           "touch_m": 700, "corridor_m": 400, "min_leg_km": 6, "merge_km": 8,
           "window_s": 5400}
    return wrapped.Route(cfg, str(tmp_path))


def leg(t, from_km, to_km, step_km=4.1, step_s=300, lon=0.0):
    """Fixes every step_s along the road from from_km to to_km (km north of
    the finish), never landing exactly on the finish."""
    out = []
    n = max(1, int(abs(to_km - from_km) // step_km))
    for i in range(n + 1):
        km = from_km + (to_km - from_km) * i / n
        out.append(wrapped.track.Fix(km * KM, lon, float(t), 50.0, 0.0, 10.0))
        t += step_s
    return out, t


def test_up_and_down_one_side_is_one_run(route):
    up, t = leg(T0, -29.7, 0.3)
    down, t = leg(t + 1800, 0.3, -29.7)
    runs = route.runs(up + down)
    assert len(runs) == 1
    assert runs[0]["up"] == "south" and runs[0]["down"] == "south"


def test_up_one_side_down_the_other_is_one_run(route):
    up, t = leg(T0, -29.7, -1.9)
    over, t = leg(t, 1.9, 10.9)  # the hop from -1.9 to 1.9 passes the finish
    runs = route.runs(up + over)
    assert len(runs) == 1
    assert runs[0]["up"] == "south" and runs[0]["down"] == "north"


def test_second_lap_is_a_second_run(route):
    up, t = leg(T0, -29.7, 0.3)
    down, t = leg(t + 600, 0.3, -29.7)
    up2, t = leg(t + 600, -29.7, 0.3)
    down2, t = leg(t + 600, 0.3, -29.7)
    assert len(route.runs(up + down + up2 + down2)) == 2


def test_arriving_off_the_corridor_is_not_a_run(route):
    # Comes in from the east (another road), pauses at the top, leaves east.
    t = T0
    fixes = []
    for km in (20, 16, 12, 8, 4, 0.2):
        fixes.append(wrapped.track.Fix(0.0, km * KM, float(t), 50.0, 0.0, 10.0))
        t += 300
    for km in (0.2, 4, 8, 12):
        fixes.append(wrapped.track.Fix(0.0, km * KM, float(t + 1800), 50.0, 0.0, 10.0))
        t += 300
    assert route.runs(fixes) == []


def test_short_leg_is_not_a_run(route):
    up, t = leg(T0, -4.5, 0.3, step_km=1.0)
    down, t = leg(t + 600, 0.3, -4.5, step_km=1.0)
    assert route.runs(up + down) == []


def test_real_routes_load():
    rs = wrapped.load_routes()
    assert [r.id for r in rs] == ["hwy9"]
    assert rs[0].line_m.length > 40000  # Santa Cruz to Saratoga is ~50 km


# ---------------------------------------------------------------------------
# Personal summary
# ---------------------------------------------------------------------------
@pytest.fixture
def gaz():
    return places.Gazetteer([
        places.Place("Hometown", "State A", "US", "United States", 0.0, 0.0),
        places.Place("Fartown", "State B", "US", "United States", 1.0, 0.0),
    ])


def raw(t, lat, vel, motion=("automotive",), lon=0.0, acc=10):
    return {"lat": lat, "lon": lon, "tst": t, "vel": vel, "alt": 10, "acc": acc,
            "motionactivities": list(motion)}


def summarize(points, gaz, routes=()):
    pts = wrapped.points_from_raw(points)
    return wrapped.summarize([wrapped.Stream("phone", pts)], 2026, UTC, gaz, list(routes))[0]


def test_speed_spike_is_ignored_and_real_speed_kept(gaz):
    pts = [raw(T0 + i * 60, i * 0.2 * KM, 12) for i in range(5)]           # crawling
    pts.append(raw(T0 + 300, 1.2 * KM, 180))                                # lone spike
    pts += [raw(T0 + 3600 + i * 60, (5 + i * 2.2) * KM, 132) for i in range(5)]  # 132 km/h
    s = summarize(pts, gaz)
    assert s["speed"]["top_kmh"] == 132
    assert s["speed"]["days_over_80mph"] == 1
    assert s["speed"]["fastest_ground"] is None


def test_train_speed_is_reported_apart(gaz):
    pts = [raw(T0 + i * 60, i * 4.7 * KM, 280) for i in range(5)]
    # The same train slowing into a station: car speeds, but not a drive.
    pts += [raw(T0 + 600 + i * 60, (30 + i * 2.6) * KM, 160) for i in range(4)]
    s = summarize(pts, gaz)
    assert s["speed"]["top_kmh"] is None
    assert s["speed"]["fastest_ground"]["kmh"] == 280


def test_traffic_between_highway_speeds(gaz):
    pts = [raw(T0 + i * 60, i * 1.8 * KM, 110) for i in range(5)]
    lat = 8 * KM
    t = T0 + 300
    for i in range(4):  # 4 slow fixes, 5 min apart, ~0.5 km each
        pts.append(raw(t, lat, 8))
        lat += 0.5 * KM
        t += 300
    pts += [raw(t + i * 60, lat + (1 + i * 1.8) * KM, 110) for i in range(5)]
    s = summarize(pts, gaz)
    assert s["traffic"]["minutes"] >= 10
    # Same crawl with no motion data is not traffic.
    plain = [dict(p, motionactivities=[]) for p in pts]
    assert summarize(plain, gaz)["traffic"]["minutes"] == 0


def test_distance_places_and_furthest(gaz):
    pts = []
    # Nights at home, then a day trip ~110 km north with a stop.
    for d in range(3):
        pts.append(raw(T0 + d * 86400 + 2 * 3600, 0.0, 0, motion=("stationary",)))
    t = T0 + 3 * 86400 + 9 * 3600
    for i in range(51):
        pts.append(raw(t + i * 120, i * 2.2 * KM, 66))
    pts.append(raw(t + 51 * 120 + 600, 1.0, 0, motion=("stationary",)))
    s = summarize(pts, gaz)
    assert 105 < s["ground"]["distance_km"] < 120
    assert s["ground"]["longest_drive"]["distance_km"] > 100
    assert s["furthest"]["place"]["name"] == "Fartown"
    assert s["places"]["cities"] == 2
    assert [p["name"] for p in s["places"]["top"]][0] == "Hometown"
    assert s["places"]["top"][0]["home"] is True
    assert s["places"]["pins"] == [[0.0, 0.0], [0.0, 1.0]]  # Hometown, Fartown
    assert max(c[2] for c in s["places"]["heat"]) == 4  # three nights + the trip day start at home


def test_summary_counts_route_runs(gaz, route):
    up, t = leg(T0, -29.7, 0.3)
    down, t = leg(t + 1800, 0.3, -29.7)
    pts = [{"lat": f.lat, "lon": f.lon, "tst": int(f.tst), "vel": f.vel, "acc": 10}
           for f in up + down]
    s = summarize(pts, gaz, [route])
    r = s["routes"]["r"]
    assert r["runs"] == 1 and r["climbs"] == {"south": 1, "north": 0}
    assert sum(r["by_month"]) == 1


# ---------------------------------------------------------------------------
# New roads
# ---------------------------------------------------------------------------
def test_new_roads_drops_slivers():
    a = box(0, 0, 0.05, 0.01)
    b = box(0.2, 0, 0.25, 0.01)
    year = a.union(b)
    prior = box(0.0001, 0, 0.0501, 0.01)  # same road, buffered a hair differently
    feat, area = wrapped.new_roads(year, prior)
    assert feat is not None
    assert 5 < area < 7  # b alone: ~5.5 km x 1.1 km
    assert wrapped.new_roads(year, year) == (None, 0.0)
    _, all_new = wrapped.new_roads(year, None)
    assert all_new > 2 * area * 0.9


# ---------------------------------------------------------------------------
# Group stats and ranks
# ---------------------------------------------------------------------------
def person(km, runs=0, cities=("US|S|A",), days=100):
    return {
        "coverage": {"days_tracked": days},
        "ground": {"distance_km": km, "drives": 10, "by_month_km": [km / 12] * 12},
        "by_day_km": {"2026-03-01": km / 10},
        "flights": {"count": 0, "distance_km": 0},
        "traffic": {"available": True, "minutes": 60},
        "places": {"keys": list(cities), "cities": len(cities),
                   "state_list": [{"cc": "US", "name": "S"}],
                   "country_list": [{"cc": "US", "name": "United States"}]},
        "routes": {"hwy9": {"name": "Highway 9", "finish": "Skidpad", "runs": runs,
                            "by_month": [runs] + [0] * 11}},
        "new_roads": {"area_km2": 10.0},
    }


def test_group_withholds_small_groups():
    rows = [person(1000, runs=5), person(2000), person(3000)]
    public, _ = wrapped.group_summary(rows, 2026, k=3)
    assert public["contributors"] == 3
    assert public["ground_km"] == 6000
    assert public["routes"]["hwy9"]["runs"] is None  # one driver only
    assert public["routes"]["hwy9"]["drivers"] is None
    assert public["busiest_day"]["date"] == "2026-03-01"
    assert public["top_cities"] == [{"name": "A", "admin1": "S", "cc": "US", "visitors": 3}]
    rows2 = [dict(r, places=dict(r["places"], pins=[[1.5, 2.5]])) for r in rows]
    city = wrapped.group_summary(rows2, 2026, k=3)[0]["top_cities"][0]
    assert (city["lon"], city["lat"]) == (1.5, 2.5)
    public2, _ = wrapped.group_summary(rows[:2], 2026, k=3)
    assert public2["ground_km"] is None and public2["busiest_day"] is None
    assert "alice" not in json.dumps(public)


def test_group_skips_barely_tracked_accounts():
    rows = [person(1000), person(1000), person(1000), person(10, days=2)]
    public, private = wrapped.group_summary(rows, 2026, k=3)
    assert public["contributors"] == 3
    assert len(private["ground_km"]) == 3


def test_rank_buckets():
    values = list(range(1, 21))  # 20 people
    assert wrapped.rank_bucket(20, values) == 5
    assert wrapped.rank_bucket(18, values) == 25
    assert wrapped.rank_bucket(5, values) is None
    assert wrapped.rank_bucket(20, values[:4]) is None  # group too small
    assert wrapped.rank_bucket(0, values) is None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
def test_wrapped_requires_auth(client):
    assert client.get("/api/me/wrapped").status_code == 401
    assert client.get("/api/wrapped/group").status_code == 401


def test_wrapped_rejects_bad_year(client):
    r = client.get("/api/me/wrapped?year=nope", headers=basic("alice"))
    assert r.status_code == 400
    r = client.get("/api/wrapped/group?year=1999", headers=basic("alice"))
    assert r.status_code == 400


def test_wrapped_serves_cached_summary_with_ranks(client, monkeypatch):
    monkeypatch.setattr(wrapped.recorder, "list_devices", lambda user: ["phone"])
    summary = person(5000, runs=3)
    monkeypatch.setattr(wrapped, "get_personal", lambda *a, **k: ("ok", summary))
    monkeypatch.setattr(wrapped, "load_group", lambda year: {
        "private": {"ground_km": [100, 200, 300, 400, 5000], "cities": [1] * 5,
                    "routes": {"hwy9": [0, 0, 0, 0, 3]}}})
    r = client.get("/api/me/wrapped?year=2026", headers=basic("alice"))
    assert r.status_code == 200
    body = r.get_json()
    assert body["ranks"]["ground_km"] == 25  # 1 of 5 -> top 20% -> bucket 25
    assert r.headers["ETag"]
    r2 = client.get("/api/me/wrapped?year=2026", headers=dict(basic("alice"),
                    **{"If-None-Match": r.headers["ETag"]}))
    assert r2.status_code == 304


def test_wrapped_computing_is_202(client, monkeypatch):
    monkeypatch.setattr(wrapped.recorder, "list_devices", lambda user: ["phone"])
    monkeypatch.setattr(wrapped, "get_personal",
                        lambda *a, **k: ("computing", {"stage": "fetching", "done": 1, "total": 4}))
    r = client.get("/api/me/wrapped?year=2026", headers=basic("alice"))
    assert r.status_code == 202
    assert r.get_json()["progress"]["stage"] == "fetching"
    assert r.headers["Retry-After"]


# ---------------------------------------------------------------------------
# Map tracks
# ---------------------------------------------------------------------------
def test_highlights_carry_tracks(gaz):
    pts = [raw(T0 + i * 120, i * 2.2 * KM, 66) for i in range(51)]
    pts += [raw(T0 + 8000 + i * 60, (120 + i * 2.2) * KM, 132) for i in range(5)]
    s = summarize(pts, gaz)
    drive = s["ground"]["longest_drive"]["track"]
    assert len(drive) == 1 and len(drive[0]) == 51
    assert s["ground"]["busiest_day"]["track"]
    assert s["speed"]["top_track"] and s["speed"]["top_point"]


def test_tracks_split_at_gaps_and_thin():
    pts = wrapped.points_from_raw(
        [raw(T0 + i * 60, i * 0.5 * KM, 30) for i in range(1000)]
        + [raw(T0 + 1000 * 60 + 3600 + i * 60, i * 0.5 * KM, 30) for i in range(10)])
    lines = wrapped._lines([wrapped.Stream("p", pts)], T0, T0 + 10 ** 6, max_points=100)
    assert len(lines) == 2  # an hour of silence splits the track
    assert sum(len(ln) for ln in lines) <= 102


def test_route_runs_carry_tracks(gaz, route):
    up, t = leg(T0, -29.7, 0.3)
    down, t = leg(t + 1800, 0.3, -29.7)
    pts = [{"lat": f.lat, "lon": f.lon, "tst": int(f.tst), "vel": f.vel, "acc": 10}
           for f in up + down]
    run = summarize(pts, gaz, [route])["routes"]["r"]["list"][0]
    assert "span" not in run
    assert sum(len(ln) for ln in run["track"]) >= len(up) + len(down) - 2


# ---------------------------------------------------------------------------
# First year on the map vs. returning accounts (full compute, fake recorder)
# ---------------------------------------------------------------------------
from datetime import datetime, timezone  # noqa: E402

LA = ZoneInfo("America/Los_Angeles")


def _road_trip(start, lat0=37.0):
    """A 60 km drive north, fixes every 2 min."""
    return [{"lat": lat0 + i * 2 * KM, "lon": -122.0, "tst": start + i * 120, "vel": 60,
             "acc": 10, "motionactivities": ["automotive"]} for i in range(31)]


@pytest.fixture
def fake_history(monkeypatch, tmp_path):
    """Recorder whose 'phone' holds whatever points the test puts in history."""
    history = []
    monkeypatch.setattr(wrapped.track_cache, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(wrapped.recorder, "list_rec_months", lambda user, device: sorted({
        (d.year, d.month) for d in (datetime.fromtimestamp(p["tst"], timezone.utc) for p in history)}))
    monkeypatch.setattr(wrapped.recorder, "fetch_points", lambda user, device, a, b: [
        p for p in history if a.timestamp() <= p["tst"] <= b.timestamp()])
    monkeypatch.setattr(wrapped.recorder, "last_fixes", lambda user: [])
    monkeypatch.setattr(wrapped.track_cache.recorder, "list_rec_months",
                        wrapped.recorder.list_rec_months)
    monkeypatch.setattr(wrapped.track_cache.recorder, "fetch_points", wrapped.recorder.fetch_points)
    return history


def test_first_year_account_is_flagged_and_every_road_is_new(fake_history):
    joined = int(datetime(2026, 10, 3, 9, tzinfo=LA).timestamp())
    fake_history.extend(_road_trip(joined))
    s = wrapped.compute_personal("newbie", ["phone"], [], "", 2026)
    nr = s["new_roads"]
    assert nr["first_year"] is True
    assert nr["feature"] is not None and nr["approx_km"] > 50  # all of it
    assert s["coverage"]["first_tst"] == joined


def test_returning_account_only_counts_roads_new_this_year(fake_history):
    fake_history.extend(_road_trip(int(datetime(2025, 6, 1, 9, tzinfo=LA).timestamp())))
    fake_history.extend(_road_trip(int(datetime(2026, 6, 1, 9, tzinfo=LA).timestamp())))
    s = wrapped.compute_personal("veteran", ["phone"], [], "", 2026)
    assert s["new_roads"]["first_year"] is False
    assert s["new_roads"]["approx_km"] < 5  # same road as last year


def test_started_last_december_is_not_first_year(fake_history):
    fake_history.extend(_road_trip(int(datetime(2025, 12, 5, 9, tzinfo=LA).timestamp())))
    fake_history.extend(_road_trip(int(datetime(2026, 2, 1, 9, tzinfo=LA).timestamp())))
    s = wrapped.compute_personal("december", ["phone"], [], "", 2026)
    assert s["coverage"]["first_year"] is False


def test_new_year_eve_fix_counts_as_earlier_history(fake_history):
    # 23:30 on Dec 31 in California is already January in UTC.
    fake_history.extend(_road_trip(int(datetime(2025, 12, 31, 23, 0, tzinfo=LA).timestamp())))
    fake_history.extend(_road_trip(int(datetime(2026, 3, 1, 9, tzinfo=LA).timestamp())))
    s = wrapped.compute_personal("nye", ["phone"], [], "", 2026)
    assert s["coverage"]["first_year"] is False


def test_first_year_flag_in_coverage(fake_history):
    fake_history.extend(_road_trip(int(datetime(2026, 10, 3, 9, tzinfo=LA).timestamp())))
    s = wrapped.compute_personal("newbie2", ["phone"], [], "", 2026)
    assert s["coverage"]["first_year"] is True


# ---------------------------------------------------------------------------
# Progress reporting
# ---------------------------------------------------------------------------
class _FakeEntry:
    def __init__(self, done, total):
        self.progress = {"stage": "fetching", "done": done, "total": total}


def test_overall_progress_keeps_moving_through_every_stage():
    seq = [
        {"stage": "queued"},
        {"stage": "fetching", "done": 0, "total": 12},
        {"stage": "fetching", "done": 6, "total": 12},
        {"stage": "fetching", "done": 12, "total": 12},
        {"stage": "summarizing"},
        {"stage": "new roads"},
        {"stage": "new roads", "_entry": _FakeEntry(10, 40)},
        {"stage": "new roads", "_entry": _FakeEntry(40, 40)},
        {"stage": "finishing"},
    ]
    values = [wrapped._snapshot(p)["overall"] for p in seq]
    assert values == sorted(values)
    assert values[3] <= 0.6  # the fetch alone no longer reads as done
    assert max(values) < 1.0
    assert "_entry" not in wrapped._snapshot(seq[-2])


def test_group_progress_counts_the_account_in_flight():
    p = {"stage": "accounts", "done": 2, "total": 4,
         "_sub": {"stage": "fetching", "done": 5, "total": 10}}
    snap = wrapped._snapshot(p)
    assert 0.5 < snap["overall"] < 0.75
    assert "_sub" not in snap


def test_compute_reports_stages_through_to_finishing(fake_history):
    fake_history.extend(_road_trip(int(datetime(2025, 6, 1, 9, tzinfo=LA).timestamp())))
    fake_history.extend(_road_trip(int(datetime(2026, 6, 1, 9, tzinfo=LA).timestamp())))
    seen = []

    class Recorder(dict):
        def update(self, *a, **k):
            super().update(*a, **k)
            seen.append(self.get("stage"))

    p = Recorder(stage="queued", done=0, total=0)
    wrapped.compute_personal("stages", ["phone"], [], "", 2026, p)
    assert seen[0] == "fetching" and seen[-1] == "finishing"
    assert "new roads" in seen and "_entry" not in p


def test_group_skips_accounts_the_cache_cannot_hold(client, flask_app, monkeypatch):
    from models import User, db
    from auth import hash_password
    with flask_app.app_context():
        db.session.add(User(username="Under_score", password_hash=hash_password("CorrectHorse123"),
                            owntracks_device="phone"))
        db.session.commit()
    try:
        monkeypatch.setattr(wrapped.recorder, "list_devices", lambda user: ["phone"])
        seen = {}

        def fake_get_group(accounts_fn, year, refresh=False):
            seen["accounts"] = [a[0] for a in accounts_fn()]
            return "ok", {"year": year, "contributors": 0}

        monkeypatch.setattr(wrapped, "get_group", fake_get_group)
        r = client.get("/api/wrapped/group?year=2026", headers=basic("alice"))
        assert r.status_code == 200
        assert "alice" in seen["accounts"] and "Under_score" not in seen["accounts"]
    finally:
        with flask_app.app_context():
            User.query.filter_by(username="Under_score").delete()
            db.session.commit()
