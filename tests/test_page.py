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
"""The site's page: fetching it (scripts/fetch-page.py) and serving its files."""

from __future__ import annotations

import hashlib
import http.client
import importlib.util
import io
import json
import logging
import os
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx2
import pytest

from mcp_awareness import server as server_mod
from mcp_awareness import site as site_mod
from mcp_awareness.postgres_store import PostgresStore
from mcp_awareness.site import _load_page

from .test_site import Provider, _app, _finish, _start
from .test_site import browser as browser
from .test_site import provider as provider

ROOT = Path(__file__).parent.parent
FILES = {
    "index.html": b"<!doctype html><title>The page</title>",
    "assets/index-abc.js": b"let a = 1",
    "assets/mark.svg": b"<svg/>",
    "assets/outfit.woff2": b"font",
    "licenses/outfit.txt": b"OFL",
    "site/me": b"not the API",
}


def _archive(files: dict[str, bytes], *odd: tarfile.TarInfo) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, body in files.items():
            item = tarfile.TarInfo(name)
            item.size = len(body)
            tar.addfile(item, io.BytesIO(body))
        for item in odd:
            tar.addfile(item)
    return out.getvalue()


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("fetch_page", ROOT / "scripts/fetch-page.py")
    assert spec and spec.loader
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    return script


@pytest.fixture
def fetch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., ModuleType]:
    """The script, set to find *archive* on the web and to expect it, or *expected*."""
    script = _script()
    monkeypatch.setattr(script, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["fetch-page.py"])
    (tmp_path / "scripts").mkdir()

    def on_the_web(archive: bytes, expected: bytes | None = None) -> ModuleType:
        digest = hashlib.sha256(archive if expected is None else expected).hexdigest()
        wanted = {"url": "https://example.com/page.tar.gz", "sha256": digest}
        (tmp_path / "scripts/page.json").write_text(json.dumps(wanted))
        monkeypatch.setattr(script, "download", lambda url: archive)
        return script

    return on_the_web


def _found(folder: Path) -> dict[str, bytes]:
    return {
        file.relative_to(folder).as_posix(): file.read_bytes()
        for file in folder.rglob("*")
        if file.is_file()
    }


