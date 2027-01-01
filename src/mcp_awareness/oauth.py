# mcp-awareness — ambient system awareness for AI agents
# Copyright (C) 2026 Chris Means
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""OAuth 2.1 resource server — JWKS-based token validation for external providers."""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import logging
import re
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from urllib.error import HTTPError

import anyio.to_thread
import jwt
from jwt import PyJWK, PyJWKClientConnectionError, PyJWKClientError
from jwt.api_jwk import PyJWKSet

from .helpers import safe_url_for_log

logger = logging.getLogger(__name__)

# Seconds before a JWKS fetch is given up (PyJWT's per-read default is 30).
JWKS_FETCH_TIMEOUT = 5
# The largest JWKS response accepted, in bytes.
JWKS_MAX_BYTES = 1024 * 1024
# After a failed fetch, don't try again for this long: during an outage only
# one request in this window waits for the timeout.
JWKS_FAILURE_BACKOFF = 30
# An unknown ``kid`` forces a fetch at most this often. Inside this window of
# the last fetch, a token with an unknown ``kid`` gets "try again shortly"
# (503): its key may have been rotated in moments ago. A ``kid`` the last
# fetch was made for, and didn't find, gets 401.
JWKS_REFRESH_COOLDOWN = 10
# A kid that a fetch was made for and didn't find gets 401 until the next
# fetch, not "try again shortly". At most this many are remembered.
JWKS_MISSING_KIDS_MAX = 1000
# How long a cached key set is used after the last successful fetch, while
# refreshes fail. Past this, the keys are dropped: tokens get "keys
# unavailable" (503) until a fetch succeeds, as when none were ever fetched.
JWKS_MAX_STALENESS = 24 * 3600
# "Using the cached keys" warnings are logged at most this often.
_WARNING_INTERVAL = 60


def _proxy_for(scheme: str, netloc: str) -> tuple[str, int | None, dict[str, str]] | None:
    """The proxy for *netloc* (host:port), as urllib would choose it from the environment.

    Returns (proxy host, proxy port, extra headers carrying any credentials in
    the proxy URL), or None to connect directly (no proxy, or ``NO_PROXY``).
    """
    proxy = urllib.request.getproxies().get(scheme)
    if not proxy or urllib.request.proxy_bypass(netloc):
        return None
    if "://" not in proxy:
        proxy = f"http://{proxy}"
    parts = urllib.parse.urlsplit(proxy)
    headers: dict[str, str] = {}
    if parts.username is not None:
        user = urllib.parse.unquote(parts.username)
        password = urllib.parse.unquote(parts.password or "")
        token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
        headers["Proxy-Authorization"] = f"Basic {token}"
    return parts.hostname or "", parts.port, headers


def _unverified_claims(token: str) -> dict[str, object]:
    """Read a JWT's claims without checking anything, for a fast reject only.

    Raises jwt.DecodeError for a token that isn't a JWT, as jwt.decode does.
    """
    try:
        payload = jwt.utils.base64url_decode(token.split(".")[1].encode("ascii"))
        claims = json.loads(payload)
    except (IndexError, ValueError, UnicodeError) as exc:
        raise jwt.DecodeError("Invalid token") from exc
    if not isinstance(claims, dict):
        raise jwt.DecodeError("Invalid token payload")
    return claims


def _is_refusal(exc: Exception) -> bool:
    """Whether the provider answered no, rather than couldn't answer right now."""
    return isinstance(exc, HTTPError) and 400 <= exc.code < 500 and exc.code not in (408, 429)


def same_issuer(one: object, other: str) -> bool:
    """Whether two issuers are the same, with or without a slash at the end.

    Some providers' issuers end in one, such as Auth0's, and it's easily lost in settings.
    """
    return isinstance(one, str) and one.removesuffix("/") == other.removesuffix("/")


class NowAndThen:
    """Runs something that blocks, such as asking the provider, off the event loop.

    One at a time, and at most every *interval* seconds. The caller that starts it waits
    for up to *wait* seconds; the others don't wait.
    """

    def __init__(self, work: Callable[[], object], interval: float = 30, wait: float = 5) -> None:
        self._work = work
        self._interval = interval
        self._wait = wait
        self._next = 0.0
        self._thread: threading.Thread | None = None

    async def __call__(self) -> None:
        now = time.monotonic()
        if now < self._next or (self._thread is not None and self._thread.is_alive()):
            return
        self._next = now + self._interval
        self._thread = threading.Thread(target=self._work, daemon=True)
        self._thread.start()
        await anyio.to_thread.run_sync(self._thread.join, self._wait, abandon_on_cancel=True)


