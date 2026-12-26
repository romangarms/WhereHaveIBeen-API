"""
Year in review ("Wrapped").

Personal stats are computed from one pass over a user's raw fixes for a
calendar year (local time, Config.WRAPPED_TZ), plus imported history on days
the recorder has no fix. They are only ever served to that user.

Group stats are totals over every active account's personal stats, published
only when at least WRAPPED_MIN_GROUP accounts contribute to them, and never
carry a username or a single person's maximum.

Most phones report in iOS "significant changes" mode: one fix every few
minutes while moving, kilometres apart. Every stat here is built to survive
that: speeds are the fastest *recorded* (and corroborated by a neighbouring
fix), traffic needs the phone's motion activity, and route runs interpolate
between fixes instead of requiring checkpoints.
"""

import bisect
import glob
import json
import logging
import math
import os
import statistics
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import NamedTuple, Optional
from zoneinfo import ZoneInfo

from pyproj import Geod
from shapely.geometry import LineString, MultiPolygon, Point, mapping, shape
from shapely.ops import transform as shapely_transform

import imports
import places
import recorder
import track
import track_cache
from config import Config

log = logging.getLogger("wrapped")

WRAPPED_VERSION = "wrapped-v2"
TZ_NAME = Config.WRAPPED_TZ
TTL_SECONDS = Config.WRAPPED_TTL_SECONDS
MIN_GROUP = Config.WRAPPED_MIN_GROUP
CACHE_DIR = Config.TRACK_CACHE_DIR
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "geodata")
RETRY_AFTER_SECONDS = 2
# How long the group compute follows an account's own running compute before
# computing that account itself.
PERSONAL_WAIT_S = 15 * 60

FLIGHT_PARAMS = track.DEFAULT_FLIGHT_PARAMS
KMH_80MPH = 80 * track.KM_PER_MI

# A drive ends at a gap this long between fixes, or at a pair slower than
# STOP_KMH spanning more than STOP_MIN_S (parked, with the phone still reporting).
DRIVE_GAP_S = 15 * 60
STOP_KMH = 3.0
STOP_MIN_S = 5 * 60
DRIVE_MIN_KM = 2.0
DRIVE_MIN_TOP_KMH = 40.0

# Recorded speed counts only when a neighbouring fix agrees the phone was
# moving fast (GPS spikes come alone).
SPEED_NEIGHBOR_S = 15 * 60
SPEED_MAX_KMH = 300.0
# Faster than this on the ground is a train, not a car: it is reported apart
# from the road top speed.
ROAD_MAX_KMH = 200.0
RAIL_WINDOW_S = 30 * 60
# A fix this slow counts as having stopped somewhere (vs. driving through).
STOP_FIX_KMH = 5.0
SPEED_ACC_MAX_M = 50.0

# Traffic: slow "automotive" stretches with highway speed on both sides.
TRAFFIC_SLOW_KMH = 25.0
TRAFFIC_FAST_KMH = 90.0
TRAFFIC_CONTEXT_S = 20 * 60
TRAFFIC_MAX_PAIR_S = 10 * 60

# Map tracks sent with a highlight (longest drive, top speed...): split where
# the phone went quiet or jumped, thinned to at most this many points.
TRACK_GAP_S = 20 * 60
TRACK_JUMP_KM = 50.0
TRACK_MAX_POINTS = 500
TRACK_ACC_MAX_M = 200.0
SPEED_TRACK_S = 20 * 60
ALTITUDE_TRACK_S = 45 * 60
TRAFFIC_TRACK_S = 30 * 60

PLACE_CELL_DEG = 0.01
# Heat map of where the days went: days seen per PLACE_CELL_DEG cell.
HEAT_MAX_CELLS = 4000
HOME_CELL_DEG = 0.01
NEW_ROADS_BUFFER_M = track_cache.DEFAULT_BUFFER_M
# Corridor slivers left by the difference are thinner than this on average.
NEW_ROADS_MIN_WIDTH_M = 150.0
NEW_ROADS_OUT_SIMPLIFY_DEG = 0.0004

_GEOD = Geod(ellps="WGS84")


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------
class Pt(NamedTuple):
    fix: track.Fix
    motion: tuple
    vac: Optional[float]
    measured: bool  # vel/alt come from the phone, not estimated from an import


def points_from_raw(raw):
    """Recorder JSON points -> Pt list sorted by tst, one per timestamp."""
    out = []
    for p in raw:
        lat, lon, tst = p.get("lat"), p.get("lon"), p.get("tst")
        if lat is None or lon is None or tst is None:
            continue
        acc, vac = p.get("acc"), p.get("vac")
        fix = track.Fix(float(lat), float(lon), float(tst), float(p.get("vel") or 0),
                        float(p.get("alt") or 0), None if acc is None else float(acc))
        out.append(Pt(fix, tuple(p.get("motionactivities") or ()),
                      None if vac is None else float(vac), True))
    return _dedupe(out)


def points_from_fixes(fixes):
    return _dedupe([Pt(f, (), None, False) for f in fixes])


def _dedupe(pts):
    pts.sort(key=lambda p: p.fix.tst)
    out = []
    for p in pts:
        if out and p.fix.tst <= out[-1].fix.tst:
            continue
        out.append(p)
    return out


def year_bounds(year, tz):
    start = datetime(year, 1, 1, tzinfo=tz).timestamp()
    end = datetime(year + 1, 1, 1, tzinfo=tz).timestamp()
    return start, end


