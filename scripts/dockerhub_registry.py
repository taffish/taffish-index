"""Digest-pinned registry transport. Publication and read-back belong to the caller."""
import base64
from email.utils import parsedate_to_datetime
import hashlib
import json
from pathlib import Path
import random
import re
import subprocess
import tempfile
import time


MAX_RETRY_AFTER = 60


def retry_delay(attempt, retry_after=0):
    """Seconds before the next attempt, starting at attempt zero."""
    base = max(2 ** min(attempt, 5), retry_after)
    return min(MAX_RETRY_AFTER, base + random.uniform(0, base / 2))


def retry_seconds(header):
    """Accept delay-seconds or HTTP dates. Never shorten an excessive wait and retry early."""
    if header is None:
        return 0
    if isinstance(header, str) and len(header) <= 128:
        value = header.strip()
        if re.fullmatch(r"[0-9]{1,8}", value):
            return int(value)
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is not None:
                return max(0, date.timestamp() - time.time())
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return None  # Invalid hint: defer to a later run.


def _http_kind(status):
    if status in (500, 502, 503, 504):
        return "server"
    return {401: "unauthorized", 403: "denied", 404: "not-found", 408: "timeout",
            409: "conflict", 429: "rate-limit"}.get(status, "http")


class TransportError(RuntimeError):
    """Only explicit transient failures can be retried, and writes still need read-back."""

    def __init__(self, message, *, kind=None, status=None, retry_after=0):
        self.status = status
        self.kind = kind or (_http_kind(status) if status is not None else "unknown")
        self.retry_after = retry_after or 0
        self.retryable = (self.kind in ("rate-limit", "timeout", "transport", "server")
                          and retry_after is not None and retry_after <= MAX_RETRY_AFTER)
        if status is not None:
            message += f": HTTP {status}"
        if kind or status is not None:
            message += f" ({self.kind})"
        if retry_after is None:
            message += "; invalid Retry-After"
        elif retry_after > MAX_RETRY_AFTER:
            message += "; Retry-After exceeds retry budget"
        elif retry_after:
            message += f"; Retry-After {retry_after:g}s"
        super().__init__(message)


class RegistryError(TransportError):
    """Skopeo diagnostics contain trusted references and fixed categories, never raw stderr."""


def _skopeo_error(label, stderr, *, copying, fallback="unknown"):
    # Registry messages can contain credentials, signed URLs and arbitrary response bodies.
    # Extract only known error signals from the tail. Never return or log a matched string.
    tail = (stderr or b"")[-16384:].decode("ascii", "replace").lower()
    status = re.search(r"\b(?:http(?:/[0-9.]+)?|status(?:\s*code)?(?: from registry)?)"
                       r"[\s:=]+([45][0-9]{2})\b", tail)
    if not status:
        status = re.search(r"\b([45][0-9]{2}) (?:too many requests|unauthorized|forbidden|"
                           r"not found|internal server error|bad gateway|service unavailable|"
                           r"gateway timeout|request timeout|conflict)\b", tail)
    hint = re.search(r"\bretry-after[:=]\s*([^\r\n\"\\]+)", tail)
    retry_after = retry_seconds(hint[1]) if hint else 0
    if copying:
        if re.search(r"writing manifest|writing blob|uploading|destination|reusing blob|pushing", tail):
            label += " phase=destination"
        elif re.search(r"reading manifest|reading blob|initializing source|fetching blob|pulling", tail):
            label += " phase=source"
    if re.search(r"\bpull (?:rate )?limit\b|\bpull quota (?:exceeded|exhausted)", tail):
        return RegistryError(label, status=429, kind="pull-quota", retry_after=retry_after)
    if status:
        return RegistryError(label, status=int(status[1]), retry_after=retry_after)
    signals = (
        ("rate-limit", r"toomanyrequests|too many requests|rate[ _-]?limit|pull limit"),
        ("unauthorized", r"unauthorized|authentication required|invalid username/password"),
        ("denied", r"denied|forbidden|insufficient[ _]scope"),
        ("not-found", r"manifest unknown|name unknown|not found|blob unknown"),
        ("conflict", r"immutable|digest mismatch|would change.*digest"),
        ("tls", r"x509:|certificate"),
        ("timeout", r"timeout|timed out|deadline exceeded"),
        ("server", r"bad gateway|service unavailable|internal server error"),
        ("transport", r"\beof\b|connection (?:reset|refused|closed)|broken pipe|"
                      r"temporary failure|network is unreachable|no such host"),
    )
    kind = next((key for key, pattern in signals if re.search(pattern, tail)), fallback)
    return RegistryError(label, kind=kind, retry_after=retry_after)


