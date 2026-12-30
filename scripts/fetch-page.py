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

import hashlib
import io
import json
import shutil
import sys
import tarfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAX_BYTES = 20 * 1024 * 1024
MAX_FILES = 500


def download(url: str) -> bytes:
    if not url.startswith("https://"):
        sys.exit(f"fetch-page.py: not an https address: {url}")
    with urllib.request.urlopen(url, timeout=60) as reply:
        body: bytes = reply.read(MAX_BYTES + 1)
    return body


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
            # Refuses absolute paths and "..", and ignores the archive's owners.
            tar.extract(item, folder, filter="data")
    if not (folder / "index.html").is_file():
        sys.exit("fetch-page.py: the archive has no index.html at its root")


def main() -> None:
    wanted = json.loads((ROOT / "scripts" / "page.json").read_text())
    folder = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "src" / "mcp_awareness" / "page"
    # Beside the folder, not in it: everything in the folder is served.
    mark = folder.with_name(folder.name + ".sha256")
    if folder.is_dir() and mark.is_file() and mark.read_text() == wanted["sha256"]:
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
