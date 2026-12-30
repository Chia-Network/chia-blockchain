from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sqlite3
import time
from pathlib import Path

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
        writer_lock: asyncio.Lock | None = None,
        db_path: str | Path | None = None,
    ) -> None:
        self._connection = connection
        self._wal_path = None if db_path is None else str(db_path) + "-wal"
        self._periodic_interval = periodic_interval
        self._warn_wal_frames = warn_wal_frames
        self._warn_interval = warn_interval
        self._writer_lock = writer_lock
        self._commit_event = asyncio.Event()
        self._closed = False
        self._last_warn_monotonic: float | None = None
        self._last_truncate_warn_monotonic: float | None = None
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
                busy = int(row[0])
                log_frames = int(row[1])
                checkpointed_frames = int(row[2])
                if busy == 0 and log_frames > 0 and checkpointed_frames == log_frames:
                    # Overwriting an un-truncated WAL with 4120-byte frames on 4096-byte
                    # filesystem blocks can trigger kernel read-modify-write on later commits.
                    await self._truncate_wal_if_writer_idle(log_frames)
            except Exception as error:
                now = time.monotonic()
                if (
                    self._last_failure_warn_monotonic is None
                    or now - self._last_failure_warn_monotonic >= self._warn_interval
                ):
                    self._last_failure_warn_monotonic = now
                    log.warning("background WAL checkpoint failed: %s", error, exc_info=True)
                continue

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

    def _writer_lock_busy(self) -> bool:
        assert self._writer_lock is not None
        if self._writer_lock.locked():
            return True
        # Lock.release() clears _locked and wakes a waiter before that waiter runs.
        # Until it resumes, acquire() would queue behind that waiter even though
        # locked() is False, so treat pending waiters as busy.
        waiters = getattr(self._writer_lock, "_waiters", None)
        return waiters is not None and any(not waiter.cancelled() for waiter in waiters)

    def _warn_truncate_not_deferred(self, log_frames: int) -> None:
        now = time.monotonic()
        if (
            self._last_truncate_warn_monotonic is not None
            and now - self._last_truncate_warn_monotonic < self._warn_interval
        ):
            return
        self._last_truncate_warn_monotonic = now
        log.warning(
            "background WAL truncate was not deferred because the WAL reached the frame limit: log_frames=%s limit=%s",
            log_frames,
            self._warn_wal_frames,
        )

    def _wal_file_reached_limit(self) -> bool:
        if self._wal_path is None:
            return False
        try:
            size = os.stat(self._wal_path).st_size
        except OSError:
            return False
        return size >= 32 + self._warn_wal_frames * (4096 + 24)

    async def _truncate_wal_if_writer_idle(self, log_frames: int = 0) -> None:
        # DBWrapper2.writer() starts a deferred SAVEPOINT. A transaction that reads
        # before writing can fail with SQLITE_BUSY or SQLITE_BUSY_SNAPSHOT if
        # TRUNCATE runs between its first read and write, so truncate only while
        # no writer holds the wrapper lock.
        #
        # PASSIVE only syncs the database file if no commit landed while it ran.
        # Otherwise TRUNCATE would have to write the new frames and do that whole
        # sync itself, with the writer lock held. The commit has already queued
        # another PASSIVE, which does both without the lock, so leave the truncate
        # to that pass unless the WAL has reached the frame limit, where continued
        # deferral would let the WAL grow without bound. After a WAL restart,
        # log_frames can be small while the physical file is large, so also check
        # the WAL file size. There must be no await between this check and taking
        # the lock.
        commit_during_checkpoint = self._commit_event.is_set()
        if commit_during_checkpoint and log_frames < self._warn_wal_frames and not self._wal_file_reached_limit():
            log.debug("background WAL truncate deferred: commit during checkpoint")
            return
        if self._writer_lock is None:
            if commit_during_checkpoint:
                self._warn_truncate_not_deferred(log_frames)
            await self._truncate_wal()
            return
        if self._writer_lock_busy():
            log.debug("background WAL truncate skipped: writer lock is held")
            return
        if commit_during_checkpoint:
            self._warn_truncate_not_deferred(log_frames)
        await self._writer_lock.acquire()
        try:
            await self._truncate_wal()
        finally:
            self._writer_lock.release()

    async def _truncate_wal(self) -> None:
        async with self._connection.execute("PRAGMA busy_timeout") as cursor:
            timeout_row = await cursor.fetchone()
        if timeout_row is None:
            raise sqlite3.OperationalError("PRAGMA busy_timeout returned no row")
        previous_busy_timeout = int(timeout_row[0])
        try:
            await (await self._connection.execute("PRAGMA busy_timeout = 0")).close()
            try:
                async with self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)") as cursor:
                    truncate_row = await cursor.fetchone()
            except sqlite3.OperationalError as error:
                message = str(error).lower()
                if "busy" not in message and "locked" not in message:
                    raise
                log.debug("background WAL truncate skipped: %s", error)
                return
            if truncate_row is None or int(truncate_row[0]) != 0:
                log.debug("background WAL truncate skipped: busy row=%s", truncate_row)
        finally:
            await (await self._connection.execute(f"PRAGMA busy_timeout = {previous_busy_timeout}")).close()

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
