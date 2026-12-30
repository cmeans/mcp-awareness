#!/usr/bin/env bash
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

# Give an agent on this computer its own key: register it on the server, make a key, and
# put the key straight into this computer's password store. It's never shown.
# Run it again to replace a key before it runs out (90 days). The old one works until then.
#
# Usage: agent-key.sh <agent> <user>     such as: agent-key.sh dev-website alice
#        The key opens this user's entries.
#        AWARENESS_SERVER: the address the agent connects to.
set -euo pipefail

NODE="${AWARENESS_NODE:-192.168.200.110}"
SERVER="${AWARENESS_SERVER:-https://staging.mcpawareness.com/mcp}"
AGENT="${1:?Usage: agent-key.sh <agent> <user>}"
OWNER="${2:?Usage: agent-key.sh <agent> <user>}"

# Both become part of a command on the server.
for word in "$AGENT" "$OWNER"; do
    if [[ ! "$word" =~ ^[A-Za-z0-9][A-Za-z0-9._@-]*$ ]]; then
        echo "Not a name: $word" >&2
        exit 1
    fi
done
# Before a key is made that couldn't be stored. This also asks to unlock the store.
if ! command -v mcp-awareness-key > /dev/null; then
    echo "Install mcp-awareness-key first: see docs/auth-setup.md" >&2
    exit 1
fi
mcp-awareness-key check --server "$SERVER"

key="$(ssh "root@${NODE}" "sudo -u awareness bash -s -- '${AGENT}' '${OWNER}'" << 'REMOTE'
set -euo pipefail
set -a && source /etc/awareness/env && set +a
agent="$1" owner="$2"
bin=/opt/mcp-awareness/venv/bin
echo "Agent ${agent}, for user ${owner}" >&2
known="$("$bin/mcp-awareness-agent" list --user "$owner")"
if ! grep -q "^${agent//./\\.}  " <<< "$known"; then
    "$bin/mcp-awareness-agent" add "$agent" --user "$owner" >&2
fi
"$bin/mcp-awareness-token" create --agent "$agent" --user "$owner"
REMOTE
)"
# printf is part of the shell, so the key isn't in any program's arguments.
if ! printf '%s' "$key" | mcp-awareness-key save --agent "$AGENT" --server "$SERVER"; then
    id="${key#awareness_}"
    echo "The key works but wasn't stored. Revoke it on the server:" >&2
    echo "  mcp-awareness-token revoke ${id%%_*} --user ${OWNER}" >&2
    exit 1
fi
