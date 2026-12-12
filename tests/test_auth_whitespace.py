"""Autofill adds stray spaces to usernames and passwords; logins must survive that."""

import base64

from conftest import PASSWORD

import app as app_module
from auth import hash_password, password_matches
from models import User, db


def basic_raw(username, password):
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def verify(client, username, password, user_param=None):
    uri = f"/api/0/last?user={user_param if user_param is not None else username.strip().lower()}"
    return client.get("/auth/verify", headers=dict(basic_raw(username, password),
                                                    **{"X-Forwarded-Uri": uri}))


def test_password_matches_exact_and_trimmed():
    h = hash_password("CorrectHorse123")
    assert password_matches("CorrectHorse123", h)
    assert password_matches("CorrectHorse123 ", h)
    assert password_matches(" CorrectHorse123\t", h)
    assert not password_matches("CorrectHorse12", h)
    assert not password_matches("   ", h)


def test_password_saved_with_a_space_still_works_exactly():
    # Registered before signup trimmed passwords; the phone sends it as saved.
    h = hash_password("CorrectHorse123 ")
    assert password_matches("CorrectHorse123 ", h)


def test_forwardauth_accepts_autofilled_username_and_password(client):
    assert verify(client, "alice ", PASSWORD).status_code == 200
    assert verify(client, " alice", PASSWORD + " ").status_code == 200
    assert verify(client, "alice", "wrong-password").status_code == 401


def test_forwardauth_isolation_still_compares_the_trimmed_user(client):
    assert verify(client, "alice ", PASSWORD, user_param="alice%20").status_code == 200
    assert verify(client, "alice ", PASSWORD, user_param="bob").status_code == 403


def test_me_endpoints_accept_autofilled_username(client, monkeypatch):
    monkeypatch.setattr(app_module.recorder, "list_devices", lambda user: ["phone"])
    r = client.get("/api/me/devices", headers=basic_raw("alice ", PASSWORD))
    assert r.status_code == 200
    assert r.get_json()["username"] == "alice"


def test_register_trims_the_password(client, flask_app):
    r = client.post("/api/register", json={"username": "spacey", "password": " CorrectHorse123 ",
                                            "device": "phone"},
                    environ_base={"REMOTE_ADDR": "10.9.9.9"})
    assert r.status_code == 201, r.get_json()
    try:
        with flask_app.app_context():
            u = User.query.filter_by(username="spacey").one()
            from auth import verify_password
            assert verify_password("CorrectHorse123", u.password_hash)
    finally:
        with flask_app.app_context():
            User.query.filter_by(username="spacey").delete()
            db.session.commit()
