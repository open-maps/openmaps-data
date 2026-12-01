"""Writes index.json, publishes this week's releases and deletes the ones nothing points to any more."""

import argparse
import json
import os
import socket
import subprocess
import tempfile
import urllib.request
from pathlib import Path

INDEX = "index.json"


# GitHub's runners have no IPv6 route, and urllib does not fall back to IPv4 by itself.
_getaddrinfo = socket.getaddrinfo
socket.getaddrinfo = lambda host, port, family=0, *args, **kwargs: _getaddrinfo(
    host, port, socket.AF_INET, *args, **kwargs
)


def gh(*args):
    return subprocess.run(["gh", *args], check=True, text=True, capture_output=True).stdout


def download_url(tag, name):
    return f"https://github.com/{os.environ['GITHUB_REPOSITORY']}/releases/download/{tag}/{name}"


def tag_of(url):
    return url.split("/")[-2]


def add_urls(tag, file):
    """Points the file, or each of its parts when it was too large for one release file, at the release."""
    for part in file.get("parts", []):
        part["url"] = download_url(tag, part["name"])
    if "parts" not in file:
        file["url"] = download_url(tag, file["name"])


def urls(file):
    return [part["url"] for part in file["parts"]] if "parts" in file else [file["url"]]


def fetch_json(url):
    with urllib.request.urlopen(url, timeout=60) as response:
        return json.load(response)


def previous_week():
    """Last week's regions by id, empty before the first run."""
    try:
        index = fetch_json(f"https://github.com/{os.environ['GITHUB_REPOSITORY']}/releases/latest/download/{INDEX}")
    except OSError:
        return {}
    return {region["id"]: region for region in index.get("regions", [])}


def fragments(tag, directory):
    """This week's per region descriptions uploaded by the build jobs."""
    subprocess.run(["gh", "release", "download", tag, "--pattern", "*.json", "--dir", str(directory)], check=False)
    found = {}
    for path in directory.glob("*.json"):
        region = json.loads(path.read_text())
        if "id" in region:
            found[region["id"]] = region
    return found


def upload(tag, name, content, *extra):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / name
        path.write_text(json.dumps(content))
        gh("release", "upload", tag, str(path), *map(str, extra), "--clobber")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("plan", type=Path)
    parser.add_argument("overview", type=Path)
    args = parser.parse_args()
    plan = json.loads((args.plan / "regions.json").read_text())
    date = plan["date"]
    # Regions no longer in the world, such as a country now split into its states, are dropped.
    regions = {region_id: region for region_id, region in previous_week().items() if region_id in plan["world"]}

    tags = sorted({f"{region['release']}-{date}" for region in plan["regions"]})
    built = {}
    for tag in tags:
        with tempfile.TemporaryDirectory() as directory:
            built[tag] = fragments(tag, Path(directory))
    for planned in plan["regions"]:
        tag = f"{planned['release']}-{date}"
        region = built[tag].get(planned["id"])
        if region is not None:
            for kind in ("map", "routing"):
                add_urls(tag, region[kind])
            regions[planned["id"]] = region
        elif planned["id"] in regions:
            print(f"::warning::{planned['id']} failed, keeping its build from {regions[planned['id']]['osmDate']}")
        else:
            print(f"::warning::{planned['id']} failed and has no earlier build")
    for tag in tags:
        gh("release", "edit", tag, "--draft=false", "--latest=false")

    world_tag = f"world-{date}"
    world = json.loads((args.overview / "world.json").read_text())
    world["map"]["url"] = download_url(world_tag, world["map"]["name"])
    index = {
        "date": date,
        "mapVersion": plan["mapVersion"],
        "overview": world["map"],
        "regions": sorted(regions.values(), key=lambda region: region["id"]),
    }
    upload(world_tag, INDEX, index)
    gh("release", "edit", world_tag, "--draft=false", "--latest")

    referenced = {world_tag}
    for region in regions.values():
        referenced.update(tag_of(url) for kind in ("map", "routing") for url in urls(region[kind]))
    listed = json.loads(gh("release", "list", "--limit", "1000", "--json", "tagName,isDraft"))
    # open-road-incidents fetches the newest published graph, so it stays until a newer one is out.
    published_ori = sorted(r["tagName"] for r in listed if r["tagName"].startswith("ori-") and not r["isDraft"])
    referenced.update({f"ori-{date}", *published_ori[-1:]})
    for tag in (release["tagName"] for release in listed):
        if tag not in referenced:
            gh("release", "delete", tag, "--yes")
            # Drafts never got a tag, so a missing one is fine.
            subprocess.run(
                ["gh", "api", "-X", "DELETE", f"repos/{os.environ['GITHUB_REPOSITORY']}/git/refs/tags/{tag}"],
                check=False,
            )


if __name__ == "__main__":
    main()
