"""Verify one complete Index shard through anonymous Docker Hub reads."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
import time

from dockerhub import ROOT, RULE, identity, image, legacy_tag, locked, validate_policy
from dockerhub_api import Hub, tag_name
from dockerhub_inventory import inventory, render, repository
from dockerhub_registry import TransportError


class Mismatch(ValueError):
    """Only fixed diagnostics and validated Index tag names, never response text."""


def metadata(row, keys):
    if not all(isinstance(row.get(k), str) and row[k].strip() for k in keys):
        raise Mismatch("incomplete public metadata")
    return {k: row[k] for k in keys}


def fingerprint(key, row):
    if (row.get("name") != tag_name(key)
            or any(type(row.get(k)) is not int or row[k] <= 0 for k in ("id", "repository"))):
        raise Mismatch("invalid tag identity")
    times = metadata(row, ("last_updated", "tag_last_pushed", "tag_status"))
    return dict(identity(row), id=row["id"], repository=row["repository"], **times)


def verify(name, repo, tags, versions, latest, policy):
    if (not repo or repo.get("name") != name or repo.get("namespace") != "taffish"
            or repo.get("repository_type") != "image" or repo.get("status") != 1
            or repo.get("is_private") is not False):
        raise Mismatch("missing or unexpected repository")
    if not locked(repo):
        raise Mismatch("missing immutable rule")
    if latest not in versions:
        raise Mismatch("missing Index recommendation")
    expected = {key: image(row) for key, row in versions.items()}
    pin = policy["origins"].get(name)
    backup = legacy_tag(pin["pushed"]) if pin else None
    if pin:
        expected[backup] = {key: pin[key] for key in ("digest", "platforms")}
    if not all(re.fullmatch(RULE, key) for key in expected):
        raise Mismatch("unprotected fixed tag")
    held = policy["latest_hold"].get(name)
    expected["latest"] = expected[backup if held else latest]
    fingerprints = {key: fingerprint(key, row) for key, row in tags.items()}
    for key, target in expected.items():
        if key not in fingerprints:
            raise Mismatch(f"missing tag: {key}")
        if any(fingerprints[key][k] != v for k, v in target.items()):
            raise Mismatch(f"manifest or platforms mismatch: {key}")
    state = "aligned" if expected["latest"] == expected[latest] else "different"
    short, full = render(versions[latest], held, latest_state=state)
    if repo.get("description") != short:
        raise Mismatch("description mismatch")
    if repo.get("full_description") != full:
        raise Mismatch("Overview mismatch")
    return dict(versions=len(versions), recommendation=latest, latest="held" if held else "aligned",
                legacy=backup, extra=sorted(tags.keys() - expected.keys()), tags=fingerprints,
                description_sha256=sha256(short.encode()).hexdigest(),
                full_description_sha256=sha256(full.encode()).hexdigest(),
                immutable_tags_settings={k: repo["immutable_tags_settings"][k] for k in ("enabled", "rules")},
                **metadata(repo, ("date_registered", "last_updated", "last_modified")))


def observe(hub, name, versions, latest, policy):
    # Hub owns transport retries and stale count reconciliation. Allow two
    # extra observations for the public view to converge after publication.
    for delay in (0, 2, 4):
        if delay:
            time.sleep(delay)
        repo = hub.repo(name)
        tags = hub.tags(name) if repo else {}
        try:
            return verify(name, repo, tags, versions, latest, policy)
        except Mismatch as exc:
            failure = exc
    raise failure


def readback(index_bytes, policy_bytes, scope, hub):
    doc, policy = json.loads(index_bytes), json.loads(policy_bytes)
    validate_policy(policy)
    groups, invalid = inventory(doc)
    names = {repository(next(iter(rows.values()))): key for key, rows in groups.items()}
    selected = scope.split(",")
    commit = os.environ["INDEX_COMMIT"]
    if (invalid or not re.fullmatch("[0-9a-f]{40}", commit) or len(selected) != len(set(selected))
            or not set(selected) <= names.keys()):
        raise ValueError("invalid Index, commit or shard")
    records, errors = {}, {}
    for name in sorted(selected):
        key = names[name]
        latest = doc["packages"][key].get("latest")
        try:
            records[name] = observe(hub, name, groups[key], latest, policy)
        except Mismatch as exc:
            errors[name] = str(exc)
        except TransportError as exc:
            errors[name] = f"read failed: {exc.kind}"
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
            errors[name] = "invalid or unreadable public data"
    return dict(mode="readback", commit=commit, index_sha256=sha256(index_bytes).hexdigest(),
                policy_sha256=sha256(policy_bytes).hexdigest(), repositories=len(selected),
                images=sum(len(groups[names[n]]) for n in selected), records=records, errors=errors)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", required=True, help="comma-separated Docker Hub repository names")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    report = readback((ROOT / "index/index.json").read_bytes(), (ROOT / "dockerhub.json").read_bytes(),
                      args.scope, Hub())
    with args.report.open("x", encoding="utf-8") as out:
        json.dump(report, out, indent=2, sort_keys=True)
        out.write("\n")
    print(f"Public readback: {len(report['records'])} passed, {len(report['errors'])} failed")
    return int(bool(report["errors"]))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        sys.exit("Docker Hub readback: invalid snapshot, scope or report path")
