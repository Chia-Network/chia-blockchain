from __future__ import annotations

import asyncio
import logging
import sqlite3
from pathlib import Path
from typing import Any, Self, cast

import aiosqlite
import pytest

from chia._tests.util.time_out_assert import time_out_assert
from chia.full_node.coin_store import CoinStore
from chia.full_node.sqlite_stores import sqlite_node_stores
from chia.util.db_wrapper import DBWrapper2, generate_in_memory_db_uri, is_plain_database_file
from chia.util.task_referencer import create_referenced_task
from chia.util.wal_checkpointer import DEFAULT_WAL_AUTOCHECKPOINT, WalCheckpointer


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


async def _assert_connection_closed(connection: aiosqlite.Connection) -> None:
    with pytest.raises((sqlite3.Error, ValueError, RuntimeError)):
        async with connection.execute("SELECT 1"):
            pass


class _FakeCursor:
    def __init__(self, row: tuple[int, int, int]) -> None:
        self._row = row

    async def fetchone(self) -> tuple[int, int, int]:
        return self._row

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return False


class _FakeConnection:
    def __init__(self, row: tuple[int, int, int]) -> None:
        self.row = row
        self.closed = False
        self.checkpoint_calls = 0

    def execute(self, sql: str) -> _FakeCursor:
        assert sql == "PRAGMA wal_checkpoint(PASSIVE)"
        self.checkpoint_calls += 1
        return _FakeCursor(self.row)

    async def close(self) -> None:
        self.closed = True


class _RaisingConnection:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0
        self.closed = False

    def execute(self, sql: str) -> _FakeCursor:
        self.calls += 1
        raise self.error

    async def close(self) -> None:
        self.closed = True


@pytest.mark.anyio
@pytest.mark.parametrize("cache_kib", [4096, 131072])
async def test_writer_cache_size_only_affects_writer(tmp_path: Path, cache_kib: int) -> None:
    db_path = tmp_path / f"cache-{cache_kib}.sqlite"
    async with DBWrapper2.managed(db_path, writer_cache_size_kib=cache_kib) as db_wrapper:
        assert await _pragma_int(db_wrapper._write_connection, "cache_size") == -cache_kib
        async with db_wrapper.reader_no_transaction() as reader:
            assert await _pragma_int(reader, "cache_size") == -2000


@pytest.mark.anyio
@pytest.mark.parametrize("invalid", [0, -1, -131072, True, False])
async def test_writer_cache_size_validation(tmp_path: Path, invalid: int) -> None:
    db_path = tmp_path / f"invalid-cache-{invalid}.sqlite"
    with pytest.raises(ValueError, match="writer_cache_size_kib must be a positive integer"):
        async with DBWrapper2.managed(db_path, writer_cache_size_kib=invalid):
            pass
    with pytest.raises(ValueError, match="writer_cache_size_kib must be a positive integer"):
        await DBWrapper2.create(db_path, writer_cache_size_kib=invalid)


@pytest.mark.anyio
@pytest.mark.parametrize("background", [True, False])
async def test_wal_autocheckpoint_managed_and_create(tmp_path: Path, background: bool) -> None:
    expected = 0 if background else DEFAULT_WAL_AUTOCHECKPOINT
    managed_path = tmp_path / f"managed-{background}.sqlite"
    async with DBWrapper2.managed(managed_path, wal_background_checkpoint=background) as db_wrapper:
        assert (db_wrapper._wal_checkpointer is not None) == background
        assert await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == expected

    created_path = tmp_path / f"created-{background}.sqlite"
    db_wrapper = await DBWrapper2.create(created_path, wal_background_checkpoint=background)
    try:
        assert (db_wrapper._wal_checkpointer is not None) == background
        assert await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == expected
    finally:
        await db_wrapper.close()


@pytest.mark.anyio
async def test_background_passive_checkpoint_processes_committed_frames(tmp_path: Path) -> None:
    db_path = tmp_path / "checkpoint.sqlite"
    async with DBWrapper2.managed(db_path, wal_background_checkpoint=True) as db_wrapper:
        checkpointer = db_wrapper._wal_checkpointer
        assert checkpointer is not None
        async with db_wrapper.writer() as writer:
            await writer.execute("CREATE TABLE payload(value BLOB)")
            for _ in range(128):
                await writer.execute("INSERT INTO payload VALUES (?)", (b"x" * 512,))

        await time_out_assert(5, lambda: checkpointer.checkpoints_completed >= 1)
        await time_out_assert(5, lambda: checkpointer.uncheckpointed_commits == 0)
        assert not checkpointer.degraded
        assert not checkpointer.needs_fallback()
        task = checkpointer.task
        assert task is not None
        assert not task.done()

        busy, log_frames, checkpointed_frames = await _pragma_row(
            db_wrapper._write_connection, "wal_checkpoint(PASSIVE)"
        )
        assert int(busy) == 0
        assert int(log_frames) == int(checkpointed_frames)


