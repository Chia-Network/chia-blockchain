from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import aiosqlite
import pytest

# TODO: update after resolution in https://github.com/pytest-dev/pytest/issues/7469
from _pytest.fixtures import SubRequest

from chia._tests.util.db_connection import DBConnection, PathDBConnection
from chia._tests.util.misc import Marks, boolean_datacases, datacases
from chia.util.db_wrapper import (
    WARM_READER_CACHE_SIZE_KIB,
    DBWrapper2,
    ForeignKeyError,
    InternalError,
    NestedForeignKeyDelayedRequestError,
    generate_in_memory_db_uri,
    warm_reader_uri,
)
from chia.util.task_referencer import create_referenced_task

if TYPE_CHECKING:
    ConnectionContextManager = contextlib.AbstractAsyncContextManager[aiosqlite.core.Connection]
    GetReaderMethod = Callable[[DBWrapper2], Callable[[], ConnectionContextManager]]


class UniqueError(Exception):
    """Used to uniquely trigger the exception path out of the context managers."""


async def increment_counter(db_wrapper: DBWrapper2) -> None:
    async with db_wrapper.writer_maybe_transaction() as connection:
        async with connection.execute("SELECT value FROM counter") as cursor:
            row = await cursor.fetchone()

        assert row is not None
        [old_value] = row

        await asyncio.sleep(0)

        new_value = old_value + 1
        await connection.execute("UPDATE counter SET value = :value", {"value": new_value})


async def decrement_counter(db_wrapper: DBWrapper2) -> None:
    async with db_wrapper.writer_maybe_transaction() as connection:
        async with connection.execute("SELECT value FROM counter") as cursor:
            row = await cursor.fetchone()

        assert row is not None
        [old_value] = row

        await asyncio.sleep(0)

        new_value = old_value - 1
        await connection.execute("UPDATE counter SET value = :value", {"value": new_value})


async def sum_counter(db_wrapper: DBWrapper2, output: list[int]) -> None:
    async with db_wrapper.reader_no_transaction() as connection:
        async with connection.execute("SELECT value FROM counter") as cursor:
            row = await cursor.fetchone()

        assert row is not None
        [value] = row

        output.append(value)


async def setup_table(db: DBWrapper2) -> None:
    async with db.writer_maybe_transaction() as conn:
        await conn.execute("CREATE TABLE counter(value INTEGER NOT NULL)")
        await conn.execute("INSERT INTO counter(value) VALUES(0)")


async def get_value(cursor: aiosqlite.Cursor) -> int:
    row = await cursor.fetchone()
    assert row
    return int(row[0])


async def query_value(connection: aiosqlite.Connection) -> int:
    async with connection.execute("SELECT value FROM counter") as cursor:
        return await get_value(cursor=cursor)


def _get_reader_no_transaction_method(db_wrapper: DBWrapper2) -> Callable[[], ConnectionContextManager]:
    return db_wrapper.reader_no_transaction


def _get_regular_reader_method(db_wrapper: DBWrapper2) -> Callable[[], ConnectionContextManager]:
    return db_wrapper.reader


@pytest.fixture(
    name="get_reader_method",
    params=[
        pytest.param(_get_reader_no_transaction_method, id="reader_no_transaction"),
        pytest.param(_get_regular_reader_method, id="reader"),
    ],
)
def get_reader_method_fixture(request: SubRequest) -> Callable[[], ConnectionContextManager]:
    # https://github.com/pytest-dev/pytest/issues/8763
    return request.param  # type: ignore[no-any-return]


@pytest.mark.anyio
@pytest.mark.parametrize(
    argnames="acquire_outside",
    argvalues=[pytest.param(False, id="not acquired outside"), pytest.param(True, id="acquired outside")],
)
async def test_concurrent_writers(acquire_outside: bool, get_reader_method: GetReaderMethod) -> None:
    async with DBConnection(2) as db_wrapper:
        await setup_table(db_wrapper)

        concurrent_task_count = 200

        async with contextlib.AsyncExitStack() as exit_stack:
            if acquire_outside:
                await exit_stack.enter_async_context(db_wrapper.writer_maybe_transaction())

            tasks = []
            for index in range(concurrent_task_count):
                task = create_referenced_task(increment_counter(db_wrapper))
                tasks.append(task)

        await asyncio.wait_for(asyncio.gather(*tasks), timeout=None)

        async with get_reader_method(db_wrapper)() as connection:
            async with connection.execute("SELECT value FROM counter") as cursor:
                row = await cursor.fetchone()

            assert row is not None
            [value] = row

    assert value == concurrent_task_count


