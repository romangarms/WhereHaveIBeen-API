"""
Per-user track and heatmap cache behind /api/me/track and /api/me/heatmap.

Entries live under TRACK_CACHE_DIR/<username>/<key>.pkl with an index.json
per user. Open-ended entries (no `to`) keep the streaming DeviceTracker state
so a request only fetches points newer than latest_tst and unions the new
corridor pieces into the stored geometry. Closed entries are computed once and
expire after TRACK_CLOSED_TTL_SECONDS because late uploads can add points to
a past range.

Imported history (imports.py) joins each entry as pseudo-devices named
"import:<source>". Their fixes are fed after the recorder's for the same
window, skipping every overlap bucket (UTC day) the recorder has a fix in, so
OwnTracks wins wherever it was recording. The imports fingerprint is part of
the cache key, so changing an import starts a fresh entry. Photos are not
folded in: payload() derives their part from the entry's covered days and
merges it into the geometry, flights and stats.

The recorder devices are merged into one timeline, using in each UTC hour the
device with the most accurate fixes (recorder.pick_sources), and that timeline
feeds a single tracker, so a device going dark leaves no gap for a straight
line to be drawn across. In an open-ended entry an hour is only folded in once
it has been over for SETTLE_S; until then its fixes sit in entry.pending, which
is chosen afresh on every update and drawn on top when serializing. If a late
upload changes the outcome of an hour already folded in, it cannot be taken
back out, so update raises StaleEntry and the entry is rebuilt.
"""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import pickle
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import shapely
from shapely.geometry import mapping

import google_photos
import imports
import point_cache
import recorder
import regions
import track
from config import Config

log = logging.getLogger("track_cache")

CACHE_DIR = Config.TRACK_CACHE_DIR
CLOSED_TTL_SECONDS = Config.TRACK_CLOSED_TTL_SECONDS
MAX_ENTRIES_PER_USER = Config.TRACK_MAX_ENTRIES_PER_USER
INLINE_WINDOW_DAYS = Config.TRACK_INLINE_WINDOW_DAYS
MIN_REFRESH_SECONDS = Config.TRACK_MIN_REFRESH_SECONDS

# Imported points are far sparser than the recorder's, so wider slices keep
# each batch large enough to buffer in parallel.
IMPORT_WINDOW_DAYS = 180
# Windows are fetched concurrently (I/O bound) and consumed in order.
FETCH_WORKERS = 4
# Part of every ETag. Bump when payload() changes, or browsers keep the old
# body until the account records something new.
PAYLOAD_VERSION = 3
# The recorder reads from/to as UTC but at minute granularity; fetch wider and
# bound by tst exactly.
FETCH_MARGIN = timedelta(days=1)
# How long after an hour ends its devices get to upload into it before the
# hour's source is decided.
SETTLE_S = 30 * 60
# Tracker holding the merged recorder timeline.
RECORDER = "recorder"
SIMPLIFY_M = 15.0
OUT_SIMPLIFY_M = 30.0
DEFAULT_BUFFER_M = 500
MIN_BUFFER_M, MAX_BUFFER_M = 100, 5000
RETRY_AFTER_SECONDS = 1
COORD_DECIMALS = 6

FLIGHT_PARAMS = track.DEFAULT_FLIGHT_PARAMS
PARAMS_FINGERPRINT = "|".join(str(x) for x in [
    "track-v8", SIMPLIFY_M, OUT_SIMPLIFY_M, track.HEATMAP_CELL_DEG, track.CHUNK_KM, track.DENSIFY_KM,
    FLIGHT_PARAMS.entry_kmh, FLIGHT_PARAMS.entry_alt_m, FLIGHT_PARAMS.entry_jump_km,
    FLIGHT_PARAMS.exit_kmh, FLIGHT_PARAMS.lookback_s, FLIGHT_PARAMS.stale_s,
    FLIGHT_PARAMS.acc_max_m, FLIGHT_PARAMS.min_dist_m,
])

_SAFE_USERNAME = re.compile(r'^[A-Za-z0-9-]{1,64}$')

_meta_lock = threading.Lock()
_key_locks = {}
_computing = {}
_errors = {}
_entries = {}
_indexes = {}


