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
"""The site: a person signs in with a browser, to see and approve what agents ask for.

It has its own address, and only a browser sign-in made here counts: bearer tokens and
agents' keys are never looked at. The server talks to the sign-in provider itself (OpenID
Connect, authorization code flow). The browser gets one random cookie and never a token.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple, TypeVar
from urllib.error import HTTPError

import jwt
from starlette.requests import ClientDisconnect, Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from . import approvals, caller
from .agent_keys import AGENT_NAME, MAX_AGENTS
from .codes import LOCKED_FOR, MAX_WRONG, Codes, Refused
from .failed_keys import address_group
from .helpers import safe_url_for_log
from .oauth import OAuthTokenValidator, same_issuer
from .oauth_proxy import RateLimiter, resolve_client_ip
from .schema import SERVER_SOURCE, Entry, EntryType, make_id, now_utc, to_iso

logger = logging.getLogger(__name__)

T = TypeVar("T")

# How long a sign-in lasts. Signing in shows requests; approving one needs a code as well.
SESSION_LIFETIME = timedelta(days=7)
# How long someone has to finish signing in at the provider. A new user may have to wait
# for an emailed code, and look for it among the spam.
_SIGN_IN_SECONDS = 1800
# Setting up codes takes a sign-in this recent, so an old one left open can't do it.
_FRESH = timedelta(minutes=10)
# ``__Host-`` makes browsers refuse these from any other address, subdomains included.
SESSION_COOKIE = "__Host-awareness"
SIGN_IN_COOKIE = "__Host-awareness-signin"

_BODY_MAX_BYTES = 1000
_BODY_SECONDS = 10
_NUMBER = re.compile(r"[0-9]{1,6}")
_MAX_LISTED = 100

_PROVIDER_TIMEOUT = 10
_PROVIDER_MAX_BYTES = 1024 * 1024
# Starting and finishing sign-ins, per address and minute.
_SIGN_IN_RATE = 30

_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_ADDRESS = re.compile(r"(https|http)://([a-z0-9-]+(?:\.[a-z0-9-]+)*)(?::([0-9]{1,5}))?")
# A path on the site: not another address (``//host``, ``/\host``), nor a sign-in path.
_RETURN_PATH = re.compile(r"/(?!/|site/)[!-\[\]-~]{0,500}")

_AGENT_PATH = re.compile(r"/site/agents/([0-9a-f-]{36})/(keys|disable|enable)")
_KEY_PATH = re.compile(r"/site/keys/([0-9a-f]{12})/cancel")
_AGENT_KINDS = ("ai-agent", "script", "service")
_KEY_DAYS = (30, 90, 365)
_AGENT_REFUSALS = {
    "agent_off": "This agent is turned off. Turn it on first.",
    "name_taken": "You already have an agent with that name.",
    "too_many_agents": f"You can't have more than {MAX_AGENTS} agents.",
}

_REQUEST_PATH = re.compile(r"/site/requests/([0-9A-Za-z-]{1,64})(?:/(approve|decline))?")
# How an answer given here is recorded (the page shows it as "You, on this site").
_HERE = caller.Caller("site", "site")

_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
    # Not no-referrer: browsers would then send "Origin: null" with our own forms.
    "Referrer-Policy": "same-origin",
    "Strict-Transport-Security": "max-age=31536000",
    "X-Content-Type-Options": "nosniff",
}


# The page, built by cmeans/awareness-canvas. scripts/fetch-page.py puts it here; a plain
# checkout doesn't have it.
PAGE_FOLDER = Path(__file__).parent / "page"
# The page asks for nothing from other addresses, and has no scripts or styles in its HTML.
_PAGE_POLICY = "; ".join(
    (
        "default-src 'none'",
        *(f"{kind}-src 'self'" for kind in ("script", "style", "img", "font", "connect")),
        "form-action 'self'",
        "base-uri 'none'",
        "frame-ancestors 'none'",
    )
)
# Fixed here because Python's own list depends on the computer.
_FILE_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".ico": "image/x-icon",
    ".js": "text/javascript; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".txt": "text/plain; charset=utf-8",
    ".woff2": "font/woff2",
}


class _Unavailable(Exception):
    """The sign-in provider or the database can't answer right now."""


class _Provider(NamedTuple):
    authorization_endpoint: str
    token_endpoint: str
    pkce: bool
    names_issuer: bool
    validator: OAuthTokenValidator


def check_url(url: str) -> str:
    """The site's address without a trailing slash. Raises ValueError if it can't be used."""
    match = _ADDRESS.fullmatch(url.lower().rstrip("/"))
    if not match or int(match[3] or 0) > 65535:
        raise ValueError(
            "AWARENESS_SITE_URL must be only an address, such as https://my.example.com"
        )
    scheme, name, port = match.groups()
    if scheme == "http" and name not in ("localhost", "127.0.0.1"):
        raise ValueError("AWARENESS_SITE_URL must start with https:// (or be http://127.0.0.1)")
    # Browsers leave the default port out, and their Origin has to match this.
    if port is None or int(port) == (443 if scheme == "https" else 80):
        return f"{scheme}://{name}"
    return f"{scheme}://{name}:{int(port)}"


