"""Read-only GitHub observation for TAFFISH's interface catalog and bundled help."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from interfaces import (BUNDLE, MAIN, MAX_CATALOG, MAX_FILE, REPO, SCHEMA, SCHEMA_SHA, UNKNOWN,
                        catalog_entries, catalog_source, check_delivery, check_description,
                        check_progress, decode, digest, identity, key, matches, require, tag_version)
from interface_state import POLICY, baseline, bind, fingerprint, read, releases, write
import readme_source

API = "https://api.github.com/repos/taffish/interface-catalog/"
ERRORS = (KeyError, ValueError, TypeError, AttributeError, RecursionError, HTTPException, OSError)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def download(url, limit):
    headers = {"User-Agent": "TAFFISH-Index"}
    if url.startswith(API) and os.environ.get("GH_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GH_TOKEN"]
    request = urllib.request.Request(url, headers=headers)
    client = urllib.request.build_opener(NoRedirect())
    for attempt in range(3):
        try:
            with client.open(request, timeout=20) as response:
                require(response.status == 200, "expected HTTP 200")
                data = response.read(limit + 1)
                require(0 < len(data) <= limit, "invalid download size")
                if "Content-Length" in response.headers:
                    require(len(data) == int(response.headers["Content-Length"]), "truncated response")
                return data
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise FileNotFoundError(url) from exc
            if attempt == 2 or exc.code not in (408, 429, 500, 502, 503, 504):
                raise
        except (OSError, HTTPException):
            if attempt == 2:
                raise
        time.sleep(2**attempt)


def raw_url(repo, commit, path):
    slug = repo.removeprefix("https://github.com/")
    return f"https://raw.githubusercontent.com/{slug}/{commit}/" + urllib.parse.quote(path)


def remote_refs(ref):
    return subprocess.check_output(["git", "ls-remote", "--exit-code", REPO + ".git",
                                    ref, ref + "^{}"], text=True, timeout=60,
                                   env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})


def resolve(selector, fetch=download, lookup=remote_refs):
    ref = MAIN if selector in ("main", MAIN) else selector
    if selector == "latest-release":
        release = decode(fetch(API + "releases/latest", 2 * 1024**2))
        require(release["draft"] is False and release["prerelease"] is False, "not a stable Release")
        ref = "refs/tags/" + release["tag_name"]
    tag_version(ref)
    refs = {}
    for line in lookup(ref).splitlines():
        sha, name = line.split("\t")
        require(matches("[a-f0-9]{40}", sha) and name in (ref, ref + "^{}") and name not in refs,
                "unexpected Git ref response")
        refs[name] = sha
    require(ref in refs and (ref != MAIN or len(refs) == 1), "missing or invalid Git ref")
    return ref, refs.get(ref + "^{}", refs[ref])


def tree(commit, fetch):
    doc = decode(fetch(API + "git/commits/" + commit, 2 * 1024**2))
    tree_id = doc["tree"]["sha"]
    require(doc["sha"] == commit and matches("[a-f0-9]{40}", tree_id), "expected a commit and its tree")
    result = decode(fetch(API + "git/trees/" + tree_id + "?recursive=1", 64 * 1024**2))
    require(result["sha"] == tree_id and result["truncated"] is False, "incomplete Catalog tree")
    return doc["committer"]["date"], {
        item["path"]: item["sha"] for item in result["tree"]
        if item["mode"] == "100644" and item["type"] == "blob" and matches("[a-f0-9]{40}", item["sha"])}


def observe(root, ref, commit, fetch=download, *, full=False):
    """Reuse exact, previously verified blobs only. No App checkout or App requests here."""
    base, index, prior, state = baseline(root)
    before = index.get("interface_source")
    pinned = lambda path, size: fetch(raw_url(REPO, commit, path), size)
    require(digest(pinned(SCHEMA, 256 * 1024)) == SCHEMA_SHA, "unrecognized Catalog schema")
    raw = pinned("catalog.json", MAX_CATALOG)
    committed_at, blobs = tree(commit, fetch)
    source = catalog_source(ref, commit, raw, committed_at)
    entries = catalog_entries(raw)
    check_progress(before, prior, source, entries)
    if index:
        # Check exact App identity even before the first bundle scan.
        cached = state.get("bundles") or {
            key(identity(row)): {"id": fingerprint(identity(row)), "value": UNKNOWN}
            for row in releases(index)}
        bind(index, entries, cached, strict=True)
    previous = {}
    if before and not full:
        if before["commit"] == commit:
            previous = blobs
        elif prior:
            try:
                _, previous = tree(before["commit"], fetch)
            except ERRORS:
                print("Previous Git tree unavailable; checking all deliveries.", file=sys.stderr)
    require(SCHEMA in blobs and "catalog.json" in blobs, "expected regular catalog files")
    verify = []
    for name, row in entries.items():
        paths = [row[k]["path"] for k in ("interface", "review", "archive")]
        require(all(p in blobs for p in paths), f"missing or irregular catalog files: {name}")
        if row != prior.get(name) or any(previous.get(p) != blobs[p] for p in paths):
            verify.append(row)
    with ThreadPoolExecutor(max_workers=3) as pool:
        for _ in pool.map(lambda row: check_delivery(row, pinned), verify):
            pass
    print(f"Verified {ref} at {commit}: {len(verify)} checked, {len(entries) - len(verify)} unchanged.")
    return dict(policy=POLICY, base=base, source=source, manifest=raw.decode("utf-8"))


def scan_bundles(root, plan, fetch=download, *, readmes=False):
    base, index, _, state = baseline(root)
    require(plan["schema_version"] == "taffish.index.plan/v1"
            and matches("[a-f0-9]{64}", plan["plan_id"]), "expected a frozen plan")
    candidates = list(plan["accepted"]) + [task["record"] for task in plan["tasks"]]
    observed = {}
    pending = {}
    for row in candidates:
        release = identity(row)
        token = fingerprint(release)
        prior = state.get("bundles", {}).get(key(release))
        if prior and prior["id"] == token and prior["value"] != UNKNOWN:
            observed[token] = prior["value"]
        else:
            pending[token] = release

    def scan(release):
        repo, _, _, _, commit = release
        try:
            try:
                data = fetch(raw_url(repo, commit, BUNDLE), MAX_FILE)
            except FileNotFoundError:
                # A stale CDN, private repository or missing commit is not proof of absence.
                fetch(raw_url(repo, commit, "taffish.toml"), 2 * 1024**2)
                return None
            return check_description(data, release)
        except ERRORS as exc:
            print(f"::warning::Unresolved bundled interface: {key(release)} ({type(exc).__name__})",
                  file=sys.stderr)
            return UNKNOWN

    with ThreadPoolExecutor(max_workers=6) as pool:
        for token, result in zip(pending, pool.map(scan, pending.values())):
            observed[token] = result
    print(f"Bundled help: {len(pending)} checked, {len(observed) - len(pending)} unchanged.")
    receipt = dict(policy=POLICY, base=base, plan_id=plan["plan_id"], bundles=observed)
    if readmes:
        retry = read(root / "reports/latest.json").get("readme_retry", []) if index else []
        receipt["readmes"] = readme_source.scan(candidates, index, fetch, raw_url, retry=retry)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index-dir", type=Path, default=Path("index"))
    parser.add_argument("--output", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--ref", help="main, refs/tags/<tag>, or latest-release")
    mode.add_argument("--plan", type=Path, help="check bundled interfaces instead of the Catalog")
    parser.add_argument("--readmes", action="store_true", help="also observe versioned Tool README sections")
    parser.add_argument("--full", action="store_true", help="recheck every catalog delivery")
    args = parser.parse_args()
    try:
        if args.plan:
            require(not args.full, "--full is for the Catalog")
            doc = scan_bundles(args.index_dir, read(args.plan), readmes=args.readmes)
        else:
            require(not args.readmes, "--readmes requires --plan")
            ref, commit = resolve(args.ref or os.getenv("TAFFISH_INTERFACE_REF") or "main")
            doc = observe(args.index_dir, ref, commit, full=args.full)
        write(args.output, doc)
    except ERRORS + (subprocess.SubprocessError,) as error:
        print(f"Interface observation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