class StaleEntry(Exception):
    """A late upload changed the outcome of an hour that is already folded in."""


def _accurate(f):
    return f.acc is None or f.acc < FLIGHT_PARAMS.acc_max_m


class Spec:
    """Identifies one cache entry."""

    def __init__(self, kind, username, devices, from_ts=None, to_ts=None, buffer_m=None,
                 import_sources=(), imports_fp=""):
        if not _SAFE_USERNAME.match(username):
            raise ValueError("username is not a safe path segment")
        self.kind = kind
        self.username = username
        self.devices = sorted(devices)
        self.photos = imports.PHOTOS in import_sources
        self.import_sources = sorted(s for s in import_sources if s != imports.PHOTOS)
        self.from_ts = from_ts
        self.to_ts = to_ts
        self.buffer_m = buffer_m if kind == "track" else None
        raw = json.dumps([username, self.devices, self.buffer_m, from_ts, to_ts, kind,
                          PARAMS_FINGERPRINT, imports_fp])
        self.key = hashlib.sha256(raw.encode()).hexdigest()[:24]

    @property
    def tracker_names(self):
        return [RECORDER] + [imports.device_name(s) for s in self.import_sources]

    @property
    def open_ended(self):
        return self.to_ts is None

    @property
    def all_time(self):
        return self.from_ts is None and self.to_ts is None

    def index_row(self):
        return {"kind": self.kind, "devices": self.devices, "buffer_m": self.buffer_m,
                "from": self.from_ts, "to": self.to_ts}


class Entry:
    def __init__(self, spec):
        self.spec = spec
        self.created_at = time.time()
        self.computed_at = None
        self.latest_tst = None
        self.earliest_tst = None
        self.import_stats = {s: {"points": 0, "skipped": 0} for s in spec.import_sources}
        # Rank of the device folded in for each hour, the fixes of hours still
        # undecided, and the newest fix fetched per device.
        self.sources = {}
        self.pending = []
        self.device_latest = {}
        # UTC days some source better than photos has a fix on.
        self.covered_days = set()
        # In-memory only: when the recorder last confirmed there is nothing
        # newer, and the serialized response for the current content.
        self.checked_at = 0.0
        self.body = None
        self.progress = None
        self.trackers = {d: track.DeviceTracker(FLIGHT_PARAMS) for d in spec.tracker_names}
        self.driving = None
        self.flights_buffer = None
        self.driving_area = 0.0
        self.flights_area = 0.0
        self.visited = regions.visited(())
        self.cells = {}

    def to_disk(self):
        return {
            "fingerprint": PARAMS_FINGERPRINT,
            "created_at": self.created_at,
            "computed_at": self.computed_at,
            "latest_tst": self.latest_tst,
            "earliest_tst": self.earliest_tst,
            "import_stats": self.import_stats,
            "sources": self.sources,
            "pending": [tuple(f) for f in self.pending],
            "device_latest": self.device_latest,
            "covered_days": self.covered_days,
            "trackers": {d: t.to_state() for d, t in self.trackers.items()},
            "driving": shapely.to_wkb(self.driving) if self.driving is not None else None,
            "flights_buffer": (shapely.to_wkb(self.flights_buffer)
                               if self.flights_buffer is not None else None),
            "driving_area": self.driving_area,
            "flights_area": self.flights_area,
            "visited": tuple(self.visited),
            "cells": self.cells,
        }

    @classmethod
    def from_disk(cls, spec, data):
        if data.get("fingerprint") != PARAMS_FINGERPRINT:
            return None
        e = cls(spec)
        e.created_at = data["created_at"]
        e.computed_at = data["computed_at"]
        e.latest_tst = data["latest_tst"]
        e.earliest_tst = data.get("earliest_tst")
        e.import_stats = data.get("import_stats", e.import_stats)
        e.sources = data["sources"]
        e.pending = [track.Fix(*f) for f in data["pending"]]
        e.device_latest = data["device_latest"]
        e.covered_days = data.get("covered_days", set())
        e.checked_at = e.computed_at or 0.0
        e.trackers = {d: track.DeviceTracker.from_state(s, FLIGHT_PARAMS)
                      for d, s in data["trackers"].items()}
        e.driving = shapely.from_wkb(data["driving"]) if data["driving"] else None
        e.flights_buffer = (shapely.from_wkb(data["flights_buffer"])
                            if data["flights_buffer"] else None)
        e.driving_area = data["driving_area"]
        e.flights_area = data["flights_area"]
        e.visited = regions.Visited(*data["visited"])
        e.cells = data["cells"]
        return e


