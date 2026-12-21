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

    A run still going after ``abandon_after`` seconds (default ten times the request's
    limit) is abandoned, such as a query stuck on a dead connection, and the next
    request starts a fresh one, which can succeed once the component is back. At most
    one abandoned run is left at a time: while it is still stuck, a stuck replacement
    is waited on rather than abandoned too, so a flood of requests can't pile up threads.
    """

    def __init__(
        self,
        name: str,
        check: Callable[[], bool],
        ttl: float,
        max_stale: float | None = None,
        abandon_after: float | None = None,
    ) -> None:
        self.name = name
        self._check = check
        self._ttl = ttl
        self._max_stale = 2 * ttl if max_stale is None else max_stale
        self._abandon_after = abandon_after
        self._lock = threading.Lock()
        self._running: concurrent.futures.Future[bool] | None = None
        self._started_at = 0.0
        self._abandoned: concurrent.futures.Future[bool] | None = None
        # The run in progress, wrapped once per event loop and shared by every request
        # on that loop: wrapping it again per request would add a callback to the run
        # each time, never removed while the check hangs.
        self._waiting: dict[asyncio.AbstractEventLoop, asyncio.Future[bool]] = {}
        self._result: bool | None = None
        self._result_at = 0.0
        # What the log last said: True ok, False failing, None nothing yet.
        self._logged: bool | None = None

    def _note(self, ok: bool, why: str = "") -> None:
        """Log a change of state: one line when the check starts failing, one when it
        works again, whatever the number of requests. Call with the lock held."""
        if ok and self._logged is False:
            logger.info("Health check: %s is working again", self.name)
        elif not ok and self._logged is not False:
            logger.warning("Health check: %s is failing (%s)", self.name, why)
        self._logged = ok

    def _run(self, future: concurrent.futures.Future[bool]) -> None:
        ok = False
        why = "the check found it unavailable"
        try:
            ok = bool(self._check())
        except Exception as exc:
            # Logged, never in the reply. The class only at WARNING: the text can name
            # hosts or users.
            why = type(exc).__name__
            logger.debug("Health check of %s failed", self.name, exc_info=True)
        except BaseException as exc:
            why = type(exc).__name__
            raise
        finally:
            # Even on a BaseException the run ends as failing, so the next request
            # can start another instead of waiting for this one forever. An abandoned
            # run that ends late doesn't overwrite the result of the run that replaced it.
            with self._lock:
                if future is self._running:
                    self._result = ok
                    self._result_at = time.monotonic()
                    self._note(ok, why)
            future.set_result(ok)

    def _start_run(self, now: float) -> concurrent.futures.Future[bool]:
        """Start a run. Call with the lock held."""
        running: concurrent.futures.Future[bool] = concurrent.futures.Future()
        self._running = running
        self._started_at = now
        self._waiting = {}
        threading.Thread(
            target=self._run,
            args=(running,),
            name=f"health-{self.name}",
            daemon=True,
        ).start()
        return running

    async def ok(self, timeout: float) -> bool:
        """Whether the component works, waiting at most ``timeout`` seconds to find out."""
        loop = asyncio.get_running_loop()
        abandon_after = 10 * timeout if self._abandon_after is None else self._abandon_after
        with self._lock:
            now = time.monotonic()
            result = self._result
            age = now - self._result_at
            if result is not None and age < self._ttl:
                return result
            running = self._running
            if running is None or running.done():
                running = self._start_run(now)
            elif now - self._started_at > abandon_after and (
                self._abandoned is None or self._abandoned.done()
            ):
                logger.warning(
                    "Health check: %s has been stuck for more than %g s; starting another",
                    self.name,
                    abandon_after,
                )
                self._abandoned = running
                running = self._start_run(now)
            if result is not None and age < self._max_stale:
                return result  # the run started or in progress replaces it
            waiting = self._waiting.get(loop)
            if waiting is None:
                waiting = self._waiting[loop] = asyncio.wrap_future(running, loop=loop)
        # asyncio.wait, unlike wait_for, never cancels the shared future (which would
        # cancel the run's), and removes its own callback when time is up.
        done, _ = await asyncio.wait({waiting}, timeout=timeout)
        if not done:
            logger.debug("Health check of %s took longer than %.1f s", self.name, timeout)
            with self._lock:
                self._note(False, f"took longer than {timeout:g} s")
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
