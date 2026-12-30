"""Offline README extraction, real Git history, and projection into a frozen plan."""
from contextlib import redirect_stderr
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

scripts = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(scripts))
import interface_state as state
import readme
import readme_source
from interfaces import digest, identity, key

scan_bundles = runpy.run_path(str(scripts / "check-interface-catalog.py"))["scan_bundles"]
VERSION = "1.0-r1"
REPO = "https://github.com/taffish/demo"
BODY = """**Tool 1.0** includes `demo`.

| Task | Command |
| --- | --- |
| Offline | `demo-run` |

- See the [list](docs/list.tsv).
- Other files require a download."""


def row(commit="a" * 40, version=VERSION):
    return dict(name="demo", kind="tool", version_id=version, repository_url=REPO,
                repository_slug="taffish/demo", command={"name": "taf-demo"},
                source=dict(repository="taffish/demo", commit=commit))


def markdown(body=BODY, version=VERSION):
    return (f"# Demo\n\n**TAFFISH Tool** · `demo` · `{version}` · [Upstream](https://example.org/)\n\n"
            f"## What's Included\n\n{body}\n\n## Installation\n\nInstall here.\n")


def index(*records):
    return {"generated_at": "2026-12-30T00:00:00Z", "packages": {
        "demo": {"versions": {r["version_id"]: deepcopy(r) for r in records}}}}


class Section(unittest.TestCase):
    def test_shared_format_and_relative_paths(self):
        r = row()
        self.assertIsNone(readme.extract("# Demo\n", r))
        self.assertIsNone(readme.validate(r))
        paths = []
        output = readme.extract(markdown().replace("\n", "\r\n"), r, on_link=paths.append)
        self.assertEqual(paths, ["docs/list.tsv"])
        self.assertEqual(output, BODY.replace("(docs/", f"({REPO}/blob/{'a'*40}/docs/"))
        r["readme"] = {"commit": "b" * 40, "included": output}
        self.assertEqual(readme.validate(r), output)
        for value in [None, {}, dict(r["readme"], commit="main"), dict(r["readme"], path="x"),
                      dict(r["readme"], included=BODY), dict(r["readme"], included=" "),
                      dict(r["readme"], included=output.replace("a"*40, "b"*40))]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                readme.validate(dict(r, readme=value))

    def test_no_hidden_duplicate_or_wrong_version(self):
        for text in [markdown() + markdown(), markdown(version="2-r1"),
                     markdown().replace("`demo` ·", "`other` ·"), "<details>\n" + markdown(),
                     "```md\n" + markdown() + "```", markdown().replace("## Installation", "## Other")]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                readme.extract(text, row())
        with self.assertRaises(ValueError):
            readme.extract(markdown(), dict(row(), kind="flow"))

    def test_bad_markdown_and_byte_limit(self):
        for body in ["", "   ", "<b>test</b>", "![alt](x)", "### note", "[a](../b)", "[x](/abs)",
                     "[x](a//b)", "[x](data:x)", "[x](https://example.org/)", "[a\\b](f)",
                     "- - nested", "- # heading", "_italic_", "~~strike~~", "| H | X |\n| --- |\n| x |",
                     "```sh\nrun\n```", "a\x00b", "大" * 4097, "a"*12261+" [list](a)"]:
            with self.subTest(body=body[:30]), self.assertRaises(ValueError):
                readme.extract(markdown(body), row())


