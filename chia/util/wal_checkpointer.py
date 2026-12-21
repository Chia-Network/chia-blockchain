from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import TextIO

import aiosqlite

from chia.util.task_referencer import create_referenced_task

log = logging.getLogger(__name__)

DEFAULT_WAL_AUTOCHECKPOINT = 1000
DEFAULT_PERIODIC_INTERVAL_S = 30.0
DEFAULT_ERROR_BACKOFF_S = 1.0
DEFAULT_MAX_CONSECUTIVE_ERRORS = 3
DEFAULT_WARN_WAL_FRAMES = 32768
DEFAULT_MAX_WAL_FRAMES = 65536
DEFAULT_MAX_BACKLOG_STRIKES = 3


class WalCheckpointer:
    def __init__(
        self,
        connection: aiosqlite.Connection,
        *,
        periodic_interval: float = DEFAULT_PERIODIC_INTERVAL_S,
        error_backoff: float = DEFAULT_ERROR_BACKOFF_S,
        max_consecutive_errors: int = DEFAULT_MAX_CONSECUTIVE_ERRORS,
        warn_wal_frames: int = DEFAULT_WARN_WAL_FRAMES,
        max_wal_frames: int = DEFAULT_MAX_WAL_FRAMES,
        max_backlog_strikes: int = DEFAULT_MAX_BACKLOG_STRIKES,
    ) -> None:
        self._connection = connection
        self._periodic_interval = periodic_interval
        self._error_backoff = error_backoff
        self._max_consecutive_errors = max_consecutive_errors
        self._warn_wal_frames = warn_wal_frames
        self._max_wal_frames = max_wal_frames
        self._max_backlog_strikes = max_backlog_strikes
        self._task: asyncio.Task[None] | None = None
        self._commit_event = asyncio.Event()
        self._close_event = asyncio.Event()
        self._closed = False
        self._connection_closed = False
        self._degraded = False
        self._uncheckpointed_commits = 0
        self._checkpoints_completed = 0
        self._consecutive_errors = 0
        self._backlog_strikes = 0

    @property
    def degraded(self) -> bool:
        return self._degraded

    @property
    def checkpoints_completed(self) -> int:
        return self._checkpoints_completed

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def connection_closed(self) -> bool:
        return self._connection_closed

    @property
    def task(self) -> asyncio.Task[None] | None:
        return self._task

    @property
    def uncheckpointed_commits(self) -> int:
        return self._uncheckpointed_commits

    @property
    def consecutive_errors(self) -> int:
        return self._consecutive_errors

    @property
    def backlog_strikes(self) -> int:
        return self._backlog_strikes

    @classmethod
    async def create(
        cls,
        database: str | Path,
        *,
        log_file: TextIO | None = None,
        periodic_interval: float = DEFAULT_PERIODIC_INTERVAL_S,
        error_backoff: float = DEFAULT_ERROR_BACKOFF_S,
        max_consecutive_errors: int = DEFAULT_MAX_CONSECUTIVE_ERRORS,
        warn_wal_frames: int = DEFAULT_WARN_WAL_FRAMES,
        max_wal_frames: int = DEFAULT_MAX_WAL_FRAMES,
        max_backlog_strikes: int = DEFAULT_MAX_BACKLOG_STRIKES,
    ) -> WalCheckpointer:
        from chia.util.db_wrapper import _create_connection, _suppress_task_cancellation

        connection = await _create_connection(database=database, log_file=log_file, name="wal-checkpoint")
        try:
            checkpointer = cls(
                connection,
                periodic_interval=periodic_interval,
                error_backoff=error_backoff,
                max_consecutive_errors=max_consecutive_errors,
                warn_wal_frames=warn_wal_frames,
                max_wal_frames=max_wal_frames,
                max_backlog_strikes=max_backlog_strikes,
            )
            checkpointer._task = create_referenced_task(checkpointer._run(), name="wal-checkpointer")
            checkpointer._task.add_done_callback(checkpointer._on_task_done)
        except BaseException:
            with _suppress_task_cancellation(), contextlib.suppress(sqlite3.Error, OSError):
                await connection.close()
            raise
        return checkpointer

    @classmethod
    @contextlib.asynccontextmanager
    async def managed(
        cls,
        database: str | Path,
        *,
        log_file: TextIO | None = None,
        periodic_interval: float = DEFAULT_PERIODIC_INTERVAL_S,
        error_backoff: float = DEFAULT_ERROR_BACKOFF_S,
        max_consecutive_errors: int = DEFAULT_MAX_CONSECUTIVE_ERRORS,
        warn_wal_frames: int = DEFAULT_WARN_WAL_FRAMES,
        max_wal_frames: int = DEFAULT_MAX_WAL_FRAMES,
        max_backlog_strikes: int = DEFAULT_MAX_BACKLOG_STRIKES,
    ) -> AsyncGenerator[WalCheckpointer, None]:
        checkpointer = await cls.create(
            database,
            log_file=log_file,
            periodic_interval=periodic_interval,
            error_backoff=error_backoff,
            max_consecutive_errors=max_consecutive_errors,
            warn_wal_frames=warn_wal_frames,
            max_wal_frames=max_wal_frames,
            max_backlog_strikes=max_backlog_strikes,
        )
        try:
            yield checkpointer
        finally:
            await checkpointer.close()

    def _on_task_done(self, task: asyncio.Future[None]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            log.warning("background WAL checkpoint task exited unexpectedly: %s", error)

    def notify_commit(self) -> None:
        if not self._closed and not self._degraded:
            self._uncheckpointed_commits += 1
            self._commit_event.set()

    def needs_fallback(self) -> bool:
        if self._degraded:
            return True
        return not self._closed and (self._task is None or self._task.done())

    async def _run(self) -> None:
        while not self._closed and not self._degraded:
            try:
                await asyncio.wait_for(self._commit_event.wait(), timeout=self._periodic_interval)
            except TimeoutError:
                pass
            if self._closed:
                break

            self._commit_event.clear()
            observed_commits = self._uncheckpointed_commits
            try:
                await self._checkpoint_once()
            except (sqlite3.Error, OSError) as error:
                self._consecutive_errors += 1
                log.warning(
                    "background WAL checkpoint failed (%d/%d): %s",
                    self._consecutive_errors,
                    self._max_consecutive_errors,
                    error,
                )
                if self._consecutive_errors >= self._max_consecutive_errors:
                    self._degraded = True
                    log.warning(
                        "background WAL checkpointing is falling back to synchronous "
                        "wal_autocheckpoint after %d consecutive errors",
                        self._consecutive_errors,
                    )
                    break
                if self._error_backoff > 0:
                    try:
                        await asyncio.wait_for(self._close_event.wait(), timeout=self._error_backoff)
                    except TimeoutError:
                        pass
                if self._closed:
                    break
                self._commit_event.set()
                continue

            self._uncheckpointed_commits = max(0, self._uncheckpointed_commits - observed_commits)
            if self._degraded:
                break

    async def _checkpoint_once(self) -> None:
        async with self._connection.execute("PRAGMA wal_checkpoint(PASSIVE)") as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise sqlite3.OperationalError("PRAGMA wal_checkpoint(PASSIVE) returned no row")

        busy = int(row[0])
        log_frames = int(row[1])
        checkpointed_frames = int(row[2])

        self._consecutive_errors = 0
        self._checkpoints_completed += 1

        if log_frames >= self._warn_wal_frames:
            log.warning(
                "background WAL checkpoint backlog: busy=%s log_frames=%s checkpointed_frames=%s",
                busy,
                log_frames,
                checkpointed_frames,
            )

        uncheckpointed = max(0, log_frames - checkpointed_frames) if log_frames >= 0 and checkpointed_frames >= 0 else 0
        if log_frames >= self._max_wal_frames and uncheckpointed > 0:
            self._backlog_strikes += 1
            if self._backlog_strikes >= self._max_backlog_strikes:
                self._degraded = True
                log.warning(
                    "background WAL checkpointing is falling back to synchronous "
                    "wal_autocheckpoint after %d consecutive backlog strikes",
                    self._backlog_strikes,
                )
        else:
            self._backlog_strikes = 0

    async def close(self) -> None:
        from chia.util.db_wrapper import _await_shielded, _suppress_task_cancellation

        if self._closed and self._connection_closed:
            return
        self._closed = True
        self._close_event.set()
        self._commit_event.set()

        current = asyncio.current_task()
        already_unwinding = current is not None and current.cancelling() > 0
        cancelled = False
        with _suppress_task_cancellation():
            try:
                task = self._task
                if task is not None:
                    task_future, was_cancelled = await _await_shielded(task)
                    if was_cancelled:
                        cancelled = True
                    if not task_future.cancelled():
                        error = task_future.exception()
                        if error is not None:
                            log.warning("background WAL checkpoint task failed: %s", error)

                if not self._degraded and self._uncheckpointed_commits > 0:
                    checkpoint_future, was_cancelled = await _await_shielded(self._checkpoint_once())
                    if was_cancelled:
                        cancelled = True
                    if not checkpoint_future.cancelled():
                        try:
                            checkpoint_future.result()
                        except Exception as error:
                            log.warning("final WAL checkpoint failed: %s", error)
                        else:
                            self._uncheckpointed_commits = 0
            finally:
                if not self._connection_closed:
                    close_future, was_cancelled = await _await_shielded(self._connection.close())
                    if was_cancelled:
                        cancelled = True
                    if not close_future.cancelled():
                        close_error = close_future.exception()
                        if close_error is not None:
                            log.warning("failed to close WAL checkpoint connection: %s", close_error)
                    self._connection_closed = True
        if cancelled and not already_unwinding:
            raise asyncio.CancelledError
