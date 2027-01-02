"""Offline full-Index regression: python3 -B tests/dockerhub-simulation.py."""
from collections import Counter
from contextlib import nullcontext
from copy import deepcopy
import json
from pathlib import Path
import sys
import time
from unittest.mock import patch

sys.dont_write_bytecode = True
from test_dockerhub import ROOT, World, tag
from test_dockerhub_readback import public_world
from dockerhub import Mirror, blocked_repositories, image, legacy_tag
from dockerhub_delta import build_baseline, select_targets
from dockerhub_matrix import catalog, collect, make_plan
from dockerhub_readback import readback


class Simulation(World):
    def __init__(self):
        self.raw = (ROOT / "index/index.json").read_bytes()
        self.rules = (ROOT / "dockerhub.json").read_bytes()
        self.doc, self.policy = json.loads(self.raw), json.loads(self.rules)
        self.groups = catalog(self.doc)
        self.pins = self.policy["origins"]
        # The old aliases are backed up before enabling automatic promotions.
        super().__init__(self.doc, {
            n: {k: tag(k, **pin) for k in ("latest", "amd64", legacy_tag(pin["pushed"]))}
            for n, pin in self.pins.items()})
        public_world(self)
        self.baseline, self.run_id, self.reads = None, 0, []

    def inspect(self, origin, name, digest, platforms):
        self.reads.append((origin, name, digest))
        return super().inspect(origin, name, digest, platforms)

    def execute(self, plan, fail):
        snapshot = {k: plan[k] for k in ("commit", "index_sha256", "policy_sha256")}
        files, folders = {}, []
        for part in plan["matrix"]:
            folder = Path(f'dockerhub-part-{part["slot"]}-1')
            folders.append(folder)
            scope, previous = part["scope"], None
            for phase in plan["phases"]:
                if part.get("describe_only") and phase in ("prepare", "sync"):
                    continue
                if phase == "readback":
                    public_world(self)
                    # Failure after successful uploads must reject the entire receipt.
                    fault = patch.dict(self.repos[fail], full_description="stale") if fail else nullcontext()
                    with fault:
                        report = readback(self.raw, self.rules, scope, self)
                    assert set(report["errors"]) == ({fail} if fail else set()), report["errors"]
                else:
                    blocked = blocked_repositories(previous, phase, snapshot, self.doc, scope,
                                                   self.policy) if previous else set()
                    assert not blocked, blocked
                    promote = phase == "sync" and plan["promote"]
                    mirror = Mirror(self.policy, phase, self, self, promote=promote,
                                    verified_sync=phase == "describe" and previous is not None, limit=part["limit"])
                    report = mirror.run(self.doc, scope)
                    report.update(**snapshot, promote=promote)
                    previous = report
                files[folder / f"mirror-{phase}.json"] = json.dumps(report).encode()
        # Use the production collector, substituting only its artifact filesystem.
        with patch.object(Path, "glob", lambda _, pat: [p for p in folders if p.match(pat)]), \
                patch.object(Path, "is_file", lambda p: p in files), \
                patch.object(Path, "read_bytes", lambda p: files[p]):
            return collect(plan, self.raw, self.rules, Path("."), 1)

    def cycle(self, label, level, expected, *, fail=None, describe_only=()):
        self.run_id += 1
        self.writes.clear()
        self.reads.clear()
        env = dict(INDEX_COMMIT=f"{self.run_id:040x}", MODE="auto", PARALLEL="16", LIMIT="0",
                   DOCKERHUB_SCOPE="*", DOCKERHUB_AUTO_PREPARE="true", DOCKERHUB_AUTO_DESCRIBE="true",
                   DOCKERHUB_FOLLOW_LATEST="true")
        prior = deepcopy(self.baseline)
        with patch.dict("os.environ", env), patch("dockerhub_readback.time.sleep"):
            with patch.object(self, "tags", wraps=self.tags) as tags:
                plan = select_targets(self.raw, self.rules, make_plan(self.raw, self.rules, env),
                                      self.baseline, level, self if level == "daily" else None)
                observed = {call.args[0] for call in tags.call_args_list}
                assert observed == (self.groups.keys() if level == "daily" else set())
            selected = [n for part in plan["matrix"] for n in part["scope"].split(",")]
            assert sorted(selected) == sorted(expected), (label, selected)
            assert plan["describe_only"] == {n: prior["items"][n][1] for n in describe_only}
            versions = sum(len(self.groups[n]) for n in expected)
            assert (plan["repositories"], plan["images"]) == (len(expected), versions)
            sources = [(n, image(r)["digest"]) for n in expected for k, r in self.groups[n].items()
                       if k not in self.rows.get(n, {})]
            try:
                results = self.execute(plan, fail)
            except ValueError as exc:
                assert fail and "incomplete public readback" in str(exc), exc
                assert self.baseline == prior
            else:
                assert not fail, "collector accepted a failed public readback"
                self.baseline = build_baseline(plan, results, str(self.run_id), int(time.time()))
                for n in describe_only:
                    assert self.baseline["items"][n][1] == prior["items"][n][1]

        deep = set(expected).difference(describe_only)
        targets = {(n, image(r)["digest"]) for n in deep for r in self.groups[n].values()}
        targets.update((n, self.pins[n]["digest"]) for n in deep if n in self.pins)
        targets.update((n, image(self.groups[n][plan["latest"][n]])["digest"])
                       for n in describe_only if ("describe", n) in self.writes)
        assert Counter(self.reads) == Counter([("docker.io", *t) for t in targets] +
                                              [("ghcr.io", *s) for s in sources])
        print(f"{label}: observed={len(observed)} repositories={len(expected)} versions={versions} "
              f"registry_inspects(ghcr={len(sources)},docker={len(targets)}) writes={len(self.writes)}")


