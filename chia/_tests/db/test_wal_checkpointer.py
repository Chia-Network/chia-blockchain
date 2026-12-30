from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import struct
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any, TextIO, cast

import aiosqlite
import anyio
import pytest

import chia.util.db_wrapper as db_wrapper_module
from chia._tests.util.time_out_assert import time_out_assert
from chia.full_node.coin_store import CoinStore
from chia.full_node.sqlite_stores import sqlite_node_stores
from chia.util.db_wrapper import DBWrapper2, generate_in_memory_db_uri, is_plain_database_file
from chia.util.task_referencer import create_referenced_task
from chia.util.wal_checkpointer import BACKGROUND_WAL_AUTOCHECKPOINT, DEFAULT_WARN_WAL_FRAMES, WalCheckpointer


async def _pragma_row(connection: aiosqlite.Connection, pragma: str) -> tuple[Any, ...]:
    async with connection.execute(f"PRAGMA {pragma}") as cursor:
        row = await cursor.fetchone()
    assert row is not None
    return tuple(row)


async def _pragma_int(connection: aiosqlite.Connection, pragma: str) -> int:
    row = await _pragma_row(connection, pragma)
    return int(row[0])


async def _pragma_str(connection: aiosqlite.Connection, pragma: str) -> str:
    row = await _pragma_row(connection, pragma)
    return str(row[0]).lower()


async def _fresh_default_int(pragma: str) -> int:
    async with aiosqlite.connect(":memory:") as connection:
        return await _pragma_int(connection, pragma)


async def _assert_connection_closed(connection: aiosqlite.Connection) -> None:
    with pytest.raises((sqlite3.Error, ValueError, RuntimeError)):
        async with connection.execute("SELECT 1"):
            pass


async def _insert_payload(db_wrapper: DBWrapper2, rows: int, *, create_table: bool = False) -> None:
    async with db_wrapper.writer() as writer:
        if create_table:
            await writer.execute("CREATE TABLE IF NOT EXISTS payload(value BLOB)")
        for _ in range(rows):
            await writer.execute("INSERT INTO payload VALUES (?)", (b"x" * 1024,))


class _PausedResult:
    def __init__(self, inner: Any, started: asyncio.Event, release: asyncio.Event) -> None:
        self._inner = inner
        self._started = started
        self._release = release
        self._cursor: Any = None

    async def _resolve(self) -> Any:
        self._started.set()
        await self._release.wait()
        self._cursor = await self._inner
        return self._cursor

    def __await__(self) -> Any:
        return self._resolve().__await__()

    async def __aenter__(self) -> Any:
        return await self._resolve()

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        if self._cursor is not None:
            await self._cursor.close()
        return False


class _PausedConnection:
    def __init__(self, inner: aiosqlite.Connection) -> None:
        self._inner = inner
        self._paused = True
        self.checkpoint_started = asyncio.Event()
        self.checkpoint_release = asyncio.Event()

    def execute(self, sql: str, parameters: Iterable[Any] | None = None) -> Any:
        if self._paused and sql == "PRAGMA wal_checkpoint(PASSIVE)":
            self._paused = False
            return _PausedResult(
                self._inner.execute(sql, parameters),
                self.checkpoint_started,
                self.checkpoint_release,
            )
        return self._inner.execute(sql, parameters)


class _FlakyConnection:
    def __init__(self, inner: aiosqlite.Connection, failures: int) -> None:
        self._inner = inner
        self._remaining_failures = failures
        self.checkpoint_attempts = 0

    def execute(self, sql: str, parameters: Iterable[Any] | None = None) -> Any:
        if sql == "PRAGMA wal_checkpoint(PASSIVE)":
            self.checkpoint_attempts += 1
            if self._remaining_failures > 0:
                self._remaining_failures -= 1
                raise sqlite3.OperationalError("transient checkpoint failure")
        return self._inner.execute(sql, parameters)


class _CountingResult:
    def __init__(self, inner: Any, owner: _CountingConnection) -> None:
        self._inner = inner
        self._owner = owner

    async def __aenter__(self) -> Any:
        return await self._inner.__aenter__()

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        try:
            await self._inner.__aexit__(exc_type, exc, tb)
        finally:
            self._owner.completed_checkpoints += 1


class _CountingConnection:
    def __init__(self, inner: aiosqlite.Connection) -> None:
        self._inner = inner
        self.completed_checkpoints = 0

    def execute(self, sql: str, parameters: Iterable[Any] | None = None) -> Any:
        result = self._inner.execute(sql, parameters)
        if sql == "PRAGMA wal_checkpoint(PASSIVE)":
            return _CountingResult(result, self)
        return result


class _RecordingCursor:
    def __init__(self, cursor: Any, rows: list[Any]) -> None:
        self._cursor = cursor
        self._rows = rows

    async def fetchone(self) -> Any:
        row = await self._cursor.fetchone()
        self._rows.append(row)
        return row


class _RecordingResult:
    def __init__(self, inner: Any, rows: list[Any]) -> None:
        self._inner = inner
        self._rows = rows

    async def __aenter__(self) -> Any:
        return _RecordingCursor(await self._inner.__aenter__(), self._rows)

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return bool(await self._inner.__aexit__(exc_type, exc, tb))


class _LazyTruncateResult:
    def __init__(self, owner: _TruncateRecordingConnection) -> None:
        self._owner = owner
        self._result: Any = None

    async def __aenter__(self) -> Any:
        self._owner.truncate_attempts += 1
        self._owner.busy_timeouts_during_truncate.append(await _pragma_int(self._owner._connection, "busy_timeout"))
        if self._owner._writer_lock is not None:
            self._owner.writer_lock_locked_during_truncate.append(self._owner._writer_lock.locked())
        self._result = self._owner._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return _RecordingCursor(await self._result.__aenter__(), self._owner.truncate_rows)

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        assert self._result is not None
        return bool(await self._result.__aexit__(exc_type, exc, tb))


class _TruncateRecordingConnection:
    def __init__(self, inner: aiosqlite.Connection, writer_lock: asyncio.Lock | None = None) -> None:
        self._connection = inner
        self._writer_lock = writer_lock
        self.passive_rows: list[Any] = []
        self.truncate_rows: list[Any] = []
        self.truncate_attempts = 0
        self.busy_timeouts_during_truncate: list[int] = []
        self.writer_lock_locked_during_truncate: list[bool] = []

    def execute(self, sql: str, parameters: Iterable[Any] | None = None) -> Any:
        if sql == "PRAGMA wal_checkpoint(PASSIVE)":
            return _RecordingResult(self._connection.execute(sql, parameters), self.passive_rows)
        if sql == "PRAGMA wal_checkpoint(TRUNCATE)":
            return _LazyTruncateResult(self)
        return self._connection.execute(sql, parameters)


def _successful_truncations(recorder: _TruncateRecordingConnection) -> int:
    return sum(1 for row in recorder.truncate_rows if row is not None and int(row[0]) == 0)


