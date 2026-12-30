"""Read-only, offline cross-check of the generated Index before publication."""
import argparse
from collections import Counter, defaultdict
from datetime import date, datetime
from graphlib import TopologicalSorter
import hashlib
import json
from pathlib import Path
import re
import sys

import interface_state
import readme


C0_ESCAPES = {json.dumps(chr(i))[1:-1]: f"\\u{i:04X}" for i in range(32) if i not in (9, 10, 13)}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def canonical(value):
    # Object order and indentation may differ, but true is not the number 1.
    return json.dumps(value, sort_keys=True, allow_nan=False, ensure_ascii=False).encode()


def dated(stamp):
    parsed = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
    require(parsed.isoformat() + "Z" == stamp, "invalid generated_at")
    return stamp.replace("-", "_").replace(":", "_") + ".json"


def read(path, schema=None, stamp=None):
    try:
        require(path.is_file() and not path.is_symlink(), "missing or invalid file")
        obj = json.loads(path.read_bytes().decode("utf-8"), object_pairs_hook=unique,
                         parse_constant=lambda n: require(False, f"invalid JSON number {n}"))
        require(isinstance(obj, dict), "expected a JSON object")
        if schema:
            require(obj["schema_version"] == schema, "wrong schema")
        if stamp:
            require(obj["generated_at"] == stamp, "generation timestamp mismatch")
        return obj
    except (KeyError, ValueError) as error:
        raise ValueError(f"{path}: {error}") from error


def count(doc, name, actual):
    value = doc["counts"][name]
    require(type(value) is int and value == actual, f"counts.{name} should be {actual}")


def check_shards(root, name, index):
    entries = index[name]
    require(isinstance(entries, dict), f"invalid {name} map")
    count(index, name, len(entries))
    paths = {p.stem: p for p in (root / name).glob("*.json")}
    require(paths.keys() == entries.keys(), f"{name} missing or extra shards: "
            f"{sorted(paths.keys() ^ entries.keys())[:4]}")
    for key, path in paths.items():
        require(canonical(read(path)) == canonical(entries[key]), f"mismatched shard {path}")


def check_reports(root, index, stamp):
    report = read(root / "reports/latest.json", "taffish.index.report/v1", stamp)
    require(report["organization"] == index["organization"], "report organization mismatch")
    require(report["warnings"] == index["warnings"], "report warnings mismatch")
    keys = {"failed", "warnings", "rejected"}
    split = {"latest_advisory_failed", "historical_advisory_failed"}
    fields = report.keys() | report["counts"].keys() | index["counts"].keys()
    if "advisory_failed" in fields or "policy" in report:
        keys.add("advisory_failed")
    if split & fields:
        keys.update(split)
        require(Counter(map(canonical, report["advisory_failed"])) ==
                Counter(canonical(row) for k in split for row in report[k]),
                "advisory partition does not match total")
    for key in keys:
        rows = report[key]
        require(isinstance(rows, list) and all(isinstance(row, dict) for row in rows),
                f"invalid report {key}")
        count(index, key, len(rows))
        count(report, key, len(rows))

    history = {}
    current = dated(stamp)
    for path in (root / "reports").glob("*.json"):
        if path.name == "latest.json":
            continue
        # Earlier reports lack policy and/or the advisory split. Keep their
        # original bytes and verify the date without reinterpreting the policy.
        item = read(path, "taffish.index.report/v1")
        require(path.name == dated(item["generated_at"]) and item["generated_at"] <= stamp,
                f"wrong timestamp in {path}")
        if path.name == current:
            require(canonical(item) == canonical(report), f"latest report differs from {path}")
        history[path.name] = hashlib.sha256(path.read_bytes()).digest()
    require(current in history, f"missing dated report {current}")
    return report, history