@pytest.mark.anyio
async def test_writers_nests() -> None:
    async with DBConnection(2) as db_wrapper:
        await setup_table(db_wrapper)
        async with db_wrapper.writer_maybe_transaction() as conn1:
            async with conn1.execute("SELECT value FROM counter") as cursor:
                value = await get_value(cursor)
            async with db_wrapper.writer_maybe_transaction() as conn2:
                assert conn1 == conn2
                value += 1
                await conn2.execute("UPDATE counter SET value = :value", {"value": value})
                async with db_wrapper.writer_maybe_transaction() as conn3:
                    assert conn1 == conn3
                    async with conn3.execute("SELECT value FROM counter") as cursor:
                        value = await get_value(cursor)

    assert value == 1


@pytest.mark.anyio
async def test_writer_journal_mode_wal() -> None:
    async with PathDBConnection(2) as db_wrapper:
        async with db_wrapper.writer() as connection:
            async with connection.execute("PRAGMA journal_mode") as cursor:
                result = await cursor.fetchone()
                assert result == ("wal",)


@pytest.mark.anyio
async def test_reader_journal_mode_wal() -> None:
    async with PathDBConnection(2) as db_wrapper:
        async with db_wrapper.reader_no_transaction() as connection:
            async with connection.execute("PRAGMA journal_mode") as cursor:
                result = await cursor.fetchone()
                assert result == ("wal",)


@pytest.mark.anyio
async def test_partial_failure() -> None:
    values = []
    async with DBConnection(2) as db_wrapper:
        await setup_table(db_wrapper)
        async with db_wrapper.writer() as conn1:
            await conn1.execute("UPDATE counter SET value = 42")
            async with conn1.execute("SELECT value FROM counter") as cursor:
                values.append(await get_value(cursor))
            try:
                async with db_wrapper.writer() as conn2:
                    await conn2.execute("UPDATE counter SET value = 1337")
                    async with conn1.execute("SELECT value FROM counter") as cursor:
                        values.append(await get_value(cursor))
                    # this simulates a failure, which will cause a rollback of the
                    # write we just made, back to 42
                    raise RuntimeError("failure within a sub-transaction")
            except RuntimeError:
                # we expect to get here
                values.append(1)
            async with conn1.execute("SELECT value FROM counter") as cursor:
                values.append(await get_value(cursor))

    # the write of 1337 failed, and was restored to 42
    assert values == [42, 1337, 1, 42]


@pytest.mark.anyio
async def test_readers_nests(get_reader_method: GetReaderMethod) -> None:
    async with DBConnection(2) as db_wrapper:
        await setup_table(db_wrapper)

        async with get_reader_method(db_wrapper)() as conn1:
            async with get_reader_method(db_wrapper)() as conn2:
                assert conn1 == conn2
                async with get_reader_method(db_wrapper)() as conn3:
                    assert conn1 == conn3
                    async with conn3.execute("SELECT value FROM counter") as cursor:
                        value = await get_value(cursor)

    assert value == 0


@pytest.mark.anyio
async def test_readers_nests_writer(get_reader_method: GetReaderMethod) -> None:
    async with DBConnection(2) as db_wrapper:
        await setup_table(db_wrapper)

        async with db_wrapper.writer_maybe_transaction() as conn1:
            async with get_reader_method(db_wrapper)() as conn2:
                assert conn1 == conn2
                async with db_wrapper.writer_maybe_transaction() as conn3:
                    assert conn1 == conn3
                    async with conn3.execute("SELECT value FROM counter") as cursor:
                        value = await get_value(cursor)

    assert value == 0


@pytest.mark.parametrize(
    argnames="transactioned",
    argvalues=[
        pytest.param(True, id="transaction"),
        pytest.param(False, id="no transaction"),
    ],
)
@pytest.mark.anyio
async def test_only_transactioned_reader_ignores_writer(transactioned: bool) -> None:
    writer_committed = asyncio.Event()
    reader_read = asyncio.Event()

    async def write() -> None:
        try:
            async with db_wrapper.writer() as writer:
                assert reader is not writer

                await writer.execute("UPDATE counter SET value = 1")
        finally:
            writer_committed.set()

        await reader_read.wait()

        assert await query_value(connection=writer) == 1

    async with PathDBConnection(2) as db_wrapper:
        get_reader = db_wrapper.reader if transactioned else db_wrapper.reader_no_transaction

        await setup_table(db_wrapper)

        async with get_reader() as reader:
            assert await query_value(connection=reader) == 0

            task = create_referenced_task(write())
            await writer_committed.wait()

            assert await query_value(connection=reader) == 0 if transactioned else 1
            reader_read.set()

        await task

        async with get_reader() as reader:
            assert await query_value(connection=reader) == 1


