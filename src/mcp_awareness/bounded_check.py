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

"""Checks schemas and record content in a separate process, with a limit on each check.

How long a check takes depends on the schema and the content. A thread can't be ended
when it takes too long, but a process can, and the server keeps answering in the
meantime.

Run as a module, this is that process: it reads one check as JSON on stdin and
writes the result as JSON on stdout.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import traceback
import weakref
from typing import Any

logger = logging.getLogger(__name__)

# How long one check may take, including about 0.1 s to start the process.
_TIME_LIMIT_S = 5.0
# How long to wait for a place. An owner has one, so a caller with many checks waits for
# itself, not for others; the server has _MAX_CHECKS.
_WAIT_LIMIT_S = 10.0
_MAX_CHECKS = 2
# For each check. In a container with too little memory for the server and its checks,
# the system ends a check first: see _limit_resources.
_MEMORY_LIMIT = 128 * 1024 * 1024

_places = asyncio.Semaphore(_MAX_CHECKS)
# A lock is dropped once no check uses it.
_owner_places: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


class CheckLimitError(Exception):
    """Raised when a check was ended for using too much time or memory."""


class ChecksBusyError(Exception):
    """Raised when a check couldn't be started. Trying again later can work."""


async def check_schema_body(owner_id: str, schema: Any) -> None:
    """validation.validate_schema_body, in a separate process with limits.

    Raises jsonschema's SchemaError on an invalid schema, CheckLimitError or
    ChecksBusyError.
    """
    from jsonschema.exceptions import SchemaError

    result = await _check(owner_id, {"schema": schema})
    if "invalid_schema" in result:
        raise SchemaError(result["invalid_schema"])


async def check_record_content(
    owner_id: str, schema_body: Any, content: Any
) -> list[dict[str, Any]]:
    """validation.validate_record_content, in a separate process with limits.

    Raises SchemaReferenceError, CheckLimitError or ChecksBusyError.
    """
    from mcp_awareness.validation import SchemaReferenceError

    result = await _check(owner_id, {"schema": schema_body, "content": content})
    if "missing_reference" in result:
        raise SchemaReferenceError(result["missing_reference"])
    errors: list[dict[str, Any]] = result["errors"]
    return errors


async def _check(owner_id: str, job: dict[str, Any]) -> dict[str, Any]:
    owner_place = _owner_places.setdefault(owner_id, asyncio.Lock())
    async with contextlib.AsyncExitStack() as places:
        try:
            async with asyncio.timeout(_WAIT_LIMIT_S):
                await places.enter_async_context(owner_place)
                await places.enter_async_context(_places)
        except TimeoutError:
            raise ChecksBusyError("Too many other checks are running. Try again shortly.") from None
        result = await _run(json.dumps(job).encode())
    if "error" in result:
        raise RuntimeError(result["error"])
    return result


async def _run(job: bytes) -> dict[str, Any]:
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-P",  # don't import modules from the current directory
            "-m",
            "mcp_awareness.bounded_check",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as e:  # too many processes, or no memory for another
        logger.warning("Couldn't start a process for a schema check: %s", e)
        raise ChecksBusyError("The server can't start a check now. Try again shortly.") from None
    try:
        output, log = await asyncio.wait_for(process.communicate(job), _TIME_LIMIT_S)
    except TimeoutError:
        raise CheckLimitError(f"The check took longer than {_TIME_LIMIT_S:g} seconds.") from None
    finally:
        # Also when the request is canceled: never leave a check running.
        if process.returncode is None:
            process.kill()
            await process.wait()
    code = await process.wait()
    if log:
        text = log.decode(errors="replace")
        if len(text) > 4000:  # the cause can be at either end
            text = f"{text[:2000]}\n...\n{text[-2000:]}"
        logger.warning("A schema check ended with code %s: %s", code, text)
    if code != 0:
        if code < 0 or b"MemoryError" in log:
            # Stopped by a signal, or out of memory again while reporting it: how Python,
            # or the system, reacts where a MemoryError can't be raised or handled.
            raise CheckLimitError("The check was stopped, probably for needing too much memory.")
        raise RuntimeError("The check ended unexpectedly.")
    result: dict[str, Any] = json.loads(output)
    if "limit" in result:
        raise CheckLimitError(result["limit"])
    return result


def _limit_resources() -> None:
    """Cap this process's memory, and put the server before it where the system allows."""
    # Linux: if memory runs out, end this process, not the server.
    with contextlib.suppress(OSError), open("/proc/self/oom_score_adj", "w") as f:
        f.write("1000")
    try:
        import resource
    except ImportError:  # Windows
        return
    _, hard = resource.getrlimit(resource.RLIMIT_DATA)
    limit = _MEMORY_LIMIT if hard == resource.RLIM_INFINITY else min(_MEMORY_LIMIT, hard)
    resource.setrlimit(resource.RLIMIT_DATA, (limit, limit))
    os.nice(10)


def _result(job: dict[str, Any]) -> dict[str, Any]:
    from jsonschema.exceptions import SchemaError

    from mcp_awareness.validation import (
        SchemaReferenceError,
        validate_record_content,
        validate_schema_body,
    )

    try:
        if "content" in job:
            return {"errors": validate_record_content(job["schema"], job["content"])}
        validate_schema_body(job["schema"])
        return {}
    except SchemaError as e:
        return {"invalid_schema": e.message}
    except SchemaReferenceError as e:
        return {"missing_reference": str(e)}


def main() -> None:
    # Imported before memory is limited: an import that runs out fails in its own ways.
    import jsonschema.exceptions  # noqa: F401

    import mcp_awareness.validation  # noqa: F401

    _limit_resources()
    try:
        output = json.dumps(_result(json.load(sys.stdin)))
    except (MemoryError, SystemError) as e:
        if isinstance(e, SystemError):  # C code can raise it when out of memory, or for a bug
            traceback.print_exc()
        output = json.dumps({"limit": "The check needed too much memory."})
    except Exception as e:
        traceback.print_exc()
        output = json.dumps({"error": str(e) or type(e).__name__})
    sys.stdout.write(output)


if __name__ == "__main__":
    main()
