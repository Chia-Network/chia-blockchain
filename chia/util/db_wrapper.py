from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import secrets
import sqlite3
from collections.abc import AsyncGenerator, Awaitable, Generator, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO, TypeVar, final

import aiosqlite
import anyio

from chia.util.wal_checkpointer import DEFAULT_WAL_AUTOCHECKPOINT, WalCheckpointer

if aiosqlite.sqlite_version_info < (3, 32, 0):
    SQLITE_MAX_VARIABLE_NUMBER = 900
else:
    SQLITE_MAX_VARIABLE_NUMBER = 32700

# integers in sqlite are limited by int64
SQLITE_INT_MAX = 2**63 - 1

log = logging.getLogger(__name__)

# Dedupes logging when the same sqlite3.Error bubbles through nested
# writer/reader contexts (e.g. savepoints): without this mark, each level's
# _log_sqlite_errors handler would call log.exception again.
_SQLITE_ERROR_LOGGED_ATTR = "_chia_sqlite_error_logged"


def _is_missing_savepoint_error(error: sqlite3.Error) -> bool:
    return isinstance(error, sqlite3.OperationalError) and bool(error.args) and "no such savepoint" in error.args[0]


def _log_sqlite_error(error: sqlite3.Error, where: str) -> None:
    # Expected when SAVEPOINT creation was cancelled before aiosqlite ran it:
    # except/finally still issue ROLLBACK TO / RELEASE, and SQLite reports
    # "no such savepoint" because the savepoint never existed. Not a DB fault;
    # the original exception (usually cancellation) is still raised.
    if _is_missing_savepoint_error(error):
        return
    if getattr(error, _SQLITE_ERROR_LOGGED_ATTR, False):
        return
    setattr(error, _SQLITE_ERROR_LOGGED_ATTR, True)
    log.error(
        "SQLite error during %s: %s (sqlite_errorcode=%s sqlite_errorname=%s)",
        where,
        error,
        getattr(error, "sqlite_errorcode", None),
        getattr(error, "sqlite_errorname", None),
        exc_info=error,
    )


@contextlib.asynccontextmanager
async def _log_sqlite_errors(where: str) -> AsyncGenerator[None, None]:
    try:
        yield
    except sqlite3.Error as error:
        _log_sqlite_error(error, where)
        raise


class DBWrapperError(Exception):
    pass


class ForeignKeyError(DBWrapperError):
    def __init__(self, violations: Iterable[aiosqlite.Row | tuple[str, object, str, object]]) -> None:
        self.violations: list[dict[str, object]] = []

        for violation in violations:
            if isinstance(violation, tuple):
                violation_dict = dict(zip(["table", "rowid", "parent", "fkid"], violation))
            else:
                violation_dict = dict(violation)
            self.violations.append(violation_dict)

        super().__init__(f"Found {len(self.violations)} FK violations: {self.violations}")


class NestedForeignKeyDelayedRequestError(DBWrapperError):
    def __init__(self) -> None:
        super().__init__("Unable to enable delayed foreign key enforcement in a nested request.")


class InternalError(DBWrapperError):
    pass


class PurposefulAbort(DBWrapperError):
    obj: object

    def __init__(self, obj: object) -> None:
        self.obj = obj


def generate_in_memory_db_uri() -> str:
    # We need to use shared cache as our DB wrapper uses different types of connections
    return f"file:db_{secrets.token_hex(16)}?mode=memory&cache=shared"


def is_plain_database_file(database: str | Path, *, uri: bool = False) -> bool:
    if uri:
        return False
    db_str = str(database)
    return db_str not in {"", ":memory:"} and not db_str.startswith("file:")


async def execute_fetchone(
    c: aiosqlite.Connection, sql: str, parameters: Iterable[Any] | None = None
) -> sqlite3.Row | None:
    rows = await c.execute_fetchall(sql, parameters)
    for row in rows:
        return row
    return None


