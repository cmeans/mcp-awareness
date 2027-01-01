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

"""Write docs/openapi.json, the REST API's description, from the code.

CI fails if that file differs from what the code makes, so that no call changes unnoticed.
Run this after changing a call or a tool it uses, and look at what changed.

Usage: uv run python scripts/write-openapi.py
"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("AWARENESS_DATABASE_URL", "postgresql://nobody@localhost/none")  # not used

from mcp_awareness import rest
from mcp_awareness import server as server_mod

FILE = Path(__file__).resolve().parent.parent / "docs" / "openapi.json"


if __name__ == "__main__":
    FILE.write_text(rest.described(server_mod._schema_of), encoding="utf-8")
