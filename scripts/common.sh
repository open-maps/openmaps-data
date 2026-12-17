# shellcheck shell=bash
# Shared by the build scripts. Sourced, not run.

# GitHub refuses release files of 2 GiB or more.
part_size=1900M

# Runs a command up to five times, as release downloads and uploads on GitHub fail now and then.
retry() {
  local attempt
  for attempt in 1 2 3 4 5; do
    "$@" && return 0
    if [ "$attempt" -lt 5 ]; then
      echo "::warning::Attempt $attempt of $1 $2 $3 failed, retrying" >&2
      sleep $((attempt * 30))
    fi
  done
  return 1
}
export -f retry

# Streams stdin into release TAG as NAME.part000, NAME.part001 and so on, keeping at most one part on disk.
upload_parts() {
  local tag=$1 name=$2 dir
  dir=$(mktemp -d)
  # split runs the filter in $SHELL, which needs to be bash for retry.
  # shellcheck disable=SC2016
  SHELL=$BASH TAG=$tag split -b "$part_size" -d -a 3 \
    --filter='cat >"$FILE" && retry gh release upload "$TAG" "$FILE" --clobber >/dev/null && rm "$FILE"' \
    - "$dir/$name.part"
  rmdir "$dir"
}

# Joins the parts of NAME from release TAG into FILE, deleting each part once appended.
download_parts() {
  local tag=$1 name=$2 file=$3 dir part
  dir=$(mktemp -d)
  : >"$file"
  for part in $(retry gh release view "$tag" --json assets -q '.assets[].name' | grep -E "^${name//./\\.}\.part[0-9]+$" | sort); do
    retry gh release download "$tag" --pattern "$part" --dir "$dir" --clobber
    cat "$dir/$part" >>"$file"
    rm "$dir/$part"
  done
  rmdir "$dir"
  [ -s "$file" ]
}
