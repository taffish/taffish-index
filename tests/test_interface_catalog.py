"""Offline catalog, bundled help, and publication contract tests. No GitHub or engines."""
from copy import deepcopy
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
from io import BytesIO
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import interfaces as model
import interface_state as state
from interfaces import BUNDLE, MAIN, REPO, SCHEMA, UNKNOWN, digest, identity, metadata

check = runpy.run_path(str(SCRIPTS / "check-interface-catalog.py"))
observe, scan, resolve, url = (check[k] for k in ("observe", "scan_bundles", "resolve", "raw_url"))
API = check["API"]
PIN, APP, PLAN = "a" * 40, "b" * 40, "c" * 64
VERSION, APP_URL = "1.0+fix-r2", "https://github.com/taffish/demo"
NAME = "demo@" + VERSION
STAMP = "2026-12-20T10:10:10Z"
SCHEMA_BYTES = b"fixture schema"


def dump(data):
    return json.dumps(data).encode()


def app(version=VERSION, commit=APP):
    return dict(repository_url=APP_URL, name="demo", version_id=version, command={"name": "taf-demo"},
                source={"repository": "taffish/demo", "commit": commit})


def cwl(revision=1, **changes):
    doc = {"cwlVersion": "v1.2", "$namespaces": {"taffish": "https://taffish.com/ns/cwl#"},
           "taffish:profile": "help-v1", "taffish:baseLanguage": "en", "taffish:status": "ready",
           "taffish:app": dict(repository=APP_URL, appName="demo", version=VERSION, command="taf-demo"),
           "taffish:revision": revision, "$graph": [{"class": "CommandLineTool"}]}
    return dump({**doc, **changes})


def archive(files, symlink=False):
    output = BytesIO()
    with zipfile.ZipFile(output, "w") as z:
        for name, data in files:
            info = zipfile.ZipInfo(name)
            info.external_attr = (0o120644 if symlink else 0o100644) << 16
            z.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
    return output.getvalue()


def delivery(rev=1, raw=None):
    folder = f"entries/bio/flows/family/demo/{VERSION}/rev-{rev}/"
    original = cwl(rev) if raw is None else raw
    row = dict(repository=APP_URL, app="demo", version_id=VERSION, command="taf-demo",
               source={"commit": APP}, description_revision=rev)
    review = dump(dict(**row, interface={"sha256": digest(original)}))
    zipped = archive([("interface.cwl", original), ("review.json", review)])
    files = {}
    for kind, data in zip(model.FILES, (original, review, zipped)):
        path = folder + model.FILES[kind]
        row[kind] = metadata(path, data)
        files[path] = data
    return row, files


def manifest(*rows):
    return dump(dict(schema_version=2, profile="help-v1", entries=rows))


class Remote:
    def __init__(self, revision=1):
        row, files = delivery(revision)
        self.content = {**files, SCHEMA: SCHEMA_BYTES, "catalog.json": manifest(row)}
        self.rows = [row]
        self.requested = []
        self.truncated = False

    def __call__(self, path, limit):
        self.requested.append(path)
        if path.startswith(API + "git/commits/"):
            return dump(dict(sha=path.split("/")[-1], committer=dict(date=STAMP), tree=dict(sha="d" * 40)))
        if path.startswith(API + "git/trees/"):
            return dump(dict(sha="d" * 40, truncated=self.truncated,
                             tree=[dict(path=k, mode="100644", type="blob", sha=digest(v)[:40])
                                   for k, v in self.content.items()]))
        for k, v in self.content.items():
            if path.endswith("/" + check["urllib"].parse.quote(k)):
                return v
        raise FileNotFoundError(path)