class UserinfoUnavailable(Exception):
    """The provider's userinfo endpoint can't say who a token belongs to right now."""


def _email_verified(claims: dict[str, object]) -> str:
    """ "true" if the provider says it verified the email. Some send it as text."""
    return "true" if str(claims.get("email_verified")).lower() == "true" else "false"


def _check_uri(uri: str) -> None:
    if urllib.parse.urlparse(uri).scheme.lower() not in ("http", "https"):
        raise ValueError(f"JWKS URI must be http or https: {safe_url_for_log(uri)}")


class _SigningKeys:
    """The provider's signing keys, cached and refreshed in place.

    A failed or unusable fetch keeps the last good key set, until
    ``JWKS_MAX_STALENESS`` after it was fetched; then it's dropped, as if
    none had been fetched. One fetch runs at a time. A token whose ``kid``
    is cached never waits for a fetch: when the set is stale, it's
    refreshed in the background. ``PyJWKClientConnectionError`` means the key a token needs
    can't be had right now (nothing cached, the fetch failed, or the ``kid``
    is new and the set was fetched moments ago), so the token may still be
    valid. This doesn't use ``PyJWKClient``, whose caching and locking differ
    between PyJWT versions.
    """

    def __init__(self, uri: str, ttl: float, find_uri: Callable[[], str] | None = None) -> None:
        """*find_uri*, if given, says where the keys are before each fetch, until one works.
        It must return well within ``JWKS_FETCH_TIMEOUT``."""
        _check_uri(uri)
        self.uri = uri
        self._find_uri = find_uri
        self._ttl = ttl
        self._keys: dict[str, PyJWK] = {}
        self._fetched_at: float | None = None
        self._failed_at: float | None = None
        self._warned_at: float | None = None
        self._fetching = False
        self._generation = 0  # counts successful fetches
        # kids a fetch since the last successful one was made for and didn't
        # find: until the next fetch, they get 401 rather than "try again".
        self._missing: set[str] = set()
        self._cond = threading.Condition()
        # The socket the current fetch worker is using, so the waiting side
        # can cut it at the deadline.
        self._sock: socket.socket | None = None
        self._conn: http.client.HTTPConnection | None = None
        self._worker: threading.Thread | None = None  # the latest fetch worker

    def get(self, kid: str) -> PyJWK:
        """Return the signing key for *kid*, fetching the key set if needed.

        Raises:
            PyJWKClientConnectionError: the key can't be had right now.
            PyJWKClientError: the provider doesn't publish *kid*.
        """
        with self._cond:
            seen_generation = self._generation
            # Don't wait longer than one fetch should take for someone else's.
            wait_until = time.monotonic() + JWKS_FETCH_TIMEOUT + 1
            while True:
                now = time.monotonic()
                self._drop_if_too_old(now)
                key = self._keys.get(kid)
                age = None if self._fetched_at is None else now - self._fetched_at
                stale = age is None or age >= self._ttl
                if key is not None:
                    if stale and not self._fetching and not self._backing_off(now):
                        self._fetching = True
                        try:
                            threading.Thread(target=self._refresh, daemon=True).start()
                        except Exception:
                            self._fetching = False
                            logger.warning("Couldn't start a JWKS refresh", exc_info=True)
                    return key
                if self._generation != seen_generation:
                    # A fetch finished while we waited, and kid isn't in it.
                    self._note_missing(kid)
                    raise PyJWKClientError(f"Unable to find a signing key that matches: {kid!r}")
                if age is not None and age < JWKS_REFRESH_COOLDOWN:
                    if kid in self._missing:
                        # The fetch moments ago was made for this kid and
                        # didn't find it: the token is bad, not early.
                        raise PyJWKClientError(
                            f"Unable to find a signing key that matches: {kid!r}"
                        )
                    raise PyJWKClientConnectionError(
                        f"Signing key {kid!r} isn't in the key set fetched moments ago; "
                        "it may be new, so try again shortly"
                    )
                if self._backing_off(now):
                    raise PyJWKClientConnectionError(
                        f"JWKS fetch from {safe_url_for_log(self.uri)} failed recently; "
                        "not retrying yet"
                    )
                if not self._fetching:
                    break
                if now >= wait_until:
                    raise PyJWKClientConnectionError(
                        f"JWKS fetch from {safe_url_for_log(self.uri)} is taking too long"
                    )
                self._cond.wait(timeout=wait_until - now)
            self._fetching = True
        self._refresh(reraise=True)
        with self._cond:
            key = self._keys.get(kid)
            if key is None:
                self._note_missing(kid)
        if key is None:
            raise PyJWKClientError(f"Unable to find a signing key that matches: {kid!r}")
        return key

    def _drop_if_too_old(self, now: float) -> None:
        """Drop the key set once it's past ``JWKS_MAX_STALENESS`` (caller holds the lock)."""
        if self._fetched_at is None or now - self._fetched_at < JWKS_MAX_STALENESS:
            return
        self._keys = {}
        self._missing = set()
        self._fetched_at = None
        logger.warning(
            "JWKS from %s is too old (no successful fetch in %d s); dropped the cached keys",
            safe_url_for_log(self.uri),
            JWKS_MAX_STALENESS,
        )

    def _note_missing(self, kid: str) -> None:
        """Remember that the current key set has no *kid* (caller holds the lock)."""
        if len(self._missing) < JWKS_MISSING_KIDS_MAX:
            self._missing.add(kid)

    def _backing_off(self, now: float) -> bool:
        return self._failed_at is not None and now - self._failed_at < JWKS_FAILURE_BACKOFF

    def _refresh(self, reraise: bool = False) -> None:
        """Fetch the key set (the caller has set ``_fetching``), then wake waiters.

        Any failure counts as a failed fetch: the cached keys are kept, the
        backoff starts, and ``_fetching`` is always cleared.
        """
        keys: dict[str, PyJWK] | None = None
        error: PyJWKClientConnectionError | None = None
        try:
            keys = self._fetch_with_deadline()
        except PyJWKClientConnectionError as exc:
            error = exc
        except Exception as exc:
            error = PyJWKClientConnectionError(
                f"JWKS fetch from {safe_url_for_log(self.uri)} failed: {exc!r}"
            )
            error.__cause__ = exc
        finally:
            with self._cond:
                if keys is not None:
                    self._keys = keys
                    self._missing = set()
                    self._fetched_at = time.monotonic()
                    self._failed_at = None
                    self._generation += 1
                else:
                    self._failed_at = time.monotonic()
                    if self._keys:
                        self._warn_using_cached_keys()
                self._fetching = False
                self._cond.notify_all()
        if error is not None and reraise:
            raise error

    def _fetch_with_deadline(self) -> dict[str, PyJWK]:
        """Run ``_fetch`` in a worker thread and give up on it at the deadline.

        Socket timeouts apply to each read, so an endpoint that drips bytes
        (in the headers or the body) could keep a fetch going for hours. The
        worker only hands back a result; it never touches the cache, so one
        that's abandoned and finishes late changes nothing. At most one
        worker is alive: while an abandoned one is still blocked, a new
        attempt starts no thread and counts as a failed fetch.
        """
        if self._worker is not None and self._worker.is_alive():
            logger.warning(
                "JWKS fetch from %s is still blocked; not starting another",
                safe_url_for_log(self.uri),
            )
            raise PyJWKClientConnectionError(
                f"JWKS fetch from {safe_url_for_log(self.uri)} is still blocked"
            )
        outcome: list[dict[str, PyJWK] | BaseException] = []
        done = threading.Event()

        def work() -> None:
            try:
                outcome.append(self._fetch())
            except BaseException as exc:
                outcome.append(exc)
            finally:
                done.set()

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        self._worker = worker
        if not done.wait(JWKS_FETCH_TIMEOUT):
            # Cut the connection so the worker's read fails now and the slot
            # frees, rather than when the endpoint finally stops sending.
            self._abort_connection()
            worker.join(1)
            raise PyJWKClientConnectionError(
                f"JWKS fetch from {safe_url_for_log(self.uri)} took over {JWKS_FETCH_TIMEOUT} s"
            )
        result = outcome[0]
        if isinstance(result, BaseException):
            raise result
        return result

    def _abort_connection(self) -> None:
        sock = self._sock
        if sock is None and self._conn is not None:
            # Still connecting (for example, waiting on a proxy's CONNECT reply).
            sock = self._conn.sock
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def _fetch(self) -> dict[str, PyJWK]:
        """Fetch and parse the key set; any failure is a connection error.

        Uses ``http.client`` directly (no redirects followed), so the
        connection can be cut from another thread at the deadline.
        """
        if self._find_uri is not None:
            found = self._find_uri()
            _check_uri(found)
            self.uri = found
        url = urllib.parse.urlsplit(self.uri)
        host = url.hostname or ""
        path = (url.path or "/") + (f"?{url.query}" if url.query else "")
        headers = {"Accept": "application/json"}
        https = url.scheme.lower() == "https"
        conn: http.client.HTTPConnection
        # host:port, as urllib passes it, so NO_PROXY entries with a port match.
        proxy = _proxy_for(url.scheme.lower(), url.netloc.rpartition("@")[2])
        if proxy is None:
            conn = (
                http.client.HTTPSConnection(
                    host, url.port, timeout=JWKS_FETCH_TIMEOUT, context=ssl.create_default_context()
                )
                if https
                else http.client.HTTPConnection(host, url.port, timeout=JWKS_FETCH_TIMEOUT)
            )
        else:
            proxy_host, proxy_port, proxy_auth = proxy
            if https:
                # CONNECT through the proxy; TLS (and its hostname check and
                # SNI) is with the JWKS host itself.
                conn = http.client.HTTPSConnection(
                    proxy_host,
                    proxy_port,
                    timeout=JWKS_FETCH_TIMEOUT,
                    context=ssl.create_default_context(),
                )
                conn.set_tunnel(host, url.port, headers=proxy_auth)
            else:
                # Plain HTTP: ask the proxy for the absolute URL.
                conn = http.client.HTTPConnection(
                    proxy_host, proxy_port, timeout=JWKS_FETCH_TIMEOUT
                )
                path = urllib.parse.urlunsplit(url._replace(fragment=""))
                headers.update(proxy_auth)
        self._conn = conn
        try:
            conn.connect()
            # Keep the socket: the connection forgets it once the response
            # starts on a connection that will close.
            self._sock = conn.sock
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            if resp.status != 200:
                raise ValueError(f"HTTP {resp.status} {resp.reason}")
            body = bytearray()
            while chunk := resp.read1(65536):
                body += chunk
                if len(body) > JWKS_MAX_BYTES:
                    raise ValueError(f"response is over {JWKS_MAX_BYTES} bytes")
            data = json.loads(bytes(body))
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise PyJWKClientConnectionError(
                f"JWKS fetch from {safe_url_for_log(self.uri)} failed: {exc}"
            ) from exc
        finally:
            self._sock = None
            self._conn = None
            conn.close()
        try:
            jwk_set = PyJWKSet.from_dict(data)
        except Exception as exc:
            # A 200 that isn't a key set (an error object, no usable keys) is
            # the provider's problem, not the token's: keep the keys we have.
            raise PyJWKClientConnectionError(
                f"JWKS from {safe_url_for_log(self.uri)} has no usable keys: {exc}"
            ) from exc
        keys = {k.key_id: k for k in jwk_set.keys if k.key_id and k.public_key_use in ("sig", None)}
        if not keys:
            raise PyJWKClientConnectionError(
                f"JWKS from {safe_url_for_log(self.uri)} has no signing keys"
            )
        self._find_uri = None
        return keys

    def _warn_using_cached_keys(self) -> None:
        now = time.monotonic()
        if self._warned_at is None or now - self._warned_at >= _WARNING_INTERVAL:
            self._warned_at = now
            logger.warning(
                "JWKS refresh from %s failed, using the cached keys",
                safe_url_for_log(self.uri),
            )


