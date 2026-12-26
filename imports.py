"""
Imported location history that is not in the OwnTracks recorder.

An account can hold any number of imports, each added and removed on its own.
Every import has one file pair under IMPORT_DIR/<username>/: <id>.pkl holds the
Fix list, <id>.json the metadata that /api/me/imports lists. An id is the
import's source (its file format) plus a random suffix; ids without a suffix
are valid too.

Files are only combined when they are read (load_fixes), so removing one always
leaves exactly what the others say. The combined history of a source enters the
track pipeline as a pseudo-device named "import:<source>" (see
track_cache.update); a fix is dropped for any UTC day on which the recorder
holds a fix, so OwnTracks wins wherever it was recording. Photos are the
exception: they are merged into the finished track (google_photos.py), on days
neither the recorder nor another import covers.
"""

import json
import logging
import os
import pickle
import re
import secrets
import threading
import time
from functools import lru_cache

from config import Config

log = logging.getLogger("imports")

IMPORT_DIR = Config.IMPORT_DIR
PHOTOS = "google-photos"
# Sources dense enough to be folded into the track like a device.
TRACK_SOURCES = ("google-timeline",)
SOURCES = TRACK_SOURCES + (PHOTOS,)
DEVICE_PREFIX = "import:"
# Coverage granularity for "OwnTracks already has data here".
OVERLAP_BUCKET_S = 86400

_SAFE_USERNAME = re.compile(r'^[A-Za-z0-9-]{1,64}$')
_IMPORT_ID = re.compile(r'(%s)(?:-[0-9a-f]{8})?' % '|'.join(SOURCES))
_lock = threading.Lock()
_meta_cache = {}


def device_name(source):
    return DEVICE_PREFIX + source


def is_import_device(device):
    return device.startswith(DEVICE_PREFIX)


def usernames():
    """Every user with at least one stored import."""
    try:
        names = os.listdir(IMPORT_DIR)
    except FileNotFoundError:
        return []
    return sorted(n for n in names if _SAFE_USERNAME.match(n) and list_imports(n))


def _user_dir(username):
    if not _SAFE_USERNAME.match(username):
        raise ValueError("username is not a safe path segment")
    return os.path.join(IMPORT_DIR, username)


def is_import_id(import_id):
    return _IMPORT_ID.fullmatch(import_id) is not None


def source_of(import_id):
    return _IMPORT_ID.fullmatch(import_id).group(1)


def _paths(username, import_id):
    if not is_import_id(import_id):
        raise ValueError("not an import id")
    base = os.path.join(_user_dir(username), import_id)
    return base + ".pkl", base + ".json"


def _read_meta(username):
    out = {}
    try:
        names = os.listdir(_user_dir(username))
    except FileNotFoundError:
        return out
    for name in names:
        import_id, ext = os.path.splitext(name)
        if ext != ".json" or not is_import_id(import_id):
            continue
        try:
            with open(os.path.join(_user_dir(username), name)) as fh:
                out[import_id] = dict(json.load(fh), id=import_id)
        except Exception as e:
            log.warning("imports: unreadable meta %s/%s: %s", username, name, e)
    return out


def list_imports(username):
    """{id: meta} for every stored import; cached per user."""
    with _lock:
        meta = _meta_cache.get(username)
        if meta is None:
            meta = _meta_cache[username] = _read_meta(username)
        return dict(meta)


def sources(username):
    return sorted({source_of(i) for i in list_imports(username)})


def track_sources(username):
    """Sources that count as recorded history. Photos do not: they only
    add to the account's own map and stats, never to Wrapped or shared shapes."""
    return [s for s in sources(username) if s in TRACK_SOURCES]


def fingerprint(username):
    """Changes whenever the user's imports change; part of every cache key."""
    meta = list_imports(username)
    return "|".join(f"{i}:{meta[i].get('imported_at', 0)}" for i in sorted(meta))


def _forget(username):
    with _lock:
        _meta_cache.pop(username, None)
    _combined.cache_clear()


def add(username, source, fixes, meta, name=None):
    """Store a new import next to the existing ones. Returns its metadata."""
    if source not in SOURCES:
        raise ValueError("unknown import source")
    import_id = f"{source}-{secrets.token_hex(4)}"
    pkl, js = _paths(username, import_id)
    os.makedirs(os.path.dirname(pkl), exist_ok=True)
    row = dict(meta, id=import_id, source=source, name=name, imported_at=int(time.time()))
    _write_fixes(pkl, fixes)
    tmp = js + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(row, fh)
    os.replace(tmp, js)
    _forget(username)
    return row


def delete(username, import_id):
    """True if an import was removed."""
    removed = False
    for path in _paths(username, import_id):
        try:
            os.remove(path)
            removed = True
        except FileNotFoundError:
            pass
    _forget(username)
    return removed


def _write_fixes(pkl, fixes):
    tmp = pkl + ".tmp"
    with open(tmp, "wb") as fh:
        pickle.dump([tuple(f) for f in fixes], fh, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(tmp, pkl)


def _load_one(username, import_id):
    """One import's fixes. An import stored before speeds were estimated is
    upgraded in place on first load."""
    import google_timeline
    from track import Fix
    pkl, _ = _paths(username, import_id)
    try:
        with open(pkl, "rb") as fh:
            fixes = [Fix(*f) for f in pickle.load(fh)]
    except FileNotFoundError:
        return []
    if source_of(import_id) not in TRACK_SOURCES:
        return fixes
    upgraded = google_timeline.with_speeds(fixes)
    if upgraded is not fixes:
        _write_fixes(pkl, upgraded)
        log.info("imports: estimated speeds for %s/%s", username, import_id)
    return upgraded


def _fullest_per_day(files):
    """Each UTC day from the file with the most fixes on it. Two exports of the
    same days differ slightly, so mixing them would zigzag between both."""
    best = {}
    for fixes in files:
        days = {}
        for f in fixes:
            days.setdefault(bucket(f.tst), []).append(f)
        for day, day_fixes in days.items():
            if len(day_fixes) > len(best.get(day, ())):
                best[day] = day_fixes
    return [f for day in sorted(best) for f in best[day]]


@lru_cache(maxsize=8)
def _combined(username, source, _fingerprint):
    import google_photos
    meta = list_imports(username)
    ids = sorted((i for i in meta if source_of(i) == source),
                 key=lambda i: (meta[i].get("imported_at", 0), i))
    files = [_load_one(username, i) for i in ids]
    if len(files) < 2:
        return files[0] if files else []
    return google_photos.combine(files) if source == PHOTOS else _fullest_per_day(files)


def load_fixes(username, source):
    """The user's imports from one source as a single history sorted by tst.
    The list is shared between callers and must not be changed."""
    return _combined(username, source, fingerprint(username))


def bucket(tst):
    return int(tst // OVERLAP_BUCKET_S)


def covered_buckets(fixes, into=None):
    """Add the overlap buckets the recorder fixes fall in. Mutates and returns into."""
    if into is None:
        into = set()
    for f in fixes:
        into.add(bucket(f.tst))
    return into


def select(fixes, lower, lower_inclusive, upper, covered):
    """Imported fixes inside the window whose bucket the recorder does not
    cover. Returns (kept, skipped_count)."""
    kept, skipped = [], 0
    for f in fixes:
        if f.tst > upper:
            break
        if lower is not None and (f.tst < lower or (f.tst == lower and not lower_inclusive)):
            continue
        if bucket(f.tst) in covered:
            skipped += 1
            continue
        kept.append(f)
    return kept, skipped
