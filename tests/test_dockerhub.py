"""In-memory registries: run directly to rehearse a fixed snapshot, or via unittest."""
from contextlib import nullcontext
from copy import deepcopy
import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch
from test_dockerhub_inventory import package, NEW, OLD

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from dockerhub import Mirror, RULE, identity, image, legacy_tag, main, summary
from dockerhub_api import Hub, HubError
from dockerhub_inventory import inventory, repository
from dockerhub_registry import RegistryError

POLICY = json.loads((ROOT / "dockerhub.json").read_text())


def tag(name, digest, platforms, pushed=None):
    images = []
    for key, child in platforms.items():
        parts = key.split("/")
        images.append(dict(os=parts[0], architecture=parts[1], digest=child,
                           variant=parts[2] if len(parts) > 2 else None))
    return dict(name=name, digest=digest, images=images, tag_last_pushed=pushed)


class World:
    """Two content-addressed stores; Docker Hub metadata is separate from GHCR."""
    def __init__(self, doc, tags=None):
        self.repos, self.rows, self.store, self.writes = {}, {}, {}, []
        groups, errors = inventory(doc)
        assert not errors, errors
        for records in groups.values():
            for record in records.values():
                obj = image(record)
                self.store["ghcr.io", repository(record), obj["digest"]] = obj
        for name, rows in (tags or {}).items():
            self.create(name)
            for key, row in rows.items():
                self.rows[name][key] = deepcopy(row)
                if key == "latest":
                    self.store["docker.io", name, row["digest"]] = identity(row)
        self.writes.clear()

    def repo(self, name):
        return deepcopy(self.repos.get(name))

    def tag(self, name, key):
        return deepcopy(self.rows[name].get(key))

    def tags(self, name):
        return deepcopy(self.rows[name])

    def create(self, name):
        assert name not in self.repos
        self.repos[name] = dict(is_private=False, immutable_tags_settings=dict(enabled=False, rules=[".*"]))
        self.rows[name] = {}
        self.writes.append(("create", name))

    def verify_rule(self, name, regex):
        return [key for key in self.rows[name] if re.fullmatch(regex, key)]

    def lock(self, name, regex):
        self.repos[name]["immutable_tags_settings"] = dict(enabled=True, rules=[regex])
        self.writes.append(("lock", name))

    def describe(self, name, short, full):
        self.repos[name].update(description=short, full_description=full)
        self.writes.append(("describe", name))

    def inspect(self, origin, name, digest, platforms):
        if self.store.get((origin, name, digest)) != dict(digest=digest, platforms=platforms):
            raise RuntimeError("unavailable or wrong manifest")
        return 1024  # Synthetic size. This rehearsal does not measure registry bytes.

    def copy(self, origin, name, digest, key):
        rules = self.repos[name]["immutable_tags_settings"]
        assert rules == dict(enabled=True, rules=[RULE])
        assert key not in self.rows[name] or not re.fullmatch(RULE, key)
        obj = self.store[origin, name, digest]
        self.rows[name][key] = tag(key, **obj)
        self.store["docker.io", name, digest] = obj
        self.writes.append(("copy", name, key))

    def run(self, doc, mode="sync", scope="*", policy=POLICY, **opts):
        return Mirror(policy, mode, self, self, **opts).run(doc, scope)


