import time
from datetime import timezone

import pytest
from conftest import PASSWORD, basic

import activity
import admin
import recorder
import track_cache
from auth import hash_password
from config import Config
from models import User, db

NOW = int(time.time())


def point(tst, **extra):
    return dict({"tst": tst, "lat": 37.0, "lon": -122.0, "acc": 10, "m": 1, "ssid": "home"}, **extra)


def upload(client, headers):
    return client.get("/auth/verify", headers=dict(headers, **{"X-Forwarded-Uri": "/pub?u=x"}))


@pytest.fixture(autouse=True)
def clean_activity(monkeypatch, tmp_path):
    monkeypatch.setattr(Config, "ACTIVITY_DB_PATH", str(tmp_path / "activity.db"))
    activity._last_ok.clear()


@pytest.fixture
def boss(flask_app, monkeypatch):
    monkeypatch.setattr(Config, "ADMIN_USERS", frozenset({"boss"}))
    with flask_app.app_context():
        db.session.add(User(username="Boss", password_hash=hash_password(PASSWORD)))
        db.session.commit()
    yield basic("boss")
    with flask_app.app_context():
        User.query.filter_by(username="Boss").delete()
        db.session.commit()


@pytest.fixture
def fake_recorder(monkeypatch):
    data = {"alice": {"phone": [point(NOW - 7200 + i * 60) for i in range(60)],
                      "whib-1": [point(NOW - 7200, acc=900)]}}
    last = [dict(ps[-1], username=u, device=d) for u, ds in data.items() for d, ps in ds.items()]
    last.append(dict(point(NOW), username="ghost", device="old"))
    monkeypatch.setattr(recorder, "last_fixes_all", lambda: last)
    monkeypatch.setattr(recorder, "last_fixes", lambda u: [r for r in last if r["username"] == u])
    monkeypatch.setattr(recorder, "list_devices", lambda u: list(data.get(u, {})))
    monkeypatch.setattr(recorder, "fetch_points", lambda u, d, a, b: data[u][d])


PATHS = ["/api/admin/users", "/api/admin/users/alice", "/api/admin/users/alice/fixes",
         "/api/admin/users/alice/track"]


@pytest.mark.parametrize("path", PATHS)
def test_only_admins(client, boss, fake_recorder, path):
    assert client.get(path).status_code == 401
    assert client.get(path, headers=basic("boss", "nope")).status_code == 401
    assert client.get(path, headers=basic("alice")).status_code == 403


@pytest.mark.parametrize("path", PATHS)
def test_nobody_is_admin_by_default(client, boss, fake_recorder, monkeypatch, path):
    monkeypatch.setattr(Config, "ADMIN_USERS", frozenset())
    assert client.get(path, headers=boss).status_code == 403


def test_list_and_detail_carry_no_positions_or_hashes(client, boss, fake_recorder):
    for path in PATHS[:3]:
        text = client.get(path, headers=boss).get_data(as_text=True)
        assert '"lat"' not in text and "password_hash" not in text and "ssid" not in text


def test_users(client, boss, fake_recorder):
    body = client.get("/api/admin/users", headers=boss).get_json()
    users = {u["username"]: u for u in body["users"]}
    assert set(users) == {"alice", "bob", "Boss"}
    assert users["alice"]["problems"] == []
    assert "deactivated" in users["bob"]["problems"][0]
    assert "No location stored" in users["Boss"]["problems"][0]
    assert body["recorder_only"] == ["ghost"]


def test_recorder_down_is_not_reported_as_no_data(client, boss):
    body = client.get("/api/admin/users", headers=boss).get_json()
    assert body["recorder_ok"] is False
    assert all(u["devices"] is None and u["problems"] is None for u in body["users"])


def test_rejected_uploads_are_explained(client, boss, fake_recorder):
    assert upload(client, basic("alicee")).status_code == 401
    assert upload(client, basic("alice", "WrongHorse123")).status_code == 401
    assert upload(client, basic("alice", "WrongHorse123")).status_code == 401
    assert upload(client, {"X-Limit-U": "Boss"}).status_code == 401
    body = client.get("/api/admin/users", headers=boss).get_json()
    users = {u["username"]: u for u in body["users"]}
    assert users["alice"]["problems"] == ["The latest upload was rejected: the password is wrong."]
    assert users["alice"]["sign_ins"][0]["count"] == 2
    assert "no username and password" in users["Boss"]["problems"][0]
    assert [(s["username"], s["similar_to"]) for s in body["unknown_sign_ins"]] == [("alicee", "alice")]


