import json

import pytest
from conftest import basic
from shapely.geometry import Point, shape
from test_api import fake_recorder  # noqa: F401
from test_imports import DAY, T0, get_settled, iso, old_history

import google_photos
import imports
from google_photos import link, parse
from track import Fix

SEATTLE = (47.60, -122.33)
ST_THOMAS = (18.34, -64.93)
MIAMI = (25.80, -80.25)
KM_LAT = 1 / 111.195


def photo(ts, lat, lon, **extra):
    return {"taken_ms": ts * 1000, "utc_offset_ms": 0, "lat": lat, "lon": lon, "place": None,
            "owned": True, **extra}


def export(photos):
    return {"format": google_photos.FORMAT, "version": 1, "complete": True, "photos": photos}


def fix(hours, km_north=0.0):
    return Fix(40 + km_north * KM_LAT, -100.0, T0 + hours * 3600, 0.0, 0.0, None)


@pytest.fixture(autouse=True)
def no_imports():
    yield
    for import_id in imports.list_imports("alice"):
        imports.delete("alice", import_id)


def upload(client, data, name=""):
    return client.post("/api/me/imports", query_string={"name": name},
                       data=json.dumps(data).encode(), headers=basic("alice"))


@pytest.mark.parametrize("km,hours,expected", [
    (19, 90, "route"),
    (19, 100, None),
    (50, 20, "route"),
    (50, 30, None),
    (300, 5, None),
    (300, 1, "flight"),
    (790, 48, None),
    (810, 48, "flight"),
    (810, 5000, "flight"),
])
def test_link_cutoffs(km, hours, expected):
    assert link(fix(0), fix(hours, km)) == expected


def test_parse_cleans_up():
    fixes, meta = parse(export([
        photo(T0 + 60, *SEATTLE), photo(T0, *SEATTLE), photo(T0, *SEATTLE),
        photo(T0 + 120, *ST_THOMAS), photo(T0 + 180, *SEATTLE),
        photo(T0 + 240, 10, 10, owned=False), photo(T0, 95, 0), "junk",
    ]))
    assert [f.tst for f in fixes] == [T0, T0 + 60, T0 + 180]
    assert meta["counts"] == {"from_others": 1, "duplicates": 1, "conflicts": 1, "skipped": 2}


def test_even_conflict_drops_both():
    fixes, meta = parse(export([photo(T0, *SEATTLE), photo(T0 + 60, *ST_THOMAS)]))
    assert fixes == [] and meta["counts"]["conflicts"] == 2


def test_covered_day_breaks_links():
    a, b = fix(0), fix(72, 10)
    day = imports.bucket(T0) + 1
    assert google_photos.layer([a, b], set()).route_km == pytest.approx(10, abs=0.1)
    broken = google_photos.layer([a, b], {day})
    assert broken.route_km == 0 and len(broken.ground_lines) == 2


def test_library_with_shifted_times_adds_no_distance():
    google = [fix(h, h * 5) for h in range(4)]
    icloud = [f._replace(tst=f.tst + 2 * 3600 + 1) for f in google[:3]]
    ids = [imports.add("alice", "google-photos", fixes, {})["id"] for fixes in (google, icloud)]
    assert imports.load_fixes("alice", "google-photos") == google
    imports.delete("alice", ids[0])
    assert imports.load_fixes("alice", "google-photos") == icloud


