"""Offline contract tests for the independent GitHub snapshot observation."""
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import runpy
import stat
import tempfile
import unittest
import zipfile

check = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/check-interface-catalog.py"))
BASE, LATEST = check["BASE"], check["LATEST"]
DIR = BASE + "a" * 40 + "/releases/2026-12-10.3/"
URL = DIR + "snapshot.json"
ZIP = DIR + "interface-catalog.zip"
ANCHORS = DIR + "app-source-anchors.json"


def encode(obj):
    return json.dumps(obj).encode("utf-8")


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def archive(files, link=None):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as z:
        for name, data in files.items():
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = ((stat.S_IFLNK if name == link else stat.S_IFREG) | 0o644) << 16
            z.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
    return stream.getvalue()


class Fixture:
    def __init__(self):
        self.anchors = []
        self.catalog = {"schema_version": 1, "entries": []}
        self.members = {}
        for version in ("1-r1", "1-r2"):
            anchor = {"repository": "https://github.com/taffish/fixture", "app": "fixture", "version_id": version,
                      "command": "taf-fixture", "source": {"commit": digest(version.encode())[:40]},
                      "hub_path": "test/tools/fixture"}
            entry = {k: v for k, v in anchor.items() if k != "hub_path"}
            entry.update(description_revision=1, profile="help-v1-draft5")
            for kind, name in (("interface", "interface.cwl"), ("review", "review.json")):
                path = f"entries/test/tools/fixture/{version}/rev-1/{name}"
                self.members[path] = encode({"fixture": [version, kind]})
                entry[kind] = {"path": path, "sha256": digest(self.members[path])}
            entry["interface"]["bytes"] = len(self.members[entry["interface"]["path"]])
            self.anchors.append(anchor)
            self.catalog["entries"].append(entry)
        self.files = {}
        self.fetched = []

    def prepare(self, *, change_snapshot=None, change_pointer=None, extras=None, link=None):
        self.files[ANCHORS] = encode(self.anchors)
        catalog = encode(self.catalog)
        members = {**self.members, "catalog.json": catalog, **(extras or {})}
        self.files[ZIP] = archive(members, link)
        snap = {"generation": "2026-12-10.3", "apps": 1, "app_versions": 2, "catalog_sha256": digest(catalog),
                "archive": {"filename": "interface-catalog.zip", "bytes": len(self.files[ZIP]),
                            "sha256": digest(self.files[ZIP]), "members": len(members)},
                "app_source_anchors": {"filename": "app-source-anchors.json", "sha256": digest(self.files[ANCHORS])}}
        if change_snapshot:
            change_snapshot(snap)
        self.files[URL] = encode(snap)
        ptr = dict(schema_version=1, manifest_url=URL, manifest_sha256=digest(self.files[URL]))
        if change_pointer:
            change_pointer(ptr)
        self.files[LATEST] = encode(ptr)
        return self

    def fetch(self, url, cap):
        self.fetched.append(url)
        self.assert_allowed_url(url)
        return self.files[url]

    @staticmethod
    def assert_allowed_url(url):
        if url not in (LATEST, URL, ANCHORS, ZIP):
            raise AssertionError("attempted an unpinned request: " + url)


