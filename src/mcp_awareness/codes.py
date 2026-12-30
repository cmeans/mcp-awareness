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

"""One-time codes: the six digits a person types on the site to approve a request.

The standard kind every authenticator app makes (TOTP, RFC 6238: SHA-1, 30 seconds), and
backup codes for a lost phone. The secret behind the codes is stored encrypted, with a key
that isn't in the database; backup codes only as keyed hashes.

The functions here change a user's row (a dict) and return what to answer. The store runs
them with the row locked and saves it, so a code can't be used twice at once.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import struct
import urllib.parse
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger(__name__)

_STEP_SECONDS = 30
# Steps before and after the current one that count, for clocks that are slightly off.
_DRIFT = 1
MAX_WRONG = 5
LOCKED_FOR = timedelta(minutes=15)
# How long someone has to scan the QR code and type the first code.
SETUP_LIFETIME = timedelta(minutes=30)
BACKUP_CODES = 10
# Without 0, 1, I, L, O and U, which are easy to misread.
_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
_BACKUP_LENGTH = 10
MIN_KEY_LENGTH = 32


class Refused(NamedTuple):
    """Why a code or a setup wasn't accepted, for the page."""

    code: str
    tries_left: int | None = None
    until: datetime | None = None


def make_code(secret: bytes, step: int) -> str:
    """The six digits for a 30-second step (RFC 4226)."""
    digest = hmac.new(secret, struct.pack(">Q", step), hashlib.sha1).digest()
    start = digest[-1] & 15
    number = int.from_bytes(digest[start : start + 4], "big") & 0x7FFFFFFF
    return f"{number % 1_000_000:06d}"


