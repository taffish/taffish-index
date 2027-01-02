"""Offline contracts for selecting work and reusing verified main-branch receipts."""
from copy import deepcopy
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch
import zipfile

from test_dockerhub import World
from test_dockerhub_inventory import package, OLD, NEW
from test_dockerhub_readback import public_world
from dockerhub_readback import readback
from dockerhub_delta import build_baseline, select_targets
from dockerhub_history import previous, receipt, REPO
from dockerhub_matrix import make_plan


class Selection(unittest.TestCase):
    def setUp(self):
        self.env = dict(MODE="auto", INDEX_COMMIT="a"*40, PARALLEL="16", LIMIT="5",
                        DOCKERHUB_SCOPE="aa,bb", DOCKERHUB_AUTO_PREPARE="true",
                        DOCKERHUB_AUTO_DESCRIBE="true", DOCKERHUB_FOLLOW_LATEST="true")
        apps = {n: package(n, n) for n in ("aa", "bb", "cc")}
        for app in apps.values():
            for r in app["versions"].values():
                r.update(license="MIT", smoke={"status": "passed"}, trust={"status": "passed"})
        self.doc = dict(schema_version="taffish.index/v1", organization="taffish", packages=apps)
        self.rules = dict(origins={}, defer={}, latest_hold={})
        self.prior = None
        self.now = int(time.time())
        self.prior = self.finish(self.plan(), ["aa", "bb"])

    def plan(self, level="incremental"):
        raw, policy = (json.dumps(x).encode() for x in (self.doc, self.rules))
        return select_targets(raw, policy, make_plan(raw, policy, self.env), self.prior, level)

    def finish(self, plan, names):
        results = dict(readback=dict(records=dict.fromkeys(names), errors={}))
        return build_baseline(plan, results, "123", self.now)

    def test_no_change_zero_workers_does_not_refresh_timestamp(self):
        self.doc["generated_at"] = "new"
        self.env["INDEX_COMMIT"] = "b"*40
        self.doc["packages"]["cc"]["latest"] = NEW
        self.doc["packages"]["aa"]["versions"][OLD]["interface"] = {"revision": 2}
        self.now += 3600
        with patch("dockerhub_delta.time.time", return_value=self.now):
            plan = self.plan()
        self.assertEqual(plan["matrix"], [])
        self.assertEqual(self.finish(plan, []), self.prior)
        self.assertEqual(self.plan("full")["repositories"], 2)

    def test_meaningful_change_checks_whole_repository_with_existing_limits(self):
        app = self.doc["packages"]["aa"]
        r = app["versions"][NEW]
        for change in (patch.dict(r["container"], digest="sha256:"+"b"*64),
                       patch.dict(r["container"]["platform_digests"], {"linux/amd64": "sha256:"+"c"*64}),
                       patch.dict(app, latest=NEW), patch.dict(r, license="BSD"),
                       patch.dict(app["versions"][OLD]["source"], commit="f"*40),
                       patch.dict(self.rules["defer"], {"aa:"+NEW: "review"}),
                       patch.dict(r["smoke"], status="failed")):
            with change:
                plan = self.plan()
                self.assertEqual(plan["matrix"], [dict(scope="aa", limit=5, slot=0)])
                self.assertEqual(plan["images"], 2)
                with self.assertRaises(ValueError):
                    self.finish(plan, [])
                if plan["targets"]["aa"] is None:
                    with self.assertRaises(ValueError):
                        self.finish(plan, ["aa"])

    def test_interface_changes_do_not_trigger_mirror_work(self):
        versions = self.doc["packages"]["aa"]["versions"]
        guide = dict(source="bundled", path="docs/interface.cwl", revision=1, bytes=37, sha256="a"*64)
        versions[NEW]["interface"] = guide
        self.assertEqual(self.plan()["matrix"], [])
        versions[OLD]["interface"] = guide
        self.assertEqual(self.plan()["matrix"], [])
        guide.update(revision=2, sha256="b"*64)
        self.assertEqual(self.plan()["matrix"], [])
        versions[OLD]["interface"] = {"status": "conflict"}
        self.assertEqual(self.plan()["matrix"], [])

    def test_readme_change_updates_only_the_recommended_overview(self):
        world = World(self.doc)

        def reconcile():
            for phase in ("prepare", "sync", "describe"):
                report = world.run(self.doc, phase, "aa", self.rules, promote=phase == "sync")
                self.assertNotIn("error", report["counts"])

        reconcile()
        public_world(world)
        world.writes.clear()
        versions = self.doc["packages"]["aa"]["versions"]
        versions[NEW]["readme"] = dict(commit="b" * 40, included="Other release.")
        self.assertEqual(self.plan()["matrix"], [])
        versions[OLD]["readme"] = dict(commit="c" * 40, included="Current release.")
        plan = self.plan()
        self.assertEqual(plan["matrix"], [dict(scope="aa", limit=5, slot=0, describe_only=True)])
        raw, rules = (json.dumps(x).encode() for x in (self.doc, self.rules))
        with patch.dict(os.environ, self.env), patch("dockerhub_readback.time.sleep"):
            self.assertEqual(readback(raw, rules, "aa", world)["errors"], {"aa": "Overview mismatch"})
            world.run(self.doc, "describe", "aa", self.rules)
            self.assertEqual(world.writes, [("describe", "aa")])
            verified = readback(raw, rules, "aa", world)
        self.prior = build_baseline(plan, {"readback": verified}, "124", self.now)
        versions[OLD]["readme"]["commit"] = "d" * 40
        self.assertEqual(self.plan()["matrix"], [])
        versions[OLD]["readme"]["included"] = "Revised text."
        self.assertEqual(self.plan()["matrix"], plan["matrix"])
        del versions[OLD]["readme"]
        self.assertEqual(self.plan()["matrix"], plan["matrix"])

    def test_description_only_preserves_age_and_requires_readback(self):
        stamp = self.prior["items"]["aa"][1] - 3600
        self.prior["items"]["aa"][1] = stamp
        self.doc["packages"]["aa"]["versions"][OLD]["meta"] = {"summary": "updated"}
        plan = self.plan()
        self.assertEqual(plan["describe_only"], {"aa": stamp})
        self.assertTrue(plan["matrix"][0]["describe_only"])
        with self.assertRaises(ValueError):
            self.finish(plan, [])
        self.assertEqual(self.finish(plan, ["aa"])["items"]["aa"][1], stamp)
        self.assertEqual(self.plan("full")["describe_only"], {})
        self.prior["items"]["aa"][1] -= 8*86400
        self.assertEqual(self.plan()["matrix"], [dict(scope="aa", limit=5, slot=0)])

    def test_legacy_requires_an_exact_match_and_manual_description_rechecks_text(self):
        self.prior["schema"] = 1
        for row in self.prior["items"].values():
            row[0] = row[0][0]
        self.assertFalse(self.plan()["matrix"])
        self.prior["described"] = ["aa"]
        self.assertTrue(self.plan()["matrix"][0]["describe_only"])
        with patch("dockerhub_inventory.TAFFISH_PAPER", "new DOI"):
            self.assertEqual(self.plan()["describe_only"], {})
            self.assertEqual(self.plan()["repositories"], 2)

    def test_template_change_and_mixed_work_respect_total_budget(self):
        with patch("dockerhub_inventory.TAFFISH_PAPER", "new DOI"):
            self.assertEqual(set(self.plan()["describe_only"]), {"aa", "bb"})
            self.doc["packages"]["bb"]["latest"] = NEW
            plan = self.plan()
            self.assertEqual(plan["matrix"], [dict(slot=0, scope="bb", limit=3),
                                              dict(slot=1, scope="aa", limit=2, describe_only=True)])
            self.env["LIMIT"] = "1"
            self.assertEqual(self.plan()["matrix"], [dict(slot=0, scope="aa,bb", limit=1)])
            self.assertFalse(self.plan()["describe_only"])

    def test_invalid_recommended_readme_stops_planning_before_public_reads(self):
        row = self.doc["packages"]["aa"]["versions"][OLD]
        row["readme"] = dict(commit="main", included="Current release.")
        with patch("dockerhub_delta.readback") as observe:
            with self.assertRaises(ValueError):
                self.plan("daily")
            observe.assert_not_called()

    def test_daily_and_age_fallback(self):
        with patch("dockerhub_delta.readback", return_value={"errors":{"bb":"missing"}}):
            plan = self.plan("daily")
        self.assertEqual((plan["observed"], plan["drift"], plan["matrix"][0]["scope"]), (2, 1, "bb"))
        self.now += 3600
        self.assertEqual(self.finish(plan, ["bb"])["items"]["bb"][1], plan["planned_at"])
        self.prior["items"]["aa"][1] -= 8*86400
        self.assertEqual(self.plan()["matrix"][0]["scope"], "aa")
        self.prior["items"].pop("bb")
        self.assertEqual(self.plan()["repositories"], 2)