async def _prepare_wal_connection(db_path: Path, busy_timeout: int) -> aiosqlite.Connection:
    connection = await aiosqlite.connect(db_path)
    await (await connection.execute("PRAGMA journal_mode=WAL")).close()
    await (await connection.execute(f"PRAGMA busy_timeout = {busy_timeout}")).close()
    await (await connection.execute("CREATE TABLE payload(value BLOB)")).close()
    await connection.execute("INSERT INTO payload VALUES (?)", (b"x" * 1024,))
    await connection.commit()
    return connection


def _record_wal_checkpoint_connections(monkeypatch: pytest.MonkeyPatch) -> list[aiosqlite.Connection]:
    recorded: list[aiosqlite.Connection] = []
    original_manage_connection = db_wrapper_module.manage_connection

    @contextlib.asynccontextmanager
    async def recording_manage_connection(
        database: str | Path,
        uri: bool = False,
        log_file: TextIO | None = None,
        name: str | None = None,
    ) -> AsyncGenerator[aiosqlite.Connection, None]:
        async with original_manage_connection(database=database, uri=uri, log_file=log_file, name=name) as connection:
            if name == "wal-checkpoint":
                recorded.append(connection)
            yield connection

    monkeypatch.setattr(db_wrapper_module, "manage_connection", recording_manage_connection)
    return recorded


class _BlockingCursor:
    async def close(self) -> None:
        pass


class _BlockingAwaitable:
    def __init__(self, event: asyncio.Event) -> None:
        self._event = event

    def __await__(self) -> Any:
        async def wait() -> _BlockingCursor:
            await self._event.wait()
            return _BlockingCursor()

        return wait().__await__()


@pytest.mark.anyio
@pytest.mark.parametrize("cache_kib", [4096, 131072])
async def test_writer_cache_size_only_affects_writer(tmp_path: Path, cache_kib: int) -> None:
    default_cache_size = await _fresh_default_int("cache_size")
    db_path = tmp_path / f"cache-{cache_kib}.sqlite"
    async with DBWrapper2.managed(db_path, writer_cache_size_kib=cache_kib) as db_wrapper:
        assert await _pragma_int(db_wrapper._write_connection, "cache_size") == -cache_kib
        async with db_wrapper.reader_no_transaction() as reader:
            assert await _pragma_int(reader, "cache_size") == default_cache_size


@pytest.mark.anyio
@pytest.mark.parametrize(
    "invalid",
    [
        pytest.param(0, id="zero"),
        pytest.param(-1, id="negative"),
        pytest.param(True, id="true"),
        pytest.param(False, id="false"),
    ],
)
async def test_writer_cache_size_validation(tmp_path: Path, invalid: int) -> None:
    db_path = tmp_path / f"invalid-cache-{invalid}.sqlite"
    with pytest.raises(ValueError, match="writer_cache_size_kib must be a positive integer"):
        async with DBWrapper2.managed(db_path, writer_cache_size_kib=invalid):
            pass


@pytest.mark.anyio
@pytest.mark.parametrize("background", [True, False])
async def test_writer_wal_autocheckpoint_backstop(tmp_path: Path, background: bool) -> None:
    default_autocheckpoint = await _fresh_default_int("wal_autocheckpoint")
    expected = BACKGROUND_WAL_AUTOCHECKPOINT if background else default_autocheckpoint

    managed_path = tmp_path / f"managed-{background}.sqlite"
    async with DBWrapper2.managed(managed_path, wal_background_checkpoint=background) as db_wrapper:
        assert (db_wrapper._wal_checkpointer is not None) == background
        assert await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == expected


@pytest.mark.anyio
async def test_checkpoint_connection_inherits_synchronous(tmp_path: Path) -> None:
    db_path = tmp_path / "synchronous.sqlite"
    async with DBWrapper2.managed(db_path, synchronous="OFF", wal_background_checkpoint=True) as db_wrapper:
        checkpointer = db_wrapper._wal_checkpointer
        assert checkpointer is not None
        assert await _pragma_int(db_wrapper._write_connection, "synchronous") == 0
        assert await _pragma_int(checkpointer._connection, "synchronous") == 0


@pytest.mark.anyio
async def test_background_passive_checkpoint_advances_wal(tmp_path: Path) -> None:
    db_path = tmp_path / "checkpoint.sqlite"
    async with DBWrapper2.managed(db_path, wal_background_checkpoint=True) as db_wrapper:
        checkpointer = db_wrapper._wal_checkpointer
        assert checkpointer is not None
        size_before_writes = db_path.stat().st_size
        await _insert_payload(db_wrapper, 256, create_table=True)
        assert Path(f"{db_path}-wal").stat().st_size > 0
        await time_out_assert(5, lambda: db_path.stat().st_size > size_before_writes)
        assert not checkpointer._task.done()


@pytest.mark.anyio
async def test_clean_passive_checkpoint_truncates_wal(tmp_path: Path) -> None:
    db_path = tmp_path / "truncate-clean.sqlite"
    busy_timeout = 4321
    connection = await _prepare_wal_connection(db_path, busy_timeout)
    try:
        wal_path = Path(f"{db_path}-wal")
        assert wal_path.stat().st_size > 0
        assert await _pragma_int(connection, "busy_timeout") == busy_timeout

        recorder = _TruncateRecordingConnection(connection)
        checkpointer = WalCheckpointer(cast(aiosqlite.Connection, recorder), periodic_interval=60.0)
        try:
            checkpointer.notify_commit()
            await time_out_assert(5, lambda: wal_path.stat().st_size == 0)
            await time_out_assert(5, lambda: len(recorder.truncate_rows) == 1)
            assert recorder.truncate_attempts == 1
            assert recorder.truncate_rows[0] is not None
            assert int(recorder.truncate_rows[0][0]) == 0
            assert recorder.busy_timeouts_during_truncate == [0]

            async def busy_timeout_restored() -> bool:
                return await _pragma_int(connection, "busy_timeout") == busy_timeout

            await time_out_assert(5, busy_timeout_restored)
            assert wal_path.stat().st_size == 0
        finally:
            await checkpointer.close()
    finally:
        await connection.close()


@pytest.mark.anyio
async def test_active_reader_causes_truncate_to_skip(tmp_path: Path) -> None:
    db_path = tmp_path / "truncate-busy.sqlite"
    busy_timeout = 4321
    connection = await _prepare_wal_connection(db_path, busy_timeout)
    reader = await aiosqlite.connect(db_path)
    try:
        wal_path = Path(f"{db_path}-wal")
        await (await reader.execute("BEGIN")).close()
        async with reader.execute("SELECT COUNT(*) FROM payload") as cursor:
            assert await cursor.fetchone() == (1,)
        size_before = wal_path.stat().st_size
        assert size_before > 0

        recorder = _TruncateRecordingConnection(connection)
        checkpointer = WalCheckpointer(cast(aiosqlite.Connection, recorder), periodic_interval=60.0)
        try:
            checkpointer.notify_commit()
            await time_out_assert(5, lambda: len(recorder.truncate_rows) == 1)
            assert len(recorder.passive_rows) == 1
            passive_row = recorder.passive_rows[0]
            assert passive_row is not None
            assert int(passive_row[0]) == 0
            assert int(passive_row[1]) > 0
            assert int(passive_row[2]) == int(passive_row[1])
            assert recorder.truncate_attempts == 1
            truncate_row = recorder.truncate_rows[0]
            assert truncate_row is not None
            assert int(truncate_row[0]) == 1
            assert recorder.busy_timeouts_during_truncate == [0]
            assert wal_path.stat().st_size == size_before

            async def busy_timeout_restored() -> bool:
                return await _pragma_int(connection, "busy_timeout") == busy_timeout

            await time_out_assert(5, busy_timeout_restored)
            assert wal_path.stat().st_size == size_before
        finally:
            await checkpointer.close()
    finally:
        await reader.close()
        await connection.close()


