"""
Summaries behind /api/admin/*: what a phone last reported, whether its uploads
are being accepted, and how good the recorded fixes are. Nothing here returns
coordinates except fix_rows().
"""

import difflib
import statistics
from datetime import datetime

import activity
import recorder
import track_cache

DAY_S = 86400
QUIET_AFTER_S = 2 * DAY_S
MAX_ROWS_PER_DEVICE = 3000

# OwnTracks monitoring modes that do not record movement.
IDLE_MODES = {-1: "Quiet", 0: "Manual"}

REJECTIONS = {
    activity.UNKNOWN_USER: "the username does not exist",
    activity.WRONG_PASSWORD: "the password is wrong",
    activity.INACTIVE: "the account is deactivated",
    activity.NO_CREDENTIALS: "no username and password were sent",
}


def _received_at(point):
    raw = point.get("isorcv")
    if not raw:
        return None
    try:
        return int(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def is_accurate(point):
    acc = point.get("acc")
    return acc is None or acc < track_cache.FLIGHT_PARAMS.acc_max_m


def last_report(row):
    """A device's newest fix without its position."""
    return {k: row.get(k) for k in ("device", "tst", "acc", "batt", "bs", "conn", "m")}


def _ago(seconds):
    if seconds >= 2 * DAY_S:
        return f"{int(seconds // DAY_S)} days"
    hours = int(seconds // 3600)
    return "hour" if hours <= 1 else f"{hours} hours"


def diagnose(is_active, reports, sign_ins, since, now):
    """Likely problems in plain words, most important first."""
    if not is_active:
        return ["The account is deactivated, so every upload and sign-in is rejected."]
    problems = []
    uploads = [s for s in sign_ins if s["kind"] == activity.UPLOAD]
    accepted = max((s["last_at"] for s in uploads if s["outcome"] == activity.OK), default=0)
    rejected = max((s for s in uploads if s["outcome"] in REJECTIONS),
                   key=lambda s: s["last_at"], default=None)
    if rejected and rejected["last_at"] > accepted:
        problems.append(f"The latest upload was rejected: {REJECTIONS[rejected['outcome']]}.")
    newest = max((r for r in reports if r.get("tst")), key=lambda r: r["tst"], default=None)
    if newest is None:
        if accepted:
            problems.append("Uploads are accepted, but no location has been stored. The app may "
                            "be sending only status messages, or lack location permission.")
        elif not rejected:
            problems.append(f"No location stored, and no upload attempt in the {_ago(now - since)} "
                            "since attempts have been recorded. The phone is probably not set up, "
                            "or not sending.")
        return problems
    if now - newest["tst"] > QUIET_AFTER_S:
        text = f"The newest location is {_ago(now - newest['tst'])} old."
        if accepted > newest["tst"] + QUIET_AFTER_S:
            text += " Uploads are still accepted, so the phone may have lost location permission."
        problems.append(text)
    if newest.get("m") in IDLE_MODES:
        problems.append(f"{newest['device']} is in {IDLE_MODES[newest['m']]} mode, "
                        "which does not record movement.")
    if not is_accurate(newest):
        problems.append(f"The newest fix is only accurate to {round(newest['acc'])} m, so the map "
                        "ignores it. Precise Location may be off.")
    return problems


def similar_username(name, usernames):
    by_lower = {u.lower(): u for u in usernames}
    match = difflib.get_close_matches(name, by_lower, n=1, cutoff=0.75)
    return by_lower[match[0]] if match else None


def summarize(by_device, tz):
    """Per-device totals and per-day counts for the raw recorder points given."""
    winners = {}
    for rank, _ in recorder.pick_sources(by_device, lambda p: p["tst"], is_accurate).values():
        winners[rank[-1]] = winners.get(rank[-1], 0) + 1
    out = []
    for device, points in by_device.items():
        days = {}
        for p in points:
            days.setdefault(datetime.fromtimestamp(p["tst"], tz).date().isoformat(), []).append(p)
        delays = [r - p["tst"] for p in points if (r := _received_at(p)) is not None]
        out.append({
            "device": device,
            "hours_used": winners.get(device, 0),
            "median_delay_s": round(statistics.median(delays)) if delays else None,
            **_quality(points),
            "days": [{"day": day, **_quality(ps)} for day, ps in sorted(days.items(), reverse=True)],
        })
    return out


def _quality(points):
    times = sorted(p["tst"] for p in points)
    accs = [p["acc"] for p in points if p.get("acc") is not None]
    return {
        "points": len(points),
        "accurate": sum(map(is_accurate, points)),
        "median_acc_m": round(statistics.median(accs)) if accs else None,
        "longest_gap_s": max((b - a for a, b in zip(times, times[1:])), default=None),
    }


def fix_rows(by_device):
    """The newest raw fixes of each device, oldest first. `used` marks the ones
    from the device the map picks for that hour."""
    used = {(rank[-1], hour) for hour, (rank, _) in recorder.pick_sources(
        by_device, lambda p: p["tst"], is_accurate).items()}
    rows = []
    for device, points in by_device.items():
        for p in sorted(points, key=lambda p: p["tst"])[-MAX_ROWS_PER_DEVICE:]:
            row = {k: p.get(k) for k in
                   ("tst", "lat", "lon", "acc", "vel", "alt", "batt", "conn", "m", "t")}
            row.update(device=device, received=_received_at(p),
                       used=is_accurate(p) and (device, recorder.source_bucket(p["tst"])) in used)
            rows.append(row)
    rows.sort(key=lambda r: r["tst"])
    return rows
