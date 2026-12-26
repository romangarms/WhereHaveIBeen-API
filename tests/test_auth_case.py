import pytest

import app as app_module
from auth import hash_password
from conftest import PASSWORD, basic
from models import User, db


@pytest.fixture
def squantio(flask_app):
    with flask_app.app_context():
        db.session.add(User(username="Squantio", password_hash=hash_password(PASSWORD),
                            owntracks_device="phone"))
        db.session.commit()
    yield
    with flask_app.app_context():
        User.query.filter_by(username="Squantio").delete()
        db.session.commit()


@pytest.mark.parametrize("typed", ["Squantio", "squantio", "SQUANTIO"])
def test_forwardauth_ignores_username_case(client, squantio, typed):
    r = client.get("/auth/verify", headers=dict(basic(typed), **{"X-Forwarded-Uri": "/pub"}))
    assert r.status_code == 200
    assert r.headers["X-Limit-U"] == "squantio"
    assert r.headers["X-Forwarded-User"] == "Squantio"


def test_wrong_password_still_rejected(client, squantio):
    r = client.get("/auth/verify", headers=basic("squantio", "WrongHorse123"))
    assert r.status_code == 401


def test_me_endpoints_use_the_registered_spelling(client, squantio, monkeypatch):
    monkeypatch.setattr(app_module.recorder, "list_devices", lambda user: ["phone"])
    r = client.get("/api/me/devices", headers=basic("squantio"))
    assert r.status_code == 200
    assert r.get_json()["username"] == "Squantio"


def test_register_rejects_a_name_differing_only_by_case(client, squantio):
    r = client.post("/api/register", json={"username": "sQuantio", "password": PASSWORD})
    assert r.status_code == 400
    assert r.get_json()["error"] == "Username already exists"


def test_delete_account_ignores_username_case(client, flask_app, squantio):
    r = client.post("/api/delete-account", json={"username": "squantio", "password": PASSWORD})
    assert r.status_code == 200
    with flask_app.app_context():
        assert User.find("Squantio") is None