def _host_name(host: str) -> str:
    """The name in a Host header, however it's written."""
    return re.sub(r":[0-9]*$", "", host.lower()).rstrip(".")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


_SIGN_IN_LINK = '<a href="/site/signin">Sign in</a>'
_SIGN_OUT_BUTTON = '<form method="post" action="/site/signout"><button>Sign out</button></form>'


def _page(
    title: str,
    text: str,
    status: int,
    retry_after: int | None = None,
    action: str = _SIGN_IN_LINK,
) -> HTMLResponse:
    """A plain page. *title* and *action* are fixed HTML; *text* is escaped."""
    return HTMLResponse(
        f'<!DOCTYPE html><html lang="en"><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width"><title>{title}</title>'
        f"<h1>{title}</h1><p>{html.escape(text)}</p>{action}</html>",
        status_code=status,
        headers=None if retry_after is None else {"Retry-After": str(retry_after)},
    )


def hide_sign_in_answers(record: logging.LogRecord) -> bool:
    """A filter for the web server's access log: the provider's answer holds a one-time code."""
    if isinstance(record.args, tuple):
        record.args = tuple(
            arg.partition("?")[0] if isinstance(arg, str) and "/site/callback?" in arg else arg
            for arg in record.args
        )
    return True


def _load_page(folder: Path) -> dict[str, tuple[bytes, dict[str, str]]]:
    """The page's files, by path on the site, each with its headers. Empty without a page.

    Raises OSError for a page it can't read all of. Path.is_file and rglob would hide that.
    """

    def fail(error: OSError) -> None:
        raise error

    try:
        os.scandir(folder).close()
    except FileNotFoundError:
        return {}
    found = [Path(at, name) for at, _, names in os.walk(folder, onerror=fail) for name in names]
    if folder / "index.html" not in found:
        return {}
    files = {}
    for file in sorted(found):
        path = "/" + file.relative_to(folder).as_posix()
        headers = {
            "Content-Type": _FILE_TYPES.get(file.suffix, "application/octet-stream"),
            "Content-Security-Policy": _PAGE_POLICY,
        }
        if PurePosixPath(path).parts[1] == "assets":  # a changed file gets a new name
            headers["Cache-Control"] = "public, max-age=31536000, immutable"
        files[path] = (file.read_bytes(), headers)
    files["/"] = files.pop("/index.html")
    return files


def _failed() -> Response:
    return _page("Sign-in didn't work", "Nothing was changed. Please try again.", 400)


def _unavailable() -> Response:
    return _page(
        "Can't sign you in right now", "Please wait a minute, then sign in again.", 503, 60
    )


