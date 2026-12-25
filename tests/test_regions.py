import pytest
from synthetic import drive, fix

import regions
import track_cache
from regions import USA
from track import DeviceTracker


@pytest.mark.parametrize("lon, lat, countries, states", [
    (-122.676, 45.515, {USA}, {"OR"}),               # Portland
    (-122.661, 45.639, {USA}, {"WA"}),               # Vancouver, WA
    (-117.030, 32.552, {USA}, {"CA"}),               # San Ysidro
    (-117.030, 32.525, {"Mexico"}, set()),           # Tijuana
    (-123.121, 49.283, {"Canada"}, set()),           # Vancouver, BC
    (-77.037, 38.898, {USA}, set()),                 # Washington, DC
    (-66.106, 18.466, {USA}, set()),                 # San Juan, Puerto Rico
    (-157.858, 21.307, {USA}, {"HI"}),               # Honolulu
    (173.2, 52.9, {USA}, {"AK"}),                    # Attu, west of the antimeridian
    (12.4534, 41.9029, {"Vatican"}, set()),
    (-140.0, 30.0, set(), set()),                    # open Pacific
])
def test_known_places(lon, lat, countries, states):
    assert regions.visited({(lon, lat)}) == (countries, states)


def test_no_points():
    assert regions.visited(set()) == (set(), set())


def _oregon_to_new_york():
    """Drive near Portland, fly over the middle, land and drive near Albany."""
    fixes = drive(0, 10, 60, 90, lat0=45.0, lon0=-122.9)
    t = fixes[-1].tst + 600
    for lon in (-110.0, -100.0, -90.0, -80.0):
        fixes.append(fix(t, 43.0, lon, vel=850, alt=11000))
        t += 3600
    return fixes + drive(t, 10, 60, 60, lat0=42.6, lon0=-73.9)


def test_states_flown_over_do_not_count():
    inc = DeviceTracker().feed(_oregon_to_new_york(), final=True)
    assert regions.visited(inc.ground_points) == ({USA}, {"OR", "NY"})


def test_inaccurate_fixes_do_not_count():
    inc = DeviceTracker().feed([fix(0, 45.0, -122.9, acc=500.0)], final=True)
    assert not inc.ground_points


def test_undecided_hours_count_and_survive_a_round_trip():
    spec = track_cache.Spec("track", "alice", ["phone"], buffer_m=500)
    entry = track_cache.Entry(spec)
    entry.computed_at = 1.0
    entry.countries, entry.us_states = {USA}, {"OR"}
    entry.pending = drive(0, 3, 60, 50, lat0=49.28, lon0=-123.1)
    restored = track_cache.Entry.from_disk(spec, entry.to_disk())
    assert track_cache.payload(restored)["stats"]["visited"] == {"countries": 2, "us_states": 1}
    assert restored.countries == {USA}