# ---------------------------------------------------------------------------
# Disk layout
# ---------------------------------------------------------------------------
def _user_dir(username):
    return os.path.join(CACHE_DIR, username)


def _entry_path(spec):
    return os.path.join(_user_dir(spec.username), spec.key + ".pkl")


def _index_path(username):
    return os.path.join(_user_dir(username), "index.json")


def _atomic_write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def _index(username):
    """Index dict for a user; loaded once and kept in memory. Call under _meta_lock."""
    idx = _indexes.get(username)
    if idx is None:
        try:
            with open(_index_path(username)) as fh:
                idx = json.load(fh)
        except FileNotFoundError:
            idx = {}
        except Exception as e:
            log.warning("track_cache: unreadable index for %s: %s", username, e)
            idx = {}
        _indexes[username] = idx
    return idx


def _write_index(username):
    _atomic_write(_index_path(username), json.dumps(_indexes[username]).encode())


def _touch(spec):
    with _meta_lock:
        row = _index(spec.username).get(spec.key)
        if row is not None:
            row["last_access"] = time.time()
            _write_index(spec.username)


def load_entry(spec):
    entry = _entries.get(spec.key)
    if entry is not None:
        return entry
    try:
        with open(_entry_path(spec), "rb") as fh:
            entry = Entry.from_disk(spec, pickle.load(fh))
    except FileNotFoundError:
        return None
    except Exception as e:
        log.warning("track_cache: unreadable entry %s: %s", spec.key, e)
        return None
    if entry is not None:
        _entries[spec.key] = entry
    return entry


def save_entry(entry):
    spec = entry.spec
    _atomic_write(_entry_path(spec), pickle.dumps(entry.to_disk(), protocol=pickle.HIGHEST_PROTOCOL))
    _entries[spec.key] = entry
    with _meta_lock:
        idx = _index(spec.username)
        row = idx.get(spec.key) or spec.index_row()
        row["last_access"] = time.time()
        row["computed_at"] = entry.computed_at
        idx[spec.key] = row
        _evict_locked(spec.username, keep=spec.key)
        _write_index(spec.username)


def delete_entry(spec):
    _entries.pop(spec.key, None)
    with _meta_lock:
        idx = _index(spec.username)
        if idx.pop(spec.key, None) is not None:
            _write_index(spec.username)
    try:
        os.remove(_entry_path(spec))
    except FileNotFoundError:
        pass


def clear_user(username):
    """Drop every cached entry for a user, on disk and in memory."""
    with _meta_lock:
        idx = _index(username)
        keys = list(idx)
        idx.clear()
        for key in keys:
            _entries.pop(key, None)
            try:
                os.remove(os.path.join(_user_dir(username), key + ".pkl"))
            except FileNotFoundError:
                pass
        if keys:
            _write_index(username)


def forget_user(username):
    """Drop what is held in memory for an account whose files are gone."""
    with _meta_lock:
        for name in [n for n in _indexes if n.lower() == username.lower()]:
            del _indexes[name]
        for key, entry in list(_entries.items()):
            if entry.spec.username.lower() == username.lower():
                _entries.pop(key, None)


def is_computing(username):
    return any(e.spec.username.lower() == username.lower() for e in list(_computing.values()))


def _evict_locked(username, keep):
    idx = _index(username)
    while len(idx) > MAX_ENTRIES_PER_USER:
        candidates = [k for k in idx if k != keep]
        if not candidates:
            return
        smaller = [k for k in candidates
                   if not (idx[k]["from"] is None and idx[k]["to"] is None)]
        pool = smaller or candidates
        victim = min(pool, key=lambda k: idx[k].get("last_access", 0))
        idx.pop(victim)
        _entries.pop(victim, None)
        try:
            os.remove(os.path.join(_user_dir(username), victim + ".pkl"))
        except FileNotFoundError:
            pass