def check_state(root, stamp, report, require_staged, *, baseline):
    # Before the staged workflow the report carried no policy. Some staged
    # snapshots also predate the separate channel cache.
    gate = {}
    if require_staged or "policy" in report or (root / "gate-state.json").exists():
        gate = read(root / "gate-state.json", "taffish.index.gate-state/v1", stamp)
        require(gate["policy_generation"] == report["policy"]["generation"]
                and gate["policy_generation"], "policy generation mismatch")
        # read-prior-gate-results may discard damaged caches, but only a
        # separate identity ledger can survive loss of the original results.
        # Never repair files here or grant the same exception to new output.
        if baseline and isinstance(gate.get("observations"), list):
            for field in ("results", "retry_tasks"):
                if not isinstance(gate.get(field), list):
                    print(f"Warning: ignoring invalid input cache {root}/gate-state.json ({field})", file=sys.stderr)
                    gate[field] = []
            retry = gate["retry_tasks"]
            if any(not isinstance(item, str) for item in retry):
                print(f"Warning: ignoring non-string input retry_tasks in {root}", file=sys.stderr)
                gate["retry_tasks"] = [item for item in retry if isinstance(item, str)]
        # retry_tasks and observations were added after the result cache.
        for field in ("observations", "results", "retry_tasks"):
            value = gate[field] if require_staged or field == "results" else gate.get(field, [])
            require(isinstance(value, list), f"invalid gate-state {field}")
        require(all(isinstance(item, str) and item.strip() for item in gate.get("retry_tasks", [])),
                "invalid gate-state retry_tasks")
        for field, keys in (("observations", ("task_id",)), ("results", ("task_id", "backend"))):
            identities = [tuple(row[k] for k in keys) for row in gate.get(field, [])]
            require(all(isinstance(item, str) and item.strip() for identity in identities for item in identity),
                    f"invalid gate-state {field} identity")
            require(len(identities) == len(set(identities)), f"duplicate gate-state {field}")
        for row in gate.get("observations", []):
            require(row["source_commit"].strip(), "empty observation identity")
            for field in ("source_ref", "image"):
                require(row.get(field) is None or isinstance(row[field], str),
                        f"invalid observation {field}: {row['task_id']}")
            if row.get("image_digest") is not None:
                require(re.fullmatch("sha256:[0-9a-fA-F]{64}", row["image_digest"]),
                        f"invalid observation digest: {row['task_id']}")
    channels = None
    if require_staged or (root / "default-selection.json").exists():
        selection = read(root / "default-selection.json", "taffish.index/default-selection-v1", stamp)
        channels = selection["repositories"]
        allowed = {"stable", "tag-only", "prerelease", "draft", "unknown"}
        require(isinstance(channels, dict) and
                all(isinstance(tags, dict) and all(value in allowed for value in tags.values())
                    for tags in channels.values()), "invalid release channel map")
    return channels, gate


def check_observations(records, gate):
    # Observations lock identity even after an unsuccessful retry. A legacy
    # accepted record may have none, and a failed new task may have no record.
    by_id = {item["task_id"]: item for item in gate.get("observations", [])}
    for key, record in records.items():
        source, container = record["source"], record.get("container") or {}
        observed = by_id.get(source["repository"].lower() + "|" + key[1])
        if observed:
            require(observed["source_commit"] == source["commit"], f"observation commit mismatch: {key}")
            for field, value in (("source_ref", source["ref"]), ("image", container.get("image")),
                                 ("image_digest", container.get("digest"))):
                if observed.get(field) and value:
                    require(observed[field] == value, f"observation {field} mismatch: {key}")


def check_dependencies(records, commands):
    # Follow all pinned versions in an array, including historical releases.
    # Dynamic aliases are resolved by the client and can lack a default.
    graph = TopologicalSorter()
    pins = 0
    for key, record in records.items():
        for command, values in record.get("dependencies", {}).items():
            versions = values if isinstance(values, list) else [values]
            require(versions and command in commands, f"{key}: unknown/empty dependency {command}")
            for version in versions:
                if version in (None, "*", "latest"):
                    continue
                package = commands[command]["package"]
                target = (package, version)
                if target not in records and version.startswith("v"):
                    target = (package, version[1:])
                require(target in records and records[target]["command"]["name"] == command,
                        f"{key}: missing dependency {command} {version}")
                graph.add(key, target)
                pins += 1
    graph.prepare()  # raises CycleError for a cycle of exact pins
    return pins