def test_an_accepted_upload_clears_the_rejection():
    rows = [{"kind": "upload", "outcome": "wrong_password", "last_at": NOW - 60},
            {"kind": "upload", "outcome": "ok", "last_at": NOW}]
    report = admin.last_report(point(NOW, device="phone"))
    assert admin.diagnose(True, [report], rows, 0, NOW) == []


@pytest.mark.parametrize("extra,text", [
    ({"tst": NOW - 5 * 86400}, "5 days old"),
    ({"m": -1}, "Quiet mode"),
    ({"acc": 2000}, "Precise Location"),
])
def test_diagnose_last_report(extra, text):
    report = admin.last_report(dict(point(NOW, device="phone"), **extra))
    assert text in admin.diagnose(True, [report], [], 0, NOW)[0]


def test_fixes(client, boss, fake_recorder):
    body = client.get("/api/admin/users/ALICE/fixes?rows=1", headers=boss).get_json()
    phone, app = body["devices"]
    assert (phone["points"], phone["accurate"], phone["longest_gap_s"]) == (60, 60, 60)
    assert (app["points"], app["accurate"], app["hours_used"]) == (1, 0, 0)
    assert len(body["fixes"]) == 61
    assert all(f["used"] == (f["device"] == "phone") for f in body["fixes"])


@pytest.mark.parametrize("query", ["from=nope", "from=2026-01-01T00:00:00Z&to=2026-02-01T00:00:00Z",
                                   "from=2026-01-02T00:00:00Z&to=2026-01-01T00:00:00Z"])
def test_fixes_bad_range(client, boss, fake_recorder, query):
    assert client.get(f"/api/admin/users/alice/fixes?{query}", headers=boss).status_code == 400


def test_only_viewing_positions_is_logged(client, boss, fake_recorder, caplog):
    caplog.set_level("INFO")
    client.get("/api/admin/users/alice/fixes", headers=boss)
    assert "admin:" not in caplog.text
    client.get("/api/admin/users/alice/fixes?rows=1", headers=boss)
    assert "admin: Boss viewed raw fixes" in caplog.text


def test_track_is_the_targets(client, boss, fake_recorder, monkeypatch):
    seen = []

    def compute(spec, refresh=False):
        seen.append(spec.username)
        return "computing", None

    monkeypatch.setattr(track_cache, "get_or_compute", compute)
    assert client.get("/api/admin/users/alice/track", headers=boss).status_code == 202
    assert seen == ["alice"]
    assert client.get("/api/admin/users/nobody/track", headers=boss).status_code == 404


def test_admin_name_cannot_be_registered(client, monkeypatch):
    monkeypatch.setattr(Config, "ADMIN_USERS", frozenset({"gone-admin"}))
    r = client.post("/api/register", json={"username": "Gone-Admin", "password": PASSWORD})
    assert r.status_code == 400


def test_recording_failure_does_not_block_uploads(client, monkeypatch):
    monkeypatch.setattr(Config, "ACTIVITY_DB_PATH", "/dev/null/activity.db")
    assert upload(client, basic("alice")).status_code == 200


def test_rejected_rows_are_capped(monkeypatch):
    monkeypatch.setattr(activity, "MAX_REJECTED_ROWS", 3)
    activity.record("alice", activity.OK, activity.UPLOAD)
    for i in range(6):
        activity.record(f"bot{i}", activity.UNKNOWN_USER, activity.UPLOAD)
    rows, _ = activity.load()
    assert {r["username"] for r in rows} == {"alice", "bot3", "bot4", "bot5"}


def test_summarize_groups_days_and_upload_delay():
    pts = [point(86400 * d + 10, isorcv=f"1970-01-0{d + 1}T00:00:40Z") for d in (1, 2)]
    out = admin.summarize({"phone": pts}, timezone.utc)[0]
    assert [d["day"] for d in out["days"]] == ["1970-01-03", "1970-01-02"]
    assert out["median_delay_s"] == 30
