"""Read public Tool descriptions without checking out or executing any App code."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
import os
import subprocess
import sys
import tempfile

from interface_state import fingerprint, releases
from interfaces import identity, key, require
from readme import HEADING, extract


# Frozen release -> direct child pairs reviewed in hubctl's release-exceptions.toml.
# The first three added package metadata. The last two changed the image workflow.
# No path is exempt, and these commits never replace the release as a file source.
REVIEWED_EDGES = {
    ("autodock-vina", "1.2.7-r1"): ("9e538ee4f34957d08241604824687e4b74e2d4c6",
                                   "6d4cee6d33ac996a09cb82b0759659651bec3851"),
    ("bamtools", "2.5.3-r1"): ("580ad7aa5e1e66b0eba2f075758195746db56b6f",
                              "fe8f1d051f21be02af26d34ebb34ce19d860c0c5"),
    ("bedtools", "2.31.1-r1"): ("f24ea4d406cb00de1ad5fd812f67008c1fc158c0",
                               "b5d1b8ad93b8035d1fd1bfdf5725b3d9908bc2e8"),
    ("meme-suite", "5.5.9-r1"): ("2dcd592accf2bf4edb6616f69d1f7c054b61f54d",
                                "4540a84730c669e7f82487c517d4fe4a4a64eb6e"),
    ("signac", "1.17.1-r2"): ("19d3b305a17308ab326b1c396b4a529f2560e524",
                             "c1a580a44742d47357ff25bb308ff0f7947ddc95"),
}


def reviewed_child(repo, record):
    url, name, version, command, release = identity(record)
    edge = REVIEWED_EDGES.get((name, version))
    if (edge and edge[0] == release and record["kind"] == "tool"
            and repo == url == f"https://github.com/taffish/{name}"
            and record["repository_slug"] == f"taffish/{name}" and command == f"taf-{name}"):
        return edge[1]
    return None


def verify(repo, ref, raw, record, paths, previous):
    """The raw download is only a hint. Prove its blob and each edge by Git tree."""
    with tempfile.TemporaryDirectory() as directory:
        def git(*args, data=None):
            return subprocess.run(
                ["git", "--no-replace-objects", *args], cwd=directory, input=data,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, capture_output=True,
                check=True, timeout=60).stdout

        git("init", "--bare", "--quiet")
        # No checkout or credential. Only changed sections need the commit and tree objects.
        git("fetch", "--quiet", "--filter=blob:none", "--no-tags", repo, ref)
        head = git("rev-parse", "--verify", "FETCH_HEAD^{commit}").decode().strip()
        release = record["source"]["commit"]
        anchor = previous["commit"] if previous else release
        expected = git("hash-object", "--stdin", data=raw).strip()

        def tree(commit):
            entries = {}
            for row in git("ls-tree", "-z", commit).split(b"\0")[:-1]:
                meta, name = row.split(b"\t", 1)
                entries[name] = meta
            mode, kind, blob = entries.pop(b"README.md").split()
            require(kind == b"blob" and mode in (b"100644", b"100755"), "irregular README")
            return entries, mode, blob

        other, mode, blob = tree(head)
        require(blob == expected, "README changed during observation")
        if ref != "refs/heads/main":
            require(head == release, "wrong release")
        if head != anchor:
            git("merge-base", "--is-ancestor", anchor, head)
            reviewed = reviewed_child(repo, record) if anchor == release and ref == "refs/heads/main" else None
            tip = head
            for line in git("rev-list", "--first-parent", "--parents", anchor + ".." + head).splitlines():
                edge = line.decode().split()
                require(len(edge) == 2 and edge[0] == tip, "not a single-parent chain")
                parent = edge[1]
                rest, perm, before = tree(parent)
                if tip == reviewed and parent == release:
                    require(mode == perm and before == blob, "reviewed edge changed the README")
                else:
                    require(rest == other and mode == perm and before != blob, "not a README-only change")
                tip, blob = parent, before
            require(tip == anchor, "different release ancestry")
        for path in paths:
            entry = git("ls-tree", "-z", release, "--", path)
            require(entry.startswith((b"100644 blob ", b"100755 blob "))
                    and entry.split(b"\t", 1)[1] == path.encode() + b"\0", "missing release file")
        return head


def scan(candidates, old, fetch, raw_url, *, retry=(), prove=verify):
    """One main read per Tool, plus release checks for newly discovered tags."""
    prior = {identity(row): row for row in releases(old)} if old else {}
    repos = {}
    for row in candidates:
        if row.get("kind") == "tool":
            repo = identity(row)[0]
            repos.setdefault(repo, {})[row["version_id"]] = row

    def observe(repo):
        versions = repos[repo]
        updates = {}

        def check(ref, release_row=None):
            try:
                raw = fetch(raw_url(repo, ref, "README.md"), 512 * 1024)
                if HEADING.encode() not in raw:
                    return
                text = raw.decode("utf-8")
                row = release_row
                if row is None:
                    # Do not apply the branch to the default, latest, or any other version by position.
                    meta = next(s for s in text.splitlines() if s.startswith("**TAFFISH Tool** · `"))
                    row = versions[meta.split("`")[3]]
                release = identity(row)
                previous = prior.get(release, {}).get("readme")
                paths = set()
                included = extract(text, row, on_link=paths.add)
                if not included or previous and previous["included"] == included:
                    return
                pin = prove(repo, "refs/heads/main" if ref == "main" else ref, raw, row, paths, previous)
                updates[fingerprint(release)] = dict(commit=pin, included=included)
            except (ValueError, OSError, HTTPException, subprocess.SubprocessError,
                    KeyError, StopIteration, IndexError) as exc:
                # Advisory only. Omit the update; the writer retains the last exact binding.
                if release_row is not None:
                    updates[fingerprint(identity(release_row))] = None  # retry the immutable source
                print(f"::warning::README not updated for {repo} at {ref} ({type(exc).__name__})",
                      file=sys.stderr)

        check("main")
        for row in versions.values():
            release = identity(row)
            if (release not in prior or key(release) in retry) and fingerprint(release) not in updates:
                check(release[-1], row)
        return updates

    with ThreadPoolExecutor(max_workers=6) as pool:
        result = {k: v for updates in pool.map(observe, sorted(repos)) for k, v in updates.items()}
    pending = sum(value is None for value in result.values())
    print(f"Tool READMEs: {len(repos)} repositories, {len(result) - pending} verified sections, "
          f"{pending} release reads pending.")
    return result
