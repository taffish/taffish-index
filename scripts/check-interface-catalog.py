"""Observe a GitHub interface-catalog release. This does not change the App Index."""
import argparse
from datetime import date
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import struct
import sys
import tempfile
import urllib.request
import zipfile
import zlib


BASE = "https://raw.githubusercontent.com/taffish/interface-catalog/"
LATEST = BASE + "main/latest.json"
GENERATION = r"([0-9]{4}-[0-9]{2}-[0-9]{2}\.[1-9][0-9]*)"
PINNED = re.compile(re.escape(BASE) + r"[0-9a-f]{40}/releases/" + GENERATION + r"/snapshot\.json")
NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
VERSION = r"[A-Za-z0-9][A-Za-z0-9_.+-]*-r[1-9][0-9]*"
MIB = 1024 * 1024
MAX_METADATA = 64 * 1024
MAX_CATALOG = 16 * MIB
MAX_ZIP = 128 * MIB
MAX_MEMBER = 128 * MIB
MAX_EXPANDED = 2048 * MIB
MAX_ENTRIES = 10000


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def sha(value):
    require(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value), "invalid SHA-256")
    return value


def integer(value, maximum):
    require(type(value) is int and 1 <= value <= maximum, "invalid or oversized count")
    return value


def decode(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "duplicate JSON key")
            result[key] = value
        return result
    return json.loads(data.decode("utf-8"), object_pairs_hook=unique,
                      parse_constant=lambda _: require(False, "non-standard JSON number"))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("catalog download unexpectedly redirected")


def download(url, limit):
    req = urllib.request.Request(url, headers={"Accept-Encoding": "identity",
                                               "User-Agent": "TAFFISH-Index/catalog-observer"})
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=30) as response:
        require(response.status == 200 and response.geturl() == url, "unexpected download response")
        size = response.headers.get("Content-Length")
        if size is not None:
            require(size.isascii() and size.isdecimal() and int(size) <= limit, "oversized response")
        data = response.read(limit + 1)
        require(len(data) <= limit and (size is None or len(data) == int(size)), "download size mismatch")
        return data


def canonical_assets(snapshot, manifest_url):
    fields = {"generation", "apps", "app_versions", "catalog_sha256", "archive", "app_source_anchors"}
    archive, anchors = snapshot["archive"], snapshot["app_source_anchors"]
    if "locations_version" not in snapshot:
        require(set(snapshot) == fields and set(archive) == {"filename", "bytes", "sha256", "members"} and
                set(anchors) == {"filename", "sha256"}, "undeclared snapshot format")
        directory = manifest_url.rsplit("/", 1)[0] + "/"
        return directory + archive["filename"], directory + anchors["filename"]

    require(type(snapshot["locations_version"]) is int and snapshot["locations_version"] == 1 and
            set(snapshot) == fields | {"locations_version"}, "unsupported snapshot format")

    def asset_url(asset):
        source = asset.get("source")
        require(isinstance(source, dict) and set(source) == {"commit", "path"}, "invalid asset source")
        commit, path = source["commit"], source["path"]
        require(isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit), "invalid asset commit")
        match = (re.fullmatch("releases/" + GENERATION + "/" + re.escape(asset["filename"]), path)
                 if isinstance(path, str) else None)
        require(match, "invalid release asset path")
        date.fromisoformat(match[1].split(".")[0])
        return BASE + commit + "/" + path

    archive_url, anchors_url = asset_url(archive), asset_url(anchors)
    require(archive_url.rsplit("/", 1)[0] == anchors_url.rsplit("/", 1)[0],
            "ZIP and anchors must share a pinned release directory")
    return archive_url, anchors_url


def observe(fetch=download):
    """fetch(url, byte_limit) returns bytes. Injectable only in-process for offline tests."""
    def get(url, limit):
        data = fetch(url, limit)
        require(isinstance(data, bytes) and 0 < len(data) <= limit, "invalid response size")
        return data

    pointer = decode(get(LATEST, MAX_METADATA))
    require(isinstance(pointer, dict) and set(pointer) == {"schema_version", "manifest_url", "manifest_sha256"}
            and type(pointer["schema_version"]) is int and pointer["schema_version"] == 1,
            "unsupported discovery document")
    url = pointer["manifest_url"]
    match = PINNED.fullmatch(url) if isinstance(url, str) else None
    require(match, "expected an immutable interface-catalog snapshot URL")
    generation = match.group(1)
    date.fromisoformat(generation.split(".")[0])
    snapshot_bytes = get(url, MAX_METADATA)
    require(digest(snapshot_bytes) == sha(pointer["manifest_sha256"]), "snapshot digest mismatch")
    snapshot = decode(snapshot_bytes)
    require(snapshot["generation"] == generation, "snapshot generation mismatch")
    entries = integer(snapshot["app_versions"], MAX_ENTRIES)
    integer(snapshot["apps"], entries)
    info = snapshot["archive"]
    require(info["filename"] == "interface-catalog.zip" and
            integer(info["members"], 2 * MAX_ENTRIES + 1) == 2 * entries + 1,
            "invalid archive name or count")
    size = integer(info["bytes"], MAX_ZIP)
    zip_sha = sha(info["sha256"])
    catalog_sha = sha(snapshot["catalog_sha256"])
    anchors = snapshot["app_source_anchors"]
    require(anchors["filename"] == "app-source-anchors.json", "invalid anchor filename")
    archive_url, anchors_url = canonical_assets(snapshot, url)
    anchor_bytes = get(anchors_url, MAX_CATALOG)
    require(digest(anchor_bytes) == sha(anchors["sha256"]), "source anchor digest mismatch")
    anchor_rows = decode(anchor_bytes)
    require(isinstance(anchor_rows, list) and len(anchor_rows) == entries, "source anchor count mismatch")
    archive = get(archive_url, size)
    require(len(archive) == size and digest(archive) == zip_sha, "ZIP length or digest mismatch")
    check_members(archive, info["members"], snapshot["apps"], catalog_sha, anchor_rows)
    return {"manifest_url": url}


