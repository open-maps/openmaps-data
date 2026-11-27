# shellcheck shell=bash
# Shared by the build scripts. Sourced, not run.

# GitHub refuses release files of 2 GiB or more.
part_size=1900M

# Streams stdin into release TAG as NAME.part000, NAME.part001 and so on, keeping at most one part on disk.
upload_parts() {
  local tag=$1 name=$2 dir
  dir=$(mktemp -d)
  # shellcheck disable=SC2016
  TAG=$tag split -b "$part_size" -d -a 3 \
    --filter='cat >"$FILE" && gh release upload "$TAG" "$FILE" --clobber >/dev/null && rm "$FILE"' \
    - "$dir/$name.part"
  rmdir "$dir"
}

# Joins the parts of NAME from release TAG into FILE, deleting each part once appended.
download_parts() {
  local tag=$1 name=$2 file=$3 dir part
  dir=$(mktemp -d)
  : >"$file"
  for part in $(gh release view "$tag" --json assets -q '.assets[].name' | grep -E "^${name//./\\.}\.part[0-9]+$" | sort); do
    gh release download "$tag" --pattern "$part" --dir "$dir"
    cat "$dir/$part" >>"$file"
    rm "$dir/$part"
  done
  rmdir "$dir"
  [ -s "$file" ]
}
