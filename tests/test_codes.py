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
"""One-time codes: the codes themselves, and setting them up on the site."""

from __future__ import annotations

import asyncio
import base64
import threading
import urllib.parse
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import psycopg
import pytest
from starlette.requests import ClientDisconnect

from mcp_awareness import server as server_mod
from mcp_awareness import site as site_mod
from mcp_awareness.caller import SERVER
from mcp_awareness.codes import BACKUP_CODES, LOCKED_FOR, SETUP_LIFETIME, Codes, Refused, make_code
from mcp_awareness.collator import generate_briefing
from mcp_awareness.postgres_store import PostgresStore
from mcp_awareness.schema import SERVER_SOURCE, now_utc

from .conftest import TEST_OWNER
from .test_site import SITE, Provider, _finish, _start
from .test_site import browser as browser
from .test_site import provider as provider

KEY = "k" * 32
NOW = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)


def _row(owner: str = "pat") -> dict[str, Any]:
    return {
        "owner_id": owner,
        "secret": None,
        "last_step": 0,
        "backup_codes": [],
        "pending_secret": None,
        "pending_expires": None,
        "wrong_tries": 0,
        "locked_until": None,
    }


def _app_code(secret: str, at: datetime) -> str:
    """What the authenticator app shows."""
    return make_code(base64.b32decode(secret), int(at.timestamp()) // 30)


def _wrong(secret: str, at: datetime) -> str:
    """Six digits that no nearby moment's code has."""
    near = {_app_code(secret, at + timedelta(seconds=30 * n)) for n in range(-3, 4)}
    return next(code for code in ("000000", *(str(n) * 6 for n in range(1, 9))) if code not in near)


def _set_up(codes: Codes, row: dict[str, Any]) -> tuple[str, list[str]]:
    secret = codes.setup(row, "Pat", "", NOW)["secret"]
    return secret, codes.confirm(row, _app_code(secret, NOW), NOW)["backup_codes"]


@pytest.fixture
def codes() -> Codes:
    return Codes(KEY, "Awareness")


@pytest.mark.parametrize(
    ("at", "code"),
    [(59, "287082"), (1111111109, "081804"), (1234567890, "005924"), (20000000000, "353130")],
)
def test_the_standards_own_examples(at: int, code: str) -> None:
    """RFC 6238, appendix B (its last six digits)."""
    assert make_code(b"12345678901234567890", at // 30) == code


def test_what_the_app_is_given(codes: Codes) -> None:
    row = _row()
    given = codes.setup(row, "Pat: A&B", "", NOW)
    uri = urllib.parse.urlsplit(given["uri"])
    assert (uri.scheme, uri.netloc) == ("otpauth", "totp")
    assert urllib.parse.unquote(uri.path) == "/Awareness:Pat: A&B"
    assert dict(urllib.parse.parse_qsl(uri.query)) == {
        "secret": given["secret"],
        "issuer": "Awareness",
    }
    assert len(base64.b32decode(given["secret"])) == 20
    # Nothing in the database gives it away, and it isn't in use before it's confirmed.
    assert given["secret"] not in str(row)
    assert codes.check(row, _app_code(given["secret"], NOW), NOW) == Refused("codes_not_set_up")


@pytest.mark.parametrize(
    ("seconds", "right"), [(-60, False), (-30, True), (0, True), (30, True), (60, False)]
)
def test_a_clock_thats_slightly_off(codes: Codes, seconds: int, right: bool) -> None:
    row = _row()
    secret, _ = _set_up(codes, row)
    later = NOW + timedelta(minutes=5)
    typed = _app_code(secret, later + timedelta(seconds=seconds))
    assert (codes.check(row, typed, later) is None) is right


def test_a_code_works_once(codes: Codes) -> None:
    row = _row()
    secret, _ = _set_up(codes, row)
    # The one that confirmed the setup is used up, but typing it again is no wrong guess.
    # Nor does it clear the wrong ones, or guessing could go on for good.
    codes.check(row, "nope", NOW)
    for _ in range(6):
        assert codes.check(row, _app_code(secret, NOW), NOW) == Refused("code_used")
    assert row["wrong_tries"] == 1
    # Those before it are used up too.
    refused = codes.check(row, _app_code(secret, NOW - timedelta(seconds=30)), NOW)
    assert refused is not None and refused.code == "wrong_code"
    later = NOW + timedelta(seconds=30)
    code = _app_code(secret, later)
    assert codes.check(row, f" {code[:3]} {code[3:]} ", later) is None
    assert codes.check(row, code, later) is not None


def test_backup_codes(codes: Codes) -> None:
    row = _row()
    _, backup = _set_up(codes, row)
    assert len(set(backup)) == BACKUP_CODES == 10
    assert not any(code in str(row) or code.replace("-", "") in str(row) for code in backup)
    assert codes.check(row, backup[0].lower().replace("-", " "), NOW) is None
    assert codes.check(row, backup[0], NOW) is not None
    # New ones take a code, and end the old ones.
    new = codes.new_backup_codes(row, backup[1], NOW)["backup_codes"]
    assert codes.check(row, backup[2], NOW) is not None
    assert codes.check(row, new[2], NOW) is None
    assert isinstance(codes.new_backup_codes(row, "nope", NOW), Refused)
    # They belong to one user.
    other = {**_row("sam"), "secret": row["secret"], "backup_codes": row["backup_codes"]}
    assert codes.check(other, new[3], NOW) is not None


def test_five_wrong_codes(codes: Codes) -> None:
    row = _row()
    secret, backup = _set_up(codes, row)
    until = NOW + LOCKED_FOR
    tries = [codes.check(row, _wrong(secret, NOW), NOW) for _ in range(5)]
    assert [t and t.tries_left for t in tries] == [4, 3, 2, 1, None]
    assert tries[-1] == Refused("locked", until=until)
    # Now even the right ones are refused, everywhere, and don't make it longer.
    soon = until - timedelta(seconds=1)
    assert codes.check(row, backup[0], soon) == Refused("locked", until=until)
    assert codes.setup(row, "Pat", backup[0], soon) == Refused("locked", until=until)
    assert codes.setup(row, "Pat", "", soon) == Refused("locked", until=until)
    assert codes.confirm(row, "123456", soon) == Refused("locked", until=until)
    assert codes.check(row, backup[0], until) is None
    # A right one starts the count again, and typing nothing isn't a guess.
    codes.check(row, "nope", until)
    assert codes.check(row, "", until) == Refused("wrong_code", tries_left=4)
    assert codes.check(row, backup[1], until) is None
    assert codes.check(row, "\ud800é", until) == Refused("wrong_code", tries_left=4)


def test_a_new_phone(codes: Codes) -> None:
    row = _row()
    old, backup = _set_up(codes, row)
    assert isinstance(codes.setup(row, "Pat", _wrong(old, NOW), NOW), Refused)
    assert row["pending_secret"] is None
    new = codes.setup(row, "Pat", backup[0], NOW)["secret"]
    # Until the new app has shown that it works, the old one does. A backup code can't confirm.
    assert codes.confirm(row, backup[1], NOW) == Refused("wrong_code", tries_left=4)
    later = NOW + timedelta(minutes=1)
    assert codes.check(row, _app_code(old, later), later) is None
    later += timedelta(minutes=1)
    assert len(codes.confirm(row, _app_code(new, later), later)["backup_codes"]) == 10
    later += timedelta(minutes=1)
    assert codes.check(row, _app_code(old, later), later) is not None
    assert codes.check(row, backup[1], later) is not None
    assert codes.check(row, _app_code(new, later), later) is None


def test_a_setup_that_took_too_long(codes: Codes) -> None:
    row = _row()
    assert codes.confirm(row, "123456", NOW) == Refused("setup_ended")
    secret = codes.setup(row, "Pat", "", NOW)["secret"]
    assert codes.confirm(row, " - ", NOW) == Refused("wrong_code", tries_left=5)
    late = NOW + SETUP_LIFETIME
    assert codes.confirm(row, _app_code(secret, late), late) == Refused("setup_ended")


def test_the_key(codes: Codes) -> None:
    with pytest.raises(ValueError, match="AWARENESS_SITE_CODES_KEY"):
        Codes("k" * 31, "Awareness")
    row = _row()
    _, backup = _set_up(codes, row)
    # With another key nothing works, and no try counts, so nobody is locked out as well.
    other, unreadable = Codes("x" * 32, "Awareness"), Refused("codes_unreadable")
    for code in (*backup, "123456", ""):
        assert other.check(row, code, NOW) == unreadable
        assert other.setup(row, "Pat", code or "1", NOW) == unreadable
    assert (row["wrong_tries"], row["pending_secret"]) == (0, None)
    codes.setup(row, "Pat", backup[0], NOW)
    assert other.confirm(row, "123456", NOW) == Refused("setup_ended")
    # Someone who can write to the database can't give one user another's codes.
    assert codes.check({**row, "owner_id": "sam"}, "123456", NOW) == unreadable


# --- On the site ---

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_mod, "SITE_CODES_KEY", KEY)


async def _post(browser: httpx2.AsyncClient, what: str, code: Any = None) -> httpx2.Response:
    return await browser.post(f"/site/codes/{what}", json={"code": code}, headers={"Origin": SITE})


async def _sign_in(browser: httpx2.AsyncClient, provider: Provider, **claims: Any) -> None:
    sent = await _start(browser, "/site/signin?fresh=1")
    assert (sent["prompt"], sent["max_age"]) == ("login", "0")
    provider.token_reply = {
        "id_token": provider.id_token(sent["nonce"], **claims),
        "access_token": "opaque",
    }
    assert (await _finish(browser, provider, sent)).status_code == 303


def _notices(store: PostgresStore) -> list[str]:
    """What the user's next briefing says, all of it from the server."""
    fired = generate_briefing(store, TEST_OWNER).get("fired_intentions", [])
    for notice in store.get_intentions(TEST_OWNER):
        assert notice.created_by == SERVER._asdict()
        assert notice.source == SERVER_SOURCE  # the briefing puts these first
    return [notice["goal"] for notice in fired]


async def test_setting_up(
    browser: httpx2.AsyncClient, provider: Provider, store: PostgresStore
) -> None:
    for what in ("setup", "confirm", "backup"):
        assert (await _post(browser, what)).json()["error"]["code"] == "signed_out"
    await _sign_in(browser, provider)
    me = {"name": "Pat", "agents": True, "codes_set_up": False, "approvals_locked_until": None}
    assert (await browser.get("/site/me")).json() == me
    reply = await _post(browser, "backup", "123456")
    assert (reply.status_code, reply.json()["error"]["code"]) == (409, "codes_not_set_up")

    given = (await _post(browser, "setup")).json()
    assert "Awareness%20%28my.example.com%29" in given["uri"]
    assert (await browser.get("/site/me")).json() == me
    assert _notices(store) == []
    done = await _post(browser, "confirm", _app_code(given["secret"], now_utc()))
    backup = done.json()["backup_codes"]
    assert (await browser.get("/site/me")).json()["codes_set_up"] is True
    (notice,) = _notices(store)
    assert "were set up on my.example.com" in notice

    # Again, for a new phone: that takes a code.
    reply = await _post(browser, "setup", " ")
    assert (reply.status_code, reply.json()["error"]["code"]) == (409, "code_needed")
    reply = await _post(browser, "confirm", "123456")
    assert (reply.status_code, reply.json()["error"]["code"]) == (409, "setup_ended")
    assert (await _post(browser, "setup", "nope")).json()["error"]["tries_left"] == 4
    assert (await _post(browser, "setup", backup[0])).status_code == 200
    assert len((await _post(browser, "backup", backup[1])).json()["backup_codes"]) == 10
    assert len(_notices(store)) == 2


async def test_wrong_codes_on_the_site(
    browser: httpx2.AsyncClient, provider: Provider, store: PostgresStore
) -> None:
    await _sign_in(browser, provider)
    secret = (await _post(browser, "setup")).json()["secret"]
    wrong = _wrong(secret, now_utc())
    replies = [await _post(browser, "confirm", wrong) for _ in range(6)]
    assert [r.status_code for r in replies] == [403] * 4 + [429] * 2
    assert replies[0].json()["error"]["tries_left"] == 4
    until = replies[4].json()["error"]["until"]
    assert replies[5].json()["error"]["until"] == until
    assert (await browser.get("/site/me")).json()["approvals_locked_until"] == until
    (notice,) = _notices(store)  # told once
    assert "typed 5 wrong codes" in notice


async def test_setting_up_needs_a_fresh_sign_in(
    browser: httpx2.AsyncClient, provider: Provider, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")

    async def allowed() -> bool:
        reply = await _post(browser, "setup")
        assert reply.status_code == 200 or reply.json()["error"]["code"] == "fresh_sign_in_needed"
        return reply.status_code == 200

    # The provider says when it checked.
    now = int(now_utc().timestamp())
    await _sign_in(browser, provider, auth_time=now - 60)
    assert await allowed()
    for long_ago in (now - 660, now - 660.5, str(now - 660), True, "soon", -1, 10**30):
        await _sign_in(browser, provider, auth_time=long_ago)
        assert not await allowed()
    assert "doesn't say" not in caplog.text
    # It doesn't say, and it wasn't asked to check again: it may not have.
    sent = await _start(browser)
    assert "prompt" not in sent
    provider.token_reply = {}
    await _finish(browser, provider, sent)
    assert not await allowed()
    # It was asked to.
    await _sign_in(browser, provider)
    assert await allowed()
    assert "doesn't say when it checked" in caplog.text


async def test_the_codes_are_shown_even_if_the_notice_fails(
    browser: httpx2.AsyncClient, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _sign_in(browser, provider)
    secret = (await _post(browser, "setup")).json()["secret"]

    def fail(*_: Any) -> None:
        raise psycopg.OperationalError("down")

    monkeypatch.setattr(server_mod.store, "add", fail)
    done = await _post(browser, "confirm", _app_code(secret, now_utc()))
    assert len(done.json()["backup_codes"]) == 10
    for broken in ("change_codes", "get_codes_state"):
        monkeypatch.setattr(server_mod.store, broken, fail)
    assert (await _post(browser, "backup", "123456")).status_code == 503
    assert (await browser.get("/site/me")).status_code == 503


@pytest.mark.parametrize(
    "body", [b"", b"[]", b'{"code": 123456}', b"[" * 999, b'{"code": "' + b"1" * 2000 + b'"}']
)
async def test_a_body_that_isnt_a_code(
    browser: httpx2.AsyncClient, provider: Provider, body: bytes
) -> None:
    await _sign_in(browser, provider)
    secret = (await _post(browser, "setup")).json()["secret"]
    headers = {"Origin": SITE}
    reply = await browser.post("/site/codes/confirm", content=body, headers=headers)
    assert reply.json()["error"]["tries_left"] == 5
    await _post(browser, "confirm", _app_code(secret, now_utc()))
    reply = await browser.post("/site/codes/backup", content=body, headers=headers)
    assert reply.json()["error"]["tries_left"] == 5


async def test_a_body_that_never_arrives(
    browser: httpx2.AsyncClient, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken() -> AsyncIterator[bytes]:
        yield b"{"
        raise ClientDisconnect

    async def stalled() -> AsyncIterator[bytes]:
        yield b"{"
        await asyncio.sleep(30)

    headers = {"Origin": SITE}
    # Signed out, it isn't even read.
    reply = await browser.post("/site/codes/setup", content=stalled(), headers=headers)
    assert reply.status_code == 401
    await _sign_in(browser, provider)
    monkeypatch.setattr(site_mod, "_BODY_SECONDS", 0.2)
    for body in (broken(), stalled()):
        reply = await browser.post("/site/codes/setup", content=body, headers=headers)
        assert reply.status_code == 400


async def test_the_key_was_changed(
    browser: httpx2.AsyncClient,
    provider: Provider,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _sign_in(browser, provider)
    secret = (await _post(browser, "setup")).json()["secret"]
    await _post(browser, "confirm", _app_code(secret, now_utc()))
    monkeypatch.setattr(Codes, "_decrypt", lambda *_: None)
    reply = await _post(browser, "backup", "123456")
    assert (reply.status_code, reply.json()["error"]["code"]) == (409, "codes_unreadable")
    assert "can no longer read your codes" in reply.json()["error"]["message"]


def test_two_requests_with_one_code(codes: Codes, store: PostgresStore) -> None:
    now = now_utc()

    def start(row: dict[str, Any]) -> list[str]:
        secret = codes.setup(row, "Pat", "", now)["secret"]
        return list(codes.confirm(row, _app_code(secret, now), now)["backup_codes"])

    backup = store.change_codes("sam", start)
    together = threading.Barrier(8)

    def use(_: int) -> Refused | None:
        together.wait()
        return store.change_codes("sam", lambda row: codes.check(row, backup[0], now))

    with ThreadPoolExecutor(8) as threads:
        answers = list(threads.map(use, range(8)))
    store.clear("sam")
    assert answers.count(None) == 1
    assert sum(a is not None and a.code == "locked" for a in answers) == 3


async def test_another_site_cant_change_codes(
    browser: httpx2.AsyncClient, provider: Provider
) -> None:
    await _sign_in(browser, provider)
    for what in ("setup", "confirm", "backup"):
        assert (await browser.post(f"/site/codes/{what}")).status_code == 403
        assert (await browser.get(f"/site/codes/{what}")).status_code == 405


async def test_without_a_key_there_are_no_codes(
    provider: Provider, store: PostgresStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .test_site import _app

    monkeypatch.setattr(server_mod, "SITE_CODES_KEY", "")
    transport = httpx2.ASGITransport(app=_app(provider, monkeypatch))
    async with httpx2.AsyncClient(transport=transport, base_url=SITE) as client:
        assert (await _post(client, "setup")).status_code == 404
