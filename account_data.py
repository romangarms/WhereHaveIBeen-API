"""
Everything stored for an account outside users.db: the recorder's files,
imports and computed maps.

The recorder has no delete call, so its store is mounted here. It keeps one
folder per user inside each kind of data (rec/, last/, waypoints/, ...).
"""

import logging
import os
import shutil
import threading
import time

import aggregate
import imports
import track_cache
import wrapped
from config import Config

log = logging.getLogger("account_data")

SWEEP_INTERVAL_S = 5


class StoreUnavailable(Exception):
    pass


def _store_mounted():
    return os.path.isdir(os.path.join(Config.RECORDER_STORE_DIR, "rec"))


def _user_folders(username):
    """Matched by listing, never by joining the name into a path, and in any
    case: the recorder lowercases names, the other folders keep their spelling."""
    parents = [imports.IMPORT_DIR, track_cache.CACHE_DIR]
    if _store_mounted():
        parents += [e.path for e in os.scandir(Config.RECORDER_STORE_DIR)
                    if e.is_dir(follow_symlinks=False)]
    return [e.path for parent in parents if os.path.isdir(parent) for e in os.scandir(parent)
            if e.name.lower() == username.lower() and e.is_dir(follow_symlinks=False)]


def exists(username):
    return bool(_user_folders(username))


def delete(username):
    """Raises StoreUnavailable or OSError if anything could not be removed."""
    if not _store_mounted():
        raise StoreUnavailable(f"no recorder store at {Config.RECORDER_STORE_DIR}")
    _remove(username)
    # Its figures are part of the shapes and totals shared by everyone.
    aggregate.recompute()
    wrapped.clear_group()
    threading.Thread(target=_sweep, args=(username,), daemon=True).start()


def _remove(username):
    for path in _user_folders(username):
        shutil.rmtree(path)
    track_cache.forget_user(username)
    imports.forget_user(username)


def _sweep(username):
    """A map that was being computed during the delete is saved when it finishes,
    so clear the computed files again once nothing is running."""
    while True:
        time.sleep(SWEEP_INTERVAL_S)
        busy = track_cache.is_computing(username) or wrapped.is_computing(username)
        try:
            for path in _user_folders(username):
                if os.path.dirname(path) == track_cache.CACHE_DIR:
                    shutil.rmtree(path)
            track_cache.forget_user(username)
            wrapped.clear_group()
        except OSError as e:
            log.error("account_data: could not clear computed files of %s: %s", username, e)
        if not busy:
            return
