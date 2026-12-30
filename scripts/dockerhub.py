"""Reconcile a verified TAFFISH Index snapshot. No writes without explicit scope."""
import argparse
from contextlib import nullcontext
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

from dockerhub_api import Hub
from dockerhub_inventory import inventory, render, repository
from dockerhub_registry import Registry, TransportError, retry_delay

ROOT = Path(__file__).resolve().parents[1]
# Docker Hub uses RE2. Leave latest mutable; never disable or edit an existing lock.
RULE = r"^(.+-r[0-9]+|legacy-[0-9]{8}|amd64|arm64|[0-9][0-9.]*)$"
DIGEST = r"sha256:[0-9a-f]{64}"
WRITES = ("prepare", "sync", "describe")


def legacy_tag(pushed):
    stamp = datetime.fromisoformat(pushed)
    if stamp.tzinfo is None:
        raise ValueError("missing latest time zone")
    return stamp.astimezone(timezone.utc).strftime("legacy-%Y%m%d")


def validate_policy(policy):
    if set(policy) != {"origins", "latest_hold", "defer"} or not all(
            isinstance(section, dict) for section in policy.values()):
        raise ValueError("invalid mirror policy")
    if not policy["latest_hold"].keys() <= policy["origins"].keys():
        raise ValueError("held latest must be pinned")
    for section in ("latest_hold", "defer"):
        for key, reason in policy[section].items():
            pattern = r"[a-z0-9_-]+" + (r"(:[\w.-]+)?" if section == "defer" else "")
            if not re.fullmatch(pattern, key) or not isinstance(reason, str) or not reason.strip():
                raise ValueError(f"invalid {section} entry")
    for old in policy["origins"].values():
        legacy_tag(old["pushed"])
        if not old["platforms"] or not all(re.fullmatch(DIGEST, value)
                                           for value in [old["digest"], *old["platforms"].values()]):
            raise ValueError("invalid original latest pin")


def image(record):
    item = record["container"]
    platforms = {canonical(key): value for key, value in item["platform_digests"].items()}
    if len(platforms) != len(item["platform_digests"]):
        raise ValueError("ambiguous platform aliases")
    return {"digest": item["digest"], "platforms": platforms}


def canonical(platform):
    return "linux/arm64" if platform == "linux/arm64/v8" else platform


def identity(tag):
    """Compare both index and every runnable child; attestations stay in the index."""
    if tag is None:
        return None
    platforms = {}
    for row in tag.get("images") or ():
        key = f"{row.get('os')}/{row.get('architecture')}"
        if key == "unknown/unknown":
            continue
        if row.get("variant"):
            key = canonical(f"{key}/{row['variant']}")
        if key in platforms or not re.fullmatch(DIGEST, row.get("digest") or ""):
            raise ValueError("ambiguous Docker Hub platform")
        platforms[key] = row["digest"]
    if not platforms or not re.fullmatch(DIGEST, tag.get("digest") or ""):
        raise ValueError("missing Docker Hub manifest or platforms")
    return {"digest": tag["digest"], "platforms": platforms}


def locked(repo):
    if repo.get("is_private") is not False or repo.get("repository_type", "image") != "image":
        raise ValueError("expected a public image repository")
    settings = repo.get("immutable_tags_settings") or {}
    if settings.get("enabled") is False and settings.get("rules") in ([], [".*"], [RULE]):
        return False
    if settings.get("enabled") is True and settings.get("rules") == [RULE]:
        return True
    raise ValueError("unknown/conflicting immutable tag policy; review in Docker Hub")


def latest_status(live, wanted, held):
    if not wanted:
        return "no-recommendation"
    if live == wanted:
        return "current"
    return "held" if held else "stale" if live else "absent"


def metadata_state(repo):
    """Ignore volatile pull counters and timestamps when guarding metadata writes."""
    if repo is not None:
        keys = ("is_private", "immutable_tags_settings", "description", "full_description", "repository_type")
        return {k: repo[k] for k in keys if k in repo}


