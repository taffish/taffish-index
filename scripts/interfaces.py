"""Offline contract for the single help-v1 binding of an immutable App release."""
from datetime import datetime
from hashlib import sha256
from io import BytesIO
import json
import re
import zipfile
import zlib


REPO = "https://github.com/taffish/interface-catalog"
MAIN = "refs/heads/main"
SCHEMA = "schema/catalog-v2.schema.json"
SCHEMA_SHA = "4c38b366e2898da879b9c568cdbc93c5588651f96006b6cda9e2d64188bde3b0"
NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
VERSION = r"[A-Za-z0-9][A-Za-z0-9_.+-]*-r[1-9][0-9]*"
MAX_FILE = 32 * 1024**2
MAX_ZIP = 8 * 1024**2
MAX_CATALOG = 16 * 1024**2
FILES = {"interface": "interface.cwl", "review": "review.json", "archive": "interface.zip"}
BUNDLE = "docs/interface.cwl"
UNKNOWN = {"status": "unknown"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(data):
    return sha256(data).hexdigest()


def decode(raw):
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            require(key not in obj, "duplicate JSON key")
            obj[key] = value
        return obj
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                      parse_constant=lambda _: require(False, "non-standard JSON number"))


def fields(obj, names):
    require(isinstance(obj, dict) and obj.keys() == set(names.split()), f"expected fields: {names}")


def matches(pattern, value):
    return isinstance(value, str) and bool(re.fullmatch(pattern, value))


def positive(n):
    return type(n) is int and n > 0


def metadata(path, data):
    return dict(path=path, bytes=len(data), sha256=digest(data))


def check_file(info, path, maximum):
    fields(info, "path bytes sha256")
    require(info["path"] == path and positive(info["bytes"]) and info["bytes"] <= maximum
            and matches("[0-9a-f]{64}", info["sha256"]), f"invalid file metadata for {path}")


def identity(row):
    """The first four fields identify the CWL; the fifth pins the release, not the Catalog."""
    if "app" in row:
        repo, app, cmd = row["repository"], row["app"], row["command"]
    else:
        repo, app, cmd = row["repository_url"], row["name"], row["command"]["name"]
        require(repo == "https://github.com/" + row["source"]["repository"], "App repo mismatch")
    vid, commit = row["version_id"], row["source"]["commit"]
    require(matches(r"https://github\.com/taffish/" + NAME, repo) and matches(NAME, app)
            and matches(NAME, cmd) and matches(VERSION, vid) and matches("[a-f0-9]{40}", commit),
            "invalid release identity")
    return repo, app, vid, cmd, commit


def key(release):
    return f"{release[1]}@{release[2]}"


def tag_version(ref):
    if ref == MAIN:
        return None
    require(matches(r"refs/tags/[a-zA-Z0-9][a-zA-Z0-9._+/-]*", ref)
            and ".." not in ref and all(part and not part.startswith(".")
                                       and not part.endswith((".", ".lock")) for part in ref.split("/")),
            "expected main, refs/tags/<tag> or latest-release")
    return ref[len("refs/tags/"):]


def catalog_source(ref, commit, raw, committed_at):
    require(matches("[a-f0-9]{40}", commit), "invalid Catalog commit")
    stamp = datetime.strptime(committed_at, "%Y-%m-%dT%H:%M:%SZ")
    require(stamp.isoformat() + "Z" == committed_at, "invalid Catalog commit timestamp")
    require(0 < len(raw) <= MAX_CATALOG, "invalid catalog.json size")
    return dict(repository=REPO, schema_version=2, profile="help-v1", ref=ref, commit=commit,
                committed_at=committed_at, version=tag_version(ref), manifest=metadata("catalog.json", raw))


def catalog_entries(raw):
    doc = decode(raw)
    fields(doc, "schema_version profile entries")
    require(type(doc["schema_version"]) is int and doc["schema_version"] == 2
            and doc["profile"] == "help-v1" and isinstance(doc["entries"], list),
            "expected Catalog v2 / help-v1")
    rows = {}
    for row in doc["entries"]:
        fields(row, "repository app version_id command source description_revision interface review archive")
        fields(row["source"], "commit")
        release = identity(row)
        name, rev = key(release), row["description_revision"]
        require(positive(rev) and name not in rows, f"invalid revision or duplicate: {name}")
        folder = row["interface"]["path"].rpartition("/")[0]
        suffix = f"{release[1]}/{release[2]}/rev-{rev}"
        require(matches(f"entries/(?:{NAME}/){{2,}}{re.escape(suffix)}", folder),
                f"wrong catalog directory for {name}")
        for kind, filename in FILES.items():
            check_file(row[kind], folder + "/" + filename, MAX_ZIP if kind == "archive" else MAX_FILE)
        rows[name] = row
    return rows