@pytest.mark.anyio
async def test_managed_clean_shutdown_closes_checkpointer(tmp_path: Path) -> None:
    db_path = tmp_path / "managed-close.sqlite"
    async with DBWrapper2.managed(db_path, wal_background_checkpoint=True) as db_wrapper:
        checkpointer = db_wrapper._wal_checkpointer
        assert checkpointer is not None
        task = checkpointer.task
        assert task is not None
        assert not task.done()
        async with db_wrapper.writer() as writer:
            await writer.execute("CREATE TABLE t(x)")

    assert checkpointer.closed
    assert checkpointer.connection_closed
    assert task.done()
    await _assert_connection_closed(checkpointer._connection)


@pytest.mark.anyio
async def test_create_close_closes_checkpointer_and_task(tmp_path: Path) -> None:
    db_path = tmp_path / "create-close.sqlite"
    db_wrapper = await DBWrapper2.create(db_path, wal_background_checkpoint=True)
    checkpointer = db_wrapper._wal_checkpointer
    assert checkpointer is not None
    task = checkpointer.task
    assert task is not None
    assert not task.done()
    async with db_wrapper.writer() as writer:
        await writer.execute("CREATE TABLE t(x)")
    await db_wrapper.close()

    assert checkpointer.closed
    assert checkpointer.connection_closed
    assert task.done()
    await _assert_connection_closed(checkpointer._connection)


@pytest.mark.anyio
async def test_managed_cancellation_closes_checkpointer(tmp_path: Path) -> None:
    db_path = tmp_path / "managed-cancel.sqlite"
    entered = asyncio.Event()
    checkpointer: WalCheckpointer | None = None

    async def use_db() -> None:
        nonlocal checkpointer
        async with DBWrapper2.managed(db_path, wal_background_checkpoint=True) as db_wrapper:
            checkpointer = db_wrapper._wal_checkpointer
            assert checkpointer is not None
            async with db_wrapper.writer() as writer:
                await writer.execute("CREATE TABLE t(x)")
            entered.set()
            await asyncio.Event().wait()

    task = create_referenced_task(use_db())
    await asyncio.wait_for(entered.wait(), timeout=5)
    assert checkpointer is not None
    checkpointer_task = checkpointer.task
    assert checkpointer_task is not None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert checkpointer.closed
    assert checkpointer.connection_closed
    assert checkpointer_task.done()
    await _assert_connection_closed(checkpointer._connection)


@pytest.mark.anyio
async def test_wal_checkpointer_close_cancellation_closes_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeConnection((0, 0, 0))
    checkpointer = WalCheckpointer(cast(aiosqlite.Connection, fake), periodic_interval=10.0)
    checkpointer._uncheckpointed_commits = 1
    checkpoint_started = asyncio.Event()
    release_checkpoint = asyncio.Event()

    async def slow_checkpoint() -> None:
        checkpoint_started.set()
        await release_checkpoint.wait()

    monkeypatch.setattr(checkpointer, "_checkpoint_once", slow_checkpoint)
    close_task = create_referenced_task(checkpointer.close())
    await asyncio.wait_for(checkpoint_started.wait(), timeout=5)
    close_task.cancel()
    release_checkpoint.set()
    with pytest.raises(asyncio.CancelledError):
        await close_task

    assert checkpointer.closed
    assert checkpointer.connection_closed
    assert fake.closed