class TestObservation(unittest.TestCase):
    def test_one_url_only_and_readback(self):
        f = Fixture().prepare()
        with tempfile.TemporaryDirectory() as t:
            out = Path(t) / "observation.json"
            check["run"](out, f.fetch)
            self.assertEqual(json.loads(out.read_text()), {"manifest_url": URL})
        self.assertEqual(f.fetched, [LATEST, URL, ANCHORS, ZIP])

    def test_bad_pointers_never_trigger_a_fetch(self):
        for url in (URL.replace("a" * 40, "main"), URL.replace("a" * 40, "b" * 7), URL.replace("https:", "http:"),
                    URL.replace("taffish/", "other/"), URL.replace("12-10", "02-31"), URL.replace(".3/", ".03/"),
                    URL.replace("snapshot.json", "../snapshot.json"), URL + "?v=1", URL + "#here"):
            with self.subTest(url=url):
                f = Fixture().prepare(change_pointer=lambda p: p.update(manifest_url=url))
                with self.assertRaises(ValueError):
                    check["observe"](f.fetch)
                self.assertEqual(f.fetched, [LATEST])
        for extra in ({"schema_version": True}, {"schema_version": 2}, {"approved": True}):
            f = Fixture().prepare(change_pointer=lambda p: p.update(extra))
            with self.assertRaises(ValueError):
                check["observe"](f.fetch)
            self.assertEqual(f.fetched, [LATEST])

    def test_wrong_pairing_or_digests(self):
        for mutate in (lambda m: m.update(generation="2026-12-10.2"), lambda m: m.update(apps=True),
                       lambda m: m.update(apps=2), lambda m: m.update(app_versions=23),
                       lambda m: m.update(catalog_sha256="b"*64),
                       lambda m: m["archive"].update(bytes=1), lambda m: m["archive"].update(sha256="0"*64),
                       lambda m: m["archive"].update(filename="other.zip"),
                       lambda m: m["app_source_anchors"].update(filename="elsewhere.json"),
                       lambda m: m["app_source_anchors"].update(sha256="0"*64)):
            with self.subTest(change=mutate):
                f = Fixture().prepare(change_snapshot=mutate)
                with self.assertRaises(ValueError):
                    check["observe"](f.fetch)
        f = Fixture().prepare()
        f.files[URL] += b"\n"
        with self.assertRaisesRegex(ValueError, "snapshot digest"):
            check["observe"](f.fetch)

    def test_json_rejects_duplicate_keys_and_response_limits(self):
        f = Fixture().prepare()
        f.files[LATEST] = f.files[LATEST].replace(b'{"schema_version":', b'{"schema_version":1,"schema_version":')
        with self.assertRaisesRegex(ValueError, "duplicate"):
            check["observe"](f.fetch)
        f.files[LATEST] = b" " * (check["MAX_METADATA"] + 1)
        with self.assertRaisesRegex(ValueError, "response size"):
            check["observe"](f.fetch)

    def test_archive_closure(self):
        for flavor in ("unlisted", "incorrect-location", "bad-anchor", "duplicate-anchor",
                       "review-hash", "CWL-size", "symlink", "extra", "duplicate-version"):
            with self.subTest(flavor=flavor):
                f = Fixture()
                entry = f.catalog["entries"][0]
                cwl = entry["interface"]; path = cwl["path"]
                link = None; extras = None
                if flavor == "unlisted":
                    f.members["renamed.cwl"] = f.members.pop(path)
                elif flavor == "incorrect-location":
                    cwl["path"] = "entries/elsewhere/elsewhere.cwl"
                    f.members[cwl["path"]] = f.members.pop(path)
                elif flavor == "bad-anchor":
                    f.anchors[0]["source"] = {"commit": "0"*40}
                elif flavor == "duplicate-anchor":
                    f.anchors[1] = deepcopy(f.anchors[0])
                elif flavor == "review-hash":
                    entry["review"]["sha256"] = "1"*64
                elif flavor == "CWL-size":
                    cwl["bytes"] += 1
                elif flavor == "symlink":
                    link = path
                elif flavor == "extra":
                    extras = {"not-in-catalog.json": b"{}"}
                elif flavor == "duplicate-version":
                    f.catalog["entries"][1] = deepcopy(entry)
                f.prepare(extras=extras, link=link)
                with self.assertRaises(ValueError):
                    check["observe"](f.fetch)

    def test_failed_recheck_cannot_leave_previous_run_artifact(self):
        f = Fixture().prepare()
        with tempfile.TemporaryDirectory() as t:
            out = Path(t) / "observation.json"
            check["run"](out, f.fetch)
            del f.files[URL]
            with self.assertRaises(KeyError):
                check["run"](out, f.fetch)
            self.assertFalse(out.exists())

    def test_downloads_do_not_follow_redirects(self):
        with self.assertRaisesRegex(ValueError, "redirect"):
            check["NoRedirect"]().redirect_request(None, None, 302, "", {}, URL)

    def test_unrelated_output_and_links_not_touched(self):
        f = Fixture().prepare()
        with tempfile.TemporaryDirectory() as t:
            note = Path(t) / "note.json"
            note.write_text('{"other": true}')
            link = Path(t) / "link"
            link.symlink_to(note)
            for p in (note, link, Path(t)):
                with self.assertRaises(ValueError):
                    check["run"](p, f.fetch)
            self.assertTrue(link.is_symlink())
            self.assertEqual(note.read_text(), '{"other": true}')
            self.assertEqual(f.fetched, [])

    def test_release_repository_follows_catalog_schema(self):
        f = Fixture()
        for r in f.anchors + f.catalog["entries"]:
            r["repository"] = "https://github.com/taffish/_fixture.repo"
        self.assertEqual(check["observe"](f.prepare().fetch), {"manifest_url": URL})


if __name__ == "__main__":
    unittest.main()
