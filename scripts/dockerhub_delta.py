"""Select whole repositories. Earlier receipts can save work, never authorize a write."""
from hashlib import sha256
import json
import time

from dockerhub import RULE, defer_reason, image, selection
from dockerhub_inventory import render
from dockerhub_readback import readback


def digest(inputs):
    return sha256(json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def fingerprint(name, rows, latest, policy):
    if latest not in rows or any(defer_reason(policy, name, k, r) for k, r in rows.items()):
        # Leave these to the existing per-repository gates. Never skip or attest them.
        return None
    hold = policy["latest_hold"].get(name)
    pin = policy["origins"].get(name)
    record = rows[latest]
    state = "different" if hold and pin["digest"] != image(record)["digest"] else "aligned"
    # Preserve the schema 1 comparison and separately bind all non-text inputs.
    common = [RULE, name, latest, pin, hold]
    versions = {tag: [image(r), r["source"]["commit"], r["license"]] for tag, r in rows.items()}
    return [digest([*common, render(record, hold, latest_state=state), versions]),
            digest([*common, versions])]


def select_targets(raw, policy_bytes, plan, baseline, level, hub=None):
    """Start from the approved plan; only narrow it, keeping its original phase budgets."""
    from dockerhub_matrix import shards
    if level not in ("incremental", "daily", "full") or "readback" not in plan["phases"]:
        raise ValueError("incremental selection requires full verification")
    doc, policy = json.loads(raw), json.loads(policy_bytes)
    groups, names, errors = selection(doc, ",".join(plan["latest"]))
    if errors:
        raise ValueError("invalid inventory")
    rows = {n: groups[k] for n, k in names.items()}
    targets = {n: fingerprint(n, rows[n], plan["latest"][n], policy) for n in rows}
    old = (baseline or {}).get("items", {})
    described = set((baseline or {}).get("described", []))
    now = int(time.time())
    carry, describe_only = {}, {}
    for name, target in targets.items():
        if level == "full" or name not in old or not target:
            continue
        prior, stamp = old[name]
        if not 0 <= now - stamp < 8 * 86400:
            continue
        # A manual description may have changed the text even if the template reverted.
        unchanged = prior == target or prior == target[0]
        if unchanged and name not in described:
            carry[name] = stamp
        elif unchanged or (isinstance(prior, list) and prior[1] == target[1]):
            describe_only[name] = stamp
    checked = drift = 0
    if level == "daily" and carry:
        checked = len(carry)
        public = readback(raw, policy_bytes, ",".join(carry), hub)
        # Uncertain observations also require fresh reads via the normal protected writer.
        for name, reason in public["errors"].items():
            stamp = carry.pop(name)
            if reason in ("description mismatch", "Overview mismatch"):
                describe_only[name] = stamp
            drift += 1
    selected = sorted(rows.keys() - carry.keys())
    parts = []
    if selected:
        parallel = len(plan["matrix"])
        if parallel == 1 and 0 < len(describe_only) < len(selected):
            # A single shared write budget cannot be split between two kinds of work.
            describe_only.clear()
        parts = shards(rows, "*", ",".join(selected), parallel,
                       sum(p["limit"] for p in plan["matrix"]), describe_only=describe_only)
    return dict(plan, matrix=parts, images=sum(len(rows[n]) for n in selected),
                repositories=len(selected), targets=targets, carry=carry, describe_only=describe_only, level=level,
                planned_at=now, baseline_run=(baseline or {}).get("run"), observed=checked, drift=drift)


def build_baseline(plan, results, run, now):
    """Called only after strict collection. Carry forward original deep verification times."""
    items = {n: [plan["targets"][n], stamp] for n, stamp in plan["carry"].items()}
    selected = set(plan["targets"]) - items.keys()
    if (set(results["readback"]["records"]) != selected or results["readback"]["errors"]
            or len(selected) != plan["repositories"] or not all(plan["targets"].values())
            or plan["targets"].keys() != plan["latest"].keys()):
        raise ValueError("incomplete incremental coverage")
    for name in selected:
        stamp = plan["describe_only"].get(name, min(now, plan["planned_at"]))
        items[name] = [plan["targets"][name], stamp]
    return dict(schema=2, run=str(run), items=items)
