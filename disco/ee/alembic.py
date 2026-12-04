from alembic.ddl.sqlite import SQLiteImpl


class DqliteImpl(SQLiteImpl):
    __dialect__ = "dqlite"
