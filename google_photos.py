"""
Photo locations -> spots, routes and flights for the per-user track.

The files come from scripts/google-photos-export.js and icloud-photos-export.js in
the site's repo. Photos
are far too sparse for the flight detection in track.py, so they never join a
DeviceTracker: consecutive photos are linked by the cutoffs in Cutoffs instead,
and a gap that fits neither a route nor a flight is left undrawn. The result is
merged into the track each time it is serialized, so changing a cutoff needs no
recompute.

Links are straight lines between photos, not roads.
"""

from typing import NamedTuple

import imports
import track
from config import Config
from track import Fix, haversine_km

FORMAT = "whib-google-photos"

CONFLICT_MIN_KM = 50.0
CONFLICT_MIN_KMH = 1000.0
# Only photos this close in time can contradict each other.
CONFLICT_WINDOW_S = 12 * 3600


class PhotosFormatError(ValueError):
    pass


class Cutoffs(NamedTuple):
    near_km: float = Config.PHOTOS_ROUTE_NEAR_KM
    near_hours: float = Config.PHOTOS_ROUTE_NEAR_HOURS
    route_km: float = Config.PHOTOS_ROUTE_MAX_KM
    route_hours: float = Config.PHOTOS_ROUTE_MAX_HOURS
    flight_km: float = Config.PHOTOS_FLIGHT_MIN_KM
    flight_kmh: float = Config.PHOTOS_FLIGHT_MIN_KMH


CUTOFFS = Cutoffs()


def _conflict(a, b):
    km = haversine_km(a.lat, a.lon, b.lat, b.lon)
    if km <= CONFLICT_MIN_KM:
        return False
    hours = abs(b.tst - a.tst) / 3600.0
    return hours == 0 or km / hours > CONFLICT_MIN_KMH


def _drop_conflicts(fixes):
    """Drop photos taken where the account cannot have been, such as ones a
    friend shared. The photo contradicting the most others goes first; when two
    contradict each other equally there is no telling which is wrong, so both go."""
    against = {i: set() for i in range(len(fixes))}
    for i, a in enumerate(fixes):
        for j in range(i + 1, len(fixes)):
            if fixes[j].tst - a.tst > CONFLICT_WINDOW_S:
                break
            if _conflict(a, fixes[j]):
                against[i].add(j)
                against[j].add(i)
    dropped = set()
    while True:
        worst = max((len(s) for s in against.values()), default=0)
        if worst == 0:
            break
        gone = {i for i, s in against.items() if len(s) == worst}
        for i in gone:
            for j in against.pop(i):
                if j in against:
                    against[j].discard(i)
        dropped |= gone
    return [f for i, f in enumerate(fixes) if i not in dropped], len(dropped)


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def parse(data):
    """Decoded export JSON -> (fixes sorted by tst, meta)."""
    if (not isinstance(data, dict) or data.get("format") != FORMAT
            or not isinstance(data.get("photos"), list)):
        raise PhotosFormatError("expected the file saved by a photo export script")
    counts = {"from_others": 0, "duplicates": 0, "conflicts": 0, "skipped": 0}
    fixes = set()
    for p in data["photos"]:
        if not isinstance(p, dict):
            counts["skipped"] += 1
            continue
        lat, lon, taken = p.get("lat"), p.get("lon"), p.get("taken_ms")
        if (not all(map(_number, (lat, lon, taken)))
                or not (-90 <= lat <= 90 and -180 <= lon <= 180)):
            counts["skipped"] += 1
            continue
        if p.get("owned") is False:
            counts["from_others"] += 1
            continue
        fix = Fix(float(lat), float(lon), taken / 1000.0, 0.0, 0.0, None)
        if fix in fixes:
            counts["duplicates"] += 1
        fixes.add(fix)
    fixes, counts["conflicts"] = _drop_conflicts(sorted(fixes, key=lambda f: f.tst))
    meta = {"layout": "google-photos", "segments": len(data["photos"]), "counts": counts,
            "points": len(fixes)}
    if fixes:
        meta["first_tst"] = int(fixes[0].tst)
        meta["last_tst"] = int(fixes[-1].tst)
    return fixes, meta


def combine(files):
    """Several imports as one. The same photo often sits in more than one
    library with slightly different coordinates, so a second that an earlier
    file has a photo in is taken from that file alone."""
    fixes, seen = [], set()
    for file_fixes in files:
        new = [f for f in file_fixes if int(f.tst) not in seen]
        seen.update(int(f.tst) for f in new)
        fixes.extend(new)
    return _drop_conflicts(sorted(fixes, key=lambda f: f.tst))[0]


def link(a, b, cutoffs=CUTOFFS):
    """"route", "flight" or None for two consecutive photos."""
    km = haversine_km(a.lat, a.lon, b.lat, b.lon)
    hours = (b.tst - a.tst) / 3600.0
    if km <= cutoffs.near_km and hours <= cutoffs.near_hours:
        return "route"
    if km <= cutoffs.route_km:
        return "route" if hours <= cutoffs.route_hours else None
    if km >= cutoffs.flight_km or hours <= 0 or km / hours > cutoffs.flight_kmh:
        return "flight"
    return None


def _covered_between(a, b, covered):
    return any(d in covered for d in range(imports.bucket(a.tst), imports.bucket(b.tst) + 1))


class Layer(NamedTuple):
    ground_lines: list
    # Shaped like DeviceTracker.flights.
    flights: list
    route_km: float
    flight_km: float


def layer(fixes, covered, cutoffs=CUTOFFS):
    """
    What photos the better sources do not cover add to the track. Two photos
    with a covered day between them are not linked: that source already shows
    how the account got from one to the other.
    """
    routes, flights = [], []
    route_km = flight_km = 0.0
    run = []

    def close_run():
        if len(run) > 1:
            routes.append([(f.lon, f.lat) for f in run])
        run.clear()

    for a, b in zip(fixes, fixes[1:]):
        kind = None if _covered_between(a, b, covered) else link(a, b, cutoffs)
        km = haversine_km(a.lat, a.lon, b.lat, b.lon)
        if kind == "route":
            if not run:
                run.append(a)
            if km * 1000 > track.DEFAULT_FLIGHT_PARAMS.min_dist_m:
                run.append(b)
                route_km += km
            continue
        close_run()
        if kind == "flight":
            flight_km += km
            flights.append({"coords": [(a.lon, a.lat), (b.lon, b.lat)], "distance_km": km,
                            "start_tst": a.tst, "end_tst": b.tst})
    close_run()

    # Buffering needs two vertices, so a spot becomes a 1 cm line.
    spots = sorted({(round(f.lon, 4), round(f.lat, 4)) for f in fixes})
    return Layer([[(x, y), (x + 1e-7, y)] for x, y in spots] + routes,
                 flights, route_km, flight_km)


def daily_visits(fixes):
    """One fix per heatmap cell and day, so a burst of photos is one visit."""
    seen = {}
    for f in fixes:
        key = (imports.bucket(f.tst), track.js_round(f.lon / track.HEATMAP_CELL_DEG),
               track.js_round(f.lat / track.HEATMAP_CELL_DEG))
        seen.setdefault(key, f)
    return list(seen.values())