# ---------------------------------------------------------------------------
# Compute
# ---------------------------------------------------------------------------
def _dt(ts):
    return datetime.fromtimestamp(ts, timezone.utc)


def iso(ts):
    return _dt(ts).strftime("%Y-%m-%dT%H:%M:%SZ")


def _apply(entry, inc):
    """Buffer new polylines into the stored geometry. Areas are recomputed
    once by the caller when the batch is complete."""
    changed = False
    if inc.driving_lines:
        polys = track.buffer_polylines(inc.driving_lines, entry.spec.buffer_m,
                                       SIMPLIFY_M, OUT_SIMPLIFY_M)
        entry.driving = track.merge_geometry(entry.driving, polys)
        changed = True
    if inc.flight_lines:
        polys = track.buffer_polylines(inc.flight_lines, entry.spec.buffer_m,
                                       SIMPLIFY_M, OUT_SIMPLIFY_M)
        entry.flights_buffer = track.merge_geometry(entry.flights_buffer, polys)
        changed = True
    return changed


def _month_windows(start, end):
    """[start, end) split at UTC month boundaries."""
    while start < end:
        stop = min(end, (start.replace(day=1) + timedelta(days=32)).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0))
        yield start, stop
        start = stop


def _newest_by_device(user):
    try:
        return {r.get("device"): r.get("tst") for r in recorder.last_fixes(user)}
    except recorder.RecorderError as e:
        log.warning("track_cache: last-fix lookup failed for %s: %s", user, e)
        return {}


def _import_windows(fixes, lower, upper):
    """[start, end) tst windows of IMPORT_WINDOW_DAYS spanning the fixes in
    range, so an import folds in and reports progress in slices like the
    recorder instead of as one step."""
    inside = [f.tst for f in fixes if f.tst <= upper and (lower is None or f.tst >= lower)]
    if not inside:
        return []
    step = IMPORT_WINDOW_DAYS * 86400
    end = inside[-1] + 1
    return [(s, min(s + step, end)) for s in range(int(inside[0]), int(end), step)]