class OAuthTokenValidator:
    """Validates OAuth access tokens (JWTs) against an external provider's JWKS.

    Provider-agnostic: works with any OIDC-compliant provider (WorkOS, Auth0,
    Cloudflare Access, Keycloak, AWS Cognito, etc.).
    """

    def __init__(
        self,
        issuer: str,
        audience: str = "",
        jwks_uri: str = "",
        user_claim: str = "sub",
        jwks_cache_ttl: float = 300,
    ) -> None:
        self.issuer = issuer.rstrip("/")
        # For clients, which may compare it letter by letter: as the provider writes it,
        # or until that's known, as it was given here.
        self.declared_issuer = issuer
        self.issuer_known = False
        self.audience = audience
        self.user_claim = user_claim

        # JWKS URI: explicit override or auto-discover from OIDC configuration
        self._has_own_jwks_uri = bool(jwks_uri)
        self._jwks_uri = jwks_uri or f"{self.issuer}/.well-known/jwks.json"
        # "" if the provider has none (or isn't asked), None if that's not known yet.
        self._userinfo_endpoint: str | None = "" if jwks_uri else None
        self._discovered = False  # whether _jwks_uri is an answer that hasn't been tried yet
        self._discovery: threading.Thread | None = None  # the latest one for the keys
        if not jwks_uri:
            self.discover()

        # Refreshed in place every jwks_cache_ttl seconds, kept if a refresh
        # fails, until JWKS_MAX_STALENESS after the last successful fetch.
        self._signing_keys = _SigningKeys(
            self._jwks_uri,
            ttl=jwks_cache_ttl,
            find_uri=None if jwks_uri else self._find_jwks_uri,
        )

    def _find_jwks_uri(self) -> str:
        """Where the keys are. Asks the provider again if its last answer didn't work.

        A provider that answers too slowly only costs half of the time a key fetch has:
        the last known address is then used.
        """
        if not self._discovered:
            if self._discovery is None or not self._discovery.is_alive():
                self._discovery = threading.Thread(target=self.discover, daemon=True)
                self._discovery.start()
            self._discovery.join(JWKS_FETCH_TIMEOUT / 2)
        self._discovered = False
        return self._jwks_uri

    def discover(self) -> None:
        """Ask the provider for its issuer, and where its keys and userinfo endpoint are.

        What can't be found out stays as it was.
        """
        discovery_url = f"{self.issuer}/.well-known/openid-configuration"
        try:
            with urllib.request.urlopen(discovery_url, timeout=10) as resp:
                body = resp.read(JWKS_MAX_BYTES + 1)
            if len(body) > JWKS_MAX_BYTES:
                raise ValueError(f"response is over {JWKS_MAX_BYTES} bytes")
            config = json.loads(body)
            declared = config.get("issuer")
            jwks, userinfo = config.get("jwks_uri") or "", config.get("userinfo_endpoint") or ""
        except Exception as exc:
            logger.warning(
                "OIDC discovery request failed for %s: %s",
                safe_url_for_log(discovery_url),
                exc,
            )
            if _is_refusal(exc) and self._userinfo_endpoint is None:
                self._userinfo_endpoint = ""
            return
        if same_issuer(declared, self.issuer):
            self.declared_issuer = str(declared)
        elif declared:
            logger.warning(
                "The OAuth provider calls itself %s, not %s: its tokens may be refused",
                safe_url_for_log(str(declared)),
                safe_url_for_log(self.issuer),
            )
        self.issuer_known = True
        if self._has_own_jwks_uri:
            return
        if jwks:
            logger.info("Discovered JWKS URI: %s", safe_url_for_log(str(jwks)))
        if userinfo:
            logger.info("Discovered userinfo endpoint: %s", safe_url_for_log(str(userinfo)))
        self._jwks_uri = str(jwks) or f"{self.issuer}/.well-known/jwks.json"
        self._userinfo_endpoint = str(userinfo)
        self._discovered = True

    def fetch_userinfo(self, token: str) -> dict[str, str]:
        """Fetch user profile from the provider's userinfo endpoint.

        Called when the access token doesn't contain identity claims (e.g.
        WorkOS AuthKit tokens omit ``email`` and ``name``).  Returns the
        parsed JSON response, or an empty dict if there's no endpoint or the
        provider refuses the token there.

        Raises UserinfoUnavailable if the provider can't be reached or gives no
        usable answer; a later try may work.
        """
        endpoint = self._userinfo_endpoint  # read once: other threads may set it
        if endpoint is None:  # the provider was down at startup
            self.discover()
            endpoint = self._userinfo_endpoint
            if endpoint is None:
                raise UserinfoUnavailable("OIDC discovery failed")
        if not endpoint:
            return {}
        try:
            req = urllib.request.Request(
                endpoint,
                headers={"Authorization": f"Bearer {token}"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read())
                profile = {k: v for k, v in data.items() if isinstance(v, str)}
                profile["email_verified"] = _email_verified(data)
                return profile
        except Exception as exc:
            logger.warning("Userinfo fetch failed: %s", exc)
            if _is_refusal(exc):
                return {}
            raise UserinfoUnavailable(str(exc)) from exc

    def validate(self, token: str, nonce: str | None = None) -> dict[str, str]:
        """Validate an OAuth JWT and return extracted identity claims.

        An ID token must also carry the *nonce* its sign-in was started with, if given.
        It's checked moments after it was issued, so the provider's clock may be a
        minute ahead of ours.

        Returns:
            dict with 'owner_id' and optional 'email', 'name' keys. With 'email'
            comes 'email_verified', "true" or "false", if the token says.

        Raises:
            jwt.InvalidTokenError: if token is invalid, expired, or unverifiable.
            jwt.PyJWKClientError: if no signing key matches the token's ``kid``.
            jwt.PyJWKClientConnectionError: if the signing keys couldn't be
                fetched and none are cached; the token may still be valid.
        """
        # Check the issuer before looking up keys, so a token from another
        # issuer is rejected without a fetch (and without a 503 in an outage).
        # Reading `iss` before verifying is only a fast reject: the token is
        # fully verified below, with the issuer checked again.
        if not same_issuer(_unverified_claims(token).get("iss"), self.issuer):
            raise jwt.InvalidIssuerError("Invalid issuer")
        kid = jwt.get_unverified_header(token).get("kid")
        if not isinstance(kid, str) or not kid:
            raise jwt.InvalidTokenError("Token header has no 'kid'")
        signing_key = self._signing_keys.get(kid)
        # Enforce the key's own algorithm: an RS512 key never checks an RS256
        # token. (PyJWT 2.12 doesn't check this itself.)
        if jwt.get_unverified_header(token).get("alg") != signing_key.algorithm_name:
            raise jwt.InvalidAlgorithmError("Token algorithm doesn't match the signing key's")

        # Build kwargs for jwt.decode
        kwargs: dict[str, object] = {
            "key": signing_key,
            "algorithms": ["RS256", "ES256"],
            "issuer": [self.issuer, f"{self.issuer}/"],
        }
        if self.audience:
            kwargs["audience"] = self.audience
            kwargs["options"] = {"verify_iat": True}
        else:
            kwargs["options"] = {"verify_aud": False, "verify_iat": True}

        if nonce is not None:
            kwargs["leeway"] = 60

        payload = jwt.decode(token, **kwargs)  # type: ignore[arg-type]

        if nonce is not None and payload.get("nonce") != nonce:
            raise jwt.InvalidTokenError("The token belongs to another sign-in")

        # Extract owner_id from configured claim
        owner_id = payload.get(self.user_claim)
        if not owner_id:
            raise jwt.InvalidTokenError(f"Token missing '{self.user_claim}' claim")

        result: dict[str, str] = {"owner_id": str(owner_id)}

        # Extract identity fields for auto-provisioning and lookup
        if "sub" in payload:
            result["oauth_subject"] = str(payload["sub"])
        if "iss" in payload:
            # Always without the slash, so that a user stays linked if the provider adds one.
            result["oauth_issuer"] = self.issuer
        # The app that signed the user in; some providers call it azp.
        if client := payload.get("client_id") or payload.get("azp"):
            result["client_id"] = str(client)
        if payload.get("email"):
            result["email"] = str(payload["email"])
            if "email_verified" in payload:
                result["email_verified"] = _email_verified(payload)
        if payload.get("name"):
            result["name"] = str(payload["name"])
        # When the provider last checked who the user is (only some say).
        # One that can't be read counts as long ago, not as missing.
        if payload.get("auth_time") is not None:
            text = str(payload["auth_time"]).partition(".")[0]
            result["auth_time"] = text if re.fullmatch(r"[0-9]{1,11}", text) else "0"

        return result