@pytest.mark.anyio
async def test_reader_nests_and_ends_transaction() -> None:
    async with DBConnection(2) as db_wrapper:
        async with db_wrapper.reader() as reader:
            assert reader.in_transaction

            async with db_wrapper.reader() as inner_reader:
                assert inner_reader is reader
                assert reader.in_transaction

            assert reader.in_transaction

        assert not reader.in_transaction


@pytest.mark.anyio
async def test_writer_in_reader_works() -> None:
    async with PathDBConnection(2) as db_wrapper:
        await setup_table(db_wrapper)

        async with db_wrapper.reader() as reader:
            async with db_wrapper.writer() as writer:
                assert writer is not reader
                await writer.execute("UPDATE counter SET value = 1")
                assert await query_value(connection=writer) == 1
                assert await query_value(connection=reader) == 0

            assert await query_value(connection=reader) == 0


@pytest.mark.anyio
async def test_reader_transaction_is_deferred() -> None:
    async with DBConnection(2) as db_wrapper:
        await setup_table(db_wrapper)

        async with db_wrapper.reader() as reader:
            async with db_wrapper.writer() as writer:
                assert writer is not reader
                await writer.execute("UPDATE counter SET value = 1")
                assert await query_value(connection=writer) == 1

            # The deferred transaction initiation results in the transaction starting
            # here and thus reading the written value.
            assert await query_value(connection=reader) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    argnames="acquire_outside",
    argvalues=[pytest.param(False, id="not acquired outside"), pytest.param(True, id="acquired outside")],
)
async def test_concurrent_readers(acquire_outside: bool, get_reader_method: GetReaderMethod) -> None:
    async with DBConnection(2) as db_wrapper:
        await setup_table(db_wrapper)

        async with db_wrapper.writer_maybe_transaction() as connection:
            await connection.execute("UPDATE counter SET value = 1")

        concurrent_task_count = 200

        async with contextlib.AsyncExitStack() as exit_stack:
            if acquire_outside:
                await exit_stack.enter_async_context(get_reader_method(db_wrapper)())

            tasks = []
            values: list[int] = []
            for index in range(concurrent_task_count):
                task = create_referenced_task(sum_counter(db_wrapper, values))
                tasks.append(task)

        await asyncio.wait_for(asyncio.gather(*tasks), timeout=None)

    assert values == [1] * concurrent_task_count


@pytest.mark.anyio
@pytest.mark.parametrize(
    argnames="acquire_outside",
    argvalues=[pytest.param(False, id="not acquired outside"), pytest.param(True, id="acquired outside")],
)
async def test_mixed_readers_writers(acquire_outside: bool, get_reader_method: GetReaderMethod) -> None:
    async with PathDBConnection(2) as db_wrapper:
        await setup_table(db_wrapper)

        async with db_wrapper.writer_maybe_transaction() as connection:
            await connection.execute("UPDATE counter SET value = 1")

        concurrent_task_count = 200

        async with contextlib.AsyncExitStack() as exit_stack:
            if acquire_outside:
                await exit_stack.enter_async_context(get_reader_method(db_wrapper)())

            tasks = []
            values: list[int] = []
            for index in range(concurrent_task_count):
                task = create_referenced_task(increment_counter(db_wrapper))
                tasks.append(task)
                task = create_referenced_task(decrement_counter(db_wrapper))
                tasks.append(task)
                task = create_referenced_task(sum_counter(db_wrapper, values))
                tasks.append(task)

        await asyncio.wait_for(asyncio.gather(*tasks), timeout=None)

        # we increment and decrement the counter an equal number of times. It should
        # end back at 1.
        async with get_reader_method(db_wrapper)() as connection:
            async with connection.execute("SELECT value FROM counter") as cursor:
                row = await cursor.fetchone()
                assert row is not None
                assert row[0] == 1

    # it's possible all increments or all decrements are run first
    assert len(values) == concurrent_task_count
    for v in values:
        assert v > -99
        assert v <= 100


