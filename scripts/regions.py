"""Chooses the regions from the boundaries and data density of the routing world and adds them to plan/regions.json."""

import argparse
import json
import math
import subprocess
import tempfile
from pathlib import Path

import duckdb
import numpy as np
from shapely import STRtree, contains_xy, make_valid, prepare
from shapely.affinity import scale
from shapely.geometry import box, mapping, shape
from shapely.ops import unary_union

# A region with more routing nodes is split into its next level of boundaries, about what a 1.5 GB Geofabrik extract holds.
MAX_REGION_NODES = 35_000_000
# The part of a split region outside all its subdivisions becomes a region of its own only with this many nodes.
MIN_REST_NODES = 200_000
# Subdivisions only replace a region if they hold at least this share of its nodes.
SPLIT_SHARE = 0.5
# A region whose nodes other regions already hold, such as a kingdom around its countries, is left out.
COVERED_SHARE = 0.9
LEVELS = (2, 3, 4, 5, 6)
CELL_DEGREES = 0.1
# Routes stay possible this far into neighbouring regions.
ROUTING_MARGIN_KM = 25
# Map files overlap slightly so no tiles go missing along borders.
MAP_MARGIN_KM = 2
ORI_MARGIN_KM = 2
# Batches stay small enough for one runner and its six hour limit.
BATCH_NODES = 2 * MAX_REGION_NODES
BATCH_REGIONS = 25
BAND_DEGREES = 5
# Routing nodes in one piece of the world, which each of its builds downloads.
PIECE_NODES = 6 * MAX_REGION_NODES
# osmium needs about 4 GB of memory per piece it cuts from the world, as much as its largest node ID demands.
PIECES_PER_CUT = 3
# GitHub allows 1000 files per release, and each region has three.
RELEASE_REGIONS = 300
# The areas of the open-road-incidents server, which routes cars across all of them in one graph. Keep in step with its graph.regions.
ORI_AREAS = {
    "at",
    "be",
    "ca-bc",
    "ca-qc",
    "ch",
    "cy",
    "de",
    "dk",
    "es",
    "fi",
    "fr",
    "gb-wls",
    "is",
    "lt",
    "lu",
    "nl",
    "nz",
}
KM_PER_DEGREE = 111.32
WORLD = box(-180, -90, 180, 90)


class Cells:
    """Road nodes counted per grid cell, to weigh any outline by the data inside it."""

    def __init__(self, world):
        connection = duckdb.connect()
        connection.execute("INSTALL spatial")
        connection.execute("LOAD spatial")
        rows = connection.execute(
            f"""
            SELECT floor(lon / {CELL_DEGREES})::INT, floor(lat / {CELL_DEGREES})::INT, count(*)
            FROM ST_ReadOSM(?) WHERE kind = 'node' GROUP BY ALL
            """,
            [str(world)],
        ).fetchnumpy()
        x, y, self.nodes = (rows[key] for key in rows)
        self.x = (x + 0.5) * CELL_DEGREES
        self.y = (y + 0.5) * CELL_DEGREES

    def inside(self, geometry):
        west, south, east, north = geometry.bounds
        near = np.flatnonzero((self.x >= west) & (self.x <= east) & (self.y >= south) & (self.y <= north))
        return near[contains_xy(geometry, self.x[near], self.y[near])]

    def count(self, cells):
        return int(self.nodes[cells].sum())


class Area:
    def __init__(self, area_id, osm_id, level, name, geometry, cells, code=None):
        self.id = area_id
        self.osm_id = osm_id
        self.level = level
        self.name = name
        self.code = code
        self.shape = geometry
        self.country = None
        self._cells = None
        self._nodes = None
        self._all_cells = cells

    @classmethod
    def of(cls, properties, geometry, cells):
        osm_id = properties["@id"]
        level = int(properties["admin_level"])
        code = properties.get("ISO3166-1:alpha2") if level == 2 else properties.get("ISO3166-2")
        code = code.lower() if code else None
        name = properties.get("name:en") or properties.get("name") or f"Relation {osm_id}"
        return cls(code or f"r{osm_id}", osm_id, level, name, geometry, cells, code)

    @property
    def cells(self):
        if self._cells is None:
            prepare(self.shape)
            self._cells = self._all_cells.inside(self.shape)
        return self._cells

    @property
    def nodes(self):
        if self._nodes is None:
            self._nodes = self._all_cells.count(self.cells)
        return self._nodes


