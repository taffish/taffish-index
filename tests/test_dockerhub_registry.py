"""Offline skopeo contract tests; all subprocesses and retry delays are mocked."""
import base64
import hashlib
import json
from pathlib import Path
import stat
import subprocess
import sys
import traceback
import unittest
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from dockerhub_registry import Registry, RegistryError


def data(doc):
    return json.dumps(doc, indent=2).encode() + b"\n"


def digest(raw):
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def descriptor(raw, **fields):
    return dict(digest=digest(raw), size=len(raw), **fields)


def image(config, size):
    return data(dict(schemaVersion=2, config=descriptor(config),
                     layers=[dict(size=size, digest=digest(b"layer"))]))


def index(*children):
    return data(dict(schemaVersion=2, manifests=children))


def ok(raw=b""):
    return subprocess.CompletedProcess([], 0, raw)


AMD = {"os": "linux", "architecture": "amd64"}
ARM = {"os": "linux", "architecture": "arm", "variant": "v7"}
CFG = data(AMD)
FIRST = image(CFG, 1024)
SECOND = image(data(ARM), 512)
A = descriptor(FIRST, platform=AMD)
B = descriptor(SECOND, platform=ARM)
PROOF = descriptor(b"attestation", platform=dict(os="unknown", architecture="unknown"))
LIST = index(A, B, PROOF)
PINS = {"linux/amd64": digest(FIRST), "linux/arm/v7": digest(SECOND)}
TOKEN = "mock-not-a-real-token"