def checked_write(label, write, read, confirmed, previous=None):
    """Replay only known transient failures, after checking the target again."""
    for attempt in range(3):
        current = read()
        if current is not None and confirmed(current):
            return current
        if current != previous:
            raise ValueError(f"{label} changed before write")
        try:
            write()
        except RuntimeError as exc:
            failure = exc
        else:
            failure = None
        for delay in (0, 2, 4):
            if delay:
                time.sleep(delay)
            actual = read()
            if actual is not None and confirmed(actual):
                return actual
            if actual != previous:
                raise ValueError(f"{label} changed after write")
        if failure is None:
            raise RuntimeError(f"{label} write unconfirmed; reconcile on next run")
        if not isinstance(failure, TransportError) or not failure.retryable or attempt == 2:
            raise failure
        time.sleep(retry_delay(attempt, failure.retry_after))


def selection(doc, scope):
    groups, errors = inventory(doc)
    names = {repository(next(iter(rows.values()))): key for key, rows in groups.items()}
    selected = set(names) if scope == "*" else set(scope.split(","))
    if not selected or not selected <= names.keys():
        raise ValueError("empty or unknown Docker Hub repository selection")
    return groups, {name: names[name] for name in sorted(selected)}, errors


def defer_reason(policy, name, version, record):
    defer = policy["defer"]
    reason = defer.get(name) or defer.get(f"{name}:{version}")
    for gate in ("trust", "smoke"):
        result = record.get(gate)
        if not isinstance(result, dict) or result.get("status") != "passed":
            reason = reason or f"missing successful Index {gate} gate"
    if not isinstance(record.get("license"), str) or not record["license"].strip():
        reason = reason or "missing package license"
    return reason


def blocked_repositories(report, mode, snapshot, doc, scope, policy):
    """Require positive, unique evidence from the preceding phase of this snapshot."""
    groups, names, _ = selection(doc, scope)
    prior = {"sync": "prepare", "describe": "sync"}[mode]
    expected = dict(snapshot, mode=prior, repositories=len(names), scope=list(names))
    if (not re.fullmatch("[0-9a-f]{40}", snapshot["commit"] or "") or not isinstance(report, dict)
            or any(report.get(k) != v for k, v in expected.items())
            or not isinstance(report.get("events"), list)):
        raise ValueError("preceding report does not match phase, snapshot or scope")
    events = {name: {} for name in names}
    blocked = set()
    for row in report["events"]:
        name, tag = row["repository"], row["tag"]
        if name not in events:
            raise ValueError("out-of-scope event in preceding report")
        if tag in events[name] or row.get("status") in ("pending", "error", "missing"):
            blocked.add(name)
        events[name][tag] = row

    def verified(row, statuses, obj):
        return (row.get("status") in statuses and row.get("registry_verified") is True
                and row.get("digest") == obj["digest"] and row.get("platforms") == obj["platforms"])

    for name, key in names.items():
        rows, versions = events[name], groups[key]
        for version, record in versions.items():
            if defer_reason(policy, name, version, record):
                if rows.pop(version, {}).get("status") != "deferred":
                    blocked.add(name)
            elif prior == "sync" and not verified(rows.pop(version, {}), ("same", "copied"), image(record)):
                blocked.add(name)
        if prior == "prepare":
            if rows.pop("@policy", {}).get("status") not in ("ready", "prepared"):
                blocked.add(name)
        else:
            pin = policy["origins"].get(name)
            if pin and not verified(rows.pop(legacy_tag(pin["pushed"]), {}), ("retained", "preserved"), pin):
                blocked.add(name)
            alias = rows.pop("latest", {})
            latest = doc["packages"][key].get("latest")
            if (not isinstance(latest, str) or latest not in versions
                    or defer_reason(policy, name, latest, versions[latest])):
                complete = alias.get("status") == "unchanged"
            elif name in policy["latest_hold"]:
                complete = verified(alias, ("held",), pin)
            else:
                complete = (alias.get("status") == "staged"
                            or verified(alias, ("current", "promoted"), image(versions[latest])))
            if not complete:
                blocked.add(name)
        if rows:
            blocked.add(name)
    return blocked


