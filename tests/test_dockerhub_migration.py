"""Rehearse migration and the first two automatic runs entirely in memory."""
from copy import deepcopy
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from test_dockerhub import ROOT, World, tag
from test_dockerhub_readback import public_world
from dockerhub import Mirror, blocked_repositories, defer_reason, identity, image, legacy_tag
from dockerhub_matrix import catalog, make_plan, verify_slice
from dockerhub_readback import readback


def scope(names):
    return ",".join(sorted(names))


class Migration(unittest.TestCase):
    def setUp(self):
        self.raw = (ROOT / "index/index.json").read_bytes()
        self.rules = (ROOT / "dockerhub.json").read_bytes()
        self.doc, self.policy = json.loads(self.raw), json.loads(self.rules)
        self.groups = catalog(self.doc)
        self.latest = {name: self.doc["packages"][next(iter(rows.values()))["name"]].get("latest")
                       for name, rows in self.groups.items()}
        # Future snapshots may include repositories deliberately held out of migration.
        self.targets = {name for name, rows in self.groups.items() if self.latest[name] in rows
                        and not any(defer_reason(self.policy, name, key, row) for key, row in rows.items())}
        self.pins = {n: pin for n, pin in self.policy["origins"].items() if n in self.targets}
        self.world = World(self.doc, {n: {k: tag(k, **pin) for k in ("latest", "amd64")}
                                      for n, pin in self.pins.items()})
        self.snapshot = dict(commit="a" * 40, index_sha256=sha256(self.raw).hexdigest(),
                             policy_sha256=sha256(self.rules).hexdigest())
        self.enterContext(patch.dict("os.environ", INDEX_COMMIT=self.snapshot["commit"]))
        self.enterContext(patch("dockerhub.time.sleep", side_effect=AssertionError("unexpected retry")))

    def seed(self, names, staged=False):
        # Existing repositories have completed onboarding; a staged batch lacks only aliases
        # and descriptions. In particular, a new legacy backup precedes any alias switch.
        steps = [("prepare", False), ("sync", False)]
        if not staged:
            steps.extend([("sync", True), ("describe", False)])
        for mode, promote in steps:
            result = self.world.run(self.doc, mode, scope(names), policy=self.policy, promote=promote)
            self.assertNotIn("error", result["counts"])
        self.world.writes.clear()

    def execute(self, mode, names, parallel, *, fresh, staged=()):
        env = dict(INDEX_COMMIT=self.snapshot["commit"], MODE=mode, LIMIT="0", PARALLEL=str(parallel),
                   DOCKERHUB_SCOPE="*" if self.targets == self.groups.keys() else scope(self.targets),
                   REQUESTED=scope(names) if mode == "migrate" else "", DOCKERHUB_AUTO_PREPARE="true",
                   DOCKERHUB_AUTO_DESCRIBE="true", DOCKERHUB_FOLLOW_LATEST="true")
        plan = make_plan(self.raw, self.rules, env)
        self.assertEqual(plan["phases"], ["prepare", "sync", "describe", "readback"])
        self.assertEqual(len(plan["matrix"]), parallel)
        self.assertCountEqual([n for p in plan["matrix"] for n in p["scope"].split(",")], names)
        self.assertEqual(plan["images"], sum(len(self.groups[n]) for n in names))
        records = {}
        for part in plan["matrix"]:
            previous = None
            for phase in plan["phases"]:
                if phase == "readback":
                    report = readback(self.raw, self.rules, part["scope"], public_world(self.world))
                    self.assertEqual(report["errors"], {})
                    records.update(report["records"])
                else:
                    blocked = set()
                    if previous:
                        blocked = blocked_repositories(previous, phase, self.snapshot, self.doc,
                                                       part["scope"], self.policy)
                    self.assertFalse(blocked)
                    promote = phase == "sync" and plan["promote"]
                    mirror = Mirror(self.policy, phase, self.world, self.world, promote=promote,
                                    preparing=phase == "sync", limit=part["limit"],
                                    onboarding=phase == "sync" and mode == "migrate")
                    report = mirror.run(self.doc, part["scope"], blocked=blocked)
                    report.update(**self.snapshot, promote=promote)
                    previous = report
                verify_slice(plan, part, phase, report, self.groups, self.policy, strict=True)
        expected = [(op, n) for n in fresh for op in ("create", "lock")]
        expected += [("copy", n, v) for n in fresh for v in self.groups[n]]
        for n in set(fresh) | set(staged):
            expected.extend([("copy", n, "latest"), ("describe", n)])
        self.assertCountEqual(self.world.writes, expected)
        self.world.writes.clear()
        self.assertEqual(records.keys(), names)
        return records

    def rehearse(self, staged, remaining, natural):
        existing = self.targets - staged - remaining - natural
        self.assertTrue(self.pins.keys() <= existing)
        self.assertEqual(sum(map(len, (existing, staged, remaining, natural))), len(self.targets))
        self.seed(existing)
        self.seed(staged, staged=True)
        before = deepcopy(public_world(self.world).rows)
        for n in staged:
            self.assertEqual(before[n].keys(), self.groups[n].keys())

        migrated = self.execute("migrate", staged, 8, fresh=set(), staged=staged)
        migrated.update(self.execute("migrate", remaining, 16, fresh=remaining))
        self.assertEqual(self.world.rows.keys(), self.targets - natural)
        first = self.execute("auto", self.targets, 16, fresh=natural)
        self.assertEqual(migrated, {n: first[n] for n in staged | remaining})
        self.assertEqual(first, self.execute("auto", self.targets, 16, fresh=set()))

        for n, saved in before.items():
            for key, row in saved.items():
                self.assertEqual(self.world.rows[n][key], row)
        for n in self.targets:
            rows = self.world.rows[n]
            held = n in self.policy["latest_hold"]
            self.assertEqual(first[n]["latest"], "held" if held else "aligned")
            for version, record in self.groups[n].items():
                self.assertEqual(identity(rows[version]), image(record))
            if n in self.pins:
                backup = legacy_tag(self.pins[n]["pushed"])
                self.assertEqual(identity(rows[backup]), identity(rows["amd64"]))
            target = "amd64" if held else self.latest[n]
            self.assertEqual(identity(rows["latest"]), identity(rows[target]))

    def test_staged_eight_then_new_sixteen_then_automatic_catchup(self):
        # No local batch files or fixed package IDs: exercise the checked-out Index.
        pool = sorted(self.targets - self.pins.keys())
        natural = set()
        for size in (1, 2):
            name = min(pool, key=lambda n: abs(len(self.groups[n]) - size))
            pool.remove(name)
            natural.add(name)
        # Keep some fully migrated, non-legacy repositories in the automatic scope too.
        staged = min(24, max(8, len(pool) // 3))
        existing = min(25, len(pool) - staged - 16)
        self.rehearse(set(pool[:staged]), set(pool[staged + existing:]), natural)


if __name__ == "__main__":
    unittest.main()
