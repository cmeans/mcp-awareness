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

"""Live checks behind /health: is the database there, is the embedding provider there.

Each check is a blocking call (a query, an HTTP request), so it runs on a thread of
its own and the event loop only waits for it, at most a time limit. A check that
outlasts the limit counts as failing, and keeps running: the next request waits for
that same run instead of starting another, so a hung database ties up one thread and
one connection, however often /health is polled. The thread is a daemon, so a check
that never returns can't hold up the process's exit.

A result is reused for a short while (``ttl``), so polling /health can't add load, and
while a newer one is being found the last is answered, up to an age limit.

The reply names components and their states only: never an error's text, a host, a
model or a version, since /health answers anyone who can reach the server.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

# How long /health waits for its checks, which run at the same time.
HEALTH_TIMEOUT = 2.0

OK = "ok"
FAILING = "failing"
DISABLED = "disabled"
DEGRADED = "degraded"


class Probe:
    """One component's check: run on its own thread, one run at a time, result cached.

    ``check`` returns True if the component works; returning False or raising means
    it doesn't. Results are reused for ``ttl`` seconds after a run ends. After that, a
    request starts a new run but, while the last result is younger than ``max_stale``
    (default twice ``ttl``), answers with it instead of waiting, so a check that is
    slow but works doesn't show as failing every ``ttl`` seconds. A first check, or a
    result older than ``max_stale``, waits for the run, up to the request's limit.
    """

    def __init__(
        self, name: str, check: Callable[[], bool], ttl: float, max_stale: float | None = None
    ) -> None:
        self.name = name
        self._check = check
        self._ttl = ttl
        self._max_stale = 2 * ttl if max_stale is None else max_stale
        self._lock = threading.Lock()
        self._running: concurrent.futures.Future[bool] | None = None
        # The run in progress, wrapped once for the event loop and shared by every
        # request that waits for it: wrapping it again per request would add a
        # callback to the run each time, never removed while the check hangs.
        self._waiting: asyncio.Future[bool] | None = None
        self._result: bool | None = None
        self._result_at = 0.0

    def _run(self, future: concurrent.futures.Future[bool]) -> None:
        ok = False
        try:
            ok = bool(self._check())
        except Exception:
            # Logged here, not in the reply: the text can name hosts or users.
            logger.debug("Health check of %s failed", self.name, exc_info=True)
        finally:
            # Even on a BaseException the run ends as failing, so the next request
            # can start another instead of waiting for this one forever.
            with self._lock:
                self._result = ok
                self._result_at = time.monotonic()
            future.set_result(ok)

    async def ok(self, timeout: float) -> bool:
        """Whether the component works, waiting at most ``timeout`` seconds to find out."""
        loop = asyncio.get_running_loop()
        with self._lock:
            result = self._result
            age = time.monotonic() - self._result_at
            if result is not None and age < self._ttl:
                return result
            if self._running is None or self._running.done():
                self._running = concurrent.futures.Future()
                self._waiting = None
                threading.Thread(
                    target=self._run,
                    args=(self._running,),
                    name=f"health-{self.name}",
                    daemon=True,
                ).start()
            if result is not None and age < self._max_stale:
                return result  # the run started or in progress replaces it
            if self._waiting is None or self._waiting.get_loop() is not loop:
                self._waiting = asyncio.wrap_future(self._running, loop=loop)
            waiting = self._waiting
        # asyncio.wait, unlike wait_for, never cancels the shared future (which would
        # cancel the run's), and removes its own callback when time is up.
        done, _ = await asyncio.wait({waiting}, timeout=timeout)
        if not done:
            logger.debug("Health check of %s took longer than %.1f s", self.name, timeout)
            return False
        return waiting.result()


async def check_components(
    database: Probe,
    embeddings: Probe | None,
    embeddings_failing: Callable[[], bool] = lambda: False,
    timeout: float = HEALTH_TIMEOUT,
) -> tuple[int, dict[str, Any]]:
    """Run the checks at once; return the HTTP status and the reply's status fields.

    ``embeddings`` is None when embeddings are turned off. ``embeddings_failing``
    says whether embedding has been failing in use, which a provider that answers
    its availability check can still do (the model errors, saving fails).
    """
    if embeddings is None:
        db_ok = await database.ok(timeout)
        embeddings_state = DISABLED
    else:
        db_ok, emb_ok = await asyncio.gather(database.ok(timeout), embeddings.ok(timeout))
        embeddings_state = OK if emb_ok and not embeddings_failing() else FAILING
    components = {"database": OK if db_ok else FAILING, "embeddings": embeddings_state}
    if not db_ok:
        return 503, {"status": FAILING, "components": components}
    status = DEGRADED if embeddings_state == FAILING else OK
    return 200, {"status": status, "components": components}
