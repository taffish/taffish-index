"""Digest-pinned registry transport. Publication and read-back belong to the caller."""
import base64
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time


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

    def __init__(self, token=None):
        _check(token is None or (isinstance(token, str) and token.strip() == token and token),
               "invalid Docker Hub credentials")
        self._token = token

    def __enter__(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="taffish-skopeo-")
        self._root = Path(self._tmp.name)
        try:
            (self._root / "registries.conf").touch(mode=0o600)
            (self._root / "empty").mkdir()
            auths = {}
            if self._token:
                auth = base64.b64encode(f"taffish:{self._token}".encode()).decode("ascii")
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
        reading = action in ("inspect", "list-tags")
        # Do not inherit PATH, registry credentials, proxy settings or user config.
        root = str(self._root)
        env = {key: root for key in ("XDG_CONFIG_HOME", "XDG_RUNTIME_DIR", "XDG_CACHE_HOME",
                                     "XDG_DATA_HOME", "DOCKER_CONFIG", "TMPDIR")}
        cmd = ["skopeo", "--registries-conf", str(self._root / "registries.conf"),
               "--registries.d", str(self._root / "empty"), action,
               "--authfile", self._auth, "--retry-times", "0", *args]
        for attempt in range(3 if reading else 1):
            if attempt:
                time.sleep(2 ** (attempt - 1))
            try:
                result = subprocess.run(cmd, env=env, cwd=root, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE if reading else subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, timeout=60 if reading else 1800)
            except subprocess.TimeoutExpired:
                reason = "timeout"
            except (OSError, subprocess.SubprocessError):
                reason = "execution error"
            else:
                if result.returncode == 0:
                    return result.stdout
                reason = f"exit {result.returncode}"
        raise RuntimeError(f"skopeo {action} failed ({reason})")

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
        if origin == "ghcr.io" or not self._token:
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
        if origin == "ghcr.io":
            args.append("--src-no-creds")
        self._run("copy", *args, src, f"docker://docker.io/taffish/{name}:{tag}")