def test_fetching(
    fetch: Callable[..., ModuleType], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = fetch(_archive(FILES, _odd("assets", tarfile.DIRTYPE)))  # real ones list folders
    script.main()
    assert _found(tmp_path / "src/mcp_awareness/page") == FILES
    # Again: it's there already, so nothing is downloaded.
    monkeypatch.setattr(script, "download", lambda url: pytest.fail("downloaded again"))
    script.main()
    # A new version replaces the old one's files.
    fetch(_archive({"index.html": b"new"})).main()
    assert _found(tmp_path / "src/mcp_awareness/page") == {"index.html": b"new"}


def test_an_unfinished_page_is_fetched_again(
    fetch: Callable[..., ModuleType], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = fetch(_archive(FILES))
    script.main()
    (tmp_path / "src/mcp_awareness/page/index.html").unlink()
    script.main()
    assert _found(tmp_path / "src/mcp_awareness/page") == FILES
    # Stopped halfway through a new version: the next run doesn't take it for finished.
    script = fetch(_archive({"index.html": b"new"}))
    with monkeypatch.context() as patch, pytest.raises(OSError, match="disk full"):

        def fail(*_: object) -> None:
            raise OSError("disk full")

        patch.setattr(Path, "rename", fail)
        script.main()
    assert not (tmp_path / "src/mcp_awareness/page.sha256").exists()


class _Reply(io.BytesIO):
    """What urlopen returns. *length* is what's still missing at the end."""

    length = 0


@pytest.mark.parametrize(
    ("body", "missing", "seconds", "says"),
    [
        (b"1234", 6, 120, "can't download .*: it was cut off"),
        (b"1234", 0, -1, "can't download .*: it took too long"),
        (b"12345", 0, 120, "too big"),
        (OSError("no network"), 0, 120, "can't download .*: no network"),
        (http.client.IncompleteRead(b""), 0, 120, "can't download .*: IncompleteRead"),
    ],
    ids=["cut-off", "slow", "too-big", "no-network", "broken-reply"],
)
def test_a_failed_download(
    monkeypatch: pytest.MonkeyPatch, body: bytes | Exception, missing: int, seconds: int, says: str
) -> None:
    script = _script()

    def urlopen(url: str, timeout: int) -> _Reply:
        if isinstance(body, Exception):
            raise body
        reply = _Reply(body)
        reply.length = missing
        return reply

    monkeypatch.setattr(script.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(script, "MAX_BYTES", 4)
    monkeypatch.setattr(script, "MAX_SECONDS", seconds)
    with pytest.raises(SystemExit, match=says):
        script.download("https://example.com/page.tar.gz")
    with pytest.raises(SystemExit, match="not an https address"):
        script.download("http://example.com/page.tar.gz")


def _odd(name: str, kind: bytes, target: str = "") -> tarfile.TarInfo:
    item = tarfile.TarInfo(name)
    item.type, item.linkname = kind, target
    return item


@pytest.mark.parametrize(
    "archive",
    [
        _archive({"readme.txt": b"no page"}),
        _archive(FILES, _odd("link", tarfile.SYMTYPE, "/etc/passwd")),
        _archive(FILES, _odd("hard", tarfile.LNKTYPE, "index.html")),
        _archive(FILES | {"../outside.txt": b"out"}),
        _archive(FILES | {f"{n}.txt": b"" for n in range(501)}),
        _archive(FILES | {"big.txt": bytes(20 * 1024 * 1024)}),
    ],
    ids=["no-index", "symlink", "hard-link", "outside", "too-many", "too-big"],
)
def test_a_bad_archive_changes_nothing(
    fetch: Callable[..., ModuleType], tmp_path: Path, archive: bytes
) -> None:
    fetch(_archive(FILES)).main()
    with pytest.raises(SystemExit):
        fetch(archive).main()
    assert _found(tmp_path / "src/mcp_awareness/page") == FILES
    assert not (tmp_path / "src/mcp_awareness/outside.txt").exists()
    # What the failed try left doesn't stop the next one.
    fetch(_archive({"index.html": b"new"})).main()
    assert _found(tmp_path / "src/mcp_awareness/page") == {"index.html": b"new"}


def test_another_file_than_expected(fetch: Callable[..., ModuleType], tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="isn't the file we expect"):
        fetch(_archive(FILES), expected=b"something else").main()
    assert not (tmp_path / "src/mcp_awareness/page").exists()


@pytest.fixture
def not_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(site_mod, "PAGE_FOLDER", tmp_path / "nothing")


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, body in FILES.items():
        file = tmp_path / "src/mcp_awareness/page" / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(body)
    monkeypatch.setattr(site_mod, "PAGE_FOLDER", tmp_path / "src/mcp_awareness/page")


@pytest.mark.anyio
async def test_serving(installed: None, browser: httpx2.AsyncClient) -> None:
    front = await browser.get("/?request=x")
    assert (front.status_code, front.content) == (200, FILES["index.html"])
    assert front.headers["content-type"] == "text/html; charset=utf-8"
    # Otherwise the Back button could bring back a page that showed backup codes.
    assert front.headers["cache-control"] == "no-store"
    assert front.headers["content-security-policy"] == (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "font-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; "
        "frame-ancestors 'none'"
    )
    script = await browser.get("/assets/index-abc.js")
    assert script.content == FILES["assets/index-abc.js"]
    assert script.headers["content-type"] == "text/javascript; charset=utf-8"
    assert "immutable" in script.headers["cache-control"]
    for name, kind in (("mark.svg", "image/svg+xml"), ("outfit.woff2", "font/woff2")):
        assert (await browser.get(f"/assets/{name}")).headers["content-type"].startswith(kind)
    assert script.headers["x-content-type-options"] == "nosniff"
    assert (await browser.head("/assets/index-abc.js")).status_code == 200
    assert (await browser.post("/assets/index-abc.js")).status_code == 405
    for path in ("/assets/", "/assets/other.js", "/%2e%2e/page.sha256", "/index.html"):
        assert (await browser.get(path)).status_code == 404, path
    # The API is still there, with its own stricter policy.
    me = await browser.get("/site/me")
    assert me.status_code == 401
    assert "script-src" not in me.headers["content-security-policy"]
    elsewhere = await browser.get("/assets/index-abc.js", headers={"Host": "mcp.example.com"})
    assert elsewhere.content != FILES["assets/index-abc.js"]


def test_no_page(
    store: PostgresStore,
    provider: Provider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(server_mod, "store", store)
    monkeypatch.setattr(site_mod, "PAGE_FOLDER", tmp_path / "src/mcp_awareness/page")
    with caplog.at_level(logging.WARNING):
        _app(provider, monkeypatch)
    assert "its page isn't installed" in caplog.text
    assert "AWARENESS_SITE_CODES_KEY isn't set" in caplog.text
    # A folder without the page's first file isn't a page either.
    folder = tmp_path / "src/mcp_awareness/page"
    (folder / "assets").mkdir(parents=True)
    (folder / "assets/index-abc.js").touch()
    assert _load_page(folder) == {}
    # A page it can't read doesn't stop the server: agents don't need it.
    (folder / "index.html").touch()
    walk = os.walk

    def refused(top: Path, onerror: Callable[[OSError], None]) -> Any:
        yield from walk(top)
        onerror(PermissionError("assets"))  # as os.walk does for a folder it can't open

    monkeypatch.setattr(site_mod.os, "walk", refused)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        _app(provider, monkeypatch)
    assert "can't read its page" in caplog.text
    assert "isn't installed" not in caplog.text  # fetching it again wouldn't help


@pytest.mark.anyio
async def test_the_front_page_without_it(
    not_installed: None, browser: httpx2.AsyncClient, provider: Provider
) -> None:
    assert "re not signed in." in (await browser.get("/")).text
    await _finish(browser, provider, await _start(browser))
    assert "whoever runs it can add it" in (await browser.get("/")).text
