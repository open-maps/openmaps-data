#!/usr/bin/env bash
# Cuts the pieces of one cut job from the routing world and uploads each in parts.
# Usage: cut.sh PLAN_DIR CUT_ID STAGING_TAG
set -euo pipefail
plan=$(cd "$1" && pwd)
cut=$2
staging=$3
here=$(dirname "$0")
# shellcheck source=scripts/common.sh
. "$here/common.sh"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/pieces"
download_parts "$staging" world.routing.osm.pbf "$work/world.osm.pbf"

mapfile -t pieces < <(jq -r --arg cut "$cut" '.cuts[] | select(.id == $cut) | .pieces[]' "$plan/regions.json")
jq -n --arg plan "$plan" --args '{extracts: [$ARGS.positional[] | {
    output: "piece-\(.).osm.pbf",
    output_header: {osmosis_replication_timestamp: null},
    polygon: {file_name: "\($plan)/outlines/piece-\(.).geojson", file_type: "geojson"}
  }]}' "${pieces[@]}" >"$work/config.json"
# Boundaries stay complete, as Valhalla takes country rules such as the driving side from them.
osmium extract --overwrite -s smart -S types=multipolygon,boundary -c "$work/config.json" -d "$work/pieces" "$work/world.osm.pbf"
rm "$work/world.osm.pbf"

for piece in "${pieces[@]}"; do
  upload_parts "$staging" "piece-$piece.osm.pbf" <"$work/pieces/piece-$piece.osm.pbf"
  rm "$work/pieces/piece-$piece.osm.pbf"
done