@pytest.mark.anyio
async def test_dbwrapper_close_cancellation_finishes_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "close-cancel.sqlite"
    db_wrapper = await DBWrapper2.create(db_path, wal_background_checkpoint=True)
    checkpointer = db_wrapper._wal_checkpointer
    assert checkpointer is not None
    async with db_wrapper.writer() as writer:
        await writer.execute("CREATE TABLE t(x)")
        await writer.execute("INSERT INTO t VALUES (1)")
    checkpointer_task = checkpointer.task
    assert checkpointer_task is not None

    original_close = checkpointer.close
    close_started = asyncio.Event()
    release_close = asyncio.Event()

    async def slow_close() -> None:
        close_started.set()
        await release_close.wait()
        await original_close()

    monkeypatch.setattr(checkpointer, "close", slow_close)
    close_task = create_referenced_task(db_wrapper.close())
    await asyncio.wait_for(close_started.wait(), timeout=5)
    close_task.cancel()
    release_close.set()
    with pytest.raises(asyncio.CancelledError):
        await close_task

    assert checkpointer.closed
    assert checkpointer.connection_closed
    assert checkpointer_task.done()
    await _assert_connection_closed(checkpointer._connection)
    assert db_wrapper._num_read_connections == 0
    await _assert_connection_closed(db_wrapper._write_connection)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "exception",
    [pytest.param(sqlite3.OperationalError("boom")), pytest.param(OSError("boom"))],
)
async def test_repeated_checkpoint_errors_degrade(
    exception: Exception,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = _RaisingConnection(exception)
    checkpointer = WalCheckpointer(
        cast(aiosqlite.Connection, fake),
        periodic_interval=0.005,
        error_backoff=0.005,
        max_consecutive_errors=3,
        warn_wal_frames=1,
        max_wal_frames=1,
    )
    checkpointer._task = create_referenced_task(checkpointer._run(), name="test-wal-checkpointer")
    try:
        with caplog.at_level(logging.WARNING, logger="chia.util.wal_checkpointer"):
            checkpointer.notify_commit()
            await time_out_assert(5, lambda: checkpointer.degraded)
        assert checkpointer.needs_fallback()
        assert checkpointer.consecutive_errors == 3
        assert fake.calls == 3
        assert "falling back to synchronous wal_autocheckpoint" in caplog.text
    finally:
        await checkpointer.close()
    assert fake.closed


@pytest.mark.anyio
async def test_degraded_checkpointer_restores_synchronous_autocheckpoint_on_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_path = tmp_path / "degraded-write.sqlite"
    async with DBWrapper2.managed(db_path, wal_background_checkpoint=True) as db_wrapper:
        checkpointer = db_wrapper._wal_checkpointer
        assert checkpointer is not None
        checkpointer._periodic_interval = 0.005
        checkpointer._error_backoff = 0.005
        checkpointer._max_consecutive_errors = 3

        async def fail_checkpoint() -> None:
            raise sqlite3.OperationalError("checkpoint failed")

        monkeypatch.setattr(checkpointer, "_checkpoint_once", fail_checkpoint)
        with caplog.at_level(logging.WARNING, logger="chia.util.wal_checkpointer"):
            checkpointer.notify_commit()
            await time_out_assert(5, lambda: checkpointer.degraded)
        assert checkpointer.needs_fallback()
        assert checkpointer.task is not None and checkpointer.task.done()
        assert await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == 0

        with caplog.at_level(logging.WARNING, logger="chia.util.db_wrapper"):
            async with db_wrapper.writer() as writer:
                await writer.execute("CREATE TABLE t(x)")
        assert db_wrapper._wal_autocheckpoint_restored
        assert await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == DEFAULT_WAL_AUTOCHECKPOINT
        assert "restored synchronous wal_autocheckpoint" in caplog.text


@pytest.mark.anyio
async def test_unexpected_task_exit_triggers_fallback_on_next_write(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_path = tmp_path / "unexpected-exit.sqlite"
    async with DBWrapper2.managed(db_path, wal_background_checkpoint=True) as db_wrapper:
        checkpointer = db_wrapper._wal_checkpointer
        assert checkpointer is not None
        task = checkpointer.task
        assert task is not None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert checkpointer.needs_fallback()

        with caplog.at_level(logging.WARNING, logger="chia.util.db_wrapper"):
            async with db_wrapper.writer() as writer:
                await writer.execute("CREATE TABLE t(x)")
        assert db_wrapper._wal_autocheckpoint_restored
        assert await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == DEFAULT_WAL_AUTOCHECKPOINT


@pytest.mark.anyio
async def test_wal_backlog_strikes_degrade(caplog: pytest.LogCaptureFixture) -> None:
    fake = _FakeConnection((0, 100, 25))
    checkpointer = WalCheckpointer(
        cast(aiosqlite.Connection, fake),
        periodic_interval=0.005,
        error_backoff=0.005,
        warn_wal_frames=1,
        max_wal_frames=1,
        max_backlog_strikes=2,
    )
    checkpointer._task = create_referenced_task(checkpointer._run(), name="test-wal-checkpointer")
    try:
        with caplog.at_level(logging.WARNING, logger="chia.util.wal_checkpointer"):
            await time_out_assert(5, lambda: checkpointer.degraded)
        assert checkpointer.backlog_strikes == 2
        assert checkpointer.needs_fallback()
        assert fake.checkpoint_calls == 2
        assert "backlog strikes" in caplog.text
        assert "WAL checkpoint backlog" in caplog.text
    finally:
        await checkpointer.close()
    assert fake.closed


@pytest.mark.anyio
async def test_backlog_strikes_trigger_fallback_on_next_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "backlog-write.sqlite"
    async with DBWrapper2.managed(db_path, wal_background_checkpoint=True) as db_wrapper:
        checkpointer = db_wrapper._wal_checkpointer
        assert checkpointer is not None
        checkpointer._periodic_interval = 0.005
        checkpointer._max_wal_frames = 1
        checkpointer._max_backlog_strikes = 2

        async def backlogged_checkpoint() -> None:
            checkpointer._backlog_strikes += 1
            if checkpointer._backlog_strikes >= checkpointer._max_backlog_strikes:
                checkpointer._degraded = True

        monkeypatch.setattr(checkpointer, "_checkpoint_once", backlogged_checkpoint)
        checkpointer.notify_commit()
        await time_out_assert(5, lambda: checkpointer.degraded)
        assert checkpointer.needs_fallback()

        async with db_wrapper.writer() as writer:
            await writer.execute("CREATE TABLE t(x)")
        assert db_wrapper._wal_autocheckpoint_restored
        assert await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == DEFAULT_WAL_AUTOCHECKPOINT


@pytest.mark.anyio
@pytest.mark.parametrize("use_managed", [True, False])
@pytest.mark.parametrize(
    "exception",
    [pytest.param(sqlite3.OperationalError("cannot open")), pytest.param(OSError("cannot open"))],
)
async def test_startup_failure_falls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    use_managed: bool,
    exception: Exception,
) -> None:
    db_path = tmp_path / f"startup-failure-{use_managed}-{type(exception).__name__}.sqlite"

    async def broken_create(
        cls: type[WalCheckpointer],
        database: str | Path,
        **kwargs: Any,
    ) -> WalCheckpointer:
        raise exception

    monkeypatch.setattr(WalCheckpointer, "create", classmethod(broken_create))
    with caplog.at_level(logging.WARNING, logger="chia.util.db_wrapper"):
        if use_managed:
            async with DBWrapper2.managed(db_path, wal_background_checkpoint=True) as db_wrapper:
                assert db_wrapper._wal_checkpointer is None
                assert (
                    await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == DEFAULT_WAL_AUTOCHECKPOINT
                )
        else:
            db_wrapper = await DBWrapper2.create(db_path, wal_background_checkpoint=True)
            try:
                assert db_wrapper._wal_checkpointer is None
                assert (
                    await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == DEFAULT_WAL_AUTOCHECKPOINT
                )
            finally:
                await db_wrapper.close()
    assert "background WAL checkpointing unavailable" in caplog.text


@pytest.mark.anyio
async def test_in_memory_plain_disables_background_checkpoint(tmp_path: Path) -> None:
    assert is_plain_database_file(tmp_path / "db.sqlite")
    assert not is_plain_database_file(":memory:")
    assert not is_plain_database_file("")
    assert not is_plain_database_file("file:test?mode=memory")
    assert not is_plain_database_file(tmp_path / "db.sqlite", uri=True)

    async with DBWrapper2.managed(":memory:", reader_count=0, wal_background_checkpoint=True) as db_wrapper:
        assert db_wrapper._wal_checkpointer is None
        assert await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == DEFAULT_WAL_AUTOCHECKPOINT

    async with DBWrapper2.managed(
        generate_in_memory_db_uri(),
        uri=True,
        reader_count=0,
        wal_background_checkpoint=True,
    ) as db_wrapper:
        assert db_wrapper._wal_checkpointer is None
        assert await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == DEFAULT_WAL_AUTOCHECKPOINT


@pytest.mark.anyio
@pytest.mark.parametrize("journal_mode", ["DELETE", "TRUNCATE"])
async def test_non_wal_journal_modes_disable_background_checkpoint(
    tmp_path: Path,
    journal_mode: str,
) -> None:
    db_path = tmp_path / f"{journal_mode.lower()}.sqlite"
    async with DBWrapper2.managed(
        db_path,
        reader_count=1,
        journal_mode=journal_mode,
        wal_background_checkpoint=True,
    ) as db_wrapper:
        assert db_wrapper._wal_checkpointer is None
        assert await _pragma_str(db_wrapper._write_connection, "journal_mode") == journal_mode.lower()
        assert await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == DEFAULT_WAL_AUTOCHECKPOINT


@pytest.mark.anyio
async def test_sqlite_node_stores_writer_cache_and_background_checkpoint(tmp_path: Path) -> None:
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
        assert await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == 0
        assert db_wrapper._wal_checkpointer is not None
        async with db_wrapper.reader_no_transaction() as reader:
            assert await _pragma_int(reader, "cache_size") == -2000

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
        assert await _pragma_int(db_wrapper._write_connection, "cache_size") == -2000
        assert await _pragma_int(db_wrapper._write_connection, "wal_autocheckpoint") == DEFAULT_WAL_AUTOCHECKPOINT
        assert db_wrapper._wal_checkpointer is None
        async with db_wrapper.reader_no_transaction() as reader:
            assert await _pragma_int(reader, "cache_size") == -2000
