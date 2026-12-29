"""Small Docker Hub v2 client for taffish. Callers own policy and write read-back."""
from http.client import HTTPException
import json
import logging
import re
from ssl import SSLCertVerificationError
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from dockerhub_registry import Registry, TransportError, retry_delay, retry_seconds


API = "https://hub.docker.com/v2"
REPOS = "/namespaces/taffish/repositories"
MAX_RESPONSE = 16 * 1024**2
PAGE_SIZE = 100


class HubError(TransportError):
    """Never include response bodies, credentials or raw transport errors."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def repository(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*", name):
        raise HubError("invalid Docker Hub repository name")
    return f"{REPOS}/{name}"


def tag_name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", value):
        raise HubError("invalid Docker Hub tag name")
    return value


class Hub:
    def __init__(self, username="taffish", token=None):
        self._client = build_opener(NoRedirect())
        self._bearer = None
        if token:
            if not isinstance(token, str) or not token.strip() or not isinstance(username, str) or not username.strip():
                raise HubError("invalid Docker Hub credentials")
            self._credentials = {"identifier": username, "secret": token}
            self._authenticate()

    def _authenticate(self):
        result = self._request("POST", "/auth/token", self._credentials)
        bearer = result.get("access_token")
        if not isinstance(bearer, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", bearer):
            raise HubError("invalid Docker Hub access token response")
        self._bearer = bearer

    def _request(self, method, path, payload=None, *, missing=False, write=False):
        headers = {"Accept": "application/json", "User-Agent": "TAFFISH-Index"}
        if self._bearer and path != "/auth/token":
            headers["Authorization"] = "Bearer " + self._bearer
        elif method != "GET" and path != "/auth/token":
            raise HubError("Docker Hub credentials required")
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode()
        label = f"Docker Hub {method} {path}"
        # Replay uncertain outcomes only for reads, token exchange and previews.
        for attempt in range(3):
            request = Request(API + path, data=data, headers=headers, method=method)
            try:
                with self._client.open(request, timeout=30) as response:
                    if write:
                        return
                    body = response.read(MAX_RESPONSE + 1)
                    if len(body) > MAX_RESPONSE:
                        raise HubError(f"{label}: response too large")
                    if "Content-Length" in response.headers and len(body) != int(response.headers["Content-Length"]):
                        raise HTTPException("truncated response")
                    obj = json.loads(body)
                    if not isinstance(obj, dict):
                        raise HubError(f"{label}: expected JSON object")
                    return obj
            except HTTPError as exc:
                exc.close()
                if missing and exc.code == 404:
                    return None
                retry = retry_seconds((exc.headers or {}).get("Retry-After"))
                error = HubError(label, status=exc.code, retry_after=retry)
            except (HTTPException, OSError) as exc:
                reason = getattr(exc, "reason", exc)  # urllib wraps some socket errors.
                if isinstance(reason, SSLCertVerificationError):
                    error = HubError(label, kind="tls")
                elif isinstance(reason, TimeoutError):
                    error = HubError(label, kind="timeout")
                else:
                    error = HubError(f"{label}: transport error", kind="transport")
            except (ValueError, RecursionError):
                raise HubError(f"{label}: malformed response") from None
            # A 401 explicitly rejected the request. Refresh outside the handler to avoid
            # chaining the raw HTTP exception if authentication also fails.
            if error.status == 401 and attempt == 0 and request.has_header("Authorization"):
                self._authenticate()
                headers["Authorization"] = "Bearer " + self._bearer
                continue
            if write or not error.retryable or attempt == 2:
                raise error
            time.sleep(retry_delay(attempt, error.retry_after))

    def repo(self, name):
        result = self._request("GET", repository(name), missing=True)
        if result is not None and (result.get("namespace"), result.get("name")) != ("taffish", name):
            raise HubError("Docker Hub repository identity mismatch")
        return result

    def tag(self, name, tag):
        result = self._request("GET", f"{repository(name)}/tags/{tag_name(tag)}", missing=True)
        if result is not None and result.get("name") != tag:
            raise HubError("Docker Hub tag identity mismatch")
        return result

    def tags(self, name):
        """Retry a stale total from scratch; only accept independently confirmed names."""
        for delay in (0, 1, 2):
            if delay:
                time.sleep(delay)
            found, total = self._tag_pages(name)
            if len(found) == total:
                return found
        with Registry() as registry:
            if registry.public_tags(name) != found.keys():
                raise HubError(f"Docker Hub and Registry tag lists differ for {name}")
        logging.warning("Docker Hub count for %s is %d; Registry confirmed all %d tags",
                        name, total, len(found))
        return found

    def _tag_pages(self, name):
        """Never send credentials to a server-supplied pagination URL."""
        path = repository(name) + "/tags"
        found = {}
        total = None
        page = 1
        while True:
            obj = self._request("GET", f"{path}?page={page}&page_size={PAGE_SIZE}")
            count, rows, more = obj.get("count"), obj.get("results"), obj.get("next")
            if (type(count) is not int or count < 0 or total not in (None, count)
                    or not isinstance(rows, list) or len(rows) > PAGE_SIZE or "next" not in obj
                    or (more is not None and (not isinstance(more, str) or not more.strip()))):
                raise HubError(f"invalid Docker Hub tag page for {name}")
            total = count
            for row in rows:
                tag = tag_name(row.get("name") if isinstance(row, dict) else None)
                if tag in found:
                    raise HubError(f"duplicate Docker Hub tag for {name}")
                found[tag] = row
            if more is None:
                return found, total
            if not rows or page >= 1000:
                raise HubError(f"incomplete Docker Hub tag pagination for {name}")
            page += 1

    def create(self, name):
        repository(name)
        self._request("POST", REPOS, {"namespace": "taffish", "name": name, "registry": "docker.io",
                                      "is_private": False}, write=True)

    def describe(self, name, short, full):
        # Docker's terraform-provider-docker/internal/hubclient: UpdateRepository.
        repository(name)
        if not isinstance(short, str) or not isinstance(full, str):
            raise HubError("invalid Docker Hub description")
        self._request("PATCH", f"/repositories/taffish/{name}/",
                      {"description": short, "full_description": full}, write=True)

    def verify_rule(self, name, regex):
        if not isinstance(regex, str) or not regex.strip():
            raise HubError("empty immutable tag rule")
        result = self._request("POST", repository(name) + "/immutabletags/verify", {"regex": regex})
        tags = result.get("tags")
        if not isinstance(tags, list):
            raise HubError("invalid Docker Hub immutable tag preview")
        return [tag_name(tag) for tag in tags]

    def lock(self, name, regex):
        """Replace the whole rule set. Caller must check immutable_tags_settings before and after."""
        if not isinstance(regex, str) or not regex.strip():
            raise HubError("empty immutable tag rule")
        self._request("PATCH", repository(name) + "/immutabletags",
                      {"immutable_tags": True, "immutable_tags_rules": [regex]}, write=True)
