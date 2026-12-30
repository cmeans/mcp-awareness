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

"""Keep an agent's named key in the computer's own password store.

``mcp-awareness-key`` runs on the computer the agent runs on, not on the server, so it
needs no database. The ``keyring`` library picks the store: Keychain on macOS, Credential
Manager on Windows, and Secret Service (GNOME Keyring, KWallet) on Linux.

A key is stored for one agent at one server. ``headers`` looks it up by the address that
the client is connecting to, so a key can't go to another server by mistake.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import threading
from collections.abc import Callable
from typing import NoReturn, TypeVar
from urllib.parse import urlsplit

from .agent_keys import is_well_formed
from .cli import _require_agent_name

SERVICE = "mcp-awareness"

# A locked store can wait for its owner without end. Claude Code gives up after 10 seconds
# and then can't say why, so stop before that.
TIMEOUT = 8.0

T = TypeVar("T")


def _fail(message: str) -> NoReturn:
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(1)


def _origin(url: str) -> str:
    """The part of a server's address that says which server it is."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        parts, port = urlsplit(""), None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        _fail("the server's address must look like https://your-host/mcp")
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    default = {"http": 80, "https": 443}[parts.scheme]
    return f"{parts.scheme}://{host}" + (f":{port}" if port and port != default else "")


def _ask_store(what: Callable[[], T]) -> T:
    """Ask the password store, for at most ``TIMEOUT`` seconds."""
    answer: list[T] = []
    failure: list[Exception] = []

    def ask() -> None:
        try:
            answer.append(what())
        except Exception as exc:
            failure.append(exc)

    thread = threading.Thread(target=ask, daemon=True)
    thread.start()
    thread.join(TIMEOUT)
    if answer:
        return answer[0]
    if not failure:
        _fail("the password store didn't answer. Is it locked?")
    if isinstance(failure[0], ImportError):
        _fail("this needs the keyring library: install mcp-awareness-server[keys]")
    # Only the kind of error: its text could repeat what was being stored.
    kind = type(failure[0]).__name__
    _fail(f"the password store refused ({kind}). Is there one, and is it unlocked?")


def _get(account: str) -> str | None:
    import keyring

    return keyring.get_password(SERVICE, account)


def _save(args: argparse.Namespace) -> None:
    """Store a key, from a pipe or typed in without showing it."""
    account = f"{args.agent}@{_origin(args.server)}"
    key = (getpass.getpass("Key: ") if sys.stdin.isatty() else sys.stdin.read()).strip()
    if not is_well_formed(key):
        _fail("that isn't a named key, or part of it is missing. Nothing was stored.")

    def store() -> bool:
        import keyring

        keyring.set_password(SERVICE, account, key)
        return keyring.get_password(SERVICE, account) == key

    if not _ask_store(store):
        _fail("the password store didn't keep the key")
    print(f"Stored the key for {account}.")


def _headers(args: argparse.Namespace) -> None:
    """Print the header that signs the agent in, as Claude Code's headersHelper wants it."""
    server = args.server or os.environ.get("CLAUDE_CODE_MCP_SERVER_URL")
    if not server:
        _fail("say which server with --server (Claude Code does that by itself)")
    account = f"{args.agent}@{_origin(server)}"
    key = _ask_store(lambda: _get(account))
    if not key:
        _fail(f"no key stored for {account}. Store one with: mcp-awareness-key save")
    print(json.dumps({"Authorization": f"Bearer {key}"}))


def _remove(args: argparse.Namespace) -> None:
    """Take a key out of the store. It still works until it's revoked on the server."""
    account = f"{args.agent}@{_origin(args.server)}"

    def delete() -> bool:
        import keyring

        if _get(account) is None:
            return False
        keyring.delete_password(SERVICE, account)
        return True

    if not _ask_store(delete):
        _fail(f"no key stored for {account}")
    print(f"Removed the key for {account}. It still works until you revoke it on the server.")


def main() -> None:
    """Keep an agent's key in this computer's password store."""
    parser = argparse.ArgumentParser(
        prog="mcp-awareness-key",
        description="Keep an agent's named key in this computer's password store",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name, run, text in (
        ("save", _save, "Store a key (typed in, or from a pipe)"),
        ("headers", _headers, "Print the sign-in header, for Claude Code's headersHelper"),
        ("remove", _remove, "Take a key out of the store"),
    ):
        command = sub.add_parser(name, help=text)
        command.add_argument("--agent", required=True, help="The agent's registered name")
        command.add_argument(
            "--server",
            required=name != "headers",
            help="The server's address, such as https://your-host/mcp",
        )
        command.set_defaults(run=run)
    args = parser.parse_args()
    _require_agent_name(args.agent)
    args.run(args)
