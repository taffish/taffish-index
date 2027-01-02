"""Offline fixtures for immutable Docker Hub release selection and descriptions."""
import copy
from pathlib import Path
import re
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from dockerhub_inventory import inventory, render, repository


OLD, NEW = "1.2-r1", "2.0-rc1-r3"
AMD, ARM = "linux/amd64", "linux/arm64"
DIGEST = "sha256:" + "1" * 64


def package(name, repo):
    slug = "taffish/" + repo
    url = "https://github.com/" + slug
    versions = {}
    for key in (OLD, NEW):
        version, release = key.rsplit("-r", 1)
        versions[key] = dict(
            name=name, kind="tool", version=version, release=int(release),
            version_id=key, tag="v" + key, repository_url=url, repository_slug=slug,
            source=dict(repository=slug, ref="v" + key, commit="a" * 40),
            container=dict(image=f"ghcr.io/{slug}:{key}", digest=DIGEST,
                           image_tag=key, image_tag_matches_version=True,
                           platforms=[AMD, ARM], platform_digests={
                               AMD: "sha256:" + "2" * 64, ARM: "sha256:" + "3" * 64}),
        )
    return dict(name=name, latest=OLD, repository_url=url, versions=versions)


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.app = package("a_tool", "a-tool")
        self.doc = dict(schema_version="taffish.index/v1", organization="taffish",
                        packages={"a_tool": self.app})
        self.record = self.app["versions"][OLD]

    def test_all_versions_not_latest_only(self):
        flow = package("flow", "flow")
        self.doc["packages"]["flow"] = flow
        for row in flow["versions"].values():
            row.update(kind="flow", container=None)
        for latest in (OLD, NEW, None):
            self.app["latest"] = latest
            before = copy.deepcopy(self.doc)
            images, errors = inventory(self.doc)
            self.assertEqual(images, {"a_tool": self.app["versions"]})
            self.assertIs(images["a_tool"][OLD], self.record)
            self.assertEqual(repository(self.record), "a-tool")
            self.assertEqual(errors, [])
            self.assertEqual(self.doc, before)

    def test_snapshot_boundary(self):
        for field, value in (("schema_version", "v2"), ("organization", "other"), ("packages", [])):
            with self.subTest(field=field), self.assertRaises(ValueError):
                inventory({**self.doc, field: value})

    def test_bad_record_does_not_remove_valid_sibling(self):
        cases = {
            "name": "other", "version_id": NEW, "release": True, "tag": "v" + NEW,
            "kind": "unknown", "version": "1.1", "repository_slug": "taffish/elsewhere",
            "repository_url": "https://example.org/", "source.repository": "test/a-tool",
            "source.commit": "main", "source.ref": "main", "container": None,
            "container.image": f"ghcr.io/taffish/a_tool:{OLD}",
            "container.image_tag": "latest", "container.image_tag_matches_version": 1,
            "container.digest": "sha256:" + "g" * 64,
            "container.platforms": [AMD, AMD], "container.platform_digests": {AMD: DIGEST},
            "container.platform_digests.linux/amd64": "bad",
        }
        for field, value in cases.items():
            with self.subTest(field=field):
                doc = copy.deepcopy(self.doc)
                target = doc["packages"]["a_tool"]["versions"][OLD]
                *keys, last = field.split(".")
                for key in keys:
                    target = target[key]
                target[last] = value
                images, errors = inventory(doc)
                self.assertEqual(list(images["a_tool"]), [NEW])
                self.assertEqual([(e["name"], e["version"]) for e in errors], [("a_tool", OLD)])
                self.assertTrue(errors[0]["reason"])

    def test_same_package_cannot_split_across_targets(self):
        self.app["versions"][NEW] = package("a_tool", "a_tool")["versions"][NEW]
        images, errors = inventory(self.doc)
        self.assertEqual(list(images["a_tool"]), [OLD])
        self.assertEqual(errors[0]["version"], NEW)

    def test_repository_lookup_cannot_point_to_another_package(self):
        slug = "taffish/a-tool"
        owner = dict(repository=slug, packages=["other"])
        self.doc["repositories"] = {slug: owner}
        images, errors = inventory(self.doc)
        self.assertEqual(images, {})
        self.assertEqual({e["version"] for e in errors}, {OLD, NEW})
        owner["packages"] = ["a_tool"]
        self.assertEqual(inventory(self.doc)[1], [])

    def test_two_packages_cannot_own_one_target(self):
        self.doc["packages"]["a-tool"] = package("a-tool", "a-tool")
        images, errors = inventory(self.doc)
        self.assertEqual(images, {})
        self.assertEqual(len(errors), 4)

    def test_platform_set_is_exact(self):
        container = self.record["container"]
        for platform in ("unknown/unknown", "unsafe/string/with/slashes", "linux/arm/v7", AMD):
            container.update(platforms=[platform], platform_digests={platform: DIGEST})
            self.assertEqual(OLD in inventory(self.doc)[0]["a_tool"], platform in ("linux/arm/v7", AMD))

    def test_recommendation_with_held_latest(self):
        self.record.update(license="Apache-2.0", meta={"summary": "Example tool."},
                           upstream=dict(type="github", repository="sample/tool", license="MIT",
                                         citation="A. Author", doi="10.1/a; 10.1/b", pmid="123; 456"))
        reason = "Keep the original entry point."
        short, full = render(self.record, reason)
        self.assertEqual(short, "Example tool.")
        for text in ("legacy image", "`latest`", reason, "docker pull taffish/a-tool:" + OLD,
                     "docker pull taffish/a-tool@" + DIGEST, self.record["container"]["image"],
                     "https://taffish.github.io/en/apps/a_tool/" + OLD + "/", AMD, ARM,
                     "https://github.com/taffish/a-tool/blob/" + "a" * 40 + "/README.md",
                     "https://github.com/sample/tool", "TAFFISH package license: Apache-2.0",
                     "Upstream license: MIT", "A. Author", "10.1/a; 10.1/b", "123; 456"):
            self.assertIn(text, full)
        self.assertNotIn(reason, render(self.record)[1])

    def test_recommendation_reflects_latest_state(self):
        advice = ("The `latest` tag may change as new versions are released. For reproducible research "
                  "and long-term consistency, we recommend using an explicit version tag or pinning "
                  "the image by digest.")
        for state, notice in (
            (None, ""),
            ("aligned", ""),
            ("different", "> **Version notice:** `latest` currently points to a different image. "
                          "Use the explicit version tag or digest below to pull the recommended image."),
            ("absent", "> **Version notice:** This repository currently has no `latest` tag."),
        ):
            with self.subTest(state=state):
                _, full = render(self.record, latest_state=state)
                section = full.split("## Recommended image\n\n")[1].split("\n\n**Docker Hub**")[0]
                self.assertEqual(section, (notice + "\n\n" if notice else "") + advice)
                self.assertEqual(full.count(advice), 1)
        with self.assertRaisesRegex(ValueError, "latest state"):
            render(self.record, latest_state="unknown")

    def test_navigation_uses_package_name_and_pinned_source(self):
        for version, record in self.app["versions"].items():
            with self.subTest(version=version):
                record["source"]["commit"] = "b" * 40 if version == NEW else "a" * 40
                intro = render(record)[1].split("## Recommended image")[0]
                base = "https://github.com/taffish/a-tool"
                links = (f"**TAFFISH Tool** · `a_tool` · `{version}`\n\n"
                         "📖 **Documentation** — Find installation instructions and package help on "
                         f"[TAFFISH Hub](https://taffish.github.io/en/apps/a_tool/{version}/).  \n"
                         f"📦 **Container images** — Also available on [GHCR]({base}/pkgs/container/a-tool).  \n"
                         f"💻 **TAFFISH packaging** — [GitHub repository]({base}) · "
                         f"[Release README]({base}/blob/{record['source']['commit']}/README.md)\n\n"
                         "[Website](https://taffish.com) · [TAFFISH on GitHub](https://github.com/taffish) · "
                         "[TAFFISH Core](https://github.com/taffish/taffish)")
                self.assertEqual(intro.count(links), 1)

    def test_attribution_and_guide_are_release_specific(self):
        upstream = dict(type="github", name="Example", repository="owner/tool")
        self.record["upstream"] = upstream
        full = render(self.record)[1]
        self.assertIn("Example is developed by the [Example project](https://github.com/owner/tool).", full)
        self.assertNotIn("Simon Andrews", full)
        upstream.update(homepage="https://example.org/", release_url="https://example.org/")
        self.assertIn("[Example project](https://example.org/)", render(self.record)[1])
        upstream.update(repository="s-andrews/FastQC", name="FastQC")
        self.assertIn("FastQC is developed by [Simon Andrews and contributors]", render(self.record)[1])
        info = dict(source="bundled", revision=1, bytes=123, sha256="c"*64, path="docs/interface.cwl")
        for missing in (None, {}, {"status": "unknown"}, {"status": "conflict"}, {"source": "catalog"},
                        dict(info, revision=0), dict(info, path="wrong")):
            text = render(dict(self.record, interface=missing))[1]
            self.assertIn("📖 **Documentation**", text)
            self.assertNotIn("**Usage guide**", text)
        self.assertIn("📖 **Usage guide** — Explore commands and parameters on",
                      render(dict(self.record, interface=info))[1])
        member = dict(bytes=12, sha256="d"*64)
        info.update(source="catalog", path=f"entries/bio/tools/a_tool/{OLD}/rev-1/interface.zip",
                    members={"interface.cwl": member, "review.json": member})
        self.assertIn("📖 **Usage guide**", render(dict(self.record, interface=info))[1])
        self.assertIn("📖 **Documentation**", render(dict(self.app["versions"][NEW], interface=info))[1])

    def test_package_links_are_not_treated_as_developer_links(self):
        upstream = dict(type="github", repository="taffish/a-tool", homepage=self.record["repository_url"])
        text = render(dict(self.record, upstream=upstream))[1]
        self.assertNotIn("- Upstream:", text)
        self.assertNotIn("developed by", text)
        upstream.update(type="first-party")
        self.assertIn("develops and maintains this tool and its container images.",
                      render(dict(self.record, upstream=upstream))[1])
        upstream.update(name="Example runtime")
        self.assertIn("The bundled components are developed by their respective authors.",
                      render(dict(self.record, upstream=upstream))[1])

    def test_first_party_environment_keeps_component_credit(self):
        record = package("phylo-r", "phylo-r")["versions"][OLD]
        record.update(license="Apache-2.0", upstream=dict(type="first-party", repository="taffish/phylo-r",
                      homepage=record["repository_url"], license="Apache-2.0", citation="Cite R."))
        no_notice = render(record)[1]
        self.assertNotIn("docker/SOURCES.md", no_notice)
        url = record["repository_url"] + "/blob/" + "a"*40 + "/docker/SOURCES.md"
        record["readme"] = dict(commit="b"*40, included=f"[Licenses]({url})")
        text = render(record)[1]
        self.assertIn("assembles and maintains the phylo-r environment", text)
        self.assertIn("[R](https://www.r-project.org/) and the bundled packages", text)
        self.assertIn("- Environment recipe: [taffish/phylo-r]", text)
        self.assertIn(f"[Component sources and notices]({url})", text)
        self.assertNotIn("- Upstream", text)
        self.assertIn("- Citation: Cite R.", text)
        self.assertEqual(text.count("Apache-2.0"), 1)

    def test_included_is_inserted_verbatim_without_changing_release_links(self):
        marker = "## Recommended image\n\n"
        short, original = render(self.record, "Keep legacy.")
        self.assertNotIn("## What's Included", original)
        self.assertIn(f"/blob/{'a' * 40}/README.md)", original.split(marker)[0])
        body = "**Example** includes two commands.\n\n- `first`\n- `second`"
        self.record["readme"] = dict(commit="b" * 40, included=body)
        expected = original.replace(marker, f"## What's Included\n\n{body}\n\n{marker}")
        self.assertEqual(render(self.record, "Keep legacy."), (short, expected))

    def test_invalid_readme_cannot_enter_overview(self):
        for bad in (None, dict(commit="main", included="Example."),
                    dict(commit="b" * 40, included="<script>bad</script>")):
            with self.subTest(readme=bad), self.assertRaises(ValueError):
                render(dict(self.record, readme=bad))

    def test_separate_pull_blocks_for_both_registries(self):
        for version, record in self.app["versions"].items():
            with self.subTest(version=version):
                digest = "sha256:" + "4" * 64 if version == NEW else DIGEST
                record["container"]["digest"] = digest
                full = render(record)[1]
                blocks = re.findall(r"^([^\n]+)\n\n```sh\n([^\n]+)\n```$", full, re.M)
                self.assertEqual(blocks, [
                    ("**Docker Hub**", f"docker pull taffish/a-tool:{version}"),
                    ("**GitHub Container Registry (GHCR)**", f"docker pull ghcr.io/taffish/a-tool:{version}"),
                    ("Docker Hub:", f"docker pull taffish/a-tool@{digest}"),
                    ("GHCR:", f"docker pull ghcr.io/taffish/a-tool@{digest}"),
                ])
                self.assertEqual(full.count("```"), 8)
                self.assertIn("**Pin by digest**\n\nDocker Hub:", full)
                self.assertIn("**Supported platforms:** `linux/amd64` · `linux/arm64`", full)

    def test_hold_notice_requires_a_different_or_unspecified_latest(self):
        reason = "Keep <legacy>\n# entry `point`."
        held = render(self.record, reason)[1]
        self.assertEqual(held, render(self.record, reason, latest_state="different")[1])
        self.assertEqual(held.count("**Compatibility notice:**"), 1)
        self.assertIn(r"Keep &lt;legacy&gt; \# entry \`point\`.", held)
        self.assertNotIn("**Version notice:**", held)
        for state in ("aligned", "absent"):
            with self.subTest(state=state):
                self.assertEqual(render(self.record, reason, latest_state=state),
                                 render(self.record, latest_state=state))

    def test_taffish_citation_is_independent_of_upstream_metadata(self):
        paper = "https://doi.org/10.1093/bioinformatics/btag825"
        for upstream in (None, dict(citation="A. Author", doi="10.1/a", pmid="123")):
            with self.subTest(upstream=upstream):
                self.record.update(meta={"summary": "Example tool."}, upstream=upstream)
                short, full = render(self.record)
                self.assertEqual(short, "Example tool.")
                intro, body = full.split("## Recommended image")
                sources, reference = body.split("## Citing TAFFISH")
                self.assertIn("[TAFFISH](https://taffish.com)", intro)
                self.assertIn("maintains this package and its container images.", intro)
                self.assertIn(f"> If you find TAFFISH useful in your research, please [cite our paper]({paper}).", intro)
                self.assertEqual(reference.strip(), "Han K et al. [TAFFISH: shell-native command-level "
                                 f"reproducibility for bioinformatics]({paper}). "
                                 "*Bioinformatics*. 2026;42(12):btag825.")
                if upstream:
                    self.assertIn("- Citation: A. Author\n- DOI: 10.1/a\n- PMID: 123", sources)
                else:
                    self.assertNotIn("- Citation:", sources)

    def test_missing_metadata_and_untrusted_prose(self):
        self.record["meta"] = None
        self.assertIn("TAFFISH", render(self.record)[0])
        self.assertNotIn("Upstream license", render(self.record)[1])
        self.record.update(meta={"summary": "Δ\n\t" * 90},
                           upstream=dict(homepage="javascript:invalid", release_url="https://bad/>",
                                         citation="<img>\n# New heading\u202e[x](bad)"))
        short, full = render(self.record)
        self.assertLessEqual(len(short.encode()), 100)
        self.assertNotIn("\n", short)
        for unsafe in ("javascript:", "https://bad", "<img>", "\n# New", "\u202e", "[x](bad)"):
            self.assertNotIn(unsafe, full)
        self.record["meta"]["summary"] = "<img>"
        self.assertNotIn("<img>", render(self.record)[0])
        self.record["upstream"]["license"] = "x" * 25000
        with self.assertRaisesRegex(ValueError, "attribution"):
            render(self.record)


if __name__ == "__main__":
    unittest.main()
