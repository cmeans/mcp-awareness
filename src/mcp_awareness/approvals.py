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

"""Requests that need the user's own yes before the server does something.

An agent makes a request; only the user can approve it, and never through a tool.
The server writes what a request says: an agent picks an action, not the words.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, NamedTuple

import psycopg

# A request nobody answers expires, and nothing happens.
REQUEST_LIFETIME = timedelta(hours=24)

# So one agent can't bury the user in requests.
MAX_WAITING = 20


class Action(NamedTuple):
    """Something a request can ask for.

    ``run`` does it, in the transaction that records the approval: if it fails, the
    request isn't approved.
    """

    title: str
    details: str
    run: Callable[[psycopg.Cursor[Any], str], None]
    # Can't be undone. An action that doesn't say is shown as destructive.
    destructive: bool = True


ACTIONS: dict[str, Action] = {
    "test": Action(
        title="Test request",
        details="This is only a test. Approving it changes nothing.",
        run=lambda cur, owner_id: None,
        destructive=False,
    ),
}


def describe(row: dict[str, Any]) -> dict[str, Any]:
    """A request as shown to an agent or the user."""
    action = ACTIONS.get(row["action"])
    shown = {k: v.isoformat() if isinstance(v, datetime) else v for k, v in row.items()}
    del shown["owner_id"]
    return {
        **shown,
        "title": action.title if action else "Unknown action",
        "details": action.details if action else "This server doesn't know this action.",
        "destructive": action.destructive if action else True,
    }