class GitHistory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "uploadpack.allowFilter", "true")
        (self.repo / "docs").mkdir()
        (self.repo / "docs/list.tsv").write_text("demo\n")
        self.record = row(self.commit("# Previous"))
        self.token = state.fingerprint(identity(self.record))

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", *args], cwd=self.repo).decode().strip()

    def commit(self, text):
        (self.repo / "README.md").write_text(text)
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def scan(self, old=None, rows=None, fail=(), retry=()):
        def fetch(ref, limit):
            if ref in fail:
                raise TimeoutError()
            return (self.git("show", ref + ":README.md") + "\n").encode()
        # Use the production URL for identity checks, but allow only our local Git fixture.
        with redirect_stderr(StringIO()), patch.dict(os.environ, {
            "GIT_ALLOW_PROTOCOL": "file", "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{self.repo.as_uri()}.insteadOf", "GIT_CONFIG_VALUE_0": REPO,
        }):
            return readme_source.scan(
                rows or [self.record], old or index(self.record), fetch, lambda repo, ref, path: ref,
                retry=retry)

    def test_reviewed_child_preserves_release_links_and_later_checks(self):
        release = self.record["source"]["commit"]
        path = self.repo / "docs/extra.tsv"
        path.write_text("added after release")
        child = self.commit("# Previous")
        tip = self.commit(markdown())
        self.assertEqual(self.scan(), {})
        with patch.dict(readme_source.REVIEWED_EDGES, {("demo", VERSION): (release, child)}):
            changes = self.scan()
            self.assertEqual(changes[self.token]["commit"], tip)
            self.assertIn(f"/blob/{release}/docs/list.tsv", changes[self.token]["included"])
            previous = index(self.record)
            state.project_readmes(previous, index(self.record), changes)
            self.commit(markdown("[extra](docs/extra.tsv)"))
            self.assertEqual(self.scan(), {})
            self.assertEqual(self.scan(previous), {})
            path.write_text("edited again")
            self.commit("intermediate")
            path.write_text("added after release")
            self.commit(markdown("Updated."))
            self.assertEqual(self.scan(), {})
            self.assertEqual(self.scan(previous), {})

    def test_review_requires_exact_identity_and_commit_pair(self):
        release = self.record["source"]["commit"]
        (self.repo / "taffish.toml").write_text("metadata")
        child = self.commit("# Previous")
        sibling = self.git("commit-tree", "HEAD^{tree}", "-p", release, "-m", "same tree")
        self.commit(markdown())
        with patch.dict(readme_source.REVIEWED_EDGES, {("demo", VERSION): (release, sibling)}):
            self.assertEqual(self.scan(), {})
            self.assertIsNone(readme_source.reviewed_child(REPO + "-fork", self.record))
            for changed in (row("b"*40), row(release, "1.0-r2"), dict(self.record, kind="flow"),
                            dict(self.record, repository_slug="taffish/other"),
                            dict(self.record, command={"name": "taf-other"})):
                self.assertIsNone(readme_source.reviewed_child(REPO, changed))
        with patch.dict(readme_source.REVIEWED_EDGES, {("demo", VERSION): (sibling, child)}):
            self.assertEqual(self.scan(), {})

    def test_reviewed_edge_cannot_change_readme_or_merge(self):
        release = self.record["source"]["commit"]
        (self.repo / "taffish.toml").write_text("metadata")
        changed = self.commit(markdown())
        with patch.dict(readme_source.REVIEWED_EDGES, {("demo", VERSION): (release, changed)}):
            self.assertEqual(self.scan(), {})
        self.commit("# Previous")
        merge = self.git("commit-tree", "HEAD^{tree}", "-p", release, "-p", changed, "-m", "merge")
        self.git("update-ref", "refs/heads/main", merge)
        self.commit(markdown())
        with patch.dict(readme_source.REVIEWED_EDGES, {("demo", VERSION): (release, merge)}):
            self.assertEqual(self.scan(), {})

    def test_reviewed_edge_cannot_change_readme_mode(self):
        release = self.record["source"]["commit"]
        (self.repo / "README.md").chmod(0o755)
        child = self.commit("# Previous")
        self.commit(markdown())
        with patch.dict(readme_source.REVIEWED_EDGES, {("demo", VERSION): (release, child)}):
            self.assertEqual(self.scan(), {})

    def test_readme_only_and_unchanged(self):
        self.commit("# Docs")
        tip = self.commit(markdown())
        changes = self.scan()
        previous = index(self.record)
        state.project_readmes(previous, index(self.record), changes)
        self.assertEqual(changes[self.token]["commit"], tip)
        self.assertEqual(changes[self.token]["included"], readme.extract(markdown(), self.record))
        self.assertEqual(self.scan(previous), {})
        self.assertEqual(self.scan(previous, fail=["main"]), {})
        self.commit(markdown("Second edition."))
        self.assertEqual(self.scan(previous)[self.token]["included"], "Second edition.")
        retained = index(self.record)
        state.project_readmes(retained, previous, None)
        self.assertEqual(retained, previous)
        moved = index(row("c"*40))
        state.project_readmes(moved, previous, changes)
        self.assertEqual(moved, index(row("c"*40)))

    def test_reverted_edit_or_wrong_blob_is_not_readme_only(self):
        path = self.repo / "docs/list.tsv"
        path.write_text("changed")
        self.commit("intermediate")
        path.write_text("demo\n")
        self.commit(markdown())
        self.assertEqual(self.scan(), {})
        with self.assertRaises(ValueError):
            readme_source.verify(self.repo.as_uri(), "refs/heads/main", b"stale", self.record, [], None)

    def test_missing_link_and_mode_change(self):
        self.commit(markdown("[book](MISSING)"))
        self.assertEqual(self.scan(), {})
        (self.repo / "README.md").chmod(0o755)
        self.commit(markdown())
        self.assertEqual(self.scan(), {})

    def test_late_release_observation_is_retried_even_after_main_moves(self):
        older = row(self.commit(markdown()))
        newer = row(self.commit(markdown("Newer", "2-r1")), "2-r1")
        rows = [older, newer]
        current = index(*rows)
        first = self.scan({"packages": {}}, rows, fail=[older["source"]["commit"]])
        pending = state.project_readmes(current, {}, first)
        self.assertEqual(pending, ["demo@1.0-r1"])
        self.assertEqual(state.project_readmes(index(*rows), current, None, pending), pending)
        # A release first accepted in a backfill has no README observation yet.
        self.assertEqual(state.project_readmes(index(*rows), index(newer), None), pending)
        updates = self.scan(current, rows, retry=pending)
        final = index(*rows)
        self.assertEqual(state.project_readmes(final, current, updates, pending), [])
        versions = final["packages"]["demo"]["versions"]
        self.assertEqual(versions["2-r1"]["readme"]["included"], "Newer")
        self.assertEqual(versions[VERSION]["readme"]["commit"], older["source"]["commit"])

    def test_observations_are_bound_to_plan_and_only_accepted_rows_project(self):
        r = row(self.commit(markdown()))
        rejected = row("b"*40, "2-r1")
        plan = dict(schema_version="taffish.index.plan/v1", plan_id="f"*64,
                    accepted=[r], tasks=[{"record": rejected}])
        stage = self.root / "stage"
        (stage / "packages").mkdir(parents=True)
        (stage / "reports").mkdir()
        state.write(stage / "reports/latest.json", {})
        state.write(stage / "packages/demo.json", {})
        state.write(stage / "index.json", index(r))
        def fetch(url, size):
            if url.endswith("interface.cwl"):
                raise FileNotFoundError
            return markdown().encode()
        before = self.root / "before"
        with redirect_stderr(StringIO()):
            observed = scan_bundles(before, plan, fetch)
        changes = self.scan({"packages": {}}, [r])
        observed["readmes"] = changes
        path = self.root / "receipt"
        state.write(path, observed)
        args = path, digest(path.read_bytes())
        with self.assertRaisesRegex(ValueError, "different plan"):
            state.project(stage, before, "1"*64, args)
        state.project(stage, before, plan["plan_id"], args)
        item = state.read(stage / "packages/demo.json")
        self.assertEqual(item, state.read(stage / "index.json")["packages"]["demo"])
        self.assertEqual(list(item["versions"]), [VERSION])
        self.assertEqual(item["versions"][VERSION]["readme"]["commit"], r["source"]["commit"])
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            state.project(stage, before, plan["plan_id"], (path, "3"*64))


if __name__ == "__main__":
    unittest.main()
