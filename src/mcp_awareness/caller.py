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

"""Who is making the current request, so the store can record who changed an entry.

Set by the sign-in check, never by a tool: a caller can't choose its name.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
from collections.abc import Iterator
from typing import NamedTuple


class Caller(NamedTuple):
    """A caller's name, and how the server knows it.

    ``basis`` is ``key`` (the name of the registered agent whose key was used),
    ``oauth-client`` (the app that signed the user in, as the provider names it),
    ``site`` (the user, on the site) or ``server`` (the server did it by itself).
    """

    id: str
    basis: str

    def to_json(self) -> str:
        return json.dumps({"id": self.id, "basis": self.basis})


SERVER = Caller("mcp-awareness", "server")

# None: not known, for example an unnamed token, or no sign-in.
current: contextvars.ContextVar[Caller | None] = contextvars.ContextVar("caller", default=None)


@contextlib.contextmanager
def acting_as(caller: Caller | None) -> Iterator[None]:
    """Record changes made in this block as this caller's."""
    token = current.set(caller)
    try:
        yield
    finally:
        current.reset(token)