def update(entry, now_ts):
    """Fetch every point newer than the entry knows about and fold it in."""
    spec = entry.spec
    t0 = time.time()
    upper = spec.to_ts if spec.to_ts is not None else now_ts
    # Imports are static, so past the first update there is nothing to add
    # from before latest_tst.
    if entry.latest_tst is not None:
        lower, lower_inclusive = entry.latest_tst, False
    else:
        lower, lower_inclusive = spec.from_ts, True
    user = spec.username.lower()
    latest = entry.latest_tst
    earliest = entry.earliest_tst
    covered = set()
    import_days = set()
    next_hour = max(entry.sources) + 1 if entry.sources else None
    settled_hour = recorder.source_bucket(now_ts - SETTLE_S) if spec.open_ended else None
    pending = []
    device_latest = dict(entry.device_latest)
    fetched = 0

    # Drawn in one go at the end: dissolving once is much cheaper than growing
    # the geometry window by window, and buffering keeps every core busy.
    drawn = track.Increment()

    def fold(name, fixes):
        if spec.kind == "track":
            drawn.extend(entry.trackers[name].feed(fixes))
        else:
            track.add_heat_cells(fixes, entry.cells, FLIGHT_PARAMS.acc_max_m)

    def extent(fixes):
        nonlocal latest, earliest
        latest = fixes[-1].tst if latest is None else max(latest, fixes[-1].tst)
        earliest = fixes[0].tst if earliest is None else min(earliest, fixes[0].tst)

    # Each device is read from the first undecided hour, or from its own newest
    # fix when it lags behind: a backlog it uploads later starts there.
    spans, recorded = {}, {}
    for device in spec.devices:
        months = recorder.list_rec_months(user, device)
        if not months:
            continue
        recorded[device] = set(months)
        start = recorder.month_start(*months[0])
        seen = entry.device_latest.get(device)
        if seen is not None and next_hour is not None:
            start = max(start, _dt(min(seen, next_hour * recorder.SOURCE_BUCKET_S)))
        elif spec.from_ts is not None:
            start = max(start, _dt(spec.from_ts))
        # .rec files are per month, so nothing exists past the last one.
        end = min(_dt(upper), recorder.month_start(*months[-1]) + timedelta(days=32))
        if start >= end:
            continue
        # Whole days, so every hour is counted in full.
        start = (start - FETCH_MARGIN).replace(hour=0, minute=0, second=0, microsecond=0)
        spans[device] = (start, end + FETCH_MARGIN)
    plan = []
    # Only a first build may use stored months: an incremental one is looking
    # for exactly the late fixes they could be missing.
    newest = _newest_by_device(user) if spans and entry.computed_at is None else {}

    def fetch(device, s, e):
        month = recorder.month_start(s.year, s.month)
        month_end = next(_month_windows(month, month + timedelta(days=32)))[1]
        if (newest.get(device) is not None and (s.year, s.month) in recorded[device]
                and point_cache.cacheable(month_end, _dt(now_ts))):
            return point_cache.month_fixes(_user_dir(spec.username), user, device, month,
                                           month_end, newest[device], CLOSED_TTL_SECONDS)
        return track.fixes_from_points(recorder.fetch_points(user, device, s, e))

    if spans:
        for ws, we in _month_windows(min(s for s, _ in spans.values()),
                                     max(e for _, e in spans.values())):
            jobs = [(d, max(ws, s), min(we, e)) for d, (s, e) in spans.items() if s < we and e > ws]
            if jobs:
                plan.append((ws.timestamp(), we.timestamp(), jobs))

    import_fixes = {s: imports.load_fixes(spec.username, s) for s in spec.import_sources}
    import_windows = {s: _import_windows(f, lower, upper) for s, f in import_fixes.items()}
    entry.progress = {"stage": "fetching", "done": 0,
                      "total": (sum(len(jobs) for _, _, jobs in plan)
                                + sum(len(w) for w in import_windows.values()) + 1)}
    try:
        with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
            submitted = [(ws, we, [(d, pool.submit(fetch, d, s, e))
                                   for d, s, e in jobs]) for ws, we, jobs in plan]
            for ws, we, jobs in submitted:
                by_device = {}
                for device, future in jobs:
                    fixes = future.result()
                    # Fixes outside the range (the fetch margin) still prove
                    # the recorder was running that day.
                    imports.covered_buckets(fixes, covered)
                    fixes = [f for f in fixes if ws <= f.tst < we and f.tst <= upper
                             and (spec.from_ts is None or f.tst >= spec.from_ts)]
                    if fixes:
                        by_device[device] = fixes
                        device_latest[device] = max(
                            fixes[-1].tst, device_latest.get(device, fixes[-1].tst))
                        extent(fixes)
                    entry.progress["done"] += 1

                ready, ranks = [], {}
                for hour, (rank, fixes) in recorder.pick_sources(
                        by_device, lambda f: f.tst, _accurate).items():
                    if next_hour is not None and hour < next_hour:
                        if hour not in entry.sources or rank > entry.sources[hour]:
                            raise StaleEntry(spec.key)
                    elif settled_hour is not None and hour >= settled_hour:
                        pending.extend(fixes)
                    else:
                        ready.extend(fixes)
                        ranks[hour] = rank
                if ready:
                    fetched += len(ready)
                    fold(RECORDER, ready)
                    entry.sources.update(ranks)

        entry.progress["stage"] = "importing"
        for source in spec.import_sources:
            fixes, skipped = imports.select(import_fixes[source], lower, lower_inclusive,
                                            upper, covered)
            stats = entry.import_stats.setdefault(source, {"points": 0, "skipped": 0})
            stats["points"] += len(fixes)
            stats["skipped"] += skipped
            fetched += len(fixes)
            imports.covered_buckets(fixes, import_days)
            device = imports.device_name(source)
            i = 0
            for _, we in import_windows[source]:
                j = i
                while j < len(fixes) and fixes[j].tst < we:
                    j += 1
                if j > i:
                    extent(fixes[i:j])
                    fold(device, fixes[i:j])
                i = j
                entry.progress["done"] += 1

        entry.progress["stage"] = "building"
        if spec.kind == "track":
            if not spec.open_ended:
                for tracker in entry.trackers.values():
                    drawn.extend(tracker.flush())
            changed = _apply(entry, drawn)
            entry.visited = entry.visited.union(regions.visited(drawn.ground_points))
            if changed or entry.computed_at is None:
                entry.driving_area = track.geometry_area_km2(entry.driving)
                entry.flights_area = track.geometry_area_km2(entry.flights_buffer)
        entry.progress["done"] += 1
    finally:
        entry.progress = None

    entry.latest_tst = latest
    entry.earliest_tst = earliest
    entry.pending = pending
    entry.device_latest = device_latest
    entry.covered_days = entry.covered_days | covered | import_days
    entry.computed_at = now_ts
    entry.checked_at = now_ts
    entry.body = None
    log.info("track_cache: %s %s/%s updated with %d points in %.1fs",
             spec.kind, spec.username, spec.key, fetched, time.time() - t0)


