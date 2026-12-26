"""
Read-only client for the OwnTracks Recorder HTTP API on the internal docker
network. Every caller must pass a `from`: the recorder defaults an omitted
`from` to "now minus 6 hours", not to the start of history.
"""

import base64
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from config import Config

RECORDER_URL = Config.RECORDER_URL.rstrip('/')
RECORDER_TIMEOUT = Config.RECORDER_TIMEOUT
# "user:password" for reaching the recorder through the public ForwardAuth
# route (local testing against production); unset on the docker network.
RECORDER_AUTH = Config.RECORDER_AUTH

# An account's devices are usually several apps on one phone (the WhereHaveIBeen
# iOS app and OwnTracks), so only one of them is used at a time: in each UTC
# hour, the one with the most accurate fixes. Any of them can go dark for hours,
# so none is preferred outright; the iOS app only wins ties.
APP_DEVICE_PREFIX = "whib-"
SOURCE_BUCKET_S = 3600

_REC_MONTH = re.compile(r'(\d{4})-(\d{2})\.rec$')
_TIME_FMT = "%Y-%m-%dT%H:%M:%S"


class RecorderError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def is_app_device(device):
    return device.lower().startswith(APP_DEVICE_PREFIX)


def source_bucket(tst):
    return int(tst // SOURCE_BUCKET_S)


def pick_sources(by_device, tst, accurate):
    """
    Choose one device per hour. by_device maps device -> items; tst(item) and
    accurate(item) read an item. Returns {hour: (rank, items)} ascending by
    hour, items being the winner's. Ranks of the same hour compare: a higher
    one wins it.
    """
    best = {}
    for device, items in by_device.items():
        hours = {}
        for item in items:
            hours.setdefault(source_bucket(tst(item)), []).append(item)
        for hour, group in hours.items():
            count = len({tst(item) for item in group if accurate(item)})
            rank = (count, is_app_device(device), device)
            if hour not in best or rank > best[hour][0]:
                best[hour] = (rank, group)
    return dict(sorted(best.items()))


def merge_sources(by_device, tst, accurate):
    """The winning devices' items as one timeline, ascending by hour."""
    return [item for _, group in pick_sources(by_device, tst, accurate).values()
            for item in group]


def get(path, **params):
    url = RECORDER_URL + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url)
    if RECORDER_AUTH:
        token = base64.b64encode(RECORDER_AUTH.encode()).decode()
        req.add_header("Authorization", f"Basic {token}")
    try:
        with urllib.request.urlopen(req, timeout=RECORDER_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RecorderError(f"recorder returned HTTP {e.code} for {path}", status=e.code) from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise RecorderError(f"recorder request failed for {path}: {e}") from e


def list_users():
    return get("/api/0/list").get("results", [])


def list_devices(user):
    try:
        return get("/api/0/list", user=user).get("results", [])
    except RecorderError as e:
        if e.status == 404:
            return []
        raise


def last_fixes(user):
    """Newest fix per device, as returned by /api/0/last (one row per device)."""
    rows = get("/api/0/last", user=user)
    return rows if isinstance(rows, list) else []


def last_fixes_all():
    """last_fixes for every user at once; rows carry `username` in lowercase."""
    rows = get("/api/0/last")
    return rows if isinstance(rows, list) else []


def list_rec_months(user, device):
    """Months with stored data for a device, as (year, month) tuples, ascending."""
    try:
        files = get("/api/0/list", user=user, device=device).get("results", [])
    except RecorderError as e:
        if e.status == 404:
            return []
        raise
    months = set()
    for name in files:
        m = _REC_MONTH.search(str(name))
        if m:
            months.add((int(m.group(1)), int(m.group(2))))
    return sorted(months)


def fetch_points(user, device, from_dt, to_dt):
    """Raw points for one window. format=json is the only format carrying acc/vel/alt/tst."""
    data = get(
        "/api/0/locations",
        user=user, device=device,
        **{"from": from_dt.strftime(_TIME_FMT), "to": to_dt.strftime(_TIME_FMT)},
        format="json",
    )
    return data.get("data", [])


def windows(start, end, step_days):
    """Consecutive [start, end] datetime windows of at most step_days covering the range."""
    step = timedelta(days=step_days)
    while start < end:
        stop = min(start + step, end)
        yield start, stop
        start = stop


def month_start(year, month):
    return datetime(year, month, 1, tzinfo=timezone.utc)
