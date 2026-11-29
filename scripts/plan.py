"""Writes plan/regions.json with this week's date and planet files. scripts/regions.py adds the regions later."""

import argparse
import json
import re
import socket
import urllib.request
from datetime import date
from pathlib import Path

PLANET_INDEX = "https://btrfs.openfreemap.com/files.txt"
PLANET_BASE = "https://btrfs.openfreemap.com/"
# The weekly planets in the AWS Open Data programme, which pays for their downloads.
OSM_BUCKET = "https://osm-pds.s3.amazonaws.com/"
USER_AGENT = "openmaps-data (https://github.com/open-maps/openmaps-data)"


# GitHub's runners have no IPv6 route, and urllib does not fall back to IPv4 by itself.
_getaddrinfo = socket.getaddrinfo
socket.getaddrinfo = lambda host, port, family=0, *args, **kwargs: _getaddrinfo(
    host, port, socket.AF_INET, *args, **kwargs
)


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(request, timeout=120)


def latest_planet():
    with fetch(PLANET_INDEX) as response:
        lines = response.read().decode().split()
    planets = sorted(line for line in lines if re.fullmatch(r"areas/planet/[^/]+/tiles\.pmtiles", line))
    path = planets[-1]
    return PLANET_BASE + path, path.split("/")[2]


def latest_osm_planet():
    """The newest dated planet and its size. A dated file never changes, unlike planet-latest, which is replaced weekly."""
    year = date.today().year
    planets = []
    for prefix in (year - 1, year):
        with fetch(f"{OSM_BUCKET}?list-type=2&prefix={prefix}/") as response:
            listing = response.read().decode()
        planets += re.findall(r"<Key>(\d{4}/planet-\d{6}\.osm\.pbf)</Key>.*?<Size>(\d+)</Size>", listing)
    key, size = max(planets)
    return OSM_BUCKET + key, int(size)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=Path("plan"))
    args = parser.parse_args()
    planet_url, map_version = latest_planet()
    osm_planet, osm_planet_bytes = latest_osm_planet()
    args.out.mkdir(parents=True, exist_ok=True)
    plan = {
        "date": date.today().isoformat(),
        "planet": planet_url,
        "mapVersion": map_version,
        "osmPlanet": osm_planet,
        "osmPlanetBytes": osm_planet_bytes,
    }
    (args.out / "regions.json").write_text(json.dumps(plan))
    print(f"{osm_planet}, map version {map_version}")


if __name__ == "__main__":
    main()