@patch.dict(os.environ, GITHUB_RUN_ATTEMPT="1")
class History(unittest.TestCase):
    def setUp(self):
        self.run = dict(id=5, run_attempt=1, event="workflow_run", status="completed",
                        conclusion="success", head_branch="main", updated_at="2026-10-01",
                        display_title="Docker Hub: workflow_run", path=".github/workflows/dockerhub.yml",
                        repository=dict(full_name=REPO), head_repository=dict(full_name=REPO))
        targets = dict(aa="a"*64, bb="b"*64)
        self.plan = dict(run="5", event="workflow_run", mode="auto", targets=targets,
                         result="skipped", matrix=[], promote=True, planned_at=2000, carry=dict(aa=1234, bb=1234),
                         latest=dict(aa=OLD, bb=OLD), phases=["prepare","sync","describe","readback"])
        self.baseline = dict(run="5", schema=1, items={n:[v,1234] for n,v in targets.items()})
        self.reports = {"mirror-matrix.json": self.plan, "mirror-baseline.json": self.baseline}

    def test_only_successful_manual_description_preserves_image_evidence(self):
        manual = dict(self.run, id=6, updated_at="2026-10-02", event="workflow_dispatch")
        description = dict(run="6", event="workflow_dispatch", result="success", mode="describe",
                           promote=False, phases=["describe"], matrix=[{"scope": "aa"}])
        def load():
            with patch("dockerhub_history.api", return_value=dict(workflow_runs=[manual, self.run])), \
                    patch("dockerhub_history.receipt", side_effect=[{"mirror-matrix.json": description},
                                                                    deepcopy(self.reports)]):
                return previous("7")
        self.assertEqual(load(), dict(self.baseline, described=["aa"]))
        for change in (dict(promote=True), dict(mode="sync"), dict(phases=["sync", "describe"]),
                       dict(run="3"), dict(result="failure"), dict(matrix=[])):
            with patch.dict(description, change):
                self.assertIsNone(load())
        with patch.dict(manual, conclusion="failure"):
            self.assertEqual(set(load()["items"]), {"bb"})

    def test_new_baseline_binds_both_hashes_and_original_deep_timestamp(self):
        self.baseline["schema"] = 2
        for name, row in self.baseline["items"].items():
            row[0] = self.plan["targets"][name] = [row[0], "d"*64]
        self.plan.update(matrix=[dict(scope="aa", describe_only=True)], result="success",
                         carry=dict(bb=1234), describe_only=dict(aa=1234))
        def load():
            with patch("dockerhub_history.api", return_value=dict(workflow_runs=[self.run])), \
                    patch("dockerhub_history.receipt", return_value=deepcopy(self.reports)):
                return previous("6")
        self.assertEqual(load(), self.baseline)
        for change in (patch.dict(self.plan["describe_only"], aa=2000),
                       patch.dict(self.plan["targets"], aa=["a"*64, "b"*64])):
            with change:
                self.assertIsNone(load())
        self.plan["targets"]["aa"][1] = "bad digest"
        self.assertIsNone(load())

    def test_own_success_only_and_retry_failed_scope_even_after_reversion(self):
        def load(*newer):
            with patch("dockerhub_history.api", return_value=dict(workflow_runs=[*newer, self.run])), \
                    patch("dockerhub_history.receipt", side_effect=lambda r: deepcopy(
                        self.reports if r["id"] == 5 else {"mirror-matrix.json":dict(
                            self.plan, run="6", matrix=[{"scope":"aa"}])})):
                return previous("7")
        self.assertEqual(load(), self.baseline)
        failed = dict(self.run, id=6, updated_at="2026-10-02", conclusion="failure")
        self.assertEqual(set(load(failed)["items"]), {"bb"})
        with patch.dict(os.environ, GITHUB_RUN_ATTEMPT="2"):
            self.assertIsNone(load())
        for change in (patch.dict(self.run, head_repository=dict(full_name="other/repo")),
                       patch.dict(self.run, path="different"), patch.dict(self.plan, run="3"),
                       patch.dict(self.baseline, items={}), patch.dict(self.baseline, schema=2),
                       patch.dict(self.plan, result="success"), patch.dict(self.plan["carry"], aa=3333)):
            with change:
                self.assertIsNone(load())

    def test_check_archive_digest_run_and_attempt(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as bundle:
            for name, value in self.reports.items():
                bundle.writestr(name, json.dumps(value))
            bundle.writestr("../other", "not JSON")
        raw = data.getvalue()
        entry = dict(name="dockerhub-reconciliation-1", id=23, expired=False, size_in_bytes=len(raw),
                     workflow_run={"id":5}, digest="sha256:"+sha256(raw).hexdigest())
        def get():
            with patch("dockerhub_history.api", side_effect=[{"artifacts":[entry]}, raw]):
                return receipt(self.run)
        self.assertEqual(get(), self.reports)
        for delta in (dict(expired=True), dict(workflow_run={"id":4}), dict(digest="bad"),
                      dict(name="dockerhub-reconciliation-2")):
            with patch.dict(entry, delta):
                self.assertEqual(get(), {})

    def test_bootstrap_checks_old_full_receipt_against_current_render(self):
        app = package("aa", "aa")
        for r in app["versions"].values():
            r.update(license="MIT", trust={"status":"passed"}, smoke={"status":"passed"})
        doc = dict(schema_version="taffish.index/v1", organization="taffish", packages={"aa":app})
        policy = dict(origins={}, defer={}, latest_hold={})
        raw, rules = json.dumps(doc).encode(), json.dumps(policy).encode()
        env = dict(MODE="auto", DOCKERHUB_SCOPE="*", PARALLEL="8", LIMIT="0", INDEX_COMMIT="f"*40,
                   DOCKERHUB_AUTO_PREPARE="true", DOCKERHUB_AUTO_DESCRIBE="true", DOCKERHUB_FOLLOW_LATEST="true")
        plan = dict(make_plan(raw, rules, env), run="5", result="success", event="workflow_run")
        reports = {"mirror-matrix.json": plan}
        world = World(doc)
        for phase in ("prepare", "sync", "describe"):
            row = world.run(doc, phase, "aa", policy, promote=phase=="sync")
            row.update(promote=phase=="sync", **{k:plan[k] for k in ("commit","index_sha256","policy_sha256")})
            reports[f"mirror-{phase}.json"] = row
        with patch.dict(os.environ, env):
            reports["mirror-readback.json"] = readback(raw, rules, "aa", public_world(world))
        def load():
            with patch("dockerhub_history.api", return_value=dict(workflow_runs=[self.run])), \
                    patch("dockerhub_history.receipt", return_value=reports), \
                    patch.object(Path, "read_bytes", side_effect=[raw,rules]):
                return previous("6")
        self.assertEqual(set(load()["items"]), {"aa"})
        with patch("dockerhub_inventory.TAFFISH_PAPER", "new DOI"), self.assertRaises(ValueError):
            load()
        with patch.dict(plan, index_sha256="wrong"):
            self.assertIsNone(load())