class SiteMiddleware:
    """Answers every request to the site's address; passes the rest on.

    So the MCP endpoint isn't on the site's address, and ``/site/`` is on no other.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        url: str,
        client_id: str,
        client_secret: str,
        issuer: str,
        store: Any,
        resolve_user: Callable[[dict[str, str], str], str | None],
        user_claim: str = "sub",
        jwks_uri: str = "",
        ip_headers: list[str] | None = None,
        codes_key: str = "",
        mcp_url: str = "",
    ) -> None:
        self.app = app
        self._url = check_url(url)
        self._host_name = _host_name(self._url.partition("://")[2])
        self._client_id = client_id
        self._client_secret = client_secret
        self._issuer = issuer.rstrip("/")
        self._store = store
        self._resolve_user = resolve_user
        self._user_claim = user_claim
        self._jwks_uri = jwks_uri
        self._ip_headers = ip_headers
        self._redirect_uri = f"{self._url}/site/callback"
        self._sign_ins = RateLimiter(_SIGN_IN_RATE, 60)
        self._provider: _Provider | None = None
        # Threads of its own, so a slow provider can't hold up agents' requests, nor
        # people who are already signed in.
        self._provider_threads = ThreadPoolExecutor(4, thread_name_prefix="site-provider")
        self._database_threads = ThreadPoolExecutor(4, thread_name_prefix="site-database")
        try:
            self._page = _load_page(PAGE_FOLDER)
            if not self._page:
                logger.warning("Site: its page isn't installed (scripts/fetch-page.py gets it)")
        except OSError:  # agents don't need the page, so the server starts without it
            logger.warning("Site: can't read its page in %s", PAGE_FOLDER, exc_info=True)
            self._page = {}
        self._routes = {
            "/": ("GET", self._front),
            "/site/signin": ("GET", self._sign_in),
            "/site/callback": ("GET", self._callback),
            "/site/signout": ("POST", self._sign_out),
            "/site/me": ("GET", self._me),
        }
        self._request_routes = {
            None: ("GET", self._one_request),
            "approve": ("POST", self._approve),
            "decline": ("POST", self._decline),
        }
        self._routes["/site/requests"] = ("GET", self._requests)
        self._mcp_url = mcp_url or None
        self._agent_routes = {
            "keys": ("POST", self._make_key),
            "disable": ("POST", self._disable_agent),
            "enable": ("POST", self._enable_agent),
        }
        self._codes: Codes | None = None
        if codes_key:
            # Authenticator apps show the address, so two servers' codes aren't mixed up.
            self._codes = Codes(codes_key, f"Awareness ({self._host_name})")
            self._routes |= {
                "/site/codes/setup": ("POST", self._set_up_codes),
                "/site/codes/confirm": ("POST", self._confirm_codes),
                "/site/codes/backup": ("POST", self._new_backup_codes),
            }
        else:
            logger.warning(
                "Site: AWARENESS_SITE_CODES_KEY isn't set, so nobody can set up codes, make keys"
                " or approve"
            )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self._is_site(scope):
            await self.app(scope, receive, send)
            return
        response = await self._respond(Request(scope, receive))
        for name, value in _HEADERS.items():
            response.headers.setdefault(name, value)
        await response(scope, receive, send)

    def _is_site(self, scope: Scope) -> bool:
        host = dict(scope.get("headers", [])).get(b"host", b"").decode("latin-1")
        return _host_name(host) == self._host_name

    async def _respond(self, request: Request) -> Response:
        route = self._routes.get(request.url.path)
        if one := _REQUEST_PATH.fullmatch(request.url.path):
            request.state.request_id = one[1]
            route = self._request_routes[one[2]]
        elif one := _AGENT_PATH.fullmatch(request.url.path):
            request.state.agent_id = one[1]
            route = self._agent_routes[one[2]]
        elif one := _KEY_PATH.fullmatch(request.url.path):
            request.state.key_id = one[1]
            route = ("POST", self._cancel_key)
        elif request.url.path == "/site/agents":
            route = ("POST", self._add_agent) if request.method == "POST" else ("GET", self._agents)
        in_page = request.url.path in self._page
        if in_page and (route is None or request.url.path == "/"):
            route = ("GET", self._show_page)
        if route is None:
            return Response("Not Found", status_code=404)
        method, handler = route
        # Link checkers ask with HEAD. A sign-in's one-time code mustn't be used up by one.
        front = request.url.path == "/"
        if request.method != method and not ((front or in_page) and request.method == "HEAD"):
            return Response("Method Not Allowed", status_code=405, headers={"Allow": method})
        # Browsers send Origin with every POST. SameSite alone would let other
        # subdomains of our domain through.
        if method == "POST" and request.headers.get("origin") != self._url:
            return Response("Forbidden", status_code=403)
        return await handler(request)

    async def _run(self, threads: ThreadPoolExecutor, work: Callable[..., T], *args: Any) -> T:
        """Do blocking work in a thread. Raises _Unavailable if it fails or takes too long."""
        try:
            return await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(threads, work, *args),
                2 * _PROVIDER_TIMEOUT,
            )
        except _Unavailable:
            raise
        except Exception as exc:
            logger.warning("Site: %s failed", work.__name__, exc_info=True)
            raise _Unavailable from exc

    def _too_many(self, request: Request) -> Response | None:
        address = resolve_client_ip(request.scope, ip_headers=self._ip_headers)
        if self._sign_ins.check(address_group(address)):
            return None
        return _page("Too many tries", "Please wait a minute, then try again.", 429, 60)

    def _set_cookie(self, response: Response, name: str, value: str, seconds: int) -> None:
        response.set_cookie(
            name, value, max_age=seconds, path="/", secure=True, httponly=True, samesite="lax"
        )

    # ------------------------------------------------------------------
    # Signing in
    # ------------------------------------------------------------------

    async def _sign_in(self, request: Request) -> Response:
        """Send the browser to the provider, remembering this try in a cookie."""
        if refused := self._too_many(request):
            return refused
        try:
            provider = await self._run(self._provider_threads, self._find_provider)
        except _Unavailable:
            return _unavailable()
        back_to = request.query_params.get("return", "/")
        if not _RETURN_PATH.fullmatch(back_to):
            back_to = "/"
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        query = {
            "response_type": "code",
            "client_id": self._client_id,
            "redirect_uri": self._redirect_uri,
            "scope": "openid profile email",
            "state": state,
            "nonce": nonce,
        }
        fresh = "1" if request.query_params.get("fresh") == "1" else "0"
        if fresh == "1":  # ask again who it is, even if already signed in there
            query["prompt"] = "login"
            query["max_age"] = "0"  # providers then have to say when they checked
        if provider.pkce:
            digest = hashlib.sha256(verifier.encode()).digest()
            query["code_challenge"] = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            query["code_challenge_method"] = "S256"
        separator = "&" if "?" in provider.authorization_endpoint else "?"
        response = RedirectResponse(
            provider.authorization_endpoint + separator + urllib.parse.urlencode(query), 303
        )
        path = base64.urlsafe_b64encode(back_to.encode()).rstrip(b"=").decode()
        cookie = ".".join((state, nonce, verifier, path, fresh))
        self._set_cookie(response, SIGN_IN_COOKIE, cookie, _SIGN_IN_SECONDS)
        return response

    async def _callback(self, request: Request) -> Response:
        """The browser is back from the provider: find out who it is and sign it in."""
        if refused := self._too_many(request):
            return refused
        cookie = request.cookies.get(SIGN_IN_COOKIE, "")
        if not cookie:
            try:
                if await self._user(request):  # reloaded after it worked
                    return RedirectResponse("/", 303)
            except _Unavailable:
                return _unavailable()
            logger.info("Site: a sign-in came back too late, twice, or to another browser")
            return _page(
                "Please sign in again",
                "We couldn't finish that sign-in. It may have taken too long.",
                400,
            )
        started = cookie.split(".")
        if len(started) != 5 or not all(_TOKEN.fullmatch(part) for part in started[:3]):
            logger.info("Site: the sign-in cookie isn't one of ours")
            return _failed()
        state, nonce, verifier, path, fresh = started
        # The answer has to belong to the sign-in that this browser started. If it doesn't,
        # that sign-in goes on: any link can bring a wrong answer here.
        if not hmac.compare_digest(request.query_params.get("state", "").encode(), state.encode()):
            error = request.query_params.get("error")
            logger.info("Site: an answer came back for another sign-in (error: %.100r)", error)
            return _failed()
        response = await self._finish_sign_in(request, nonce, verifier, path, fresh == "1")
        # Each try counts once, whatever came of it.
        self._set_cookie(response, SIGN_IN_COOKIE, "", 0)
        return response

    async def _finish_sign_in(
        self, request: Request, nonce: str, verifier: str, path: str, fresh: bool
    ) -> Response:
        params = request.query_params
        code = params.get("code")
        if not code:
            logger.info("Site: the provider didn't sign the user in: %.100r", params.get("error"))
            return _failed()
        try:
            found = await self._run(
                self._provider_threads, self._who_is, code, params.get("iss"), nonce, verifier
            )
            if found is None:
                return _failed()
            owner_id, authenticated = found
            if authenticated is None and fresh:
                # It was asked to check again, and doesn't say if it did.
                logger.info("Site: the provider doesn't say when it checked who the user is")
                authenticated = now_utc()
            if not owner_id:
                return _page(
                    "No user here", "You signed in, but this server has no user for you.", 403
                )
            token = secrets.token_urlsafe(32)
            await self._run(
                self._database_threads,
                self._start_session,
                owner_id,
                authenticated,
                token,
                request.cookies.get(SESSION_COOKIE, ""),
            )
        except _Unavailable:
            return _unavailable()
        try:
            back_to = base64.urlsafe_b64decode(path + "=" * (-len(path) % 4)).decode()
        except ValueError:
            back_to = "/"
        if not _RETURN_PATH.fullmatch(back_to):
            back_to = "/"
        response = RedirectResponse(back_to, 303)
        self._set_cookie(response, SESSION_COOKIE, token, int(SESSION_LIFETIME.total_seconds()))
        return response

    def _start_session(
        self, owner_id: str, authenticated: datetime | None, token: str, previous: str
    ) -> None:
        self._store.create_site_session(
            owner_id, _hash(token), now_utc() + SESSION_LIFETIME, authenticated
        )
        if _TOKEN.fullmatch(previous):  # signing in again replaces this browser's session
            self._store.delete_site_session(_hash(previous))

    def _who_is(
        self, code: str, iss: str | None, nonce: str, verifier: str
    ) -> tuple[str, datetime | None] | None:
        """The user a sign-in belongs to ("" if there's none here), and when the provider
        checked who it is, if it says. None if the sign-in isn't valid."""
        provider = self._find_provider()
        # RFC 9207: the answer names its provider, so another's can't be passed off as it.
        if (iss is None and provider.names_issuer) or not same_issuer(
            iss or self._issuer, self._issuer
        ):
            logger.warning("Site: a sign-in came back from the wrong provider")
            return None
        tokens = self._redeem(provider, code, verifier)
        if tokens is None:
            return None
        id_token, access_token = tokens
        try:
            claims = provider.validator.validate(id_token, nonce=nonce)
        except jwt.PyJWKClientConnectionError as exc:
            raise _Unavailable from exc
        except (jwt.InvalidTokenError, jwt.PyJWKClientError):
            logger.warning("Site: the provider's ID token isn't valid", exc_info=True)
            return None
        if claims.pop("client_id", self._client_id) != self._client_id:
            logger.warning("Site: the ID token is for another application")
            return None
        owner_id = self._resolve_user(claims, access_token)
        if owner_id is None:
            logger.warning(
                "Site: no user for %.200r from %s, or it's linked to another sign-in"
                " (verified email in the ID token: %s)",
                claims["owner_id"],
                self._issuer,
                "yes" if claims.get("email_verified") == "true" else "no",
            )
        checked = claims.get("auth_time")
        return owner_id or "", datetime.fromtimestamp(int(checked), UTC) if checked else None

    def _redeem(self, provider: _Provider, code: str, verifier: str) -> tuple[str, str] | None:
        """Exchange the code for (ID token, access token); None if the provider refuses it."""
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self._redirect_uri,
            "client_id": self._client_id,
            "client_secret": self._client_secret,
        }
        if provider.pkce:
            form["code_verifier"] = verifier
        request = urllib.request.Request(
            provider.token_endpoint,
            data=urllib.parse.urlencode(form).encode(),
            headers={"Accept": "application/json"},
        )
        try:
            reply = _fetch_json(request)
        except HTTPError as exc:
            with exc:
                body = exc.read(500)
            if exc.code in (400, 401, 403):
                # Says why, for example invalid_client if the secret is wrong.
                logger.warning("Site: the provider refused the sign-in: %r", body)
                return None
            raise
        id_token, access_token = reply.get("id_token"), reply.get("access_token")
        if not isinstance(id_token, str) or not isinstance(access_token, str):
            logger.warning("Site: the provider's reply has no ID token or access token")
            return None
        return id_token, access_token

    def _find_provider(self) -> _Provider:
        """The provider's addresses, kept from the first sign-in that gets them.

        No lock: one stalled reply would then hold up everyone's sign-in.
        """
        if self._provider is None:
            config = _fetch_json(
                urllib.request.Request(f"{self._issuer}/.well-known/openid-configuration")
            )
            authorize, token = config["authorization_endpoint"], config["token_endpoint"]
            # The client secret goes there, so never downgrade from https.
            if self._issuer.startswith("https://"):
                for endpoint in (authorize, token):
                    if not endpoint.startswith("https://"):
                        raise ValueError(f"Not https: {safe_url_for_log(endpoint)}")
            self._provider = _Provider(
                authorize,
                token,
                "S256" in (config.get("code_challenge_methods_supported") or []),
                config.get("authorization_response_iss_parameter_supported") is True,
                OAuthTokenValidator(
                    self._issuer,
                    audience=self._client_id,
                    jwks_uri=self._jwks_uri or config["jwks_uri"],
                    user_claim=self._user_claim,
                ),
            )
        return self._provider

    # ------------------------------------------------------------------
    # Signed in
    # ------------------------------------------------------------------

    async def _user(self, request: Request) -> dict[str, Any] | None:
        """Who is signed in with this browser's cookie, or None."""
        token = request.cookies.get(SESSION_COOKIE, "")
        if not _TOKEN.fullmatch(token):
            return None
        user: dict[str, Any] | None = await self._run(
            self._database_threads, self._store.get_site_session, _hash(token)
        )
        return user

    async def _show_page(self, request: Request) -> Response:
        """A file of the page. It holds nothing about the user: it asks for that itself."""
        body, headers = self._page[request.url.path]
        return Response(body, headers=headers)

    async def _front(self, request: Request) -> Response:
        """Stands in for the page where it isn't installed."""
        try:
            user = await self._user(request)
        except _Unavailable:
            text = "Please wait a minute, then reload this page."
            return _page("Something went wrong", text, 503, 60, action="")
        if user is None:
            return _page("Awareness", "You're not signed in.", 200)
        text = f"You're signed in as {_name(user)}. "
        text += "This server doesn't have the site's page yet: whoever runs it can add it."
        return _page("Awareness", text, 200, action=_SIGN_OUT_BUTTON)

    async def _me(self, request: Request) -> Response:
        try:
            user = await self._user(request)
        except _Unavailable:
            return _error(503, "unavailable", "Can't check who is signed in; try again shortly")
        if user is None:
            return _signed_out()
        shown: dict[str, Any] = {"name": _name(user), "agents": True}
        if self._codes:
            try:
                state = await self._run(
                    self._database_threads, self._store.get_codes_state, user["owner_id"]
                )
            except _Unavailable:
                return _error(503, "unavailable", "Can't check your codes; try again shortly")
            until = state["approvals_locked_until"]
            shown |= {**state, "approvals_locked_until": to_iso(until) if until else None}
        return JSONResponse(shown)

    async def _sign_out(self, request: Request) -> Response:
        """End this browser's session here. The provider's own sign-in isn't touched."""
        token = request.cookies.get(SESSION_COOKIE, "")
        if _TOKEN.fullmatch(token):
            try:
                await self._run(
                    self._database_threads, self._store.delete_site_session, _hash(token)
                )
            except _Unavailable:
                return _page(
                    "You're still signed in",
                    "Please try signing out again.",
                    503,
                    5,
                    action=_SIGN_OUT_BUTTON,
                )
        response = RedirectResponse("/", 303)
        self._set_cookie(response, SESSION_COOKIE, "", 0)
        return response

    # ------------------------------------------------------------------
    # Codes
    # ------------------------------------------------------------------

    async def _set_up_codes(self, request: Request) -> Response:
        """Give the secret for an authenticator app. Nothing changes until it's confirmed."""
        assert self._codes is not None
        return await self._change_codes(request, self._codes.setup, fresh=True)

    async def _confirm_codes(self, request: Request) -> Response:
        assert self._codes is not None
        return await self._change_codes(
            request, self._codes.confirm, tell="Codes for Awareness were set up"
        )

    async def _new_backup_codes(self, request: Request) -> Response:
        assert self._codes is not None
        return await self._change_codes(
            request,
            self._codes.new_backup_codes,
            tell="New backup codes for Awareness were made",
        )

    async def _change_codes(
        self, request: Request, change: Callable[..., Any], fresh: bool = False, tell: str = ""
    ) -> Response:
        """Change the signed-in user's codes with *change*, and answer with what it returns."""
        try:
            user = await self._user(request)
            if user is None:
                return _signed_out()
            code = await _typed_code(request)
            if code is None:
                return _cut_off()
            now = now_utc()
            checked = user["authenticated"]
            if fresh and (checked is None or checked < now - _FRESH):
                return _error(403, "fresh_sign_in_needed", "Please sign in again first")
            typed = (_name(user), code) if fresh else (code,)
            result = await self._run(
                self._database_threads,
                self._store.change_codes,
                user["owner_id"],
                lambda row: change(row, *typed, now),
                self._notice(tell) if tell else None,
            )
        except _Unavailable:
            return _cant_now()
        if isinstance(result, Refused):
            return await self._refuse(result, user, now)
        return JSONResponse(result)

    async def _refuse(self, refused: Refused, user: dict[str, Any], now: datetime) -> Response:
        """The reply for a code that wasn't accepted. The fifth in a row is reported too."""
        if refused.until == now + LOCKED_FOR:
            tell = f"Someone signed in as them typed {MAX_WRONG} wrong codes"
            with contextlib.suppress(_Unavailable):
                await self._run(self._database_threads, self._tell, user["owner_id"], tell)
        return _refusal(refused)

    # ------------------------------------------------------------------
    # Requests
    # ------------------------------------------------------------------

    async def _requests(self, request: Request) -> Response:
        """What's waiting for the user, or what isn't any more, newest first."""
        params = request.query_params
        state, limit, offset = params.get("state"), params.get("limit"), params.get("offset")
        if state not in ("waiting", "answered") or not all(
            _NUMBER.fullmatch(number or "0") for number in (limit, offset)
        ):
            return _error(
                400, "bad_request", "state must be waiting or answered; limit and offset, numbers"
            )
        count = min(int(limit or 10), _MAX_LISTED)
        try:
            user = await self._user(request)
            if user is None:
                return _signed_out()
            rows = await self._run(
                self._database_threads,
                self._store.get_approval_requests,
                user["owner_id"],
                None,
                count + 1,
                int(offset or 0),
                state == "waiting",
            )
        except _Unavailable:
            return _cant_now()
        entries = [approvals.describe(row) for row in rows[:count]]
        return JSONResponse({"entries": entries, "has_more": len(rows) > count})

    async def _one_request(self, request: Request) -> Response:
        try:
            user = await self._user(request)
            if user is None:
                return _signed_out()
            row = await self._find_request(user, request.state.request_id)
        except _Unavailable:
            return _cant_now()
        return _not_found() if row is None else JSONResponse(approvals.describe(row))

    async def _find_request(self, user: dict[str, Any], request_id: str) -> dict[str, Any] | None:
        rows: list[dict[str, Any]] = await self._run(
            self._database_threads, self._store.get_approval_requests, user["owner_id"], request_id
        )
        return rows[0] if rows else None

    async def _approve(self, request: Request) -> Response:
        """Do what a request asks for, if the code is right."""
        try:
            user = await self._user(request)
            if user is None:
                return _signed_out()
            if self._codes is None:
                return _refusal(Refused("codes_not_set_up"))
            code = await _typed_code(request)
            if code is None:
                return _cut_off()
            codes, now = self._codes, now_utc()
            refused, row = await self._run(
                self._database_threads,
                _as_the_user,
                self._store.approve_request,
                user["owner_id"],
                request.state.request_id,
                lambda codes_row: codes.check(codes_row, code, now),
            )
        except _Unavailable:
            return _cant_now()
        if refused is None:
            return JSONResponse(approvals.describe(row))
        if refused.code == "not_waiting":
            return _not_waiting(row)
        return await self._refuse(refused, user, now)

    async def _decline(self, request: Request) -> Response:
        """Say no. That takes no code: it changes nothing."""
        try:
            user = await self._user(request)
            if user is None:
                return _signed_out()
            row = await self._run(
                self._database_threads,
                _as_the_user,
                self._store.decide_approval_request,
                user["owner_id"],
                request.state.request_id,
                "declined",
            )
            if row is not None:
                return JSONResponse(approvals.describe(row))
            row = await self._find_request(user, request.state.request_id)
        except _Unavailable:
            return _cant_now()
        return _not_found() if row is None else _not_waiting(row)

    # ------------------------------------------------------------------
    # Agents and their keys
    # ------------------------------------------------------------------

    async def _agents(self, request: Request) -> Response:
        """The user's agents and their keys, and the address that agents connect to."""
        try:
            user = await self._user(request)
            if user is None:
                return _signed_out()
            rows = await self._run(self._database_threads, self._store.get_agents, user["owner_id"])
        except _Unavailable:
            return _cant_now()
        entries = [_shown_agent(row) for row in rows]
        return JSONResponse({"entries": entries, "mcp_url": self._mcp_url})

    async def _add_agent(self, request: Request) -> Response:
        """Register an agent. That takes no code: without a key it can't do anything."""
        try:
            user = await self._user(request)
            if user is None:
                return _signed_out()
            typed = await _typed(request)
            if typed is None:
                return _cut_off()
            name, kind = typed.get("name"), typed.get("kind")
            if not isinstance(name, str) or not AGENT_NAME.fullmatch(name):
                return _error(
                    400,
                    "bad_name",
                    "A name has 1 to 64 lowercase letters, digits, '.', '_' or '-', and starts"
                    " with a letter or digit.",
                )
            if kind not in _AGENT_KINDS:
                return _error(400, "bad_request", f"kind must be one of {', '.join(_AGENT_KINDS)}")
            refused, agent = await self._run(
                self._database_threads, self._store.add_agent, user["owner_id"], name, kind
            )
        except _Unavailable:
            return _cant_now()
        if refused is not None:
            return _error(409, refused.code, _AGENT_REFUSALS[refused.code])
        return JSONResponse(_shown_agent(agent), status_code=201)

    async def _disable_agent(self, request: Request) -> Response:
        """Turn an agent off. No code: stopping something has to be quick."""
        return await self._stop(request, self._store.disable_agent, request.state.agent_id, "agent")

    async def _cancel_key(self, request: Request) -> Response:
        """Cancel a key for good. No code either."""
        return await self._stop(request, self._store.cancel_agent_key, request.state.key_id, "key")

    async def _stop(
        self, request: Request, stop: Callable[..., Any], which: str, what: str
    ) -> Response:
        try:
            user = await self._user(request)
            if user is None:
                return _signed_out()
            row = await self._run(self._database_threads, stop, user["owner_id"], which)
        except _Unavailable:
            return _cant_now()
        if row is None:
            return _not_found(what)
        return JSONResponse(_shown_agent(row) if what == "agent" else _shown_key(row))

    async def _enable_agent(self, request: Request) -> Response:
        """Turn an agent on again, if the code is right: its keys then work again."""
        return await self._with_code(request, self._store.enable_agent)

    async def _make_key(self, request: Request) -> Response:
        """Make a key for an agent, if the code is right, and show it this one time."""
        return await self._with_code(request, self._store.make_agent_key, makes_key=True)

    async def _with_code(
        self, request: Request, work: Callable[..., Any], makes_key: bool = False
    ) -> Response:
        try:
            user = await self._user(request)
            if user is None:
                return _signed_out()
            if self._codes is None:
                return _refusal(Refused("codes_not_set_up"))
            typed = await _typed(request)
            if typed is None:
                return _cut_off()
            days = typed.get("days")
            # Not "in" alone: True == 1 and 30.0 == 30.
            if makes_key and (type(days) is not int or days not in _KEY_DAYS):
                return _error(400, "bad_request", "days must be 30, 90 or 365")
            what = (
                "A key for the agent {!r} was made"
                if makes_key
                else "The agent {!r} was turned on again, so its keys work again"
            )
            codes, code, now = self._codes, _code_in(typed), now_utc()
            refused, row, *key = await self._run(
                self._database_threads,
                work,
                user["owner_id"],
                request.state.agent_id,
                *((days,) if makes_key else ()),
                lambda row: codes.check(row, code, now),
                lambda name: self._notice(what.format(name)),
            )
        except _Unavailable:
            return _cant_now()
        if refused is not None:
            if refused.code == "not_found":
                return _not_found("agent")
            if refused.code == "agent_off":
                return _error(409, refused.code, _AGENT_REFUSALS[refused.code])
            return await self._refuse(refused, user, now)
        if makes_key:
            return JSONResponse({"key": key[0], "entry": _shown_key(row)}, status_code=201)
        return JSONResponse(_shown_agent(row))

    def _notice(self, what: str) -> Entry:
        """What the user's next briefing says about this, in case it wasn't them."""
        now = now_utc()
        return Entry(
            id=make_id(),
            type=EntryType.INTENTION,
            source=SERVER_SOURCE,
            tags=["security"],
            created=now,
            expires=None,
            data={
                "goal": f"Tell the user: {what} on {self._host_name} at"
                f" {now:%Y-%m-%d %H:%M} UTC. Once they say it was them, mark this intention"
                " completed with update_intention, so that nobody asks them again. If it wasn't"
                " them, leave it open: they should tell whoever runs this server at once.",
                "state": "pending",
                "deliver_at": to_iso(now),
                "urgency": "high",
                "learned_from": "awareness-server",
            },
        )

    def _tell(self, owner_id: str, what: str) -> None:
        with caller.acting_as(caller.SERVER):
            self._store.add(owner_id, self._notice(what))


