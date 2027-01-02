"""Read only this mirror workflow's main-branch receipts, outside the writer environment."""
from datetime import datetime
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import subprocess
import time
import zipfile

REPO = "taffish/taffish-index"


def api(path, *, binary=False):
    for attempt in range(3):
        try:
            body = subprocess.run(["gh", "api", f"repos/{REPO}/actions/{path}"],
                                  check=True, stdout=subprocess.PIPE, timeout=45).stdout
            return body if binary else json.loads(body)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def receipt(run):
    rid = run["id"]
    artifacts = api(f"runs/{rid}/artifacts?per_page=100")["artifacts"]
    name = f'dockerhub-reconciliation-{run["run_attempt"]}'
    matches = [a for a in artifacts if a["name"] == name and not a["expired"]]
    if len(matches) != 1:
        return {}
    artifact = matches[0]
    if artifact["workflow_run"]["id"] != rid or artifact["size_in_bytes"] > 16_000_000:
        return {}
    raw = api(f'artifacts/{artifact["id"]}/zip', binary=True)
    if "sha256:" + sha256(raw).hexdigest() != artifact["digest"]:
        return {}
    # Read named JSON only. No external files, extraction or executable inputs.
    with zipfile.ZipFile(io.BytesIO(raw)) as bundle:
        reports = {}
        for info in bundle.infolist():
            if re.fullmatch(r"mirror-(matrix|baseline|prepare|sync|describe|readback)\.json", info.filename):
                if info.file_size > 32_000_000 or info.filename in reports:
                    return {}
                reports[info.filename] = json.loads(bundle.read(info))
    return reports


def previous(current):
    if int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")) > 1:
        # A re-planned run may already have written tags under this same run ID.
        return None
    rows = api("workflows/dockerhub.yml/runs?branch=main&per_page=50")["workflow_runs"]
    retry, described = set(), set()
    for run in sorted(rows, key=lambda r: r["updated_at"], reverse=True):
        if (str(run["id"]) == current or run["status"] != "completed"
                or run["event"] not in ("workflow_run", "schedule", "workflow_dispatch")
                or run["display_title"] in ("Docker Hub: plan", "Docker Hub: audit")):
            continue
        if (run["path"] != ".github/workflows/dockerhub.yml" or run["head_branch"] != "main"
                or run["repository"]["full_name"] != REPO or run["head_repository"]["full_name"] != REPO):
            return None
        reports = receipt(run)
        matrix = reports.get("mirror-matrix.json", {})
        if matrix.get("run") != str(run["id"]) or matrix.get("event") != run["event"]:
            return None
        if run["conclusion"] != "success":
            # A failed attempt can only ADD work. It can never supply an accepted baseline.
            if not matrix.get("matrix"):
                return None
            for part in matrix["matrix"]:
                retry.update(part["scope"].split(","))
            continue
        if (run["event"] == "workflow_dispatch" and matrix["mode"] == "describe"
                and matrix["phases"] == ["describe"] and matrix["promote"] is False
                and matrix["result"] == "success" and matrix["matrix"]):
            # This can invalidate text, but supplies no evidence about image verification.
            for part in matrix["matrix"]:
                described.update(part["scope"].split(","))
            continue
        if (matrix["mode"] != "auto" or not matrix["promote"]
                or matrix["phases"] != ["prepare", "sync", "describe", "readback"]
                or matrix["result"] != ("success" if matrix["matrix"] else "skipped")):
            return None
        if "mirror-baseline.json" in reports:
            baseline = reports["mirror-baseline.json"]
            stamps = {**matrix["carry"], **matrix.get("describe_only", {})}
            if (matrix["targets"].keys() != matrix["latest"].keys()
                    or any(row[0] != matrix["targets"].get(n) or
                           row[1] != stamps.get(n, matrix["planned_at"])
                           for n, row in baseline["items"].items())):
                return None
        else:
            # Bootstrap from a complete pre-incremental run only for this exact snapshot.
            if "targets" in matrix or matrix["result"] != "success":
                return None
            from dockerhub_delta import build_baseline, select_targets
            from dockerhub_matrix import catalog, verify_slice
            raw, policy = (Path(f).read_bytes() for f in ("index/index.json", "dockerhub.json"))
            if (matrix["index_sha256"] != sha256(raw).hexdigest()
                    or matrix["policy_sha256"] != sha256(policy).hexdigest()):
                return None
            groups = catalog(json.loads(raw))
            part = dict(scope=",".join(sorted(matrix["latest"])), limit=0)
            results = {p: reports[f"mirror-{p}.json"] for p in matrix["phases"]}
            for phase, report in results.items():
                verify_slice(matrix, part, phase, report, groups, json.loads(policy), True)
            plan = select_targets(raw, policy, matrix, None, "full")
            stamp = int(datetime.fromisoformat(run["updated_at"].replace("Z", "+00:00")).timestamp())
            baseline = build_baseline(plan, results, matrix["run"], stamp)
        if (baseline["schema"] not in (1, 2) or baseline["run"] != matrix["run"]
                or set(baseline["items"]) != set(matrix["latest"])):
            return None
        for target, stamp in baseline["items"].values():
            hashes = [target] if baseline["schema"] == 1 else target
            if (not isinstance(hashes, list) or len(hashes) != baseline["schema"]
                    or not all(re.fullmatch("[a-f0-9]{64}", h) for h in hashes)
                    or type(stamp) is not int):
                return None
        for name in retry:
            baseline["items"].pop(name, None)
        if described:
            baseline["described"] = sorted(described & baseline["items"].keys())
        return baseline
    return None


if __name__ == "__main__":
    try:
        baseline = previous(os.environ["GITHUB_RUN_ID"])
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, IndexError,
            AttributeError, RuntimeError, zipfile.BadZipFile) as exc:
        print(f"::warning::Mirror receipt unavailable ({type(exc).__name__}); rechecking all approved repositories.")
        baseline = None
    if baseline:
        print(f'Previous verified mirror run: {baseline["run"]}')
        (Path(os.environ["RUNNER_TEMP"]) / "verified-previous.json").write_text(json.dumps(baseline))
    else:
        print("No usable previous receipt; full verification required.")