def roads(world, directory):
    """The ways Valhalla routes on with their nodes, without the boundaries that make roadless areas look full."""
    path = directory / "roads.osm.pbf"
    subprocess.run(
        ["osmium", "tags-filter", "--overwrite", "-o", path, world, "w/highway", "w/route=ferry,shuttle_train"],
        check=True,
    )
    return path


def boundaries(world, directory):
    """Every administrative area of the levels regions are made of, as polygons assembled by osmium."""
    levels = ",".join(map(str, LEVELS))
    subprocess.run(
        ["osmium", "tags-filter", "--overwrite", "-o", directory / "admin.osm.pbf", world, f"r/admin_level={levels}"],
        check=True,
    )
    subprocess.run(
        ["osmium", "export", "--overwrite", "-f", "geojsonseq", "--geometry-types=polygon", "-a", "type,id"]
        + ["-o", directory / "admin.geojsonseq", directory / "admin.osm.pbf"],
        check=True,
    )
    with open(directory / "admin.geojsonseq") as lines:
        for line in lines:
            feature = json.loads(line.lstrip("\x1e"))
            properties = feature["properties"]
            if properties.get("@type") != "relation" or properties.get("boundary") != "administrative":
                continue
            if properties.get("admin_level") not in map(str, LEVELS):
                continue
            geometry = make_valid(shape(feature["geometry"]))
            if not geometry.is_empty and geometry.area > 0:
                yield properties, geometry


class Chooser:
    def __init__(self, areas, cells):
        self.areas = areas
        self.cells = cells
        self.points = STRtree([area.shape.representative_point() for area in areas])

    def inside(self, area):
        return [
            other
            for other in (self.areas[index] for index in self.points.query(area.shape, predicate="contains"))
            if other.level > area.level
        ]

    def split(self, area):
        """The area as one region, or as its subdivisions where it holds too much data."""
        nodes = area.nodes
        if nodes <= MAX_REGION_NODES:
            return [area]
        candidates = self.inside(area)
        for level in sorted({other.level for other in candidates}):
            kids = [other for other in candidates if other.level == level]
            covered = np.unique(np.concatenate([kid.cells for kid in kids]))
            if self.cells.count(np.intersect1d(area.cells, covered)) >= SPLIT_SHARE * nodes:
                break
        else:
            return [area]
        regions = []
        for kid in kids:
            kid.country = area.country
            regions += self.split(kid)
        rest = np.setdiff1d(area.cells, covered)
        if self.cells.count(rest) >= MIN_REST_NODES:
            outline = make_valid(area.shape.difference(unary_union([kid.shape for kid in kids])))
            if not outline.is_empty:
                other = Area(f"{area.id}-other", area.osm_id, area.level, f"{area.name} (other)", outline, self.cells)
                other.country = area.country
                other._cells = rest
                regions.append(other)
        return regions


def without_covered(regions, cells):
    holders = np.zeros(len(cells.nodes), dtype=np.int32)
    for region in regions:
        holders[region.cells] += 1
    kept = []
    for region in sorted(regions, key=lambda region: -region.nodes):
        if cells.count(region.cells[holders[region.cells] > 1]) >= COVERED_SHARE * region.nodes:
            holders[region.cells] -= 1
        else:
            kept.append(region)
    return kept


def buffered(geometry, km):
    """The geometry grown by roughly [km] in every direction, measured on the ground rather than in degrees."""
    latitude = geometry.centroid.y
    squeeze = max(math.cos(math.radians(latitude)), 0.05)
    flat = scale(geometry, xfact=squeeze, yfact=1, origin=(0, 0))
    return scale(flat.buffer(km / KM_PER_DEGREE), xfact=1 / squeeze, yfact=1, origin=(0, 0))


def write_outline(path, geometry):
    """Writes [geometry] as GeoJSON, cut at the antimeridian and the poles, which osmium refuses to go beyond."""
    clipped = geometry.intersection(WORLD)
    parts = getattr(clipped, "geoms", [clipped])
    geometry = unary_union([part for part in parts if part.geom_type in ("Polygon", "MultiPolygon")])
    path.write_text(json.dumps({"type": "Feature", "properties": {}, "geometry": mapping(geometry)}))


