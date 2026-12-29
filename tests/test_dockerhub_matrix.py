"""Matrix contract: authorization, total budgets, fresh and complete receipts."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from test_dockerhub import World, package
from dockerhub_matrix import collect, make_plan, shards


class MatrixTests(unittest.TestCase):
    def setUp(self):
        self.doc = dict(schema_version="taffish.index/v1", organization="taffish",
                        packages={n: package(n, n) for n in ("aa", "bb", "cc")})
        for app in self.doc["packages"].values():
            for row in app["versions"].values():
                row.update(license="MIT", trust={"status": "passed"}, smoke={"status": "passed"})
        self.raw = json.dumps(self.doc).encode()
        self.policy = b'{"origins": {}, "defer": {}, "latest_hold": {}}'
        self.env = dict(MODE="prepare", INDEX_COMMIT="a" * 40, PARALLEL="8",
                        LIMIT="8", DOCKERHUB_SCOPE="aa,bb", REQUESTED="aa,bb")

    def test_authorized_disjoint_budgets(self):
        groups = {str(n): [1] * n for n in range(1, 40)}
        for parallel, limit in ((8, 0), (16, 3), (16, 65)):
            parts = shards(groups, "*", "", parallel, limit)
            self.assertEqual(len(parts), min(parallel, limit or parallel))
            self.assertEqual(sum(p["limit"] for p in parts), limit)
            self.assertTrue(all(p["limit"] or not limit for p in parts))
            self.assertCountEqual([n for p in parts for n in p["scope"].split(",")], groups.keys())
        for changes in (dict(REQUESTED="aa,cc"), dict(REQUESTED="aa,aa"), dict(PARALLEL="17"),
                        dict(PARALLEL="0"), dict(LIMIT="-1"), dict(REQUESTED="*"),
                        dict(MODE="migrate", REQUESTED=""), dict(MODE="migrate", REQUESTED="*", DOCKERHUB_SCOPE="*")):
            with self.assertRaises(ValueError):
                make_plan(self.raw, self.policy, dict(self.env, **changes))

    def test_rerun_uses_latest_complete_attempt_per_slot(self):
        plan = make_plan(self.raw, self.policy, self.env)
        world = World(self.doc)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            def run():
                return collect(plan, self.raw, self.policy, root, 2)["prepare"]
            for part in plan["matrix"]:
                with self.assertRaises(ValueError):
                    run()
                data = world.run(self.doc, "prepare", part["scope"], json.loads(self.policy))
                data.update(promote=False, **{k: plan[k] for k in ("commit", "policy_sha256", "index_sha256")})
                folder = root / f'dockerhub-part-{part["slot"]}-1'
                folder.mkdir()
                (folder / "mirror-prepare.json").write_text(json.dumps(data))
            self.assertEqual(run()["counts"], {"prepared": 2})
            newer = root / "dockerhub-part-1-2"
            newer.mkdir()
            with self.assertRaises(ValueError):
                run()
            for key, value in (("index_sha256", "stale"), ("scope", ["aa"]), ("counts", {})):
                (newer / "mirror-prepare.json").write_text(json.dumps(dict(data, **{key: value})))
                with self.assertRaises(ValueError):
                    run()
            data["events"][0]["status"] = "ready"
            data["counts"] = {"ready": 1}
            (newer / "mirror-prepare.json").write_text(json.dumps(data))
            self.assertEqual(run()["counts"], {"prepared": 1, "ready": 1})

    def test_automatic_phase_selection(self):
        def steps(**flags):
            return make_plan(self.raw, self.policy, dict(self.env, MODE="auto", **flags))["phases"]
        self.assertEqual(steps(), ["sync"])
        self.assertEqual(steps(DOCKERHUB_AUTO_DESCRIBE="true"), ["sync", "describe"])
        self.assertEqual(steps(DOCKERHUB_AUTO_PREPARE="true", DOCKERHUB_AUTO_DESCRIBE="true",
                               DOCKERHUB_FOLLOW_LATEST="true"), ["prepare", "sync", "describe", "readback"])