def test_layer_priority_and_undo(client, fake_recorder):  # noqa: F811
    base = fake_recorder["base"]
    timeline = old_history(base)
    old = base - 2 * 365 * DAY
    assert upload(client, timeline).status_code == 200
    before = get_settled(client, "/api/me/track").json
    heat_before = get_settled(client, "/api/me/heatmap").json

    trip = old - 300 * DAY
    r = upload(client, export([
        photo(trip, *MIAMI), photo(trip + DAY, *ST_THOMAS),
        photo(trip + DAY + 3600, ST_THOMAS[0] + 0.05, ST_THOMAS[1]),
        photo(old + 60, *SEATTLE),       # a Timeline day
        photo(base + 60, *SEATTLE),      # an OwnTracks day
    ]))
    assert r.status_code == 200 and r.json["points"] == 5
    assert client.get("/api/me/imports", headers=basic("alice")).json["imports"][-1]["source"] == "google-photos"

    after = get_settled(client, "/api/me/track").json
    assert after["imports"]["google-photos"] == {"points": 3, "skipped": 2}
    assert after["imports"]["google-timeline"] == before["imports"]["google-timeline"]
    assert after["earliest_tst"] == trip
    was, now = before["stats"], after["stats"]
    hop_km = google_photos.haversine_km(*MIAMI, *ST_THOMAS)
    assert now["driving"]["distance_km"] - was["driving"]["distance_km"] == pytest.approx(5.6, abs=0.2)
    assert now["flying"]["distance_km"] - was["flying"]["distance_km"] == pytest.approx(hop_km, abs=0.2)
    assert now["driving"]["area_km2"] > was["driving"]["area_km2"]
    assert now["flying"]["area_km2"] > was["flying"]["area_km2"]
    assert len(after["flights"]["features"]) == len(before["flights"]["features"]) + 1
    assert after["flights"]["features"][0]["properties"]["start_tst"] == trip
    corridor = shape(after["driving"]["geometry"])
    assert corridor.contains(Point(MIAMI[1], MIAMI[0]))
    assert corridor.contains(Point(ST_THOMAS[1], ST_THOMAS[0] + 0.025))
    assert set(now["visited"]["us_state_names"]) == {*was["visited"]["us_state_names"], "Florida"}
    assert now["visited"]["territory_names"] == ["US Virgin Islands"]

    heat = get_settled(client, "/api/me/heatmap").json
    assert sum(c[2] for c in heat["cells"]) == sum(c[2] for c in heat_before["cells"]) + 3

    window = {"from": iso(trip - DAY), "to": iso(trip + 3600)}
    windowed = get_settled(client, "/api/me/track", **window).json
    assert windowed["imports"]["google-photos"]["points"] == 1
    assert windowed["stats"]["visited"]["us_state_names"] == ["Florida"]

    assert client.delete(f"/api/me/imports/{r.json['id']}", headers=basic("alice")).json == {"removed": True}
    undone = get_settled(client, "/api/me/track").json
    for key in ("driving", "flights", "flights_buffer", "stats", "imports", "earliest_tst"):
        assert undone[key] == before[key]


def test_photos_on_covered_days_change_no_stats(client, fake_recorder):  # noqa: F811
    base = fake_recorder["base"]
    timeline = old_history(base)
    assert upload(client, timeline).status_code == 200
    before = get_settled(client, "/api/me/track").json
    old = base - 2 * 365 * DAY
    assert upload(client, export(
        [photo(old + 60, *MIAMI), photo(base + 60, *MIAMI)])).status_code == 200
    after = get_settled(client, "/api/me/track").json
    assert after["imports"]["google-photos"] == {"points": 0, "skipped": 2}
    assert after["stats"] == before["stats"] and after["flights"] == before["flights"]


def test_photos_stay_out_of_shared_totals(client, fake_recorder):  # noqa: F811
    assert upload(client, export([photo(T0, *SEATTLE)])).status_code == 200
    assert imports.track_sources("alice") == []
    assert imports.load_fixes("alice", "google-photos")[0].vel == 0


def test_etag_follows_cutoffs(client, fake_recorder, monkeypatch):  # noqa: F811
    upload(client, export([photo(T0, *SEATTLE)]))
    first = get_settled(client, "/api/me/track").headers["ETag"]
    monkeypatch.setattr(google_photos, "CUTOFFS", google_photos.CUTOFFS._replace(route_km=80))
    assert get_settled(client, "/api/me/track").headers["ETag"] != first


def test_photo_libraries_are_independent(client, fake_recorder):  # noqa: F811
    old = fake_recorder["base"] - 900 * DAY
    google = [photo(old, *MIAMI), photo(old + DAY, *ST_THOMAS)]
    icloud = [photo(old + DAY, *ST_THOMAS), photo(old + 40 * DAY, *SEATTLE)]
    first = upload(client, export(google), "google.json").json
    only_google = get_settled(client, "/api/me/track").json
    second = upload(client, export(icloud), "icloud.json").json
    assert first["id"] != second["id"]

    both = get_settled(client, "/api/me/track").json
    assert both["imports"]["google-photos"] == {"points": 3, "skipped": 0}
    rows = client.get("/api/me/imports", headers=basic("alice")).json["imports"]
    assert {(r["id"], r["name"], r["points"]) for r in rows} == {
        (first["id"], "google.json", 2), (second["id"], "icloud.json", 2)}

    client.delete(f"/api/me/imports/{second['id']}", headers=basic("alice"))
    undone = get_settled(client, "/api/me/track").json
    for key in ("driving", "flights", "flights_buffer", "stats", "imports", "earliest_tst"):
        assert undone[key] == only_google[key]