def batched(regions):
    """Groups neighbouring regions of a country into build jobs."""
    regions = sorted(
        regions,
        key=lambda region: (
            region.country,
            round(region.shape.centroid.y / BAND_DEGREES),
            region.shape.centroid.x,
        ),
    )
    batches, current, total = [], [], 0
    for region in regions:
        if current and (total + region.nodes > BATCH_NODES or len(current) >= BATCH_REGIONS):
            batches.append(current)
            current, total = [], 0
        current.append(region)
        total += region.nodes
    if current:
        batches.append(current)
    return batches


def pieced(batches):
    """Groups batches into pieces of the world, which their builds download instead of the whole world."""
    pieces, current, total = [], [], 0
    for batch in batches:
        nodes = sum(region.nodes for region in batch)
        if current and total + nodes > PIECE_NODES:
            pieces.append(current)
            current, total = [], 0
        current.append(batch)
        total += nodes
    if current:
        pieces.append(current)
    return pieces


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("plan", type=Path)
    parser.add_argument("world", type=Path)
    parser.add_argument("--only", default="", help="comma separated region ids to build, all when empty")
    parser.add_argument("--ori", action="store_true", help="also build the car graph of open-road-incidents")
    args = parser.parse_args()
    only = {region for region in args.only.split(",") if region}

    with tempfile.TemporaryDirectory() as directory:
        cells = Cells(roads(args.world, Path(directory)))
        areas = [
            Area.of(properties, geometry, cells) for properties, geometry in boundaries(args.world, Path(directory))
        ]
    chooser = Chooser(areas, cells)
    world = []
    for country in (area for area in areas if area.level == 2):
        country.country = country.id
        world += chooser.split(country)
    # Valhalla cannot build a graph for an area without roads.
    world = without_covered([region for region in world if region.nodes], cells)
    seen = set()
    for region in sorted(world, key=lambda region: region.osm_id):
        if region.id in seen:
            region.id = f"{region.id}-r{region.osm_id}"
        seen.add(region.id)
    releases = {
        region.id: f"regions{number // RELEASE_REGIONS + 1}"
        for number, region in enumerate(sorted(world, key=lambda region: region.id))
    }
    selected = [region for region in world if not only or region.id in only]

    plan = json.loads((args.plan / "regions.json").read_text())
    outlines = args.plan / "outlines"
    outlines.mkdir(exist_ok=True)
    routing_areas = {}
    entries = []
    for region in sorted(selected, key=lambda region: region.id):
        routing_areas[region.id] = buffered(region.shape, ROUTING_MARGIN_KM)
        write_outline(outlines / f"{region.id}.routing.geojson", routing_areas[region.id])
        write_outline(outlines / f"{region.id}.map.geojson", buffered(region.shape, MAP_MARGIN_KM))
        west, south, east, north = region.shape.bounds
        entries.append(
            {
                "id": region.id,
                "slug": region.id,
                "name": region.name,
                "country": region.country,
                "release": releases[region.id],
                "bbox": [round(value, 4) for value in (west, south, east, north)],
                "outline": mapping(region.shape.simplify(0.01, preserve_topology=True)),
            }
        )

    batches, pieces = [], []
    for number, piece in enumerate(pieced(batched(selected))):
        piece_id = f"{number:03d}"
        ids = [region.id for batch in piece for region in batch]
        write_outline(outlines / f"piece-{piece_id}.geojson", unary_union([routing_areas[i] for i in ids]))
        pieces.append(piece_id)
        for batch in piece:
            batches.append({"id": f"{len(batches):03d}", "piece": piece_id, "regions": [r.id for r in batch]})
    ori = [area.shape for area in areas if args.ori and area.code in ORI_AREAS]
    if ori:
        write_outline(outlines / "piece-ori.geojson", buffered(unary_union(ori), ORI_MARGIN_KM))
        pieces.append("ori")
    cuts = [
        {"id": f"{number:03d}", "pieces": pieces[start : start + PIECES_PER_CUT]}
        for number, start in enumerate(range(0, len(pieces), PIECES_PER_CUT))
    ]

    plan.update(regions=entries, world=sorted(region.id for region in world), batches=batches, cuts=cuts, ori=bool(ori))
    (args.plan / "regions.json").write_text(json.dumps(plan))
    print(
        f"{len(entries)} of {len(world)} regions in {len(batches)} batches, {len(pieces)} pieces cut by {len(cuts)} jobs"
    )


if __name__ == "__main__":
    main()
