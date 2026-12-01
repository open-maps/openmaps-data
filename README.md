# openmaps-data

Weekly offline map and routing data for [OpenMaps](https://github.com/SeineEloquenz/openmaps), built on GitHub Actions and published as releases.

Each region comes as two files:

- `REGION.pmtiles`, the map from zoom 8 to 14, cut from the weekly planet of [OpenFreeMap](https://openfreemap.org) in the OpenMapTiles schema.
- `REGION.valhalla.tar.zst`, a [Valhalla](https://github.com/valhalla/valhalla) routing graph for cars, bikes and walking. It reaches 25 km into neighbouring regions, so routes across borders work.

`world.pmtiles` holds the whole world up to zoom 7.

The app reads `index.json` from the latest release. It lists every region with its country, outline, file sizes, SHA-256 checksums and the date of its OpenStreetMap data. A file over GitHub's 2 GiB limit is listed as `parts` to download in order and join, and the checksum covers the joined file. Region ids are ISO 3166 codes such as `lu` or `de-by`, or `r` and the OSM relation id where a boundary has no code.

## How a run works

1. `scripts/plan.py` notes the date and this week's planet files.
2. `scripts/filter.sh` streams the weekly planet from the [AWS Open Data](https://registry.opendata.aws/osm/) bucket three times, as a runner has too little disk to keep it. It keeps what routing needs, administrative boundaries included, and stores it in a temporary release.
3. `scripts/regions.py` counts the routing nodes per 0.1° cell and starts with one region per country. A region with more than 35 million nodes, about a 1.5 GB extract, is split into its next level of boundaries, such as states. Regions that others already cover, such as a kingdom around its countries, are left out.
4. Cut jobs split the routing world into pieces of neighbouring regions, three per job, as each piece takes about 4 GB of memory.
5. Build jobs take batches of neighbouring regions from their piece. They build each routing graph from its region plus the margin, and cut its map from the OpenFreeMap planet.
6. `scripts/publish.py` writes `index.json` and publishes the releases. A region that failed keeps its previous build. Releases nothing links to any more are deleted.

To build only some regions, start the workflow by hand with their ids, such as `lu,de-bw`.

## Local runs

```sh
nix develop
python3 scripts/plan.py --out plan
scripts/timezones.sh plan
```

`scripts/regions.py plan WORLD.osm.pbf` then chooses the regions from any routing extract made by `scripts/filter.sh`.

## Licences

Map data © OpenStreetMap contributors, available under the [Open Database License](https://opendatacommons.org/licenses/odbl/). Map tiles follow the [OpenMapTiles](https://openmaptiles.org) schema, © OpenMapTiles. The scripts are under the GNU AGPL 3.0.