@pytest.mark.parametrize(
    argnames=["manager_method", "expected"],
    argvalues=[
        [DBWrapper2.writer, True],
        [DBWrapper2.writer_maybe_transaction, True],
        [DBWrapper2.reader, True],
        [DBWrapper2.reader_no_transaction, False],
    ],
)
@pytest.mark.anyio
async def test_in_transaction_as_expected(
    manager_method: Callable[[DBWrapper2], ConnectionContextManager],
    expected: bool,
) -> None:
    async with DBConnection(2) as db_wrapper:
        await setup_table(db_wrapper)

        async with manager_method(db_wrapper) as connection:
            assert connection.in_transaction == expected


@pytest.mark.anyio
async def test_cancelled_reader_does_not_cancel_writer() -> None:
    async with DBConnection(2) as db_wrapper:
        await setup_table(db_wrapper)

        async with db_wrapper.writer() as writer:
            await writer.execute("UPDATE counter SET value = 1")

            with pytest.raises(UniqueError):
                async with db_wrapper.reader() as _:
                    raise UniqueError

            assert await query_value(connection=writer) == 1

        assert await query_value(connection=writer) == 1


@boolean_datacases(name="initial", false="initially disabled", true="initially enabled")
@boolean_datacases(name="forced", false="forced disabled", true="forced enabled")
@pytest.mark.anyio
async def test_foreign_key_pragma_controlled_by_writer(initial: bool, forced: bool) -> None:
    async with DBConnection(2, foreign_keys=initial) as db_wrapper:
        async with db_wrapper.writer(foreign_key_enforcement_enabled=forced) as writer:
            async with writer.execute("PRAGMA foreign_keys") as cursor:
                result = await cursor.fetchone()
                assert result is not None
                [actual] = result

    assert actual == (1 if forced else 0)


@pytest.mark.anyio
async def test_foreign_key_pragma_rolls_back_on_foreign_key_error() -> None:
    async with DBConnection(2, foreign_keys=True, row_factory=aiosqlite.Row) as db_wrapper:
        async with db_wrapper.writer() as writer:
            async with writer.execute(
                """
                CREATE TABLE people(
                    id INTEGER NOT NULL,
                    friend INTEGER,
                    PRIMARY KEY (id),
                    FOREIGN KEY (friend) REFERENCES people
                )
                """
            ):
                pass

            async with writer.execute(
                "INSERT INTO people(id, friend) VALUES (:id, :friend)",
                {"id": 1, "friend": None},
            ):
                pass

            async with writer.execute(
                "INSERT INTO people(id, friend) VALUES (:id, :friend)",
                {"id": 2, "friend": 1},
            ):
                pass

        # make sure the writer raises a foreign key error on exit
        with pytest.raises(ForeignKeyError):
            async with db_wrapper.writer(foreign_key_enforcement_enabled=False) as writer:
                async with writer.execute("DELETE FROM people WHERE id = 1"):
                    pass

                # make sure a foreign key error can be detected here
                with pytest.raises(ForeignKeyError):
                    await db_wrapper._check_foreign_keys()

        async with writer.execute("SELECT * FROM people WHERE id = 1") as cursor:
            [person] = await cursor.fetchall()

        # make sure the delete was rolled back
        assert dict(person) == {"id": 1, "friend": None}


@dataclass
class RowFactoryCase:
    id: str
    factory: type[aiosqlite.Row] | None
    marks: Marks = ()


row_factory_cases: list[RowFactoryCase] = [
    RowFactoryCase(id="default named tuple", factory=None),
    RowFactoryCase(id="aiosqlite row", factory=aiosqlite.Row),
]


@datacases(*row_factory_cases)
@pytest.mark.anyio
async def test_foreign_key_check_failure_error_message(case: RowFactoryCase) -> None:
    async with DBConnection(2, foreign_keys=True, row_factory=case.factory) as db_wrapper:
        async with db_wrapper.writer() as writer:
            async with writer.execute(
                """
                CREATE TABLE people(
                    id INTEGER NOT NULL,
                    friend INTEGER,
                    PRIMARY KEY (id),
                    FOREIGN KEY (friend) REFERENCES people
                )
                """
            ):
                pass

            async with writer.execute(
                "INSERT INTO people(id, friend) VALUES (:id, :friend)",
                {"id": 1, "friend": None},
            ):
                pass

            async with writer.execute(
                "INSERT INTO people(id, friend) VALUES (:id, :friend)",
                {"id": 2, "friend": 1},
            ):
                pass

        # make sure the writer raises a foreign key error on exit
        with pytest.raises(ForeignKeyError) as error:
            async with db_wrapper.writer(foreign_key_enforcement_enabled=False) as writer:
                async with writer.execute("DELETE FROM people WHERE id = 1"):
                    pass

        assert error.value.violations == [{"table": "people", "rowid": 2, "parent": "people", "fkid": 0}]


