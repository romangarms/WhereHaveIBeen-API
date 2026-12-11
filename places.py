"""
Offline reverse geocoding: the nearest GeoNames populated place (population
1000+) to a coordinate. Nothing leaves the server.

geodata/places.tsv.gz is built by scripts/build_places.py from the GeoNames dumps
(CC BY 4.0). Lookups go through a coarse lat/lon grid, so a query only
compares against the places in its own and neighbouring cells.
"""

import csv
import gzip
import math
import os
import threading
from typing import NamedTuple

DATA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "geodata", "places.tsv.gz")
CELL_DEG = 0.25
MAX_KM = 25.0
# Smaller places are mostly unincorporated neighbourhoods that would split one
# town into several "cities".
MIN_POPULATION = 5000


class Place(NamedTuple):
    name: str
    admin1: str
    cc: str
    country: str
    lat: float
    lon: float

    @property
    def key(self):
        return f"{self.cc}|{self.admin1}|{self.name}"

    def as_dict(self):
        return {"name": self.name, "admin1": self.admin1, "cc": self.cc,
                "country": self.country}


def _cell(lat, lon):
    return int(math.floor(lat / CELL_DEG)), int(math.floor(lon / CELL_DEG))


class Gazetteer:
    def __init__(self, places):
        self.places = places
        self.grid = {}
        for i, p in enumerate(places):
            self.grid.setdefault(_cell(p.lat, p.lon), []).append(i)

    @classmethod
    def load(cls, path=DATA_PATH, min_population=MIN_POPULATION):
        places = []
        with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
            for row in csv.reader(fh, delimiter="\t"):
                if int(row[6] or 0) < min_population:
                    continue
                places.append(Place(row[0], row[1], row[2], row[3], float(row[4]), float(row[5])))
        return cls(places)

    def nearest(self, lat, lon, max_km=MAX_KM):
        """The closest place within max_km, or None (open sea, wilderness)."""
        cy, cx = _cell(lat, lon)
        coslat = math.cos(math.radians(lat))
        best, best_d2 = None, None
        # Enough neighbouring cells to cover max_km in every direction.
        ry = max(1, math.ceil(max_km / (111.2 * CELL_DEG)))
        rx = max(1, math.ceil(max_km / (111.2 * CELL_DEG * max(coslat, 0.05))))
        for dy in range(-ry, ry + 1):
            for dx in range(-rx, rx + 1):
                for i in self.grid.get((cy + dy, cx + dx), ()):
                    p = self.places[i]
                    d2 = (p.lat - lat) ** 2 + ((p.lon - lon) * coslat) ** 2
                    if best_d2 is None or d2 < best_d2:
                        best, best_d2 = p, d2
        if best is None or math.sqrt(best_d2) * 111.2 > max_km:
            return None
        return best


_default = None
_lock = threading.Lock()


def gazetteer():
    """The shared Gazetteer, loaded on first use (~2 s, ~60 MB)."""
    global _default
    with _lock:
        if _default is None:
            _default = Gazetteer.load()
        return _default
