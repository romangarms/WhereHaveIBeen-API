"""
Build geodata/places.tsv.gz from GeoNames dumps (https://download.geonames.org/export/dump/,
CC BY 4.0): cities1000.zip, admin1CodesASCII.txt, countryInfo.txt.

    python scripts/build_places.py <dir with the three files>

Output columns: name, admin1 name, country code, country name, lat, lon, population.
"""
import csv
import gzip
import io
import os
import sys
import zipfile


def main(src):
    admin1 = {}
    with open(os.path.join(src, "admin1CodesASCII.txt"), encoding="utf-8") as fh:
        for line in fh:
            code, name, _ascii, _gid = line.rstrip("\n").split("\t")
            admin1[code] = name
    countries = {}
    with open(os.path.join(src, "countryInfo.txt"), encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("#"):
                continue
            cols = line.rstrip("\n").split("\t")
            countries[cols[0]] = cols[4]
    rows = 0
    out = os.path.join(os.path.dirname(__file__), "..", "geodata", "places.tsv.gz")
    with zipfile.ZipFile(os.path.join(src, "cities1000.zip")) as z, \
            z.open("cities1000.txt") as raw, \
            gzip.open(out, "wt", encoding="utf-8", newline="") as dst:
        w = csv.writer(dst, delimiter="\t", lineterminator="\n")
        for line in io.TextIOWrapper(raw, encoding="utf-8"):
            c = line.rstrip("\n").split("\t")
            name, lat, lon, fclass, cc, a1, pop = c[1], c[4], c[5], c[6], c[8], c[10], c[14]
            if fclass != "P":
                continue
            w.writerow([name, admin1.get(f"{cc}.{a1}", ""), cc, countries.get(cc, cc),
                        f"{float(lat):.4f}", f"{float(lon):.4f}", pop or "0"])
            rows += 1
    print(f"wrote {rows} places to {os.path.normpath(out)}")


if __name__ == "__main__":
    main(sys.argv[1])