def rehearse(doc, tags, limit):
    groups, errors = inventory(doc)
    assert not errors and limit > 0
    names = {repository(next(iter(records.values()))) for records in groups.values()}
    origins, holds = POLICY["origins"], POLICY["latest_hold"]
    assert set(origins) <= names and set(tags) & names == set(origins)
    targets = sum(map(len, groups.values()))
    world = World(doc, tags)
    counts = {}

    def run(label, mode="sync", **opts):
        result = world.run(doc, mode, **opts)
        assert not result["counts"].get("error"), [e for e in result["events"] if e["status"] == "error"][:5]
        counts[label] = result["counts"]
        return result["counts"]

    assert run("audit", "audit")["missing"] == targets and not world.writes
    assert run("prepare", "prepare")["prepared"] == len(names)
    for batch in range(1, targets + len(origins) + 2):
        step = run(f"batch-{batch}", limit=limit)
        assert step.get("copied", 0) + step.get("preserved", 0) <= limit
        assert all(world.rows[n].get("latest") == tags.get(n, {}).get("latest") for n in names)
        if not step.get("pending"):
            break
    for n, old in origins.items():
        saved = world.rows[n][legacy_tag(old["pushed"])]
        assert identity(saved) == identity(tags[n]["latest"])
    promoted = run("promote", promote=True, onboarding=True)
    assert promoted["same"] == targets and promoted["held"] == len(holds)
    descriptions = run("descriptions", "describe")
    assert descriptions["held"] == len(holds) and descriptions["current"] == len(names) - len(holds)
    writes = len(world.writes)
    run("repeat-prepare", "prepare")
    run("repeat-sync", promote=True)
    run("repeat-describe", "describe")
    run("repeat-audit", "audit")
    assert len(world.writes) == writes
    for name, rows in tags.items():
        for key, old in rows.items():
            if key != "latest" or name not in names or name in holds:
                assert world.rows[name][key] == old
        if name not in names:
            assert world.rows[name] == rows
            assert not any(op[1] == name for op in world.writes)
    for key, records in groups.items():
        name = repository(next(iter(records.values())))
        for version, record in records.items():
            assert identity(world.rows[name][version]) == image(record)
        latest = doc["packages"][key].get("latest")
        if not latest:
            continue
        if name not in holds:
            assert identity(world.rows[name]["latest"]) == image(records[latest])
        full = world.repos[name]["full_description"]
        record = records[latest]
        assert re.findall(r"^```sh\n([^\n]+)\n```$", full, re.M) == [
            f"docker pull {registry}taffish/{name}{pin}"
            for pin in (":" + latest, "@" + record["container"]["digest"])
            for registry in ("", "ghcr.io/")
        ], name
        assert f"https://taffish.github.io/en/apps/{key}/{latest}/" in full
        assert f"https://github.com/taffish/{name}/blob/{record['source']['commit']}/README.md" in full
        assert ("Compatibility notice" in full) == (name in holds)
        assert "The `latest` tag may change" in full and "Version notice" not in full
    return dict(repositories=len(names), versions=targets, platforms=sum(
        len(image(row)["platforms"]) for rows in groups.values() for row in rows.values()),
        old_repositories=len(tags), old_tags=sum(map(len, tags.values())),
        unmatched=sorted(set(tags)-names), batches=batch, repeated_writes=0, stages=counts)