class Mirror:
    def __init__(self, policy, mode="plan", hub=None, registry=None, *, promote=False, limit=0,
                 onboarding=False, preparing=False, verified_sync=False):
        validate_policy(policy)
        self.policy, self.mode = policy, mode
        self.hub, self.registry = hub, registry
        self.promote = promote
        self.onboarding = onboarding
        self.preparing = preparing
        self.verified_sync = verified_sync
        self.limit = limit or None
        self.events = []

    def note(self, name, tag, status, **details):
        self.events.append(dict(repository=name, tag=tag, status=status, **details))

    def error(self, name, tag, exc):
        details = {}
        if isinstance(exc, TransportError):
            details.update(kind=exc.kind, http_status=exc.status, retryable=exc.retryable,
                           retry_after=exc.retry_after)
        self.note(name, tag, "error", reason=str(exc), **details)

    def slot(self, name, tag):
        if self.remaining is None:
            return True
        if self.remaining == 0:
            self.note(name, tag, "pending", reason="batch limit")
            return False
        self.remaining -= 1
        return True

    def verify_target(self, name, expected):
        """Only reuse successful content checks, never the mutable tag binding."""
        key = name, expected["digest"]
        if key not in self.verified:
            self.registry.inspect("docker.io", name, **expected)
            self.verified[key] = expected["platforms"].copy()
        elif self.verified[key] != expected["platforms"]:
            raise ValueError("conflicting platform sets for the same digest")

    def transfer(self, origin, name, tag, expected, previous=None):
        checked_write(tag, lambda: self.registry.copy(origin, name, expected["digest"], tag),
                      lambda: identity(self.hub.tag(name, tag)), lambda obj: obj == expected, previous)
        self.verify_target(name, expected)

    def baseline(self, name, versions, tags, protected, latest):
        """Pin old latest even if it aliases another tag. Never adopt an unknown change."""
        live = identity(tags.get("latest"))
        pin = self.policy["origins"].get(name)
        managed = protected and live and any(
            live == image(record) and live == identity(tags.get(version))
            for version, record in versions.items() if not self.onboarding or version == latest)
        if not pin:
            if live and not managed:
                self.note(name, "latest", "unmanaged", **live, pushed=tags["latest"].get("tag_last_pushed"))
                raise ValueError("unmanaged latest; review and pin in origins")
            return live, None
        old = dict(pin)
        pushed = old.pop("pushed")
        backup = legacy_tag(pushed)
        saved = identity(tags.get(backup))
        if saved is not None and saved != old:
            raise ValueError(f"{backup} conflict")
        if live != old:
            if not saved or not managed or name in self.policy["latest_hold"]:
                raise ValueError("unexpected latest drift")
        elif not saved and legacy_tag(tags["latest"].get("tag_last_pushed")) != backup:
            raise ValueError("unexpected latest push date")
        return live, backup

    def prepare(self, name, repo, tags):
        if repo is not None and locked(repo):
            self.note(name, "@policy", "ready")
            return
        if not self.slot(name, "@policy"):
            return
        read = lambda: metadata_state(self.hub.repo(name))
        if repo is None:
            repo = checked_write("repository", lambda: self.hub.create(name), read, lambda data: True)
            if self.hub.tags(name):
                raise ValueError("new repository is not empty")
        if not locked(repo):
            preview = set(self.hub.verify_rule(name, RULE))
            if preview != {tag for tag in tags if re.fullmatch(RULE, tag)}:
                raise ValueError("Docker Hub immutable rule preview mismatch")
            checked_write("immutable rule", lambda: self.hub.lock(name, RULE), read, locked, metadata_state(repo))
        self.note(name, "@policy", "prepared", rule=RULE)

    def release(self, name, version, record, tags):
        expected = image(record)
        if not re.fullmatch(RULE, version):
            raise ValueError("version outside immutable rule")
        if version in tags and identity(tags[version]) != expected:
            raise ValueError("immutable version conflict")
        if self.mode == "plan":
            self.note(name, version, "planned", **expected)
        elif self.mode == "audit":
            size = self.registry.inspect("ghcr.io", name, **expected)
            self.note(name, version, "verified" if version in tags else "missing",
                      size_bytes=size, **expected)
        elif version in tags:
            if self.mode == "sync":
                self.verify_target(name, expected)
            self.note(name, version, "same", registry_verified=self.mode == "sync", **expected)
        elif self.mode == "describe":
            self.note(name, version, "missing")
            return False
        elif self.slot(name, version):
            size = self.registry.inspect("ghcr.io", name, **expected)
            self.transfer("ghcr.io", name, version, expected)
            self.note(name, version, "copied", size_bytes=size, registry_verified=True, **expected)
        else:
            return False
        return True

    def alias(self, name, latest, record, live, backup, saved, held):
        expected = image(record)
        if held or live == expected:
            if identity(self.hub.tag(name, "latest")) != live:
                raise ValueError("latest changed")
            self.verify_target(name, live)
            if held:
                self.note(name, "latest", "held", registry_verified=True, reason=held, **live)
            else:
                self.note(name, "latest", "current", registry_verified=True, **live)
        elif not self.promote or (backup and not saved):
            self.note(name, "latest", "staged", reason="separate promotion required")
        elif self.slot(name, "latest"):
            if identity(self.hub.tag(name, latest)) != expected:
                raise ValueError("recommended tag changed")
            if backup:
                if identity(self.hub.tag(name, backup)) != saved:
                    raise ValueError("legacy tag changed")
                self.verify_target(name, saved)
            self.verify_target(name, expected)
            self.transfer("docker.io", name, "latest", expected, live)
            self.note(name, "latest", "promoted", registry_verified=True, **expected)

    def describe(self, name, repo, record, live, held):
        state = latest_status(live, image(record), held)
        self.note(name, "latest", state)
        notice = {"current": "aligned", "absent": "absent"}.get(state, "different")
        short, full = render(record, held, latest_state=notice)

        def matches(data):
            return data.get("description") == short and data.get("full_description") == full

        if matches(repo):
            self.note(name, "@description", "unchanged")
        elif self.slot(name, "@description"):
            # Same-job --after already verified every immutable digest and platform.
            # Recheck the mutable references, not the identical manifest bytes.
            if not self.verified_sync:
                self.registry.inspect("docker.io", name, **image(record))
            if (identity(self.hub.tag(name, record["version_id"])) != image(record)
                    or identity(self.hub.tag(name, "latest")) != live):
                raise ValueError("description references changed")
            checked_write("description", lambda: self.hub.describe(name, short, full),
                          lambda: metadata_state(self.hub.repo(name)), matches, metadata_state(repo))
            self.note(name, "@description", "updated")

    def reconcile(self, name, versions, latest, *, valid=True):
        held = self.policy["latest_hold"].get(name)
        eligible = {}
        for version, record in versions.items():
            reason = defer_reason(self.policy, name, version, record)
            if reason:
                self.note(name, version, "deferred", reason=reason)
            else:
                eligible[version] = record
        tags = {}
        if self.mode == "plan":
            pin = self.policy["origins"].get(name)
            if pin:
                self.note(name, legacy_tag(pin["pushed"]), "pinned", **pin)
            self.note(name, "latest", "recommendation", version=latest, hold=held)
        else:
            repo = self.hub.repo(name)
            protected = False
            if repo is not None:
                protected = locked(repo)
                tags = self.hub.tags(name)
            live, backup = self.baseline(name, versions, tags, protected, latest)
            if not eligible:
                return
            if self.mode == "prepare":
                self.prepare(name, repo, tags)
                return
            if self.mode == "audit":
                self.note(name, "@policy", "ready" if repo and protected else "needs-prepare")
                wanted = image(eligible[latest]) if latest in eligible else None
                state = latest_status(live, wanted, held)
                self.note(name, "latest", state, actual=live, expected=wanted, hold=held)
            elif not repo or not protected:
                if self.preparing:
                    self.note(name, "@policy", "pending", reason="awaiting preparation")
                    return
                raise ValueError("public repository with verified immutable rule required")
            saved = identity(tags.get(backup))
            if backup:
                old = {key: self.policy["origins"][name][key] for key in ("digest", "platforms")}
                if saved:
                    if self.mode in ("sync", "audit"):
                        self.verify_target(name, saved)
                    self.note(name, backup, "retained", registry_verified=self.mode != "describe", **old)
                elif self.mode == "audit":
                    size = self.registry.inspect("docker.io", name, **old)
                    self.note(name, backup, "needs-backup", size_bytes=size, **old)
                elif self.mode == "describe":
                    self.note(name, backup, "pending", reason="legacy backup required")
                    return
                elif self.slot(name, backup):
                    self.verify_target(name, old)
                    if identity(self.hub.tag(name, "latest")) != live:
                        raise ValueError("latest changed before backup")
                    self.transfer("docker.io", name, backup, old)
                    self.note(name, backup, "preserved", registry_verified=True, **old)
                else:
                    return
        ready = False
        for version in sorted(eligible, key=lambda key: (key != latest, key)):
            try:
                done = self.release(name, version, eligible[version], tags)
                if version == latest:
                    ready = done
            except (RuntimeError, ValueError, TypeError, KeyError) as exc:
                valid = False
                self.error(name, version, exc)
        if self.mode not in ("sync", "describe"):
            return
        if self.mode == "sync" and not valid:
            self.note(name, "latest", "unchanged", reason="version verification failed")
        elif not ready:
            self.note(name, "latest", "unchanged", reason="no verified recommendation")
        elif self.mode == "sync":
            self.alias(name, latest, eligible[latest], live, backup, saved, held)
        else:
            self.describe(name, repo, eligible[latest], live, held)

    def run(self, doc, scope="*", *, blocked=()):
        if self.mode not in (*WRITES, "plan", "audit"):
            raise ValueError("invalid mode")
        self.events, self.verified, self.remaining = [], {}, self.limit
        groups, names, errors = selection(doc, scope)
        invalid = {err["name"] for err in errors}
        repositories = {key: name for name, key in names.items()}
        for err in errors:
            name = repositories.get(err["name"], err["name"])
            if name not in blocked:
                self.note(name, err["version"], "error", reason=err["reason"])
        for name, key in names.items():
            if name in blocked:
                self.note(name, "@repository", "pending", reason="preceding phase incomplete")
                continue
            latest = doc["packages"][key].get("latest")
            try:
                self.reconcile(name, groups[key], latest if isinstance(latest, str) else None,
                               valid=key not in invalid)
            except (RuntimeError, ValueError, TypeError, KeyError) as exc:
                self.error(name, "@repository", exc)
        return {"mode": self.mode, "repositories": len(names), "scope": list(names),
                "images": sum(len(groups[key]) for key in names.values()),
                "counts": dict(Counter(row["status"] for row in self.events)),
                "events": self.events}


