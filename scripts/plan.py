"""Chooses the regions to build this week and writes plan/regions.json and the outlines each build cuts with."""

import argparse
import json
import math
import re
import socket
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from shapely import make_valid
from shapely.affinity import scale
from shapely.geometry import box, mapping, shape
from shapely.ops import unary_union

INDEX = "https://download.geofabrik.de/index-v1.json"
PLANET_INDEX = "https://btrfs.openfreemap.com/files.txt"
PLANET_BASE = "https://btrfs.openfreemap.com/"
# The weekly planets in the AWS Open Data programme, which pays for their downloads.
OSM_BUCKET = "https://osm-pds.s3.amazonaws.com/"
USER_AGENT = "openmaps-data (https://github.com/open-maps/openmaps-data)"

# Larger extracts are split into their Geofabrik subregions, keeping each build and file well within runner and release limits.
MAX_EXTRACT_BYTES = 1_500_000_000
# Routes stay possible this far into neighbouring regions.
ROUTING_MARGIN_KM = 25
# Map files overlap slightly so no tiles go missing along borders.
MAP_MARGIN_KM = 2
# A region made up of other chosen regions, such as "alps" or "us-west", is a grouping and is left out.
COVERED_SHARE = 0.9
GROUPING_MEMBERS = 2
GROUPING_SHARE = 0.5
# Batches stay small enough for one runner and its six hour limit.
BATCH_BYTES = 3_000_000_000
BATCH_REGIONS = 25
BAND_DEGREES = 5
SIZE_REQUESTS = 8
# Geofabrik sizes of the regions in one piece of the world, which each of its builds downloads in routing form.
PIECE_BYTES = 9_000_000_000
# osmium needs about 4 GB of memory per piece it cuts from the world, as much as its largest node ID demands.
PIECES_PER_CUT = 3
ORI_MARGIN_KM = 2
# The regions of the open-road-incidents server, which routes cars across all of them in one graph. Keep in step with its graph.regions.
ORI_COUNTRIES = {
    "austria",
    "belgium",
    "british-columbia",
    "cyprus",
    "denmark",
    "finland",
    "france",
    "germany",
    "iceland",
    "lithuania",
    "luxembourg",
    "netherlands",
    "new-zealand",
    "quebec",
    "spain",
    "switzerland",
    "wales",
}
KM_PER_DEGREE = 111.32
WORLD = box(-180, -90, 180, 90)


# GitHub's runners have no IPv6 route, and urllib does not fall back to IPv4 by itself.
_getaddrinfo = socket.getaddrinfo
socket.getaddrinfo = lambda host, port, family=0, *args, **kwargs: _getaddrinfo(
    host, port, socket.AF_INET, *args, **kwargs
)


def fetch(url, method="GET"):
    request = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(request, timeout=120)


def extract_size(url):
    with fetch(url, "HEAD") as response:
        return int(response.headers["Content-Length"])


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


def buffered(geometry, km):
    """The geometry grown by roughly [km] in every direction, measured on the ground rather than in degrees."""
    latitude = geometry.centroid.y
    squeeze = max(math.cos(math.radians(latitude)), 0.05)
    flat = scale(geometry, xfact=squeeze, yfact=1, origin=(0, 0))
    return scale(flat.buffer(km / KM_PER_DEGREE), xfact=1 / squeeze, yfact=1, origin=(0, 0))


def continent_of(region, regions):
    while regions[region]["parent"]:
        region = regions[region]["parent"]
    return region


def choose(regions, children, only):
    chosen = []

    def visit(region):
        kids = children.get(region, [])
        if kids and extract_size(regions[region]["pbf"]) > MAX_EXTRACT_BYTES:
            for kid in kids:
                visit(kid)
        else:
            chosen.append(region)

    for top in sorted(region for region, info in regions.items() if not info["parent"]):
        visit(top)

    kept = set(chosen)
    for region in sorted(chosen, key=lambda region: -regions[region]["shape"].area):
        outline = regions[region]["shape"]
        touching = [other for other in kept if other != region and regions[other]["shape"].intersects(outline)]
        if not touching:
            continue
        covered = outline.intersection(unary_union([regions[other]["shape"] for other in touching])).area
        inside = [
            other
            for other in touching
            if regions[other]["shape"].intersection(outline).area >= COVERED_SHARE * regions[other]["shape"].area
        ]
        if covered >= COVERED_SHARE * outline.area or (
            len(inside) >= GROUPING_MEMBERS and covered >= GROUPING_SHARE * outline.area
        ):
            kept.discard(region)
    kept = sorted(kept)
    if only:
        kept = [region for region in kept if region in only]
    return sorted(kept)


def sizes_of(urls):
    with ThreadPoolExecutor(max_workers=SIZE_REQUESTS) as pool:
        return dict(zip(urls, pool.map(extract_size, urls)))


def batched(entries, regions, sizes):
    """Groups neighbouring regions into build jobs."""
    groups = {}
    for entry in entries:
        groups.setdefault((entry["continent"], regions[entry["id"]]["parent"] or ""), []).append(entry)
    batches = []
    for _, members in sorted(groups.items()):
        members.sort(
            key=lambda entry: (
                round(regions[entry["id"]]["shape"].centroid.y / BAND_DEGREES),
                regions[entry["id"]]["shape"].centroid.x,
            )
        )
        current, total = [], 0
        for entry in members:
            size = sizes[regions[entry["id"]]["pbf"]]
            if current and (total + size > BATCH_BYTES or len(current) >= BATCH_REGIONS):
                batches.append(current)
                current, total = [], 0
            current.append(entry)
            total += size
        if current:
            batches.append(current)
    return batches