def check_public_evidence(record, key):
    # Validate the last accepted snapshot against itself. The internal cache
    # can contain a newer failed retry or results from a different policy.
    container, smoke = record.get("container"), record.get("smoke") or {}
    trust = record.get("trust") or {}
    staged = {"policy_generation", "backend_results", "required_backends", "advisory_backends"}
    if trust.get("policy") != "taffish.index/trust-v2":
        require(not staged.intersection(smoke), f"{key}: missing v2 trust for public results")
        return  # Legacy evidence predates per-backend identity.
    expected = "not_applicable" if container is None else "passed"
    require(trust.get("status") == expected and trust.get("source") == "taffish-index"
            and trust.get("checked_at", "").strip(),
            f"{key}: invalid public trust")
    if container is None:
        require(not staged.intersection(smoke), f"{key}: backend evidence without a container")
        return

    digest = re.compile(r"sha256:[0-9a-fA-F]{64}")
    require(container.get("image", "").strip() and digest.fullmatch(container.get("digest", "")),
            f"{key}: invalid public image or digest")
    platforms, digests = container.get("platforms"), container.get("platform_digests", {})
    require(isinstance(platforms, list) and smoke.get("platform") in platforms
            and all(isinstance(p, str) and p.strip() for p in platforms)
            and isinstance(digests, dict)
            and all(p in platforms and digest.fullmatch(d) for p, d in digests.items()),
            f"{key}: inconsistent public platforms or platform digests")
    declared = smoke.get("backend")
    required, advisory = smoke.get("required_backends"), smoke.get("advisory_backends")
    results = smoke.get("backend_results")
    require(isinstance(required, list) and isinstance(advisory, list)
            and declared in required and isinstance(results, dict)
            and all(backend.strip() for backend in results)
            and len(results) == len(required) + len(advisory)
            and set(required + advisory) == results.keys(), f"{key}: invalid backend coverage")
    require(smoke.get("status") == "passed" and smoke.get("backend_used") == declared
            and smoke.get("policy_generation", "").strip() and smoke.get("checked_at")
            and smoke["checked_at"] == results[declared].get("checked_at"),
            f"{key}: invalid public smoke status or declared backend")

    # Match smoke-signature-json and %write-json-string, including the field
    # order and uppercase C0 escapes. Leave escaped literal backslashes intact.
    inputs = {k: smoke[k] for k in ("timeout", "exist", "test")}
    require(type(inputs["timeout"]) is int and inputs["timeout"] > 0
            and all(isinstance(inputs[k], list) for k in ("exist", "test"))
            and (inputs["exist"] or inputs["test"])
            and all(isinstance(s, str) and s.strip() for s in inputs["exist"] + inputs["test"]),
            f"{key}: invalid smoke inputs")
    payload = json.dumps(inputs, ensure_ascii=False, separators=(",", ":"))
    if "\\" in payload:
        payload = re.sub(r"\\\\|\\[bf]|\\u00[01][a-f]", lambda m: C0_ESCAPES.get(m[0], m[0]), payload)
    signature = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    for backend, row in results.items():
        require(row.get("status") in ("passed", "failed", "not_checked")
                and (backend not in required or row["status"] == "passed"),
                f"{key}: invalid public backend status for {backend}")
        require(row.get("checked_at", "").strip()
                and row.get("source_commit") == record["source"]["commit"]
                and row.get("image_digest") == container["digest"]
                and row.get("platform") == smoke["platform"]
                and row.get("policy_generation") == smoke["policy_generation"]
                and row.get("smoke_sha256") == signature,
                f"{key}: public evidence identity mismatch for {backend}")