class Reconciliation(unittest.TestCase):
    def setUp(self):
        self.name = "fixture"
        self.doc = dict(schema_version="taffish.index/v1", organization="taffish")
        self.app = package(self.name, self.name)
        for record in self.app["versions"].values():
            record.update(license="MIT", smoke={"status": "passed"}, trust={"status": "passed"})
        self.app["versions"][NEW]["container"]["digest"] = "sha256:" + "4"*64
        self.app["latest"] = NEW
        self.doc["packages"] = {self.name: self.app}
        self.latest = self.app["latest"]
        self.recommendation = image(self.app["versions"][self.latest])
        self.pin = dict(pushed="2025-01-01T12:00:00Z", digest="sha256:"+"a"*64,
                        platforms={"linux/amd64": "sha256:"+"b"*64})
        self.policy = dict(origins={self.name: self.pin}, latest_hold={}, defer={})
        self.backup = legacy_tag(self.pin["pushed"])
        self.world = World(self.doc, {self.name: {"latest": tag("latest", **self.pin)}})
        self.rows = self.world.rows[self.name]
        self.old = deepcopy(self.rows["latest"])
        self.run_phase("prepare")
        self.world.writes.clear()

    def run_phase(self, mode="sync", error=False, **opts):
        opts.setdefault("policy", self.policy)
        result = self.world.run(self.doc, mode, **opts)
        self.assertEqual(bool(result["counts"].get("error")), error, result["events"][:3])
        return result["counts"]

    def test_cli_requires_explicit_approval(self):
        for argv in (["sync"], ["prepare", "--apply"], ["plan", "--apply"], ["audit", "--promote"],
                     ["sync", "--apply", "--index", "other", "--scope", "*"],
                     ["prepare", "--apply", "--scope", "*", "--after", "previous.json"]):
            with patch.object(sys, "argv", ["mirror"] + argv), patch("sys.stderr"), \
                    patch("dockerhub.Hub") as hub, self.assertRaises(SystemExit):
                main()
            hub.assert_not_called()
        with patch.dict("os.environ", DOCKERHUB_SCOPE="fixture"), patch("dockerhub.Hub") as hub, \
                patch.object(sys, "argv", ["mirror", "sync", "--apply", "--scope", "*"]), \
                patch("sys.stderr"), self.assertRaises(SystemExit):
            main()
        hub.assert_not_called()

    def cli(self, mode, *, after=None, scope="*", reject=False, username=""):
        contents = {ROOT / "index/index.json": self.doc, ROOT / "dockerhub.json": self.policy}
        argv = ["mirror", mode, "--apply", "--scope", scope]
        if after is not None:
            contents[Path("previous.json")] = after
            argv += ["--after", "previous.json"]
        env = dict(DOCKERHUB_SCOPE="*", INDEX_COMMIT="a"*40, DOCKERHUB_ADMIN_TOKEN="admin",
                   DOCKERHUB_TOKEN="mirror", DOCKERHUB_DESCRIPTION_TOKEN="description")
        if username is not None:
            env["DOCKERHUB_USERNAME"] = username
        with patch.dict("os.environ", env), patch.object(sys, "argv", argv), \
                patch.object(Path, "read_bytes", lambda p: json.dumps(contents[p]).encode()), \
                patch("dockerhub.Registry", return_value=nullcontext(self.world)) as registry, \
                patch("dockerhub.Hub", return_value=self.world) as hub, \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            if reject:
                with self.assertRaisesRegex(ValueError, "preceding report"):
                    main()
                hub.assert_not_called()
                return
            self.assertEqual(main(), 0)
            result = json.loads(out.getvalue())
            if result["counts"] == {"pending": result["repositories"]}:
                hub.assert_not_called()
                registry.assert_not_called()
            else:
                login = username or "taffish"
                token = {"prepare": "admin", "sync": "mirror", "describe": "description"}[mode]
                hub.assert_called_once_with(username=login, token=token)
                if mode == "sync":
                    registry.assert_called_once_with(username=login, token=token)
                elif mode == "describe":
                    registry.assert_called_once_with()
                else:
                    registry.assert_not_called()
            return result

    def test_login_is_not_part_of_the_mirror_identity(self):
        with patch.dict("os.environ", {}, clear=True):
            for login in (None, "", "owner123"):
                with self.subTest(login=login):
                    prepare = self.cli("prepare", username=login)
                    sync = self.cli("sync", username=login, after=prepare)
                    report = self.cli("describe", username=login, after=sync)
                    self.assertNotIn("owner123", json.dumps([prepare, sync, report]))

    def test_bad_login_stops_before_authentication(self):
        for value in (" ", "user:pass", "owner/repo", "id@example.org", "user\n", "x"*31):
            env = dict(DOCKERHUB_SCOPE="*", DOCKERHUB_TOKEN="mock", DOCKERHUB_USERNAME=value)
            with self.subTest(value=value), patch.dict("os.environ", env, clear=True), \
                    patch.object(sys, "argv", ["mirror", "sync", "--apply", "--scope", "fixture"]), \
                    patch("dockerhub.Hub") as hub, patch("dockerhub.Registry") as registry, \
                    patch("sys.stderr", new_callable=io.StringIO) as err:
                with self.assertRaises(SystemExit):
                    main()
                self.assertIn("DOCKERHUB_USERNAME", err.getvalue())
                if value.strip():
                    self.assertNotIn(value, err.getvalue())
                hub.assert_not_called()
                registry.assert_not_called()

    def test_preview_ignores_writer_login(self):
        env = dict(DOCKERHUB_USERNAME="not:a:login", DOCKERHUB_TOKEN="mock", DOCKERHUB_ADMIN_TOKEN="mock")
        for mode in ("plan", "audit"):
            with self.subTest(mode=mode), patch.dict("os.environ", env, clear=True), \
                    patch.object(sys, "argv", ["mirror", mode]), patch("sys.stdout"), \
                    patch("dockerhub.Mirror.run", return_value={"counts": {}}), \
                    patch("dockerhub.Hub") as hub, patch("dockerhub.Registry") as registry:
                self.assertEqual(main(), 0)
                for client in (hub, registry):
                    if mode == "plan":
                        client.assert_not_called()
                    else:
                        client.assert_called_once_with()

    def test_after_rejects_unrelated_phase_snapshot_or_scope_before_login(self):
        prepare = self.cli("prepare")
        for field, value in (("mode", "sync"), ("commit", None), ("commit", "b"*40),
                             ("index_sha256", "a"*64), ("policy_sha256", "b"*64),
                             ("scope", ["other"]), ("repositories", 2)):
            with self.subTest(field=field):
                self.cli("sync", after={**prepare, field: value}, reject=True)
        self.assertFalse(self.world.writes)

    def test_after_blocks_only_incomplete_repository_without_reading_it(self):
        self.add_second_repository()
        prepare = self.cli("prepare")
        self.world.writes.clear()
        for status in ("pending", "error", None):
            previous = deepcopy(prepare)
            if status:
                previous["events"][0]["status"] = status
            else:
                previous["events"].pop(0)
            with self.subTest(status=status), patch.object(self.world, "repo", wraps=self.world.repo) as read:
                sync = self.cli("sync", after=previous, scope="second,fixture")
                self.assertEqual(sync["counts"]["pending"], 1)
                self.assertEqual(sync["events"][0]["repository"], self.name)
                read.assert_called_once_with("second")
                self.assertTrue(all(op[1] == "second" for op in self.world.writes))
        describe = self.cli("describe", after=sync)
        self.assertEqual(describe["counts"], {"pending": 1, "same": 2, "absent": 1, "updated": 1})
        self.assertEqual(self.world.writes[-1], ("describe", "second"))

    def test_after_requires_complete_unique_registry_evidence(self):
        sync = self.cli("sync", after=self.cli("prepare"))
        self.world.writes.clear()
        for tag in (self.backup, NEW, OLD, "latest"):
            row, = [e for e in sync["events"] if e["tag"] == tag]
            cases = [[e for e in sync["events"] if e != row], [*sync["events"], row]]
            if tag != "latest":
                cases += [[dict(e, **fault) if e == row else e for e in sync["events"]]
                          for fault in (dict(registry_verified=False), dict(platforms={}), dict(digest="bad"))]
            for events in cases:
                with self.subTest(tag=tag), patch.object(self.world, "repo") as read:
                    result = self.cli("describe", after=dict(sync, events=events))
                    self.assertEqual(result["counts"], {"pending": 1})
                    read.assert_not_called()
        self.assertFalse(self.world.writes)
        self.assertEqual(self.cli("describe", after=sync)["counts"]["updated"], 1)

    def test_same_job_reuses_complete_verification_only_and_rechecks_bindings(self):
        with patch.dict("os.environ", GITHUB_RUN_ID="77", GITHUB_RUN_ATTEMPT="1", GITHUB_JOB="reconcile"):
            sync = self.cli("sync", after=self.cli("prepare"))
            with patch.dict("os.environ", GITHUB_RUN_ATTEMPT="2"):
                self.cli("describe", after=sync, reject=True)
            with patch.object(self.world, "inspect", wraps=self.world.inspect) as inspect:
                self.assertEqual(self.cli("describe", after=sync)["counts"]["updated"], 1)
                inspect.assert_not_called()
                self.world.repos[self.name]["description"] = "different"
                self.assertEqual(self.cli("describe")["counts"]["updated"], 1)
                inspect.assert_called_once()

    def test_description_rechecks_references_before_writing(self):
        self.run_phase("prepare")
        self.run_phase("sync")
        self.world.writes.clear()
        with patch.object(self.world, "tag", return_value=None):
            self.run_phase("describe", error=True)
        self.assertFalse(self.world.writes)

    def test_after_accepts_held_current_and_deferred_sibling(self):
        self.policy["latest_hold"][self.name] = "Compatibility"
        self.policy["defer"][f"{self.name}:{OLD}"] = "Under review"
        for state in ("held", "current"):
            sync = self.cli("sync", after=self.cli("prepare"))
            self.assertEqual(sync["counts"][state], 1)
            self.assertEqual(self.cli("describe", after=sync)["counts"]["updated"], 1)
            if state == "held":
                self.policy["latest_hold"].clear()
                self.run_phase(promote=True)

    def add_second_repository(self):
        extra = self.doc["packages"]["second"] = package("second", "second")
        for record in extra["versions"].values():
            record.update(license="MIT", smoke={"status": "passed"}, trust={"status": "passed"})
        self.world = World(self.doc, {self.name: {"latest": self.old}})

    def test_auto_prepare_partial_and_failure_isolation(self):
        for name in ("extra", "third"):
            app = package(name, name)
            for rec in app["versions"].values():
                rec.update(license="MIT", smoke={"status": "passed"}, trust={"status": "passed"})
            self.doc["packages"][name] = app
        self.world = World(self.doc, {self.name: {"latest": self.old}})
        self.assertEqual(self.run_phase("prepare", limit=1)["pending"], 2)
        self.assertEqual(self.run_phase(preparing=True)["pending"], 2)
        self.assertIn(NEW, self.world.rows["extra"])
        self.run_phase("prepare")
        self.world.lock("extra", ".*")
        result = self.run_phase(error=True)
        self.assertEqual(result["error"], 1)
        self.assertEqual(result["copied"], 4)

    def test_new_recommendation_and_first_cutover_are_distinct(self):
        self.app["latest"] = OLD
        self.run_phase()
        self.run_phase(promote=True, onboarding=True)
        self.app["latest"] = NEW
        self.assertEqual(self.run_phase("audit")["stale"], 1)
        self.run_phase(promote=True, onboarding=True, error=True)
        self.assertEqual(self.run_phase(promote=True)["promoted"], 1)
        self.assertEqual(self.run_phase("audit")["current"], 1)
        self.assertEqual(sum(k.startswith("legacy-") for k in self.rows), 1)

    def test_no_writes_when_all_gates_defer(self):
        self.app["versions"][OLD]["trust"]["status"] = "failed"
        self.app["versions"][NEW]["license"] = True
        self.assertEqual(self.run_phase(promote=True)["deferred"], 2)
        self.assertEqual(self.world.writes, [])

    def test_conflicting_existing_version_never_replaced(self):
        self.rows[NEW] = tag(NEW, **self.pin)
        self.run_phase(promote=True, error=True)
        self.assertEqual(identity(self.rows[NEW]), identity(self.old))
        self.assertEqual(self.rows["latest"], self.old)

    def test_inconclusive_read_stops_a_replay(self):
        with patch.object(self.world, "copy") as copy, patch("dockerhub.time.sleep"):
            self.run_phase(error=True)
            self.assertEqual(copy.call_count, 1)
        self.assertNotIn(self.backup, self.rows)

    def test_server_ignored_rule(self):
        self.world.repos[self.name]["immutable_tags_settings"] = dict(enabled=False, rules=[])
        with patch.object(self.world, "lock"), patch("dockerhub.time.sleep"):
            self.run_phase("prepare", error=True)
        self.run_phase(error=True)
        self.assertFalse(self.world.writes)

    def test_rule_and_preview(self):
        for key in ["2.3-r1", "v2.1_beta-r14", "legacy-20251231", "arm64", "amd64", "3.4"]:
            self.assertRegex(key, RULE)
        for key in ["latest", "legacy-111", "other", "tag-r2-new"]:
            self.assertNotRegex(key, RULE)
        self.assertEqual(legacy_tag("2024-01-02T02:00:00+08:00"), "legacy-20240101")
        self.run_phase("plan")
        self.run_phase("audit")
        self.assertEqual(self.world.writes, [])

    def test_first_backup_even_with_identical_tag_and_promotion_enabled(self):
        self.rows["amd64"] = self.old
        self.assertEqual(self.run_phase(promote=True)["preserved"], 1)
        self.assertEqual(self.rows["latest"], self.old)
        self.assertEqual(self.run_phase(promote=True)["promoted"], 1)
        self.assertEqual(self.rows["amd64"], self.old)
        self.assertEqual(identity(self.rows[self.backup]), identity(self.old))

    def test_refuse_conflict_or_missing_lock(self):
        before = deepcopy(self.rows)
        for settings in (None, dict(enabled=True, rules=[".*"]), dict(enabled=False, rules=[".*"])):
            self.world.repos[self.name]["immutable_tags_settings"] = settings
            self.run_phase(error=True)
            self.assertEqual(self.rows, before)
        with patch.object(self.world, "verify_rule", return_value=["latest"]):
            self.run_phase("prepare", error=True)
        self.assertFalse(self.world.writes)

    def test_unknown_before_adoption(self):
        self.world.repos[self.name]["immutable_tags_settings"] = dict(enabled=False, rules=[])
        self.rows["latest"] = self.rows[self.latest] = tag(self.latest, **self.recommendation)
        self.run_phase("prepare", policy=dict(origins={}, latest_hold={}, defer={}), error=True)
        self.assertFalse(self.world.writes)

    def test_old_date_and_conflict(self):
        self.rows["latest"]["tag_last_pushed"] = None
        self.run_phase(error=True)
        self.rows["latest"] = self.old
        self.rows[self.backup] = tag(self.backup, **self.recommendation)
        self.run_phase(error=True)
        self.assertFalse(self.world.writes)

    def test_impossible_switch(self):
        self.run_phase()
        self.rows[self.latest]["images"].pop()
        self.run_phase(promote=True, error=True)
        self.assertEqual(self.rows["latest"], self.old)
        self.assertNotIn("description", self.world.repos[self.name])

    def test_unavailable_source_and_resume(self):
        location = ("ghcr.io", self.name, self.recommendation["digest"])
        missing = self.world.store.pop(location)
        counts = self.run_phase(error=True)
        self.assertGreater(counts["copied"], 0)
        self.assertNotIn(self.latest, self.rows)
        self.world.store[location] = missing
        self.assertEqual(self.run_phase()["copied"], 1)

    def test_failed_copy_verification_must_pass_on_replay(self):
        inspect = self.world.inspect
        location = ("docker.io", self.name, self.recommendation["digest"])

        def unavailable(origin, name, digest, platforms):
            if (origin, name, digest) == location:
                raise RegistryError("inspect", status=429, retry_after=9)
            return inspect(origin, name, digest, platforms)

        with patch.object(self.world, "inspect", unavailable):
            self.run_phase(promote=True, error=True)
            self.assertEqual(identity(self.rows[NEW]), self.recommendation)
            self.world.writes.clear()
            retry = self.world.run(self.doc, policy=self.policy, promote=True)
            failed, = [row for row in retry["events"] if row["status"] == "error"]
            self.assertEqual((failed["tag"], failed["kind"], failed["http_status"],
                              failed["retryable"], failed["retry_after"]),
                             (NEW, "rate-limit", 429, True, 9))
            self.assertEqual(retry["counts"]["same"], 1)
            self.assertEqual(self.world.writes, [])
        self.assertEqual(self.run_phase(promote=True)["promoted"], 1)
        self.assertEqual(self.world.writes, [("copy", self.name, "latest")])

    def test_success_cache_scoped_to_this_run_and_exact_platforms(self):
        mirror = Mirror(self.policy, "sync", self.world, self.world, promote=True)
        for state in ("staged", "promoted", "current"):
            with patch.object(self.world, "inspect", wraps=self.world.inspect) as inspect:
                result = mirror.run(self.doc)
            self.assertEqual(result["counts"][state], 1)
            checks = [c for c in inspect.call_args_list if c.args[0] == "docker.io"]
            self.assertEqual(len(checks), 3)  # Only two releases and the original.
            self.assertEqual([row["registry_verified"] for row in result["events"]
                              if row["status"] != "staged"], [True] * (3 + (state != "staged")))
        self.app["versions"][OLD]["container"]["digest"] = self.recommendation["digest"]
        self.rows[OLD]["digest"] = self.recommendation["digest"]
        self.rows[OLD]["images"][0]["digest"] = self.pin["digest"]
        self.app["versions"][OLD]["container"]["platform_digests"]["linux/amd64"] = self.pin["digest"]
        self.assertEqual(mirror.run(self.doc)["counts"]["error"], 1)

    def test_broken_nondefault_platform_stops_only_its_own_alias(self):
        self.add_second_repository()
        self.run_phase("prepare")
        self.run_phase()
        self.world.writes.clear()
        key = ("docker.io", self.name, self.world.rows[self.name][OLD]["digest"])
        broken = deepcopy(self.world.store[key])
        del broken["platforms"]["linux/arm64"]
        self.world.store[key] = broken
        counts = self.run_phase(promote=True, error=True)
        self.assertEqual(counts["error"], 1)
        self.assertEqual(self.world.writes, [("copy", "second", "latest")])

    def test_invalid_inventory_sibling_blocks_promotion(self):
        self.run_phase()
        self.app["versions"][OLD]["container"]["digest"] = None
        self.world.writes.clear()
        self.run_phase(promote=True, error=True)
        self.assertFalse(self.world.writes)

    def test_legacy_and_held_must_have_readable_content(self):
        self.policy["latest_hold"][self.name] = "Keep original"
        result = self.world.run(self.doc, policy=self.policy, promote=True)
        held, = [row for row in result["events"] if row["status"] == "held"]
        self.assertTrue(held["registry_verified"])
        self.world.store.pop(("docker.io", self.name, self.pin["digest"]))
        self.world.writes.clear()
        self.assertNotIn("held", self.run_phase(promote=True, error=True))
        self.policy["latest_hold"].clear()
        self.assertNotIn("retained", self.run_phase(promote=True, error=True))
        self.assertFalse(self.world.writes)

    def test_no_recommendation_or_deferred(self):
        self.app["latest"] = None
        self.assertEqual(self.run_phase(promote=True)["copied"], len(self.app["versions"]))
        self.app["latest"] = self.latest
        policy = deepcopy(self.policy)
        policy["defer"][f"{self.name}:{self.latest}"] = "redistribution review"
        self.assertEqual(self.run_phase(promote=True, policy=policy)["deferred"], 1)
        self.assertEqual(self.rows["latest"], self.old)
        self.run_phase("describe", policy=policy)
        self.assertNotIn("description", self.world.repos[self.name])

    def test_unexpected_latest_before_copy(self):
        self.run_phase()
        replacement = tag("latest", "sha256:" + "f"*64, self.pin["platforms"])
        with patch.object(self.world, "tag", side_effect=lambda n, t: replacement if t == "latest" else self.rows[t]):
            self.run_phase(promote=True, error=True)
        self.assertEqual(self.rows["latest"], self.old)

    def test_hold_and_release(self):
        policy = deepcopy(self.policy)
        policy["latest_hold"][self.name] = "Awaiting migration"
        self.run_phase()
        self.assertEqual(self.run_phase(promote=True, policy=policy)["held"], 1)
        self.rows["latest"] = self.rows[self.latest]
        self.run_phase(promote=True, policy=policy, error=True)
        self.rows["latest"] = self.old
        self.assertEqual(self.run_phase(promote=True, onboarding=True)["promoted"], 1)

    def test_lost_response_and_retriable_failure(self):
        copy, calls = self.world.copy, []

        def uncertain(origin, name, digest, key):
            calls.append(key)
            if len(calls) == 1:
                raise RegistryError("offline", kind="transport")
            copy(origin, name, digest, key)
            raise RuntimeError("response lost")

        with patch("dockerhub.time.sleep"), patch.object(self.world, "copy", uncertain):
            self.run_phase()
        self.assertEqual(calls.count(self.backup), 2)
        self.assertEqual(calls.count(self.latest), 1)

    def test_transient_write_waits_and_checks_target_again_before_retry(self):
        # The first copy becomes visible during backoff, after stale API reads.
        original = self.world.copy

        def wait(seconds):
            if seconds == 17:
                original("docker.io", self.name, self.pin["digest"], self.backup)

        failure = RegistryError("copy", status=429, retry_after=15)
        with patch("dockerhub.time.sleep", wait), patch("dockerhub.retry_delay", return_value=17) as delay, \
                patch.object(self.world, "copy", side_effect=failure) as copy:
            self.assertEqual(self.run_phase(limit=1)["preserved"], 1)
            self.assertEqual(copy.call_count, 1)
            delay.assert_called_once_with(0, 15)

    def test_unclassified_or_permanent_failures_never_replayed(self):
        for exc in (RuntimeError("unknown"), RegistryError("copy", status=403),
                    RegistryError("copy", status=429, retry_after=180)):
            with self.subTest(exc=exc), patch("dockerhub.time.sleep"), \
                    patch.object(self.world, "copy", side_effect=exc) as copy:
                self.run_phase(error=True)
                self.assertEqual(copy.call_count, 1)

    def test_transient_copy_retries_are_bounded_and_retain_category(self):
        failure = RegistryError("copy", status=503)
        with patch("dockerhub.time.sleep"), patch.object(self.world, "copy", side_effect=failure) as copy:
            report = self.world.run(self.doc, policy=self.policy)
            self.assertEqual(copy.call_count, 3)
            self.assertEqual(report["events"][-1]["kind"], "server")
            self.assertEqual(report["events"][-1]["http_status"], 503)

    def test_changed_or_unreadable_target_after_timeout_stops_replay(self):
        def changed(*unused):
            self.rows[self.backup] = tag(self.backup, **self.recommendation)
            raise RegistryError("copy", kind="timeout")

        with patch("dockerhub.time.sleep"), patch.object(self.world, "copy", side_effect=changed) as copy:
            self.run_phase(error=True)
            self.assertEqual(copy.call_count, 1)
        del self.rows[self.backup]
        with patch.object(self.world, "tag", side_effect=[self.old, None, HubError("read", status=503)]), \
                patch.object(self.world, "copy", side_effect=RegistryError("copy", kind="timeout")) as copy:
            result = self.world.run(self.doc, policy=self.policy)
            self.assertEqual(result["events"][-1]["http_status"], 503)
            self.assertEqual(copy.call_count, 1)

    def test_metadata_retries_only_when_unchanged_and_unconfirmed(self):
        self.run_phase()
        describe = self.world.describe
        attempts = []

        def uncertain(*args):
            attempts.append(args)
            if len(attempts) == 1:
                raise HubError("description", status=429, retry_after=8)
            describe(*args)
            raise HubError("description", kind="timeout")

        with patch("dockerhub.time.sleep"), patch("dockerhub.retry_delay", return_value=8) as delay, \
                patch.object(self.world, "describe", uncertain):
            self.assertEqual(self.run_phase("describe")["updated"], 1)
            self.assertEqual(len(attempts), 2)
            delay.assert_called_once_with(0, 8)

        def conflict(*args):
            self.world.repos[self.name]["description"] = "Independent change"
            raise HubError("description", status=503)

        self.app["versions"][NEW]["meta"] = {"summary": "A revision"}
        with patch.object(self.world, "describe", side_effect=conflict) as write:
            self.run_phase("describe", error=True)
            self.assertEqual(write.call_count, 1)

    def test_stale_count_replay_does_not_recopy_or_move_tags(self):
        self.run_phase()
        self.world.writes.clear()
        before = deepcopy(self.rows)
        hub = Hub()
        page = dict(count=2, results=list(self.rows.values()), next=None)
        with patch.object(self.world, "tags", hub.tags), patch.object(hub, "_request", return_value=page), \
                patch("dockerhub_api.Registry.public_tags", return_value=set(self.rows)) as names, \
                patch("dockerhub_api.time.sleep"), self.assertLogs(level="WARNING"):
            self.assertEqual(self.run_phase("describe")["updated"], 1)
            self.assertEqual(self.run_phase()["same"], len(self.app["versions"]))
            self.assertEqual(self.run_phase("describe")["unchanged"], 1)
            names.return_value = set(self.rows) - {self.backup}
            self.run_phase(error=True)
            self.run_phase("describe", error=True)
            names.return_value = set(self.rows)
            page["results"] = [dict(row, digest=self.pin["digest"]) if row["name"] == self.latest
                               else row for row in self.rows.values()]
            self.run_phase(error=True)
        self.assertEqual(self.world.writes, [("describe", self.name)])
        self.assertEqual(self.rows, before)
        self.assertEqual(self.rows["latest"], self.old)

    def test_notice_tracks_actual_alias_and_preserves_legacy(self):
        self.run_phase()
        self.assertEqual(self.run_phase("describe")["stale"], 1)
        repo = self.world.repos[self.name]
        before = repo["full_description"]
        self.assertIn("**Version notice:**", before)
        self.assertEqual(self.run_phase("describe")["unchanged"], 1)
        self.world.writes.clear()
        self.run_phase(promote=True, onboarding=True)
        self.assertEqual(self.run_phase("describe")["updated"], 1)
        self.assertEqual(repo["full_description"], re.sub(r"> \*\*Version notice:.*\n\n", "", before))
        self.assertIn("The `latest` tag may change", repo["full_description"])
        self.assertEqual(identity(self.rows[self.backup]), identity(self.old))
        self.run_phase(promote=True, onboarding=True)
        self.assertEqual(self.run_phase("describe")["unchanged"], 1)
        self.assertEqual(self.world.writes, [("copy", self.name, "latest"), ("describe", self.name)])

    def test_batch_summary_and_no_alias_notice(self):
        world = World(self.doc)
        policy = dict(origins={}, latest_hold={}, defer={})
        def phase(mode, **opts):
            return summary(world.run(self.doc, mode, policy=policy, **opts))

        self.assertIn("Repositories ready | 1/1", phase("prepare"))
        limited = phase("sync", promote=True, limit=1)
        self.assertIn("Versions synchronized | 1/2", limited)
        self.assertIn("Latest aligned | 0/1", limited)
        self.assertIn("Pending | 2", limited)
        self.assertIn("Descriptions current | Not checked", limited)
        overview = phase("describe")
        self.assertIn("Descriptions current | 1/1", overview)
        self.assertIn("Missing | 1", overview)
        self.assertIn("Latest staged / different / absent | 1", overview)
        self.assertIn("no `latest` tag", world.repos[self.name]["full_description"])
        self.assertIn("Latest aligned | 1/1", phase("sync", promote=True))
        self.assertIn("Versions synchronized | 2/2", phase("describe"))
        self.assertNotIn("Version notice", world.repos[self.name]["full_description"])
        self.app["latest"] = None
        self.assertIn("Descriptions current | 0/1", phase("describe"))
        world.rows[self.name][OLD]["digest"] = self.pin["digest"]
        self.assertIn("Errors | 1", phase("describe"))

    def test_overview_only_change_writes_once_without_retagging(self):
        self.run_phase()
        self.run_phase("describe")
        repo = self.world.repos[self.name]
        short = repo["description"]
        repo["full_description"] = "Previous overview without the TAFFISH reference."
        before = deepcopy(self.rows)
        self.world.writes.clear()
        self.assertEqual(self.run_phase("describe")["updated"], 1)
        self.assertEqual(repo["description"], short)
        self.assertIn("## Citing TAFFISH", repo["full_description"])
        self.assertEqual(self.run_phase("describe")["unchanged"], 1)
        self.assertEqual(self.world.writes, [("describe", self.name)])
        self.assertEqual(self.rows, before)
        self.assertEqual(self.rows["latest"], self.old)

    def test_description_only_after_delivery_and_changed_metadata(self):
        self.assertEqual(self.run_phase("describe")["pending"], 1)
        self.run_phase()
        self.assertEqual(self.run_phase("describe")["updated"], 1)
        self.world.writes.clear()
        self.app["versions"][self.latest]["meta"] = {"summary": "A revised summary."}
        self.assertEqual(self.run_phase("describe")["updated"], 1)
        self.assertEqual(self.world.writes, [("describe", self.name)])
        self.world.store.pop(("docker.io", self.name, self.recommendation["digest"]))
        self.assertEqual(self.run_phase("describe")["unchanged"], 1)
        self.app["versions"][self.latest]["meta"] = {"summary": "Yet another summary."}
        self.run_phase("describe", error=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", required=True, type=Path)
    parser.add_argument("--tags", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    raw = args.index.read_bytes()
    saved = {p.name.removesuffix(".tags.json"): {t["name"]: t for t in json.loads(p.read_bytes())["results"]}
             for p in args.tags.glob("*.tags.json")}
    result = rehearse(json.loads(raw), saved, args.limit)
    result["sha256"] = hashlib.sha256(raw).hexdigest()
    if args.report:
        with args.report.open("x") as handle:
            json.dump(result, handle, indent=2)
    print(json.dumps(result, indent=2))
