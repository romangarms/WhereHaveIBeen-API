"""
Build geodata/regions.json.gz, the outlines behind the countries/states count.

    python scripts/build_regions.py <dir with the two files>

- ne_10m_admin_0_countries.geojson (Natural Earth, public domain):
  https://github.com/nvkelso/natural-earth-vector/tree/master/geojson
- cb_2023_us_state_500k.zip, KML version (US Census Bureau, public domain):
  https://www2.census.gov/geo/tiger/GENZ2023/kml/cb_2023_us_state_500k.zip

Territories count as their sovereign state and are listed on their own too. DC and the US territories are left
out of the states.
"""
import gzip
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
import zipfile

import shapely
from shapely.geometry import MultiPolygon, Polygon, mapping, shape

KML = "{http://www.opengis.net/kml/2.2}"
NOT_STATES = {"DC", "PR", "VI", "GU", "AS", "MP"}
# Natural Earth files these with disputed scraps of land, or under another state.
OWN_COUNTRY = {"Palestine", "Western Sahara"}
# Rented or claimed land, not a place with its own name on a map.
NOT_TERRITORIES = {"Lease", "Indeterminate"}
SHORT_NAMES = {"Hong Kong S.A.R.": "Hong Kong", "Macao S.A.R": "Macao", "Aland": "Åland",
               "United States Virgin Islands": "US Virgin Islands"}
DECIMALS = 4


def countries(path):
    with open(path, encoding="utf-8") as fh:
        features = json.load(fh)["features"]
    parts = {}
    for f in features:
        p = f["properties"]
        if p["ADMIN"] in OWN_COUNTRY:
            name = p["ADMIN"]
        elif p["TYPE"] == "Indeterminate":
            continue
        else:
            name = p["SOVEREIGNT"]
        parts.setdefault(name, []).append(shape(f["geometry"]))
    return {name: shapely.union_all(geoms) for name, geoms in parts.items()}


def territories(path):
    with open(path, encoding="utf-8") as fh:
        features = json.load(fh)["features"]
    out = {}
    for f in features:
        p = f["properties"]
        name = p["ADMIN"]
        if name == p["SOVEREIGNT"] or name in OWN_COUNTRY or p["TYPE"] in NOT_TERRITORIES:
            continue
        out[SHORT_NAMES.get(name, name)] = shape(f["geometry"])
    return out


def _ring(element):
    text = element.find(f".//{KML}coordinates").text
    return [tuple(float(v) for v in c.split(",")[:2]) for c in text.split()]


def states(path):
    with zipfile.ZipFile(path) as z:
        kml = next(n for n in z.namelist() if n.endswith(".kml"))
        root = ET.fromstring(z.read(kml))
    out = {}
    for placemark in root.iter(f"{KML}Placemark"):
        html = placemark.find(f"{KML}description").text
        code = re.search(r"<th>STUSPS</th>\s*<td>(\w+)</td>", html).group(1)
        if code in NOT_STATES:
            continue
        out[code] = MultiPolygon([
            Polygon(_ring(p.find(f"{KML}outerBoundaryIs")),
                    [_ring(i) for i in p.findall(f"{KML}innerBoundaryIs")])
            for p in placemark.iter(f"{KML}Polygon")])
    return out


def _compact(regions):
    out = {}
    for name, geom in sorted(regions.items()):
        rounded = shapely.set_precision(shapely.make_valid(geom), 10 ** -DECIMALS)
        out[name] = mapping(shapely.transform(rounded, lambda c: c.round(DECIMALS)))
    return out


def main(src):
    world = os.path.join(src, "ne_10m_admin_0_countries.geojson")
    data = {
        "countries": _compact(countries(world)),
        "territories": _compact(territories(world)),
        "us_states": _compact(states(os.path.join(src, "cb_2023_us_state_500k.zip"))),
    }
    assert len(data["us_states"]) == 50
    out = os.path.join(os.path.dirname(__file__), "..", "geodata", "regions.json.gz")
    with gzip.GzipFile(out, "wb", mtime=0) as fh:
        fh.write(json.dumps(data, separators=(",", ":")).encode())
    print(f"wrote {len(data['countries'])} countries, {len(data['us_states'])} states and "
          f"{len(data['territories'])} territories "
          f"to {os.path.normpath(out)}")


if __name__ == "__main__":
    main(sys.argv[1])