def main():
    world = Simulation()
    initial = deepcopy(world.rows)
    held = world.policy["latest_hold"]
    world.cycle("cold", "incremental", world.groups)
    world.cycle("unchanged", "incremental", set())
    assert not world.writes

    # Change one recommendation and make its immutable target absent.
    name = next(n for n, rows in world.groups.items() if len(rows) > 1 and n not in world.pins)
    versions = world.groups[name]
    app = world.doc["packages"][next(iter(versions.values()))["name"]]
    version = next(v for v in versions if v != app["latest"])
    app["latest"] = version
    world.raw = json.dumps(world.doc).encode()
    del world.rows[name][version]
    world.store.pop(("docker.io", name, image(versions[version])["digest"]))
    world.cycle("changed-failed", "incremental", {name}, fail=name)
    assert world.writes == [("copy", name, version), ("copy", name, "latest"), ("describe", name)]
    # A separate description update already landed before retrying the image change.
    drift = next(iter(held))
    world.baseline["items"][drift][1] -= 3600
    for record in world.groups[drift].values():
        record["meta"] = {"summary": "Revised description."}
    world.raw = json.dumps(world.doc).encode()
    world.run(world.doc, "describe", drift, world.policy)
    assert world.writes[-1] == ("describe", drift)
    world.cycle("mixed-retry", "incremental", {name, drift}, describe_only={drift})
    assert not world.writes

    world.repos[drift]["full_description"] = "out of date"
    world.cycle("drift", "daily", {drift}, describe_only={drift})
    assert world.writes == [("describe", drift)]
    world.cycle("daily-clean", "daily", set())
    assert not world.writes
    world.cycle("full", "full", world.groups)
    assert not world.writes
    for n, rows in initial.items():
        for key, old in rows.items():
            if key != "latest" or n in held:
                assert world.rows[n][key] == old, (n, key)
    print(f"Protected: legacy={len(initial)} held={len(held)}")


if __name__ == "__main__":
    main()
