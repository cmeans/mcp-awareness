#!/usr/bin/env python3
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
"""Fetch the site's page, built by cmeans/awareness-canvas, and check that it's the right one.

scripts/page.json says which release file, and its SHA-256. The Docker image and
scripts/holodeck/install-locked.sh both use this. It needs only Python itself, and does
nothing if that version is already in place, so a second run needs no network.

Usage: fetch-page.py [folder]     (default: src/mcp_awareness/page)
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import json
import shutil
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAX_BYTES = 20 * 1024 * 1024
MAX_FILES = 500
MAX_SECONDS = 120


def download(url: str) -> bytes:
    if not url.startswith("https://"):
        sys.exit(f"fetch-page.py: not an https address: {url}")
    body = bytearray()
    latest = time.monotonic() + MAX_SECONDS
    try:
        with urllib.request.urlopen(url, timeout=30) as reply:
            while chunk := reply.read1(65536):
                body += chunk
                if len(body) > MAX_BYTES:
                    sys.exit(f"fetch-page.py: too big: {url}")
                if time.monotonic() > latest:
                    raise TimeoutError("it took too long")
            if reply.length:  # what the server said would still come
                raise OSError("it was cut off")
    except (OSError, http.client.HTTPException) as error:
        sys.exit(f"fetch-page.py: can't download {url}: {error}")
    return bytes(body)


def unpack(archive: bytes, folder: Path) -> None:
    """Unpack plain files only: no links or devices, and nothing outside the folder."""
    total = 0
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for count, item in enumerate(tar):
            total += item.size
            if count >= MAX_FILES or total > MAX_BYTES:
                sys.exit("fetch-page.py: the archive is too big")
            if not (item.isreg() or item.isdir()):
                sys.exit(f"fetch-page.py: not a plain file: {item.name!r}")
            # Not tar.extract: Debian 12's Python can't make it refuse paths outside the folder.
            target = (folder / item.name).resolve()
            if not target.is_relative_to(folder.resolve()):
                sys.exit(f"fetch-page.py: outside the folder: {item.name!r}")
            if item.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            content = tar.extractfile(item)
            assert content is not None  # only for what isn't a file
            target.write_bytes(content.read())
    if not (folder / "index.html").is_file():
        sys.exit("fetch-page.py: the archive has no index.html at its root")


def main() -> None:
    argparse.ArgumentParser(description="Get the site's page (scripts/page.json).").parse_args()
    folder = ROOT / "src" / "mcp_awareness" / "page"
    wanted = json.loads((ROOT / "scripts" / "page.json").read_text())
    # Beside the folder, not in it: everything in the folder is served.
    mark = folder.with_name(folder.name + ".sha256")
    if (
        (folder / "index.html").is_file()
        and mark.is_file()
        and mark.read_text() == wanted["sha256"]
    ):
        return
    archive = download(wanted["url"])
    found = hashlib.sha256(archive).hexdigest()
    if found != wanted["sha256"]:
        sys.exit(f"fetch-page.py: {wanted['url']} isn't the file we expect (SHA-256 {found})")
    fresh = folder.with_name(folder.name + ".new")
    shutil.rmtree(fresh, ignore_errors=True)
    fresh.mkdir(parents=True)
    unpack(archive, fresh)
    mark.unlink(missing_ok=True)
    if folder.exists():
        shutil.rmtree(folder)
    fresh.rename(folder)
    mark.write_text(wanted["sha256"])
    print(f"The site's page: {wanted['url'].rsplit('/', 1)[-1]}")


if __name__ == "__main__":
    main()