def _check(condition, message):
    if not condition:
        raise RuntimeError(message)


def _digest(value):
    _check(isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value),
           "invalid registry digest")
    return value


def _repository(origin, name):
    _check(origin in ("ghcr.io", "docker.io") and isinstance(name, str) and len(name) <= 100
           and re.fullmatch(r"[a-z0-9]+(?:[-_][a-z0-9]+)*", name), "invalid image repository")
    return f"{origin}/taffish/{name}"


def _source(origin, name, digest):
    return f"docker://{_repository(origin, name)}@{_digest(digest)}"


def _canonical(platform):
    # Docker Hub may spell out the default arm64 variant even if the manifest omits it.
    return "linux/arm64" if platform == "linux/arm64/v8" else platform


def _platform(value):
    _check(isinstance(value, dict), "missing image platform")
    fields = [value.get("os"), value.get("architecture")]
    if value.get("variant") not in (None, ""):
        fields.append(value["variant"])
    _check(all(isinstance(v, str) and re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", v)
               and v != "unknown" for v in fields), "invalid image platform")
    return _canonical("/".join(fields))


def _descriptor(desc):
    _check(isinstance(desc, dict) and type(desc.get("size")) is int and desc["size"] >= 0,
           "invalid blob descriptor")
    return _digest(desc.get("digest")), desc["size"]


def _image_size(image):
    _check(image.get("schemaVersion") == 2 and "manifests" not in image
           and isinstance(image.get("layers"), list), "expected a platform image manifest")
    return sum(_descriptor(d)[1] for d in [image.get("config"), *image["layers"]])