async def _create_connection(
    database: str | Path,
    uri: bool = False,
    log_file: TextIO | None = None,
    name: str | None = None,
) -> aiosqlite.Connection:
    # To avoid https://github.com/python/cpython/issues/118172
    connection = await aiosqlite.connect(database=database, uri=uri, cached_statements=0)

    if log_file is not None:
        await connection.set_trace_callback(functools.partial(sql_trace_callback, file=log_file, name=name))

    return connection


@contextlib.asynccontextmanager
async def manage_connection(
    database: str | Path,
    uri: bool = False,
    log_file: TextIO | None = None,
    name: str | None = None,
) -> AsyncGenerator[aiosqlite.Connection, None]:
    connection: aiosqlite.Connection
    connection = await _create_connection(database=database, uri=uri, log_file=log_file, name=name)

    try:
        yield connection
    finally:
        with anyio.CancelScope(shield=True):
            await connection.close()


def _validate_writer_cache_size_kib(value: object) -> None:
    if value is None:
        return
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return
    raise ValueError("writer_cache_size_kib must be a positive integer")


async def _configure_writer_connection(
    write_connection: aiosqlite.Connection,
    *,
    journal_mode: str,
    synchronous: str | None,
    foreign_keys: bool,
    row_factory: type[aiosqlite.Row] | None,
    writer_cache_size_kib: int | None,
) -> str:
    _validate_writer_cache_size_kib(writer_cache_size_kib)

    async with write_connection.execute(f"PRAGMA journal_mode={journal_mode}") as cursor:
        row = await cursor.fetchone()
    if row is None:
        raise sqlite3.OperationalError("PRAGMA journal_mode returned no row")
    actual_journal_mode = str(row[0]).lower()

    if synchronous is not None:
        await (await write_connection.execute(f"PRAGMA synchronous={synchronous}")).close()

    await (await write_connection.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")).close()

    if writer_cache_size_kib is not None:
        await (await write_connection.execute(f"PRAGMA cache_size = -{writer_cache_size_kib}")).close()

    write_connection.row_factory = row_factory
    return actual_journal_mode


def sql_trace_callback(req: str, file: TextIO, name: str | None = None) -> None:
    timestamp = datetime.now().strftime("%H:%M:%S.%f")
    if name is not None:
        line = f"{timestamp} {name} {req}\n"
    else:
        line = f"{timestamp} {req}\n"
    file.write(line)


def get_host_parameter_limit() -> int:
    # NOTE: This does not account for dynamically adjusted limits since it makes a
    #       separate db and connection.  If aiosqlite adds support we should use it.
    with contextlib.closing(sqlite3.connect(":memory:")) as connection:
        limit_number = sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER
        host_parameter_limit = connection.getlimit(limit_number)
    return host_parameter_limit


@contextlib.contextmanager
def _suppress_task_cancellation() -> Generator[None, None, None]:
    """Suppress task cancellations for the duration of a critical await.

    Provides two layers of protection:

    1. ``anyio.CancelScope(shield=True)`` — prevents NEW ``task.cancel()``
       calls from anyio's cancellation delivery (e.g. scope timeouts, task
       group cancellation) during the await.
    2. ``task.uncancel()`` — clears any ALREADY-PENDING ``_must_cancel`` flag
       so the await is not immediately interrupted.  On exit, the flag is
       re-applied so cancellation fires at the next *unprotected* await point.

    The anyio shield alone is insufficient because its
    ``_restart_cancellation_in_parent()`` re-calls ``task.cancel()`` when
    each shield exits, re-arming ``_must_cancel`` before the next protected
    await can start.

    Neither layer protects against a direct ``task.cancel()`` call from code
    outside anyio's scope tree (e.g. ``ws_connection.cancel_tasks()``).
    Callers that need to handle that case should place the protected await
    inside a try/except/finally for cleanup.
    """
    task = asyncio.current_task()
    assert task is not None
    saved = 0
    while task.cancelling() > 0:
        task.uncancel()
        saved += 1
    with anyio.CancelScope(shield=True):
        try:
            yield
        finally:
            for _ in range(saved):
                task.cancel()


_T = TypeVar("_T")


async def _await_shielded(awaitable: Awaitable[_T]) -> tuple[asyncio.Future[_T], bool]:
    """Await an operation without letting the current task's cancellation cancel it.

    Returns the completed future and whether the current task was cancelled
    while waiting. Callers decide how to surface the future's outcome.
    """
    future = asyncio.ensure_future(awaitable)
    cancelled = False
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is None or current.cancelling() > 0:
                cancelled = True
        except Exception:
            if future.done():
                break
            raise
    return future, cancelled


async def _maybe_start_wal_checkpointer(
    *,
    database: str | Path,
    uri: bool,
    write_connection: aiosqlite.Connection,
    log_file: TextIO | None,
    actual_journal_mode: str,
    wal_background_checkpoint: bool,
) -> WalCheckpointer | None:
    if not (wal_background_checkpoint and actual_journal_mode == "wal" and is_plain_database_file(database, uri=uri)):
        return None
    checkpointer: WalCheckpointer | None = None
    try:
        checkpointer = await WalCheckpointer.create(database, log_file=log_file)
        await (await write_connection.execute("PRAGMA wal_autocheckpoint = 0")).close()
    except (sqlite3.Error, OSError) as error:
        if checkpointer is not None:
            await checkpointer.close()
        log.warning(
            "background WAL checkpointing unavailable, continuing with SQLite wal_autocheckpoint: %s",
            error,
        )
        return None
    return checkpointer


@final
@dataclass
class DBWrapper2:
    _write_connection: aiosqlite.Connection
    db_version: int = 1
    _log_file: TextIO | None = None
    host_parameter_limit: int = get_host_parameter_limit()
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _read_connections: asyncio.Queue[aiosqlite.Connection] = field(default_factory=asyncio.Queue)
    _num_read_connections: int = 0
    _in_use: dict[asyncio.Task[object], aiosqlite.Connection] = field(default_factory=dict)
    _current_writer: asyncio.Task[object] | None = None
    _savepoint_name: int = 0
    _wal_checkpointer: WalCheckpointer | None = None
    _wal_autocheckpoint_restored: bool = False

    async def add_connection(self, c: aiosqlite.Connection) -> None:
        # this guarantees that reader connections can only be used for reading
        assert c != self._write_connection
        await c.execute("pragma query_only")
        self._read_connections.put_nowait(c)
        self._num_read_connections += 1

    @classmethod
    @contextlib.asynccontextmanager
    async def managed(
        cls,
        database: str | Path,
        *,
        db_version: int = 1,
        uri: bool = False,
        reader_count: int = 4,
        log_path: Path | None = None,
        journal_mode: str = "WAL",
        synchronous: str | None = None,
        foreign_keys: bool | None = None,
        row_factory: type[aiosqlite.Row] | None = None,
        writer_cache_size_kib: int | None = None,
        wal_background_checkpoint: bool = False,
    ) -> AsyncGenerator[DBWrapper2, None]:
        if foreign_keys is None:
            foreign_keys = False

        async with contextlib.AsyncExitStack() as async_exit_stack:
            if log_path is None:
                log_file = None
            else:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_file = async_exit_stack.enter_context(log_path.open("a", encoding="utf-8"))

            write_connection = await async_exit_stack.enter_async_context(
                manage_connection(database=database, uri=uri, log_file=log_file, name="writer"),
            )
            actual_journal_mode = await _configure_writer_connection(
                write_connection,
                journal_mode=journal_mode,
                synchronous=synchronous,
                foreign_keys=foreign_keys,
                row_factory=row_factory,
                writer_cache_size_kib=writer_cache_size_kib,
            )

            self = cls(_write_connection=write_connection, db_version=db_version, _log_file=log_file)

            for index in range(reader_count):
                read_connection = await async_exit_stack.enter_async_context(
                    manage_connection(
                        database=database,
                        uri=uri,
                        log_file=log_file,
                        name=f"reader-{index}",
                    ),
                )
                read_connection.row_factory = row_factory
                await self.add_connection(c=read_connection)

            checkpointer = await _maybe_start_wal_checkpointer(
                database=database,
                uri=uri,
                write_connection=write_connection,
                log_file=log_file,
                actual_journal_mode=actual_journal_mode,
                wal_background_checkpoint=wal_background_checkpoint,
            )
            if checkpointer is not None:
                async_exit_stack.push_async_callback(checkpointer.close)
                self._wal_checkpointer = checkpointer

            try:
                yield self
            finally:
                with anyio.CancelScope(shield=True):
                    while self._num_read_connections > 0:
                        await self._read_connections.get()
                        self._num_read_connections -= 1

    @classmethod
    async def create(
        cls,
        database: str | Path,
        *,
        db_version: int = 1,
        uri: bool = False,
        reader_count: int = 4,
        log_path: Path | None = None,
        journal_mode: str = "WAL",
        synchronous: str | None = None,
        foreign_keys: bool = False,
        row_factory: type[aiosqlite.Row] | None = None,
        writer_cache_size_kib: int | None = None,
        wal_background_checkpoint: bool = False,
    ) -> DBWrapper2:
        # WARNING: please use .managed() instead
        if log_path is None:
            log_file = None
        else:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_file = log_path.open("a", encoding="utf-8")
        write_connection = await _create_connection(database=database, uri=uri, log_file=log_file, name="writer")
        self: DBWrapper2 | None = None
        try:
            actual_journal_mode = await _configure_writer_connection(
                write_connection,
                journal_mode=journal_mode,
                synchronous=synchronous,
                foreign_keys=foreign_keys,
                row_factory=row_factory,
                writer_cache_size_kib=writer_cache_size_kib,
            )

            self = cls(_write_connection=write_connection, db_version=db_version, _log_file=log_file)

            for index in range(reader_count):
                read_connection = await _create_connection(
                    database=database,
                    uri=uri,
                    log_file=log_file,
                    name=f"reader-{index}",
                )
                read_connection.row_factory = row_factory
                await self.add_connection(c=read_connection)

            checkpointer = await _maybe_start_wal_checkpointer(
                database=database,
                uri=uri,
                write_connection=write_connection,
                log_file=log_file,
                actual_journal_mode=actual_journal_mode,
                wal_background_checkpoint=wal_background_checkpoint,
            )
            if checkpointer is not None:
                self._wal_checkpointer = checkpointer
        except BaseException:
            if self is not None:
                await self.close()
            else:
                with _suppress_task_cancellation(), contextlib.suppress(sqlite3.Error, OSError):
                    await write_connection.close()
                if log_file is not None:
                    log_file.close()
            raise
        assert self is not None
        return self

    async def close(self) -> None:
        # WARNING: please use .managed() instead
        cancelled = False

        async def close_quietly(awaitable: Awaitable[object]) -> None:
            nonlocal cancelled
            try:
                future, was_cancelled = await _await_shielded(awaitable)
                if future.cancelled():
                    raise asyncio.CancelledError
                future.result()
            except (sqlite3.Error, OSError) as error:
                log.warning("failed to close SQLite resource: %s", error)
            else:
                if was_cancelled:
                    cancelled = True

        with _suppress_task_cancellation():
            try:
                checkpointer = self._wal_checkpointer
                if checkpointer is not None:
                    await close_quietly(checkpointer.close())
                while self._num_read_connections > 0:
                    reader_future, was_cancelled = await _await_shielded(self._read_connections.get())
                    if was_cancelled:
                        cancelled = True
                    reader = reader_future.result()
                    self._num_read_connections -= 1
                    await close_quietly(reader.close())
            finally:
                try:
                    await close_quietly(self._write_connection.close())
                finally:
                    if self._log_file is not None:
                        self._log_file.close()
        if cancelled:
            raise asyncio.CancelledError

    async def _ensure_wal_fallback(self) -> None:
        if (
            self._wal_checkpointer is not None
            and not self._wal_autocheckpoint_restored
            and self._wal_checkpointer.needs_fallback()
        ):
            await (
                await self._write_connection.execute(f"PRAGMA wal_autocheckpoint = {DEFAULT_WAL_AUTOCHECKPOINT}")
            ).close()
            self._wal_autocheckpoint_restored = True
            log.warning(
                "background WAL checkpointing degraded; restored synchronous wal_autocheckpoint = %d",
                DEFAULT_WAL_AUTOCHECKPOINT,
            )

    def _notify_wal_commit(self) -> None:
        if self._wal_checkpointer is not None and not self._wal_autocheckpoint_restored:
            self._wal_checkpointer.notify_commit()

    def _next_savepoint(self) -> str:
        name = f"s{self._savepoint_name}"
        self._savepoint_name += 1
        return name

    @contextlib.asynccontextmanager
    async def _savepoint_ctx(self) -> AsyncGenerator[None, None]:
        name = self._next_savepoint()
        # The SAVEPOINT creation is inside the try block to prevent orphan
        # SAVEPOINTs. An orphan SAVEPOINT (created but never released) causes
        # all subsequent SAVEPOINTs to nest inside it, making every RELEASE a
        # merge instead of a commit — trapping data in an uncommitted
        # transaction invisible to reader connections.
        #
        # aiosqlite queues SQL synchronously (put_nowait) before awaiting the
        # result, so the SAVEPOINT may be created on the background thread
        # even if our await is cancelled. The except/finally ensures we
        # ROLLBACK/RELEASE regardless.
        #
        # The SAVEPOINT creation itself is NOT shielded from cancellation —
        # protecting it would only delay the inevitable, since the caller's
        # writes after yield are unprotected and would be cancelled anyway.
        # The ROLLBACK/RELEASE cleanup IS protected (via
        # _suppress_task_cancellation) because it must complete to avoid
        # orphan savepoints even when _must_cancel is True.
        try:
            await self._write_connection.execute(f"SAVEPOINT {name}")
            async with _log_sqlite_errors("writer"):
                yield
        except BaseException as error:
            if isinstance(error, sqlite3.Error):
                _log_sqlite_error(error, "writer")
            try:
                with _suppress_task_cancellation():
                    await self._write_connection.execute(f"ROLLBACK TO {name}")
            except sqlite3.Error as rollback_error:
                # Ignore "no such savepoint" when the SAVEPOINT was never
                # created (e.g. CancelledError interrupted execute before
                # aiosqlite ran it). Propagate all other SQLite errors.
                if not _is_missing_savepoint_error(rollback_error):
                    _log_sqlite_error(rollback_error, "writer savepoint rollback")
                    raise
            raise
        finally:
            # rollback to a savepoint doesn't cancel the transaction, it
            # just rolls back the state. We need to cancel it regardless
            try:
                with _suppress_task_cancellation():
                    await self._write_connection.execute(f"RELEASE {name}")
            except sqlite3.Error as release_error:
                # Ignore "no such savepoint" when the SAVEPOINT was never
                # created. Propagate all other SQLite errors.
                if not _is_missing_savepoint_error(release_error):
                    _log_sqlite_error(release_error, "writer savepoint release")
                    raise

    @contextlib.asynccontextmanager
    async def writer(
        self,
        foreign_key_enforcement_enabled: bool | None = None,
    ) -> AsyncGenerator[aiosqlite.Connection, None]:
        """
        Initiates a new, possibly nested, transaction. If this task is already
        in a transaction, none of the changes made as part of this transaction
        will become visible to others until that top level transaction commits.
        If this transaction fails (by exiting the context manager with an
        exception) this transaction will be rolled back, but the next outer
        transaction is not necessarily cancelled. It would also need to exit
        with an exception to be cancelled.
        The sqlite features this relies on are SAVEPOINT, ROLLBACK TO and RELEASE.
        """
        task = asyncio.current_task()
        assert task is not None
        if self._current_writer == task:
            # we allow nesting writers within the same task
            if foreign_key_enforcement_enabled is not None:
                # NOTE: Technically this is complaining even if the requested state is
                #       already in place.  This could be adjusted to allow nesting
                #       when the existing and requested states agree.  In this case,
                #       probably skip the nested foreign key check when exiting since
                #       we don't have many foreign key errors and so it is likely ok
                #       to save the extra time checking twice.
                raise NestedForeignKeyDelayedRequestError
            async with self._savepoint_ctx():
                yield self._write_connection
            return

        async with self._lock:
            await self._ensure_wal_fallback()
            async with contextlib.AsyncExitStack() as exit_stack:
                if foreign_key_enforcement_enabled is not None:
                    await exit_stack.enter_async_context(
                        self._set_foreign_key_enforcement(enabled=foreign_key_enforcement_enabled),
                    )

                async with self._savepoint_ctx():
                    self._current_writer = task
                    try:
                        yield self._write_connection

                        if foreign_key_enforcement_enabled is not None and not foreign_key_enforcement_enabled:
                            await self._check_foreign_keys()
                    finally:
                        self._current_writer = None
                self._notify_wal_commit()

    @contextlib.asynccontextmanager
    async def _set_foreign_key_enforcement(self, enabled: bool) -> AsyncGenerator[None, None]:
        if self._current_writer is not None:
            raise InternalError("Unable to set foreign key enforcement state while a writer is held")

        async with self._write_connection.execute("PRAGMA foreign_keys") as cursor:
            result = await cursor.fetchone()
            if result is None:  # pragma: no cover
                raise InternalError("No results when querying for present foreign key enforcement state")
            [original_value] = result

        if original_value == enabled:
            yield
            return

        try:
            await self._write_connection.execute(f"PRAGMA foreign_keys={enabled}")
            yield
        finally:
            with anyio.CancelScope(shield=True):
                await self._write_connection.execute(f"PRAGMA foreign_keys={original_value}")

    async def _check_foreign_keys(self) -> None:
        async with self._write_connection.execute("PRAGMA foreign_key_check") as cursor:
            violations = list(await cursor.fetchall())

        if len(violations) > 0:
            raise ForeignKeyError(violations=violations)

    @contextlib.asynccontextmanager
    async def writer_maybe_transaction(self) -> AsyncGenerator[aiosqlite.Connection, None]:
        """
        Initiates a write to the database. If this task is already in a write
        transaction with the DB, this is a no-op. Any changes made to the
        database will be rolled up into the transaction we're already in. If the
        current task is not already in a transaction, one will be created and
        committed (or rolled back in the case of an exception).
        """
        task = asyncio.current_task()
        assert task is not None
        if self._current_writer == task:
            # just use the existing transaction
            yield self._write_connection
            return

        async with self._lock:
            await self._ensure_wal_fallback()
            async with self._savepoint_ctx():
                self._current_writer = task
                try:
                    yield self._write_connection
                finally:
                    self._current_writer = None
            self._notify_wal_commit()

    @contextlib.asynccontextmanager
    async def reader(self) -> AsyncGenerator[aiosqlite.Connection, None]:
        async with self.reader_no_transaction() as connection:
            if connection.in_transaction:
                yield connection
            else:
                await connection.execute("BEGIN DEFERRED;")
                try:
                    yield connection
                finally:
                    # close the transaction with a rollback instead of commit just in
                    # case any modifications were submitted through this reader
                    try:
                        await connection.rollback()
                    except sqlite3.Error as error:
                        _log_sqlite_error(error, "reader rollback")
                        raise

    @contextlib.asynccontextmanager
    async def reader_no_transaction(self) -> AsyncGenerator[aiosqlite.Connection, None]:
        # there should have been read connections added
        assert self._num_read_connections > 0

        # we can have multiple concurrent readers, just pick a connection from
        # the pool of readers. If they're all busy, we'll wait for one to free
        # up.
        task = asyncio.current_task()
        assert task is not None

        # if this task currently holds the write lock, use the same connection,
        # so it can read back updates it has made to its transaction, even
        # though it hasn't been committed yet
        if self._current_writer == task:
            # we allow nesting reading while also having a writer connection
            # open, within the same task
            async with _log_sqlite_errors("reader"):
                yield self._write_connection
            return

        if task in self._in_use:
            # Nested reader in the same task: the outermost reader logs.
            yield self._in_use[task]
        else:
            c = await self._read_connections.get()
            try:
                # record our connection in this dict to allow nested calls in
                # the same task to use the same connection
                self._in_use[task] = c
                async with _log_sqlite_errors("reader"):
                    yield c
            finally:
                del self._in_use[task]
                self._read_connections.put_nowait(c)