def _as_the_user(work: Callable[..., T], *args: Any) -> T:
    """Record what *work* does as done by the user, on the site."""
    with caller.acting_as(_HERE):
        return work(*args)


async def _typed(request: Request) -> dict[str, Any] | None:
    """What a JSON body holds; {} if it isn't an object, None if it didn't arrive whole."""
    try:
        body = await asyncio.wait_for(_read_body(request), _BODY_SECONDS)
    except (ClientDisconnect, TimeoutError):
        return None
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _code_in(typed: dict[str, Any]) -> str:
    code = typed.get("code")
    return code if isinstance(code, str) else ""


async def _typed_code(request: Request) -> str | None:
    """The code in a JSON body; "" if there's none, None if the body didn't arrive whole."""
    typed = await _typed(request)
    return None if typed is None else _code_in(typed)


async def _read_body(request: Request) -> bytes:
    """The body, or nothing if it's too long to be ours."""
    body = b""
    async for part in request.stream():
        body += part
        if len(body) > _BODY_MAX_BYTES:
            return b""
    return body


def _signed_out() -> Response:
    return _error(401, "signed_out", "Not signed in")


def _cut_off() -> Response:
    return _error(400, "bad_request", "The request didn't arrive whole")


def _cant_now() -> Response:
    return _error(503, "unavailable", "Can't answer right now; it may still have gone through")