def _settled(entry):
    """Trackers with the undecided hours and pending tail applied, plus the
    geometry and places that adds."""
    if not entry.spec.open_ended:
        return entry.trackers, entry.driving, entry.driving_area, \
            entry.flights_buffer, entry.flights_area, entry.visited
    trackers = {}
    inc = track.Increment()
    for name, tracker in entry.trackers.items():
        piece, settled = tracker.preview(entry.pending if name == RECORDER else ())
        trackers[name] = settled
        inc.extend(piece)
    driving, driving_area = entry.driving, entry.driving_area
    flights, flights_area = entry.flights_buffer, entry.flights_area
    if inc.driving_lines:
        polys = track.buffer_polylines(inc.driving_lines, entry.spec.buffer_m,
                                       SIMPLIFY_M, OUT_SIMPLIFY_M)
        driving = track.merge_geometry(driving, polys)
        driving_area = track.geometry_area_km2(driving)
    if inc.flight_lines:
        polys = track.buffer_polylines(inc.flight_lines, entry.spec.buffer_m,
                                       SIMPLIFY_M, OUT_SIMPLIFY_M)
        flights = track.merge_geometry(flights, polys)
        flights_area = track.geometry_area_km2(flights)
    return trackers, driving, driving_area, flights, flights_area, \
        entry.visited.union(regions.visited(inc.ground_points))


def _feature(geom):
    if geom is None or geom.is_empty:
        return {"type": "Feature", "properties": {}, "geometry": None}
    rounded = shapely.transform(geom, lambda c: np.round(c, COORD_DECIMALS))
    return {"type": "Feature", "properties": {}, "geometry": mapping(rounded)}


def _range(spec, computed_at):
    return {"from": iso(spec.from_ts) if spec.from_ts is not None else None,
            "to": iso(spec.to_ts if spec.to_ts is not None else computed_at)}


def _photo_fixes(entry):
    """(photos to use, how many a better source covers) for the entry's range."""
    spec = entry.spec
    upper = spec.to_ts if spec.to_ts is not None else entry.computed_at
    return imports.select(imports.load_fixes(spec.username, imports.PHOTOS),
                          spec.from_ts, True, upper, entry.covered_days)