class TestRegistry(unittest.TestCase):
    def setUp(self):
        self.run_cmd = self.enterContext(patch("dockerhub_registry.subprocess.run"))
        self.pause = self.enterContext(patch("dockerhub_registry.time.sleep"))
        self.jitter = self.enterContext(patch("dockerhub_registry.random.uniform", return_value=0))

    def test_raw_list_checks_every_platform_without_layers_or_proof(self):
        self.run_cmd.side_effect = [ok(LIST), ok(FIRST), ok(SECOND)]
        with Registry(TOKEN) as registry:
            size = registry.inspect("ghcr.io", "demo", digest=digest(LIST), platforms=PINS)
        self.assertEqual(size, 1024 + 512 + len(CFG) + len(data(ARM)))
        commands = [c.args[0] for c in self.run_cmd.call_args_list]
        self.assertEqual([cmd[-1] for cmd in commands],
                         ["docker://ghcr.io/taffish/demo@" + digest(x) for x in (LIST, FIRST, SECOND)])
        for cmd in commands:
            self.assertLess(cmd.index("inspect"), cmd.index("--authfile"))
            self.assertIn("--no-creds", cmd)
            self.assertIn("--raw", cmd)
            self.assertNotIn("--config", cmd)

    def test_tag_crosscheck_is_anonymous_and_scoped_to_the_expected_repository(self):
        repo = "docker.io/taffish/demo"
        self.run_cmd.side_effect = [TimeoutError(), ok(data(dict(Repository=repo, Tags=["b", "a"])))]
        with Registry() as registry:
            self.assertEqual(registry.public_tags("demo"), {"a", "b"})
            cmd = self.run_cmd.call_args.args[0]
            self.assertIn("list-tags", cmd)
            self.assertIn("--no-creds", cmd)
            self.assertIn("--tls-verify=true", cmd)
            self.assertEqual(cmd[-1], "docker://" + repo)
            self.assertEqual(json.loads(Path(cmd[cmd.index("--authfile") + 1]).read_text()), {"auths": {}})
        self.pause.assert_called_once_with(1)

    def test_bad_registry_inventory_never_confirms_a_stale_count(self):
        repo = "docker.io/taffish/demo"
        with Registry() as registry:
            for raw in [b"{", b"[]", data({"Repository": "other", "Tags": ["a"]}),
                        *(data({"Repository": repo, "Tags": tags})
                          for tags in (None, "a", ["a", "a"], [{}]))]:
                self.run_cmd.return_value = ok(raw)
                with self.subTest(raw=raw), self.assertRaises(RuntimeError):
                    registry.public_tags("demo")
            self.run_cmd.reset_mock()
            with self.assertRaises(RuntimeError):
                registry.public_tags("../other")
            self.run_cmd.assert_not_called()

    def test_single_manifest_uses_raw_pinned_config(self):
        self.run_cmd.side_effect = [ok(FIRST), ok(CFG)]
        with Registry() as registry:
            self.assertEqual(registry.inspect("docker.io", "demo", digest(FIRST),
                                              {"linux/amd64": digest(FIRST)}), 1024 + len(CFG))
        manifest, config = [c.args[0] for c in self.run_cmd.call_args_list]
        self.assertEqual(manifest[-1], config[-1])
        self.assertIn("--no-creds", config)
        self.assertIn("--raw", config)
        self.assertIn("--config", config)
        self.assertNotIn("--config", manifest)

    def test_only_linux_arm64_v8_normalizes_and_never_masks_a_duplicate(self):
        arm64 = dict(os="linux", architecture="arm64")
        stated = dict(B, platform=dict(arm64, variant="v8"))
        implicit = dict(B, platform=arm64)
        pins = {"linux/arm64": digest(SECOND)}
        with Registry() as registry:
            for child, key in ((stated, "linux/arm64"), (implicit, "linux/arm64/v8")):
                raw = index(child)
                self.run_cmd.side_effect = [ok(raw), ok(SECOND)]
                registry.inspect("docker.io", "demo", digest(raw), {key: digest(SECOND)})
            for raw in (index(stated, implicit), index(dict(B, platform=dict(arm64, variant="v9")))):
                self.run_cmd.side_effect = [ok(raw)]
                with self.assertRaises(RuntimeError):
                    registry.inspect("docker.io", "demo", digest(raw), pins)
            with self.assertRaisesRegex(RuntimeError, "duplicate expected"):
                registry.inspect("docker.io", "demo", digest(LIST), {**pins, "linux/arm64/v8": digest(SECOND)})

    def test_fail_closed_on_digest_platform_or_size_change(self):
        cases = [
            (LIST, PINS, [LIST.rstrip()]),
            (LIST, PINS, [LIST, FIRST, FIRST]),
            (index(A, A, B), PINS, [index(A, A, B)]),
            (index(A), PINS, [index(A)]),
            (LIST, {"linux/amd64": digest(FIRST)}, [LIST]),
            (LIST, {**PINS, "linux/arm/v7": digest(FIRST)}, [LIST]),
            (FIRST, {"linux/arm64": digest(FIRST)}, [FIRST, CFG]),
            (FIRST, {"linux/amd64": digest(FIRST)}, [FIRST, data(ARM)]),
            (FIRST, {"linux/amd64": digest(LIST)}, [FIRST, CFG]),
            (b"not-json", PINS, [b"not-json"]),
        ]
        for bad in (dict(A, size=0), dict(A, size=False), dict(A, platform=None)):
            raw = index(bad, B)
            cases.append((raw, PINS, [raw, FIRST]))
        with Registry() as registry:
            for raw, pins, returned in cases:
                with self.subTest(digest=digest(raw), pins=pins):
                    self.run_cmd.side_effect = [ok(x) for x in returned]
                    with self.assertRaises(RuntimeError):
                        registry.inspect("docker.io", "demo", digest(raw), pins)
        self.pause.assert_not_called()

    def test_transient_read_retries_and_exhaustion(self):
        fail = subprocess.CompletedProcess([], 1, stderr=b"connection reset by peer " + TOKEN.encode())
        self.run_cmd.side_effect = [fail, subprocess.TimeoutExpired([], 1), ok(FIRST), ok(CFG)]
        with Registry() as registry:
            registry.inspect("ghcr.io", "demo", digest(FIRST), {"linux/amd64": digest(FIRST)})
            self.assertEqual(self.pause.call_args_list, [call(1), call(2)])
            self.run_cmd.reset_mock()
            self.run_cmd.side_effect = OSError(TOKEN)
            with self.assertRaisesRegex(RuntimeError, "execution error") as error:
                registry.inspect("ghcr.io", "demo", digest(LIST), PINS)
            self.assertNotIn(TOKEN, str(error.exception))
            self.assertEqual(self.run_cmd.call_count, 3)

    def test_registry_rate_limit_backoff_and_config_phase(self):
        self.jitter.side_effect = lambda low, high: high
        busy = subprocess.CompletedProcess([], 1, stderr=b"StatusCode: 429; Retry-After: 8")
        limited = subprocess.CompletedProcess([], 1, stderr=b"toomanyrequests: rate limit")
        self.run_cmd.side_effect = [ok(FIRST), busy, limited, limited]
        with Registry(TOKEN) as registry, self.assertRaises(RegistryError) as caught:
            registry.inspect("docker.io", "demo", digest(FIRST), {"linux/amd64": digest(FIRST)})
        self.assertEqual(self.pause.call_args_list, [call(12), call(3)])
        self.assertEqual(self.run_cmd.call_count, 4)  # The successful manifest was not fetched again.
        self.assertIn("phase=config", str(caught.exception))
        self.assertEqual(caught.exception.kind, "rate-limit")
        self.assertTrue(caught.exception.retryable)

    def test_pull_quota_defers_remaining_shard_instead_of_retrying(self):
        self.run_cmd.return_value = subprocess.CompletedProcess([], 1,
            stderr=b"HTTP 429: You have reached your unauthenticated pull rate limit")
        with Registry() as registry:
            for name in ("first", "second"):
                with self.assertRaises(RegistryError) as caught:
                    registry.public_tags(name)
                self.assertEqual(caught.exception.kind, "pull-quota")
                self.assertFalse(caught.exception.retryable)
        self.run_cmd.assert_called_once()
        self.pause.assert_not_called()

    def test_permanent_unknown_and_long_wait_failures_stop_immediately(self):
        for message, kind in [
            (b"unauthorized: authentication required", "unauthorized"),
            (b"unexpected HTTP status: 403 Forbidden", "denied"),
            (b"manifest unknown", "not-found"),
            (b"HTTP/1.1 429 Too Many Requests\nRetry-After: 3600", "rate-limit"),
            (b"error parsing HTTP 503 response body; Retry-After: junk", "server"),
            (b"unknown error \xff", "unknown"),
        ]:
            with self.subTest(message=message):
                self.run_cmd.reset_mock()
                self.run_cmd.return_value = subprocess.CompletedProcess([], 1, stderr=message)
                with Registry() as registry, self.assertRaises(RegistryError) as caught:
                    registry.public_tags("demo")
                self.assertEqual(caught.exception.kind, kind)
                self.assertFalse(caught.exception.retryable)
                self.run_cmd.assert_called_once()
                self.pause.assert_not_called()

    def test_writer_verifies_docker_hub_as_a_public_reader(self):
        self.run_cmd.side_effect = [ok(LIST), ok(FIRST), ok(SECOND), ok(FIRST), ok(CFG)]
        with Registry(TOKEN) as registry:
            registry.inspect("docker.io", "demo", digest(LIST), PINS)
            registry.inspect("docker.io", "demo", digest(FIRST), {"linux/amd64": digest(FIRST)})
            self.assertEqual(self.run_cmd.call_count, 5)
            for invocation in self.run_cmd.call_args_list:
                cmd = invocation.args[0]
                self.assertIn("--no-creds", cmd)
                auth = Path(cmd[cmd.index("--authfile") + 1])
                self.assertEqual(json.loads(auth.read_text()), {"auths": {}})

    def test_copy_uses_private_authfile_and_preserves_entire_index(self):
        for options in ({}, {"username": "owner123"}):
            with self.subTest(options=options):
                self.check_copy(options)

    def check_copy(self, options):
        self.run_cmd.return_value = ok()
        with Registry(TOKEN, **options) as registry:
            for origin in ("docker.io", "ghcr.io"):
                registry.copy(origin, "demo", digest(LIST), "1.0-r1")
                args, kwargs = self.run_cmd.call_args
                cmd = args[0]
                self.assertNotIn("--authfile", cmd)
                self.assertLess(cmd.index("copy"), cmd.index("--dest-authfile"))
                auth = Path(cmd[cmd.index("--dest-authfile") + 1])
                self.assertEqual(stat.S_IMODE(auth.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(auth.parent.stat().st_mode), 0o700)
                login = options.get("username", "taffish")
                value = base64.b64encode(f"{login}:{TOKEN}".encode()).decode()
                self.assertEqual(json.loads(auth.read_text()), {"auths": {"docker.io": {"auth": value}}})
                self.assertEqual(cmd[-2:], [f"docker://{origin}/taffish/demo@{digest(LIST)}",
                                           "docker://docker.io/taffish/demo:1.0-r1"])
                self.assertIn("--all", cmd)
                self.assertIn("--preserve-digests", cmd)
                self.assertIn("--src-no-creds", cmd)
                self.assertNotIn("--dest-no-creds", cmd)
                self.assertEqual(cmd[cmd.index("--retry-times") + 1], "0")
                self.assertGreater(kwargs["timeout"], 0)
                self.assertEqual(kwargs["stderr"], subprocess.PIPE)
                self.assertNotIn("REGISTRY_AUTH_FILE", kwargs["env"])
                self.assertEqual(kwargs["env"]["DOCKER_CONFIG"], str(auth.parent))
                for secret in (TOKEN, value):
                    self.assertNotIn(secret, repr((args, kwargs)))
        self.assertFalse(auth.parent.exists())

    def test_copy_failure_is_redacted_and_never_replayed(self):
        for failure in (subprocess.TimeoutExpired([TOKEN], 10, stderr=TOKEN.encode()),
                        subprocess.CompletedProcess([], 1, stderr=TOKEN.encode()), OSError(TOKEN)):
            self.run_cmd.reset_mock()
            self.run_cmd.side_effect = [failure]
            with self.assertRaises(RuntimeError) as error:
                with Registry(TOKEN) as registry:
                    registry.copy("ghcr.io", "demo", digest(LIST), "latest")
            self.assertNotIn(TOKEN, str(error.exception))
            self.run_cmd.assert_called_once()
            self.pause.assert_not_called()
            cmd = self.run_cmd.call_args.args[0]
            self.assertFalse(Path(cmd[cmd.index("--dest-authfile") + 1]).exists())

    def test_copy_reports_only_trusted_references_and_allowlisted_signals(self):
        for phase, message, status, kind in [
            ("source", "reading manifest: HTTP 429 Too Many Requests", 429, "rate-limit"),
            ("destination", "writing manifest: Status Code: 503", 503, "server"),
            ("destination", "trying to reuse blob at destination: denied", None, "denied"),
        ]:
            self.run_cmd.reset_mock()
            raw = (f"https://private.example/path?signature={TOKEN}\nAuthorization: Bearer {TOKEN}\n"
                   f"{message}\nRetry-After: 15").encode()
            self.run_cmd.return_value = subprocess.CompletedProcess([], 1, stderr=raw)
            with Registry(TOKEN) as registry, self.assertRaises(RegistryError) as caught:
                registry.copy("ghcr.io", "demo", digest(LIST), "latest")
            error = caught.exception
            diagnostic = "".join(traceback.format_exception(error))
            for secret in (TOKEN, "private.example", "signature=", "Bearer"):
                self.assertNotIn(secret, diagnostic)
            self.assertIn("source=docker://ghcr.io/taffish/demo@", str(error))
            self.assertIn("target=docker://docker.io/taffish/demo:latest", str(error))
            self.assertIn("phase=" + phase, str(error))
            self.assertEqual((error.status, error.kind, error.retry_after), (status, kind, 15))
            self.assertEqual(error.retryable, status in (429, 503))
            self.run_cmd.assert_called_once()
            self.pause.assert_not_called()

    def test_timeout_also_respects_long_registry_retry_after(self):
        raw = f"unexpected status from HEAD request to https://example.org/?token={TOKEN}: ".encode()
        raw += b"429 Too Many Requests\nRetry-After: 7200\n"
        self.run_cmd.side_effect = subprocess.TimeoutExpired([TOKEN], 60, stderr=raw)
        with Registry() as registry, self.assertRaises(RegistryError) as caught:
            registry.public_tags("demo")
        error = caught.exception
        self.assertEqual((error.status, error.kind, error.retry_after), (429, "rate-limit", 7200))
        self.assertFalse(error.retryable)
        self.assertNotIn(TOKEN, "".join(traceback.format_exception(error)))
        self.run_cmd.assert_called_once()
        self.pause.assert_not_called()

    def test_reject_unscoped_references_and_anonymous_writes(self):
        with Registry() as registry, self.assertRaises(RuntimeError):
            registry.copy("ghcr.io", "demo", digest(LIST), "latest")
        with Registry(TOKEN) as registry:
            for origin, name, pin, tag in (("other.io", "demo", digest(LIST), "latest"),
                                           ("docker.io", "other/demo", digest(LIST), "latest"),
                                           ("ghcr.io", "demo", "latest", "1.0-r1"),
                                           ("ghcr.io", "demo", digest(LIST), "x/other")):
                with self.assertRaises(RuntimeError):
                    registry.copy(origin, name, pin, tag)
        self.run_cmd.assert_not_called()


if __name__ == "__main__":
    unittest.main()
