#!/usr/bin/env bash
# Streams the planet three times and uploads everything routing needs as world.routing.osm.pbf in parts.
# Usage: filter.sh PLAN_DIR STAGING_TAG
set -euo pipefail
plan=$1
staging=$2
here=$(dirname "$0")
# shellcheck source=scripts/common.sh
. "$here/common.sh"

planet=$(jq -r '.osmPlanet' "$plan/regions.json")
planet_bytes=$(jq -r '.osmPlanetBytes' "$plan/regions.json")
chunk_bytes=$((1024 * 1024 * 1024))
user_agent="openmaps-data (https://github.com/open-maps/openmaps-data)"

# Ways and relations Valhalla reads for cars, bikes and walking, plus the boundaries it takes country rules from.
# Nodes of kept ways come along with their tags, such as barriers and signals.
# shellcheck disable=SC2054
routing_filter=(
  w/highway
  w/route=ferry,shuttle_train
  w/railway=platform
  w/public_transport=platform
  w/man_made=pier
  r/type=restriction
  r/boundary=administrative
  r/route=bicycle,mtb,hiking,foot,ferry
)

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

fetch_chunk() {
  curl -4 -fsS --retry 10 --retry-all-errors -A "$user_agent" -r "$1-$(($1 + chunk_bytes - 1))" -o "$2" "$planet"
}

# S3 resets a connection that is left unread for a while, which a single stream suffers whenever osmium falls behind.
# The planet comes in chunks on disk instead, each retried on its own, with the next one loading while osmium reads.
planet_chunks() {
  local offset=0 next pid="" dir
  dir=$(mktemp -d -p "$work")
  fetch_chunk 0 "$dir/chunk" || return 1
  while ((offset < planet_bytes)); do
    next=$((offset + chunk_bytes))
    if ((next < planet_bytes)); then
      fetch_chunk "$next" "$dir/chunk.next" &
      pid=$!
    fi
    cat "$dir/chunk" || return 1
    if ((next < planet_bytes)); then
      wait "$pid" || return 1
      mv "$dir/chunk.next" "$dir/chunk"
    fi
    if ((next / chunk_bytes % 10 == 0)); then echo "$((next / chunk_bytes)) of $((planet_bytes / chunk_bytes)) GiB" >&2; fi
    offset=$next
  done
  rm -r "$dir"
}

# A runner has too little disk for the planet, so every pass reads it as a stream and a broken one starts over.
stream_planet() {
  local attempt
  for attempt in 1 2 3; do
    if planet_chunks | "$@"; then
      return 0
    fi
    echo "::warning::Pass over the planet failed, attempt $attempt"
  done
  return 1
}

opl() {
  osmium cat -f opl,add_metadata=false "$@"
}

# The planet lists nodes, then ways, then relations, so each pass can only keep what an earlier one asked for.
# getid -H copies what it finds without failing on IDs missing from the planet, and works on any file.
stream_planet osmium tags-filter -R -F pbf - "${routing_filter[@]}" -o "$work/tagged.osm.pbf" --overwrite

opl -t relation "$work/tagged.osm.pbf" | sed -E 's/.* M//' | tr ',' '\n' | sed -n '/^w/s/@.*//p' >"$work/members.txt"
stream_planet osmium getid -H -F pbf - -i "$work/members.txt" -o "$work/members.osm.pbf" --overwrite
rm "$work/members.txt"

# Every kept way and relation with the nodes they reference, as billions of lines too large to keep on disk.
# OPL tags never contain spaces, and the T field goes first so its commas do not split IDs.
ids() {
  opl "$work/tagged.osm.pbf" "$work/members.osm.pbf" | sed -E 's/ T[^ ]*//; s/ [NM]/,/' | tr ',' '\n' | sed 's/@.*//'
}
# The upload sits inside the retried pass, so a broken stream uploads every part again instead of appending to them.
complete() {
  osmium getid -H -F pbf - -i <(ids) -f pbf -o - | upload_parts "$staging" world.routing.osm.pbf
}
stream_planet complete