def summary(report):
    """Phase-local counts only. A skipped check is not a verified result."""
    mode = report["mode"]
    if mode == "sync" and report.get("promote"):
        mode = "promote"
    counts = Counter(report["counts"])
    repos, images = report["repositories"], report["images"]
    lines = [f"### Docker Hub · {mode} · Repositories: {repos}", "",
             "| Check | This phase |", "| --- | ---: |"]
    if mode == "plan":
        lines.append(f"| Versions planned | {counts['planned']}/{images} |")
    elif mode == "prepare":
        lines.append(f"| Repositories ready | {counts['ready'] + counts['prepared']}/{repos} |")
    else:
        versions = counts["copied"] + counts["same"] + counts["verified"]
        aligned = counts["current"] + counts["promoted"]
        lines += [f"| Versions synchronized | {versions}/{images} |",
                  f"| Latest aligned | {aligned}/{repos} |",
                  f"| Latest held | {counts['held']} |",
                  f"| Latest staged / different / absent | {counts['staged'] + counts['stale'] + counts['absent']} |"]
        if mode == "describe":
            current = sum(e["tag"] == "@description" and e["status"] in ("updated", "unchanged")
                          for e in report["events"])
            lines.append(f"| Descriptions current | {current}/{repos} |")
        elif mode in ("sync", "promote"):
            lines.append("| Descriptions current | Not checked (run `describe`) |")
    lines += [f"| {label} | {counts[key]} |" for label, key in
              (("Pending", "pending"), ("Missing", "missing"), ("Deferred", "deferred"), ("Errors", "error"))]
    return "\n".join(lines) + "\n\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plan", "audit", *WRITES), default="plan", nargs="?")
    parser.add_argument("--scope", help="approved short repository names, comma separated, or '*'")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--promote", action="store_true", help="allow latest after separate backup")
    parser.add_argument("--onboarding", action="store_true", help="accept only original or desired latest")
    parser.add_argument("--preparing", action="store_true", help="report unprepared repositories as pending")
    parser.add_argument("--after", type=Path, help="require matching prepare report for sync or sync report for describe")
    parser.add_argument("--limit", type=int, default=0, help="max tags or repositories per phase; 0 = unlimited")
    parser.add_argument("--index", type=Path, default=ROOT / "index/index.json")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--summary", type=Path, help="append phase counts to the workflow summary")
    args = parser.parse_args()
    if args.limit < 0 or (args.promote and args.mode != "sync"):
        parser.error("invalid limit or promotion mode")
    if args.after and args.mode not in ("sync", "describe"):
        parser.error("--after is only valid for sync and describe")
    if args.apply != (args.mode in WRITES) or (args.apply and not args.scope):
        parser.error("writes require a write mode, --apply and explicit --scope")
    if args.apply and args.index != ROOT / "index/index.json":
        parser.error("custom snapshots are read-only")
    allowed = os.environ.get("DOCKERHUB_SCOPE", "")
    if args.apply and allowed != "*" and (not allowed or not set(args.scope.split(",")) <= set(allowed.split(","))):
        parser.error("write selection exceeds DOCKERHUB_SCOPE")
    raw = args.index.read_bytes()
    policy = (ROOT / "dockerhub.json").read_bytes()
    snapshot = dict(index_sha256=hashlib.sha256(raw).hexdigest(),
                    policy_sha256=hashlib.sha256(policy).hexdigest(), commit=os.environ.get("INDEX_COMMIT"))
    doc, policy = json.loads(raw), json.loads(policy)
    job = [os.environ.get(k) for k in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB")]
    if all(job):
        snapshot["job"] = job
    blocked, offline = set(), args.mode == "plan"
    if args.after:
        prior = json.loads(args.after.read_bytes())
        blocked = blocked_repositories(prior, args.mode, snapshot, doc, args.scope, policy)
        offline = len(blocked) == prior["repositories"]
    credentials = {}
    if args.apply:
        # Only the writer's login is configurable. All repositories stay under taffish.
        username = os.environ.get("DOCKERHUB_USERNAME") or "taffish"
        if not re.fullmatch(r"[a-z0-9]{4,30}", username):
            parser.error("DOCKERHUB_USERNAME must be a lowercase Docker ID (4-30 letters or digits)")
        secret = {"prepare": "DOCKERHUB_ADMIN_TOKEN", "sync": "DOCKERHUB_TOKEN",
                  "describe": "DOCKERHUB_DESCRIPTION_TOKEN"}[args.mode]
        token = os.environ.get(secret)
        if not token:
            parser.error(f"{secret} is required")
        credentials = dict(username=username, token=token)
    destination = args.report.open("x", encoding="utf-8") if args.report else nullcontext(sys.stdout)
    transport = nullcontext()
    if not offline and args.mode in ("sync", "audit", "describe"):
        transport = Registry(**credentials) if args.mode == "sync" else Registry()
    with destination as stream, transport as registry:
        hub = None if offline else Hub(**credentials)
        mirror = Mirror(policy, args.mode, hub, registry,
                        promote=args.promote, limit=args.limit, onboarding=args.onboarding,
                        preparing=args.preparing,
                        verified_sync=bool(args.mode == "describe" and args.after and "job" in snapshot))
        report = mirror.run(doc, args.scope or "*", blocked=blocked)
        report.update(**snapshot, promote=args.promote)
        json.dump(report, stream, indent=2)
        stream.write("\n")
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as out:
            out.write(summary(report))
    if args.report:
        print(json.dumps({key: val for key, val in report.items() if key not in ("events", "scope")}))
    return int(bool(report["counts"].get("error")))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        sys.exit(f"Docker Hub: {exc}")