@pytest.mark.anyio
async def test_concurrent_read_then_write_writer_with_truncating_checkpointer(tmp_path: Path) -> None:
    db_path = tmp_path / "concurrent-writer.sqlite"
    async with aiosqlite.connect(db_path) as setup:
        await (await setup.execute("CREATE TABLE payload(value BLOB)")).close()
        await (await setup.execute("INSERT INTO payload VALUES (?)", (b"x" * 1024,))).close()
        await setup.commit()

    async with DBWrapper2.managed(
        db_path,
        reader_count=0,
        synchronous="OFF",
        wal_background_checkpoint=True,
    ) as db_wrapper:
        checkpointer = db_wrapper._wal_checkpointer
        assert checkpointer is not None
        recorder = _TruncateRecordingConnection(checkpointer._connection)
        checkpointer._connection = cast(aiosqlite.Connection, recorder)
        checkpointer._periodic_interval = 0.005

        busy_failures = 0
        completed_transactions = 0
        for iteration in range(32):
            try:
                async with db_wrapper.writer() as writer:
                    async with writer.execute("SELECT COUNT(*) FROM payload") as cursor:
                        row = await cursor.fetchone()
                    assert row is not None
                    await asyncio.sleep(0.004)
                    await (await writer.execute("INSERT INTO payload VALUES (?)", (b"y" * 1024,))).close()
                completed_transactions += 1
            except sqlite3.OperationalError as error:
                code = getattr(error, "sqlite_errorcode", None)
                if code in {5, 517} or "locked" in str(error).lower():
                    busy_failures += 1
                else:
                    raise

            if iteration % 4 == 3:
                target = _successful_truncations(recorder) + 1
                await time_out_assert(2, lambda: _successful_truncations(recorder) >= target)

        assert busy_failures == 0
        assert completed_transactions == 32
        assert _successful_truncations(recorder) > 0
        assert Path(f"{db_path}-wal").stat().st_size == 0