def payload(entry):
    spec = entry.spec
    photo_fixes = []
    base = {"range": _range(spec, entry.computed_at),
            "computed_at": int(entry.computed_at),
            "latest_tst": int(entry.latest_tst) if entry.latest_tst is not None else None,
            "earliest_tst": int(entry.earliest_tst) if entry.earliest_tst is not None else None,
            "imports": {s: dict(entry.import_stats.get(s, {"points": 0, "skipped": 0}))
                        for s in spec.import_sources}}
    if spec.photos:
        photo_fixes, skipped = _photo_fixes(entry)
        base["imports"][imports.PHOTOS] = {"points": len(photo_fixes), "skipped": skipped}
        if photo_fixes:
            first, last = int(photo_fixes[0].tst), int(photo_fixes[-1].tst)
            base["earliest_tst"] = min(first, base["earliest_tst"] or first)
            base["latest_tst"] = max(last, base["latest_tst"] or last)
    if spec.kind == "heatmap":
        base["cell_deg"] = track.HEATMAP_CELL_DEG
        cells = track.add_heat_cells(entry.pending, dict(entry.cells), FLIGHT_PARAMS.acc_max_m)
        track.add_heat_cells(google_photos.daily_visits(photo_fixes), cells)
        base["cells"] = [[gx, gy, n] for (gx, gy), n in sorted(cells.items())]
        return base

    trackers, driving, driving_area, flights_buf, flights_area, visited = _settled(entry)
    driving_km = sum(t.driving_km for t in trackers.values())
    flying_km = sum(t.flying_km for t in trackers.values())
    flight_lists = [t.flights for t in trackers.values()]
    if photo_fixes:
        photos = google_photos.layer(photo_fixes, entry.covered_days)
        driving = track.merge_geometry(driving, track.buffer_polylines(
            photos.ground_lines, spec.buffer_m, 0, OUT_SIMPLIFY_M))
        driving_area = track.geometry_area_km2(driving)
        driving_km += photos.route_km
        if photos.flights:
            flights_buf = track.merge_geometry(flights_buf, track.buffer_polylines(
                [fl["coords"] for fl in photos.flights], spec.buffer_m, SIMPLIFY_M, OUT_SIMPLIFY_M))
            flights_area = track.geometry_area_km2(flights_buf)
        flying_km += photos.flight_km
        flight_lists.append(photos.flights)
        visited = visited.union(regions.visited(
            {regions.point_key(f.lon, f.lat) for f in photo_fixes}))
    flights = []
    for legs in flight_lists:
        for fl in legs:
            flights.append({
                "type": "Feature",
                "properties": {"start_tst": int(fl["start_tst"]), "end_tst": int(fl["end_tst"]),
                               "distance_km": round(fl["distance_km"], 1)},
                "geometry": {"type": "LineString",
                             "coordinates": [[round(x, COORD_DECIMALS), round(y, COORD_DECIMALS)]
                                             for x, y in fl["coords"]]},
            })
    flights.sort(key=lambda f: f["properties"]["start_tst"])
    # Imported speeds are estimates that only steer flight detection.
    measured = [t for d, t in trackers.items() if not imports.is_import_device(d)]
    base.update({
        "buffer_m": spec.buffer_m,
        "driving": _feature(driving),
        "flights": {"type": "FeatureCollection", "features": flights},
        "flights_buffer": _feature(flights_buf),
        "stats": {
            "driving": {
                "distance_km": round(driving_km, 1),
                "area_km2": round(driving_area, 1),
                "max_alt_m": round(max([t.max_alt_driving for t in measured] or [0.0]), 1),
                "max_vel_kmh": round(max([t.max_vel_driving for t in measured] or [0.0]), 1),
            },
            "flying": {
                "distance_km": round(flying_km, 1),
                "area_km2": round(flights_area, 1),
                "max_alt_m": round(max([t.max_alt_flying for t in measured] or [0.0]), 1),
                "max_vel_kmh": round(max([t.max_vel_flying for t in measured] or [0.0]), 1),
            },
            "visited": {
                "countries": len(visited.countries), "us_states": len(visited.us_states),
                "country_names": sorted(visited.countries),
                "us_state_names": sorted(regions.STATE_NAMES[s] for s in visited.us_states),
                "territory_names": sorted(visited.territories),
            },
        },
    })
    return base


def response_bytes(entry):
    """JSON body for the entry, built once per content change."""
    if entry.body is None:
        entry.body = json.dumps(payload(entry), separators=(",", ":")).encode()
    return entry.body


def etag(entry):
    """Changes when the entry is recreated (refresh, expiry, new parameters)
    or updated with newer fixes; stable across freshness checks that found
    nothing new. latest_tst would not do: a second device catching up can
    change an hour's source without being the newest."""
    tag = "%d-%s-%d-%d" % (PAYLOAD_VERSION, entry.spec.key, int(entry.created_at), int(entry.computed_at * 1000))
    if entry.spec.photos:
        tag += "-" + "_".join("%g" % c for c in google_photos.CUTOFFS)
    return '"%s"' % tag


