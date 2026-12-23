"""
Recorder fixes of finished months, kept on disk so a new filter or corridor
width does not download the whole history again.

Files live under TRACK_CACHE_DIR/<username>/points/, one per device and UTC
month. Only a first build reads them; incremental updates always ask the
recorder. A month is refetched when it could have gained fixes:

- after TRACK_CLOSED_TTL_SECONDS, like any closed range;
- when the device was still behind the end of the month at fetch time and has
  reported something newer since (a phone uploading its backlog);
- after clear(), which a forced refresh and a late-upload rebuild call.
"""

import hashlib
import logging
import os
import pickle
import shutil
import threading
import time
from datetime import timedelta

import recorder
import track

log = logging.getLogger("point_cache")

VERSION = 1
# Leaves phones time to upload the last days of a month before it is stored.
SETTLE = timedelta(days=2)
# The recorder reads from/to at minute granularity; fetch wider, bound by tst.
MARGIN = timedelta(hours=1)


def _dir(user_dir):
    return os.path.join(user_dir, "points")


def _path(user_dir, device, start):
    # Device names come from the phone and are not safe path segments.
    name = hashlib.sha256(device.encode()).hexdigest()[:16]
    return os.path.join(_dir(user_dir), f"{name}-{start:%Y-%m}.pkl")


def cacheable(end, now):
    return end + SETTLE <= now


def clear(user_dir):
    shutil.rmtree(_dir(user_dir), ignore_errors=True)


def _load(path, end_ts, newest, ttl):
    try:
        with open(path, "rb") as fh:
            data = pickle.load(fh)
        if data["version"] != VERSION or time.time() - data["fetched_at"] >= ttl:
            return None
        was = data["newest"]
        if newest is None or was is None or (was < end_ts and newest != was):
            return None
        return [track.Fix(*f) for f in data["fixes"]]
    except FileNotFoundError:
        return None
    except Exception as e:
        log.warning("point_cache: unreadable %s: %s", path, e)
        return None


def month_fixes(user_dir, user, device, start, end, newest, ttl):
    """Fixes with start <= tst < end for one whole month. newest is the tst of
    the device's latest fix, or None if unknown, which bypasses the cache."""
    path = _path(user_dir, device, start)
    fixes = _load(path, end.timestamp(), newest, ttl)
    if fixes is not None:
        return fixes
    fetched_at = time.time()
    lo, hi = start.timestamp(), end.timestamp()
    fixes = [f for f in track.fixes_from_points(
        recorder.fetch_points(user, device, start - MARGIN, end + MARGIN)) if lo <= f.tst < hi]
    if newest is not None:
        # Two builds can store the same month at once.
        tmp = f"{path}.{threading.get_ident()}.tmp"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(tmp, "wb") as fh:
                pickle.dump({"version": VERSION, "fetched_at": fetched_at, "newest": newest,
                             "fixes": [tuple(f) for f in fixes]}, fh, pickle.HIGHEST_PROTOCOL)
            os.replace(tmp, path)
        except OSError as e:
            log.warning("point_cache: could not store %s: %s", path, e)
    return fixes
