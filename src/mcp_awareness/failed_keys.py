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

"""Slow down an address that keeps sending named keys that don't work.

Keys can't be guessed; this protects the database from floods and makes attempts
visible. Many people can share one address (a VPN, an office, a home), so a key that
worked in the last day is always let through to its lookup. Other keys from there wait
for as long as the bad ones keep coming. Counts are per server process.
"""

from __future__ import annotations

import ipaddress
import math
import time
from collections import OrderedDict, deque

# An address may send this many keys that don't work within the window.
MAX_FAILURES = 20
WINDOW = 60.0
# How long a key that worked is let through from a limited address: long enough for an
# agent that connects once a day. It's still looked up every time.
REMEMBER_WORKING = 25 * 3600.0
# Most addresses, and most working keys, to keep track of. The oldest go first.
_MAX_TRACKED = 10_000


def address_group(address: str) -> str:
    """What to count an address under: itself, or its /64 network for IPv6.

    One IPv6 customer usually has a whole /64. Anything that isn't an address is
    counted together, so made-up text can't pass for many addresses.
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return "unknown"
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is None:
            return str(ipaddress.ip_network((int(ip), 64), strict=False))
        ip = ip.ipv4_mapped
    return str(ip)


class FailedKeys:
    """Counts failed keys per address, and remembers keys that worked."""

    def __init__(self) -> None:
        self._failures: OrderedDict[str, deque[float]] = OrderedDict()
        self._working: OrderedDict[str, float] = OrderedDict()

    def wait(self, group: str, key_hash: str) -> int:
        """Seconds until this address may try this key; 0 if it may now."""
        now = time.monotonic()
        failures = self._failures.get(group)
        if failures is None or len(failures) < MAX_FAILURES:
            return 0
        left = failures[0] + WINDOW - now
        if left <= 0:
            return 0
        worked = self._working.get(key_hash)
        if worked is not None and now - worked < REMEMBER_WORKING:
            return 0
        return math.ceil(left)

    def failed(self, group: str, key_hash: str) -> None:
        """Count a key that didn't work."""
        self._working.pop(key_hash, None)
        failures = self._failures.setdefault(group, deque(maxlen=MAX_FAILURES))
        failures.append(time.monotonic())
        self._failures.move_to_end(group)
        if len(self._failures) > _MAX_TRACKED:
            self._failures.popitem(last=False)

    def worked(self, key_hash: str) -> None:
        """Remember a key that worked."""
        self._working[key_hash] = time.monotonic()
        self._working.move_to_end(key_hash)
        if len(self._working) > _MAX_TRACKED:
            self._working.popitem(last=False)
