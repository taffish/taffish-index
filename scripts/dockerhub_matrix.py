"""Plan bounded, disjoint Docker Hub shards; collect only the current run's receipts."""
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

from dockerhub import Mirror, image, legacy_tag, summary
from dockerhub_api import Hub
from dockerhub_delta import build_baseline, select_targets
from dockerhub_inventory import inventory, render, repository


def require(ok, what):
    if not ok:
        raise ValueError(what)


def catalog(doc):
    groups, errors = inventory(doc)
    require(groups and not errors, "invalid or empty image inventory")
    return {repository(next(iter(rows.values()))): rows for rows in groups.values()}


def selection(scope, names):
    if scope == "*":
        return set(names)
    items = scope.split(",")
    require(len(items) == len(set(items)) and set(items) <= names.keys(),
            "duplicate, empty or unknown scope")
    return set(items)


def shards(groups, allowed, requested, parallel, limit, *, describe_only=()):
    require(1 <= parallel <= 16 and limit >= 0, "invalid parallelism or limit")
    approved = selection(allowed, groups)
    selected = selection(requested or allowed, groups)
    require(selected <= approved, "scope exceeds approved repositories")
    # A zero limit means unlimited. Never turn a small positive limit into zero.
    size = min(len(selected), parallel, limit or parallel)
    # Keep each job on a single phase sequence within the original slot and write limits.
    text = set(describe_only)
    require(text <= selected, "unselected description")
    split = round(size * (len(selected) - len(text)) / len(selected))
    if 0 < len(text) < len(selected):
        require(size > 1, "cannot split a single slot")
        split = max(1, min(size - 1, split))
    buckets, weights = [[] for _ in range(size)], [0] * size
    for name in sorted(selected, key=lambda n: (-len(groups[n]), n)):
        slots = range(split, size) if name in text else range(split)
        slot = min(slots, key=lambda i: (weights[i], i))
        buckets[slot].append(name)
        weights[slot] += len(groups[name]) + 1
    parts = [dict(slot=i, scope=",".join(sorted(names)),
                  limit=limit // size + (i < limit % size)) for i, names in enumerate(buckets)]
    for part in parts[split:]:
        part["describe_only"] = True
    return parts


def phases(mode, env):
    if mode == "migrate":
        return ["prepare", "sync", "describe", "readback"]
    if mode == "auto":
        result = []
        if env.get("DOCKERHUB_AUTO_PREPARE") == "true":
            result.append("prepare")
        result.append("sync")
        if env.get("DOCKERHUB_AUTO_DESCRIBE") == "true":
            result.append("describe")
        if len(result) == 3 and env.get("DOCKERHUB_FOLLOW_LATEST") == "true":
            result.append("readback")
        return result
    require(mode in ("prepare", "sync", "promote", "describe"), "invalid mode")
    return ["sync" if mode == "promote" else mode]


def make_plan(raw, policy, env):
    doc = json.loads(raw)
    groups = catalog(doc)
    mode = env["MODE"]
    steps = phases(mode, env)
    scope = env.get("REQUESTED") or env["DOCKERHUB_SCOPE"]
    require(mode != "migrate" or (env.get("REQUESTED") and scope != "*"),
            "migration requires an explicit list")
    plan = Mirror(json.loads(policy)).run(doc, scope)
    require(not plan["counts"].get("error"), "invalid plan")
    if mode == "migrate":
        require(not plan["counts"].get("deferred"), "deferred releases in migration")
    parts = shards(groups, env["DOCKERHUB_SCOPE"], scope, int(env["PARALLEL"]), int(env["LIMIT"]))
    promote = mode in ("promote", "migrate") or (
        mode == "auto" and env.get("DOCKERHUB_FOLLOW_LATEST") == "true")
    latest = {e["repository"]: e["version"] for e in plan["events"] if e["status"] == "recommendation"}
    if mode == "migrate":
        require(all(v in groups[n] for n, v in latest.items()), "missing migration recommendation")
    return dict(latest=latest, commit=env["INDEX_COMMIT"], mode=mode, phases=steps, promote=promote,
                index_sha256=hashlib.sha256(raw).hexdigest(),
                policy_sha256=hashlib.sha256(policy).hexdigest(),
                matrix=parts, images=plan["images"], repositories=plan["repositories"])


def verify_slice(plan, part, phase, report, groups, policy, strict):
    names = set(part["scope"].split(","))
    require(all(plan[k] == report[k] for k in ("commit", "index_sha256", "policy_sha256"))
            and report["mode"] == phase and report["repositories"] == len(names)
            and report["images"] == sum(len(groups[n]) for n in names), "receipt identity mismatch")
    if phase == "readback":
        require(not report["errors"] and set(report["records"]) == names, "incomplete public readback")
        for name, data in report["records"].items():
            versions = groups[name]
            latest = plan["latest"][name]
            expected = {tag: image(row) for tag, row in versions.items()}
            pin = policy["origins"].get(name)
            if pin:
                expected[legacy_tag(pin["pushed"])] = pin
            expected["latest"] = pin if name in policy["latest_hold"] else expected[latest]
            state = "aligned" if expected["latest"]["digest"] == expected[latest]["digest"] else "different"
            short, full = render(versions[latest], policy["latest_hold"].get(name), latest_state=state)
            require(data["description_sha256"] == hashlib.sha256(short.encode()).hexdigest()
                    and data["full_description_sha256"] == hashlib.sha256(full.encode()).hexdigest(),
                    f"unexpected repository description: {name}")
            require(data["recommendation"] == latest and data["versions"] == len(versions) and
                    all(data["tags"][tag][k] == value[k] for tag, value in expected.items()
                        for k in ("digest", "platforms")), f"invalid readback: {name}")
        return
    require(report["promote"] == (phase == "sync" and plan["promote"]), "wrong promotion mode")
    events = report["events"]
    require(report["scope"] == sorted(names), "wrong scope")
    counts = Counter(e["status"] for e in events)
    by_key = {(e["repository"], e["tag"]): e for e in events}
    require(dict(counts) == report["counts"] and not counts["error"] and len(events) == len(by_key)
            and {e["repository"] for e in events} == names, "failed, duplicate or incomplete events")
    writes = sum(counts[s] for s in ("prepared", "copied", "promoted", "preserved", "updated"))
    require(not part["limit"] or writes <= part["limit"], "slice exceeded its budget")
    if not strict:
        return
    expected = set()
    for name in names:
        def event(tag, allowed, target=None):
            key = (name, tag)
            expected.add(key)
            row = by_key.get(key, {})
            require(row.get("status") in allowed, f"{phase}: missing or incomplete {name}:{tag}")
            if target is not None:
                require(all(row.get(k) == target[k] for k in ("digest", "platforms")),
                        f"{phase}: digest mismatch {name}:{tag}")
        if phase == "prepare":
            event("@policy", ("ready", "prepared"))
            continue
        for tag, record in groups[name].items():
            event(tag, ("same", "copied") if phase == "sync" else ("same",), image(record))
            if phase == "sync":
                require(by_key[name, tag].get("registry_verified") is True, f"not verified: {name}:{tag}")
        pin = policy["origins"].get(name)
        if pin:
            backup = legacy_tag(pin["pushed"])
            event(backup, ("retained", "preserved") if phase == "sync" else ("retained",), pin)
            if phase == "sync":
                require(by_key[name, backup].get("registry_verified") is True, "unverified backup")
        held = name in policy["latest_hold"]
        target = pin if held else image(groups[name][plan["latest"][name]])
        event("latest", ("held",) if held else (("current", "promoted") if phase == "sync" else ("current",)),
              target if phase == "sync" else None)
        if phase == "sync":
            require(by_key[name, "latest"].get("registry_verified") is True, "unverified latest")
        if phase == "describe":
            event("@description", ("unchanged", "updated"))
    require(expected == by_key.keys(), "unexpected receipt entries")


def receipts(root, slot, attempt):
    paths = {}
    for path in root.glob(f"dockerhub-part-{slot}-*"):
        value = path.name.split("-")[-1]
        if value.isdecimal() and 1 <= int(value) <= attempt:
            paths[int(value)] = path
    require(paths, f"missing slot {slot}")
    return paths[max(paths)]


def collect(plan, raw, policy_bytes, root, attempt):
    groups = catalog(json.loads(raw))
    policy = json.loads(policy_bytes)
    require(hashlib.sha256(raw).hexdigest() == plan["index_sha256"]
            and hashlib.sha256(policy_bytes).hexdigest() == plan["policy_sha256"],
            "snapshot changed")
    names = [name for part in plan["matrix"] for name in part["scope"].split(",")]
    require(len(names) == len(set(names)) == plan["repositories"]
            and sum(len(groups[n]) for n in names) == plan["images"], "incomplete or overlapping plan")
    text = {n for part in plan["matrix"] if part.get("describe_only") for n in part["scope"].split(",")}
    require(text == set(plan.get("describe_only", {})) and
            (not text or ("targets" in plan and "readback" in plan["phases"])),
            "wrong description-only scope")
    # download-artifact extracts one match directly into parts/, even with a pattern.
    flat = (len(plan["matrix"]) == 1 and plan["matrix"][0]["slot"] == 0
            and not any(root.glob("dockerhub-part-*")) and any(root.glob("mirror-*.json")))
    flat_job = None
    results = {}
    for phase in plan["phases"]:
        deep = phase in ("prepare", "sync")
        scope = sorted(set(names) - text if deep else names)
        base = {k: plan[k] for k in ("commit", "index_sha256", "policy_sha256")}
        combined = dict(base, mode=phase, scope=scope, repositories=len(scope),
                        images=sum(len(groups[n]) for n in scope))
        if phase == "readback":
            combined.update(records={}, errors={})
        else:
            combined.update(promote=phase == "sync" and plan["promote"], events=[])
        for part in plan["matrix"]:
            if deep and part.get("describe_only"):
                continue
            directory = root if flat else receipts(root, part["slot"], attempt)
            file = directory / f"mirror-{phase}.json"
            require(file.is_file(), f"{directory.name}: missing {phase}")
            report = json.loads(file.read_bytes())
            if flat and phase != "readback" and "run" in plan:
                # No directory suffix: bind all writer reports to one attempt of this run.
                job = report.get("job")
                require(isinstance(job, list) and len(job) == 3 and job[0] == plan["run"]
                        and isinstance(job[1], str) and job[1].isdecimal() and 1 <= int(job[1]) <= attempt
                        and job[2] == "reconcile" and flat_job in (None, job), "wrong flat receipt job")
                flat_job = job
            verify_slice(plan, part, phase, report, groups, policy, "readback" in plan["phases"])
            if phase == "readback":
                combined["records"].update(report["records"])
            else:
                combined["events"].extend(report["events"])
        if phase != "readback":
            combined["counts"] = dict(Counter(e["status"] for e in combined["events"]))
        results[phase] = combined
    return results


def main():
    raw = Path("index/index.json").read_bytes()
    policy = Path("dockerhub.json").read_bytes()
    env = os.environ
    require(re.fullmatch("[a-f0-9]{40}", env["INDEX_COMMIT"]), "invalid commit")
    if sys.argv[1:] == ["plan"]:
        plan = make_plan(raw, policy, env)
        if plan["mode"] == "auto" and "readback" in plan["phases"]:
            level = env["CHECK_LEVEL"]
            previous = Path(env["RUNNER_TEMP"]) / "verified-previous.json"
            baseline = json.loads(previous.read_bytes()) if previous.exists() and level != "full" else None
            plan = select_targets(raw, policy, plan, baseline, level, Hub() if level == "daily" else None)
            with open(env["GITHUB_STEP_SUMMARY"], "a") as out:
                print(f'### Docker Hub: {level}\n'
                      f'Baseline: {plan["baseline_run"] or "none"} · Approved: {len(plan["targets"])} · '
                      f'Metadata checks: {plan["observed"]} · Differences or unreadable: {plan["drift"]} · '
                      f'Reused: {len(plan["carry"])} · Description only: {len(plan["describe_only"])} · '
                      f'Deep checks: {plan["repositories"] - len(plan["describe_only"])}',
                      file=out)
        data = dict(plan=plan, matrix={"include": plan["matrix"]}, parallel=max(1, len(plan["matrix"])),
                    work=bool(plan["matrix"]))
        with open(env["GITHUB_OUTPUT"], "a") as out:
            print("commit=" + plan["commit"], file=out)
            for name, value in data.items():
                print(name + "=" + json.dumps(value, separators=(",", ":")), file=out)
        print(f'{plan["repositories"]} repositories / {plan["images"]} tags / {len(plan["matrix"])} workers')
        return
    require(sys.argv[1:] == ["collect"], "expected plan or collect")
    plan = json.loads(env["PLAN"])
    require(plan["commit"] == env["INDEX_COMMIT"], "wrong checkout")
    plan.update(event=env["GITHUB_EVENT_NAME"], run=env["GITHUB_RUN_ID"],
                parent=env.get("PARENT_RUN"), result=env["WRITER_RESULT"])
    Path("mirror-matrix.json").write_text(json.dumps(plan, indent=2) + "\n")
    results = collect(plan, raw, policy, Path("parts"), int(env["GITHUB_RUN_ATTEMPT"]))
    if plan["matrix"]:
        require(env["WRITER_RESULT"] == "success", "not all workers succeeded")
    else:
        require("targets" in plan and env["WRITER_RESULT"] == "skipped", "unexpected empty matrix")
    if "targets" in plan:
        baseline = build_baseline(plan, results, plan["run"], int(time.time()))
        Path("mirror-baseline.json").write_text(json.dumps(baseline, sort_keys=True) + "\n")
    with open(env["GITHUB_STEP_SUMMARY"], "a") as out:
        if not plan["matrix"]:
            print("No repositories need deep verification. No writer jobs or registry manifest reads.", file=out)
        for phase, report in results.items():
            Path(f"mirror-{phase}.json").write_text(json.dumps(report, indent=2) + "\n")
            if not plan["matrix"]:
                continue
            if phase == "readback":
                print(f'Public readback: {report["repositories"]} repositories / {report["images"]} versions.', file=out)
            else:
                out.write(summary(report))
                print(phase, report["counts"])


if __name__ == "__main__":
    main()
