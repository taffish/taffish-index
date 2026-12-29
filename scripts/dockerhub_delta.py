"""Select whole repositories. Earlier receipts can save work, never authorize a write."""
from hashlib import sha256
import json
import time

from dockerhub import RULE, defer_reason, image, selection
from dockerhub_inventory import render
from dockerhub_readback import readback


def fingerprint(name, rows, latest, policy):
    if latest not in rows or any(defer_reason(policy, name, k, r) for k, r in rows.items()):
        # Leave these to the existing per-repository gates. Never skip or attest them.
        return None
    hold = policy["latest_hold"].get(name)
    pin = policy["origins"].get(name)
    record = rows[latest]
    state = "different" if hold and pin["digest"] != image(record)["digest"] else "aligned"
    # Only inputs relevant to distribution; not the Index timestamp or catalog.
    inputs = [RULE, name, latest, pin, hold, render(record, hold, latest_state=state),
              {tag: [image(r), r["source"]["commit"], r["license"]]
               for tag, r in rows.items()}]
    return sha256(json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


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
    now = int(time.time())
    carry = {n: old[n][1] for n in rows if level != "full" and n in old and targets[n]
             and old[n][0] == targets[n] and 0 <= now - old[n][1] < 8 * 86400}
    checked = drift = 0
    if level == "daily" and carry:
        checked = len(carry)
        public = readback(raw, policy_bytes, ",".join(carry), hub)
        # Uncertain observations also require fresh reads via the normal protected writer.
        for name in public["errors"]:
            del carry[name]
            drift += 1
    selected = sorted(rows.keys() - carry.keys())
    parts = []
    if selected:
        parts = shards(rows, "*", ",".join(selected), len(plan["matrix"]),
                       sum(p["limit"] for p in plan["matrix"]))
    return dict(plan, matrix=parts, images=sum(len(rows[n]) for n in selected),
                repositories=len(selected), targets=targets, carry=carry, level=level,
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
        items[name] = [plan["targets"][name], min(now, plan["planned_at"])]
    return dict(schema=1, run=str(run), items=items)
