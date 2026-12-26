"""
Configuration for WhereHaveIBeen UserManagement API

All configuration is loaded from environment variables.
"""

import os
from dotenv import load_dotenv

# Load environment variables from .env file if it exists
load_dotenv()


class Config:
    """Application configuration"""

    # Flask settings
    SECRET_KEY = os.getenv('SECRET_KEY', os.urandom(32).hex())
    PORT = int(os.getenv('PORT', 5002))

    # Database settings
    SQLALCHEMY_DATABASE_PATH = os.getenv('DATABASE_PATH', '/data/users.db')
    SQLALCHEMY_DATABASE_URI = f'sqlite:///{SQLALCHEMY_DATABASE_PATH}'
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # Accounts holding made-up history (the App Store review account). They
    # work like any account but stay out of everything summed across users.
    DEMO_USERS = frozenset(
        u.strip().lower() for u in os.getenv('DEMO_USERS', 'appreview').split(',') if u.strip())

    # Accounts allowed to read everyone's data through /api/admin/*.
    ADMIN_USERS = frozenset(
        u.strip().lower() for u in os.getenv('ADMIN_USERS', '').split(',') if u.strip())
    ACTIVITY_DB_PATH = os.getenv('ACTIVITY_DB_PATH', '/data/activity.db')

    # Logging
    LOG_LEVEL = os.getenv('LOG_LEVEL', 'INFO')

    # --- Aggregate "visited roads" endpoint (/api/aggregate-roads) ---
    # Recorder is reachable on the internal docker network without auth.
    RECORDER_URL = os.getenv('RECORDER_URL', 'http://owntracks-recorder:8083')
    RECORDER_TIMEOUT = int(os.getenv('RECORDER_TIMEOUT', 60))
    RECORDER_AUTH = os.getenv('RECORDER_AUTH', '')
    # The recorder's /store folder, mounted here so a deleted account's history can go too.
    RECORDER_STORE_DIR = os.getenv('RECORDER_STORE_DIR', '/recorder-store')
    # Time range + windowing (recorder has no offset pagination; we page by time).
    AGGREGATE_FROM = os.getenv('AGGREGATE_FROM', '2024-08-01')
    AGGREGATE_WINDOW_DAYS = int(os.getenv('AGGREGATE_WINDOW_DAYS', 30))
    # Geometry (metres). Buffer radius mirrors the frontend's ~0.5km corridor.
    AGGREGATE_BUFFER_M = float(os.getenv('AGGREGATE_BUFFER_M', 500))
    AGGREGATE_SIMPLIFY_M = float(os.getenv('AGGREGATE_SIMPLIFY_M', 15))       # pre-buffer
    AGGREGATE_OUT_SIMPLIFY_M = float(os.getenv('AGGREGATE_OUT_SIMPLIFY_M', 30))  # post-union
    # Point filtering (mirrors the frontend).
    AGGREGATE_ACC_MAX_M = float(os.getenv('AGGREGATE_ACC_MAX_M', 100))
    AGGREGATE_MIN_DIST_M = float(os.getenv('AGGREGATE_MIN_DIST_M', 20))
    AGGREGATE_FLIGHT_SPEED_KMH = float(os.getenv('AGGREGATE_FLIGHT_SPEED_KMH', 200))
    AGGREGATE_FLIGHT_JUMP_KM = float(os.getenv('AGGREGATE_FLIGHT_JUMP_KM', 100))
    # Caching.
    AGGREGATE_TTL_SECONDS = int(os.getenv('AGGREGATE_TTL_SECONDS', 86400))
    AGGREGATE_CACHE_PATH = os.getenv('AGGREGATE_CACHE_PATH', '/data/aggregate_roads.json')

    # --- Per-user track/heatmap endpoints (/api/me/*) ---
    TRACK_CACHE_DIR = os.getenv('TRACK_CACHE_DIR', '/data/tracks')
    TRACK_CLOSED_TTL_SECONDS = int(os.getenv('TRACK_CLOSED_TTL_SECONDS', 86400))
    TRACK_MAX_ENTRIES_PER_USER = int(os.getenv('TRACK_MAX_ENTRIES_PER_USER', 24))
    # Fetch windows up to this long are computed inline; longer ones run in the
    # background and the request returns 202.
    TRACK_INLINE_WINDOW_DAYS = int(os.getenv('TRACK_INLINE_WINDOW_DAYS', 31))
    # An open-ended entry validated against the recorder this recently is
    # served as-is, so a burst of reloads costs one recorder probe at most.
    TRACK_MIN_REFRESH_SECONDS = int(os.getenv('TRACK_MIN_REFRESH_SECONDS', 15))

    # --- Imported history (/api/me/imports) ---
    IMPORT_DIR = os.getenv('IMPORT_DIR', '/data/imports')
    # Upload cap for one export file; the whole body is decoded in memory.
    IMPORT_MAX_BYTES = int(os.getenv('IMPORT_MAX_BYTES', 64 * 1024 * 1024))

    # --- Google Photos layer (google_photos.py) ---
    # How two consecutive photos are joined. They apply to photos only.
    PHOTOS_ROUTE_NEAR_KM = float(os.getenv('PHOTOS_ROUTE_NEAR_KM', 20))
    PHOTOS_ROUTE_NEAR_HOURS = float(os.getenv('PHOTOS_ROUTE_NEAR_HOURS', 96))
    PHOTOS_ROUTE_MAX_KM = float(os.getenv('PHOTOS_ROUTE_MAX_KM', 60))
    PHOTOS_ROUTE_MAX_HOURS = float(os.getenv('PHOTOS_ROUTE_MAX_HOURS', 24))
    PHOTOS_FLIGHT_MIN_KM = float(os.getenv('PHOTOS_FLIGHT_MIN_KM', 800))
    PHOTOS_FLIGHT_MIN_KMH = float(os.getenv('PHOTOS_FLIGHT_MIN_KMH', 200))

    # --- Year in review (/api/me/wrapped, /api/wrapped/group) ---
    # Day/month boundaries for every account.
    WRAPPED_TZ = os.getenv('WRAPPED_TZ', 'America/Los_Angeles')
    # How long a summary of the current year is served before recomputing.
    WRAPPED_TTL_SECONDS = int(os.getenv('WRAPPED_TTL_SECONDS', 6 * 3600))
    # Group figures with fewer contributing accounts than this are withheld.
    WRAPPED_MIN_GROUP = int(os.getenv('WRAPPED_MIN_GROUP', 3))