def check_description(raw, release):
    require(0 < len(raw) <= MAX_FILE, "invalid CWL size")
    doc = decode(raw)
    require(isinstance(doc, dict) and doc.get("cwlVersion") == "v1.2"
            and doc.get("$namespaces", {}).get("taffish") == "https://taffish.com/ns/cwl#"
            and doc.get("taffish:profile") == "help-v1" and doc.get("taffish:status") == "ready"
            and doc.get("taffish:baseLanguage") == "en" and positive(doc.get("taffish:revision"))
            and isinstance(doc.get("$graph"), list) and doc["$graph"], "expected ready help-v1 CWL")
    app = doc["taffish:app"]
    require((app["repository"], app["appName"], app["version"], app["command"]) == release[:4],
            f"CWL identity mismatch: {key(release)}")
    return dict(source="bundled", revision=doc["taffish:revision"], **metadata(BUNDLE, raw))


def check_zip(raw, cwl, review):
    """Check both headers and bounded DEFLATE streams; never extract to disk."""
    require(0 < len(raw) <= MAX_ZIP and raw[-22:-18] == b"PK\x05\x06"
            and raw[-18:-10] == b"\0\0\0\0\2\0\2\0" and raw[-2:] == b"\0\0", "invalid ZIP envelope")
    try:
        with zipfile.ZipFile(BytesIO(raw)) as archive:
            require(archive.namelist() == ["interface.cwl", "review.json"], "unexpected ZIP members")
            end = 0
            for member, original in zip(archive.infolist(), (cwl, review)):
                require(member.orig_filename == member.filename and member.header_offset == end
                        and member.compress_type == zipfile.ZIP_DEFLATED and not member.flag_bits
                        and not member.extra and not member.comment and member.external_attr == 0o100644 << 16
                        and member.date_time == (1980, 1, 1, 0, 0, 0)
                        and 0 < member.file_size == len(original) <= MAX_FILE, "invalid ZIP member")
                header = member.FileHeader()
                require(raw.startswith(header, end), "inconsistent ZIP header")
                start = end + len(header)
                end = start + member.compress_size
                stream = zlib.decompressobj(-15)
                require(stream.decompress(raw[start:end], len(original) + 1) == original
                        and stream.eof and not stream.unused_data and zlib.crc32(original) == member.CRC,
                        f"ZIP contents differ: {member.filename}")
            require(end == archive.start_dir and end + sum(46 + len(n) for n in archive.namelist())
                    == len(raw) - 22, "unexpected bytes in ZIP")
    except (zipfile.BadZipFile, zlib.error, RuntimeError) as exc:
        raise ValueError("invalid interface.zip") from exc


def check_delivery(row, fetch):
    files = {}
    for kind in FILES:
        info = row[kind]
        raw = fetch(info["path"], info["bytes"])
        require(metadata(info["path"], raw) == info, f"digest or size mismatch: {info['path']}")
        files[kind] = raw
    check_zip(files["archive"], files["interface"], files["review"])
    release, rev = identity(row), row["description_revision"]
    require(check_description(files["interface"], release)["revision"] == rev,
            f"CWL revision mismatch: {key(release)}")
    review = decode(files["review"])
    require(identity(review) == release and positive(review["description_revision"])
            and review["description_revision"] == rev
            and review["interface"]["sha256"] == row["interface"]["sha256"],
            f"review mismatch: {key(release)}")


class Conflict(ValueError):
    """A verified source disagrees with another observation of the same release."""


def check_progress(old_source, old_entries, source, rows):
    if old_source and old_source["ref"] == source["ref"] and source["version"] is not None:
        require(old_source["commit"] == source["commit"], "previously pinned tag moved")
    if old_source and old_source["commit"] == source["commit"]:
        require(old_source["manifest"] == source["manifest"]
                and old_source["committed_at"] == source["committed_at"], "immutable catalog commit changed")
    for name, prior in old_entries.items():
        require(name in rows and identity(prior) == identity(rows[name]), f"lost catalog identity: {name}")
        current = rows[name]
        require(prior == current or prior["description_revision"] < current["description_revision"],
                f"catalog revision rollback or rewrite: {name}")


def select(release, bundled, entry):
    if entry is None:
        return bundled
    if identity(entry) != release:
        raise Conflict(f"catalog disagrees with App identity: {key(release)}")
    if bundled == UNKNOWN:
        return UNKNOWN  # an unreadable file is not a confirmed absence
    rev = entry["description_revision"]
    if bundled and bundled["revision"] >= rev:
        if bundled["revision"] == rev and bundled["sha256"] != entry["interface"]["sha256"]:
            raise Conflict(f"same revision has different CWL: {key(release)}")
        return bundled
    members = {FILES[k]: {f: entry[k][f] for f in ("bytes", "sha256")} for k in ("interface", "review")}
    return dict(source="catalog", revision=rev, **entry["archive"], members=members)
