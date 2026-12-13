"""Offline publication checks. All mutations stay in temporary directories."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check-index-bundle.py"
NOW = "2026-12-10T10:10:10Z"
BEFORE = "2026-12-09T10:10:10Z"
ONE, TWO = "1.0-r1", "2.0-r1"


def put(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def dated(stamp):
    return "reports/" + stamp.replace("-", "_").replace(":", "_") + ".json"


def release(name, version, command):
    return dict(name=name, version=version.split("-r")[0], release=1, version_id=version,
                tag="v" + version, command={"name": command}, dependencies={}, container=None,
                source=dict(repository="org/" + name, ref="v" + version, commit="a" * 40))


class BundleTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "index"
        self.old = Path(folder.name) / "previous"
        self.versions = {ONE: release("tool", ONE, "taf-old"), TWO: release("tool", TWO, "taf-new")}
        self.flow = release("flow", ONE, "taf-flow")
        self.flow["dependencies"] = {"taf-old": ONE, "taf-new": [TWO]}
        self.packages = {
            "flow": dict(name="flow", latest=ONE, versions={ONE: self.flow}, command={"name": "taf-flow"}),
            "tool": dict(name="tool", latest=TWO, versions=self.versions, command={"name": "taf-new"}),
        }
        self.commands = {"taf-flow": dict(package="flow", version=ONE),
                         "taf-old": dict(package="tool", version=None),
                         "taf-new": dict(package="tool", version=TWO)}
        self.index = dict(schema_version="taffish.index/v1", organization="org", warnings=[],
                          packages=self.packages, commands=self.commands, repositories={
                              "org/" + name: dict(repository="org/" + name, packages=[name])
                              for name in self.packages})
        self.report = dict(schema_version="taffish.index.report/v1", organization="org",
                           failed=[], rejected=[], warnings=[], advisory_failed=[],
                           latest_advisory_failed=[], historical_advisory_failed=[],
                           policy=dict(generation="policy-2"))
        self.gate = dict(schema_version="taffish.index.gate-state/v1", policy_generation="policy-2",
                         observations=[], retry_tasks=[], results=[])
        self.channels = dict(schema_version="taffish.index/default-selection-v1", repositories={
            "org/tool": {"v" + ONE: "prerelease", "v" + TWO: "stable"},
            "org/flow": {"v" + ONE: "tag-only"}})
        self.write()

    def write(self, stamp=NOW):
        for doc in (self.index, self.report, self.gate, self.channels):
            doc["generated_at"] = stamp
        counts = {k: len(v) for k, v in self.report.items() if isinstance(v, list)}
        self.report["counts"] = counts
        self.index["counts"] = dict(counts, packages=len(self.packages), commands=len(self.commands),
                                    versions=sum(len(p["versions"]) for p in self.packages.values()),
                                    repositories=len(self.index["repositories"]))
        put(self.root / "index.json", self.index)
        put(self.root / "reports/latest.json", self.report)
        put(self.root / dated(stamp), self.report)
        put(self.root / "gate-state.json", self.gate)
        put(self.root / "default-selection.json", self.channels)
        for group in ("packages", "commands"):
            for key, value in self.index[group].items():
                put(self.root / group / (key + ".json"), value)

    def check(self, error=None, *args):
        cmd = [sys.executable, "-B", SCRIPT, self.root, *args]
        if self.old.exists():
            cmd.extend(["--previous", self.old])
        result = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(result.returncode, int(error is not None), result.stderr)
        if error is not None:
            self.assertIn(error, result.stderr)
            self.assertFalse(result.stdout)
        return result.stdout

    def snapshot(self):
        (self.root / dated(NOW)).unlink()
        self.write(BEFORE)
        self.root.rename(self.old)

    def test_renamed_command_null_and_pins(self):
        output = self.root.parent / "summary"
        output.write_text("previous step\n")
        text = self.check(None, "--summary", output)
        self.assertIn("2 pinned dependencies", text)
        self.assertEqual(output.read_text(), "previous step\n" + text)
        self.commands["taf-old"]["version"] = TWO
        self.write()
        self.check("wrong version for taf-old")

    def test_dynamic_aliases_and_cycles(self):
        self.flow["dependencies"] = {"taf-new": ["latest", "*"], "taf-old": None}
        self.write()
        self.check()
        self.flow["dependencies"]["taf-new"] = ONE
        self.write()
        self.check("missing dependency")
        self.flow["dependencies"]["taf-new"] = TWO
        self.versions[TWO]["dependencies"] = {"taf-flow": ONE}
        self.write()
        self.check("cycle")

    def test_command_can_name_its_own_package(self):
        self.packages["taf-flow"] = self.packages.pop("flow")
        self.index["repositories"]["org/flow"]["packages"] = ["taf-flow"]
        self.flow["name"] = self.packages["taf-flow"]["name"] = "taf-flow"
        self.commands["taf-flow"]["package"] = "taf-flow"
        (self.root / "packages/flow.json").unlink()
        self.write()
        self.check()

    def test_vendor_version_and_optional_v_prefix(self):
        prefixed = "v" + ONE
        del self.versions[ONE]
        self.versions[prefixed] = release("tool", prefixed, "taf-old")
        self.flow["dependencies"] = {"taf-old": prefixed, "taf-new": "v" + TWO}
        self.write()
        self.check()

    def test_previous_accepted_fallback_and_unaccepted_retry(self):
        self.versions[TWO]["container"] = {"image": "org/tool:2", "digest": "sha256:" + "a" * 64}
        self.report["failed"] = [dict(repository="org/tool", version_id=TWO, ref="v" + TWO)]
        self.gate["results"] = [dict(task_id="org/tool|" + TWO, backend="docker", status="failed",
                                     policy_generation="policy-1")]
        self.gate["retry_tasks"] = ["org/tool|" + TWO, "org/unaccepted|" + ONE]
        self.gate["observations"] = [
            dict(task_id="org/tool|" + TWO, source_commit="a" * 40),
            dict(task_id="org/unaccepted|" + ONE, source_commit="b" * 40, image_digest=None)]
        self.packages["tool"]["latest"] = self.commands["taf-new"]["version"] = None
        self.write()
        self.check()
        self.gate["observations"][0]["source_commit"] = "b" * 40
        self.write()
        self.check("observation commit mismatch")
        self.gate["observations"][0]["source_commit"] = "a" * 40
        self.packages["tool"]["latest"] = self.commands["taf-new"]["version"] = TWO
        for failure in (self.report["failed"][0], dict(task_id="org/tool|" + TWO),
                        dict(repository="org/tool", ref="v" + TWO)):
            self.report["failed"] = [failure]
            self.write()
            self.check("ineligible default")

    def test_identity_ledger_and_mutable_backend_cache(self):
        task = "org/new|" + TWO
        row = dict(task_id=task, source_commit="a" * 40, image_digest=None)
        accepted = dict(task_id="org/tool|" + TWO, source_commit="a" * 40)
        self.gate["observations"] = [row, accepted]
        self.gate["results"] = [dict(task_id=task, backend="docker", status="failed")]
        self.snapshot()
        self.write(BEFORE)
        row["image_digest"] = "sha256:" + "b" * 64
        self.gate["results"][0]["status"] = "passed"
        self.gate["results"].append(dict(task_id=task, backend="podman", status="failed"))
        self.write()
        self.check()
        self.gate["results"].append(self.gate["results"][0])
        self.write()
        self.check("duplicate gate-state results")
        self.gate["results"].pop()
        self.gate["observations"] = []
        self.write()
        self.check("lost observation")
        # An older result-derived observation lacks a ref. A rejection for
        # that task still cannot excuse losing the accepted release's ledger.
        self.report["rejected"] = [dict(repository="org/new", version_id=TWO,
                                        ref=None, reason="retired")]
        self.write()
        self.check("lost observation without matching rejection: org/tool|")
        self.gate["observations"] = [accepted]
        self.write()
        self.check()

    def test_disappearing_unaccepted_observation_needs_matching_ref(self):
        self.gate["observations"] = [dict(task_id="org/new|" + ONE,
                                          source_commit="a" * 40, source_ref="v" + ONE)]
        self.snapshot()
        self.write(BEFORE)
        self.gate["observations"] = []
        self.write()
        self.check("lost observation")
        self.report["rejected"] = [dict(repository="org/new", version_id=ONE,
                                        ref="v" + TWO, reason="retired")]
        self.write()
        self.check("lost observation")
        self.report["rejected"][0]["ref"] = "v" + ONE
        self.write()
        self.check()

    def test_accepted_digest_is_immutable(self):
        self.versions[ONE]["container"] = dict(image="org/tool:1", digest="sha256:" + "a" * 64)
        self.snapshot()
        self.write(BEFORE)
        self.versions[ONE]["container"]["digest"] = "sha256:" + "b" * 64
        self.write()
        self.check("changed container digest")

    def test_dangling_and_excluded_defaults(self):
        self.packages["tool"]["latest"] = "missing"
        self.write()
        self.check("dangling latest")
        self.packages["tool"]["latest"] = ONE
        self.packages["tool"]["command"]["name"] = "taf-old"
        self.write()
        self.check("inconsistent default")
        self.commands["taf-old"]["version"] = ONE
        self.write()
        self.check("ineligible default")

    def test_package_owner_and_recommended_command(self):
        self.packages["tool"]["command"]["name"] = "taf-old"
        self.write()
        self.check("package command")
        self.packages["tool"]["command"]["name"] = "taf-new"
        self.versions[ONE]["source"]["repository"] = "org/other"
        self.write()
        self.check("multiple repositories")

    def test_recoverable_cache_only_on_input(self):
        task = "org/unaccepted|" + ONE
        self.gate["observations"] = [dict(task_id=task, source_commit="a" * 40)]
        self.gate["results"] = "broken-cache"
        self.gate["retry_tasks"] = [None, task]
        self.write()
        self.check("invalid gate-state results", "--require-staged")
        self.check(None, "--require-staged", "--preflight")
        self.snapshot()
        self.gate.update(results=[], retry_tasks=[task])
        self.write(BEFORE)
        self.write()
        self.check(None, "--require-staged")
        self.gate["retry_tasks"] = [None, task]
        self.write()
        self.check("invalid gate-state retry_tasks", "--require-staged")
        self.gate.update(retry_tasks=[task], observations=[])
        self.write()
        self.check("lost observation", "--require-staged")

    def test_preflight_preserves_identity_checks(self):
        self.gate.update(results="broken-cache", observations="broken-ledger")
        self.write()
        self.check("invalid gate-state observations", "--require-staged", "--preflight")
        self.gate["observations"] = [dict(task_id="org/new|" + ONE, source_commit="b"*40, source_ref=3)]
        self.write()
        self.check("observation source_ref", "--require-staged", "--preflight")
        self.gate["observations"][0].update(source_ref=None, image=False)
        self.write()
        self.check("observation image", "--require-staged", "--preflight")
        self.gate["observations"] = []
        self.channels["repositories"]["org/tool"]["v" + ONE] = "typo"
        self.write()
        self.check("invalid release channel", "--require-staged", "--preflight")

    def test_staged_rejection_removes_state(self):
        task = "org/other|" + ONE
        self.report["rejected"] = [dict(repository="org/other", version_id=ONE,
                                        ref="v" + ONE, reason="retired")]
        for field, item in (("observations", dict(task_id=task, source_commit="a"*40)),
                            ("results", dict(task_id=task, backend="docker", status="passed")),
                            ("retry_tasks", task)):
            self.gate[field] = [item]
            self.write()
            self.check("rejected task remains", "--require-staged")
            self.gate[field] = []

    def test_platform_digest_history(self):
        digest = "sha256:" + "a" * 64
        container = dict(image="org/tool:1", digest=digest, platforms=["linux/amd64"],
                         platform_digests={"linux/amd64": digest})
        self.versions[ONE]["container"] = container
        self.snapshot()
        self.write(BEFORE)
        for platforms in ({}, {"linux/amd64": "sha256:" + "b" * 64}):
            container["platform_digests"] = platforms
            self.write()
            self.check("platform digest")
        container["platform_digests"] = {"linux/amd64": digest}
        self.versions[ONE]["meta"] = {"summary": "refresh allowed"}
        self.write()
        self.check()

    def test_previous_v2_evidence_cannot_be_downgraded(self):
        row = self.add_public_evidence()
        self.snapshot()
        self.write(BEFORE)
        row["smoke"] = dict(status="passed")
        row["trust"] = dict(policy="taffish.index/trust-v1", status="passed")
        self.write()
        self.check("lost v2 trust")

    def test_json_reader_and_shards(self):
        path = self.root / "commands/taf-old.json"
        for raw, reason in [(b'{"a":{"x":1,"\\u0078":2}}', "duplicate JSON key"),
                            (b'{"n":NaN}', "invalid JSON number"),
                            (b'{"msg":"\x1b"}', "control character"), (b'{"msg":"\xff"}', "utf-8"),
                            (b'{} {}', "Extra data")]:
            path.write_bytes(raw)
            self.check(reason)
        put(path, {})
        self.check("mismatched shard")
        path.unlink()
        self.check("missing or extra shards")
        self.write()
        put(self.root / "packages/stale.json", {})
        self.check("missing or extra shards")

    def test_generation_and_missing_state(self):
        for name in ("default-selection.json", "gate-state.json", dated(NOW)):
            (self.root / name).unlink()
            self.check(Path(name).name, "--require-staged")
            self.write()
        put(self.root / "gate-state.json", dict(self.gate, policy_generation="policy-1"))
        self.check("policy generation mismatch")
        put(self.root / "gate-state.json", dict(self.gate, generated_at=BEFORE))
        self.check("generation timestamp mismatch")

    def test_legacy_state_and_transition(self):
        (self.root / "default-selection.json").unlink()
        gate = self.gate.copy()
        del gate["retry_tasks"], gate["observations"]
        put(self.root / "gate-state.json", gate)
        self.check()
        self.check("observations", "--require-staged")
        del self.report["policy"]
        self.write()
        for name in ("default-selection.json", "gate-state.json"):
            (self.root / name).unlink()
        self.check()
        self.check("gate-state.json", "--require-staged")
        self.report["policy"] = dict(generation="policy-2")
        self.write()
        self.snapshot()
        self.write()
        (self.root / "default-selection.json").unlink()
        self.check("lost default-selection.json")

    def test_catalog_pointer_is_frozen_during_app_aggregation(self):
        base = "https://raw.githubusercontent.com/taffish/interface-catalog/"
        self.index["interface_catalog"] = {
            "manifest_url": base + "a" * 40 + "/releases/2026-12-09.1/snapshot.json"}
        self.snapshot()
        self.write(BEFORE)
        self.write()
        self.check()
        del self.index["interface_catalog"]
        self.write()
        self.check("changed the interface catalog pointer")

    def test_counts_and_report_partition(self):
        self.index["counts"]["versions"] = 2
        put(self.root / "index.json", self.index)
        self.check("counts.versions")
        self.report["advisory_failed"] = [dict(task_id="a")]
        self.report["historical_advisory_failed"] = [dict(task_id="b")]
        self.write()
        self.check("advisory partition")

    def test_history(self):
        self.snapshot()
        self.write()
        self.check("lost historical report")
        self.write(BEFORE)
        self.write()
        self.check()
        self.versions[ONE]["source"]["commit"] = "b" * 40
        self.write()
        self.check("changed release identity")

    def test_repository_case_change_and_transfer(self):
        self.snapshot()
        self.write(BEFORE)
        repos = self.index["repositories"]
        channels = self.channels["repositories"]
        source = self.flow["source"]
        for repo, error in (("Org/Flow", None), ("other/flow", "changed release identity")):
            previous = source["repository"]
            source["repository"] = repo
            repos[repo] = repos.pop(previous)
            repos[repo]["repository"] = repo
            channels[repo.lower()] = channels.pop(previous.lower())
            self.write()
            self.check(error, "--require-staged")

    def test_removal_requires_exact_rejection(self):
        self.snapshot()
        self.write(BEFORE)
        del self.versions[ONE], self.commands["taf-old"], self.flow["dependencies"]["taf-old"]
        (self.root / "commands/taf-old.json").unlink()
        self.write()
        self.check("without matching rejection")
        self.report["rejected"] = [dict(repository="org/tool", version_id=ONE, ref="v" + TWO,
                                        reason="obsolete release")]
        self.write()
        self.check("without matching rejection")
        self.report["rejected"][0]["ref"] = "v" + ONE
        self.write()
        self.check()

    def add_public_evidence(self):
        # Fixed digest from SBCL smoke-signature: Unicode, C0 controls, a
        # literal backslash followed by b, and a tab must round-trip exactly.
        row = self.versions[ONE]
        image = dict(image="org/tool:1", digest="sha256:" + "a" * 64,
                     platforms=["linux/amd64", "linux/arm64"],
                     platform_digests={"linux/amd64": "sha256:" + "b" * 64})
        identity = dict(checked_at=BEFORE, source_commit=row["source"]["commit"],
                        image_digest=image["digest"], platform="linux/amd64",
                        policy_generation="policy-1", provenance="taffish-index",
                        smoke_sha256="530912284b73ff7c4249a4158e9eb18fb53abcb848f8ed6a19df0882af9b6e0a")
        results = dict(docker=dict(identity, status="passed"),
                       podman=dict(identity, status="failed", failure_kind="smoke"),
                       apptainer=dict(identity, status="not_checked", failure_kind="infrastructure"))
        row.update(container=image, trust=dict(policy="taffish.index/trust-v2", status="passed",
                                               source="taffish-index", checked_at=NOW),
                   smoke=dict(timeout=60, exist=["tool"], test=["printf α\b\f\x1b\\b\t"],
                              backend="docker", backend_used="docker", checked_at=BEFORE,
                              status="passed", platform="linux/amd64", policy_generation="policy-1",
                              required_backends=["docker"], advisory_backends=["podman", "apptainer"],
                              backend_results=results))
        return row

    def test_public_v2_independent_of_internal_retry_and_legacy(self):
        row = self.add_public_evidence()
        task = "org/tool|" + ONE
        self.gate["retry_tasks"] = [task]
        self.gate["observations"] = [dict(task_id=task, source_commit=row["source"]["commit"],
                                          source_ref=row["tag"], image=row["container"]["image"],
                                          image_digest=row["container"]["digest"])]
        self.gate["results"] = [dict(row["smoke"]["backend_results"]["docker"], task_id=task,
                                     backend="docker", required=True, status="failed",
                                     failure_kind="smoke", checked_at=NOW)]
        self.report["failed"] = [dict(repository="org/tool", version_id=ONE, ref=row["tag"])]
        self.versions[TWO].update(container=dict(image="org/tool:2"), smoke=dict(status="passed"),
                                   trust=dict(policy="taffish.index/trust-v1", status="passed"))
        self.flow["trust"] = dict(policy="taffish.index/trust-v2", status="not_applicable",
                                  source="taffish-index", checked_at=NOW)
        self.write()
        self.check()

    def test_public_v2_required_and_summary(self):
        row = self.add_public_evidence()
        smoke = row["smoke"]
        for section, field, value, message in (
                (row["trust"], "policy", "taffish.index/trust-v1", "missing v2 trust"),
                (row["trust"], "status", "failed", "public trust"),
                (row["trust"], "source", "other", "public trust"),
                (row["trust"], "checked_at", "", "public trust"),
                (smoke, "status", "failed", "public smoke"),
                (smoke, "backend_used", "podman", "public smoke"),
                (smoke, "checked_at", NOW, "public smoke"),
                (smoke, "required_backends", [], "backend coverage"),
                (smoke, "advisory_backends", ["docker", "podman"], "backend coverage"),
                (smoke["backend_results"]["docker"], "status", "failed", "backend status"),
                (smoke["backend_results"]["docker"], "status", "not_checked", "backend status"),
                (smoke["backend_results"]["podman"], "status", "invalid", "backend status")):
            with self.subTest(field=field, value=value):
                old, section[field] = section[field], value
                self.write()
                self.check(message)
                section[field] = old

    def test_public_v2_identity_and_signature(self):
        smoke = self.add_public_evidence()["smoke"]
        for field, value in (("source_commit", "c" * 40), ("image_digest", "sha256:" + "c" * 64),
                             ("platform", "linux/arm64"), ("policy_generation", "policy-2"),
                             ("smoke_sha256", "d" * 64)):
            with self.subTest(field=field):
                backend = smoke["backend_results"]["podman"]
                old, backend[field] = backend[field], value
                self.write()
                self.check("public evidence identity mismatch for podman")
                backend[field] = old
        smoke["test"] = ["tool --help"]
        self.write()
        self.check("public evidence identity mismatch")

    def test_public_v2_platform_evidence(self):
        image = self.add_public_evidence()["container"]
        image["platform_digests"]["linux/amd64"] = "sha256:invalid"
        self.write()
        self.check("platform digests")
        image["platform_digests"] = {}
        image["platforms"] = ["linux/arm64"]
        self.write()
        self.check("platforms")
        image["platforms"].append("linux/amd64")
        image["digest"] = "sha256:short"
        self.write()
        self.check("public image or digest")


if __name__ == "__main__":
    unittest.main()