def pieces_of(batches, regions, sizes):
    """Groups neighbouring batches into pieces of the world, which their builds download instead of the whole world."""
    pieces, current, total = [], [], 0
    for batch in batches:
        size = sum(sizes[regions[entry["id"]]["pbf"]] for entry in batch)
        if current and (total + size > PIECE_BYTES or batch[0]["continent"] != current[0][0]["continent"]):
            pieces.append(current)
            current, total = [], 0
        current.append(batch)
        total += size
    if current:
        pieces.append(current)
    return pieces


def in_countries(region, regions, countries):
    while region:
        if region in countries:
            return True
        region = regions[region]["parent"]
    return False


def write_outline(path, geometry):
    """Writes [geometry] as GeoJSON, cut at the antimeridian and the poles, which osmium refuses to go beyond."""
    clipped = geometry.intersection(WORLD)
    parts = getattr(clipped, "geoms", [clipped])
    geometry = unary_union([part for part in parts if part.geom_type in ("Polygon", "MultiPolygon")])
    path.write_text(json.dumps({"type": "Feature", "properties": {}, "geometry": mapping(geometry)}))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=Path("plan"))
    parser.add_argument("--only", default="", help="comma separated Geofabrik ids to build, all when empty")
    parser.add_argument("--ori", action="store_true", help="also build the car graph of open-road-incidents")
    args = parser.parse_args()
    only = {region for region in args.only.split(",") if region}

    with fetch(INDEX) as response:
        index = json.load(response)
    regions = {}
    children = {}
    for feature in index["features"]:
        properties = feature["properties"]
        if "pbf" not in properties["urls"] or not feature.get("geometry"):
            continue
        region = properties["id"]
        regions[region] = {
            "name": properties["name"],
            "parent": properties.get("parent"),
            "pbf": properties["urls"]["pbf"],
            "shape": make_valid(shape(feature["geometry"])),
        }
    for region, info in regions.items():
        if info["parent"]:
            children.setdefault(info["parent"], []).append(region)

    selected = choose(regions, children, only)
    world = selected if not only else choose(regions, children, set())
    planet_url, map_version = latest_planet()
    osm_planet, osm_planet_bytes = latest_osm_planet()

    outlines = args.out / "outlines"
    outlines.mkdir(parents=True, exist_ok=True)
    entries = []
    routing_areas = {}
    for region in selected:
        info = regions[region]
        slug = region.replace("/", "_")
        routing_areas[slug] = buffered(info["shape"], ROUTING_MARGIN_KM)
        write_outline(outlines / f"{slug}.routing.geojson", routing_areas[slug])
        write_outline(outlines / f"{slug}.map.geojson", buffered(info["shape"], MAP_MARGIN_KM))
        west, south, east, north = info["shape"].bounds
        entries.append(
            {
                "id": region,
                "slug": slug,
                "name": info["name"],
                "continent": continent_of(region, regions),
                "bbox": [round(value, 4) for value in (west, south, east, north)],
                "outline": mapping(info["shape"].simplify(0.01, preserve_topology=True)),
            }
        )

    sizes = sizes_of(sorted(regions[entry["id"]]["pbf"] for entry in entries))
    batches, pieces = [], []
    for piece_number, piece in enumerate(pieces_of(batched(entries, regions, sizes), regions, sizes)):
        piece_id = f"{piece_number:03d}"
        slugs = [entry["slug"] for batch in piece for entry in batch]
        write_outline(outlines / f"piece-{piece_id}.geojson", unary_union([routing_areas[slug] for slug in slugs]))
        pieces.append(piece_id)
        for batch in piece:
            batches.append(
                {"id": f"{len(batches):03d}", "piece": piece_id, "regions": [entry["slug"] for entry in batch]}
            )
    ori = [region for region in world if args.ori and in_countries(region, regions, ORI_COUNTRIES)]
    if ori:
        area = buffered(unary_union([regions[region]["shape"] for region in ori]), ORI_MARGIN_KM)
        write_outline(outlines / "piece-ori.geojson", area)
        pieces.append("ori")
    cuts = [
        {"id": f"{number:03d}", "pieces": pieces[start : start + PIECES_PER_CUT]}
        for number, start in enumerate(range(0, len(pieces), PIECES_PER_CUT))
    ]

    plan = {
        "date": date.today().isoformat(),
        "planet": planet_url,
        "osmPlanet": osm_planet,
        "osmPlanetBytes": osm_planet_bytes,
        "mapVersion": map_version,
        "regions": entries,
        "batches": batches,
        "cuts": cuts,
        "ori": bool(ori),
    }
    (args.out / "regions.json").write_text(json.dumps(plan))
    print(f"{len(entries)} regions in {len(batches)} batches, map version {map_version}")
    print(f"{len(pieces)} pieces cut by {len(cuts)} jobs")


if __name__ == "__main__":
    main()
