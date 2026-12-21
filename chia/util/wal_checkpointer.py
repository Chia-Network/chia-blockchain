from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import time

import aiosqlite

from chia.util.task_referencer import create_referenced_task

log = logging.getLogger(__name__)

BACKGROUND_WAL_AUTOCHECKPOINT = 32768
DEFAULT_PERIODIC_INTERVAL_S = 30.0
DEFAULT_WARN_WAL_FRAMES = 32768
DEFAULT_WARN_INTERVAL_S = 60.0


class WalCheckpointer:
    def __init__(
        self,
        connection: aiosqlite.Connection,
        *,
        periodic_interval: float = DEFAULT_PERIODIC_INTERVAL_S,
        warn_wal_frames: int = DEFAULT_WARN_WAL_FRAMES,
        warn_interval: float = DEFAULT_WARN_INTERVAL_S,
    ) -> None:
        self._connection = connection
        self._periodic_interval = periodic_interval
        self._warn_wal_frames = warn_wal_frames
        self._warn_interval = warn_interval
        self._commit_event = asyncio.Event()
        self._closed = False
        self._last_warn_monotonic: float | None = None
        self._last_failure_warn_monotonic: float | None = None
        self._task: asyncio.Task[None] = create_referenced_task(self._run(), name="wal-checkpointer")

    def notify_commit(self) -> None:
        if not self._closed:
            self._commit_event.set()

    async def _run(self) -> None:
        while not self._closed:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._commit_event.wait(), timeout=self._periodic_interval)
            self._commit_event.clear()
            if self._closed:
                break
            try:
                async with self._connection.execute("PRAGMA wal_checkpoint(PASSIVE)") as cursor:
                    row = await cursor.fetchone()
                if row is None:
                    raise sqlite3.OperationalError("PRAGMA wal_checkpoint(PASSIVE) returned no row")
            except Exception as error:
                now = time.monotonic()
                if (
                    self._last_failure_warn_monotonic is None
                    or now - self._last_failure_warn_monotonic >= self._warn_interval
                ):
                    self._last_failure_warn_monotonic = now
                    log.warning("background WAL checkpoint failed: %s", error, exc_info=True)
                continue

            busy = int(row[0])
            log_frames = int(row[1])
            checkpointed_frames = int(row[2])
            uncheckpointed = log_frames - checkpointed_frames
            if uncheckpointed >= self._warn_wal_frames:
                now = time.monotonic()
                if self._last_warn_monotonic is None or now - self._last_warn_monotonic >= self._warn_interval:
                    self._last_warn_monotonic = now
                    log.warning(
                        "background WAL checkpoint backlog: busy=%s log_frames=%s "
                        "checkpointed_frames=%s uncheckpointed=%s",
                        busy,
                        log_frames,
                        checkpointed_frames,
                        uncheckpointed,
                    )

    async def close(self) -> None:
        self._closed = True
        self._commit_event.set()
        cancelled: asyncio.CancelledError | None = None
        while not self._task.done():
            try:
                await asyncio.shield(self._task)
            except asyncio.CancelledError as exc:
                cancelled = exc
        if cancelled is not None:
            raise cancelled
