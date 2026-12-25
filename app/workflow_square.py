import sqlite3
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

import folder_paths
from app.database import db


def _database():
    path = Path(folder_paths.get_user_directory()).absolute() / "workflow-square.db"
    if path.is_symlink():
        raise PermissionError("Invalid workflow square database")
    return path


@contextmanager
def stars(profile, defaults):
    with closing(sqlite3.connect(_database())) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            connection.execute("CREATE TABLE profiles (profile TEXT PRIMARY KEY NOT NULL)")
            connection.execute("""
                CREATE TABLE workflow_square (
                    profile TEXT NOT NULL, workflow_id TEXT NOT NULL, filename TEXT NOT NULL,
                    PRIMARY KEY (profile, workflow_id, filename)
                ) WITHOUT ROWID
            """)
            connection.execute("PRAGMA user_version = 1")
        elif version != 1:
            raise sqlite3.DatabaseError("Unsupported workflow square version")
        initialized = connection.execute("INSERT OR IGNORE INTO profiles VALUES (?)", (profile.name,))
        if initialized.rowcount:
            connection.executemany("INSERT INTO workflow_square VALUES (?, ?, ?)",
                                   ((profile.name, workflow, name) for workflow, name in defaults))
        yield connection


@contextmanager
def deletion_session():
    path = _database()
    with ExitStack() as stack:
        session = db.create_write_session() if db.can_create_session() else None
        square = None
        if path.is_file():
            if session is None:
                square = stack.enter_context(closing(sqlite3.connect(path)))
            else:
                session.bind = stack.enter_context(session.get_bind().connect())
                square = session.bind.connection.driver_connection
                square.execute("ATTACH DATABASE ? AS square", (str(path),))
                stack.callback(square.execute, "DETACH DATABASE square")
        if session is not None:
            stack.enter_context(session)
        yield session, square


def remove_archives(connection, profile, files):
    if connection is None:
        return
    gallery = profile / "workflow-works"
    deleted = [(profile.name, path.parent.parent.name, path.name.removesuffix(".json"))
               for path in files if path.parent.parent.parent == gallery and path.parent.name in ("images", "videos")]
    if deleted:
        connection.executemany("DELETE FROM workflow_square WHERE profile=? AND workflow_id=? AND filename=?", deleted)