# ---------------------------------------------------------------------------
# Routes (Highway 9 runs and friends), configured in geodata/routes.json
# ---------------------------------------------------------------------------
class Route:
    """
    A run is one outing that reaches the finish and drives at least
    min_leg_km of the route's corridor on the way up or the way down.

    Fixes are minutes apart, so "reaching the finish" is a fix within touch_m
    of it, or a straight hop between two corridor fixes that passes within
    touch_m. Touches merge into one run unless the driver got merge_km away
    from the finish in between, so up one side and down the other is one run
    while a second lap is another.
    """

    def __init__(self, cfg, data_dir=DATA_DIR):
        self.id = cfg["id"]
        self.name = cfg["name"]
        self.finish = cfg["finish"]
        self.sides = cfg["sides"]
        self.touch_m = cfg["touch_m"]
        self.corridor_m = cfg["corridor_m"]
        self.min_leg_km = cfg["min_leg_km"]
        self.merge_km = cfg["merge_km"]
        self.window_s = cfg["window_s"]
        with open(os.path.join(data_dir, cfg["line"]), encoding="utf-8") as fh:
            geom = shape(json.load(fh)["geometry"])
        # The road itself (public map data), for drawing the group's card.
        self.lines = [[[round(x, 5), round(y, 5)] for x, y in g.coords]
                      for g in getattr(geom, "geoms", [geom])]
        self.to_m, _ = track.build_transformers(self.finish["lon"], self.finish["lat"])
        self.line_m = shapely_transform(self.to_m, geom)
        self.finish_m = Point(self.to_m(self.finish["lon"], self.finish["lat"]))
        # Nothing further than the longest corridor point can matter.
        self.reach_km = max(
            track.haversine_km(self.finish["lat"], self.finish["lon"], y, x)
            for line in getattr(geom, "geoms", [geom]) for x, y in line.coords) + 5

    def _side(self, f):
        return min(self.sides,
                   key=lambda s: track.haversine_km(f.lat, f.lon, s["lat"], s["lon"]))["id"]

    def runs(self, fixes):
        """fixes: one device's ground fixes sorted by tst. Returns run dicts."""
        n = len(fixes)
        fin = self.finish
        d_km = [track.haversine_km(f.lat, f.lon, fin["lat"], fin["lon"]) for f in fixes]
        xy = [Point(self.to_m(f.lon, f.lat)) if d_km[i] < self.reach_km else None
              for i, f in enumerate(fixes)]
        in_corr = [p is not None and p.distance(self.line_m) < self.corridor_m for p in xy]

        touches = []
        for i in range(n):
            if d_km[i] * 1000 < self.touch_m:
                touches.append(i)
            elif (i + 1 < n and in_corr[i] and in_corr[i + 1]
                  and fixes[i + 1].tst - fixes[i].tst <= 900
                  and not xy[i].equals(xy[i + 1])
                  and LineString([xy[i], xy[i + 1]]).distance(self.finish_m) < self.touch_m):
                touches.append(i)

        groups = []
        for i in touches:
            if groups and max(d_km[groups[-1][-1]:i + 1]) < self.merge_km:
                groups[-1].append(i)
            else:
                groups.append([i])

        def leg(indices):
            best = {}
            for k in indices:
                if in_corr[k]:
                    s = self._side(fixes[k])
                    best[s] = max(best.get(s, 0.0), d_km[k])
            side = max(best, key=best.get) if best else None
            return (side, best[side]) if side else (None, 0.0)

        runs = []
        for gi, g in enumerate(groups):
            a, b = g[0], g[-1]
            lo = groups[gi - 1][-1] + 1 if gi > 0 else 0
            hi = groups[gi + 1][0] if gi + 1 < len(groups) else n
            t0, t1 = fixes[a].tst, fixes[b].tst
            before = [k for k in range(lo, a) if t0 - fixes[k].tst <= self.window_s]
            after = [k for k in range(b + 1, hi) if fixes[k].tst - t1 <= self.window_s]
            up_side, up_km = leg(before)
            down_side, down_km = leg(after)
            if max(up_km, down_km) < self.min_leg_km:
                continue
            legs = [k for k in before + after if in_corr[k]] + g
            runs.append({
                "tst": int(t0),
                "up": up_side if up_km >= self.min_leg_km else None,
                "down": down_side if down_km >= self.min_leg_km else None,
                "span": (fixes[min(legs)].tst, fixes[max(legs)].tst),
            })
        return runs


def load_routes(data_dir=DATA_DIR):
    with open(os.path.join(data_dir, "routes.json"), encoding="utf-8") as fh:
        return [Route(c, data_dir) for c in json.load(fh)]


# ---------------------------------------------------------------------------
# Per-timeline analysis
# ---------------------------------------------------------------------------
class Stream:
    """One timeline's points with flight flags, thinned driving pairs and the
    polylines/flights the map pipeline would draw."""

    def __init__(self, name, pts):
        self.name = name
        self.pts = pts
        fixes = [p.fix for p in pts]
        self.flying, _, _ = track.classify_flights(fixes, FLIGHT_PARAMS)
        self.ground = [i for i, fl in enumerate(self.flying) if not fl]
        self.ground_tst = [pts[i].fix.tst for i in self.ground]

        # Same accuracy/thinning/flight rules as track.detect_flights, so the
        # distances match the map's stats for the same range.
        self.pairs = []  # (i, j, km) between consecutive kept ground fixes
        last = None
        last_mode = None
        for i, (f, fl) in enumerate(zip(fixes, self.flying)):
            if f.acc is not None and f.acc >= FLIGHT_PARAMS.acc_max_m:
                continue
            gap = (track.haversine_km(fixes[last].lat, fixes[last].lon, f.lat, f.lon)
                   if last is not None else 0.0)
            if last is not None and gap * 1000 <= FLIGHT_PARAMS.min_dist_m:
                continue
            mode = fl or gap > FLIGHT_PARAMS.entry_jump_km
            if last is not None and not mode and not last_mode:
                self.pairs.append((last, i, gap))
            last, last_mode = i, mode

        tracker = track.DeviceTracker(FLIGHT_PARAMS)
        inc = tracker.feed(fixes, final=True)
        self.driving_lines = inc.driving_lines
        self.flights = tracker.flights


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
def _local(tst, tz):
    return datetime.fromtimestamp(tst, tz)


# A label for one point ("near X") may reach further than a place count does.
LABEL_MAX_KM = 100.0


def _place_dict(gaz, lat, lon):
    p = gaz.nearest(lat, lon, max_km=LABEL_MAX_KM)
    return p.as_dict() if p else None


def _cell(lat, lon, deg):
    return (round(lat / deg), round(lon / deg))


def _thin(fixes, max_points):
    if len(fixes) <= max_points:
        return fixes
    step = len(fixes) / (max_points - 1)
    return [fixes[min(len(fixes) - 1, round(k * step))] for k in range(max_points - 1)] + [fixes[-1]]