@pytest.mark.anyio
async def test_set_foreign_keys_fails_within_acquired_writer() -> None:
    async with DBConnection(2, foreign_keys=True) as db_wrapper:
        async with db_wrapper.writer():
            with pytest.raises(
                InternalError,
                match="Unable to set foreign key enforcement state while a writer is held",
            ):
                async with db_wrapper._set_foreign_key_enforcement(enabled=False):
                    pass  # pragma: no cover


@boolean_datacases(name="initial", false="initially disabled", true="initially enabled")
@pytest.mark.anyio
async def test_delayed_foreign_key_request_fails_when_nested(initial: bool) -> None:
    async with DBConnection(2, foreign_keys=initial) as db_wrapper:
        async with db_wrapper.writer():
            with pytest.raises(NestedForeignKeyDelayedRequestError):
                async with db_wrapper.writer(foreign_key_enforcement_enabled=True):
                    pass  # pragma: no cover


@dataclass
class SqliteErrorLogCase:
    id: str
    where: str
    nested: bool
    error_match: str
    setup_full_disk: bool
    marks: Marks = ()


sqlite_error_log_cases: list[SqliteErrorLogCase] = [
    SqliteErrorLogCase(
        id="writer",
        where="writer",
        nested=False,
        error_match="database or disk is full",
        setup_full_disk=True,
    ),
    SqliteErrorLogCase(
        id="nested writer",
        where="writer",
        nested=True,
        error_match="database or disk is full",
        setup_full_disk=True,
    ),
    SqliteErrorLogCase(
        id="reader",
        where="reader",
        nested=False,
        error_match="no such table",
        setup_full_disk=False,
    ),
]


@datacases(*sqlite_error_log_cases)
@pytest.mark.anyio
async def test_sqlite_error_is_logged_and_reraised(caplog: pytest.LogCaptureFixture, case: SqliteErrorLogCase) -> None:
    async with DBConnection(2) as db_wrapper:
        if case.setup_full_disk:
            async with db_wrapper.writer() as connection:
                await connection.execute("CREATE TABLE t(x BLOB)")
                await connection.execute("PRAGMA max_page_count=2")

        with caplog.at_level(logging.ERROR, logger="chia.util.db_wrapper"):
            with pytest.raises(sqlite3.OperationalError, match=case.error_match):
                if case.where == "reader":
                    async with db_wrapper.reader() as connection:
                        await connection.execute("SELECT * FROM missing_table")
                elif case.nested:
                    async with db_wrapper.writer():
                        async with db_wrapper.writer() as connection:
                            await connection.execute("INSERT INTO t VALUES (?)", (b"x" * 100_000,))
                else:
                    async with db_wrapper.writer() as connection:
                        await connection.execute("INSERT INTO t VALUES (?)", (b"x" * 100_000,))

        matching = [r for r in caplog.records if f"SQLite error during {case.where}" in r.message]
        assert len(matching) == 1
        assert matching[0].exc_info is not None


def test_missing_savepoint_is_not_logged_as_error(caplog: pytest.LogCaptureFixture) -> None:
    from chia.util.db_wrapper import _log_sqlite_error

    error = sqlite3.OperationalError("no such savepoint: s0")
    with caplog.at_level(logging.ERROR, logger="chia.util.db_wrapper"):
        _log_sqlite_error(error, "writer savepoint rollback")

    assert caplog.records == []


# "?" is not a legal filename character on Windows; test_warm_reader_uri covers it in the URI on all platforms
SPECIAL_DIRECTORY_NAME = "with space%20and #&=;" if sys.platform == "win32" else "with space%20and #?&=;"