def check_packages(index, report, channels):
    packages, commands = index["packages"], index["commands"]
    owners, records, defaults = {}, {}, set()
    repos = defaultdict(set)
    tasks = set()
    for name, package in packages.items():
        versions = package["versions"]
        require(name == package["name"] and versions, f"invalid package {name}")
        repository = None
        for version, record in versions.items():
            key = (name, version)
            source, command = record["source"], record["command"]["name"]
            repo = source["repository"]
            if repository is None:
                repository = repo.lower()
            require(repo.lower() == repository, f"multiple repositories for package {name}")
            require(record["name"] == name and record["version_id"] == version
                    and type(record["release"]) is int and record["release"] > 0
                    and version == f"{record['version']}-r{record['release']}"
                    and source["ref"] == record["tag"] == "v" + version
                    and re.fullmatch("[a-fA-F0-9]{40}", source["commit"]), f"bad identity {key}")
            require(owners.setdefault(command, name) == name
                    and (command not in packages or command == name),
                    f"ambiguous command {command}")
            task = (repo.lower(), version)
            require(task not in tasks, f"duplicate release {task}")
            tasks.add(task)
            check_public_evidence(record, key)
            readme.validate(record)
            records[key] = record
            repos[repo].add(name)
        latest = package["latest"]
        primary = package["command"]["name"]
        require(owners.get(primary) == name, f"unknown package command for {name}")
        if latest is not None:
            require(latest in versions, f"dangling latest for {name}")
            command = versions[latest]["command"]["name"]
            require(primary == command, f"wrong package command for {name}")
            require(commands[command]["version"] == latest, f"inconsistent default for {name}")
            defaults.add((name, latest))
        if package.get("recent_version") is not None:
            require(package["recent_version"] in versions, f"dangling recent version for {name}")
    count(index, "versions", len(records))
    count(index, "repositories", len(repos))
    require(index["repositories"] == {r: {"repository": r, "packages": sorted(names)}
                                       for r, names in repos.items()}, "repository map mismatch")
    require(commands.keys() == owners.keys(), "command map mismatch")
    for command, entry in commands.items():
        key = (entry["package"], entry["version"])
        require(owners[command] == key[0], f"wrong package for {command}")
        if key[1] is not None:
            require(key in records and records[key]["command"]["name"] == command,
                    f"wrong version for {command}")
            defaults.add(key)
    # Source failures can identify a release by ref alone. Backend failures
    # may use only the task id. Both exclude it from recommendation.
    for key in defaults:
        record = records[key]
        repo = record["source"]["repository"].lower()
        if channels is not None:
            failed = any(row.get("task_id") == repo + "|" + key[1]
                         or ((row.get("repository") or "").lower() == repo
                             and (row.get("ref") == record["tag"] or row.get("version_id") == key[1]))
                         for row in report["failed"])
            require(channels[repo][record["tag"]] in ("stable", "tag-only")
                    and not failed, f"ineligible default {key}")
    rejected = set()
    for row in report["rejected"]:
        task = (row["repository"].lower(), row["version_id"])
        require(task not in tasks and row["reason"].strip(), f"invalid rejection {task}")
        rejected.add((*task, row["ref"]))
    return records, rejected, check_dependencies(records, commands)


def check_bundle(root, require_staged=False, *, baseline=False):
    # Core 0.13 limits both download and local reads (+catalog-index-limit+).
    require((root / "index.json").stat().st_size <= 128 * 1024 ** 2, "Index exceeds 128 MiB")
    index = read(root / "index.json", "taffish.index/v1")
    stamp = index["generated_at"]
    if "interface_catalog" in index:
        pointer = index["interface_catalog"]
        match = re.fullmatch(r"https://raw\.githubusercontent\.com/taffish/interface-catalog/"
                             r"[a-f0-9]{40}/releases/(\d{4}-\d{2}-\d{2})\.[1-9][0-9]*/snapshot\.json",
                             pointer["manifest_url"])
        require(set(pointer) == {"manifest_url"} and match, "invalid catalog pointer")
        date.fromisoformat(match[1])
    for folder in ("packages", "commands"):
        check_shards(root, folder, index)
    report, history = check_reports(root, index, stamp)
    channels, gate = check_state(root, stamp, report, require_staged, baseline=baseline)
    records, rejected, pins = check_packages(index, report, channels)
    pending = report.get("readme_retry", [])
    eligible = {f"{app}@{version}" for (app, version), row in records.items()
                if row.get("kind") == "tool" and "readme" not in row}
    require(isinstance(pending, list) and all(isinstance(k, str) and k in eligible for k in pending)
            and pending == sorted(set(pending)), "invalid pending Tool READMEs")
    check_observations(records, gate)
    if require_staged and not baseline:
        retired = {repo + "|" + version for repo, version, _ in rejected}
        for field in ("observations", "results", "retry_tasks"):
            for row in gate[field]:
                task = row if field == "retry_tasks" else row["task_id"]
                require(task not in retired, f"rejected task remains in {field}: {task}")
    entries, state = interface_state.validate(root, index, report)
    return index, history, records, rejected, pins, gate, entries, state, report.get("interfaces")


