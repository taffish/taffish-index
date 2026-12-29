"""Exercise public readback without credentials, Skopeo or network access."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import call, mock_open, patch

from test_dockerhub import World, tag
from test_dockerhub_inventory import NEW, OLD, package
from dockerhub import legacy_tag
from dockerhub_api import Hub, HubError
from dockerhub_readback import main, readback


def public_world(world):
    """Add missing public API fields in place; keep any captured fingerprints."""
    stamp = "2026-01-01T00:00:00Z"
    for i, (name, repo) in enumerate(world.repos.items(), 1):
        defaults = dict(namespace="taffish", name=name, status=1, repository_type="image",
                        date_registered=stamp, last_updated=stamp, last_modified=stamp)
        for key, value in defaults.items():
            repo.setdefault(key, value)
        rows = world.rows[name].values()
        owner = next((t["repository"] for t in rows if "repository" in t), i)
        for j, row in enumerate(rows, 1):
            row.setdefault("repository", owner)
            row.setdefault("id", i * 100000 + j)
            row.setdefault("tag_status", "active")
            row["tag_last_pushed"] = row.get("tag_last_pushed") or stamp
            row.setdefault("last_updated", row["tag_last_pushed"])
    return world


@patch.dict("os.environ", INDEX_COMMIT="a" * 40)
class ReadbackTests(unittest.TestCase):
    def setUp(self):
        self.sleep = self.enterContext(patch("dockerhub_readback.time.sleep"))
        apps = {"a_tool": package("a_tool", "a-tool"), "other": package("other", "other")}
        for app in apps.values():
            for row in app["versions"].values():
                row.update(license="MIT", trust={"status": "passed"}, smoke={"status": "passed"})
            app["versions"][NEW]["container"]["digest"] = "sha256:" + "4" * 64
        doc = dict(schema_version="taffish.index/v1", organization="taffish", packages=apps)
        pin = dict(digest="sha256:" + "5" * 64, platforms={"linux/amd64": "sha256:" + "6" * 64},
                   pushed="2025-02-01T03:00:00+08:00")
        policy = dict(origins={"a-tool": pin}, latest_hold={"a-tool": "Legacy runtime"}, defer={})
        self.backup = legacy_tag(pin["pushed"])
        self.index, self.policy = json.dumps(doc).encode(), json.dumps(policy).encode()
        self.world = World(doc, {"a-tool": {k: tag(k, **pin) for k in ("latest", "amd64", "v0")}})
        for phase in ("prepare", "sync", "describe"):
            result = self.world.run(doc, phase, policy=policy, promote=phase == "sync")
            self.assertNotIn("error", result["counts"])
        public_world(self.world)
        self.world.writes.clear()
        self.rows, self.repo = self.world.rows["a-tool"], self.world.repos["a-tool"]

    def report(self, scope="a-tool,other"):
        return readback(self.index, self.policy, scope, self.world)

    def test_full_receipt_and_repeat(self):
        report = self.report()
        self.assertEqual(report["errors"], {})
        self.assertEqual((report["repositories"], report["images"]), (2, 4))
        self.assertEqual(report["commit"], "a" * 40)
        self.assertEqual(report["index_sha256"], sha256(self.index).hexdigest())
        self.assertEqual(report["policy_sha256"], sha256(self.policy).hexdigest())
        result = report["records"]["a-tool"]
        self.assertEqual((result["latest"], result["recommendation"]), ("held", OLD))
        self.assertEqual(report["records"]["other"]["latest"], "aligned")
        self.assertEqual(result["legacy"], "legacy-20250131")
        self.assertEqual(result["extra"], ["amd64", "v0"])
        self.assertEqual(result["tags"].keys(), self.rows.keys())
        for key in ("description", "full_description"):
            self.assertEqual(result[key + "_sha256"], sha256(self.repo[key].encode()).hexdigest())
        self.assertEqual(self.report(), report)
        self.rows["v0"]["tag_last_pushed"] = "2026-01-02T00:00:00Z"
        self.assertNotEqual(self.report()["records"]["a-tool"]["tags"], result["tags"])
        self.assertFalse(self.world.writes)

    def test_incomplete_repository_does_not_hide_good_sibling(self):
        for change in (dict(name="wrong"), dict(namespace="wrong"), dict(is_private=True),
                       dict(immutable_tags_settings=dict(enabled=False, rules=[])),
                       dict(description="stale"), dict(full_description="stale")):
            with self.subTest(change=change), patch.dict(self.repo, change):
                result = self.report()
                self.assertEqual(set(result["errors"]), {"a-tool"})
                self.assertEqual(set(result["records"]), {"other"})
        for key in (OLD, NEW, self.backup, "latest"):
            with self.subTest(tag=key), patch.dict(self.rows):
                bad = deepcopy(self.rows.pop(key))
                self.assertIn("a-tool", self.report()["errors"])
                bad["images"][0]["digest"] = "sha256:" + "7" * 64
                self.rows[key] = bad
                self.assertIn("a-tool", self.report()["errors"])
        with patch.dict(self.rows["latest"], digest=self.rows[OLD]["digest"], images=self.rows[OLD]["images"]):
            self.assertIn("a-tool", self.report()["errors"])
        self.world.rows["other"]["latest"]["digest"] = self.rows[NEW]["digest"]
        self.assertIn("other", self.report()["errors"])

    def test_bounded_visibility_delay_and_no_transport_replay(self):
        with patch.object(self.world, "repo", side_effect=[None, self.repo]) as repo:
            self.assertFalse(self.report("a-tool")["errors"])
            self.assertEqual(repo.call_count, 2)
        self.sleep.reset_mock()
        with patch.object(self.world, "repo", return_value=None) as repo:
            self.assertIn("a-tool", self.report("a-tool")["errors"])
            self.assertEqual(repo.call_count, 3)
            self.assertEqual(self.sleep.call_args_list, [call(2), call(4)])
        with patch.object(self.world, "tags", side_effect=HubError("private text", status=429)) as tags:
            result = self.report("a-tool")
            self.assertTrue(result["errors"])
            self.assertNotIn("private text", json.dumps(result))
            tags.assert_called_once_with("a-tool")

    def test_stale_count_requires_independent_names_and_complete_fingerprints(self):
        hub = Hub()
        page = dict(count=1, results=list(self.rows.values()), next=None)
        with patch.object(hub, "repo", return_value=self.repo), \
                patch.object(hub, "_request", return_value=page), patch("dockerhub_api.Registry") as cls:
            names = cls.return_value.__enter__.return_value.public_tags
            names.return_value = set(self.rows)
            with self.assertLogs(level="WARNING"):
                self.assertFalse(readback(self.index, self.policy, "a-tool", hub)["errors"])
            names.return_value.remove("v0")
            self.assertIn("a-tool", readback(self.index, self.policy, "a-tool", hub)["errors"])
            page["count"] = len(self.rows)
            del self.rows["v0"]["tag_last_pushed"]
            self.assertIn("a-tool", readback(self.index, self.policy, "a-tool", hub)["errors"])

    def test_reject_invalid_scope_before_reads(self):
        with patch.object(self.world, "repo") as repo:
            for scope in ("", "*", "a-tool,unknown", "a-tool,a-tool", "a-tool,"):
                with self.assertRaises(ValueError):
                    self.report(scope)
            repo.assert_not_called()

    def test_cli_anonymous_failure_report(self):
        self.repo["full_description"] = "::warning::untrusted"
        argv = ["readback", "--scope", "a-tool,other", "--report", "receipt.json"]
        output = mock_open()
        with patch.object(sys, "argv", argv), patch("dockerhub_readback.ROOT") as root, \
                patch("dockerhub_readback.Hub", return_value=self.world) as hub, \
                patch.object(Path, "open", output), patch("builtins.print") as log:
            (root / "index").read_bytes.side_effect = [self.index, self.policy]
            self.assertEqual(main(), 1)
        hub.assert_called_once_with()
        output.assert_called_once_with("x", encoding="utf-8")
        raw = "".join(c.args[0] for c in output().write.call_args_list)
        self.assertEqual(set(json.loads(raw)["records"]), {"other"})
        self.assertNotIn("untrusted", raw + str(log.call_args_list))


if __name__ == "__main__":
    unittest.main()