@pytest.mark.anyio
@pytest.mark.parametrize("directory_name", ["plain", SPECIAL_DIRECTORY_NAME])
async def test_warm_readers(tmp_path: Path, directory_name: str) -> None:
    db_path = tmp_path / directory_name / "db.sqlite"
    db_path.parent.mkdir()
    async with DBWrapper2.managed(database=db_path, reader_count=2, warm_reader_count=3) as db_wrapper:
        async with db_wrapper.writer() as connection:
            await connection.execute("CREATE TABLE t(x INTEGER)")
            await connection.execute("INSERT INTO t VALUES (42)")

        assert db_wrapper.warm_reader_count == 3
        assert db_wrapper._num_read_connections == 2
        warm_connections = [await db_wrapper._warm_connections.get() for _ in range(3)]
        read_connections = [await db_wrapper._read_connections.get() for _ in range(2)]
        for connection in warm_connections:
            db_wrapper._warm_connections.put_nowait(connection)
        for connection in read_connections:
            db_wrapper._read_connections.put_nowait(connection)

        for connection in warm_connections:
            assert connection not in read_connections
            # sees the writer's (committed) data in the same file
            assert list(await connection.execute_fetchall("SELECT x FROM t")) == [(42,)]
            assert list(await connection.execute_fetchall("PRAGMA query_only")) == [(1,)]
            assert list(await connection.execute_fetchall("PRAGMA cache_size")) == [(-WARM_READER_CACHE_SIZE_KIB,)]
            # 2 = MEMORY
            assert list(await connection.execute_fetchall("PRAGMA temp_store")) == [(2,)]
            # read-only at the file level too, not just query_only
            await connection.execute("PRAGMA query_only = OFF")
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                await connection.execute("INSERT INTO t VALUES (1)")
            await connection.execute("PRAGMA query_only = ON")

        # the pools are independent: holding every warm reader doesn't block readers, and vice versa
        async with contextlib.AsyncExitStack() as stack:
            held_warm = [await stack.enter_async_context(db_wrapper.warm_reader()) for _ in range(3)]
            assert sorted(map(id, held_warm)) == sorted(map(id, warm_connections))
            async with db_wrapper.reader() as connection:
                assert connection not in warm_connections
        async with contextlib.AsyncExitStack() as stack:
            for _ in range(2):
                await stack.enter_async_context(db_wrapper.reader_no_transaction())
            async with db_wrapper.warm_reader() as connection:
                assert connection in warm_connections

    assert db_wrapper.warm_reader_count == 0
    for connection in warm_connections:
        assert not connection._running
        assert connection._connection is None


@pytest.mark.anyio
async def test_close_closes_warm_readers(tmp_path: Path) -> None:
    db_wrapper = await DBWrapper2.create(database=tmp_path / "db.sqlite", reader_count=1, warm_reader_count=2)
    warm_connections = [await db_wrapper._warm_connections.get() for _ in range(2)]
    for connection in warm_connections:
        db_wrapper._warm_connections.put_nowait(connection)
    await db_wrapper.close()
    assert db_wrapper.warm_reader_count == 0
    for connection in warm_connections:
        assert not connection._running
        assert connection._connection is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "database, uri, count", [(":memory:", False, 4), ("in-memory-uri", True, 4), ("file", False, 0)]
)
async def test_no_warm_readers(tmp_path: Path, database: str, uri: bool, count: int) -> None:
    path: str | Path = database
    if database == "in-memory-uri":
        path = generate_in_memory_db_uri()
    elif database == "file":
        path = tmp_path / "db.sqlite"
    async with DBWrapper2.managed(database=path, uri=uri, reader_count=1, warm_reader_count=count) as db_wrapper:
        assert db_wrapper.warm_reader_count == 0


def test_warm_reader_uri(tmp_path: Path) -> None:
    assert warm_reader_uri(":memory:", False) is None
    assert warm_reader_uri("", False) is None
    assert warm_reader_uri(generate_in_memory_db_uri(), True) is None
    assert warm_reader_uri("file:db.sqlite?mode=rwc", True) is None
    assert warm_reader_uri(tmp_path / "db.sqlite", False, journal_mode="DELETE") is None
    assert warm_reader_uri(tmp_path / "db.sqlite", False, journal_mode="wal") is not None
    assert warm_reader_uri(tmp_path / "a b#?.sqlite", False) == f"{(tmp_path / 'a b#?.sqlite').as_uri()}?mode=ro"
    assert "%23%3F" in str(warm_reader_uri(tmp_path / "a b#?.sqlite", False))
