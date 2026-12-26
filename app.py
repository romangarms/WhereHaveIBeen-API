"""
WhereHaveIBeen User Management API

Provides user registration and ForwardAuth for Traefik to validate
OwnTracks Basic Auth credentials against the SQLite database.
"""

import base64
import hashlib
import json
import logging
import os
import re
import time
from flask import Flask, Response, g, request, jsonify
from datetime import datetime, timezone

# Import our modules
from config import Config

from models import db, User
from auth import hash_password, password_matches, validate_password
import account_data
import activity
import admin
import aggregate
import google_photos
import google_timeline
import imports
import recorder
import track_cache
import wrapped

logging.basicConfig(level=Config.LOG_LEVEL, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

app = Flask(__name__)
app.config.from_object(Config)
app.config['MAX_CONTENT_LENGTH'] = Config.IMPORT_MAX_BYTES

# Initialize database
db.init_app(app)

# In-memory rate limiting store (use Redis in production)
rate_limit_store = {}


def _client_ip():
    """
    Real client IP for rate limiting.

    This service always sits behind Traefik, so request.remote_addr is Traefik's
    internal IP — using it would lump every client into one rate-limit bucket.
    Traefik appends the real peer address as the LAST entry of X-Forwarded-For,
    so we take the rightmost entry (spoof-resistant: a client can prepend fake
    values, but cannot control the entry Traefik adds). Falls back to
    remote_addr if the header is absent (e.g. local/direct access).
    """
    xff = request.headers.get('X-Forwarded-For', '')
    if xff:
        return xff.split(',')[-1].strip()
    return request.remote_addr


def rate_limit_check(ip, endpoint, max_attempts=5, window_minutes=15):
    """
    Simple in-memory rate limiting.
    Returns (allowed: bool, message: str)
    """
    from datetime import timedelta

    key = f"{ip}:{endpoint}"
    now = datetime.utcnow()

    if key in rate_limit_store:
        attempts, window_start = rate_limit_store[key]
        if now - window_start > timedelta(minutes=window_minutes):
            # Reset window
            rate_limit_store[key] = (1, now)
            return True, ""
        elif attempts >= max_attempts:
            return False, "Rate limit exceeded. Try again later."
        else:
            rate_limit_store[key] = (attempts + 1, window_start)
            return True, ""
    else:
        rate_limit_store[key] = (1, now)
        return True, ""


def _rejection(user):
    return activity.WRONG_PASSWORD if user else activity.UNKNOWN_USER


def _record_sign_in(username, outcome, kind):
    activity.record(username, outcome, kind, request.headers.get('User-Agent', ''))


def _basic_auth_user():
    """
    Decode an HTTP Basic Authorization header and return the matching active
    User, or None. Shared by user-facing endpoints (NOT the ForwardAuth gate,
    which is kept separate to avoid touching the isolation-critical path).
    """
    auth_header = request.headers.get('Authorization', '')
    if not auth_header.startswith('Basic '):
        return None
    try:
        decoded = base64.b64decode(auth_header[6:]).decode('utf-8')
        username, password = decoded.split(':', 1)
        # Autofill can add a space; usernames never contain whitespace.
        username = username.strip()
    except (ValueError, UnicodeDecodeError):
        return None
    if not username or not password:
        return None
    user = User.find(username)
    if not user or not password_matches(password, user.password_hash):
        _record_sign_in(username, _rejection(user), activity.VIEW)
        return None
    return user


def _require_user():
    """(user, None) for a valid active Basic-auth user, else (None, error response)."""
    user = _basic_auth_user()
    if user is None:
        resp = jsonify({"error": "Authentication required"})
        resp.headers['WWW-Authenticate'] = 'Basic realm="WhereHaveIBeen"'
        return None, (resp, 401)
    if not user.is_active:
        _record_sign_in(user.username, activity.INACTIVE, activity.VIEW)
        return None, (jsonify({"error": "Account inactive"}), 403)
    _record_sign_in(user.username, activity.OK, activity.VIEW)
    return user, None


def _require_admin():
    user, denied = _require_user()
    if denied:
        return None, denied
    if user.username.lower() not in Config.ADMIN_USERS:
        return None, (jsonify({"error": "Admin access required"}), 403)
    return user, None


class _BadRequest(Exception):
    pass


def _user_devices(user):
    """The recorder's device list for the authenticated user only."""
    return recorder.list_devices(user.username.lower())


def _parse_me_args(user, kind):
    """Build a cache Spec from the query string. Raises _BadRequest."""
    args = request.args
    from_ts = to_ts = None
    try:
        if args.get('from'):
            from_ts = track_cache.parse_iso(args['from'])
        if args.get('to'):
            to_ts = track_cache.parse_iso(args['to'])
    except ValueError as e:
        raise _BadRequest(f"Invalid from/to: {e}")
    if from_ts is not None and to_ts is not None and from_ts > to_ts:
        raise _BadRequest("from must not be after to")

    buffer_m = None
    if kind == 'track':
        raw = args.get('buffer_m', str(track_cache.DEFAULT_BUFFER_M))
        try:
            buffer_m = int(raw)
        except ValueError:
            raise _BadRequest("buffer_m must be an integer")
        buffer_m = max(track_cache.MIN_BUFFER_M, min(track_cache.MAX_BUFFER_M, buffer_m))

    devices = _user_devices(user)
    sources = imports.sources(user.username)
    try:
        return track_cache.Spec(kind, user.username, devices, from_ts, to_ts, buffer_m,
                                import_sources=sources,
                                imports_fp=imports.fingerprint(user.username))
    except ValueError as e:
        raise _BadRequest(str(e))


CACHE_CONTROL = 'private, no-cache'


def _matches_etag(etag):
    """True if the request's If-None-Match names this ETag (weak or strong)."""
    header = request.headers.get('If-None-Match', '')
    tags = [t.strip() for t in header.split(',')]
    return any(t == etag or t == 'W/' + etag or t == '*' for t in tags if t)


def _cached_json(body, etag, refresh):
    """200 with the body, or 304 when the client already holds this ETag.
    refresh=1 always sends the body so a forced recompute is visible."""
    if not refresh and _matches_etag(etag):
        resp = Response(status=304)
    else:
        resp = Response(body, mimetype='application/json')
    resp.headers['ETag'] = etag
    resp.headers['Cache-Control'] = CACHE_CONTROL
    return resp


def _me_endpoint(kind):
    user, denied = _require_user()
    if denied:
        return denied
    return _computed_response(kind, user)


def _computed_response(kind, user):
    try:
        spec = _parse_me_args(user, kind)
    except _BadRequest as e:
        return jsonify({"error": str(e)}), 400
    except recorder.RecorderError as e:
        app.logger.error(f"{kind}: recorder error for {user.username}: {e}")
        return jsonify({"error": "Location recorder unavailable"}), 502

    if not spec.devices and not spec.import_sources and not spec.photos:
        return jsonify(track_cache.empty_payload(spec, time.time())), 200

    refresh = request.args.get('refresh') == '1'
    try:
        status, value = track_cache.get_or_compute(spec, refresh=refresh)
    except recorder.RecorderError as e:
        app.logger.error(f"{kind}: recorder error for {user.username}: {e}")
        return jsonify({"error": "Location recorder unavailable"}), 502
    if status == "computing":
        body = {"status": "computing"}
        if value:
            body["progress"] = value
        resp = jsonify(body)
        resp.headers['Retry-After'] = str(track_cache.RETRY_AFTER_SECONDS)
        return resp, 202
    if status == "error":
        app.logger.error(f"{kind}: compute failed for {user.username}: {value}")
        return jsonify({"error": "Computation failed, retry to start again"}), 502
    return _cached_json(track_cache.response_bytes(value), track_cache.etag(value), refresh)


@app.route('/api/me/devices', methods=['GET'])
def me_devices():
    user, denied = _require_user()
    if denied:
        return denied
    try:
        devices = _user_devices(user)
    except recorder.RecorderError as e:
        app.logger.error(f"devices: recorder error for {user.username}: {e}")
        return jsonify({"error": "Location recorder unavailable"}), 502
    return jsonify({"username": user.username, "devices": devices}), 200


@app.route('/api/me/track', methods=['GET'])
def me_track():
    return _me_endpoint('track')


@app.route('/api/me/heatmap', methods=['GET'])
def me_heatmap():
    return _me_endpoint('heatmap')


IMPORT_NAME_MAX = 100


def _import_rows(username):
    meta = imports.list_imports(username)
    return sorted(meta.values(), key=lambda row: (row.get("imported_at", 0), row["id"]))


@app.route('/api/me/imports', methods=['GET'])
def me_imports():
    user, denied = _require_user()
    if denied:
        return denied
    return jsonify({"imports": _import_rows(user.username)}), 200


def _parse_import(data):
    """(source, fixes, meta) for an uploaded file, recognised by its content."""
    if isinstance(data, dict) and data.get("format") == google_photos.FORMAT:
        return (imports.PHOTOS, *google_photos.parse(data))
    return ("google-timeline", *google_timeline.parse(data))


@app.route('/api/me/imports', methods=['POST'])
def me_import_add():
    """
    Add the uploaded file (the raw request body) as a new import; the ones
    already stored are left alone. ?name= is a label for the list. Every cached
    track for the user is dropped so the next /api/me/* call recomputes with
    the new history.
    """
    user, denied = _require_user()
    if denied:
        return denied
    body = request.get_data(cache=False)
    if not body:
        return jsonify({"error": "Empty upload"}), 400
    try:
        data = json.loads(body)
    except ValueError:
        return jsonify({"error": "The file is not valid JSON"}), 400
    del body
    try:
        source, fixes, meta = _parse_import(data)
    except (google_photos.PhotosFormatError, google_timeline.TimelineFormatError) as e:
        return jsonify({"error": "Not a Google Maps Timeline export or a file saved by a "
                                 f"photo export script: {e}"}), 400
    del data
    if not fixes:
        return jsonify({"error": "The file contains no usable location points"}), 400
    name = request.args.get('name', '').strip()[:IMPORT_NAME_MAX] or None
    row = imports.add(user.username, source, fixes, meta, name)
    track_cache.clear_user(user.username)
    app.logger.info(f"imports: {user.username} added {row['id']} with {len(fixes)} points")
    return jsonify(row), 200


@app.route('/api/me/imports/<import_id>', methods=['DELETE'])
def me_import_delete(import_id):
    user, denied = _require_user()
    if denied:
        return denied
    if not imports.is_import_id(import_id):
        return jsonify({"error": "Unknown import"}), 404
    removed = imports.delete(user.username, import_id)
    if removed:
        track_cache.clear_user(user.username)
        app.logger.info(f"imports: {user.username} removed {import_id}")
    return jsonify({"removed": removed}), 200


def _wrapped_year():
    """?year=, default the current year in the Wrapped time zone. Raises _BadRequest."""
    current = datetime.now(wrapped.tz()).year
    raw = request.args.get('year', str(current))
    try:
        year = int(raw)
    except ValueError:
        raise _BadRequest("year must be an integer")
    if not 2015 <= year <= current:
        raise _BadRequest("year out of range")
    return year


def _wrapped_response(status, value, kind, username):
    if status == "computing":
        body = {"status": "computing"}
        if value:
            body["progress"] = value
        resp = jsonify(body)
        resp.headers['Retry-After'] = str(wrapped.RETRY_AFTER_SECONDS)
        return resp, 202
    if status == "error":
        app.logger.error(f"wrapped {kind}: compute failed for {username}: {value}")
        return jsonify({"error": "Computation failed, retry to start again"}), 502
    body = json.dumps(value, separators=(',', ':')).encode()
    etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    return _cached_json(body, etag, False)


@app.route('/api/me/wrapped', methods=['GET'])
def me_wrapped():
    """The authenticated account's year in review. Never another account's."""
    user, denied = _require_user()
    if denied:
        return denied
    try:
        year = _wrapped_year()
        devices = _user_devices(user)
    except _BadRequest as e:
        return jsonify({"error": str(e)}), 400
    except recorder.RecorderError as e:
        app.logger.error(f"wrapped: recorder error for {user.username}: {e}")
        return jsonify({"error": "Location recorder unavailable"}), 502
    sources = imports.track_sources(user.username)
    if not devices and not sources:
        return jsonify({"year": year, "empty": True}), 200
    status, value = wrapped.get_personal(user.username, devices, sources,
                                         imports.fingerprint(user.username), year,
                                         refresh=request.args.get('refresh') == '1')
    if status == "ok":
        group = wrapped.load_group(year)
        value = dict(value, ranks=wrapped.ranks_for(value, group["private"]) if group else {})
    return _wrapped_response(status, value, "personal", user.username)


def _wrapped_accounts():
    """(username, devices, import sources, imports fingerprint) per active account."""
    accounts = []
    for u in User.query.filter_by(is_active=True).all():
        if u.username.lower() in Config.DEMO_USERS:
            continue
        # One account the cache can't hold (a username outside [A-Za-z0-9-],
        # which the per-user cache directories require) or the recorder can't
        # list must not take the whole group down.
        try:
            devices = recorder.list_devices(u.username.lower())
            sources = imports.track_sources(u.username)
            accounts.append((u.username, devices, sources, imports.fingerprint(u.username)))
        except (recorder.RecorderError, ValueError) as e:
            app.logger.warning(f"wrapped group: skipping {u.username}: {e}")
    return accounts


@app.route('/api/wrapped/group', methods=['GET'])
def wrapped_group():
    """
    Group totals for the year over every active account. Only sums and
    counts, each withheld below WRAPPED_MIN_GROUP contributors; no usernames.
    """
    user, denied = _require_user()
    if denied:
        return denied
    try:
        year = _wrapped_year()
    except _BadRequest as e:
        return jsonify({"error": str(e)}), 400
    status, value = wrapped.get_group(_wrapped_accounts, year)
    return _wrapped_response(status, value, "group", user.username)


# ---------------------------------------------------------------------------
# Admin panel: read-only, for the accounts in ADMIN_USERS
# ---------------------------------------------------------------------------
ADMIN_MAX_RANGE_S = 7 * admin.DAY_S


def _admin_json(body):
    resp = jsonify(body)
    resp.headers['Cache-Control'] = 'private, no-store'
    return resp


def _admin_target(username):
    """(user, None) for an admin caller and an existing account, else (None, error)."""
    caller, denied = _require_admin()
    if denied:
        return None, denied
    user = User.find(username)
    if user is None:
        return None, (jsonify({"error": "No such account"}), 404)
    g.admin = caller.username
    return user, None


def _log_locations_viewed(user, what):
    app.logger.info(f"admin: {g.admin} viewed {what} of {user.username}")


def _admin_row(user, reports, sign_ins, since):
    own = [s for s in sign_ins if s["username"] == user.username.lower()]
    created = user.created_at.replace(tzinfo=timezone.utc)
    return {
        "username": user.username,
        "created_at": int(created.timestamp()),
        "is_active": user.is_active,
        "demo": user.username.lower() in Config.DEMO_USERS,
        "devices": reports,
        "sign_ins": own,
        # Without the recorder "no data" would be a wrong diagnosis.
        "problems": None if reports is None else admin.diagnose(
            user.is_active, reports, own, max(since, created.timestamp()), time.time()),
    }


@app.route('/api/admin/users', methods=['GET'])
def admin_users():
    """Every account's health, and rejected sign-ins for names that don't exist."""
    _, denied = _require_admin()
    if denied:
        return denied
    sign_ins, since = activity.load()
    users = User.query.order_by(User.created_at.desc()).all()
    names = {u.username.lower() for u in users}
    reports = None
    try:
        reports = {}
        for row in recorder.last_fixes_all():
            reports.setdefault(str(row.get("username", "")).lower(), []).append(admin.last_report(row))
    except recorder.RecorderError as e:
        app.logger.error(f"admin: recorder error: {e}")
        reports = None
    return _admin_json({
        "recorder_ok": reports is not None,
        "sign_ins_since": since,
        "users": [_admin_row(u, None if reports is None else reports.get(u.username.lower(), []),
                             sign_ins, since) for u in users],
        "unknown_sign_ins": [
            dict(s, similar_to=admin.similar_username(s["username"], [u.username for u in users]))
            for s in sign_ins if s["username"] not in names][:50],
        "recorder_only": sorted(set(reports or {}) - names),
    })


@app.route('/api/admin/users/<username>', methods=['GET'])
def admin_user(username):
    user, denied = _admin_target(username)
    if denied:
        return denied
    sign_ins, since = activity.load()
    try:
        name = user.username.lower()
        reports = [admin.last_report(r) for r in recorder.last_fixes(name)] \
            if recorder.list_devices(name) else []
    except recorder.RecorderError as e:
        app.logger.error(f"admin: recorder error for {user.username}: {e}")
        reports = None
    return _admin_json(dict(_admin_row(user, reports, sign_ins, since),
                            sign_ins_since=since, imports=_import_rows(user.username)))


@app.route('/api/admin/users/<username>/fixes', methods=['GET'])
def admin_fixes(username):
    """
    Raw recorder data for up to 7 days (default: the last 24 hours), before any
    filtering. Positions are only included with rows=1.
    """
    user, denied = _admin_target(username)
    if denied:
        return denied
    args = request.args
    try:
        to_ts = track_cache.parse_iso(args['to']) if args.get('to') else time.time()
        from_ts = track_cache.parse_iso(args['from']) if args.get('from') else to_ts - admin.DAY_S
    except ValueError as e:
        return jsonify({"error": f"Invalid from/to: {e}"}), 400
    if not 0 < to_ts - from_ts <= ADMIN_MAX_RANGE_S:
        return jsonify({"error": "The range must be between 0 and 7 days"}), 400

    # The recorder reads from/to at minute granularity.
    start, end = (datetime.fromtimestamp(ts, timezone.utc) for ts in (from_ts - 60, to_ts + 60))
    by_device = {}
    try:
        for device in _user_devices(user):
            by_device[device] = [
                p for p in recorder.fetch_points(user.username.lower(), device, start, end)
                if p.get("tst") is not None and p.get("lat") is not None
                and p.get("lon") is not None and from_ts <= p["tst"] <= to_ts]
    except recorder.RecorderError as e:
        app.logger.error(f"admin: recorder error for {user.username}: {e}")
        return jsonify({"error": "Location recorder unavailable"}), 502
    body = {"from": int(from_ts), "to": int(to_ts), "timezone": Config.WRAPPED_TZ,
            "devices": admin.summarize(by_device, wrapped.tz())}
    if args.get('rows') == '1':
        body["fixes"] = admin.fix_rows(by_device)
        _log_locations_viewed(user, f"raw fixes {body['from']}-{body['to']}")
    return _admin_json(body)


@app.route('/api/admin/users/<username>/track', methods=['GET'])
def admin_track(username):
    """The account's own /api/me/track response."""
    user, denied = _admin_target(username)
    if denied:
        return denied
    resp = app.make_response(_computed_response('track', user))
    if resp.status_code in (200, 304):
        _log_locations_viewed(user, "the map")
    return resp


@app.errorhandler(413)
def too_large(_e):
    limit_mb = Config.IMPORT_MAX_BYTES // (1024 * 1024)
    return jsonify({"error": f"Upload too large (limit {limit_mb} MB)"}), 413


@app.route('/api/health', methods=['GET'])
def health():
    """Health check endpoint"""
    return jsonify({"status": "healthy", "service": "WhereHaveIBeen UserManagementAPI"})


STATS_CORS_ORIGINS = {"https://romangarms.com", "https://www.romangarms.com"}


@app.route('/api/stats', methods=['GET'])
def stats():
    """Public aggregate count of active accounts, read by the portfolio site's projects page."""
    active = User.query.filter_by(is_active=True).all()
    resp = jsonify({"users": sum(u.username.lower() not in Config.DEMO_USERS for u in active)})
    origin = request.headers.get('Origin')
    if origin in STATS_CORS_ORIGINS:
        resp.headers['Access-Control-Allow-Origin'] = origin
    resp.headers['Vary'] = 'Origin'
    return resp


@app.route('/api/aggregate-roads', methods=['GET'])
def aggregate_roads():
    """
    Privacy-preserving union of ALL users' visited roads as one dissolved
    GeoJSON Feature (empty properties -> no per-user structure to filter on).

    Requires any valid active user (Basic auth). This route is NOT behind the
    Traefik forwardauth middleware (the /api router handles its own auth), so the
    in-handler check below is the only gate. The expensive computation is cached;
    a cold cache returns 503 + Retry-After while it warms in the background.
    """
    user, denied = _require_user()
    if denied:
        return denied

    refresh = request.args.get('refresh') == '1'
    geojson, ready = aggregate.get_cached_or_compute(force=refresh)
    if not ready:
        return _aggregate_warming()
    return _cached_json(aggregate.response_bytes(), aggregate.etag(), refresh)


def _aggregate_warming():
    resp = jsonify({"error": "Aggregate is being computed, try again shortly."})
    resp.headers['Retry-After'] = '30'
    return resp, 503


@app.route('/api/me/roads-share', methods=['GET'])
def me_roads_share():
    """How much of the aggregate shape only the authenticated account has
    driven, 0..1, or null when none of its roads are in it."""
    user, denied = _require_user()
    if denied:
        return denied
    _, ready = aggregate.get_cached_or_compute()
    if not ready:
        return _aggregate_warming()
    body = json.dumps({"exclusive_share": aggregate.exclusive_share(user.username)}).encode()
    return _cached_json(body, '"' + hashlib.sha256(body).hexdigest()[:32] + '"', False)


@app.route('/auth/verify', methods=['GET'])
def auth_verify():
    """
    ForwardAuth endpoint for Traefik.

    This endpoint is called by Traefik's ForwardAuth middleware to validate
    HTTP Basic Auth credentials against the SQLite database.

    Headers:
        Authorization: Basic <base64(username:password)>

    Returns:
        - 200: Authentication successful (sets X-Forwarded-User header)
        - 401: Invalid or missing credentials
    """
    import base64

    auth_header = request.headers.get('Authorization', '')
    is_upload = request.headers.get('X-Forwarded-Uri', '').startswith('/pub')
    kind = activity.UPLOAD if is_upload else activity.VIEW

    if not auth_header.startswith('Basic '):
        if is_upload:
            # OwnTracks names its user here even with authentication turned off.
            _record_sign_in(request.headers.get('X-Limit-U', ''), activity.NO_CREDENTIALS, kind)
        return '', 401

    try:
        # Decode Base64 credentials
        encoded_credentials = auth_header[6:]  # Remove 'Basic ' prefix
        decoded = base64.b64decode(encoded_credentials).decode('utf-8')
        username, password = decoded.split(':', 1)
        # Autofill can add a space; usernames never contain whitespace.
        username = username.strip()
    except (ValueError, UnicodeDecodeError):
        return '', 401

    if not username or not password:
        return '', 401

    # Find user in database
    user = User.find(username)

    if not user or not password_matches(password, user.password_hash):
        app.logger.warning(f"ForwardAuth: Failed auth for username: {username}")
        _record_sign_in(username, _rejection(user), kind)
        return '', 401

    # Check if user is active
    if not user.is_active:
        app.logger.warning(f"ForwardAuth: Inactive user attempted auth: {username}")
        _record_sign_in(username, activity.INACTIVE, kind)
        return '', 401

    # Per-user data isolation.
    #
    # The OwnTracks recorder trusts the request's view of "who am I" for both
    # reads and writes, and we are the only auth gate in front of it. The
    # original URI is forwarded here in X-Forwarded-Uri (the request *body* is
    # NOT available to ForwardAuth), so all enforcement keys off the path and
    # query string.
    from urllib.parse import urlparse, parse_qs

    forwarded_uri = request.headers.get('X-Forwarded-Uri', '')
    forwarded_parts = urlparse(forwarded_uri)
    forwarded_path = forwarded_parts.path

    # --- READS ---
    # The recorder serves whatever ?user= the request asks for (e.g.
    # /api/0/last with no params dumps every user's live location), so any
    # read under /api/0/ must carry a ?user= that matches the authenticated
    # user. Gated behind ENFORCE_USER_ISOLATION because the WhereHaveIBeen
    # frontend had to be updated first to scope its reads.
    # Always enforced. (This was once gated behind ENFORCE_USER_ISOLATION while
    # the frontend was migrated to scope its reads; that migration is complete,
    # so isolation is now unconditional and can't be accidentally disabled by a
    # missing env var.)
    if forwarded_path.startswith('/api/0/'):
        requested_users = parse_qs(forwarded_parts.query).get('user', [])
        # Recorder folds usernames to lowercase, so compare case-insensitively.
        if len(requested_users) != 1 or requested_users[0].strip().lower() != username.lower():
            app.logger.warning(
                f"ForwardAuth: {username} denied cross-account read "
                f"(uri={forwarded_uri!r})"
            )
            _record_sign_in(username, activity.CROSS_ACCOUNT, kind)
            return '', 403

    app.logger.debug(f"ForwardAuth: Successful auth for user: {username}")
    _record_sign_in(username, activity.OK, kind)

    # Return 200 with X-Forwarded-User header for downstream services
    response = app.make_response('')
    response.headers['X-Forwarded-User'] = user.username

    # --- WRITES ---
    # The recorder builds its storage path owntracks/<u>/<d> from the request's
    # X-Limit-U / ?u= (header wins over query param), ignoring the JSON body.
    # Without this, an authenticated user could POST /pub?u=<someone-else> and
    # inject points into another account's track. We pin the storage user to the
    # authenticated account by returning X-Limit-U here; docker-compose lists
    # X-Limit-U in the forwardauth authResponseHeaders, so Traefik strips any
    # client-supplied X-Limit-U and replaces it with this value, and the
    # recorder honours the header ahead of any spoofed ?u=. Device (X-Limit-D /
    # ?d=) is intentionally left alone since it only selects a device within the
    # user's own account. Always enforced (not gated): writing to another user
    # is never legitimate, and pinning it to the authed user is a no-op for
    # honest clients.
    if forwarded_path.startswith('/pub'):
        response.headers['X-Limit-U'] = username.lower()

    return response, 200


@app.route('/api/register', methods=['POST'])
def register():
    """
    Register a new user.

    Request body:
    {
        "username": "alice",
        "password": "SecurePass123!",
        "device": "phone"  // optional, defaults to "phone"
    }

    Returns:
    - 201: User created successfully
    - 400: Validation error
    - 429: Rate limit exceeded
    - 500: Server error
    """
    # Rate limiting
    allowed, msg = rate_limit_check(_client_ip(), 'register', max_attempts=10, window_minutes=60)
    if not allowed:
        return jsonify({"error": msg}), 429

    data = request.get_json()

    if not data:
        return jsonify({"error": "No data provided"}), 400

    username = data.get('username', '').strip()
    # Trimmed so an autofilled trailing space never becomes part of the
    # password (login forgives it either way; see auth.password_matches).
    password = data.get('password', '').strip()
    device = data.get('device', 'phone').strip()

    # Validate username
    if not username or len(username) < 3 or len(username) > 20:
        return jsonify({"error": "Username must be 3-20 characters"}), 400

    if not re.match(r'^[a-zA-Z0-9-]+$', username):
        return jsonify({"error": "Username can only contain letters, numbers, and hyphens"}), 400

    # Validate password
    is_valid, msg = validate_password(password)
    if not is_valid:
        return jsonify({"error": msg}), 400

    # Validate device
    if not device or len(device) < 1 or len(device) > 50:
        return jsonify({"error": "Device name must be 1-50 characters"}), 400

    # Check if user already exists
    # A free admin name (its account was deleted) must not be up for grabs.
    # Nor may a new account inherit history left behind under its name.
    if (User.find(username) or username.lower() in Config.ADMIN_USERS
            or account_data.exists(username)):
        return jsonify({"error": "Username already exists"}), 400

    try:
        # Hash password
        password_hash = hash_password(password)

        # Create user in database
        new_user = User(
            username=username,
            password_hash=password_hash,
            owntracks_device=device
        )
        db.session.add(new_user)
        db.session.commit()

        app.logger.info(f"User registered successfully: {username}")

        return jsonify({
            "message": "User created successfully",
            "username": username
        }), 201

    except Exception as e:
        app.logger.error(f"Registration error: {e}")
        db.session.rollback()
        return jsonify({"error": "Registration failed"}), 500


@app.route('/api/delete-account', methods=['POST'])
def delete_account():
    data = request.get_json()
    if not data:
        return jsonify({"error": "No data provided"}), 400

    username = data.get('username', '').strip()
    password = data.get('password', '')

    if not username or not password:
        return jsonify({"error": "Username and password required"}), 400

    user = User.find(username)
    if not user or not password_matches(password, user.password_hash):
        return jsonify({"error": "Invalid credentials"}), 401

    was_active = user.is_active
    try:
        # Turns the phone away first, or an upload could recreate the files.
        user.is_active = False
        db.session.commit()
        account_data.delete(user.username)
        db.session.delete(user)
        db.session.commit()
        activity.forget(username)
        app.logger.info(f"User deleted their account: {username}")
        return jsonify({"message": "Account deleted successfully"}), 200
    except Exception as e:
        app.logger.error(f"Delete account error for {username}: {e}")
        db.session.rollback()
        user.is_active = was_active
        db.session.commit()
        return jsonify({"error": "Couldn't delete all of your data, so your account is still "
                                 "open. Please try again."}), 500


def init_db():
    """Initialize database tables"""
    with app.app_context():
        db.create_all()
        print("Database initialized successfully")


if __name__ == '__main__':
    # Initialize database if it doesn't exist
    if not os.path.exists(Config.SQLALCHEMY_DATABASE_PATH):
        print("Database not found. Initializing...")
        init_db()

    # Run the server
    print(f"Starting WhereHaveIBeen UserManagementAPI on port {Config.PORT}")

    from waitress import serve
    serve(app, host='0.0.0.0', port=Config.PORT, threads=10)
