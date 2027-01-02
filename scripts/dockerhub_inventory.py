"""Read an accepted Index snapshot; never resolve tags or contact a registry."""
import html
import re
import textwrap

import interfaces
import readme


TAFFISH_PAPER = "https://doi.org/10.1093/bioinformatics/btag825"
TAFFISH = "[TAFFISH](https://taffish.com)"


def _object(value):
    return value if isinstance(value, dict) else {}


def _matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def repository(record: dict) -> str:
    """Docker Hub short name. An Index package can use '_' for a GitHub '-'."""
    name, slug = record.get("name"), record.get("repository_slug")
    if (not _matches(r"[a-z0-9]+(?:(?:_{1,2}|-+)[a-z0-9]+)*", name)
            or len(name) > 100
            or slug not in ("taffish/" + name, "taffish/" + name.replace("_", "-"))):
        raise ValueError("invalid repository identity")
    return slug.removeprefix("taffish/")


def _validate(name, version, record):
    repo = repository(record)
    source = _object(record.get("source"))
    if (record["name"] != name or record.get("kind") not in ("tool", "flow")
            or record.get("repository_url") != f"https://github.com/taffish/{repo}"
            or source.get("repository") != record["repository_slug"]
            or not _matches(r"[0-9a-f]{40}", source.get("commit"))):
        raise ValueError("inconsistent package or source identity")
    release = record.get("release")
    if (not _matches(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", version)
            or type(release) is not int or release < 1
            or not isinstance(record.get("version"), str)
            or version != f"{record['version']}-r{release}"
            or record.get("version_id") != version
            or record.get("tag") != "v" + version or source.get("ref") != "v" + version):
        raise ValueError("invalid release identity")
    container = _object(record.get("container"))
    if (container.get("image") != f"ghcr.io/taffish/{repo}:{version}"
            or container.get("image_tag") != version
            or container.get("image_tag_matches_version") is not True):
        raise ValueError("missing or inconsistent GHCR image or tag")
    digest = r"sha256:[0-9a-f]{64}"
    if not _matches(digest, container.get("digest")):
        raise ValueError("invalid image digest")
    platforms = container.get("platforms")
    digests = _object(container.get("platform_digests"))
    if (not isinstance(platforms, list) or not platforms or len(platforms) != len(digests)
            or not all(_matches(r"[a-z0-9]+(?:/[a-z0-9][a-z0-9_.-]*){1,2}", p)
                       and "unknown" not in p.split("/") for p in platforms)
            or set(platforms) != digests.keys()
            or not all(_matches(digest, d) for d in digests.values())):
        raise ValueError("invalid platforms or platform digests")
    return repo


def inventory(doc: dict) -> tuple[dict[str, dict[str, dict]], list[dict]]:
    """Return every valid image release by Index key, independently of latest."""
    if (_object(doc).get("schema_version") != "taffish.index/v1"
            or doc.get("organization") != "taffish" or not isinstance(doc.get("packages"), dict)):
        raise ValueError("expected a taffish.index/v1 snapshot for taffish")
    images, errors, owners = {}, [], {}
    for name, package in doc["packages"].items():
        versions = _object(_object(package).get("versions"))
        if not versions:
            errors.append(dict(name=name, version=None, reason="missing package versions"))
        for version, record in versions.items():
            record = _object(record)
            if record.get("kind") == "flow" and record.get("container") is None:
                continue
            try:
                repo = _validate(name, version, record)
                if (package.get("name") != name
                        or package.get("repository_url") != record["repository_url"]):
                    raise ValueError("inconsistent package repository")
                if "repositories" in doc:
                    slug = record["repository_slug"]
                    owner = _object(_object(doc["repositories"]).get(slug))
                    if owner.get("repository") != slug or owner.get("packages") != [name]:
                        raise ValueError("inconsistent repository ownership")
            except ValueError as exc:
                errors.append(dict(name=name, version=version, reason=str(exc)))
                continue
            images.setdefault(name, {})[version] = record
            owners.setdefault(repo, set()).add(name)
    # A shared target would make latest and the repository description ambiguous.
    for repo, names in owners.items():
        if len(names) > 1:
            for name in sorted(names):
                for version in images.pop(name):
                    errors.append(dict(name=name, version=version,
                                       reason=f"multiple packages target taffish/{repo}"))
    return images, errors


def _plain(value):
    if not isinstance(value, str):
        return ""
    clean = "".join(c if c.isprintable() else " " for c in value)
    return " ".join(clean.split())


def _markdown(value):
    # Metadata is prose, never Markdown, HTML or an executable command.
    text = html.escape(_plain(value), quote=False)
    return re.sub(r"([\\`*_\[\]~|#!])", r"\\\1", text)


def _upstream_links(upstream, package_url):
    repo = upstream.get("repository")
    if upstream.get("type") == "github" and _matches(r"[\w.-]+/[\w.-]+", repo):
        repo = "https://github.com/" + repo
    urls = (upstream.get("homepage"), repo, upstream.get("url"), upstream.get("release_url"))
    safe = r"https?://[a-zA-Z0-9.-]+(?:[/?#][a-zA-Z0-9_.~:/?#%&=+-]*)?"
    return list(dict.fromkeys(u for u in urls if _matches(safe, u)
                              and not (u + "/").startswith(package_url + "/")))


def _credit(record, title, urls, first_party, r_environment):
    upstream = _object(record.get("upstream"))
    if record["kind"] == "flow":
        role = "develops and maintains" if first_party else "maintains"
        return f"{TAFFISH} {role} this workflow."
    if r_environment or title.lower().endswith(" runtime"):
        components = ("[R](https://www.r-project.org/) and the bundled packages are developed by "
                      "their respective authors." if r_environment
                      else "The bundled components are developed by their respective authors.")
        return f"{TAFFISH} assembles and maintains the {_markdown(record['name'])} environment. {components}"
    if first_party:
        return f"{TAFFISH} develops and maintains this tool and its container images."
    packaging = f"{TAFFISH} maintains this package and its container images"
    url = next((u for u in urls if u.startswith("https://")), None)
    if not url:
        return packaging + "."
    if not _plain(upstream.get("name")):
        return f"{packaging} for the [upstream software]({url})."
    # A citation or a GitHub account alone does not identify a developer.
    if upstream.get("type") == "github" and upstream.get("repository") == "s-andrews/FastQC":
        author = "[Simon Andrews and contributors](https://github.com/s-andrews/FastQC)"
    else:
        author = f"the [{_markdown(title)} project]({url})"
    return f"{_markdown(title)} is developed by {author}. {packaging}."


def _guide(record, r_environment):
    # The bundle gate already verifies the chosen artifact. Never borrow another release's guide.
    info = _object(record.get("interface"))
    source = info.get("source")
    bundled = source == "bundled" and info.get("path") == interfaces.BUNDLE
    suffix = f"/{record['name']}/{record['version_id']}/rev-{info.get('revision')}/interface.zip"
    catalog = (source == "catalog" and _plain(info.get("path")).endswith(suffix)
               and _object(info.get("members")).keys() == {"interface.cwl", "review.json"})
    if ((bundled or catalog) and "status" not in info and interfaces.positive(info.get("revision"))
            and interfaces.positive(info.get("bytes")) and _matches("[a-f0-9]{64}", info.get("sha256"))):
        topic = "R and Rscript options" if r_environment else "commands and parameters"
        return f"**Usage guide** — Explore {topic}"
    return "**Documentation** — Find installation instructions and package help"


def render(version_record: dict, hold_reason: str | None = None, *,
           latest_state: str | None = None) -> tuple[str, str]:
    """Describe one verified Index recommendation, not necessarily Hub's latest."""
    if latest_state not in (None, "different", "absent", "aligned"):
        raise ValueError("invalid latest state")
    record = version_record
    name, version = record.get("name"), record.get("version_id")
    repo = _validate(name, version, record)
    meta, upstream = _object(record.get("meta")), _object(record.get("upstream"))
    title = _plain(upstream.get("name")) or name
    summary = (_plain(meta.get("summary")) or _plain(meta.get("description"))
               or f"TAFFISH container image for {title}.")
    short = textwrap.shorten(summary, width=100, placeholder="...")
    if short == "..." or any(c in short for c in "<>[]"):
        short = f"TAFFISH image for {name}"[:100]
    if len(short.encode()) > 100:
        short = short.encode()[:97].decode(errors="ignore").rstrip() + "..."
    c = record["container"]
    target = record["repository_slug"]
    repository_url = record["repository_url"]
    release = f"{repository_url}/blob/{record['source']['commit']}"
    hub = f"https://taffish.github.io/en/apps/{name}/{version}/"
    urls = _upstream_links(upstream, repository_url)
    first_party = upstream.get("type") in ("first-party", "taffish-flow")
    r_environment = first_party and upstream.get("repository") == target == "taffish/phylo-r"
    lines = [
        f"# {_markdown(title)}", "", _markdown(summary), "",
        _credit(record, title, urls, first_party, r_environment), "",
        "> If you find TAFFISH useful in your research, please "
        f"[cite our paper]({TAFFISH_PAPER}).", "",
        f"**TAFFISH {record['kind'].title()}** · `{name}` · `{version}`", "",
        f"📖 {_guide(record, r_environment)} on [TAFFISH Hub]({hub}).  ",
        f"📦 **Container images** — Also available on [GHCR]({repository_url}/pkgs/container/{repo}).  ",
        f"💻 **TAFFISH packaging** — [GitHub repository]({repository_url}) · "
        f"[Release README]({release}/README.md)", "",
        "[Website](https://taffish.com) · [TAFFISH on GitHub](https://github.com/taffish) · "
        "[TAFFISH Core](https://github.com/taffish/taffish)", "",
    ]
    included = readme.validate(record)
    if included is not None:
        lines += [readme.HEADING, "", included, ""]
    lines += ["## Recommended image", ""]
    if latest_state in (None, "different") and hold_reason is not None:
        lines += ["> **Compatibility notice:** `latest` still points to the legacy image. "
                  + _markdown(hold_reason), ""]
    elif latest_state == "different":
        lines += ["> **Version notice:** `latest` currently points to a different image. "
                  "Use the explicit version tag or digest below to pull the recommended image.", ""]
    elif latest_state == "absent":
        lines += ["> **Version notice:** This repository currently has no `latest` tag.", ""]
    lines += [
        "The `latest` tag may change as new versions are released. For reproducible research "
        "and long-term consistency, we recommend using an explicit version tag or pinning "
        "the image by digest.", "",
        "**Docker Hub**", "",
        "```sh", f"docker pull {target}:{version}", "```", "",
        "**GitHub Container Registry (GHCR)**", "",
        "```sh", f"docker pull {c['image']}", "```", "",
        "**Pin by digest**", "",
        "Docker Hub:", "",
        "```sh", f"docker pull {target}@{c['digest']}", "```", "",
        "GHCR:", "",
        "```sh", f"docker pull ghcr.io/{target}@{c['digest']}", "```", "",
        "**Supported platforms:** " + " · ".join(f"`{p}`" for p in sorted(c["platforms"])), "",
        "## Sources, licenses and citation", "",
        "- TAFFISH package license: " + (_markdown(record.get("license")) or "See release README."),
    ]
    if r_environment:
        lines.append(f"- Environment recipe: [{target}]({repository_url})")
        sources = f"{release}/docker/SOURCES.md"
        if included and f"]({sources})" in included:
            lines.append(f"- [Component sources and notices]({sources}). "
                         "R, packages and data retain their own licenses.")
    if urls:
        label = "Project" if first_party else "Upstream"
        lines.append(f"- {label}: " + ", ".join(f"<{url}>" for url in urls))
    for key, label in (("license", "Upstream license"), ("citation", "Citation"),
                       ("doi", "DOI"), ("pmid", "PMID")):
        if first_party and key == "license":
            if upstream.get(key) == record.get(key):
                continue
            label = "Project license"
        value = _markdown(upstream.get(key))
        if value:
            lines.append(f"- {label}: {value}")
    lines += [
        "", "See the release README and upstream notices for component terms and citation guidance.", "",
        "## Citing TAFFISH", "",
        "Han K et al. [TAFFISH: shell-native command-level reproducibility for bioinformatics]"
        f"({TAFFISH_PAPER}). *Bioinformatics*. 2026;42(12):btag825.",
    ]
    full = "\n".join(lines)
    if len(full.encode()) > 25000:
        raise ValueError("Overview too long; review attribution before publishing")
    return short, full
