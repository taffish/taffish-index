"""Offline tests of Docker Hub HTTP contracts, never using account credentials."""
from io import BytesIO
import json
from pathlib import Path
from ssl import SSLCertVerificationError
import sys
import traceback
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from dockerhub_api import Hub, HubError

API = "https://hub.docker.com/v2"
REPOS = "/namespaces/taffish/repositories"
REPO = REPOS + "/demo"
RULE = r"^[0-9.]+-r[0-9]+$"
LOGIN = {"access_token": "issued.token"}
INFO = {"namespace": "taffish", "name": "demo", "is_private": True}


def response(obj):
    if isinstance(obj, Exception):
        return obj
    body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
    result = BytesIO(body)
    result.headers = {"Content-Length": str(len(body))}
    return result


def error(code, **headers):
    return HTTPError("secret", code, "secret", headers, BytesIO(b"secret"))


class DockerHubAPI(unittest.TestCase):
    def setUp(self):
        self.build = self.enterContext(patch("dockerhub_api.build_opener"))
        self.send = self.build.return_value.open
        self.pause = self.enterContext(patch("dockerhub_api.time.sleep"))
        self.jitter = self.enterContext(patch("dockerhub_registry.random.uniform", return_value=0))

    def replies(self, *objects):
        self.send.reset_mock()
        self.send.side_effect = [response(obj) for obj in objects]

    def check(self, i, method, path, body=None, auth=False):
        request = self.send.call_args_list[i].args[0]
        self.assertEqual(request.full_url, API + path)
        self.assertEqual(request.get_method(), method)
        self.assertEqual(json.loads(request.data) if request.data else None, body)
        self.assertEqual(request.get_header("Authorization"), "Bearer issued.token" if auth else None)
        if body is not None:
            self.assertEqual(request.get_header("Content-type"), "application/json")

    def test_anonymous_reads_only(self):
        tag = {"name": "1.0-r1", "digest": "sha256:fixture"}
        self.replies(INFO, tag, error(404), error(404))
        hub = Hub()
        self.assertEqual(hub.repo("demo"), INFO)  # visibility is for the caller to check
        self.assertEqual(hub.tag("demo", "1.0-r1"), tag)
        self.assertIsNone(hub.repo("demo"))
        self.assertIsNone(hub.tag("demo", "1.0-r1"))
        self.check(0, "GET", REPO)
        self.check(1, "GET", REPO + "/tags/1.0-r1")
        for method, args in [(hub.create, ()), (hub.describe, ("x", "y")),
                             (hub.verify_rule, (RULE,)), (hub.lock, (RULE,))]:
            with self.assertRaisesRegex(HubError, "credentials"):
                method("demo", *args)
        self.assertEqual(self.send.call_count, 4)

    def test_explicit_writes_and_rule_preview(self):
        settings = {"enabled": True, "rules": [RULE]}
        self.replies(LOGIN, {}, {}, {"tags": ["1.0-r1"]}, {}, dict(INFO, immutable_tags_settings=settings))
        hub = Hub("maintainer", "secret")
        hub.create("demo")
        hub.describe("demo", "Example", "完整说明")
        self.assertEqual(hub.verify_rule("demo", RULE), ["1.0-r1"])
        hub.lock("demo", RULE)
        self.assertEqual(hub.repo("demo")["immutable_tags_settings"], settings)
        self.check(0, "POST", "/auth/token", {"identifier": "maintainer", "secret": "secret"})
        self.check(1, "POST", REPOS, {"namespace": "taffish", "name": "demo",
                                      "registry": "docker.io", "is_private": False}, True)
        self.check(2, "PATCH", "/repositories/taffish/demo/",
                   {"description": "Example", "full_description": "完整说明"}, True)
        self.check(3, "POST", REPO + "/immutabletags/verify", {"regex": RULE}, True)
        self.check(4, "PATCH", REPO + "/immutabletags",
                   {"immutable_tags": True, "immutable_tags_rules": [RULE]}, True)
        self.check(5, "GET", REPO, auth=True)

    def test_pagination_uses_only_canonical_urls(self):
        a, b = {"name": "1", "id": 4}, {"name": "latest", "id": 5}
        self.replies(LOGIN, {"count": 2, "results": [a], "next": "https://example.org/"},
                     {"count": 2, "results": [b], "next": None},
                     {"count": 0, "results": [], "next": None})
        hub = Hub(token="secret")
        self.assertEqual(hub.tags("demo"), {"1": a, "latest": b})
        self.assertEqual(hub.tags("demo"), {})
        self.check(1, "GET", REPO + "/tags?page=1&page_size=100", auth=True)
        self.check(2, "GET", REPO + "/tags?page=2&page_size=100", auth=True)

    def test_incomplete_tag_lists_never_return_partial_results(self):
        first = {"count": 2, "results": [{"name": "1"}], "next": "more"}
        for pages in [
            [dict(first, count=True)], [dict(first, count=-1)],
            [dict(first, results=[])], [dict(first, results=[{}])], [error(404)],
            [{"count": 0, "results": []}], [first, dict(first, next=None)],
            [first, dict(first, count=3, next=None, results=[{"name": "2"}, {"name": "3"}])],
            [first, error(404)],
        ]:
            self.replies(*pages)
            with self.subTest(pages=pages), self.assertRaises(HubError):
                Hub().tags("demo")

    @patch("dockerhub_api.Registry")
    def test_count_recovers_on_full_reread(self, registry):
        first = dict(count=1, results=[{"name": "1"}], next="more")
        last = dict(count=1, results=[{"name": "2"}], next=None)
        self.replies(first, last, dict(first, count=2),
                     dict(last, count=2, results=[{"name": "2", "id": 9}]))
        self.assertEqual(Hub().tags("demo")["2"]["id"], 9)
        self.assertEqual(self.send.call_count, 4)
        for i, page in enumerate([1, 2, 1, 2]):
            self.check(i, "GET", f"{REPO}/tags?page={page}&page_size=100")
        self.pause.assert_called_once_with(1)
        registry.assert_not_called()

    @patch("dockerhub_api.Registry")
    def test_stale_count_requires_the_exact_public_registry_set(self, registry):
        rows = [{"name": name, "id": i} for i, name in enumerate(
            ["latest", "1.5-r1", "legacy-20250307", "1.4"])]
        names = {row["name"] for row in rows}
        lookup = registry.return_value.__enter__.return_value.public_tags
        lookup.return_value = names
        for count in (2, 5):
            self.pause.reset_mock()
            self.replies(LOGIN, *[dict(count=count, results=rows, next=None)] * 3)
            with self.assertLogs(level="WARNING"):
                self.assertEqual(Hub(token="secret").tags("demo"), {r["name"]: r for r in rows})
            self.assertEqual([c.args for c in self.pause.call_args_list], [(1,), (2,)])
            registry.assert_called_with()
            lookup.assert_called_with("demo")
        for mismatch in (names - {"latest"}, names | {"extra"}, (names - {"1.4"}) | {"1.3"}):
            self.replies(*[dict(count=5, results=rows, next=None)] * 3)
            lookup.return_value = mismatch
            with self.assertRaisesRegex(HubError, "lists differ"):
                Hub().tags("demo")
        self.replies(*[dict(count=2, results=rows, next=None)] * 3)
        lookup.side_effect = RuntimeError("Registry unavailable")
        with self.assertRaisesRegex(RuntimeError, "Registry unavailable"):
            Hub().tags("demo")

    def test_retry_only_safe_requests(self):
        self.replies(error(429, **{"Retry-After": "4"}), TimeoutError(), INFO)
        self.assertEqual(Hub().repo("demo"), INFO)
        self.assertEqual([c.args for c in self.pause.call_args_list], [(4,), (2,)])
        self.replies(LOGIN, error(503), {"tags": []})
        self.assertEqual(Hub(token="secret").verify_rule("demo", RULE), [])
        for failure in [error(404), error(503), TimeoutError()]:
            self.replies(LOGIN, failure)
            with self.assertRaises(HubError):
                Hub(token="secret").create("demo")
            self.assertEqual(self.send.call_count, 2)

    @patch("dockerhub_registry.time.time", return_value=1700000000)
    def test_retry_after_date_and_jitter_are_bounded(self, now):
        self.jitter.side_effect = lambda low, high: high
        self.replies(error(429, **{"Retry-After": "Tue, 14 Nov 2023 22:13:30 GMT"}),
                     error(503, **{"Retry-After": "60"}), INFO)
        self.assertEqual(Hub().repo("demo"), INFO)
        self.assertEqual([c.args for c in self.pause.call_args_list], [(15,), (60,)])
        self.pause.reset_mock()
        for value in ("61", "Tue, 14 Nov 2023 22:15:00 GMT", "secret", "9" * 5000):
            self.replies(error(429, **{"Retry-After": value}))
            with self.assertRaises(HubError) as caught:
                Hub().repo("demo")
            self.assertFalse(caught.exception.retryable)
            self.assertNotIn(value, str(caught.exception))
            self.send.assert_called_once()
        self.pause.assert_not_called()

    def test_uncertain_writes_expose_retry_policy_without_replay(self):
        for failure, kind, retryable, delay in [
            (error(429, **{"Retry-After": "9"}), "rate-limit", True, 9),
            (error(503), "server", True, 0), (TimeoutError("secret"), "timeout", True, 0),
            (URLError(SSLCertVerificationError("secret")), "tls", False, 0),
            (URLError(TimeoutError("secret")), "timeout", True, 0),
            (error(403), "denied", False, 0), (error(409), "conflict", False, 0),
            (error(429, **{"Retry-After": "600"}), "rate-limit", False, 600),
        ]:
            self.replies(LOGIN, failure)
            with self.assertRaises(HubError) as caught:
                Hub(token="secret").describe("demo", "secret", "secret")
            exc = caught.exception
            self.assertEqual((exc.kind, exc.retryable, exc.retry_after), (kind, retryable, delay))
            self.assertNotIn("secret", "".join(traceback.format_exception(exc)))
            self.assertEqual(self.send.call_count, 2)
            self.pause.assert_not_called()

    def test_no_error_body_or_secret_in_diagnostics(self):
        for failure in [error(401), error(403), error(404), error(302),
                        {"access_token": "secret\nbad"}, b"secret", {}, []]:
            self.replies(failure)
            with self.assertRaises(HubError) as caught:
                Hub(token="secret")
            self.assertNotIn("secret", "".join(traceback.format_exception(caught.exception)))
        for code in (401, 403, 429, 503):
            self.replies(*[error(code) for _ in range(3)])
            with self.assertRaisesRegex(HubError, f"HTTP {code}"):
                Hub().repo("demo")
            self.assertEqual(self.send.call_count, 3 if code in (429, 503) else 1)
        self.assertIsNone(self.build.call_args.args[0].redirect_request(None, None, 302, "", {}, ""))

    def test_refresh_bearer_only_once_after_explicit_rejection(self):
        self.replies(LOGIN, error(401), {"access_token": "renewed"}, INFO)
        self.assertEqual(Hub("owner123", "secret").repo("demo"), INFO)
        for attempt in (0, 2):
            self.check(attempt, "POST", "/auth/token", {"identifier": "owner123", "secret": "secret"})
        self.check(1, "GET", REPO, auth=True)
        self.assertEqual(self.send.call_args.args[0].get_header("Authorization"), "Bearer renewed")
        self.replies(LOGIN, error(401), LOGIN, error(401))
        with self.assertRaisesRegex(HubError, "HTTP 401"):
            Hub(token="secret").lock("demo", RULE)
        self.assertEqual(self.send.call_count, 4)
        self.replies(LOGIN, error(401), error(403))
        with self.assertRaisesRegex(HubError, "HTTP 403") as caught:
            Hub(token="secret").lock("demo", RULE)
        self.assertNotIn("secret", "".join(traceback.format_exception(caught.exception)))

    def test_invalid_inputs_and_responses_fail_closed(self):
        self.replies(LOGIN)
        hub = Hub(token="secret")
        for value in ("", "..", "other/demo", "abc?delete", "name\n"):
            with self.assertRaises(HubError):
                hub.create(value)
            with self.assertRaises(HubError):
                hub.tag("demo", value)
        for method in (hub.lock, hub.verify_rule):
            with self.assertRaises(HubError):
                method("demo", "")
        self.assertEqual(self.send.call_count, 1)
        self.replies(dict(INFO, namespace="other"), {"name": "2"}, {"tags": None}, {"tags": [42]})
        with self.assertRaises(HubError):
            hub.repo("demo")
        with self.assertRaises(HubError):
            hub.tag("demo", "1")
        for _ in range(2):
            with self.assertRaises(HubError):
                hub.verify_rule("demo", RULE)


if __name__ == "__main__":
    unittest.main()