def compare(previous, current):
    old, old_history, old_records, _, _, old_gate, old_entries, old_state, _ = previous
    index, history, records, rejected, _, gate, entries, state, stats = current
    require(old["organization"] == index["organization"], "organization changed")
    require(old["generated_at"] <= index["generated_at"], "Index generation moved backwards")
    interface_state.compare(old, old_entries, old_state, index, entries, state)
    if stats and stats["mode"] != "verified":
        require(index["interface_source"] == old.get("interface_source"), "unverified catalog change")
    for filename, digest in old_history.items():
        require(history.get(filename) == digest, f"changed or lost historical report {filename}")
    # Retry may fill missing evidence. The ledger also protects unaccepted
    # releases. Older observations reconstructed from results lack source_ref.
    observations = {row["task_id"]: row for row in gate.get("observations", [])}
    rejected_refs = defaultdict(set)
    for repo, version, ref in rejected:
        rejected_refs[repo + "|" + version].add(ref)
    for row in old_gate.get("observations", []):
        task = row["task_id"]
        if task not in observations:
            require(task in rejected_refs and
                    (not row.get("source_ref") or row["source_ref"] in rejected_refs[task]),
                    f"lost observation without matching rejection: {task}")
            continue
        for field in ("source_commit", "source_ref", "image", "image_digest"):
            if row.get(field):
                require(observations[task].get(field) == row[field],
                        f"changed or lost observation {field}: {task}")
    for key, before in old_records.items():
        source = before["source"]
        if key not in records:
            require((source["repository"].lower(), key[1], source["ref"]) in rejected,
                    f"removed release without matching rejection: {key}")
            continue
        after = records[key]
        if "readme" in before:
            require("readme" in after, f"lost README for {key}")
            if before["readme"]["commit"] == after["readme"]["commit"]:
                require(before["readme"] == after["readme"], f"changed README at the same commit: {key}")
        require(source["repository"].lower() == after["source"]["repository"].lower()
                and all(source[field] == after["source"][field] for field in ("ref", "commit"))
                and before.get("repository_url") == after.get("repository_url")
                and before["command"]["name"] == after["command"]["name"],
                f"changed release identity: {key}")
        for field in ("image", "digest"):
            prior = (before.get("container") or {}).get(field)
            if prior:
                require(prior == (after.get("container") or {}).get(field),
                        f"changed container {field}: {key}")
        old_digests = (before.get("container") or {}).get("platform_digests") or {}
        new_digests = (after.get("container") or {}).get("platform_digests") or {}
        for platform, digest in old_digests.items():
            require(new_digests.get(platform) == digest,
                    f"changed or lost platform digest for {key} on {platform}")
        if (before.get("trust") or {}).get("policy") == "taffish.index/trust-v2":
            require((after.get("trust") or {}).get("policy") == "taffish.index/trust-v2",
                    f"lost v2 trust for {key}")


def summary(bundle):
    index, history, records, _, pins, gate, _, _, stats = bundle
    interfaces = ""
    if stats:
        source = index["interface_source"]
        interfaces = (f"- Interface source ({stats['mode']}): `{source['ref']}` at `{source['commit']}`\n"
                      f"- Interface: {', '.join(f'{v} {k}' for k, v in stats['counts'].items())}\n")
    counts = index["counts"]
    defaults = sum(pkg["latest"] is not None for pkg in index["packages"].values())
    return (f"### Index bundle verified · {index['generated_at']}\n\n"
            f"- {counts['packages']} packages, {defaults} with defaults, {len(records)} releases, "
            f"{counts['commands']} commands, {pins} pinned dependencies\n"
            f"- Required failures: {counts['failed']}, rejected: {counts['rejected']}, "
            f"warnings: {counts['warnings']}, pending retries: {len(gate.get('retry_tasks', []))}\n"
            f"- Advisory failures: {counts.get('advisory_failed', 'n/a')} "
            f"(current: {counts.get('latest_advisory_failed', 'n/a')}, "
            f"historical: {counts.get('historical_advisory_failed', 'n/a')})\n"
            f"- {len(history)} dated reports, {len(gate.get('observations', []))} observations\n"
            f"{interfaces}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("index", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--previous", type=Path, help="compare with a previous publication directory")
    mode.add_argument("--preflight", action="store_true",
                      help="check an input snapshot, allowing recoverable result and retry cache damage")
    parser.add_argument("--require-staged", action="store_true",
                        help="require both staged state files for the production workflow")
    parser.add_argument("--summary", type=Path, help="append verified metrics to the workflow summary")
    args = parser.parse_args()
    try:
        if args.previous:
            for name in ("gate-state.json", "default-selection.json"):
                if (args.previous / name).is_file():
                    require((args.index / name).is_file(), f"lost {name}")
        bundle = check_bundle(args.index, args.require_staged, baseline=args.preflight)
        if args.previous:
            compare(check_bundle(args.previous, baseline=True), bundle)
        text = summary(bundle)
        if args.summary:
            with args.summary.open("a", encoding="utf-8") as out:
                out.write(text)
        print(text, end="")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        print(f"Index bundle validation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