class Registry:
    """Use as a context manager. No ambient Docker login or caller environment."""

    def __init__(self, token=None, *, username="taffish"):
        _check(token is None or (isinstance(token, str) and token.strip() == token and token),
               "invalid Docker Hub credentials")
        self._token = token
        self._username = username
        self._quota_exhausted = False

    def __enter__(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="taffish-skopeo-")
        self._root = Path(self._tmp.name)
        try:
            (self._root / "registries.conf").touch(mode=0o600)
            (self._root / "empty").mkdir()
            # Read exactly what a public consumer sees, even inside a writer job.
            self._public = self._root / "public.json"
            self._public.write_text('{"auths": {}}')
            auths = {}
            if self._token:
                auth = base64.b64encode(f"{self._username}:{self._token}".encode()).decode("ascii")
                auths = {"docker.io": {"auth": auth}}
            with tempfile.NamedTemporaryFile("w", dir=self._root, delete=False) as out:
                self._auth = out.name  # Created with mode 0600, including on the first write.
                json.dump({"auths": auths}, out)
        except BaseException:
            self._tmp.cleanup()
            raise
        return self

    def __exit__(self, *exc):
        self._tmp.cleanup()

    def _run(self, action, *args):
        if self._quota_exhausted:
            raise RegistryError("registry work deferred for this shard", kind="pull-quota", status=429)
        reading = action in ("inspect", "list-tags")
        # Do not inherit PATH, registry credentials, proxy settings or user config.
        root = str(self._root)
        env = {key: root for key in ("XDG_CONFIG_HOME", "XDG_RUNTIME_DIR", "XDG_CACHE_HOME",
                                     "XDG_DATA_HOME", "DOCKER_CONFIG", "TMPDIR")}
        auth = ["--authfile", str(self._public)] if reading else ["--dest-authfile", self._auth]
        cmd = ["skopeo", "--registries-conf", str(self._root / "registries.conf"),
               "--registries.d", str(self._root / "empty"), action,
               *auth, "--retry-times", "0", *args]
        # These references are constructed exclusively from validated repository, digest and tag.
        label = f"skopeo {action} failed source={args[-1] if reading else args[-2]}"
        if not reading:
            label += f" target={args[-1]}"
        elif action == "inspect":
            label += " phase=config" if "--config" in args else " phase=manifest"
        for attempt in range(3 if reading else 1):
            try:
                result = subprocess.run(cmd, env=env, cwd=root, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE if reading else subprocess.DEVNULL,
                                        stderr=subprocess.PIPE, timeout=60 if reading else 1800)
            except subprocess.TimeoutExpired as exc:
                failure = _skopeo_error(label, exc.stderr, copying=not reading, fallback="timeout")
            except TimeoutError:
                failure = RegistryError(label, kind="timeout")
            except (FileNotFoundError, PermissionError):
                failure = RegistryError(f"{label} (execution error)", kind="executable")
            except (OSError, subprocess.SubprocessError):
                failure = RegistryError(f"{label} (execution error)", kind="transport")
            else:
                if result.returncode == 0:
                    return result.stdout
                failure = _skopeo_error(f"{label} (exit {result.returncode})", result.stderr,
                                        copying=not reading)
            if failure.kind == "pull-quota":
                self._quota_exhausted = True
            if not reading or not failure.retryable or attempt == 2:
                raise failure
            time.sleep(retry_delay(attempt, failure.retry_after))

    def public_tags(self, name):
        """Read the full Docker Registry tag set independently of the Hub API."""
        repo = _repository("docker.io", name)
        raw = self._run("list-tags", "--no-creds", "--tls-verify=true",
                        "--cert-dir", str(self._root / "empty"), f"docker://{repo}")
        try:
            doc = json.loads(raw)
        except (ValueError, RecursionError):
            raise RuntimeError("malformed registry tag list") from None
        _check(isinstance(doc, dict) and doc.get("Repository") == repo,
               "registry repository identity mismatch")
        tags = doc.get("Tags")
        _check(isinstance(tags, list) and all(isinstance(tag, str) for tag in tags)
               and len(set(tags)) == len(tags), "invalid or duplicate registry tags")
        return set(tags)

    def _read(self, origin, name, digest, *, size=None, config=None):
        args = ["--raw", "--tls-verify=true", "--cert-dir", str(self._root / "empty")]
        args.append("--no-creds")
        if config:
            args.append("--config")
        raw = self._run("inspect", *args, _source(origin, name, digest))
        expected = config or digest
        _check("sha256:" + hashlib.sha256(raw).hexdigest() == expected,
               "registry content digest mismatch")
        _check(size is None or len(raw) == size, "registry descriptor size mismatch")
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError):
            raise RuntimeError("malformed registry JSON") from None
        _check(isinstance(value, dict), "invalid registry document")
        return value

    def inspect(self, origin, name, digest, platforms):
        """Verify all runnable manifests; estimate config + compressed layer bytes before dedup."""
        _check(isinstance(platforms, dict) and platforms, "missing expected platforms")
        expected = {_canonical(k): d for k, d in platforms.items()}
        _check(len(expected) == len(platforms), "duplicate expected platform")
        doc = self._read(origin, name, digest)
        if "manifests" not in doc:
            total = _image_size(doc)
            config, size = _descriptor(doc["config"])
            data = self._read(origin, name, digest, config=config, size=size)
            _check(expected == {_platform(data): digest}, "single image platform mismatch")
            return total

        _check(doc.get("schemaVersion") == 2 and isinstance(doc["manifests"], list)
               and "layers" not in doc, "invalid manifest list")
        found = {}
        for desc in doc["manifests"]:
            child, size = _descriptor(desc)
            platform = desc.get("platform")
            if isinstance(platform, dict) and platform.get("os") == platform.get("architecture") == "unknown":
                continue  # BuildKit attestation; --all still preserves the original index.
            key = _platform(platform)
            _check(key not in found and expected.get(key) == child, "platform digest mismatch")
            found[key] = (child, size)
        _check(found.keys() == expected.keys(), "incomplete platform coverage")
        return sum(_image_size(self._read(origin, name, child, size=size))
                   for child, size in found.values())

    def copy(self, origin, name, digest, tag):
        """One attempt only; even a timeout may mean the destination was written."""
        _check(self._token, "Docker Hub credentials required for copy")
        _check(isinstance(tag, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag),
               "invalid destination tag")
        src = _source(origin, name, digest)
        empty = str(self._root / "empty")
        args = ["--all", "--preserve-digests", "--src-tls-verify=true", "--dest-tls-verify=true",
                "--src-cert-dir", empty, "--dest-cert-dir", empty]
        # This includes public Docker Hub -> Docker Hub alias/backup copies.
        args.append("--src-no-creds")
        self._run("copy", *args, src, f"docker://docker.io/taffish/{name}:{tag}")
