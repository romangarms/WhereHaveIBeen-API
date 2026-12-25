"""
Offline lookup of the countries, US states and territories a set of points falls in.
Nothing leaves the server.

geodata/regions.json.gz is built by scripts/build_regions.py.
"""

import gzip
import json
import os
import threading
from typing import NamedTuple

import numpy as np
import shapely
from shapely.geometry import shape

DATA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "geodata", "regions.json.gz")
USA = "United States of America"
STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa",
    "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
    "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire",
    "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
    "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee",
    "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
# About 100 m, in line with the accuracy of the outlines.
POINT_DECIMALS = 3

_outlines = None
# Prepared geometries build their index on first use, which is not thread-safe.
_lock = threading.Lock()


class Visited(NamedTuple):
    """Country names, state postal codes and territory names. A territory's
    sovereign state is among the countries too."""
    countries: set
    us_states: set
    territories: set

    def union(self, other):
        return Visited(*(a | b for a, b in zip(self, other)))


def point_key(lon, lat):
    """Rounded point, so a long history collapses to its distinct spots."""
    return round(lon, POINT_DECIMALS), round(lat, POINT_DECIMALS)


def _load():
    with gzip.open(DATA_PATH, "rt", encoding="utf-8") as fh:
        data = json.load(fh)
    out = {}
    for kind, outlines in data.items():
        out[kind] = [(name, shape(geom)) for name, geom in outlines.items()]
        for _, geom in out[kind]:
            shapely.prepare(geom)
    return out


def _match(outlines, xy):
    """(names hit, mask of the points inside any outline)."""
    names, matched = set(), np.zeros(len(xy), dtype=bool)
    for name, geom in outlines:
        minx, miny, maxx, maxy = geom.bounds
        near = np.flatnonzero((xy[:, 0] >= minx) & (xy[:, 0] <= maxx)
                              & (xy[:, 1] >= miny) & (xy[:, 1] <= maxy))
        if not len(near):
            continue
        inside = near[shapely.contains_xy(geom, xy[near, 0], xy[near, 1])]
        if len(inside):
            names.add(name)
            matched[inside] = True
    return names, matched


def visited(points):
    """Visited for (lon, lat) points."""
    global _outlines
    if not points:
        return Visited(set(), set(), set())
    xy = np.array(list(points), dtype=float)
    with _lock:
        if _outlines is None:
            _outlines = _load()
        states, in_state = _match(_outlines["us_states"], xy)
        # The state outlines are the finer ones, so they settle the points along
        # the Canadian and Mexican borders.
        countries, _ = _match(_outlines["countries"], xy[~in_state])
        territories, _ = _match(_outlines["territories"], xy[~in_state])
    if states:
        countries.add(USA)
    return Visited(countries, states, territories)
