import asyncio
import logging
import time

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from disco import config

log = logging.getLogger(__name__)

_SQLITE_CONNECT_ARGS = {"check_same_thread": False}

_engine: AsyncEngine | None = None
_read_engine: AsyncEngine | None = None
_Session: async_sessionmaker | None = None
_ReadSession: async_sessionmaker | None = None


def _enforce_query_only(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA query_only=1")
    cursor.close()


def _sqlite_disable_implicit_begin(dbapi_connection, connection_record):
    dbapi_connection.isolation_level = None


def _sqlite_begin_immediate(conn):
    conn.exec_driver_sql("BEGIN IMMEDIATE")


def _connect_args(read_only: bool) -> dict:
    if config.is_ha():
        from disco.ee import dqlite

        return dqlite.READ_CONNECT_ARGS if read_only else dqlite.WRITE_CONNECT_ARGS
    return _SQLITE_CONNECT_ARGS


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        _engine = create_async_engine(
            config.get_database_url(),
            connect_args=_connect_args(read_only=False),
        )
        if not config.is_ha():
            # Don't rely on SQLite to start the transaction on an
            # INSERT, UPDATE, DELETE. Start it immediately instead.
            # For dqlite, we use "session_mode": "immediate"
            event.listen(_engine.sync_engine, "connect", _sqlite_disable_implicit_begin)
            event.listen(_engine.sync_engine, "begin", _sqlite_begin_immediate)
    return _engine


def get_read_engine() -> AsyncEngine:
    global _read_engine
    if _read_engine is None:
        _read_engine = create_async_engine(
            config.get_database_url(),
            connect_args=_connect_args(read_only=True),
        )
        if not config.is_ha():
            event.listen(_read_engine.sync_engine, "connect", _enforce_query_only)
    return _read_engine


def get_session_factory() -> async_sessionmaker:
    global _Session
    if _Session is None:
        _Session = async_sessionmaker(
            autocommit=False, autoflush=False, bind=get_engine()
        )
    return _Session


def get_read_session_factory() -> async_sessionmaker:
    global _ReadSession
    if _ReadSession is None:
        _ReadSession = async_sessionmaker(
            autocommit=False, autoflush=False, bind=get_read_engine()
        )
    return _ReadSession


async def build_engines() -> None:
    if config.is_ha():
        from disco.ee import dqlite

        await dqlite.resolve_node_name()
    get_engine()
    get_read_engine()


async def wait_for_database(timeout_seconds: int = 600) -> None:
    log.info("Waiting for the database")
    start = time.monotonic()
    while True:
        try:
            async with get_engine().connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception as e:
            if time.monotonic() - start > timeout_seconds:
                raise Exception(
                    f"Database not reachable after {timeout_seconds} seconds"
                ) from e
            await asyncio.sleep(2)
            continue
        log.info("Database reachable after %d seconds", time.monotonic() - start)
        return


class _LazySessionMaker:
    def __init__(self, factory_getter):
        self._factory_getter = factory_getter
        self._factory = None

    def __call__(self, *args, **kwargs):
        if self._factory is None:
            self._factory = self._factory_getter()
        return self._factory(*args, **kwargs)

    def begin(self):
        if self._factory is None:
            self._factory = self._factory_getter()
        return self._factory.begin()


Session = _LazySessionMaker(get_session_factory)
ReadSession = _LazySessionMaker(get_read_session_factory)
