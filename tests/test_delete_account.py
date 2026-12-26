import json
import os

import pytest
from conftest import PASSWORD, basic

import account_data
import aggregate
import imports
import track_cache
import wrapped
from auth import hash_password
from config import Config
from models import User, db

KINDS = ("rec", "last", "waypoints")


def put(*parts):
    path = os.path.join(*parts)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump({}, fh)
    return path


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setattr(Config, "RECORDER_STORE_DIR", str(tmp_path / "store"))
    monkeypatch.setattr(imports, "IMPORT_DIR", str(tmp_path / "imports"))
    monkeypatch.setattr(track_cache, "CACHE_DIR", str(tmp_path / "tracks"))
    monkeypatch.setattr(wrapped, "CACHE_DIR", str(tmp_path / "tracks"))
    monkeypatch.setattr(account_data, "SWEEP_INTERVAL_S", 0)
    recomputed = []
    monkeypatch.setattr(aggregate, "recompute", lambda: recomputed.append(1))
    os.makedirs(tmp_path / "store" / "rec")
    put(str(tmp_path), "store", "ghash", "data.mdb")
    return tmp_path, recomputed


def fill(root, recorder_name, name):
    return ([put(str(root), "store", k, recorder_name, "phone", "2026-12.rec") for k in KINDS]
            + [put(str(root), "imports", name, "google-photos.json"),
               put(str(root), "tracks", name, "points", "x.pkl")])


@pytest.fixture
def carol(flask_app):
    with flask_app.app_context():
        db.session.add(User(username="Carol", password_hash=hash_password(PASSWORD)))
        db.session.commit()
    yield {"username": "carol", "password": PASSWORD}
    with flask_app.app_context():
        User.query.filter(User.username.in_(["Carol", "carol"])).delete()
        db.session.commit()


def test_deletes_everything_of_that_account_only(client, flask_app, store, carol):
    root, recomputed = store
    mine = fill(root, "carol", "Carol")
    others = fill(root, "carol-2", "carol-2") + [str(root / "store" / "ghash" / "data.mdb")]
    group = put(str(root), "tracks", "_group", "wrapped-2025.json")
    assert client.post("/api/delete-account", json=carol).status_code == 200
    assert not any(map(os.path.exists, mine)) and not account_data.exists("carol")
    assert all(map(os.path.exists, others))
    assert not os.path.exists(group) and recomputed
    with flask_app.app_context():
        assert User.find("carol") is None


def test_wrong_password_deletes_nothing(client, store, carol):
    mine = fill(store[0], "carol", "Carol")
    r = client.post("/api/delete-account", json=dict(carol, password="WrongHorse123"))
    assert r.status_code == 401
    assert all(map(os.path.exists, mine))


@pytest.mark.parametrize("failure", ["unmounted", "io"])
def test_failure_keeps_the_account_usable(client, store, carol, monkeypatch, failure):
    mine = fill(store[0], "carol", "Carol")
    if failure == "unmounted":
        monkeypatch.setattr(Config, "RECORDER_STORE_DIR", str(store[0] / "missing"))
    else:
        def fail(_path):
            raise OSError("disk")
        monkeypatch.setattr(account_data.shutil, "rmtree", fail)
    assert client.post("/api/delete-account", json=carol).status_code == 500
    assert all(map(os.path.exists, mine))
    assert client.get("/auth/verify", headers=basic("carol")).status_code == 200


def test_uploads_are_refused_while_deleting(client, flask_app, store, carol, monkeypatch):
    seen = []

    def delete(name):
        r = flask_app.test_client().get(
            "/auth/verify", headers=dict(basic(name), **{"X-Forwarded-Uri": "/pub"}))
        seen.append(r.status_code)

    monkeypatch.setattr(account_data, "delete", delete)
    assert client.post("/api/delete-account", json=carol).status_code == 200
    assert seen == [401]


def test_name_with_leftover_data_cannot_be_registered(client, store):
    fill(store[0], "carol", "Carol")
    r = client.post("/api/register", json={"username": "CAROL", "password": PASSWORD})
    assert r.status_code == 400


def test_sweep_clears_a_map_saved_after_the_delete(store, monkeypatch):
    late = []
    busy = iter([True, False])

    def is_computing(_name):
        state = next(busy)
        if state:
            late.append(put(str(store[0]), "tracks", "Carol", "late.pkl"))
        return state

    monkeypatch.setattr(track_cache, "is_computing", is_computing)
    account_data._sweep("Carol")
    assert late and not os.path.exists(late[0])


def test_recompute_runs_again_when_one_is_underway(monkeypatch):
    runs = []

    def compute():
        runs.append(1)
        if len(runs) == 1:
            aggregate.recompute()
        return {}, {}

    class Inline:
        def __init__(self, target, daemon):
            self.start = target

    monkeypatch.setattr(aggregate, "_computing", False)
    monkeypatch.setattr(aggregate, "_cache", None)
    monkeypatch.setattr(aggregate, "_save_cache", lambda entry: None)
    monkeypatch.setattr(aggregate, "compute_union", compute)
    monkeypatch.setattr(aggregate.threading, "Thread", Inline)
    aggregate.recompute()
    assert len(runs) == 2