def _coords(fixes):
    return [[round(f.lon, 5), round(f.lat, 5)] for f in fixes]


def _lines(streams, t0, t1, max_points=TRACK_MAX_POINTS):
    """Ground track between t0 and t1 as polylines [[lon, lat], ...], split at
    gaps and jumps so nothing is drawn across a flight or a dead phone."""
    lines = []
    for s in streams:
        k = bisect.bisect_left(s.ground_tst, t0)
        cur, last = [], None
        while k < len(s.ground) and s.ground_tst[k] <= t1:
            f = s.pts[s.ground[k]].fix
            k += 1
            if f.acc is not None and f.acc >= TRACK_ACC_MAX_M:
                continue
            if last is not None and (f.tst - last.tst > TRACK_GAP_S or track.haversine_km(
                    last.lat, last.lon, f.lat, f.lon) > TRACK_JUMP_KM):
                lines.append(cur)
                cur = []
            cur.append(f)
            last = f
        lines.append(cur)
    lines = [ln for ln in lines if len(ln) >= 2]
    total = sum(len(ln) for ln in lines)
    if total > max_points:
        lines = [_thin(ln, max(2, len(ln) * max_points // total)) for ln in lines]
    return [_coords(ln) for ln in lines]


def _day_span(d, tz):
    start = datetime(d.year, d.month, d.day, tzinfo=tz)
    nxt = start + timedelta(days=1)
    return start.timestamp(), datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz).timestamp()


def _drives(stream):
    """Chains of contiguous driving pairs. Returns [(km, start_i, end_i, top_vel)]."""
    pts = stream.pts
    out = []
    cur = None
    for i, j, km in stream.pairs:
        a, b = pts[i].fix, pts[j].fix
        dt = b.tst - a.tst
        stopped = dt > STOP_MIN_S and km / (dt / 3600) < STOP_KMH if dt > 0 else False
        if dt > DRIVE_GAP_S or stopped:
            if cur:
                out.append(cur)
            cur = None
            continue
        if cur is not None and cur[2] == i:
            cur = (cur[0] + km, cur[1], j, max(cur[3], b.vel))
        else:
            if cur:
                out.append(cur)
            cur = (km, i, j, max(a.vel, b.vel))
    if cur:
        out.append(cur)
    return [d for d in out if d[0] >= DRIVE_MIN_KM and d[3] >= DRIVE_MIN_TOP_KMH]


def _corroborated_speeds(stream):
    """[(vel, i)] for measured ground fixes whose speed a neighbour backs up."""
    pts = stream.pts
    out = []
    for i in stream.ground:
        p = pts[i]
        f = p.fix
        if not p.measured or f.vel <= 0 or f.vel > SPEED_MAX_KMH:
            continue
        if f.acc is not None and f.acc > SPEED_ACC_MAX_M:
            continue
        ok = False
        for k in (i - 1, i + 1):
            if not 0 <= k < len(pts) or stream.flying[k]:
                continue
            g = pts[k].fix
            dt = abs(g.tst - f.tst)
            if dt == 0 or dt > SPEED_NEIGHBOR_S:
                continue
            disp = track.haversine_km(f.lat, f.lon, g.lat, g.lon) / (dt / 3600)
            if disp >= 0.5 * f.vel or (pts[k].measured and g.vel >= 0.7 * f.vel):
                ok = True
                break
        if ok:
            out.append((f.vel, i))
    return out


def _traffic(stream):
    """[(start_tst, seconds, a, b)] spent crawling in a car between highway-speed fixes."""
    pts = stream.pts
    fast = [pts[i].fix.tst for i in stream.ground
            if pts[i].measured and pts[i].fix.vel >= TRAFFIC_FAST_KMH]
    if not fast:
        return []
    out = []
    g = stream.ground
    fi = 0
    for a_i, b_i in zip(g, g[1:]):
        a, b = pts[a_i], pts[b_i]
        if not (a.measured and b.measured):
            continue
        if "automotive" not in a.motion or "automotive" not in b.motion:
            continue
        dt = b.fix.tst - a.fix.tst
        if dt <= 0 or dt > TRAFFIC_MAX_PAIR_S:
            continue
        if a.fix.vel >= TRAFFIC_SLOW_KMH or b.fix.vel >= TRAFFIC_SLOW_KMH:
            continue
        disp = track.haversine_km(a.fix.lat, a.fix.lon, b.fix.lat, b.fix.lon) / (dt / 3600)
        if disp >= TRAFFIC_SLOW_KMH:
            continue
        while fi < len(fast) and fast[fi] < a.fix.tst - TRAFFIC_CONTEXT_S:
            fi += 1
        before = fi < len(fast) and fast[fi] < a.fix.tst
        after = any(b.fix.tst < t <= b.fix.tst + TRAFFIC_CONTEXT_S
                    for t in fast[fi:fi + 400])
        if before and after:
            out.append((a.fix.tst, dt, a.fix, b.fix))
    return out


def summarize(streams, year, tz, gaz, routes):
    """
    streams: [Stream] for one account, already cut to the year. Returns the
    personal summary dict (no geometry) and the driving polylines.
    """
    start_ts, end_ts = year_bounds(year, tz)
    all_pts = [p for s in streams for p in s.pts]
    days = {_local(p.fix.tst, tz).date() for p in all_pts}

    # -- distance by day/month/weekday/hour --------------------------------
    by_day = defaultdict(float)
    by_hour = [0.0] * 24
    ground_km = 0.0
    for s in streams:
        for i, j, km in s.pairs:
            dt = _local(s.pts[i].fix.tst, tz)
            by_day[dt.date()] += km
            by_hour[dt.hour] += km
            ground_km += km
    by_month = [0.0] * 12
    by_weekday = [0.0] * 7
    for d, km in by_day.items():
        by_month[d.month - 1] += km
        by_weekday[d.weekday()] += km
    busiest = max(by_day.items(), key=lambda kv: kv[1]) if by_day else None

    # -- drives --------------------------------------------------------------
    drives = []
    for s in streams:
        for km, i, j, top in _drives(s):
            drives.append((km, s.pts[i].fix, s.pts[j].fix, s))
    longest = max(drives, key=lambda d: d[0]) if drives else None
    late_night = sum(1 for _, a, _, _ in drives if _local(a.tst, tz).hour < 4)

    # -- speed ---------------------------------------------------------------
    all_speeds = [(v, s, i) for s in streams for v, i in _corroborated_speeds(s)]
    # A train speeding up or slowing down passes through car speeds, so the
    # time around any train-speed fix is left out of the road figures.
    rail_tst = sorted(s.pts[i].fix.tst for v, s, i in all_speeds if v > ROAD_MAX_KMH)

    def near_rail(t):
        k = bisect.bisect_left(rail_tst, t - RAIL_WINDOW_S)
        return k < len(rail_tst) and rail_tst[k] <= t + RAIL_WINDOW_S

    speeds = [x for x in all_speeds
              if x[0] <= ROAD_MAX_KMH and not near_rail(x[1].pts[x[2]].fix.tst)]
    top = max(speeds, key=lambda x: x[0]) if speeds else None
    rail = max((x for x in all_speeds if x[0] > ROAD_MAX_KMH), key=lambda x: x[0], default=None)
    days_over = {_local(s.pts[i].fix.tst, tz).date() for v, s, i in speeds if v >= KMH_80MPH}
    measured_moving = sorted(
        b.fix.tst - a.fix.tst
        for s in streams for a, b in zip(s.pts, s.pts[1:])
        if a.measured and b.measured and a.fix.vel > 30 and b.fix.vel > 30)
    median_gap = statistics.median(measured_moving) if measured_moving else None

    # -- traffic ---------------------------------------------------------------
    has_motion = any(p.motion for p in all_pts)
    jams = [j for s in streams for j in _traffic(s)]
    traffic_by_day = defaultdict(float)
    for t, sec, _, _ in jams:
        traffic_by_day[_local(t, tz).date()] += sec
    worst_jam = max(traffic_by_day.items(), key=lambda kv: kv[1]) if traffic_by_day else None

    # -- altitude --------------------------------------------------------------
    high = None
    for s in streams:
        for i in s.ground:
            p = s.pts[i]
            if not p.measured or p.fix.alt >= FLIGHT_PARAMS.entry_alt_m:
                continue
            if (p.vac is not None and p.vac > 30) or (p.fix.acc is not None and p.fix.acc > 100):
                continue
            if high is None or p.fix.alt > high.alt:
                high = p.fix

    # -- flights ---------------------------------------------------------------
    flights = [fl for s in streams for fl in s.flights if fl["distance_km"] >= 50]
    longest_flight = max(flights, key=lambda f: f["distance_km"]) if flights else None

    # -- places ----------------------------------------------------------------
    ground_fixes = [s.pts[i].fix for s in streams for i in s.ground
                    if s.pts[i].fix.acc is None or s.pts[i].fix.acc < 500]
    cell_days = defaultdict(set)   # every ground fix
    stop_days = defaultdict(set)   # fixes slow enough to be a stop
    for f in ground_fixes:
        c = _cell(f.lat, f.lon, PLACE_CELL_DEG)
        d = _local(f.tst, tz).date()
        cell_days[c].add(d)
        if f.vel < STOP_FIX_KMH:
            stop_days[c].add(d)
    place_days = defaultdict(set)
    place_obj = {}
    stopped = set()
    for c, ds in cell_days.items():
        p = gaz.nearest(c[0] * PLACE_CELL_DEG, c[1] * PLACE_CELL_DEG)
        if p is None:
            continue
        place_obj[p.key] = p
        if c in stop_days:
            place_days[p.key] |= stop_days[c]
            stopped.add(p.key)
    states = sorted({(p.cc, p.admin1) for p in place_obj.values() if p.admin1})
    countries = sorted({(p.cc, p.country) for p in place_obj.values()})
    top_places = sorted(place_days, key=lambda k: (-len(place_days[k]), k))[:5]

    # -- home and furthest point -----------------------------------------------
    nights = defaultdict(set)
    for f in ground_fixes:
        lt = _local(f.tst, tz)
        if 1 <= lt.hour < 5:
            nights[_cell(f.lat, f.lon, HOME_CELL_DEG)].add(lt.date())
    if not nights:
        for f in ground_fixes:
            nights[_cell(f.lat, f.lon, HOME_CELL_DEG)].add(_local(f.tst, tz).date())
    furthest = None
    home_place = None
    if nights:
        hy, hx = max(nights, key=lambda c: len(nights[c]))
        home = (hy * HOME_CELL_DEG, hx * HOME_CELL_DEG)
        hp = gaz.nearest(*home)
        home_place = hp.key if hp else None
        for f in ground_fixes:
            d = track.haversine_km(home[0], home[1], f.lat, f.lon)
            if furthest is None or d > furthest[0]:
                furthest = (d, f)

    # -- routes ----------------------------------------------------------------
    route_stats = {}
    for r in routes:
        runs = []
        for s in streams:
            ground = [s.pts[i].fix for i in s.ground
                      if s.pts[i].fix.acc is None or s.pts[i].fix.acc < 200]
            for run in r.runs(ground):
                a, b = run.pop("span")
                run["track"] = _lines([s], a, b, max_points=120)
                runs.append(run)
        runs.sort(key=lambda x: x["tst"])
        months = [0] * 12
        wd = [0] * 7
        for run in runs:
            lt = _local(run["tst"], tz)
            months[lt.month - 1] += 1
            wd[lt.weekday()] += 1
        climbs = Counter(run["up"] for run in runs if run["up"])
        route_stats[r.id] = {
            "name": r.name,
            "finish": r.finish["name"],
            "finish_point": [r.finish["lon"], r.finish["lat"]],
            "runs": len(runs),
            "by_month": months,
            "by_weekday": wd,
            "climbs": {s["id"]: climbs.get(s["id"], 0) for s in r.sides},
            "sides": {s["id"]: s["name"] for s in r.sides},
            "first_tst": runs[0]["tst"] if runs else None,
            "last_tst": runs[-1]["tst"] if runs else None,
            "list": runs,
        }

    def drive_dict(d):
        km, a, b, s = d
        return {"distance_km": round(km, 1), "start_tst": int(a.tst), "end_tst": int(b.tst),
                "from": _place_dict(gaz, a.lat, a.lon), "to": _place_dict(gaz, b.lat, b.lon),
                "track": _lines([s], a.tst, b.tst)}

    def speed_track(stream, f):
        """The drive the top speed happened on, or the 40 minutes around it."""
        for km, a, b, s in drives:
            if s is stream and a.tst <= f.tst <= b.tst:
                return _lines([s], a.tst, b.tst)
        return _lines([stream], f.tst - SPEED_TRACK_S, f.tst + SPEED_TRACK_S)

    def jam_map(day):
        lo, hi = _day_span(day, tz)
        todays = [j for j in jams if lo <= j[0] < hi]
        if not todays:
            return [], []
        t0 = min(j[0] for j in todays) - TRAFFIC_TRACK_S
        t1 = max(j[3].tst for j in todays) + TRAFFIC_TRACK_S
        return _lines(streams, t0, t1), [_coords([j[2], j[3]]) for j in todays]

    top_fix = top[1].pts[top[2]].fix if top else None
    jam_track, jam_segments = jam_map(worst_jam[0]) if worst_jam else ([], [])

    summary = {
        "year": year,
        "tz": str(tz),
        "range": {"from": int(start_ts), "to": int(end_ts)},
        "coverage": {
            "points": len(all_pts),
            "days_tracked": len(days),
            "first_tst": int(min(p.fix.tst for p in all_pts)) if all_pts else None,
            "last_tst": int(max(p.fix.tst for p in all_pts)) if all_pts else None,
            "median_moving_gap_s": round(median_gap) if median_gap is not None else None,
            "has_motion": has_motion,
        },
        "ground": {
            "distance_km": round(ground_km, 1),
            "days_moving": sum(1 for km in by_day.values() if km >= 1),
            "by_month_km": [round(x, 1) for x in by_month],
            "by_weekday_km": [round(x, 1) for x in by_weekday],
            "by_hour_km": [round(x, 1) for x in by_hour],
            "busiest_day": ({"date": busiest[0].isoformat(), "distance_km": round(busiest[1], 1),
                             "track": _lines(streams, *_day_span(busiest[0], tz))}
                            if busiest else None),
            "drives": len(drives),
            "late_night_drives": late_night,
            "longest_drive": drive_dict(longest) if longest else None,
        },
        "speed": {
            "top_kmh": round(top[0], 1) if top else None,
            "top_tst": int(top[1].pts[top[2]].fix.tst) if top else None,
            "top_place": (_place_dict(gaz, top[1].pts[top[2]].fix.lat, top[1].pts[top[2]].fix.lon)
                          if top else None),
            "top_point": [round(top_fix.lon, 5), round(top_fix.lat, 5)] if top else None,
            "top_track": speed_track(top[1], top_fix) if top else [],
            "days_over_80mph": len(days_over),
            "fastest_ground": ({
                "kmh": round(rail[0], 1), "tst": int(rail[1].pts[rail[2]].fix.tst),
                "place": _place_dict(gaz, rail[1].pts[rail[2]].fix.lat,
                                     rail[1].pts[rail[2]].fix.lon),
            } if rail else None),
        },
        "traffic": {
            "available": has_motion,
            "minutes": round(sum(j[1] for j in jams) / 60),
            "worst_day": ({"date": worst_jam[0].isoformat(), "minutes": round(worst_jam[1] / 60),
                           "track": jam_track, "jams": jam_segments}
                          if worst_jam else None),
        },
        "altitude": ({"max_m": round(high.alt), "tst": int(high.tst),
                      "place": _place_dict(gaz, high.lat, high.lon),
                      "point": [round(high.lon, 5), round(high.lat, 5)],
                      "track": _lines(streams, high.tst - ALTITUDE_TRACK_S,
                                      high.tst + ALTITUDE_TRACK_S)} if high else None),
        "flights": {
            "count": len(flights),
            "distance_km": round(sum(f["distance_km"] for f in flights), 1),
            "longest": ({
                "distance_km": round(longest_flight["distance_km"], 1),
                "start_tst": int(longest_flight["start_tst"]),
                "from": _place_dict(gaz, longest_flight["coords"][0][1],
                                    longest_flight["coords"][0][0]),
                "to": _place_dict(gaz, longest_flight["coords"][-1][1],
                                  longest_flight["coords"][-1][0]),
                "coords": [[round(x, 4), round(y, 4)]
                           for x, y in _thin(longest_flight["coords"], 300)],
            } if longest_flight else None),
        },
        "places": {
            "cities": len(stopped),
            "passed_through": len(place_obj) - len(stopped),
            "states": len(states),
            "countries": len(countries),
            "state_list": [{"cc": cc, "name": n} for cc, n in states],
            "country_list": [{"cc": cc, "name": n} for cc, n in countries],
            "top": [dict(place_obj[k].as_dict(), days=len(place_days[k]), home=(k == home_place),
                         lon=place_obj[k].lon, lat=place_obj[k].lat) for k in top_places],
            "keys": sorted(stopped),
            # Town coordinates (GeoNames), aligned with keys.
            "pins": [[place_obj[k].lon, place_obj[k].lat] for k in sorted(stopped)],
            "heat": [[round(c[1] * PLACE_CELL_DEG, 2), round(c[0] * PLACE_CELL_DEG, 2), len(ds)]
                     for c, ds in sorted(cell_days.items(), key=lambda kv: -len(kv[1]))
                     [:HEAT_MAX_CELLS]],
        },
        "furthest": ({
            "distance_km": round(furthest[0], 1),
            "tst": int(furthest[1].tst),
            "lat": round(furthest[1].lat, 3),
            "lon": round(furthest[1].lon, 3),
            "place": _place_dict(gaz, furthest[1].lat, furthest[1].lon),
            "track": _lines(streams, *_day_span(_local(furthest[1].tst, tz).date(), tz)),
        } if furthest else None),
        "routes": route_stats,
        "by_day_km": {d.isoformat(): round(km, 1) for d, km in sorted(by_day.items())},
    }
    lines = [ln for s in streams for ln in s.driving_lines]
    return summary, lines


# ---------------------------------------------------------------------------
# New roads: this year's corridor minus everything before it
# ---------------------------------------------------------------------------
def _parts(geom):
    return track._polygon_parts(geom)


def new_roads(year_geom, prior_geom):
    """(Feature or None, area_km2) of corridor first driven this year."""
    if year_geom is None or year_geom.is_empty:
        return None, 0.0
    diff = year_geom if prior_geom is None or prior_geom.is_empty \
        else year_geom.difference(prior_geom)
    keep = []
    area = 0.0
    for part in _parts(diff):
        a, perim = _GEOD.geometry_area_perimeter(part)
        a = abs(a)
        # Mean width ~ 2 * area / perimeter; slivers along old corridors are thin.
        if perim <= 0 or 2 * a / perim < NEW_ROADS_MIN_WIDTH_M:
            continue
        keep.extend(_parts(part.simplify(NEW_ROADS_OUT_SIMPLIFY_DEG)))
        area += a
    if not keep:
        return None, 0.0
    geom = MultiPolygon(keep)
    feat = {"type": "Feature", "properties": {},
            "geometry": json.loads(json.dumps(mapping(geom)),
                                   parse_float=lambda s: round(float(s), 5))}
    return feat, area / 1e6


# ---------------------------------------------------------------------------
# Group stats
# ---------------------------------------------------------------------------
def contributes(summary):
    return (summary["coverage"]["days_tracked"] >= 14
            and summary["ground"]["distance_km"] >= 50)


def group_summary(summaries, year, k=None):
    """
    Totals over the contributing accounts. Any figure with fewer than k
    contributors is withheld (None); nothing is attributable to a person.
    Returns (public dict, private dict of per-metric value lists for ranks).
    """
    k = MIN_GROUP if k is None else k
    rows = [s for s in summaries if contributes(s)]
    n = len(rows)

    def gated(count, value):
        return value if count >= k else None

    by_day = defaultdict(lambda: [0.0, 0])
    for s in rows:
        for d, km in s["by_day_km"].items():
            if km >= 1:
                by_day[d][0] += km
                by_day[d][1] += 1
    busiest = max(((d, v[0]) for d, v in by_day.items() if v[1] >= k),
                  key=lambda x: x[1], default=None)
    by_month = [round(sum(s["ground"]["by_month_km"][m] for s in rows), 1) for m in range(12)]

    visitors = Counter(key for s in rows for key in s["places"]["keys"])
    coords = {}
    for s in rows:
        coords.update(zip(s["places"]["keys"], s["places"].get("pins", [])))
    top_cities = []
    for key, c in visitors.most_common():
        if c < k or len(top_cities) >= 10:
            break
        cc, admin1, name = key.split("|", 2)
        city = {"name": name, "admin1": admin1, "cc": cc, "visitors": c}
        if key in coords:
            city["lon"], city["lat"] = coords[key]
        top_cities.append(city)

    route_out = {}
    for rid in sorted({r for s in rows for r in s["routes"]}):
        drivers = [s for s in rows if s["routes"].get(rid, {}).get("runs")]
        any_row = next(s for s in rows if rid in s["routes"])
        months = [sum(s["routes"][rid]["by_month"][m] for s in drivers) for m in range(12)]
        route_out[rid] = {
            "name": any_row["routes"][rid]["name"],
            "finish": any_row["routes"][rid]["finish"],
            "drivers": gated(len(drivers), len(drivers)),
            "runs": gated(len(drivers), sum(s["routes"][rid]["runs"] for s in drivers)),
            "by_month": gated(len(drivers), months),
        }

    flyers = [s for s in rows if s["flights"]["count"]]
    motion = [s for s in rows if s["traffic"]["available"]]
    public = {
        "year": year,
        "contributors": n,
        "min_group": k,
        "ground_km": gated(n, round(sum(s["ground"]["distance_km"] for s in rows), 1)),
        "drives": gated(n, sum(s["ground"]["drives"] for s in rows)),
        "by_month_km": gated(n, by_month),
        "busiest_day": {"date": busiest[0], "distance_km": round(busiest[1], 1)} if busiest else None,
        "flights": gated(len(flyers), sum(s["flights"]["count"] for s in flyers)),
        "flight_km": gated(len(flyers), round(sum(s["flights"]["distance_km"] for s in flyers), 1)),
        "traffic_hours": gated(len(motion),
                               round(sum(s["traffic"]["minutes"] for s in motion) / 60, 1)),
        "cities": gated(n, len(visitors)),
        "states": gated(n, len({(x["cc"], x["name"]) for s in rows
                                for x in s["places"]["state_list"]})),
        "countries": gated(n, len({x["cc"] for s in rows for x in s["places"]["country_list"]})),
        "top_cities": top_cities,
        "new_roads_km2": gated(n, round(sum(s.get("new_roads", {}).get("area_km2", 0)
                                            for s in rows), 1)),
        "routes": route_out,
    }
    private = {
        "ground_km": sorted(s["ground"]["distance_km"] for s in rows),
        "cities": sorted(s["places"]["cities"] for s in rows),
        "routes": {rid: sorted(s["routes"].get(rid, {}).get("runs", 0) for s in rows)
                   for rid in route_out},
    }
    return public, private


RANK_BUCKETS = (1, 5, 10, 25, 50)
RANK_MIN_CONTRIBUTORS = 5


def rank_bucket(value, values):
    """'Top N%' bucket for value among values, or None outside the top half
    or when the group is too small for a rank to stay vague."""
    if not value or len(values) < RANK_MIN_CONTRIBUTORS:
        return None
    above = sum(1 for v in values if v > value)
    pct = 100.0 * (above + 1) / len(values)
    for b in RANK_BUCKETS:
        if pct <= b:
            return b
    return None


def ranks_for(summary, private):
    if not private or not contributes(summary):
        return {}
    out = {
        "ground_km": rank_bucket(summary["ground"]["distance_km"], private["ground_km"]),
        "cities": rank_bucket(summary["places"]["cities"], private["cities"]),
    }
    for rid, values in private.get("routes", {}).items():
        out[f"route:{rid}"] = rank_bucket(summary["routes"].get(rid, {}).get("runs", 0), values)
    return {k: v for k, v in out.items() if v is not None}


# ---------------------------------------------------------------------------
# Fetching and computing one account
# ---------------------------------------------------------------------------
_routes = None


def routes():
    global _routes
    if _routes is None:
        _routes = load_routes()
    return _routes


def tz():
    return ZoneInfo(TZ_NAME)


def _fetch_device(user, device, start_ts, end_ts, progress):
    """(points in the year, recorder-covered day buckets, has history before the year)."""
    months = recorder.list_rec_months(user, device)
    if not months:
        return [], set(), False
    first_utc = datetime.fromtimestamp(start_ts, timezone.utc)
    # A .rec file from a month before the year's first UTC month is all
    # earlier history; for that boundary month itself the fixes decide.
    earlier = tuple(months[0]) < (first_utc.year, first_utc.month)
    lo = max(datetime.fromtimestamp(start_ts, timezone.utc) - timedelta(days=1),
             recorder.month_start(*months[0]))
    hi = min(datetime.fromtimestamp(end_ts, timezone.utc) + timedelta(days=1),
             recorder.month_start(*months[-1]) + timedelta(days=32))
    raw = []
    windows = list(recorder.windows(lo, hi, 30)) if lo < hi else []
    if progress is not None:
        progress["total"] += len(windows)
    with ThreadPoolExecutor(max_workers=4) as pool:
        for pts in pool.map(lambda w: recorder.fetch_points(user, device, *w), windows):
            raw.extend(pts)
            if progress is not None:
                progress["done"] += 1
    pts = points_from_raw(raw)
    covered = imports.covered_buckets([p.fix for p in pts])
    earlier = earlier or any(p.fix.tst < start_ts for p in pts)
    return [p for p in pts if start_ts <= p.fix.tst < end_ts], covered, earlier


def _prior_geometry(username, devices, sources, imports_fp, before_ts, progress=None):
    """The all-history driving corridor up to before_ts, from the track cache."""
    spec = track_cache.Spec("track", username, devices, None, before_ts, NEW_ROADS_BUFFER_M,
                            import_sources=sources, imports_fp=imports_fp)
    lock = track_cache._lock_for(spec.key)
    with lock:
        entry = track_cache.load_entry(spec)
        if entry is None:
            entry = track_cache.Entry(spec)
            if progress is not None:
                # track_cache.update reports its own progress on the entry.
                progress["_entry"] = entry
            track_cache.update(entry, time.time())
            track_cache.save_entry(entry)
    return entry.driving


def compute_personal(username, devices, sources, imports_fp, year, progress=None):
    zone = tz()
    start_ts, end_ts = year_bounds(year, zone)
    end_ts = min(end_ts, time.time() + 60)
    user = username.lower()
    if progress is not None:
        progress.update(stage="fetching", done=0, total=0)
    streams = []
    covered = set()
    history_before = False
    by_device = {}
    for device in devices:
        pts, cov, earlier = _fetch_device(user, device, start_ts, end_ts, progress)
        covered |= cov
        history_before |= earlier
        if pts:
            by_device[device] = pts
    if by_device:
        streams.append(Stream(track_cache.RECORDER, recorder.merge_sources(
            by_device, lambda p: p.fix.tst,
            lambda p: p.fix.acc is None or p.fix.acc < FLIGHT_PARAMS.acc_max_m)))
    for source in sources:
        stored = imports.load_fixes(username, source)
        history_before |= any(f.tst < start_ts for f in stored)
        fixes, _ = imports.select(stored, start_ts, True, end_ts, covered)
        if fixes:
            streams.append(Stream(imports.device_name(source), points_from_fixes(fixes)))

    if progress is not None:
        progress.update(stage="summarizing", done=0, total=0)
    summary, lines = summarize(streams, year, zone, places.gazetteer(), routes())

    if progress is not None:
        progress.update(stage="new roads")
    year_geom = None
    if lines:
        polys = track.buffer_polylines(lines, NEW_ROADS_BUFFER_M, track_cache.SIMPLIFY_M,
                                       track_cache.OUT_SIMPLIFY_M)
        year_geom = track.merge_geometry(None, polys)
    prior = (_prior_geometry(username, devices, sources, imports_fp, start_ts, progress)
             if year_geom and history_before else None)
    if progress is not None:
        progress.pop("_entry", None)
        progress.update(stage="finishing")
    feat, area = new_roads(year_geom, prior)
    summary["new_roads"] = {
        "area_km2": round(area, 1),
        # A corridor is 2 * buffer wide, so area / width ~ length of new road.
        "approx_km": round(area / (2 * NEW_ROADS_BUFFER_M / 1000), 1),
        "first_year": not history_before,
        "feature": feat,
    }
    # No recorded or imported history before this year: the account joined
    # this year, so "new" means everything and blank months mean "not yet".
    summary["coverage"]["first_year"] = not history_before
    summary["computed_at"] = int(time.time())
    return summary


# ---------------------------------------------------------------------------
# Cache: one JSON per (user, year); group stats per year
# ---------------------------------------------------------------------------
_lock = threading.Lock()
_running = {}   # key -> progress dict
_errors = {}

# Share of a personal compute each stage takes, measured on real accounts:
# reading the year's fixes dominates, then (first time only) loading every
# earlier year for "new roads". The client shows `overall`, so the bar keeps
# moving through every stage instead of sitting full after the fetch.
_STAGE_SPAN = {
    "queued": (0.0, 0.02),
    "fetching": (0.02, 0.60),
    "summarizing": (0.60, 0.66),
    "new roads": (0.66, 0.97),
    "finishing": (0.97, 0.99),
}


def _fraction(done, total):
    return min(1.0, done / total) if total else 0.0


def _personal_overall(p):
    lo, hi = _STAGE_SPAN.get(p.get("stage"), (0.0, 0.0))
    if p.get("stage") == "fetching":
        sub = _fraction(p.get("done", 0), p.get("total", 0))
    elif p.get("stage") == "new roads":
        entry = p.get("_entry")
        ep = entry.progress if entry is not None else None
        sub = _fraction(ep.get("done", 0), ep.get("total", 0)) if ep else 0.0
    else:
        sub = 0.0
    return lo + (hi - lo) * sub


def _overall(p):
    if p.get("stage") == "accounts":
        sub = p.get("_sub")
        cur = _personal_overall(sub) if sub else 0.0
        return _fraction(p.get("done", 0) + cur, p.get("total", 0))
    return _personal_overall(p)


def _snapshot(p):
    """The progress a client sees: public fields plus `overall` in [0, 1)."""
    if p is None:
        return None
    out = {k: v for k, v in p.items() if not k.startswith("_")}
    out["overall"] = round(min(0.99, _overall(p)), 3)
    return out


def _fingerprint(devices, sources, imports_fp):
    return json.dumps([WRAPPED_VERSION, TZ_NAME, sorted(devices), sorted(sources), imports_fp,
                       track_cache.PARAMS_FINGERPRINT])


def _personal_path(username, year):
    return os.path.join(CACHE_DIR, username, f"wrapped-{year}.json")


def _group_path(year):
    # Usernames cannot contain "_", so this never collides with a user dir.
    return os.path.join(CACHE_DIR, "_group", f"wrapped-{year}.json")


def _read(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, ValueError):
        return None


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, separators=(",", ":"))
    os.replace(tmp, path)


def _fresh(saved_at, year):
    if year < datetime.now(tz()).year:
        return True  # a finished year only changes with new imports (fingerprint)
    return time.time() - saved_at < TTL_SECONDS


def load_personal(username, devices, sources, imports_fp, year):
    """Cached summary regardless of age, or None if missing/outdated."""
    data = _read(_personal_path(username, year))
    if not data or data.get("fingerprint") != _fingerprint(devices, sources, imports_fp):
        return None
    return data


def _start(key, target, *args):
    """Run target(progress, *args) in a thread unless key is already running."""
    with _lock:
        if key in _running:
            return False
        progress = {"stage": "queued", "done": 0, "total": 0}
        _running[key] = progress

    def run():
        try:
            target(progress, *args)
        except Exception as e:  # noqa: BLE001 - surfaced to the client as a 502
            log.exception("wrapped: %s failed", key)
            _errors[key] = str(e)
        finally:
            with _lock:
                _running.pop(key, None)

    threading.Thread(target=run, daemon=True).start()
    return True


def _compute_and_save(progress, username, devices, sources, imports_fp, year):
    t0 = time.time()
    summary = compute_personal(username, devices, sources, imports_fp, year, progress)
    progress["stage"] = "finishing"
    _write(_personal_path(username, year), {
        "fingerprint": _fingerprint(devices, sources, imports_fp),
        "saved_at": time.time(),
        "summary": summary,
    })
    log.info("wrapped: %s %d computed in %.1fs", username, year, time.time() - t0)
    return summary


def get_personal(username, devices, sources, imports_fp, year, refresh=False):
    """
    ("ok", summary) | ("computing", progress) | ("error", message).
    A stale summary is served while a refresh runs in the background.
    """
    key = f"personal:{username}:{year}"
    cached = None if refresh else load_personal(username, devices, sources, imports_fp, year)
    if cached is not None:
        if not _fresh(cached["saved_at"], year):
            _start(key, _compute_and_save, username, devices, sources, imports_fp, year)
        return "ok", cached["summary"]
    with _lock:
        running = _running.get(key)
    if running is not None:
        return "computing", _snapshot(running)
    err = _errors.pop(key, None)
    if err is not None:
        return "error", err
    _start(key, _compute_and_save, username, devices, sources, imports_fp, year)
    with _lock:
        running = _running.get(key)
    return "computing", _snapshot(running)


def _compute_group(progress, accounts, year):
    """accounts: [(username, devices, sources, imports_fp)] for active users."""
    progress.update(stage="accounts", done=0, total=len(accounts))
    summaries = []
    for username, devices, sources, imports_fp in accounts:
        try:
            # The person who opened Wrapped usually has their own compute
            # running already: follow it rather than doing it twice.
            key = f"personal:{username}:{year}"
            deadline = time.time() + PERSONAL_WAIT_S
            while time.time() < deadline:
                with _lock:
                    running = _running.get(key)
                if running is None:
                    break
                progress["_sub"] = running
                time.sleep(1)
            cached = load_personal(username, devices, sources, imports_fp, year)
            if cached is not None and _fresh(cached["saved_at"], year):
                summaries.append(cached["summary"])
            elif devices or sources:
                sub = {"stage": "queued", "done": 0, "total": 0}
                progress["_sub"] = sub
                summaries.append(_compute_and_save(sub, username, devices, sources,
                                                   imports_fp, year))
        except Exception:  # noqa: BLE001 - one bad account must not sink the group
            log.exception("wrapped: group skipped %s", username)
        progress.pop("_sub", None)
        progress["done"] += 1
    public, private = group_summary(summaries, year)
    for r in routes():
        if r.id in public["routes"]:
            public["routes"][r.id]["line"] = r.lines
            public["routes"][r.id]["finish_point"] = [r.finish["lon"], r.finish["lat"]]
    public["computed_at"] = int(time.time())
    _write(_group_path(year), {"saved_at": time.time(), "public": public, "private": private})


def load_group(year):
    return _read(_group_path(year))


def clear_group():
    """Drop the stored group totals of every year; they are recomputed on demand."""
    for path in glob.glob(os.path.join(CACHE_DIR, "_group", "wrapped-*.json")):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def is_computing(username):
    """True while this account's summary, or a group total that may include it, is computed."""
    prefix = f"personal:{username}:".lower()
    with _lock:
        return any(k.startswith("group:") or k.lower().startswith(prefix) for k in _running)


def get_group(accounts_fn, year, refresh=False):
    """accounts_fn() lists the accounts; only called when a compute starts."""
    key = f"group:{year}"
    cached = None if refresh else load_group(year)
    if cached is not None:
        if not _fresh(cached["saved_at"], year):
            _start(key, _compute_group, accounts_fn(), year)
        return "ok", cached["public"]
    with _lock:
        running = _running.get(key)
    if running is not None:
        return "computing", _snapshot(running)
    err = _errors.pop(key, None)
    if err is not None:
        return "error", err
    _start(key, _compute_group, accounts_fn(), year)
    with _lock:
        running = _running.get(key)
    return "computing", _snapshot(running)
