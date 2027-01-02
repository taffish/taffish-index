# taffish-index

[English](README.md) | [中文](README.cn.md)

`taffish-index` is the static package index repository for TAFFISH Hub.

It scans TAFFISH app repositories in the `taffish` GitHub organization, validates
their `taffish.toml` metadata and release tags, generates JSON index files, and
commits those generated files back to this repository.

Local `taf` commands use this repository as the cloud index source for package
discovery and installation.

## Table of Contents

- [Role in TAFFISH Hub](#role-in-taffish-hub)
- [Generated Files](#generated-files)
- [Index Format](#index-format)
- [Package Discovery](#package-discovery)
- [Trust Gate](#trust-gate)
- [Optional Metadata](#optional-metadata)
- [GitHub Automation](#github-automation)
- [Docker Hub mirror](#docker-hub-mirror)
- [Local Test](#local-test)
- [Configuration](#configuration)
- [Related Repositories](#related-repositories)
- [License](#license)
- [Status](#status)

## Role in TAFFISH Hub

TAFFISH Hub is currently GitHub-based. The index repository is the bridge between
GitHub app repositories and the local `taf` package manager:

1. App repositories publish versioned tags such as `v0.1.0-r1`.
2. `taffish-index` scans the organization and validates app metadata.
3. The builder writes static JSON files under `index/`.
4. Users run `taf update` to cache the latest index locally.
5. `taf search`, `taf info`, and `taf install` resolve packages from that cached index.

The official index URL is:

```text
https://raw.githubusercontent.com/taffish/taffish-index/main/index/index.json
```

TAFFISH `0.2.0` can also read a mirrored index through runtime config:

```toml
[index]
url = "https://gitee.com/taffish-org/taffish-index/raw/main/index/index.json"

[[source.rewrite]]
from = "https://github.com/taffish/"
to = "https://gitee.com/taffish-org/"
enabled = true
```

`taf update` reads `[index].url`; `taf install` applies `source.rewrite` when
cloning app repositories. Mirror operators must keep compatible repositories,
release tags, and the same index schema.

This repository does not build container images. Image builds belong to each app
repository.

## Generated Files

The index builder writes:

```text
index/index.json
index/packages/<package>.json
index/commands/<command>.json
index/gate-state.json
index/default-selection.json
index/interface-state.json
index/reports/latest.json
index/reports/<timestamp>.json
```

`index/index.json` is the full index. Split package and command files are written
for consumers that want smaller lookups.

`index/gate-state.json` is internal builder state. It preserves exact per-backend
gate results and retry markers for new and failed versions so a later run can
reuse matching passed work. Its additive `observations` ledger also freezes the
first successfully aggregated source ref, source commit, image name, and observed
digest for every planned container release, including releases that fail inspect
or required smoke. Package-manager clients do not consume this file.

Report files record scan warnings, required trust-gate failures, and advisory
backend failures under `advisory_failed`. That compatibility total retains all
known current and superseded release failures. `latest_advisory_failed` and
`historical_advisory_failed` partition the same evidence so current package
health can be read without erasing immutable historical results. Failed new
versions are not added to the main index; maintainers inspect reports and fix
the app repository before the version can become installable.

The latest bucket is intentionally fail-closed: it includes accepted package
latest failures, not-yet-accepted current candidates, and infrastructure or
otherwise unclassified advisory failures. It is therefore a current/unresolved
health count, not a promise of exactly one entry per accepted package.

Staged reports retain the existing `failed`, `rejected`, and `warnings` fields
and add `policy`, the compatibility `advisory_failed` count/array, and the
additive latest/historical count/array pairs. The invariant is
`advisory_failed = latest_advisory_failed + historical_advisory_failed`.

Known-bad immutable releases can be listed in `rejected-releases.toml`. Rejected
versions are skipped before digest or smoke gates run, are not added to the main
index, and are reported separately from transient trust-gate failures.

Generated files are committed intentionally. They are the published static index
that `taf` can download without requiring a custom Hub backend server.

## Index Format

Current schema identifier:

```json
"schema_version": "taffish.index/v1"
```

Top-level fields include:

| Field | Purpose |
| --- | --- |
| `schema_version` | Index schema identifier. |
| `generated_at` | UTC generation timestamp. |
| `organization` | Scanned GitHub organization, normally `taffish`. |
| `counts` | Summary counts for packages, versions, commands, repositories, warnings, required failures, total/latest/historical advisory failures, and known rejected releases. |
| `packages` | Package records keyed by package name. |
| `commands` | Command lookup records keyed by base command name. |
| `repositories` | Repository lookup records keyed by `owner/repo`. |
| `warnings` | Non-fatal scan or validation warnings. |
| `interface_source` (optional) | Verified, pinned help-v1 catalog source; see below. |

Each package record contains a `versions` object keyed by version id, such as
`0.1.0-r1`. The `latest` field is the default install recommendation, selected
using the release policy below. The optional `recent_at` and
`recent_version` fields identify the most recently published accepted release
for registry display and sorting.

Each version record contains package metadata, runtime flags, dependency
metadata, platform constraints, optional human-facing meta fields, source ref
information, optional publication time metadata, optional container metadata,
optional smoke metadata, trust status, and optional upstream metadata.

### One interface per App release

The Index stays `taffish.index/v1`. Clients can ignore the new fields.
An old Index may omit interface data or contain only `interface_catalog.manifest_url`.
The first successful Catalog v2 join replaces that legacy pointer; the two formats never mix.
Interface availability does not affect App admission, defaults, dependency pins or smoke.

- `interface_source` identifies a single Catalog snapshot: `repository`, `schema_version: 2`,
  `profile: "help-v1"`, `ref`, `version` (null for main, otherwise the tag), `commit` (full SHA)
  with `committed_at` (UTC commit time), and `manifest` (`path: "catalog.json"`, `bytes`, `sha256`).
  The Index generation time is not a Catalog version.
- `packages.<name>.versions.<version_id>.interface` (also in the package shard) has one
  selection. Resolve a shard with the global source **from the same Index snapshot**.

| Value | Meaning and retrieval |
| --- | --- |
| `source: "bundled"` | Use `docs/interface.cwl` from the App's `repository_url` at its own `source.commit`. |
| `source: "catalog"` | Get only this revision's `interface.zip` from the global repository at `interface_source.commit`. |
| `null` | Confirmed missing from both sources. |
| `{"status":"unknown"}` / `{"status":"conflict"}` | Unresolved bundled observation / contradictory evidence. No usable selection. A missing field in older data is not proof of absence either. |

Both selections include the positive integer `revision`, repository-relative `path`, byte count
`bytes` and lowercase `sha256`. For a Catalog selection, `members` maps `interface.cwl` and
`review.json` to their individual `bytes` and `sha256`. Use
`https://raw.githubusercontent.com/<owner>/<repo>/<commit>/<path>` with URL-encoded path
segments. Verify the payload before decoding, then both members before use. Neither a branch nor
a tag is a download pin. The client need not download the whole catalog or resolve a Release.

Match repository, App, full version including `-rN`, wrapper command and App release commit.
Within that identity choose the higher description revision. On a tie prefer bundled only for
identical CWL. A mismatch prevents promotion of the candidate snapshot. Unindexed entries
are counted, never attached to adjacent versions. A network error is not a missing description.

### Tool README excerpts

A Tool version may carry a `readme` object. Its `commit` identifies the root
README.md and `included` contains the English body of `## What's Included`.
Write the section once, after the Tool name, full package version and navigation
and before `## Installation`. Use paragraphs, flat dash lists, pipe tables with
headers and outer pipes, bold, inline code and relative links to regular files
in the repository. The UTF-8 body must fit in 12 KiB both before and after file
links expand to URLs pinned to `source.commit`.

Normal plans use `--readmes` to include these observations in the existing
digest-checked plan artifact. New releases can supply their tagged README.
For main, the observer matches the exact package and version and checks the
blob and every intervening Git tree. Each commit must have one parent.
Only the contents of the regular root README.md may change, preserving its
mode. [Five reviewed historical commits](scripts/readme_source.py) are
accepted only as direct children of their exact releases, with the same
README blob and mode. The repository, Tool, command, version and both commit
IDs must match. All later commits follow the usual README-only rule. File
links still resolve against the original release.
If a check fails, the last verified excerpt for that release stays in place.
The report lists failed first reads of tags in `readme_retry` for the next
normal scan. Backfill and retry runs retain existing excerpts and defer new
ones. Older records without excerpts and Flows keep their original behavior.
This display data has no role in installation, selection, images or tests.

TAFFISH Hub shows the excerpt on the matching version page. Docker Hub shows
the recommended version's excerpt before Recommended image. Release README
still links to the tagged commit. The mirror compares rendered descriptions,
so a documentation commit alone or a change to a non-default excerpt does
not trigger incremental reconciliation.

### Default install recommendation

- A verified GitHub Release **Latest** takes priority over version ordering,
  including an intentionally lower maintenance version. It must already be
  accepted by the index and have no current required-gate/source failure.
- GitHub `prerelease=true`, drafts, and unknown release channels never become
  defaults. Accepted prereleases remain in `versions` for explicit installation.
  Strings such as `alpha`, `a.7.10`, or `rc` do not determine release channels.
- If GitHub Latest is not yet accepted or is rejected/failing, retain the previous
  recommendation only while its identity, channel and required gates remain valid.
  With no valid previous recommendation, leave the default unset.
- Only a confirmed absence of GitHub Latest enables automatic fallback. Strict
  SemVer numeric identifiers compare numerically (`a.7.10 > a.7.3`), while
  nonnumeric identifiers keep SemVer lexical precedence. Other vendor names use
  natural numeric-run ordering; app releases compare numerically (`r10 > r2`).
  Tag-only legacy releases remain eligible unless known
  to have been prereleases/drafts. Backfill retains its existing version ordering.
- API/transport failures are not absence: preserve only a verified previous
  recommendation. On first migration, an old `latest` alone is not evidence of a
  stable channel. If it cannot be verified, leave the default unset and warn.
  If listing tags fails, even a successful Latest lookup cannot switch the
  recommendation. Independently fetched Release channels can still disqualify
  the previous choice. Matching failures and previous recommendations ignores
  repository name case. Reports preserve the original spelling.

Package `latest` and command `version` agree while the command name is unchanged.
If a release renames its command, old command lookups remain limited to eligible
versions actually providing that command; they do not become aliases for the new
command. An unset default is JSON
`null`; the package, command lookup and explicit versions remain available. The
public schema and version-record fields are unchanged. `recent_version` still
describes publication recency, independently of the install recommendation.

`default-selection.json` is an internal channel cache, not a client API. Selection
inputs and previous pointers are frozen into the plan; aggregate does not query
GitHub again. The staged builder publishes this cache atomically with the index.
Changing only a Release channel/Latest does not invalidate image or smoke caches.
Health reports and routine advisory retries follow the existing version ranking.
When GitHub Latest selects a lower release, deterministic advisory smoke failures
on that release remain historical. Routine scans retain them and maintainers can
retry them with `--retry-failed`. After a rename, the package command follows
its selected version. Installed command alias selection remains a client decision.

## Package Discovery

A repository is considered a TAFFISH app when:

- A root-level `taffish.toml` exists.
- Required `taffish.toml` sections and fields are present.
- `[package].name` is a valid TAFFISH project name.
- `[package].kind` is `tool` or `flow`.
- `[package].main` points to an existing `.taf` file.
- `docs/help.md` exists.
- `[repository].url` is a GitHub repository URL.
- `[repository].url` matches the scanned repository.
- `[command].name` starts with `taf-`.
- Release tags use `v<version>-r<release>`.

The compatibility builder prefers release tags and can explicitly include
default branch snapshots for development use. The staged production pipeline
indexes immutable release tags only; branch snapshots never enter its durable
multi-backend observation ledger.

### Discovery failures and reuse

Each staged scan queries tags, releases and Latest, then reads and validates
the TOML at the pinned commit. For accepted releases the scanner can reuse
existence checks for the entry point, help and Dockerfile at the exact same
repository, commit and path. `--force-recheck` probes those paths again.
Requests have connection, transfer and retry limits. A missing default-branch
TOML skips an ordinary repository. Transport errors, unexpected HTTP responses
and a missing release TOML produce diagnostics. A known tag move is a source
failure even if the new manifest cannot be parsed. The original snapshot
survives and the affected version is excluded from default selection.

A container without `[smoke]` fails individually during planning. Platform
inspection uses the first resolved image digest and retains it even on platform
failure. Temporary discovery gaps preserve retries backed by observations.
Removing an observation requires a matching rejection, including its optional
ref, and records the reason in the report.

## Trust Gate

The staged builder checks both the previous `index/index.json` and the internal
`index/gate-state.json` for each `repository + version_id`:

- If the version already exists and its release tag still points to the same
  commit, the accepted record is reused by default. This keeps routine runs
  focused on new releases, unfinished evidence, required failures, and
  deterministic advisory failures on each package's currently accepted latest
  release rather than repeatedly executing superseded advisory failures. A
  not-yet-accepted newer release does not demote the current accepted latest.
- After the tags API resolves a release commit, every manifest and required-file
  read is addressed through that SHA, so a tag move during the scan cannot mix
  one commit identity with another commit's metadata. A missing or malformed
  release commit SHA produces a warning and no record; it never falls back to
  reading through the movable tag.
- Reused records preserve cached container, smoke, and trust evidence while
  refreshing safe parsed metadata such as dependencies, platform constraints,
  meta, and upstream fields.
- `--backfill` plans unchanged historical records for the matrix but still
  reuses identity-matching passed backend results. It is the controlled way to
  fill missing backend coverage. Legacy trust-v1 evidence does not contain the
  complete v2 identity, so an explicit legacy backfill re-runs every configured
  backend instead of relabeling the old pass.
- `--backfill --backfill-limit N` bounds only newly selected legacy releases to
  `1-50`. New releases, persistent retries, and enrolled evidence refreshes are
  always added independently and do not consume that quota. Selection is
  deterministic and ranks every package's newest release first, then its older
  releases; persisted v2 evidence automatically advances the next batch.
- `--force-recheck` also plans unchanged records, but disables gate-result cache
  reuse and re-runs digest and smoke work. It is intentionally not the default.
- `--retry-failed` is a manual retry-only mode. It plans only releases with an
  exact current `failed`/`not_checked` backend result or a persisted retry marker,
  while excluding unrelated new releases, legacy backfill, and pure policy
  refreshes. The latest exact gate-state result takes precedence over older public
  evidence, and already passed backends are still reused independently. Unlike
  routine mode, this explicit command includes matching failures from both latest
  and historical releases.
- A release tag that changes commit is rejected even under `--force-recheck`;
  force only disables reuse and never weakens immutable-release validation. The
  last accepted commit remains in the stable index, so the moved tag continues
  to fail on later runs instead of being rediscovered as a new release.
- If a previously indexed version is missing from the current scan, the builder
  preserves the previous record and reports a warning until the version is
  explicitly listed in `rejected-releases.toml`.
- When an accepted same-source version is scheduled for backfill or retry, its
  last accepted record remains the stable fallback until the replacement passes
  every required gate. Inspect or required-smoke failures are still reported;
  `gate-state.json.retry_tasks` carries those failures into later routine runs so
  they are retried instead of disappearing from the next report. A required pass
  clears the marker; explicitly rejecting the immutable release removes it.
- A release does not need to enter the public index before immutability begins.
  Once an aggregate completes, `gate-state.json.observations` keeps the first
  identity seen for every planned container task. A later run may fill a digest
  that was initially unavailable, but it cannot replace an existing source ref,
  source commit, image name, or digest. Malformed or conflicting observation
  state fails closed. An explicit `rejected-releases.toml` entry is the supported
  removal path, including when the rejected release is absent from that day's scan.

For containerized apps, the staged gate:

1. validates metadata and creates a deterministic plan;
2. inspects image digests and platform manifests with Docker buildx, rejecting a
   same-release image tag whose digest changed;
3. runs the same version-level smoke contract with Docker, Podman, and Apptainer;
4. strictly validates all plan, manifest, and backend result artifacts;
5. accepts the version when every required backend passes and reports advisory
   failures without turning them into required failures.

The initial `multibackend-1` policy is deliberately gradual. The backend declared
by `[smoke].backend` is required; for the current app corpus that backend is
Docker. The other configured backends, currently Podman and Apptainer, are
advisory. Their failures appear in `advisory_failed` and in per-backend evidence
but do not remove an otherwise accepted version. Changing this required/advisory
contract requires an explicit policy-generation change. Routine runs retain and
report an exact historical advisory `failed` result with
`failure_kind = "smoke"` without executing that superseded release again;
`prepare`, `runtime`, `not_checked`, identity changes, and latest-release
failures remain eligible for routine work.

Docker/Podman smoke runs use `--network none`, do not mount the repository, and
do not receive GitHub tokens or secrets. Their image pull gets one bounded retry
for non-timeout failures. Command diagnostics preserve both the beginning and
terminal error while remaining bounded. Apptainer uses a clean contained
environment and a digest-pinned, read-only temporary SIF. Every Apptainer smoke
command receives a unique disk-backed work directory for its contained HOME,
`/tmp`, and `/var/tmp`; the directory is deleted after that command, including on
failure. This avoids the small in-memory session directory without granting a
writable image or repository bind. Apptainer smoke is accepted only when the
runner's native platform matches the planned platform; it is not silently labeled
as cross-architecture emulation. The current Action policy runs smoke on
`linux/amd64`; inspecting an image that also publishes `linux/arm64` does not
prove that backend smoke passed natively on arm64.

Passed backend results are reusable only when the full cache identity matches:
task id (`repository + version_id`), source commit, image digest, smoke SHA-256,
backend, platform, and policy generation. Runtime and runner versions are stored
as evidence but are not automatic cache invalidators. Partial successes for a
failed new version remain in `gate-state.json`, and inspect/required failures are
listed in its internal `retry_tasks` array. The next run repeats only work whose
identity is missing or no longer matches while still retrying marked releases.
For the same identity, an exact `failed` or `not_checked` gate-state result is
newer than a public-index pass and vetoes that fallback until the backend runs
successfully again.

The observation ledger is persisted transactionally by `aggregate`, the only
writer. If an Action, artifact, or required-backend infrastructure failure stops
the workflow before aggregate completes, no new observation can be committed;
the failed workflow remains the operational evidence, and the next aggregate
that completes establishes the persistent baseline. This boundary avoids a
partial write but cannot manufacture durable state from a run that never reached
the writer.

The main index keeps passed or previously accepted versions. It is not a
destructive mirror of the current GitHub scan; it is an append-oriented stable
ledger. If a version disappears from a scan because of transient GitHub raw/API
failures, repository visibility issues, or accidental deletion, the previous
record is preserved and reported for maintainer review. Gate failures are
written to `index/reports/latest.json` and timestamped report files. Known-bad
immutable releases listed in `rejected-releases.toml` are skipped and reported
under `rejected` instead of being re-smoked on every run. `taf update` and
`taf install` consume the stable main index, while maintainers use reports to
fix failed app releases.

Previously accepted versions may not have full multi-backend evidence until a
controlled `--backfill` or `--force-recheck` run. Historical records are not
backfilled by default, preserving install stability and bounded routine runtime.
The bounded form is recommended for staged migration; bare `--backfill` remains
an unlimited compatibility mode.

Current container metadata shape:

```json
"container": {
  "image": "ghcr.io/taffish/my-tool:0.1.0-r1",
  "dockerfile": "docker/Dockerfile",
  "image_tag": "0.1.0-r1",
  "image_tag_matches_version": true,
  "digest": "sha256:manifest-list-digest",
  "platforms": ["linux/amd64", "linux/arm64"],
  "platform_digests": {
    "linux/amd64": "sha256:...",
    "linux/arm64": "sha256:..."
  }
}
```

Current smoke result shape:

```json
"smoke": {
  "backend": "docker",
  "timeout": 60,
  "exist": ["samtools"],
  "test": ["samtools --help"],
  "status": "passed",
  "checked_at": "2026-05-12T08:00:00Z",
  "backend_used": "docker",
  "policy_generation": "multibackend-1",
  "platform": "linux/amd64",
  "required_backends": ["docker"],
  "advisory_backends": ["podman", "apptainer"],
  "backend_results": {
    "docker": {
      "status": "passed",
      "checked_at": "2026-05-12T08:00:00Z",
      "platform": "linux/amd64",
      "runtime_version": "Docker version ...",
      "runner_image": "ubuntu24/...",
      "policy_generation": "multibackend-1",
      "source_commit": "0123456789abcdef...",
      "image_digest": "sha256:...",
      "smoke_sha256": "...",
      "provenance": "taffish-index",
      "failure_kind": null,
      "message": null
    }
  }
}
```

The fields through `backend_used` are retained for compatibility. The staged
pipeline adds the policy, platform, required/advisory lists, and deterministically
keyed `backend_results`. Legacy records without staged evidence keep the original
shape until they are processed by the new pipeline.

## Optional Metadata

`taffish.toml` can include dependencies, platform constraints, human-facing
meta fields, smoke metadata, and upstream source metadata.

TAFFISH `0.8.1` documents `[meta]` and `[upstream]` as optional ecosystem
metadata. New public Hub apps should provide them when useful, while old
immutable releases can have display metadata and existing upstream attribution
metadata supplemented with `metadata-overrides.toml`.

Example:

```toml
[dependencies]
taf-dep-tool = "0.1.0-r1"
taf-x = ["0.1.0-r1", "0.1.0-r2"]

[platform]
os = "linux,darwin"
arch = "amd64,arm64"
container = "required"       # optional|required|forbidden
min_cpus = 2
min_memory_mb = 4096

[meta]
domain = "bio"
category = "clustering"
keywords = ["sequence", "identity", "cd-hit"]
summary = "Sequence clustering toolkit for reducing redundancy in biological sequence datasets."

[smoke]
backend = "docker"
timeout = 60
exist = ["cd-hit"]
test = ["cd-hit -h"]

[upstream]
name = "CD-HIT"
type = "github"              # official|github|gitlab|archive|docker|apt|conda|other
url = "https://github.com/weizhongli/cdhit"
homepage = "https://github.com/weizhongli/cdhit"
repository = "weizhongli/cdhit"
release_url = "https://github.com/weizhongli/cdhit/releases"
docker_image = "quay.io/biocontainers/cd-hit:4.8.1"
version = "4.8.1"
license = "GPL-2.0"
citation = "Fu et al. 2012"
doi = "10.1093/bioinformatics/bts565"
pmid = "23060610"
```

Dependencies:

- Keys must be base taf command names, such as `taf-fastqc`.
- Values may be a version id string or an array of version id strings.
- Arrays mean every listed version is required. They are not alternatives.

Platform:

- `os` and `arch` are comma-separated token lists.
- `container` defaults to `optional`.
- `min_cpus` and `min_memory_mb` must be positive integers when present.

Meta:

- `domain` is a broad domain token such as `bio`, `ml`, `chem`, `devops`, or `general`.
- `category` is the primary category token used for Hub filtering and browsing.
- `keywords` are trimmed, lowercased search terms used to improve package discovery.
- `category` and `categories` accept simple filter tokens made of letters,
  digits, `.`, `_`, `-`, `+`, and `&`.
- Unlike category identifiers, `keywords` accept printable Unicode text and
  punctuation. Scientific names and phrases such as `Moran's I`, `Moran’s I`,
  `5′ UTR`, `Cα`, `ka/ks`, `cut&run`, and `multiple sequence alignment` are
  valid. Tabs, newlines, and other control characters are rejected.
- `summary` is a short human-facing description for Hub pages and repository metadata.
- `categories` and `description` are accepted Hub-side aliases. The index
  normalizes `category` into `categories` and `summary` into `description`, then
  emits both forms for compatibility.
- New app releases should prefer native `[meta]` in `taffish.toml`.
- Existing immutable release tags can be supplemented through `metadata-overrides.toml`.

Upstream:

- Recognized fields are `name`, `type`, `url`, `homepage`, `repository`,
  `release_url`, `docker_image`, `version`, `license`, `citation`, `doi`, and
  `pmid`.
- `repository` is the canonical upstream repository field. `repo` is also
  accepted as a compatibility alias and is normalized to `repository` in JSON
  output.
- Empty or unknown upstream fields are ignored.
- Missing upstream metadata is omitted from JSON rather than represented as
  `null`, `none`, or `"not provided"`.
- `metadata-overrides.toml` may supplement `license`, `citation`, `doi`, and
  `pmid` on records that already have upstream data, but it does not create a
  new upstream object.

Smoke:

- Containerized projects must define `[smoke]`.
- `backend`, when present, must be `docker`, `podman`, or `apptainer`; missing `backend` defaults to `docker`.
- `timeout`, when present, must be a positive integer; missing `timeout` defaults to `60`.
- `exist` and `test`, when present, must be arrays of non-empty strings.
- `exist` and `test` cannot both be empty.
- In `exist` and `test`, the exact scaffold values `TODO` and `TODO --help` are
  rejected (case-insensitive, ignoring surrounding whitespace). Commands such as
  `autodock4 --help` remain valid.
- Smoke commands are run by the index automation, not by local `taf check`.
- `test` entries are TOML strings and are executed through `sh -c` inside the
  smoke container. TOML escapes such as `\"` are supported, but shell snippets
  that need nested quoting are easier to read when the inner command uses single
  quotes, for example `test = ["python -c 'import vina, rdkit'"]`.

## GitHub Automation

[Build TAFFISH index](.github/workflows/build-index.yml) is scheduled for
**minute 17 of every hour**. Each scheduled run starts a routine App update and
catalog check, even immediately after a manual publication.
[GitHub may delay or drop scheduled runs](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule).
Neither scheduled nor manual requests cancel running updates. A new request may
still replace a pending request in its concurrency group.

On scheduled runs, `plan` checks the committer timestamp of the most recent
commit on `main` that changed `index/reports/latest.json`. If the report is at
least **30 hours** old, the job posts a warning in its summary and annotations.
A failed lookup or invalid timestamp also produces a warning. Updates continue
in all cases. The first publication needs no history. Manual runs skip this
check. A missed run cannot emit a warning.

| Run | App index | Interface catalog |
| --- | --- | --- |
| Scheduled or manual defaults | Routine update | Verify the catalog. A failed check warns and the App update continues. |
| Manual: `catalog_only=true` | Skip all App jobs; do not write the index or cancel a running index update. | Run the same check; a failed verification **fails the run**. |
| Manual: `backfill_limit` from 1 to 50 | Backfill a bounded batch of legacy releases. | Skip. |
| Manual: `retry_failed=true` | Retry exact current failed/not-checked evidence across latest and historical releases. | Skip. |

The three manual options are mutually exclusive. To check only the catalog,
select `catalog_only` (off by default), leave `backfill_limit` blank and `retry_failed` off.
Routine App updates do not repeatedly retry matching advisory smoke failures on superseded releases.

The App index pipeline has four stages driven by `scripts/index-phase.lisp`:

1. `plan` scans repositories, applies overrides/rejections/history rules, and
   uploads an immutable plan artifact.
2. `inspect` verifies the plan and inspects image digests/platform manifests,
   then uploads a manifest artifact.
3. `smoke` runs Docker, Podman, and Apptainer as three matrix jobs. Each backend
   receives its own standard `ubuntu-24.04` runner and uploads one result artifact.
4. `aggregate` downloads the App pipeline artifacts, performs strict identity and coverage
   validation, transactionally replaces `index/`, and is the only job allowed to
   commit and push.

With zero container tasks, the read-only plan runner emits the standard empty
manifest and three backend results. The dedicated inspect and smoke runners
are skipped. Both routes use the same aggregation and publication checks.
Partial reruns download each artifact by its producer attempt within the same run.
Artifacts expire after one day. If attempts are unavailable, artifacts have
expired or main has moved, start a fresh full update from main.

Before scanning, the [independent verifier](scripts/check-index-bundle.py) checks
the production bundle with `--preflight`. It can warn and skip recoverable result
or retry cache damage in the old bundle only when the separate observation ledger
passes validation. After aggregation, `--previous` compares both snapshots and
strictly checks new caches, JSON, counts, shards, recommendations, pinned
dependencies, dated reports, source and image identity, and the catalog pointer.
Public v2 evidence must agree with the accepted source, image, platform, smoke
inputs and required backend results. A failed internal retry can coexist with
previously accepted public evidence. Conflicting ownership, duplicate versions,
unexplained removals, lost platform digests or residual state for rejected tasks
block publication. The aggregate summary shows failures, rejections, warnings,
pending retries and the publication outcome.

### Notify Hub after publication

After a successful push of a new Index from the official repository's `main`,
the separate `notify-hub` job asks the
[Hub workflow](https://github.com/taffish/taffish.github.io/actions/workflows/hub-pages.yml)
to check the latest Index. Catalog-only checks, runs without a new commit and failed
pushes send no request. A published update with zero container tasks still qualifies.
Hub compares the content and runs its own validation and deployment. An accepted
request does not confirm deployment. A failed notification leaves the Index in
place and Hub still checks at minute 43 of each hour.

For one-time setup, first deploy the workflow supporting `index_refresh` on Hub's
`main` and confirm `HUB_PAGES_ENABLED=true`.

1. Register a dedicated private [GitHub App](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app)
   under the `taffish` organization. Disable webhooks. Grant only **Actions → Read and write**
   plus default metadata read access. Choose **Only select repositories** and install
   the app on `taffish.github.io` alone.
2. Generate an app private key. In **taffish-index → Settings → Secrets and variables → Actions**,
   store the complete PEM as the repository **secret** `HUB_REFRESH_APP_PRIVATE_KEY`.
   Keep the key out of source files and logs.
3. On the same page, set the repository **variable** `HUB_REFRESH_APP_CLIENT_ID` to
   the app's **Client ID**. Omit or remove this variable to disable notifications.
   No personal token is needed.

After the next publication, compare the Index job summary, Hub's `workflow_dispatch`
run and the [live receipt](https://taffish.github.io/build-receipt.json). Equivalent
content can retain the previous receipt.

### Choose a Catalog source

Set the Actions repository variable `TAFFISH_INTERFACE_REF` (or use the observer's
`--ref` option). Switching sources needs no code change.

| Value | Resolution |
| --- | --- |
| unset, `main` or `refs/heads/main` | Track the default Catalog branch. |
| `refs/tags/v1.0` (example) | Pin that exact lightweight or annotated tag. |
| `latest-release` | Resolve GitHub's latest published full Release to its tag. No draft, prerelease or fallback to main. |

Every mode resolves to a commit first. A Release must tag the same Catalog v2 layout,
not supply a separate Release asset. Use `catalog_only` to check a switch before publishing.
The [observer](scripts/check-interface-catalog.py) verifies the pinned schema and manifest,
release identity, ready English help-v1 metadata, review identity, originals and exact ZIP
contents (8 MiB ZIP, 32 MiB per member). This is a distribution check, not a repeat of
author acceptance. A normal run reuses verified files only when the manifest row and
all three Git blobs agree. Catalog-only reads every delivery without scanning Apps.

In parallel, the plan job checks bundled help by App commit. The internal
`index/interface-state.json` caches the exact manifest and bundled observations, including
confirmed absences. Unresolved reads are retried. The only writer verifies the producer
digests, previous Index hash and plan identity and joins accepted versions before the atomic
directory swap. Even the zero-container route can advance the Catalog. A change to help alone
does not trigger smoke. Retry/backfill hold the pin. Without observation inputs, a local
staged rebuild keeps the existing source and marks new, unobserved releases unknown.

A failed lookup, moved pinned tag, identity conflict, removed entry, revision rollback or
same-revision rewrite retains the previous snapshot as a unit; before the first successful
join the legacy Index shape remains intact. A corrupt or stale build artifact stops the writer.
The observer summary identifies its candidate; the published source and
`reports/latest.json.interfaces` show the actual decision (`verified`, `retained` or
`unavailable`) and counts, including unindexed entries.

The configured bounded concurrency is:

| Stage | Default | Accepted maximum |
| --- | ---: | ---: |
| Repository scan | 8 | 8 |
| Digest inspection | 4 | 4 |
| Docker version workers | 2 | 4 |
| Podman version workers | 2 | 4 |
| Apptainer version workers | 1 | 2 |

Repository workers still serialize GitHub REST requests to avoid multiplying API
pressure, while raw-file work may overlap. Digest and smoke pools return results
in task order even when execution completes out of order. Docker, Podman, and
Apptainer run on independent runners, so their local image stores, temporary
files, and resource limits are isolated from one another.

Every plan, manifest, and result document has a content-derived ID. Aggregation
rejects schema, source-head, policy, platform, task coverage, duplicate/missing
backend, result-identity, and observation/digest mismatches before writing.
Observation state is integrity-critical and fails closed even though malformed
backend-result cache entries can be conservatively ignored and rerun. Aggregate
builds a staging directory first, verifies required files, then promotes the
directory with a backup/restore path. Earlier jobs have only `contents: read`;
only `aggregate` has `contents: write`, and it refuses to push if `origin/main`
moved since the workflow began.

This describes the checked-in workflow configuration and local validation
contract. It does not claim that this updated workflow has already completed a
remote GitHub Actions run.

The original `scripts/build-index.lisp` entry point and its CLI remain available
for local callers. GitHub Actions uses `scripts/index-phase.lisp`. The compatibility
command still defaults to `index`. It stops before scanning if the destination
contains a staged report or `gate-state.json`. Use `--output build/local-index`
for experiments. Ordinary local builds retain old reports and unrelated files.

## Docker Hub mirror

The [separate workflow](.github/workflows/dockerhub.yml) has writes off by default.
GHCR remains canonical. The mirror consumes one validated main snapshot; it does
not modify the Index, Apps or original publisher. Preview from the repository root
with Python 3.11+ and no login:

```sh
python3 -B scripts/dockerhub.py plan
python3 -B scripts/dockerhub.py audit --scope fastqc
```

`plan` is offline. `audit` requires Skopeo and reads public manifests, necessary
configs, tags and immutability settings. Sizes estimate compressed layers and
configs across runnable platforms before deduplication, not attestations or actual
network traffic. Use `--report new-file.json` for snapshot and policy hashes and
individual outcomes. Rehearse initial adoption and replay in memory using matching
Index and tag snapshots. Each `repository.tags.json` contains one old repository's
complete public tag listing (merge paginated `results` first):

```sh
python3 -B tests/test_dockerhub.py --index index/index.json --tags /path/to/tag-snapshots
```

- Mirror every indexed image release by container repository and complete package
  version, including non-defaults. Check source, version, Index trust and smoke
  results, license field and platforms. Maintainers approve redistribution; a
  license field alone is not authorization. In [policy](dockerhub.json), `defer`
  maps a short repository name or `repository:full-version` to a reason.
  Flows without images, unmatched repositories and historical tags stay untouched.
- `origins` pins UTC push times and digests of existing aliases. Preserve the
  original digest as `legacy-YYYYMMDD` first. Review and pin unknown aliases
  before adoption. `latest_hold` maps repositories to reasons to keep the old
  alias while still copying releases. Report unexpected drift, same-tag digest
  conflicts or incompatible locks instead of overwriting them.
- If Docker Hub's total differs from the collected tags, reread all pages after
  1 s and 2 s. If still inconsistent, require an exact match with the public
  Registry tag names via Skopeo. Missing confirmation stops that repository;
  digest and platform checks still apply.
- Skopeo copies all architectures by digest, preserving digests. Verify the
  top-level and platform digests. Create public repositories. The
  [immutable rule](https://docs.docker.com/docker-hub/repos/manage/hub-images/immutable-tags/)
  protects full versions, legacy backups, old architecture tags and numeric
  dotted versions, leaving `latest` mutable. Preview matches and read back the
  setting; leave conflicting policies for review. On GitHub-hosted runners,
  verify manifests and read copy sources as public consumers; Registry write
  credentials are for the destination only. Read back uncertain writes
  before retrying. Reconcile from remote state on rerun. The default phase
  limit is 20 repositories or tag operations. Continue `pending` next batch;
  review `deferred` conditions and `error` reports. Errors never update the Index.

**Enabling writes (separate approval):** restrict the GitHub `dockerhub` Environment
to main. Set repository variable `DOCKERHUB_SCOPE` to approved comma-separated
short names (`*` only after approving all); `DOCKERHUB_LIMIT` sets the per-phase
limit (0 unlimited). Manual `scope` can only narrow writes. Repository variable
`DOCKERHUB_USERNAME` selects the login Docker ID only (lowercase; unset or empty
defaults to `taffish`). Repositories and images always stay under `taffish/`.
For personal tokens from an organization maintainer, use that person's Docker ID
and configure both Environment Secrets below for that account. Each step receives
its own credentials; previews and public readback stay anonymous.
Before switching accounts, disable automatic sync and writes, then drain active
jobs. Rotate both secrets together with the login, check permissions, then set
repository variable `DOCKERHUB_ENABLED=true` for manual writes. Verify one
repository before resuming automatic sync.

| Manual phase | Secret | Operation |
| --- | --- | --- |
| `prepare` | `DOCKERHUB_ADMIN_TOKEN` | Create repositories and manage tag locks; requires repository administration |
| `sync` | `DOCKERHUB_TOKEN` | Read/write images; preserve originals and backfill releases without moving aliases |
| `promote` | `DOCKERHUB_TOKEN` | After checking legacy pulls, compatibility, downstream notice and rollback, sync and move eligible aliases to verified recommendations |
| `describe` | `DOCKERHUB_ADMIN_TOKEN` | Update the short description and English Overview from the verified mirrored recommendation, only on content changes |
| `migrate` | Per-step secrets as above | Explicit list required: prepare, backfill, first cutover of eligible aliases, describe and verify publicly |
| `incremental`, `daily`, `full` | Per-step secrets above, only for selected repositories | Run the corresponding reconciliation below; requires all three phase switches |

One writer run at a time. GitHub Actions Matrix assigns each repository to
one worker at a single main commit. Repository variable `DOCKERHUB_PARALLEL`
caps concurrency (default 8, range 1–16); workers split the phase budget.
Independent workers finish despite failures. Transient errors use bounded
backoff with jitter and Retry-After. Check uncertain writes before retrying.
For each selected repository verify all Registry manifests and platforms even for matching tags;
never re-upload matching images. Failed repositories wait for revalidation.
Inspect `dockerhub-part-*` and the combined `dockerhub-reconciliation-*`
reports. Migration and fully enabled automatic runs require complete public
readback of selected repositories; rerun if a budget leaves work outstanding.

The Actions summary reports each phase separately. Check version, alias and
description counts as well as pending work and errors; a green batch can leave
work for the next run. Run `describe` after a manual cutover. The Overview
recommends a fixed version or digest and flags a missing or different `latest`,
including the compatibility reason when held.

For one repository, set both `DOCKERHUB_SCOPE` and manual `scope` to its short name.
Leave `pilot` off for normal operation: `prepare` and `describe` share the admin
secret; no third secret is needed. Enable `pilot` only to test `prepare`, `sync` or
`describe` with `DOCKERHUB_TOKEN` alone, without admin fallback or `latest` promotion.

Keep `onboarding` checked for first cutover. Uncheck for normal manual upgrades
from a verified previous release. A newly preserved alias must wait until a later
run. Reconfirm the original and migration conditions before removing a hold.
After pilot and first cutover, repository variable `DOCKERHUB_AUTO=true` enables
reconciliation after successful main Index runs and daily at 03:41 UTC. Set
`DOCKERHUB_AUTO_PREPARE`, `DOCKERHUB_FOLLOW_LATEST` and `DOCKERHUB_AUTO_DESCRIBE`
individually to `true` to automate repository setup and locks, alias updates and
description changes. After disabling writes, check in-flight jobs; use fixed
legacy tags for rollback. Keep a single writer during alias changes.

With all three phases enabled:

- **Incremental** after successful Index builds: compare each repository's versions,
  digests, platforms, eligibility, recommendation, protection policy and rendered
  description. Unchanged repositories need no Docker requests or writer jobs.
  A successful manual `describe` keeps the previous image baseline and flags the
  affected descriptions for comparison. Text-only jobs check the recommended
  image before writing and verify the public result without syncing all versions.
  Mixed changes sharing a single worker use the full checks.
- **Daily**, 03:41 UTC: also compare public Hub metadata for unchanged repositories.
  Differences or inconclusive reads select that repository for normal verification.
- **Full**, Sundays at 03:41 UTC instead of the light check: verify the entire approved
  scope. Missing evidence or checks at least eight days old also require verification.

The planner reads only this mirror workflow's verified main receipts using
`actions: read`. The combined artifact carries `mirror-baseline.json`. Skipped and
description-only repositories retain their last deep verification time. Failed runs never certify
work: retry their selected repositories, or recheck the scope if uncertain.
Manual checks can narrow the scope. Earlier receipts never replace current checks
on a write. With only some phases enabled the original scoped processing applies.

## Local Test

Run from the repository root. The publication delay tests use Bash and `jq` with
simulated GitHub responses and a fixed clock. The full suite requires a Git
checkout, SBCL, Ruby and Python 3.11+ and runs without GitHub credentials. The
last command reads the existing staged snapshot. Omit `--require-staged` for older archives.

```sh
python3 -B tests/test_interface_catalog.py
python3 -B tests/test_readme.py
python3 -B -m unittest discover -s tests -p 'test_dockerhub*.py'
python3 -B tests/dockerhub-simulation.py
ruby tests/dockerhub-workflow.rb
ruby tests/catalog-workflow.rb
bash tests/action-plan.sh
sbcl --script tests/project.lisp
sbcl --script tests/version-order.lisp
sbcl --script tests/release-metadata.lisp
sbcl --script tests/default-selection.lisp
sbcl --script tests/concurrency.lisp
sbcl --script tests/pipeline.lisp
sbcl --script tests/reliability.lisp
python3 -B tests/test_index_bundle.py
ruby tests/catalog-workflow.rb --empty-plan
python3 -B scripts/check-index-bundle.py index --require-staged
```

To build an index from a local fixture repository:

```sh
sbcl --script scripts/build-index.lisp -- --no-org --local-repo ../../../taffish/test/my-test-tool --output build/local-index
```

You can also scan multiple local repositories:

```sh
sbcl --script scripts/build-index.lisp -- \
  --no-org \
  --local-repo ../../../taffish/test/my-test-tool \
  --local-repo ../../../taffish/test/my-test-flow \
  --output build/local-index
```

To scan the GitHub organization locally:

```sh
TAFFISH_BOT_TOKEN=<TOKEN> sbcl --script scripts/build-index.lisp -- --org taffish --jobs 8 --output build/local-index
```

For public repositories, unauthenticated requests may work, but a token is more
reliable because of GitHub API rate limits.

The default is eight repository workers. Use `--jobs 1` for a strictly serial
scan or another integer from 1 through 8 to reduce local concurrency.

On the staged `index-phase.lisp plan` path, every explicit `--local-repo` must
be the root of its own clean Git worktree with a committed `HEAD`; non-Git,
nested-monorepo, modified, staged, or untracked inputs fail the plan. The staged
record reads `taffish.toml` and every required-path existence gate directly from
the committed tree, then uses `source.ref = "local"` and the real `HEAD` commit.
Ignored worktree-only files therefore cannot escape the immutable identity. The
compatibility `build-index.lisp` command retains its historical local-fixture
behavior.

The staged CLI can be reproduced locally in four phases when Docker, Podman, and
Apptainer are installed. With container tasks, the Action uses three independent
smoke runners. This example runs them sequentially on a copy in a fresh work directory.

```sh
mkdir -p work/results
cp -R index work/index

# 1. Plan: routine mode checks new/current work and unfinished evidence.
sbcl --script scripts/index-phase.lisp plan \
  --org taffish \
  --index-dir work/index \
  --output work/plan.json \
  --jobs 8 \
  --backends docker,podman,apptainer \
  --policy-generation multibackend-1 \
  --platform linux/amd64

# Read both observations against the same Index copy.
python3 -B scripts/check-interface-catalog.py --index-dir work/index \
  --plan work/plan.json --output work/bundles.json --readmes
python3 -B scripts/check-interface-catalog.py --index-dir work/index \
  --output work/catalog.json

# 2. Inspect immutable image identities.
sbcl --script scripts/index-phase.lisp inspect \
  --plan work/plan.json \
  --output work/manifest.json \
  --jobs 4

# 3. Smoke each backend (independent Action runners in production).
sbcl --script scripts/index-phase.lisp smoke \
  --manifest work/manifest.json --backend docker \
  --output work/results/docker.json --jobs 2
sbcl --script scripts/index-phase.lisp smoke \
  --manifest work/manifest.json --backend podman \
  --output work/results/podman.json --jobs 2
sbcl --script scripts/index-phase.lisp smoke \
  --manifest work/manifest.json --backend apptainer \
  --output work/results/apptainer.json --jobs 1

# 4. Validate all artifacts and transactionally aggregate once.
sbcl --script scripts/index-phase.lisp aggregate \
  --plan work/plan.json \
  --manifest work/manifest.json \
  --result work/results/docker.json \
  --result work/results/podman.json \
  --result work/results/apptainer.json \
  --index-dir work/index \
  --observations work/bundles.json "$(sha256sum work/bundles.json | cut -d' ' -f1)" \
  --catalog work/catalog.json "$(sha256sum work/catalog.json | cut -d' ' -f1)"
python3 -B scripts/check-index-bundle.py work/index --require-staged --previous index
```

## Configuration

The staged command has phase-specific help:

```sh
sbcl --script scripts/index-phase.lisp --help
```

Important staged options are:

```text
plan      --jobs <1-8> --backends <CSV> --policy-generation <ID>
          --platform <OS/ARCH>
          [--backfill [--backfill-limit <1-50>] | --force-recheck |
           --retry-failed]
inspect   --plan <PATH> --output <PATH> --jobs <1-4>
smoke     --manifest <PATH> --backend <NAME> --output <PATH> --jobs <N>
aggregate --plan <PATH> --manifest <PATH> --result <PATH>... --index-dir <DIR>
          [--observations <PATH> <SHA256> [--catalog <PATH> <SHA256> | --catalog-unavailable]]
```

`--backfill` includes unchanged historical records while reusing exact passed
cache matches. Add `--backfill-limit N` to select at most N new legacy release
tasks; the limit does not cap new releases, retries, or policy refreshes. A limit
requires `--backfill` and cannot be combined with `--force-recheck`. Bare
`--backfill` keeps the unlimited compatibility behavior. `--force-recheck`
includes historical records but ignores matching gate cache results. Neither
mode weakens changed-source-commit rejection, and routine Action runs use neither
mode.

`--retry-failed` is mutually exclusive with both backfill forms and
`--force-recheck`. It selects only exact evidence for the current source commit,
image digest, smoke signature, platform, and policy generation. Rejection and
immutable-source drift checks still run first and cannot be bypassed by this mode.
This explicit mode includes both latest and historical matching failures; routine
mode defers only deterministic advisory `failed` evidence with
`failure_kind = "smoke"` for superseded accepted releases while continuing to
report it. Prepare, runtime, infrastructure, and incomplete evidence keep their
automatic retry behavior.

The compatibility `scripts/build-index.lisp` CLI remains:

```text
--org <ORG>                  Scan GitHub organization
--no-org                     Disable GitHub organization scan
--local-repo <PATH>          Add a local TAFFISH app repository
--output <DIR>               Output directory, default index
--jobs <N>                   Concurrent repository workers, 1-8, default 8
--metadata-overrides <PATH>  Optional metadata override TOML, default metadata-overrides.toml
--meta-overrides <PATH>      Compatibility alias for --metadata-overrides
--rejected-releases <PATH>   Optional known rejected release TOML, default rejected-releases.toml
--include-default-branch     Also index default branch snapshots
--include-archived           Include archived GitHub repositories
--include-forks              Include fork repositories
--force-recheck              Re-run digest/smoke gates even when cached trust
                             metadata exists
-h, --help                   Show command help
```

Environment variables:

| Variable | Purpose |
| --- | --- |
| `TAFFISH_ORG` | Default organization if `--org` is not provided. Defaults to `taffish`. |
| `TAFFISH_BOT_TOKEN` | GitHub API token used by the builder. |
| `TAFFISH_INDEX_JOBS` | Default concurrent repository worker count when `--jobs` is omitted. Must be from 1 through 8; defaults to 8. |
| `TAFFISH_INDEX_INCLUDE_DEFAULT_BRANCH` | Enables default branch snapshots when set to `1`, `true`, or `yes`. |
| `TAFFISH_INDEX_FORCE_RECHECK` | Re-runs digest/smoke gates when set to `1`, `true`, or `yes`. |
| `TAFFISH_INDEX_APPTAINER_WORK_ROOT` | Optional absolute disk directory under which unique contained Apptainer smoke workdirs are created and removed. Defaults to the system temporary directory. |
| `TAFFISH_INDEX_POLICY_GENERATION` | Default staged cache-policy generation. Defaults to `multibackend-1`. |
| `TAFFISH_INDEX_PLATFORM` | Explicit staged smoke platform. Defaults to `linux/amd64`. |
| `TAFFISH_INDEX_METADATA_OVERRIDES` | Optional path to a metadata override TOML file. Defaults to `metadata-overrides.toml`. |
| `TAFFISH_INDEX_META_OVERRIDES` | Compatibility fallback for the older override path variable. |
| `TAFFISH_INDEX_REJECTED_RELEASES` | Optional path to a known rejected release TOML file. Defaults to `rejected-releases.toml` when present. |

The GitHub Actions workflow uses `TAFFISH_BOT_TOKEN` from repository secrets when
available, and falls back to `GITHUB_TOKEN`.

## Metadata Overrides

`metadata-overrides.toml` lets the index add display/search metadata and the
attribution metadata of an already declared upstream repository to published
immutable app releases without creating a new `-rN` release only for metadata
changes such as description, category, keywords, license, citation, DOI, or
PMID.

Each override section must include `repository` and `version_id`, then any
supported meta fields. To supplement attribution fields of an existing upstream
repository, use a sibling `[<section>.upstream]` table with `license`,
`citation`, `doi`, and optionally `pmid`:

```toml
[bcftools-1.23.1-r1]
repository = "taffish/bcftools"
version_id = "1.23.1-r1"
domain = "bio"
categories = ["genomics", "variant-calling", "vcf-bcf"]
keywords = ["vcf", "bcf", "variant", "htslib"]
description = "Toolkit for variant calling and manipulating VCF/BCF genomic variant files."

[bcftools-1.23.1-r1.upstream]
license = "MIT/Expat or GPL"
citation = "Danecek et al. 2021"
doi = "10.1093/gigascience/giab008"
pmid = "33590861"
```

Overrides are applied after app metadata is read from GitHub. If a future
release already carries native `[meta]` or `[upstream]`, the exact-version
override can be removed or left to intentionally adjust the published display
metadata. Upstream overrides are intentionally limited to attribution fields
(`license`, `citation`, `doi`, and `pmid`) and only merge into records that
already have upstream data, so they supplement the existing upstream repository
instead of creating a new upstream object.

## Rejected Releases

`rejected-releases.toml` records immutable app releases that should not be
rechecked or added to the main index. Use it only when a version is known to be
bad and has been superseded by a later release. Temporary network, registry, or
runner failures should stay in `index/reports/latest.json` and should not be
added here.

Example:

```toml
[fastp-1.3.3-r1]
repository = "taffish/fastp"
version_id = "1.3.3-r1"
ref = "v1.3.3-r1"
replacement = "1.3.3-r2"
reason = "Immutable release has invalid smoke commands; fixed by v1.3.3-r2."
```

Required fields are `repository`, `version_id`, and `reason`. `ref` is optional
but recommended, because it makes the rejection target explicit. `replacement`
is optional and only used for maintainer-facing reports.

## Related Repositories

- [taffish/taffish](https://github.com/taffish/taffish): open-source CLI/compiler source repository, installers, release payloads, and source-tree developer docs.
- [taffish/taffish-docs](https://github.com/taffish/taffish-docs): public documentation for users, app authors, Hub/index maintainers, MCP, and the security model.
- [taffish/taffish.github.io](https://github.com/taffish/taffish.github.io): web Hub.

## License

The index builder source code and repository automation are licensed under the
[Apache License 2.0](LICENSE).

The generated machine-readable index data under `index/` is dedicated under
[CC0 1.0 Universal](LICENSE-DATA), to make mirroring, caching, and third-party
package-index consumption straightforward.

## Status

`taffish-index` is part of the current GitHub-based TAFFISH Hub design. It is a
static index repository, not a general package publishing service and not a
custom backend server.

The official Hub is curated by the `taffish` organization. It is not an open
self-service publishing platform yet.