def identity(row):
    app, version, repository, command, commit = (row["app"], row["version_id"], row["repository"],
                                                  row["command"], row["source"]["commit"])
    require(re.fullmatch(NAME, app) and re.fullmatch(VERSION, version) and
            re.fullmatch(r"https://github\.com/[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repository) and
            re.fullmatch(NAME, command) and re.fullmatch("[a-f0-9]{40}", commit), "invalid entry identity")
    return repository, app, version, command, commit


def check_members(raw, count, apps, catalog_sha, anchors):
    # The released deterministic ZIP format has one disk and no footer comment.
    require(len(raw) >= 22 and raw[-22:-18] == b"PK\x05\x06", "invalid ZIP footer")
    disks, central_disk, n, total, length, offset, comment = struct.unpack("<4H2LH", raw[-18:])
    require(disks == central_disk == comment == 0 and n == total == count and
            offset + length == len(raw) - 22, "ZIP central directory mismatch")
    with zipfile.ZipFile(io.BytesIO(raw)) as package:
        items = package.infolist()
        names = {i.filename for i in items}
        require(len(items) == len(names) == count and "catalog.json" in names, "ZIP member count or name collision")
        expanded = 0
        for item in items:
            require(item.orig_filename == item.filename and not item.is_dir() and
                    stat.S_ISREG(item.external_attr >> 16) and item.compress_type == zipfile.ZIP_DEFLATED and
                    not (item.flag_bits & 1), "unsupported ZIP member")
            expanded += integer(item.file_size, MAX_MEMBER)
        require(expanded <= MAX_EXPANDED and package.getinfo("catalog.json").file_size <= MAX_CATALOG,
                "ZIP uncompressed-size limit exceeded")
        catalog = package.read("catalog.json")
        require(digest(catalog) == catalog_sha, "catalog digest mismatch")
        obj = decode(catalog)
        require(type(obj["schema_version"]) is int and obj["schema_version"] == 1 and
                isinstance(obj["entries"], list) and len(obj["entries"]) == len(anchors), "invalid catalog header")
        locations = {identity(a): a["hub_path"] for a in anchors}
        require(len(locations) == len(anchors), "duplicate source anchor")
        seen = {"catalog.json"}
        versions = set()
        for entry in obj["entries"]:
            key = identity(entry)
            app, version = key[1:3]
            require(key in locations and (app, version) not in versions, "unanchored or duplicate entry")
            versions.add((app, version))
            hub_path = locations[key]
            require(re.fullmatch("(?:" + NAME + "/){2,}" + re.escape(app), hub_path), "invalid source placement")
            rev = entry["description_revision"]
            require(type(rev) is int and rev > 0, "invalid description revision")
            prefix = f"entries/{hub_path}/{version}/rev-{rev}/"
            for field, filename in (("interface", "interface.cwl"), ("review", "review.json")):
                ref = entry[field]
                name = ref["path"]
                require(name == prefix + filename and name in names and name not in seen, "invalid ZIP member path")
                seen.add(name)
                if field == "interface":
                    require(integer(ref["bytes"], MAX_MEMBER) == package.getinfo(name).file_size,
                            "interface size mismatch")
                with package.open(name) as source:
                    h = hashlib.sha256()
                    for block in iter(lambda: source.read(MIB), b""):
                        h.update(block)
                require(h.hexdigest() == sha(ref["sha256"]), "ZIP member digest mismatch")
        require(seen == names and len({a for a, _ in versions}) == apps, "catalog membership mismatch")


def run(output, fetch=download):
    """Write a disposable run-scoped observation, never a production pointer."""
    try:
        existing = output.lstat()
    except FileNotFoundError:
        pass
    else:
        # Only retire the exact artifact format written by this command. Do not
        # delete or overwrite unrelated files, links or directories on error.
        require(stat.S_ISREG(existing.st_mode) and existing.st_size <= MAX_METADATA, "unrelated output exists")
        previous = output.read_bytes()
        obj = decode(previous)
        require(isinstance(obj, dict) and set(obj) == {"manifest_url"} and
                isinstance(obj["manifest_url"], str) and PINNED.fullmatch(obj["manifest_url"]) and
                previous == (json.dumps(obj) + "\n").encode(), "existing file is not an observation")
        require(os.path.samestat(existing, output.lstat()), "output changed during check")
        output.unlink()  # A failed repeat must not leave a stale success artifact.
    result = observe(fetch)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, mode="w", encoding="utf-8", delete=False) as dst:
            temp = Path(dst.name)
            dst.write(json.dumps(result) + "\n")
        os.link(temp, output)  # Atomic creation; never overwrite a racing writer.
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="disposable observation artifact path")
    args = parser.parse_args()
    try:
        run(args.output)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, EOFError, zlib.error,
            zipfile.BadZipFile) as e:
        sys.exit(f"GitHub catalog observation failed: {e}")
    print("Verified GitHub snapshot. No production pointer was advanced.")