@pytest.mark.anyio
async def test_writer_lock_skips_truncate_and_later_checkpoint_truncates(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_path = tmp_path / "writer-lock-skip.sqlite"
    connection = await _prepare_wal_connection(db_path, 4321)
    writer_lock = asyncio.Lock()
    try:
        recorder = _TruncateRecordingConnection(connection)
        checkpointer = WalCheckpointer(
            cast(aiosqlite.Connection, recorder),
            periodic_interval=0.01,
            writer_lock=writer_lock,
        )
        await writer_lock.acquire()
        try:
            with caplog.at_level(logging.DEBUG, logger="chia.util.wal_checkpointer"):
                checkpointer.notify_commit()
                await time_out_assert(5, lambda: len(recorder.passive_rows) >= 2)
            assert recorder.truncate_attempts == 0
            assert "background WAL truncate skipped: writer lock is held" in caplog.text
            await asyncio.wait_for(checkpointer.close(), timeout=1)
            assert checkpointer._task.done()
        finally:
            writer_lock.release()

        next_checkpointer = WalCheckpointer(
            cast(aiosqlite.Connection, recorder),
            periodic_interval=0.01,
            writer_lock=writer_lock,
        )
        try:
            recorder.passive_rows.clear()
            recorder.truncate_rows.clear()
            recorder.truncate_attempts = 0
            next_checkpointer.notify_commit()
            await time_out_assert(5, lambda: _successful_truncations(recorder) == 1)
            assert Path(f"{db_path}-wal").stat().st_size == 0
        finally:
            await next_checkpointer.close()
    finally:
        await connection.close()


@pytest.mark.anyio
async def test_writer_lock_held_during_truncate(tmp_path: Path) -> None:
    db_path = tmp_path / "writer-lock-held.sqlite"
    async with DBWrapper2.managed(db_path, wal_background_checkpoint=True) as db_wrapper:
        checkpointer = db_wrapper._wal_checkpointer
        assert checkpointer is not None
        recorder = _TruncateRecordingConnection(checkpointer._connection, writer_lock=db_wrapper._lock)
        checkpointer._connection = cast(aiosqlite.Connection, recorder)

        await _insert_payload(db_wrapper, 1, create_table=True)
        await time_out_assert(5, lambda: _successful_truncations(recorder) == 1)
        assert recorder.writer_lock_locked_during_truncate == [True]
        await checkpointer.close()
        assert not db_wrapper._lock.locked()


@pytest.mark.anyio
async def test_truncate_skips_with_woken_waiter(tmp_path: Path) -> None:
    db_path = tmp_path / "woken-waiter.sqlite"
    connection = await _prepare_wal_connection(db_path, 4321)
    writer_lock = asyncio.Lock()
    waiter: asyncio.Task[None] | None = None
    checkpointer: WalCheckpointer | None = None
    try:
        recorder = _TruncateRecordingConnection(connection)
        checkpointer = WalCheckpointer(
            cast(aiosqlite.Connection, recorder),
            periodic_interval=60.0,
            writer_lock=writer_lock,
        )
        await writer_lock.acquire()
        waiter_started = asyncio.Event()

        async def acquire_writer_lock() -> None:
            waiter_started.set()
            await writer_lock.acquire()

        waiter = create_referenced_task(acquire_writer_lock())
        await asyncio.wait_for(waiter_started.wait(), timeout=5)
        writer_lock.release()
        assert not writer_lock.locked()
        waiters = list(getattr(writer_lock, "_waiters", ()))
        assert len(waiters) == 1
        assert not waiters[0].cancelled()

        async with asyncio.timeout(1):
            await checkpointer._truncate_wal_if_writer_idle()

        assert not writer_lock.locked()
        waiters = list(getattr(writer_lock, "_waiters", ()))
        assert len(waiters) == 1
        assert not waiters[0].cancelled()
        assert recorder.truncate_attempts == 0
        assert recorder.truncate_rows == []
    finally:
        if waiter is not None:
            if not waiter.done():
                waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await waiter
        if writer_lock.locked():
            writer_lock.release()
        if checkpointer is not None:
            await asyncio.wait_for(checkpointer.close(), timeout=1)
        await connection.close()


def _wal_index_frames(db_path: Path) -> tuple[int, int]:
    # WalIndexHdr.mxFrame and WalCkptInfo.nBackfill, in native byte order.
    # See "WAL-Index File Format" in the SQLite documentation.
    with Path(f"{db_path}-shm").open("rb", buffering=0) as file:
        header = file.read(100)
    return struct.unpack_from("=I", header, 16)[0], struct.unpack_from("=I", header, 96)[0]


class _HookedResult:
    def __init__(
        self,
        inner: Any,
        before: Callable[[], None],
        after: Callable[[], Awaitable[None]],
        after_exit: Callable[[], None] | None = None,
    ) -> None:
        self._inner = inner
        self._before = before
        self._after = after
        self._after_exit = after_exit

    async def __aenter__(self) -> Any:
        self._before()
        cursor = await self._inner.__aenter__()
        await self._after()
        return cursor

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        result = bool(await self._inner.__aexit__(exc_type, exc, tb))
        if self._after_exit is not None:
            self._after_exit()
        return result


class _CommitDuringPassiveConnection:
    """
    Makes commits land after PASSIVE took its snapshot of the WAL and before the
    checkpointer sees the result. Records the order of the checkpoints, and how
    many frames each TRUNCATE still has to write to the database.
    """

    def __init__(self, inner: aiosqlite.Connection, db_path: Path, commit: Callable[[], Awaitable[None]]) -> None:
        self._connection = inner
        self._db_path = db_path
        self._commit = commit
        self.commits_left = 0
        self.modes: list[str] = []
        self.truncate_backlogs: list[int] = []
        self.completed_passives = 0

    def execute(self, sql: str, parameters: Iterable[Any] | None = None) -> Any:
        result = self._connection.execute(sql, parameters)
        if sql == "PRAGMA wal_checkpoint(PASSIVE)":
            return _HookedResult(
                result,
                lambda: self.modes.append("PASSIVE"),
                self._after_passive,
                self._after_passive_exit,
            )
        if sql == "PRAGMA wal_checkpoint(TRUNCATE)":
            return _HookedResult(result, self._before_truncate, self._after_truncate)
        return result

    async def _after_passive(self) -> None:
        if self.commits_left > 0:
            self.commits_left -= 1
            await self._commit()

    def _after_passive_exit(self) -> None:
        self.completed_passives += 1

    def _before_truncate(self) -> None:
        self.modes.append("TRUNCATE")
        max_frame, backfilled = _wal_index_frames(self._db_path)
        self.truncate_backlogs.append(max_frame - backfilled)

    async def _after_truncate(self) -> None:
        pass


@pytest.mark.anyio
@pytest.mark.parametrize("commits", [1, 3])
async def test_commit_during_passive_defers_truncate(tmp_path: Path, commits: int) -> None:
    db_path = tmp_path / "commit-during-passive.sqlite"
    wal_path = Path(f"{db_path}-wal")
    async with DBWrapper2.managed(db_path, wal_background_checkpoint=True) as db_wrapper:
        checkpointer = db_wrapper._wal_checkpointer
        assert checkpointer is not None
        await _insert_payload(db_wrapper, 1, create_table=True)
        await time_out_assert(5, lambda: wal_path.stat().st_size == 0)

        async def commit() -> None:
            # would deadlock if PASSIVE ran with the writer lock held
            await asyncio.wait_for(_insert_payload(db_wrapper, 1), timeout=5)

        hooked = _CommitDuringPassiveConnection(checkpointer._connection, db_path, commit)
        hooked.commits_left = commits
        checkpointer._connection = cast(aiosqlite.Connection, hooked)

        await _insert_payload(db_wrapper, 64)
        await time_out_assert(5, lambda: "TRUNCATE" in hooked.modes and wal_path.stat().st_size == 0)
        await checkpointer.close()

        # each overtaken PASSIVE is followed by another one, not by TRUNCATE
        assert hooked.modes == ["PASSIVE"] * (commits + 1) + ["TRUNCATE"]
        # nothing was left for TRUNCATE to write or sync under the writer lock
        assert hooked.truncate_backlogs == [0]
        assert not db_wrapper._lock.locked()

        async with db_wrapper.reader_no_transaction() as reader:
            async with reader.execute("SELECT COUNT(*) FROM payload") as cursor:
                assert tuple(await cursor.fetchone() or ()) == (1 + 64 + commits,)


@pytest.mark.anyio
async def test_truncate_not_deferred_when_wal_reaches_limit(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert DEFAULT_WARN_WAL_FRAMES == 32768
    db_path = tmp_path / "truncate-limit.sqlite"
    wal_path = Path(f"{db_path}-wal")
    async with DBWrapper2.managed(db_path, wal_background_checkpoint=True) as db_wrapper:
        checkpointer = db_wrapper._wal_checkpointer
        assert checkpointer is not None
        assert checkpointer._warn_wal_frames == 32768
        await _insert_payload(db_wrapper, 1, create_table=True)
        await time_out_assert(5, lambda: wal_path.stat().st_size == 0)

        async def commit() -> None:
            await asyncio.wait_for(_insert_payload(db_wrapper, 1), timeout=5)

        hooked = _CommitDuringPassiveConnection(checkpointer._connection, db_path, commit)
        checkpointer._connection = cast(aiosqlite.Connection, hooked)
        warning_text = "background WAL truncate was not deferred because the WAL reached the frame limit"
        truncate_completions = 0
        original_truncate = checkpointer._truncate_wal_if_writer_idle

        async def count_truncate_completions(*args: Any, **kwargs: Any) -> None:
            nonlocal truncate_completions
            await original_truncate(*args, **kwargs)
            truncate_completions += 1

        setattr(checkpointer, "_truncate_wal_if_writer_idle", count_truncate_completions)

        with caplog.at_level(logging.WARNING, logger="chia.util.wal_checkpointer"):
            # Below the limit, a commit during PASSIVE still defers TRUNCATE.
            hooked.commits_left = 1
            truncate_target = truncate_completions + 1
            await _insert_payload(db_wrapper, 64)
            await time_out_assert(
                5,
                lambda: (
                    "TRUNCATE" in hooked.modes
                    and wal_path.stat().st_size == 0
                    and truncate_completions >= truncate_target
                    and not db_wrapper._lock.locked()
                ),
            )
            assert hooked.modes == ["PASSIVE", "PASSIVE", "TRUNCATE"]
            assert hooked.truncate_backlogs == [0]
            assert warning_text not in caplog.text

            # Reaching the limit overrides the deferral, and the warning is rate-limited.
            caplog.clear()
            checkpointer._warn_wal_frames = 1
            checkpointer._warn_interval = 3600.0
            for _ in range(2):
                hooked.modes.clear()
                hooked.truncate_backlogs.clear()
                hooked.commits_left = 1
                passive_target = hooked.completed_passives + 2
                truncate_target = truncate_completions + 1
                await _insert_payload(db_wrapper, 64)
                await time_out_assert(
                    5,
                    lambda: (
                        "TRUNCATE" in hooked.modes
                        and wal_path.stat().st_size == 0
                        and truncate_completions >= truncate_target
                        and hooked.completed_passives >= passive_target
                        and not db_wrapper._lock.locked()
                    ),
                )
                assert hooked.modes[:2] == ["PASSIVE", "TRUNCATE"], hooked.modes
                assert hooked.truncate_backlogs[0] > 0
            assert caplog.text.count(warning_text) == 1
            assert "log_frames=" in caplog.text
            assert "limit=1" in caplog.text
            assert not db_wrapper._lock.locked()

        await checkpointer.close()

        async with db_wrapper.reader_no_transaction() as reader:
            async with reader.execute("SELECT COUNT(*) FROM payload") as cursor:
                assert tuple(await cursor.fetchone() or ()) == (1 + 64 + 1 + 2 * (64 + 1),)


@pytest.mark.anyio
async def test_pinned_reader_incomplete_passive_skips_truncate(tmp_path: Path) -> None:
    db_path = tmp_path / "pinned-incomplete.sqlite"
    connection = await _prepare_wal_connection(db_path, 4321)
    reader = await aiosqlite.connect(db_path)
    try:
        await (await reader.execute("BEGIN")).close()
        async with reader.execute("SELECT COUNT(*) FROM payload") as cursor:
            assert await cursor.fetchone() == (1,)

        for _ in range(32):
            await (await connection.execute("INSERT INTO payload VALUES (?)", (b"y" * 1024,))).close()
        await connection.commit()

        recorder = _TruncateRecordingConnection(connection)
        checkpointer = WalCheckpointer(cast(aiosqlite.Connection, recorder), periodic_interval=0.01)
        try:
            checkpointer.notify_commit()
            await time_out_assert(5, lambda: len(recorder.passive_rows) >= 2)
            assert recorder.truncate_attempts == 0
            assert recorder.truncate_rows == []
            incomplete_rows = [row for row in recorder.passive_rows if row is not None and int(row[1]) > int(row[2])]
            assert incomplete_rows, recorder.passive_rows
        finally:
            await checkpointer.close()
    finally:
        await reader.close()
        await connection.close()


@pytest.mark.anyio
async def test_pinned_reader_snapshot_then_catch_up(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_path = tmp_path / "pinned.sqlite"
    async with DBWrapper2.managed(db_path, wal_background_checkpoint=True) as db_wrapper:
        checkpointer = db_wrapper._wal_checkpointer
        assert checkpointer is not None
        checkpointer._warn_wal_frames = 1
        checkpointer._warn_interval = 3600.0
        checkpointer._periodic_interval = 0.01
        counting = _CountingConnection(checkpointer._connection)
        checkpointer._connection = cast(aiosqlite.Connection, counting)

        await _insert_payload(db_wrapper, 1, create_table=True)

        async with db_wrapper.reader() as reader:
            async with reader.execute("SELECT COUNT(*) FROM payload") as cursor:
                assert await cursor.fetchone() is not None

            with caplog.at_level(logging.WARNING, logger="chia.util.wal_checkpointer"):
                await _insert_payload(db_wrapper, 256)
                await time_out_assert(5, lambda: "background WAL checkpoint backlog" in caplog.text)
                passes_at_warning = counting.completed_checkpoints
                await _insert_payload(db_wrapper, 1)
                await time_out_assert(5, lambda: counting.completed_checkpoints >= passes_at_warning + 3)
                assert caplog.text.count("background WAL checkpoint backlog") == 1

            size_while_pinned = db_path.stat().st_size
            assert not checkpointer._task.done()

        checkpointer.notify_commit()
        await time_out_assert(5, lambda: db_path.stat().st_size > size_while_pinned)
        assert not checkpointer._task.done()


@pytest.mark.anyio
async def test_transient_checkpoint_error_keeps_running(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_path = tmp_path / "transient-error.sqlite"
    async with DBWrapper2.managed(db_path, wal_background_checkpoint=True) as db_wrapper:
        checkpointer = db_wrapper._wal_checkpointer
        assert checkpointer is not None
        flaky = _FlakyConnection(checkpointer._connection, failures=1)
        checkpointer._connection = cast(aiosqlite.Connection, flaky)
        checkpointer._periodic_interval = 0.01

        with caplog.at_level(logging.WARNING, logger="chia.util.wal_checkpointer"):
            await _insert_payload(db_wrapper, 64, create_table=True)
            await time_out_assert(5, lambda: "background WAL checkpoint failed" in caplog.text)
            assert flaky.checkpoint_attempts >= 1
            assert not checkpointer._task.done()

            size_before_checkpoint = db_path.stat().st_size
            await _insert_payload(db_wrapper, 64)
            await time_out_assert(5, lambda: db_path.stat().st_size > size_before_checkpoint)
            assert flaky.checkpoint_attempts >= 2
            assert not checkpointer._task.done()


@pytest.mark.anyio
async def test_startup_cancellation_closes_checkpointer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "startup-cancel.sqlite"
    startup_reached = asyncio.Event()
    release_startup = asyncio.Event()
    original_execute = aiosqlite.Connection.execute

    def patched_execute(
        self: aiosqlite.Connection,
        sql: str,
        parameters: Iterable[Any] | None = None,
    ) -> Any:
        if sql.startswith("PRAGMA wal_autocheckpoint"):
            startup_reached.set()
            return _BlockingAwaitable(release_startup)
        return original_execute(self, sql, parameters)

    monkeypatch.setattr(aiosqlite.Connection, "execute", patched_execute)
    recorded_connections = _record_wal_checkpoint_connections(monkeypatch)

    created: list[WalCheckpointer] = []
    original_init = WalCheckpointer.__init__

    def recording_init(self: WalCheckpointer, *args: Any, **kwargs: Any) -> None:
        original_init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(WalCheckpointer, "__init__", recording_init)

    async def open_db() -> None:
        async with DBWrapper2.managed(db_path, wal_background_checkpoint=True):
            pass

    task = create_referenced_task(open_db())
    await asyncio.wait_for(startup_reached.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(recorded_connections) == 1
    await _assert_connection_closed(recorded_connections[0])
    for checkpointer in created:
        assert checkpointer._task.done()


@pytest.mark.anyio
async def test_anyio_cancel_scope_startup_cancellation_closes_checkpointer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "anyio-startup-cancel.sqlite"
    startup_reached = asyncio.Event()
    release_startup = asyncio.Event()
    original_execute = aiosqlite.Connection.execute

    def patched_execute(
        self: aiosqlite.Connection,
        sql: str,
        parameters: Iterable[Any] | None = None,
    ) -> Any:
        if sql.startswith("PRAGMA wal_autocheckpoint"):
            startup_reached.set()
            return _BlockingAwaitable(release_startup)
        return original_execute(self, sql, parameters)

    monkeypatch.setattr(aiosqlite.Connection, "execute", patched_execute)
    recorded_connections = _record_wal_checkpoint_connections(monkeypatch)

    created: list[WalCheckpointer] = []
    original_init = WalCheckpointer.__init__

    def recording_init(self: WalCheckpointer, *args: Any, **kwargs: Any) -> None:
        original_init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(WalCheckpointer, "__init__", recording_init)

    async def open_db() -> None:
        async with DBWrapper2.managed(db_path, wal_background_checkpoint=True):
            pass

    with anyio.CancelScope() as scope:
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(open_db)
            await asyncio.wait_for(startup_reached.wait(), timeout=5)
            scope.cancel()
            release_startup.set()

    assert scope.cancelled_caught
    assert len(recorded_connections) == 1
    await _assert_connection_closed(recorded_connections[0])
    for checkpointer in created:
        assert checkpointer._task.done()


@pytest.mark.anyio
async def test_close_cancellation_while_reader_checked_out(tmp_path: Path) -> None:
    db_path = tmp_path / "close-cancel-reader.sqlite"
    db_wrapper = await DBWrapper2.create(db_path, reader_count=1)
    try:
        async with db_wrapper.reader_no_transaction():
            close_task = create_referenced_task(db_wrapper.close())
            await time_out_assert(
                5,
                lambda: bool(getattr(db_wrapper._read_connections, "_getters", ())) or close_task.done(),
            )
            assert not close_task.done()
            close_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(close_task, timeout=2)
    finally:
        await db_wrapper.close()
    await _assert_connection_closed(db_wrapper._write_connection)


@pytest.mark.anyio
async def test_managed_clean_shutdown_closes_checkpointer(tmp_path: Path) -> None:
    db_path = tmp_path / "managed-close.sqlite"
    checkpointer: WalCheckpointer | None = None
    checkpoint_connection: aiosqlite.Connection | None = None
    reader_connection: aiosqlite.Connection | None = None
    writer_connection: aiosqlite.Connection | None = None
    async with DBWrapper2.managed(db_path, wal_background_checkpoint=True) as db_wrapper:
        checkpointer = db_wrapper._wal_checkpointer
        assert checkpointer is not None
        checkpoint_connection = checkpointer._connection
        writer_connection = db_wrapper._write_connection
        assert not checkpointer._task.done()
        await _insert_payload(db_wrapper, 1, create_table=True)
        async with db_wrapper.reader_no_transaction() as reader:
            reader_connection = reader

    assert checkpointer._task.done()
    assert checkpoint_connection is not None
    assert reader_connection is not None
    assert writer_connection is not None
    await _assert_connection_closed(checkpoint_connection)
    await _assert_connection_closed(reader_connection)
    await _assert_connection_closed(writer_connection)


@pytest.mark.anyio
async def test_managed_cancellation_closes_checkpointer(tmp_path: Path) -> None:
    db_path = tmp_path / "managed-cancel.sqlite"
    entered = asyncio.Event()
    checkpointer: WalCheckpointer | None = None
    reader_connection: aiosqlite.Connection | None = None
    writer_connection: aiosqlite.Connection | None = None

    async def use_db() -> None:
        nonlocal checkpointer, reader_connection, writer_connection
        async with DBWrapper2.managed(db_path, wal_background_checkpoint=True) as db_wrapper:
            checkpointer = db_wrapper._wal_checkpointer
            assert checkpointer is not None
            writer_connection = db_wrapper._write_connection
            await _insert_payload(db_wrapper, 1, create_table=True)
            async with db_wrapper.reader_no_transaction() as reader:
                reader_connection = reader
            entered.set()
            await asyncio.Event().wait()

    task = create_referenced_task(use_db())
    await asyncio.wait_for(entered.wait(), timeout=5)
    assert checkpointer is not None
    checkpoint_connection = checkpointer._connection
    checkpoint_task = checkpointer._task
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert checkpoint_task.done()
    assert reader_connection is not None
    assert writer_connection is not None
    await _assert_connection_closed(checkpoint_connection)
    await _assert_connection_closed(reader_connection)
    await _assert_connection_closed(writer_connection)


@pytest.mark.anyio
async def test_wal_checkpointer_close_cancellation_stops_task(tmp_path: Path) -> None:
    db_path = tmp_path / "close-cancel.sqlite"
    connection = await aiosqlite.connect(db_path)
    await (await connection.execute("PRAGMA journal_mode=WAL")).close()
    try:
        checkpointer = WalCheckpointer(connection, periodic_interval=60.0)
        paused = _PausedConnection(connection)
        checkpointer._connection = cast(aiosqlite.Connection, paused)
        checkpointer.notify_commit()
        await asyncio.wait_for(paused.checkpoint_started.wait(), timeout=5)
        close_task = create_referenced_task(checkpointer.close())
        await time_out_assert(5, lambda: checkpointer._closed)
        assert not close_task.done()
        close_task.cancel()
        paused.checkpoint_release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(close_task, timeout=5)
        assert checkpointer._task.done()
        assert await _pragma_int(connection, "synchronous") >= 0
    finally:
        await connection.close()


@pytest.mark.anyio
async def test_wal_checkpointer_close_cancellation_inside_cancel_scope(tmp_path: Path) -> None:
    db_path = tmp_path / "close-cancel-scope.sqlite"
    connection = await aiosqlite.connect(db_path)
    await (await connection.execute("PRAGMA journal_mode=WAL")).close()
    checkpointer = WalCheckpointer(connection, periodic_interval=60.0)
    paused = _PausedConnection(connection)
    checkpointer._connection = cast(aiosqlite.Connection, paused)

    async def release_checkpoint() -> None:
        try:
            await time_out_assert(5, lambda: checkpointer._closed)
        finally:
            paused.checkpoint_release.set()

    releaser = create_referenced_task(release_checkpoint())
    try:
        checkpointer.notify_commit()
        await asyncio.wait_for(paused.checkpoint_started.wait(), timeout=5)
        with anyio.CancelScope() as scope:
            scope.cancel()
            await checkpointer.close()
        assert scope.cancelled_caught
        assert checkpointer._task.done()
        assert checkpointer._closed
    finally:
        paused.checkpoint_release.set()
        try:
            if not releaser.done():
                releaser.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await releaser
        finally:
            await connection.close()
            if not checkpointer._closed:
                await checkpointer.close()


@pytest.mark.anyio
async def test_managed_raw_cancel_during_shutdown_drains_reader(tmp_path: Path) -> None:
    db_path = tmp_path / "managed-raw-cancel-reader.sqlite"
    wrapper: DBWrapper2 | None = None
    checkpointer: WalCheckpointer | None = None
    paused: _PausedConnection | None = None
    checkpoint_connection: aiosqlite.Connection | None = None
    reader_connection: aiosqlite.Connection | None = None
    writer_connection: aiosqlite.Connection | None = None
    ready = asyncio.Event()
    allow_exit = asyncio.Event()
    release_reader = asyncio.Event()
    reader_acquired = asyncio.Event()

    async def use_db() -> None:
        nonlocal wrapper, checkpointer, paused, checkpoint_connection, reader_connection, writer_connection
        async with DBWrapper2.managed(db_path, reader_count=1, wal_background_checkpoint=True) as db_wrapper:
            wrapper = db_wrapper
            checkpointer = db_wrapper._wal_checkpointer
            assert checkpointer is not None
            checkpoint_connection = checkpointer._connection
            writer_connection = db_wrapper._write_connection
            paused = _PausedConnection(checkpoint_connection)
            checkpointer._connection = cast(aiosqlite.Connection, paused)
            await _insert_payload(db_wrapper, 4, create_table=True)
            ready.set()
            await allow_exit.wait()

    async def hold_reader() -> None:
        nonlocal reader_connection
        assert wrapper is not None
        async with wrapper.reader_no_transaction() as reader:
            reader_connection = reader
            reader_acquired.set()
            await release_reader.wait()

    managed_task = create_referenced_task(use_db())
    try:
        await asyncio.wait_for(ready.wait(), timeout=5)
        assert wrapper is not None
        assert checkpointer is not None
        assert paused is not None
        reader_task = create_referenced_task(hold_reader())
        try:
            await asyncio.wait_for(reader_acquired.wait(), timeout=5)
            assert reader_connection is not None
            checkpointer.notify_commit()
            await asyncio.wait_for(paused.checkpoint_started.wait(), timeout=5)
            allow_exit.set()
            await time_out_assert(5, lambda: managed_task.done() or checkpointer._closed)
            assert not managed_task.done(), "managed task finished before the checkpoint was released"
            shielded_wait = getattr(managed_task, "_fut_waiter", None)
            managed_task.cancel()
            await time_out_assert(
                5,
                lambda: (
                    managed_task.done()
                    or (
                        managed_task.cancelling() > 0
                        and getattr(managed_task, "_fut_waiter", None) is not None
                        and getattr(managed_task, "_fut_waiter", None) is not shielded_wait
                    )
                ),
            )
            paused.checkpoint_release.set()
            await time_out_assert(
                5,
                lambda: managed_task.done() or bool(getattr(wrapper._read_connections, "_getters", ())),
            )
            assert not managed_task.done(), "managed task finished before the reader was drained"
            async with reader_connection.execute("SELECT 1") as cursor:
                assert await cursor.fetchone() == (1,)
        finally:
            release_reader.set()
            await reader_task
        with pytest.raises(asyncio.CancelledError):
            await managed_task
        assert checkpointer._task.done()
        assert checkpoint_connection is not None
        assert reader_connection is not None
        assert writer_connection is not None
        await _assert_connection_closed(checkpoint_connection)
        await _assert_connection_closed(reader_connection)
        await _assert_connection_closed(writer_connection)
    finally:
        allow_exit.set()
        release_reader.set()
        if paused is not None:
            paused.checkpoint_release.set()
        if not managed_task.done():
            managed_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await managed_task


@pytest.mark.anyio
async def test_repeated_checkpoint_failures_rate_limit_warning(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_path = tmp_path / "failure-rate-limit.sqlite"
    async with DBWrapper2.managed(db_path, wal_background_checkpoint=True) as db_wrapper:
        checkpointer = db_wrapper._wal_checkpointer
        assert checkpointer is not None
        flaky = _FlakyConnection(checkpointer._connection, failures=5)
        checkpointer._connection = cast(aiosqlite.Connection, flaky)
        checkpointer._periodic_interval = 0.01
        with caplog.at_level(logging.WARNING, logger="chia.util.wal_checkpointer"):
            await _insert_payload(db_wrapper, 64, create_table=True)
            await time_out_assert(5, lambda: flaky.checkpoint_attempts >= 5)
            assert flaky.checkpoint_attempts >= 5
            assert caplog.text.count("background WAL checkpoint failed") == 1
            assert not checkpointer._task.done()


@pytest.mark.anyio
async def test_in_memory_disables_background_checkpoint() -> None:
    assert is_plain_database_file(Path("db.sqlite"))
    assert not is_plain_database_file(":memory:")
    assert not is_plain_database_file("")
    assert not is_plain_database_file("file:test?mode=memory")
    assert not is_plain_database_file(Path("db.sqlite"), uri=True)

    default_autocheckpoint = await _fresh_default_int("wal_autocheckpoint")
    async with DBWrapper2.managed(":memory:", reader_count=0, wal_background_checkpoint=True) as db_wrapper:
        assert db_wrapper._wal_checkpointer is None
        assert await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == default_autocheckpoint

    async with DBWrapper2.managed(
        generate_in_memory_db_uri(),
        uri=True,
        reader_count=0,
        wal_background_checkpoint=True,
    ) as db_wrapper:
        assert db_wrapper._wal_checkpointer is None
        assert await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == default_autocheckpoint


@pytest.mark.anyio
@pytest.mark.parametrize("journal_mode", ["DELETE", "TRUNCATE"])
async def test_non_wal_journal_modes_disable_background_checkpoint(
    tmp_path: Path,
    journal_mode: str,
) -> None:
    default_autocheckpoint = await _fresh_default_int("wal_autocheckpoint")
    db_path = tmp_path / f"{journal_mode.lower()}.sqlite"
    async with DBWrapper2.managed(
        db_path,
        reader_count=1,
        journal_mode=journal_mode,
        wal_background_checkpoint=True,
    ) as db_wrapper:
        assert db_wrapper._wal_checkpointer is None
        assert await _pragma_str(db_wrapper._write_connection, "journal_mode") == journal_mode.lower()
        assert await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == default_autocheckpoint


@pytest.mark.anyio
async def test_sqlite_node_stores_integration(tmp_path: Path) -> None:
    default_cache_size = await _fresh_default_int("cache_size")
    default_autocheckpoint = await _fresh_default_int("wal_autocheckpoint")
    config: dict[str, Any] = {
        "database_path": str(tmp_path / "blockchain.sqlite"),
        "selected_network": "testnet11",
        "db_readers": 1,
        "db_warm_readers": 0,
    }
    async with sqlite_node_stores(config, tmp_path)() as stores:
        coin_store = stores.coin_store
        assert isinstance(coin_store, CoinStore)
        db_wrapper = coin_store.db_wrapper
        assert await _pragma_int(db_wrapper._write_connection, "cache_size") == -131072
        assert await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == BACKGROUND_WAL_AUTOCHECKPOINT
        assert db_wrapper._wal_checkpointer is not None
        async with db_wrapper.reader_no_transaction() as reader:
            assert await _pragma_int(reader, "cache_size") == default_cache_size

    disabled_config: dict[str, Any] = {
        **config,
        "database_path": str(tmp_path / "disabled.sqlite"),
        "db_writer_cache_size_kib": 0,
        "db_wal_background_checkpoint": False,
    }
    async with sqlite_node_stores(disabled_config, tmp_path)() as stores:
        coin_store = stores.coin_store
        assert isinstance(coin_store, CoinStore)
        db_wrapper = coin_store.db_wrapper
        assert await _pragma_int(db_wrapper._write_connection, "cache_size") == default_cache_size
        assert await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == default_autocheckpoint
        assert db_wrapper._wal_checkpointer is None
        async with db_wrapper.reader_no_transaction() as reader:
            assert await _pragma_int(reader, "cache_size") == default_cache_size


@pytest.mark.anyio
@pytest.mark.parametrize(
    "invalid",
    [
        pytest.param(-1, id="negative"),
        pytest.param(True, id="true"),
        pytest.param("invalid", id="string"),
    ],
)
async def test_sqlite_node_stores_invalid_writer_cache_size(tmp_path: Path, invalid: Any) -> None:
    config: dict[str, Any] = {
        "database_path": str(tmp_path / "invalid.sqlite"),
        "selected_network": "testnet11",
        "db_readers": 1,
        "db_warm_readers": 0,
        "db_writer_cache_size_kib": invalid,
    }
    with pytest.raises(ValueError, match="writer_cache_size_kib must be a positive integer"):
        async with sqlite_node_stores(config, tmp_path)():
            pass


class _WalRestartPassiveRecord:
    def __init__(self, row: tuple[Any, ...], wal_size: int, truncate_attempts: int) -> None:
        self.row = row
        self.wal_size = wal_size
        self.truncate_attempts = truncate_attempts


class _WalRestartCursor:
    def __init__(self, cursor: Any, owner: _WalRestartConnection) -> None:
        self._cursor = cursor
        self._owner = owner

    async def fetchone(self) -> Any:
        owner = self._owner
        row = await self._cursor.fetchone()
        owner.records.append(
            _WalRestartPassiveRecord(
                tuple(row) if row is not None else (),
                owner.wal_path.stat().st_size,
                len(owner.truncate_writer_lock_states),
            )
        )
        checkpoint_count = len(owner.records)
        if checkpoint_count >= owner.checkpoint_limit or owner.truncate_writer_lock_states:
            owner.done.set()
            await asyncio.Event().wait()
        if checkpoint_count == 1:
            # Keep the writer lock held while the first complete PASSIVE is handled.
            await owner.writer_lock.acquire()
        else:
            # Commit after PASSIVE took its snapshot and before its result is returned.
            await asyncio.wait_for(_insert_payload(owner.db_wrapper, 1), timeout=5)
            owner.commits += 1
        return row


class _WalRestartPassiveResult:
    def __init__(self, inner: Any, owner: _WalRestartConnection) -> None:
        self._inner = inner
        self._owner = owner
        self._cursor: Any = None

    async def __aenter__(self) -> _WalRestartCursor:
        await self._owner.gate.wait()
        self._cursor = await self._inner.__aenter__()
        return _WalRestartCursor(self._cursor, self._owner)

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return bool(await self._inner.__aexit__(exc_type, exc, tb))


class _WalRestartTruncateResult:
    def __init__(self, inner: Any, owner: _WalRestartConnection) -> None:
        self._inner = inner
        self._owner = owner

    async def __aenter__(self) -> Any:
        self._owner.truncate_writer_lock_states.append(self._owner.writer_lock.locked())
        return await self._inner.__aenter__()

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return bool(await self._inner.__aexit__(exc_type, exc, tb))


class _WalRestartConnection:
    def __init__(
        self,
        inner: aiosqlite.Connection,
        db_wrapper: DBWrapper2,
        wal_path: Path,
        checkpoint_limit: int,
        gate: asyncio.Event,
    ) -> None:
        self._inner = inner
        self.db_wrapper = db_wrapper
        self.wal_path = wal_path
        self.checkpoint_limit = checkpoint_limit
        self.gate = gate
        self.writer_lock = db_wrapper._lock
        self.records: list[_WalRestartPassiveRecord] = []
        self.truncate_writer_lock_states: list[bool] = []
        self.commits = 0
        self.done = asyncio.Event()

    def execute(self, sql: str, parameters: Iterable[Any] | None = None) -> Any:
        result = self._inner.execute(sql, parameters)
        if sql == "PRAGMA wal_checkpoint(PASSIVE)":
            return _WalRestartPassiveResult(result, self)
        if sql == "PRAGMA wal_checkpoint(TRUNCATE)":
            return _WalRestartTruncateResult(result, self)
        return result


@pytest.mark.anyio
async def test_truncate_after_wal_restart_when_file_reaches_limit(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_path = tmp_path / "wal-restart-limit.sqlite"
    wal_path = Path(f"{db_path}-wal")
    limit = 50
    checkpoint_limit = 10
    async with DBWrapper2.managed(db_path, wal_background_checkpoint=True) as db_wrapper:
        checkpointer = db_wrapper._wal_checkpointer
        assert checkpointer is not None
        await _insert_payload(db_wrapper, 1, create_table=True)
        await time_out_assert(5, lambda: wal_path.stat().st_size == 0)

        checkpointer._warn_wal_frames = limit
        checkpointer._warn_interval = 3600.0
        page_size = await _pragma_int(db_wrapper._write_connection, "page_size")
        frame_size = page_size + 24
        gate = asyncio.Event()
        original_connection = checkpointer._connection
        wrapper = _WalRestartConnection(original_connection, db_wrapper, wal_path, checkpoint_limit, gate)
        checkpointer._connection = cast(aiosqlite.Connection, wrapper)

        original_truncate = checkpointer._truncate_wal_if_writer_idle
        first_check_processed = asyncio.Event()

        async def record_first_truncate_check(*args: Any, **kwargs: Any) -> None:
            try:
                await original_truncate(*args, **kwargs)
            finally:
                first_check_processed.set()

        setattr(checkpointer, "_truncate_wal_if_writer_idle", record_first_truncate_check)
        warning_text = "background WAL truncate was not deferred because the WAL reached the frame limit"
        try:
            with caplog.at_level(logging.DEBUG, logger="chia.util.wal_checkpointer"):
                await _insert_payload(db_wrapper, 200)
                gate.set()
                await asyncio.wait_for(first_check_processed.wait(), timeout=5)
                assert len(wrapper.records) == 1
                first = wrapper.records[0]
                assert int(first.row[0]) == 0
                assert int(first.row[1]) > limit
                assert int(first.row[2]) == int(first.row[1])
                assert wrapper.truncate_writer_lock_states == []
                assert db_wrapper._lock.locked()
                assert "background WAL truncate skipped: writer lock is held" in caplog.text

                db_wrapper._lock.release()
                await _insert_payload(db_wrapper, 1)
                await asyncio.wait_for(wrapper.done.wait(), timeout=5)

                assert len(wrapper.records) > 1
                assert len(wrapper.records) <= checkpoint_limit
                for record in wrapper.records[1:]:
                    assert int(record.row[1]) < limit

                before_truncate = [record for record in wrapper.records if record.truncate_attempts == 0]
                assert before_truncate
                assert all(record.wal_size > limit * frame_size for record in before_truncate)

                assert wrapper.truncate_writer_lock_states
                assert all(wrapper.truncate_writer_lock_states)
                assert caplog.text.count(warning_text) == 1
                assert "log_frames=" in caplog.text
                assert f"limit={limit}" in caplog.text
                assert not db_wrapper._lock.locked()
        finally:
            gate.set()
            setattr(checkpointer, "_truncate_wal_if_writer_idle", original_truncate)
            if not checkpointer._task.done():
                checkpointer._task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await checkpointer._task
            if db_wrapper._lock.locked():
                db_wrapper._lock.release()
            checkpointer._connection = original_connection

        async with db_wrapper.reader_no_transaction() as reader:
            async with reader.execute("SELECT COUNT(*) FROM payload") as cursor:
                assert tuple(await cursor.fetchone() or ()) == (1 + 200 + 1 + wrapper.commits,)
