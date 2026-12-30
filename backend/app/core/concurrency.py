"""
Bounded heavy-operation concurrency and non-blocking execution controls (P0-7).

Prevents synchronous Supabase, Groq, pandas, openpyxl, and DuckDB work from
blocking the FastAPI event loop, and caps concurrent heavy operations per
process (default: 2 via `settings.max_concurrent_heavy_ops`).

Critical lifecycle guarantee:
  - Capacity slots are tied to the actual worker-thread execution lifecycle,
    NOT merely to the awaiting coroutine frame.
  - If an HTTP client disconnects or a task is cancelled while background
    work is still executing in a worker thread, the slot stays held until
    the worker thread actually finishes (preventing unbounded background pileup).
  - If a request is cancelled or times out while waiting for a slot, or if
    its queued task is cancelled before starting, capacity is cleanly released
    with zero leaks or double-releases.
"""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
import concurrent.futures
import contextvars
import threading
from typing import Any, TypeVar

from app.core.config import settings

T = TypeVar("T")


class ConcurrencyLimitExceededError(RuntimeError):
    """Raised when heavy-operation capacity remains saturated past timeout."""


class HeavyOperationLimiter:
    """Thread-safe, event-loop-safe bounded concurrency runner for heavy sync work."""

    def __init__(
        self,
        *,
        max_concurrent: int | None = None,
        acquire_timeout_seconds: float | None = None,
    ) -> None:
        self._explicit_max_concurrent = max_concurrent
        self._explicit_acquire_timeout = acquire_timeout_seconds
        self._lock = threading.Lock()
        self._active = 0
        self._waiters: deque[
            tuple[asyncio.AbstractEventLoop, asyncio.Future[bool], dict[str, bool]]
        ] = deque()
        self._executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._executor_workers = 0

    @property
    def max_concurrent(self) -> int:
        if self._explicit_max_concurrent is not None:
            return self._explicit_max_concurrent
        return max(1, int(settings.max_concurrent_heavy_ops))

    @property
    def acquire_timeout_seconds(self) -> float:
        if self._explicit_acquire_timeout is not None:
            return self._explicit_acquire_timeout
        return float(settings.heavy_op_acquire_timeout_seconds)

    @property
    def active_count(self) -> int:
        with self._lock:
            return self._active

    def _get_executor(self) -> concurrent.futures.ThreadPoolExecutor:
        needed = self.max_concurrent
        with self._lock:
            if self._executor is None or self._executor_workers < needed:
                old = self._executor
                self._executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=needed,
                    thread_name_prefix="ayd-heavy",
                )
                self._executor_workers = needed
                if old is not None:
                    old.shutdown(wait=False)
            return self._executor

    def _deliver_grant(
        self,
        waiter_fut: asyncio.Future[bool],
        grant_state: dict[str, bool],
    ) -> None:
        must_release = False
        with self._lock:
            if grant_state["cancelled"] or waiter_fut.done():
                must_release = True
            else:
                waiter_fut.set_result(True)
        if must_release:
            self._release_slot()

    def _cancel_waiter(
        self,
        waiter_fut: asyncio.Future[bool],
        grant_state: dict[str, bool],
    ) -> None:
        release_here = False
        with self._lock:
            if grant_state["cancelled"]:
                return
            grant_state["cancelled"] = True
            # If the slot was already transferred AND the future already resolved
            # before cancellation ran, _deliver_grant will not run again — we own
            # releasing the slot here.
            if grant_state["claimed"] and waiter_fut.done() and not waiter_fut.cancelled():
                release_here = True
        if release_here:
            self._release_slot()

    def _release_slot(self) -> None:
        while True:
            next_waiter: tuple[
                asyncio.AbstractEventLoop, asyncio.Future[bool], dict[str, bool]
            ] | None = None
            with self._lock:
                while self._waiters:
                    w_loop, w_fut, w_state = self._waiters.popleft()
                    if w_state["cancelled"] or w_loop.is_closed():
                        continue
                    w_state["claimed"] = True
                    next_waiter = (w_loop, w_fut, w_state)
                    break
                if next_waiter is None:
                    self._active = max(0, self._active - 1)
                    return

            w_loop, w_fut, w_state = next_waiter
            try:
                w_loop.call_soon_threadsafe(self._deliver_grant, w_fut, w_state)
                return
            except RuntimeError:
                # Event loop closed between check and schedule — mark cancelled
                # and loop to pass slot to the next live waiter or decrement.
                with self._lock:
                    w_state["cancelled"] = True
                continue

    async def run(
        self,
        fn: Callable[..., T],
        *args: Any,
        acquire_timeout: float | None = None,
        **kwargs: Any,
    ) -> T:
        """Execute synchronous heavy callable `fn` within the concurrency bound."""
        loop = asyncio.get_running_loop()
        timeout = (
            self.acquire_timeout_seconds
            if acquire_timeout is None
            else float(acquire_timeout)
        )

        waiter_fut: asyncio.Future[bool] | None = None
        grant_state: dict[str, bool] | None = None

        with self._lock:
            if self._active < self.max_concurrent:
                self._active += 1
            else:
                waiter_fut = loop.create_future()
                grant_state = {"claimed": False, "cancelled": False}
                self._waiters.append((loop, waiter_fut, grant_state))

        if waiter_fut is not None and grant_state is not None:
            try:
                await asyncio.wait_for(asyncio.shield(waiter_fut), timeout=timeout)
            except (TimeoutError, asyncio.TimeoutError):
                self._cancel_waiter(waiter_fut, grant_state)
                raise ConcurrencyLimitExceededError(
                    "Server is busy processing other requests. Please retry shortly."
                ) from None
            except asyncio.CancelledError:
                self._cancel_waiter(waiter_fut, grant_state)
                raise

        # Slot is now owned by this operation until the worker actually finishes
        # (or until a queued future is cancelled before it ever starts).
        release_lock = threading.Lock()
        released = False

        def _release_once() -> None:
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            self._release_slot()

        ctx = contextvars.copy_context()

        def _worker() -> T:
            try:
                return ctx.run(fn, *args, **kwargs)
            finally:
                _release_once()

        try:
            cf_future = self._get_executor().submit(_worker)
        except Exception:
            _release_once()
            raise

        def _on_done(fut: concurrent.futures.Future[Any]) -> None:
            if fut.cancelled():
                _release_once()

        cf_future.add_done_callback(_on_done)
        return await asyncio.wrap_future(cf_future, loop=loop)


# Single process-wide limiter for heavy upload & analytical query operations.
heavy_op_limiter = HeavyOperationLimiter()