class Codes:
    """Checks and changes a user's codes. *key* is the server's own, kept out of the database."""

    def __init__(self, key: str, issuer: str) -> None:
        if len(key) < MIN_KEY_LENGTH:
            raise ValueError(
                f"AWARENESS_SITE_CODES_KEY needs at least {MIN_KEY_LENGTH} characters;"
                " make one with: mcp-awareness-secret"
            )
        self._issuer = issuer
        # One purpose, one key.
        self._box = AESGCM(hmac.digest(key.encode(), b"awareness codes: encrypt", "sha256"))
        self._hash_key = hmac.digest(key.encode(), b"awareness codes: backup", "sha256")

    def setup(self, row: dict[str, Any], name: str, code: str, now: datetime) -> Any:
        """Start setting up an app: its secret. Replacing one takes a code from the old one."""
        refused = self._locked(row, now) if row["secret"] is None else self.check(row, code, now)
        if refused:
            nothing_typed = refused.code == "wrong_code" and not _tidy(code)
            return Refused("code_needed") if nothing_typed else refused
        secret = secrets.token_bytes(20)
        row["pending_secret"] = self._encrypt(row["owner_id"], secret)
        row["pending_expires"] = now + SETUP_LIFETIME
        text = base64.b32encode(secret).decode()
        label = urllib.parse.quote(f"{self._issuer}:{name}", safe="")
        query = urllib.parse.urlencode(
            {"secret": text, "issuer": self._issuer}, quote_via=urllib.parse.quote
        )
        return {"secret": text, "uri": f"otpauth://totp/{label}?{query}"}

    def confirm(self, row: dict[str, Any], code: str, now: datetime) -> Any:
        """Finish setting up, with a code from the new app: the backup codes."""
        if refused := self._locked(row, now) or self._nothing_typed(row, code):
            return refused
        if row["pending_secret"] is None or row["pending_expires"] <= now:
            return Refused("setup_ended")
        secret = self._decrypt(row["owner_id"], row["pending_secret"])
        if secret is None:  # the key was changed meanwhile: a new setup will do
            return Refused("setup_ended")
        step = _matching_step(secret, _tidy(code), now)
        if step is None:
            return self._wrong(row, now)
        row.update(
            secret=row["pending_secret"],
            last_step=step,
            pending_secret=None,
            pending_expires=None,
            wrong_tries=0,
        )
        return self._new_backup_codes(row)

    def new_backup_codes(self, row: dict[str, Any], code: str, now: datetime) -> Any:
        """Ten new backup codes. The old ones stop working."""
        return self.check(row, code, now) or self._new_backup_codes(row)

    def check(self, row: dict[str, Any], code: str, now: datetime) -> Refused | None:
        """Use up a code from the app or a backup code. None if it's right."""
        if row["secret"] is None:
            return Refused("codes_not_set_up")
        # Before anything else: with another key no code can be right, so none is a wrong guess.
        secret = self._decrypt(row["owner_id"], row["secret"])
        if secret is None:
            return Refused("codes_unreadable")
        if refused := self._locked(row, now) or self._nothing_typed(row, code):
            return refused
        code = _tidy(code)
        step = _matching_step(secret, code, now)
        if step is not None and step > row["last_step"]:
            row["last_step"] = step
        elif (used := self._backup_hash(row["owner_id"], code)) in row["backup_codes"]:
            row["backup_codes"] = [left for left in row["backup_codes"] if left != used]
        elif step is not None and step == row["last_step"]:
            # Still on the phone after approving something else: not a wrong guess.
            return Refused("code_used")
        else:
            return self._wrong(row, now)
        row["wrong_tries"] = 0
        return None

    def _locked(self, row: dict[str, Any], now: datetime) -> Refused | None:
        until = row["locked_until"]
        return Refused("locked", until=until) if until and until > now else None

    def _nothing_typed(self, row: dict[str, Any], code: str) -> Refused | None:
        """Sending the form empty isn't a wrong guess."""
        if _tidy(code):
            return None
        return Refused("wrong_code", tries_left=MAX_WRONG - row["wrong_tries"])

    def _wrong(self, row: dict[str, Any], now: datetime) -> Refused:
        row["wrong_tries"] += 1
        if row["wrong_tries"] < MAX_WRONG:
            return Refused("wrong_code", tries_left=MAX_WRONG - row["wrong_tries"])
        row["wrong_tries"] = 0
        row["locked_until"] = now + LOCKED_FOR
        return Refused("locked", until=row["locked_until"])

    def _new_backup_codes(self, row: dict[str, Any]) -> dict[str, list[str]]:
        made = [
            "".join(secrets.choice(_ALPHABET) for _ in range(_BACKUP_LENGTH))
            for _ in range(BACKUP_CODES)
        ]
        row["backup_codes"] = [self._backup_hash(row["owner_id"], code) for code in made]
        return {"backup_codes": [f"{code[:5]}-{code[5:]}" for code in made]}

    def _backup_hash(self, owner_id: str, code: str) -> str:
        return hmac.new(
            self._hash_key, f"{owner_id}\0{code}".encode(errors="replace"), "sha256"
        ).hexdigest()

    # The owner is part of what's encrypted, so one user's secret can't be put in
    # another's row.
    def _encrypt(self, owner_id: str, secret: bytes) -> str:
        nonce = secrets.token_bytes(12)
        return base64.b64encode(
            nonce + self._box.encrypt(nonce, secret, owner_id.encode())
        ).decode()

    def _decrypt(self, owner_id: str, stored: str) -> bytes | None:
        """None if it was encrypted with another key, or for another user."""
        data = base64.b64decode(stored)
        try:
            return self._box.decrypt(data[:12], data[12:], owner_id.encode())
        except InvalidTag:
            logger.error(
                "Site: can't read the codes of %.200r. If AWARENESS_SITE_CODES_KEY was changed,"
                " put the old one back, or run: mcp-awareness-user reset-codes",
                owner_id,
            )
            return None


def _tidy(code: str) -> str:
    """A code as typed, without its spaces and hyphens."""
    return re.sub(r"[\s-]", "", code).upper()


def _matching_step(secret: bytes, code: str, now: datetime) -> int | None:
    """The 30-second step that has this code, if it's near enough."""
    if not re.fullmatch(r"[0-9]{6}", code):
        return None
    current = int(now.timestamp()) // _STEP_SECONDS
    for step in range(current + _DRIFT, current - _DRIFT - 1, -1):
        if hmac.compare_digest(make_code(secret, step), code):
            return step
    return None
