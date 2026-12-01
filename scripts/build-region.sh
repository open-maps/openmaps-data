#!/usr/bin/env bash
# Builds one region's routing graph and map file with its outline from the plan.
# Usage: build-region.sh PLAN_DIR SLUG PIECE_FILE OUT_DIR
set -euo pipefail
plan=$1
slug=$2
piece=$3
out=$4
here=$(dirname "$0")
# shellcheck source=scripts/common.sh
. "$here/common.sh"

planet=$(jq -r '.planet' "$plan/regions.json")
map_version=$(jq -r '.mapVersion' "$plan/regions.json")
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$out"
# The entry holds the outline, which can exceed the argument size limit, so it stays in a file.
jq --arg slug "$slug" '.regions[] | select(.slug == $slug)' "$plan/regions.json" >"$work/entry.json"

osm_date=$(osmium fileinfo -g header.option.osmosis_replication_timestamp "$piece" || true)
osmium extract --overwrite -s smart -S types=multipolygon,boundary -p "$plan/outlines/$slug.routing.geojson" \
  -o "$work/input.osm.pbf" "$piece"

valhalla_build_config \
  --mjolnir-tile-dir "$work/tiles" \
  --mjolnir-tile-extract "$work/$slug.valhalla.tar" \
  --mjolnir-admin "$work/admins.sqlite" \
  --mjolnir-timezone "$plan/timezones.sqlite" \
  --mjolnir-concurrency "$(nproc)" >"$work/valhalla.json"
valhalla_build_admins -c "$work/valhalla.json" "$work/input.osm.pbf"
valhalla_build_tiles -c "$work/valhalla.json" "$work/input.osm.pbf"
valhalla_build_extract -c "$work/valhalla.json" -O
rm -rf "$work/tiles" "$work/input.osm.pbf"
zstd -19 --long=27 -T0 --rm -q "$work/$slug.valhalla.tar" -o "$out/$slug.valhalla.tar.zst"

# The server allows downloads like this, and four parallel requests keep the load modest.
pmtiles extract "$planet" "$out/$slug.pmtiles" \
  --region="$plan/outlines/$slug.map.geojson" --minzoom=8 --maxzoom=14 --download-threads=4

# Describes FILE in INFO, splitting it into parts first when it is too large for a release.
file_info() {
  local file=$1 info=$2
  jq -n --arg name "$(basename "$file")" --argjson size "$(stat -c %s "$file")" \
    --arg sha256 "$(sha256sum "$file" | cut -d' ' -f1)" '{name: $name, size: $size, sha256: $sha256}' >"$info"
  if [ "$(stat -c %s "$file")" -gt "$(numfmt --from=iec "$part_size")" ]; then
    split -b "$part_size" -d -a 3 "$file" "$file.part"
    rm "$file"
    for part in "$file".part*; do
      jq -n --arg name "$(basename "$part")" --argjson size "$(stat -c %s "$part")" '{name: $name, size: $size}'
    done | jq -s . >"$work/parts.json"
    jq --slurpfile parts "$work/parts.json" '. + {parts: $parts[0]}' "$info" >"$info.new"
    mv "$info.new" "$info"
  fi
}
file_info "$out/$slug.pmtiles" "$work/map.json"
file_info "$out/$slug.valhalla.tar.zst" "$work/routing.json"
jq --arg osmDate "$osm_date" --arg mapVersion "$map_version" \
  --slurpfile map "$work/map.json" --slurpfile routing "$work/routing.json" \
  '. + {osmDate: $osmDate, mapVersion: $mapVersion, map: $map[0], routing: $routing[0]}' "$work/entry.json" >"$out/$slug.json"