def _recorder_has_newer(entry):
    """One cheap /api/0/last call instead of re-fetching the tail windows.
    Any doubt (probe failure, unknown device) counts as "newer" so the full
    path runs."""
    try:
        rows = recorder.last_fixes(entry.spec.username.lower())
    except recorder.RecorderError as e:
        log.warning("track_cache: last-fix probe failed for %s: %s", entry.spec.username, e)
        return True
    from_ts = entry.spec.from_ts
    for row in rows:
        device, tst = row.get("device"), row.get("tst")
        if device not in entry.spec.devices:
            continue
        if tst is None:
            return True
        if from_ts is not None and tst < from_ts:
            continue
        if tst > entry.device_latest.get(device, float("-inf")):
            return True
    return False


def empty_payload(spec, now_ts):
    entry = Entry(spec)
    entry.computed_at = now_ts
    return payload(entry)


# ---------------------------------------------------------------------------
# Request entry point
# ---------------------------------------------------------------------------
def _lock_for(key):
    with _meta_lock:
        lock = _key_locks.get(key)
        if lock is None:
            lock = _key_locks[key] = threading.Lock()
        return lock


def _run_background(entry, lock):
    key = entry.spec.key
    try:
        try:
            update(entry, time.time())
        except StaleEntry:
            log.info("track_cache: rebuilding %s/%s after a late upload",
                     entry.spec.username, key)
            point_cache.clear(_user_dir(entry.spec.username))
            entry = Entry(entry.spec)
            _computing[key] = entry
            update(entry, time.time())
        save_entry(entry)
    except Exception as e:
        log.exception("track_cache: background compute failed for %s", key)
        _errors[key] = str(e)
    finally:
        _computing.pop(key, None)
        lock.release()


def get_or_compute(spec, refresh=False):
    """
    Returns (status, value): status is "ok" (value is the Entry; see
    response_bytes/etag), "computing" (a compute holds the key; value is its
    progress dict or None; poll again) or "error" (a background compute
    failed; value is the message).
    """
    lock = _lock_for(spec.key)
    if not lock.acquire(blocking=False):
        running = _computing.get(spec.key)
        return "computing", dict(running.progress) if running is not None and running.progress else None
    handed_off = False
    try:
        now = time.time()
        if refresh:
            delete_entry(spec)
            point_cache.clear(_user_dir(spec.username))
        entry = load_entry(spec)
        if entry is not None and not spec.open_ended and now - entry.computed_at >= CLOSED_TTL_SECONDS:
            delete_entry(spec)
            entry = None
        if entry is not None and not spec.open_ended:
            _touch(spec)
            return "ok", entry
        if entry is not None and (now - entry.checked_at < MIN_REFRESH_SECONDS
                                  or not _recorder_has_newer(entry)):
            entry.checked_at = now
            _touch(spec)
            return "ok", entry

        if entry is not None:
            window_lower = entry.computed_at
        else:
            window_lower = spec.from_ts
        upper = spec.to_ts if spec.to_ts is not None else now
        inline = window_lower is not None and (upper - window_lower) <= INLINE_WINDOW_DAYS * 86400

        if inline:
            entry = entry or Entry(spec)
            try:
                update(entry, now)
                save_entry(entry)
                return "ok", entry
            except StaleEntry:
                log.info("track_cache: rebuilding %s/%s after a late upload",
                         spec.username, spec.key)
                delete_entry(spec)
                point_cache.clear(_user_dir(spec.username))
                entry = None

        err = _errors.pop(spec.key, None)
        if err is not None:
            return "error", err
        entry = entry or Entry(spec)
        _computing[spec.key] = entry
        handed_off = True
        threading.Thread(target=_run_background, args=(entry, lock), daemon=True).start()
        return "computing", None
    finally:
        if not handed_off:
            lock.release()


def parse_iso(value):
    """ISO 8601 with an offset or Z -> unix seconds. Raises ValueError otherwise."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("timestamp must include a timezone offset or Z")
    return dt.timestamp()
