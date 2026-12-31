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

"""Named keys: how one is made, recognized and stored (#421).

A key looks like ``awareness_<id>_<secret><checksum>``. The ID is public: it finds the
key in ``mcp-awareness-token list``. The secret is random, and only the whole key's
SHA-256 hash is stored, so the database can't give a key away. A fast hash is enough,
because 256 random bits can't be guessed. The prefix lets secret scanners find a leaked
key; the checksum lets the server refuse a mistyped one without asking the database.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import zlib

KEY_PREFIX = "awareness_"
AGENT_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
MAX_AGENTS = 100  # per user, on the site
_KEY = re.compile(KEY_PREFIX + "[0-9a-f]{12}_[0-9a-f]{72}")


def _checksum(body: str) -> str:
    return f"{zlib.crc32(body.encode()):08x}"


def new_key() -> tuple[str, str]:
    """Make a key: (its ID, the key itself)."""
    key_id = secrets.token_hex(6)
    body = f"{KEY_PREFIX}{key_id}_{secrets.token_hex(32)}"
    return key_id, body + _checksum(body)


def is_well_formed(key: str) -> bool:
    """Whether a key has the right shape and checksum. It may still be unknown."""
    return _KEY.fullmatch(key) is not None and _checksum(key[:-8]) == key[-8:]


def key_hash(key: str) -> str:
    """What the database stores in place of the key."""
    return hashlib.sha256(key.encode()).hexdigest()