class Contract(unittest.TestCase):
    def setUp(self):
        # Deliberately broken fixtures must not produce real Actions annotations.
        for stream in (redirect_stdout, redirect_stderr):
            capture = stream(StringIO())
            capture.__enter__()
            self.addCleanup(capture.__exit__, None, None, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        schema = patch.dict(observe.__globals__, SCHEMA_SHA=digest(SCHEMA_BYTES))
        schema.start()
        self.addCleanup(schema.stop)
        self.row, self.files = delivery()
        self.ident = identity(app())
        self.remote = Remote()
        self.app_plan = dict(schema_version="taffish.index.plan/v1", plan_id=PLAN, accepted=[app()], tasks=[])

    def test_ref_selection(self):
        for selector in ["main", MAIN, "refs/tags/v1.0", "refs/tags/releases/v1+2"]:
            ref = MAIN if selector == "main" else selector
            self.assertEqual(resolve(selector, lookup=lambda r: f"{PIN}\t{r}"), (ref, PIN))
        def annotated(r):
            return f"{APP}\t{r}\n{PIN}\t{r}^{{}}\n"
        def latest(path, limit):
            self.assertEqual(path, API + "releases/latest")
            return dump(dict(tag_name="v2", draft=False, prerelease=False))
        self.assertEqual(resolve("latest-release", latest, annotated), ("refs/tags/v2", PIN))
        self.assertEqual(resolve("refs/tags/v2", lookup=annotated), ("refs/tags/v2", PIN))
        self.assertIsNone(model.catalog_source(MAIN, PIN, b"{}", STAMP)["version"])
        self.assertEqual(model.catalog_source("refs/tags/v2", PIN, b"{}", STAMP)["version"], "v2")
        self.assertIn("1.0%2Bfix", url(REPO, PIN, self.row["archive"]["path"]))

    def test_no_floating_fallback_or_ref_injection(self):
        for ref in ["other", "refs/heads/next", "refs/tags/..", "refs/tags/*", "refs/tags/v/../x",
                    "refs/tags/v/.hidden", "refs/tags/v.lock", "refs/tags/v\nxx", "refs/tags/v^{}"]:
            with self.assertRaises(ValueError):
                resolve(ref, lookup=lambda _: self.fail("invalid selector reached Git"))
        for raw in ["", f"{PIN}\t{MAIN}", f"{PIN}\trefs/tags/a\n{PIN}\trefs/tags/a", "abc\trefs/tags/a"]:
            with self.assertRaises(ValueError):
                resolve("refs/tags/a", lookup=lambda _: raw)
        for flag in ("draft", "prerelease"):
            release = dict(draft=False, prerelease=False, tag_name="v1")
            release[flag] = True
            with self.assertRaises(ValueError):
                resolve("latest-release", lambda *_: dump(release), lambda r: f"{PIN}\t{r}")
        with self.assertRaises(FileNotFoundError):
            resolve("latest-release", self.remote, lambda _: self.fail("fell back to main"))

    def test_schema(self):
        self.assertEqual(model.catalog_entries(manifest()), {})
        self.assertEqual(model.catalog_entries(manifest(self.row)), {NAME: self.row})
        for bad in [manifest(self.row, self.row), b'{"x":1,"x":2}', b'{"a":NaN}',
                    manifest().replace(b"help-v1", b"help-v1-draft5"), manifest().replace(b"2", b"2.0")]:
            with self.assertRaises(ValueError):
                model.catalog_entries(bad)
        for field, val in [("extra", "new"), ("description_revision", True), ("description_revision", 2),
                           ("app", "wrong"), ("version_id", "1.0"), ("command", "../cmd"),
                           ("repository", APP_URL + "?"), ("source", {"commit": "main"})]:
            with self.assertRaises(ValueError, msg=field):
                model.catalog_entries(manifest({**self.row, field: val}))

    def test_path_and_size(self):
        for kind in model.FILES:
            for field, value in [("path", "entries/../interface.cwl"), ("path", "/etc/hosts"),
                                 ("path", self.row[kind]["path"].replace("flows/", "x/../")),
                                 ("path", self.row[kind]["path"].replace("family/", "other/")),
                                 ("sha256", "A"*64), ("bytes", False), ("bytes", -1),
                                 ("bytes", 1 + (model.MAX_ZIP if kind == "archive" else model.MAX_FILE))]:
                bad = deepcopy(self.row)
                bad[kind][field] = value
                with self.assertRaises(ValueError):
                    model.catalog_entries(manifest(bad))

    def test_artifacts_and_review(self):
        def check_files(row, files):
            model.check_delivery(row, lambda path, n: files[path])
        check_files(self.row, self.files)
        for path in self.files:
            with self.assertRaisesRegex(ValueError, "digest"):
                check_files(self.row, {**self.files, path: self.files[path] + b" "})
        for update in [dict(app="wrong"), dict(description_revision=True), dict(source={"commit": PIN}),
                       dict(interface={"sha256": PLAN})]:
            row, files = delivery()
            path = row["review"]["path"]
            review = dump({**json.loads(files[path]), **update})
            files[path] = review
            row["review"] = metadata(path, review)
            zip_path = row["archive"]["path"]
            files[zip_path] = archive([("interface.cwl", cwl()), ("review.json", review)])
            row["archive"] = metadata(zip_path, files[zip_path])
            with self.assertRaisesRegex(ValueError, "review"):
                check_files(row, files)
        with self.assertRaisesRegex(ValueError, "revision"):
            check_files(*delivery(raw=cwl(2)))

    def test_zip(self):
        pair = [("interface.cwl", b"cwl"), ("review.json", b"review")]
        good = archive(pair)
        model.check_zip(good, b"cwl", b"review")
        for bad in [archive(pair[::-1]), archive(pair, True), archive(pair[:1]), archive(pair + [("x", b"x")]),
                    archive([("../interface.cwl", b"cwl"), pair[1]]), archive([("interface.cwl", b"x"), pair[1]]),
                    good[:-1], good + b"x", b"x" + good, good.replace(b"PK\x03\x04", b"PK00", 1)]:
            with self.assertRaises(ValueError):
                model.check_zip(bad, b"cwl", b"review")

    def test_unverified_is_not_missing(self):
        for change in [{"taffish:profile": "help-v1-draft5"}, {"taffish:status": "draft"},
                       {"cwlVersion": "v1.0"}, {"taffish:baseLanguage": "zh"}, {"$graph": []},
                       {"taffish:revision": True}, {"taffish:revision": 0}]:
            with self.assertRaises(ValueError):
                model.check_description(cwl(**change), self.ident)
        for i in range(4):
            release = list(self.ident)
            release[i] = "other"
            with self.assertRaises(ValueError):
                model.check_description(cwl(), tuple(release))
        def failure(*_):
            raise OSError("timeout")
        for fetch in [self.remote, failure, lambda *_: b"{", lambda *_: cwl(False)]:
            self.assertEqual(self.scan_one(fetch), UNKNOWN)
        def absent(path, _):
            if path.endswith(BUNDLE):
                raise FileNotFoundError
            self.assertEqual(path, url(APP_URL, APP, "taffish.toml"))
            return b"[package]"
        self.assertIsNone(self.scan_one(absent))

    def scan_one(self, fetch):
        return scan(self.root, self.app_plan, fetch)["bundles"][state.fingerprint(self.ident)]

    def test_precedence(self):
        chosen = model.select
        bundled = model.check_description(cwl(), self.ident)
        high = model.check_description(cwl(3), self.ident)
        self.assertEqual(chosen(self.ident, bundled, None), bundled)
        self.assertIsNone(chosen(self.ident, None, None))
        self.assertEqual(chosen(self.ident, bundled, self.row), bundled)
        self.assertEqual(chosen(self.ident, high, self.row), high)
        self.assertEqual(chosen(self.ident, UNKNOWN, self.row), UNKNOWN)
        self.assertEqual(chosen(self.ident, None, self.row)["source"], "catalog")
        result = chosen(self.ident, bundled, delivery(10)[0])
        self.assertEqual(result["revision"], 10)
        self.assertEqual(result["source"], "catalog")
        self.assertTrue(result["path"].endswith("/rev-10/interface.zip"))
        self.assertEqual(result["members"]["interface.cwl"]["sha256"], digest(cwl(10)))
        with self.assertRaises(model.Conflict):
            chosen(self.ident, {**bundled, "sha256": PLAN}, self.row)
        for i in range(5):
            wrong = list(self.ident)
            wrong[i] = "other"
            with self.assertRaises(model.Conflict):
                chosen(tuple(wrong), None, self.row)

    def test_observer(self):
        source = observe(self.root, MAIN, PIN, self.remote)
        self.assertEqual(source["source"]["commit"], PIN)
        self.assertEqual(source["source"]["manifest"]["sha256"], digest(manifest(self.row)))
        for request in self.remote.requested:
            self.assertTrue(request.startswith(API) or request.startswith(url(REPO, PIN, "")))
        for path in self.remote.content:
            bad = Remote()
            bad.content[path] += b"!"  # includes original, archive, schema and manifest
            with self.assertRaises(ValueError, msg=path):
                observe(self.root, MAIN, PIN, bad)
        self.remote.truncated = True
        with self.assertRaisesRegex(ValueError, "incomplete"):
            observe(self.root, MAIN, PIN, self.remote)

    def test_immutable(self):
        prior = model.catalog_source("refs/tags/v1", PIN, manifest(self.row), STAMP)
        rows = {NAME: self.row}
        moved = model.catalog_source("refs/tags/v1", APP, manifest(self.row), STAMP)
        with self.assertRaisesRegex(ValueError, "tag moved"):
            model.check_progress(prior, rows, moved, rows)
        with self.assertRaisesRegex(ValueError, "commit changed"):
            model.check_progress(prior, rows, model.catalog_source(MAIN, PIN, manifest(), STAMP), {})
        updated = delivery(2)[0]
        next_pin = model.catalog_source(MAIN, APP, manifest(updated), STAMP)
        model.check_progress(prior, rows, next_pin, {NAME: updated})
        for replacement in [{}, {NAME: {**self.row, "command": "other"}},
                            {NAME: delivery(raw=cwl(extra=True))[0]}]:
            with self.assertRaises(ValueError):
                model.check_progress(prior, rows, next_pin, replacement)
        with self.assertRaisesRegex(ValueError, "rollback"):
            model.check_progress(next_pin, {NAME: updated}, prior, rows)

    def stage(self, location, *versions):
        (location / "packages").mkdir(parents=True)
        (location / "reports").mkdir()
        package = {"versions": {row["version_id"]: row for row in versions or [app()]}}
        state.write(location / "packages/demo.json", package)
        state.write(location / "index.json", dict(packages={"demo": package}, generated_at=STAMP,
                                                  interface_catalog={"manifest_url": "legacy"}))
        state.write(location / "reports/latest.json", dict(generated_at=STAMP))
        return location

    def artifact(self, name, doc):
        path = self.root / name
        state.write(path, doc)
        return path, digest(path.read_bytes())

    def publish(self, name="out", bundled=None, previous=None, remote=None, pin=PIN):
        old = previous or self.root
        self.stage(self.root / name)
        def fetch(path, _):
            if path.endswith(BUNDLE):
                if bundled is None:
                    raise FileNotFoundError
                return bundled
            return b"[package]"
        receipts = self.artifact("bundles", scan(old, self.app_plan, fetch))
        candidate = self.artifact("catalog", observe(old, MAIN, pin, remote or self.remote))
        output = self.root / name
        state.project(output, old, PLAN, receipts, candidate)
        return output

    def test_legacy_to_pinned_and_integrity(self):
        out = self.publish()
        base, index, entries, observed = state.baseline(out)
        self.assertEqual(index["interface_source"]["commit"], PIN)
        self.assertNotIn("interface_catalog", index)
        self.assertIn(NAME, entries)
        package = state.read(out / "packages/demo.json")
        self.assertEqual(package, index["packages"]["demo"])
        self.assertEqual(package["versions"][VERSION]["interface"]["source"], "catalog")
        report = state.read(out / "reports/latest.json")
        package["versions"][VERSION]["interface"]["sha256"] = PLAN
        with self.assertRaisesRegex(ValueError, "binding"):
            state.validate(out, {**index, "packages": {"demo": package}}, report)
        with self.assertRaisesRegex(ValueError, "summary"):
            state.validate(out, index, {**report, "interfaces": {"mode": "verified", "counts": {}}})
        state.write(out / state.STATE, {**observed, "manifest": manifest().decode()})
        with self.assertRaisesRegex(ValueError, "digest"):
            state.baseline(out)

    def test_no_binding_leaks_or_false_absences(self):
        old = self.publish()
        extra = app("1.0+fix-r1", PIN)
        plan = {**self.app_plan, "tasks": [{"record": extra}, {"record": app("1.1-r1", "f"*40)}]}
        seen = scan(old, plan, self.remote)
        self.assertEqual(len(seen["bundles"]), 3)
        out = self.stage(self.root / "second", app(), extra)
        state.project(out, old, PLAN, self.artifact("observations", seen), unavailable=True)
        _, index, _, record = state.baseline(out)
        self.assertEqual(len(record["bundles"]), 2)
        versions = index["packages"]["demo"]["versions"]
        self.assertEqual(versions[VERSION]["interface"]["source"], "catalog")
        self.assertEqual(versions["1.0+fix-r1"]["interface"], UNKNOWN)
        self.assertEqual(state.read(out / "reports/latest.json")["interfaces"]["mode"], "unavailable")
        retry = scan(out, plan, lambda *_: self.raise_fetch())
        self.assertEqual(retry["bundles"], seen["bundles"])
        held = self.stage(self.root / "third", app(), extra)
        state.project(held, out, PLAN)
        self.assertEqual(state.baseline(held)[1], index)

    def raise_fetch(self):
        raise FileNotFoundError

    def test_integrity_before_projection(self):
        old = self.root
        obs = self.artifact("observations", scan(old, self.app_plan, lambda *_: cwl()))
        out = self.stage(self.root / "out")
        with self.assertRaisesRegex(ValueError, "digest"):
            state.project(out, old, PLAN, (obs[0], PLAN))
        with self.assertRaisesRegex(ValueError, "plan"):
            state.project(out, old, "a"*64, obs)
        state.project(out, old, PLAN, obs, unavailable=True)
        self.assertIn("interface_catalog", state.read(out / "index.json"))
        self.assertFalse((out / state.STATE).exists())
        with self.assertRaisesRegex(ValueError, "baseline mismatch"):
            state.project(self.stage(old / "other"), out, PLAN, obs)

    def test_same_revision_conflict_holds_snapshot(self):
        old = self.publish(bundled=cwl())
        self.assertEqual(state.baseline(old)[1]["packages"]["demo"]["versions"][VERSION]["interface"]["source"],
                         "bundled")
        # Compare with a Catalog initially lacking the release. A conflict may
        # first become visible to the writer, after parallel plan/observation.
        old = self.root / "initial"
        new = self.root / "next"
        empty = Remote()
        empty.content["catalog.json"] = manifest()
        self.publish("initial", bundled=cwl(other=True), remote=empty)
        with self.assertRaises(model.Conflict):
            observe(old, MAIN, APP, self.remote)
        # A new accepted version not present at observation time.
        before = self.root / "without"
        self.stage(before, app("1.0-r1", PIN))
        seen = scan(self.root, {**self.app_plan, "accepted": [app("1.0-r1", PIN)]}, self.remote)
        state.project(before, self.root, PLAN, self.artifact("first", seen),
                      self.artifact("empty", observe(self.root, MAIN, PIN, empty)))
        self.stage(new)
        seen = scan(before, self.app_plan, lambda *_: cwl(other=True))
        state.project(new, before, PLAN, self.artifact("second", seen),
                      self.artifact("candidate", observe(before, MAIN, APP, self.remote)))
        self.assertEqual(state.baseline(new)[1]["interface_source"]["commit"], PIN)
        self.assertEqual(state.read(new / "reports/latest.json")["interfaces"]["mode"], "unavailable")

    def test_unindexed_and_delayed_conflict(self):
        # A verified catalog may arrive before its App. Never bind it to another release.
        old = self.stage(self.root / "without", app("1.0-r1", PIN))
        plan = {**self.app_plan, "accepted": [app("1.0-r1", PIN)]}
        state.project(old, self.root, PLAN,
                      self.artifact("first", scan(self.root, plan, self.remote)),
                      self.artifact("catalog", observe(self.root, MAIN, PIN, self.remote)))
        counts = state.read(old / "reports/latest.json")["interfaces"]["counts"]
        self.assertEqual((counts["unindexed"], counts["catalog"]), (1, 0))
        out = self.stage(self.root / "now", app("1.0-r1", PIN), app())
        plan["accepted"].append(app())
        bundles = scan(old, plan, lambda *_: cwl(other=True))
        state.project(out, old, PLAN, self.artifact("second", bundles))
        _, index, _, _ = state.baseline(out)
        self.assertEqual(index["packages"]["demo"]["versions"][VERSION]["interface"],
                         {"status": "conflict"})
        report = state.read(out / "reports/latest.json")
        report["interfaces"]["mode"] = "verified"
        with self.assertRaisesRegex(ValueError, "conflicted"):
            state.validate(out, index, report)

    def test_retry_unknown_and_no_immutable_rewrite(self):
        out = self.publish(bundled=b"malformed")
        seen = scan(out, self.app_plan, lambda *_: cwl(3))
        next_root = self.stage(self.root / "next")
        state.project(next_root, out, PLAN, self.artifact("seen", seen))
        _, idx, _, _ = state.baseline(next_root)
        choice = idx["packages"]["demo"]["versions"][VERSION]["interface"]
        self.assertEqual((choice["source"], choice["revision"]), ("bundled", 3))
        changed = scan(next_root, self.app_plan, lambda *_: self.fail("immutable bundle rechecked"))
        changed["bundles"][state.fingerprint(self.ident)] = None
        with self.assertRaisesRegex(ValueError, "observation changed"):
            state.project(self.stage(self.root / "wrong"), next_root, PLAN, self.artifact("seen", changed))

    def test_incremental_and_full(self):
        old = self.publish()
        def unexpected(*_):
            self.fail("immutable bundle rechecked")
        scan(old, self.app_plan, unexpected)
        for tag, pin, full, expected in [(MAIN, PIN, False, 0), ("refs/tags/v1", PIN, True, 1),
                                         ("refs/tags/v1", APP, False, 0)]:
            self.remote.requested.clear()
            observed = observe(old, tag, pin, self.remote, full=full)
            self.assertEqual(observed["source"]["commit"], pin)
            self.assertEqual(sum(u.endswith(".zip") for u in self.remote.requested), expected)
        changed = Remote()
        changed.content[self.row["archive"]["path"]] += b"!"
        def at_commit(path, limit):
            if path == API + "git/commits/" + PIN:
                return dump(dict(sha=PIN, committer=dict(date=STAMP), tree=dict(sha="e" * 40)))
            if path.startswith(API + "git/trees/" + "e" * 40):
                return dump({**json.loads(self.remote(path, limit)), "sha": "e" * 40})
            return changed(path, limit)
        with self.assertRaisesRegex(ValueError, "digest"):
            observe(old, MAIN, APP, at_commit)
        output = self.publish("next", previous=old, remote=Remote(2), pin=APP)
        _, latest, _, _ = state.baseline(output)
        self.assertEqual(latest["packages"]["demo"]["versions"][VERSION]["interface"]["revision"], 2)


if __name__ == "__main__":
    unittest.main()
