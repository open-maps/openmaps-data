#!/usr/bin/env bash
# Chooses this week's regions from the routing world and adds them to the plan.
# Usage: regions.sh PLAN_DIR STAGING_TAG [regions.py options]
set -euo pipefail
plan=$1
staging=$2
shift 2
here=$(dirname "$0")
# shellcheck source=scripts/common.sh
. "$here/common.sh"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
download_parts "$staging" world.routing.osm.pbf "$work/world.osm.pbf"
python3 "$here/regions.py" "$plan" "$work/world.osm.pbf" "$@"