def _shown_agent(row: dict[str, Any]) -> dict[str, Any]:
    off = row["disabled"]
    return {**row, "created": to_iso(row["created"]), "disabled": to_iso(off) if off else None}


def _shown_key(row: dict[str, Any]) -> dict[str, Any]:
    return {field: value for field, value in row.items() if field != "agent"}


def _not_found(what: str = "request") -> Response:
    return _error(404, "not_found", f"There's no such {what}.")


def _not_waiting(row: dict[str, Any]) -> Response:
    return _error(
        409, "not_waiting", "That request is no longer waiting.", request=approvals.describe(row)
    )


def _name(user: dict[str, Any]) -> str:
    return str(user["display_name"] or user["email"] or user["owner_id"])


def _refusal(refused: Refused) -> Response:
    """The reply for a code that wasn't accepted."""
    if refused.code == "locked":
        assert refused.until is not None
        return _error(
            429, "locked", "Too many wrong codes. Please wait.", until=to_iso(refused.until)
        )
    if refused.code == "wrong_code":
        return _error(403, "wrong_code", "That code didn't match.", tries_left=refused.tries_left)
    if refused.code == "code_used":
        return _error(403, "code_used", "That code was already used. Wait for the next one.")
    if refused.code == "codes_unreadable":
        return _error(
            409,
            "codes_unreadable",
            "This server can no longer read your codes. Whoever runs it has to reset them.",
        )
    if refused.code == "not_found":
        return _not_found()
    if refused.code == "action_failed":
        return _error(500, "action_failed", "That didn't work. Nothing was changed.")
    if refused.code == "code_needed":
        return _error(409, "code_needed", "Codes are already set up, so this needs one.")
    if refused.code == "setup_ended":
        return _error(409, "setup_ended", "There's no setup to confirm. Start again.")
    return _error(409, "codes_not_set_up", "Codes aren't set up yet.")


def _error(status: int, code: str, message: str, **more: Any) -> Response:
    return JSONResponse(
        {"error": {"code": code, "message": message, **more}},
        status_code=status,
        headers={"Retry-After": "5"} if status == 503 else None,
    )


def _fetch_json(request: urllib.request.Request) -> dict[str, Any]:
    deadline = time.monotonic() + _PROVIDER_TIMEOUT
    body = b""
    # The timeout is for each read, so a reply that trickles in needs a deadline as well.
    with urllib.request.urlopen(request, timeout=_PROVIDER_TIMEOUT) as reply:
        while part := reply.read1(65536):
            body += part
            if len(body) > _PROVIDER_MAX_BYTES or time.monotonic() > deadline:
                raise ValueError("The provider's reply is too long or too slow")
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("The provider's reply isn't a JSON object")
    return data
