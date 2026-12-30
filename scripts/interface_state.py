"""Bind verified artifacts to the accepted versions inside the writer's staging directory."""
from collections import Counter
import json
from pathlib import Path
import sys
import readme

from interfaces import (BUNDLE, MAX_FILE, UNKNOWN, Conflict, catalog_entries, catalog_source,
                        check_file, check_progress, decode, digest, fields, identity, key,
                        matches, positive, require, select)

STATE = "interface-state.json"
POLICY = "taffish.index/interface-v1"
CONFLICT = {"status": "conflict"}


def releases(index):
    for name, pkg in index["packages"].items():
        for version, row in pkg["versions"].items():
            require(row["name"] == name and row["version_id"] == version,
                    "interface release key mismatch")
            yield row


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def fingerprint(release):
    return digest(encode(release).encode())


def read_bytes(path):
    require(path.is_file() and not path.is_symlink(), f"missing or invalid file: {path}")
    return path.read_bytes()


def read(path):
    return decode(read_bytes(path))


def write(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")


def check_pin(source, text):
    raw = text.encode("utf-8")
    expected = catalog_source(source["ref"], source["commit"], raw, source["committed_at"])
    require(encode(source) == encode(expected), "invalid interface_source or catalog digest")
    return catalog_entries(raw)


def check_bundled(bundle):
    if bundle is None or bundle == UNKNOWN:
        return
    fields(bundle, "path bytes sha256 source revision")
    require(bundle["source"] == "bundled" and positive(bundle["revision"]), "invalid bundled revision")
    check_file({k: bundle[k] for k in ("path", "bytes", "sha256")}, BUNDLE, MAX_FILE)


def bind(index, entries, bundles, *, strict):
    """Only the final App set can become public, regardless of what the plan requested."""
    results = {}
    for row in releases(index):
        release = identity(row)
        name = key(release)
        item = bundles[name]
        fields(item, "id value")
        require(item["id"] == fingerprint(release), f"wrong bundled identity: {name}")
        check_bundled(item["value"])
        try:
            results[name] = select(release, item["value"], entries.get(name))
        except Conflict:
            if strict:
                raise
            results[name] = CONFLICT
    require(results.keys() == bundles.keys(), "orphaned bundled observations")
    return results


def metrics(items, entries):
    groups = Counter("missing" if v is None else v.get("source", v.get("status")) for v in items.values())
    return {k: groups[k] for k in ("bundled", "catalog", "missing", "unknown", "conflict")} | {
        "unindexed": len(entries.keys() - items.keys())}


def validate(root, index, report):
    if "interface_source" not in index:
        require(not (root / STATE).exists() and "interfaces" not in report
                and all("interface" not in row for row in releases(index)), "orphaned interface data")
        return {}, {}
    require("interface_catalog" not in index, "mixed catalog generations")
    state = read(root / STATE)
    fields(state, "policy generated_at manifest bundles")
    require(state["policy"] == POLICY and state["generated_at"] == index["generated_at"],
            "stale interface state")
    entries = check_pin(index["interface_source"], state["manifest"])
    expected = bind(index, entries, state["bundles"], strict=False)
    for row in releases(index):
        name = key(identity(row))
        require("interface" in row and encode(row["interface"]) == encode(expected[name]),
                f"incorrect interface binding: {name}")
    stats = report["interfaces"]
    fields(stats, "mode counts")
    require(stats["mode"] in ("verified", "retained", "unavailable")
            and encode(stats["counts"]) == encode(metrics(expected, entries)), "interface summary mismatch")
    require(stats["mode"] != "verified" or not stats["counts"]["conflict"],
            "conflicted catalog marked verified")
    return entries, state


def baseline(root):
    path = root / "index.json"
    if not path.exists():
        return None, {}, {}, {}
    raw = read_bytes(path)
    index = decode(raw)
    entries, state = validate(root, index, read(root / "reports/latest.json"))
    return digest(raw), index, entries, state


def compare(old_index, old_entries, old_state, index, entries, state):
    if not old_state:
        if not state:
            require(old_index.get("interface_catalog") == index.get("interface_catalog"),
                    "App aggregation changed the interface catalog pointer")
        return
    require(state, "lost interface source")
    check_progress(old_index["interface_source"], old_entries, index["interface_source"], entries)
    for name, before in old_state["bundles"].items():
        after = state["bundles"].get(name)
        if after and before["value"] != UNKNOWN:
            require(after == before, f"immutable bundled observation changed: {name}")


def receipt(path, expected, base, kind):
    raw = read_bytes(path)
    require(matches("[a-f0-9]{64}", expected) and digest(raw) == expected,
            f"{kind} artifact digest mismatch")
    doc = decode(raw)
    names = "source manifest" if kind == "catalog" else "plan_id bundles"
    if kind == "bundles" and isinstance(doc, dict) and "readmes" in doc:
        names += " readmes"
        require(isinstance(doc["readmes"], dict) and isinstance(doc.get("bundles"), dict)
                and doc["readmes"].keys() <= doc["bundles"].keys(), "orphaned README observation")
    fields(doc, "policy base " + names)
    require(doc["policy"] == POLICY and doc["base"] == base, f"{kind} artifact baseline mismatch")
    return doc


def project_readmes(index, old, changes, retry=()):
    """Only attach to an exact accepted identity, independently of the Catalog."""
    previous = {fingerprint(identity(row)): row.get("readme") for row in releases(old)} if old else {}
    pending = []
    for row in releases(index):
        release = identity(row)
        token = fingerprint(release)
        row.pop("readme", None)
        if row.get("kind") != "tool":
            continue
        data = changes.get(token) if changes else None
        if data is None:
            data = previous.get(token)
        if data is not None:
            row["readme"] = data
            readme.validate(row)
        elif (changes is None and (token not in previous or key(release) in retry)
              or changes is not None and token in changes):
            pending.append(key(release))
    return sorted(pending)


def write_packages(staging, index, report):
    write(staging / "index.json", index)
    for path in (staging / "packages").glob("*.json"):
        write(path, index["packages"][path.stem])
    dated = index["generated_at"].replace("-", "_").replace(":", "_") + ".json"
    write(staging / "reports/latest.json", report)
    write(staging / "reports" / dated, report)


def project(staging, previous, plan_id, observations=None, catalog=None, unavailable=False):
    """No network. Use the last verified Catalog as one unit on an advisory failure."""
    base, old, prior, state = baseline(previous)
    index = read(staging / "index.json")
    source, text, entries = old.get("interface_source"), state.get("manifest"), prior
    by_name, seen = {}, {}
    if observations:
        seen = receipt(*observations, base, "bundles")
        require(seen["plan_id"] == plan_id, "bundled observations for a different plan")
        by_name = seen["bundles"]
    report = read(staging / "reports/latest.json")
    retry = read(previous / "reports/latest.json").get("readme_retry", []) if old else []
    pending = project_readmes(index, old, seen.get("readmes"), retry)
    if pending:
        report["readme_retry"] = pending
    if not observations and not source:
        require(not catalog, "missing bundled observations")
        write_packages(staging, index, report)
        return
    bundles = {}
    for row in releases(index):
        release = identity(row)
        name = key(release)
        token = fingerprint(release)
        if observations:
            require(token in by_name, f"missing observation: {name}")
            bundles[name] = {"id": token, "value": by_name[token]}
        else:
            bundles[name] = state["bundles"].get(name, {"id": token, "value": UNKNOWN})
    mode = "unavailable" if unavailable else "retained"
    if catalog:
        candidate = receipt(*catalog, base, "catalog")
        offered = check_pin(candidate["source"], candidate["manifest"])
        check_progress(source, prior, candidate["source"], offered)
        try:
            bind(index, offered, bundles, strict=True)
        except Conflict as exc:
            mode = "unavailable"
            print(f"::warning::Catalog not advanced: {exc}", file=sys.stderr)
        else:
            source, text, entries = candidate["source"], candidate["manifest"], offered
            mode = "verified"
    if not source:
        # First observation not available yet: keep the historical shape and pointer.
        write_packages(staging, index, report)
        return

    result = bind(index, entries, bundles, strict=False)
    index.pop("interface_catalog", None)
    index["interface_source"] = source
    for row in releases(index):
        row["interface"] = result[key(identity(row))]
    stamp = index["generated_at"]
    next_state = dict(policy=POLICY, generated_at=stamp, manifest=text, bundles=bundles)
    compare(old, prior, state, index, entries, next_state)
    counts = metrics(result, entries)
    report["interfaces"] = {"mode": mode, "counts": counts}
    for name, item in result.items():
        if item in (UNKNOWN, CONFLICT):
            print(f"::warning::Interface {item['status']}: {name}", file=sys.stderr)
    write(staging / STATE, next_state)
    write_packages(staging, index, report)
    validate(staging, index, report)
    print(f"Interface: {mode} {source['commit']}, {counts}")


if __name__ == "__main__":
    import argparse
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("staging", type=Path)
    cli.add_argument("previous", type=Path)
    cli.add_argument("plan_id")
    cli.add_argument("--observations", nargs=2, metavar=("PATH", "SHA256"))
    group = cli.add_mutually_exclusive_group()
    group.add_argument("--catalog", nargs=2, metavar=("PATH", "SHA256"))
    group.add_argument("--unavailable", action="store_true")
    args = cli.parse_args()
    project(args.staging, args.previous, args.plan_id,
            (Path(args.observations[0]), args.observations[1]) if args.observations else None,
            (Path(args.catalog[0]), args.catalog[1]) if args.catalog else None, args.unavailable)
