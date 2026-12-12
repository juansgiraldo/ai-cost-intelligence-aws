"""The session database: LangGraph's SQLite checkpointer, kept narrow and private.

A session database is an SQLite file that this program created. It is marked with its own
application id and format version, and a file without both is refused, never written,
reset or migrated. Its checkpoints are serialized strictly: only the three LangChain
message classes and LangGraph's interrupt may be stored or read back, everything else in
them is plain data, and nothing is ever pickled. The text of a failed step's exception is
not stored, because it could hold report text.

Files written are the database, SQLite's own companions beside it (`-wal`, `-shm`,
`-journal`) and one lock file (`-lock`). Each is created owner-only where the platform
supports permissions, and none may lie inside the input directory, symbolic links
resolved. Reading a database before it is known to lie outside its input directory, or
only to list it, writes nothing at all: the database file and its write-ahead log are
read into memory, and SQLite opens that copy, never the files. A thread is used by one process at a time: its lock is a kernel byte-range lock
on the lock file, which ends with the process that holds it, so no recorded process id is
trusted. Deleting a thread removes its rows; SQLite may keep the old bytes in free pages
or its write-ahead log until they are overwritten, so deletion is not secure erasure.
"""

import errno
import os
import re
import sqlite3
import stat
import struct
import threading
from collections.abc import Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any

import ormsgpack
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.serde.base import SerializerProtocol
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver

try:
    import fcntl
except ImportError:  # pragma: no cover - only on platforms without POSIX locks
    fcntl = None  # type: ignore[assignment]

__all__ = [
    "APPLICATION_ID",
    "COMPANIONS",
    "SESSION_FORMAT",
    "SessionError",
    "SessionStore",
    "StrictSerializer",
    "ThreadLock",
    "UnapprovedData",
    "check_outside",
    "new_thread",
    "valid_thread",
]

APPLICATION_ID = 0x41434953
"""Marks a session database, in SQLite's header. Any other value is refused."""

SESSION_FORMAT = 2
"""The session database format. A database of any other format is refused."""

COMPANIONS = ("-wal", "-shm", "-journal", "-lock")
"""The files written beside the database: SQLite's three and the thread lock file."""

_THREAD = re.compile(r"[0-9a-f]{32}")
_TABLES = frozenset({"checkpoints", "writes"})

# The serialized forms a checkpoint may hold: msgpack extension code, module and name.
_APPROVED = frozenset(
    {
        (5, "langchain_core.messages.human", "HumanMessage"),
        (5, "langchain_core.messages.ai", "AIMessage"),
        (5, "langchain_core.messages.tool", "ToolMessage"),
        (2, "langgraph.types", "Interrupt"),
    }
)
_TYPE_TAGS = frozenset({"null", "msgpack"})
_OPTIONS = ormsgpack.OPT_NON_STR_KEYS

# LangGraph's channel for a failed step's exception, and what is stored there instead.
ERROR_CHANNEL = "__error__"
ERROR_NOT_STORED = "a step failed; its error is not stored"


class SessionError(Exception):
    """A session database or thread that cannot be used, and why, as a code."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


class UnapprovedData(SessionError):
    """Serialized data of a kind the session database may not hold."""

    def __init__(self, detail: str) -> None:
        super().__init__("unapproved_data", detail)


def new_thread() -> str:
    return os.urandom(16).hex()


def valid_thread(thread: object) -> str:
    if type(thread) is not str or not _THREAD.fullmatch(thread):
        raise SessionError("unknown_thread", "a thread id is 32 lowercase hexadecimal digits")
    return thread


# -- Serialization -----------------------------------------------------------------------


def _check_msgpack(data: bytes) -> None:
    """Refuse msgpack data holding any extension not approved, constructing nothing."""
    refused: list[UnapprovedData] = []

    def extension(code: int, payload: bytes) -> None:
        unpacked = ormsgpack.unpackb(payload, ext_hook=extension, option=_OPTIONS)
        if isinstance(unpacked, list | tuple) and len(unpacked) >= 2:
            kind = (code, unpacked[0], unpacked[1])
            if kind in _APPROVED:
                return
            refused.append(UnapprovedData(f"{unpacked[0]}.{unpacked[1]} (extension {code})"))
        else:
            refused.append(UnapprovedData(f"extension {code} names no type"))
        raise refused[-1]

    try:
        ormsgpack.unpackb(data, ext_hook=extension, option=_OPTIONS)
    except (ormsgpack.MsgpackDecodeError, UnapprovedData) as error:
        if refused:
            raise refused[0] from None
        raise UnapprovedData("data that does not decode") from error


def _check_serialized(type_tag: str, data: bytes) -> None:
    if type_tag not in _TYPE_TAGS:
        raise UnapprovedData(f"serialization type {type_tag!r}")
    if type_tag == "msgpack":
        _check_msgpack(data)


class StrictSerializer(SerializerProtocol):
    """LangGraph's serializer, allowed only the message classes and the interrupt.

    Every value is checked before it is stored and before it is read back, by walking its
    msgpack extensions without constructing anything. Pickle is never used, and LangGraph's
    own list of types it calls safe is not trusted: dates, decimals, paths, sets, regular
    expressions and the like are refused too, since the state holds none of them.
    """

    def __init__(self) -> None:
        self._inner = JsonPlusSerializer(
            pickle_fallback=False,
            allowed_json_modules=None,
            allowed_msgpack_modules=[(module, name) for _, module, name in _APPROVED],
        )

    def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
        type_tag, data = self._inner.dumps_typed(obj)
        _check_serialized(type_tag, data)
        return type_tag, data

    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        type_tag, payload = data
        _check_serialized(type_tag, bytes(payload))
        return self._inner.loads_typed((type_tag, payload))


class _SessionSaver(SqliteSaver):
    """The SQLite checkpointer, storing a fixed marker in place of a step's exception."""

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        kept = [
            (channel, ERROR_NOT_STORED if channel == ERROR_CHANNEL else value)
            for channel, value in writes
        ]
        super().put_writes(config, kept, task_id, task_path)


# -- Paths and permissions ---------------------------------------------------------------


def _resolve(path: str | os.PathLike[str]) -> Path:
    return Path(os.path.abspath(os.fspath(path))).resolve()


def _companions(database: Path) -> list[Path]:
    return [database.with_name(database.name + suffix) for suffix in COMPANIONS]


def check_outside(database: Path, directory: str | os.PathLike[str]) -> None:
    """Refuse a database whose file or companions are, or would be, inside `directory`."""
    inside = _resolve(directory)
    for path in [database, *_companions(database)]:
        if path.is_symlink():
            raise SessionError("location", f"{path.name} is a symbolic link")
        resolved = path.resolve()
        if resolved == inside or inside in resolved.parents:
            raise SessionError("location", "the session database is inside the input directory")


def _create_private(path: Path) -> None:
    if not path.parent.exists():
        path.parent.mkdir(mode=0o700, parents=True)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    os.close(os.open(path, flags, 0o600))


# -- Thread locks ------------------------------------------------------------------------


@dataclass
class _LockFile:
    fd: int
    held: set[int] = field(default_factory=set)
    spare: list[int] = field(default_factory=list)


# POSIX record locks belong to the process, and closing any descriptor of a file drops all
# of them, so each lock file is opened once per process and every holder shares it.
_FILES: dict[tuple[int, int], _LockFile] = {}
_GUARD = threading.Lock()


class ThreadLock:
    """Exclusive use of one thread of one database, by one holder in one process."""

    def __init__(self, database: Path, thread: str) -> None:
        if fcntl is None:  # pragma: no cover
            raise SessionError("unsupported", "sessions need POSIX file locks")
        self._offset = int.from_bytes(sha256(thread.encode()).digest()[:7], "big")
        path = database.with_name(database.name + "-lock")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | os.O_CLOEXEC
        with _GUARD:
            fd = os.open(path, flags, 0o600)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                os.close(fd)
                raise SessionError("location", "the lock file is not a regular file")
            self._key = (info.st_dev, info.st_ino)
            entry = _FILES.get(self._key)
            if entry is None:
                entry = _FILES[self._key] = _LockFile(fd)
            else:
                entry.spare.append(fd)  # closing it now would drop the held locks
            if self._offset in entry.held:
                self._drop_if_unused(entry)
                raise SessionError("in_use", "the thread is open in this process")
            try:
                fcntl.lockf(entry.fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, self._offset)
            except OSError as error:
                self._drop_if_unused(entry)
                if error.errno in (errno.EACCES, errno.EAGAIN):
                    raise SessionError("in_use", "another process has the thread open") from None
                raise
            entry.held.add(self._offset)
        self._released = False

    def _drop_if_unused(self, entry: _LockFile) -> None:
        if not entry.held:
            for fd in (entry.fd, *entry.spare):
                os.close(fd)
            del _FILES[self._key]

    def release(self) -> None:
        with _GUARD:
            if self._released:
                return
            self._released = True
            entry = _FILES[self._key]
            fcntl.lockf(entry.fd, fcntl.LOCK_UN, 1, self._offset)
            entry.held.discard(self._offset)
            self._drop_if_unused(entry)


# -- The database ------------------------------------------------------------------------


_MAGIC = b"SQLite format 3\x00"


def _check_header(database: Path) -> None:
    """Refuse a file that is not a session database by its header, before SQLite opens it.

    The application id and format version sit in SQLite's 100-byte file header, written
    there when the database is made. Reading them this way touches no file, whereas even a
    read-only SQLite connection may create or update a write-ahead log's shared memory.
    """
    header = _read_file(database, 100) or b""
    if len(header) < 100 or not header.startswith(_MAGIC):
        raise SessionError("unrecognized", "the file is not a session database")
    if int.from_bytes(header[68:72], "big") != APPLICATION_ID:
        raise SessionError("unrecognized", "the file is not a session database")
    version = int.from_bytes(header[60:64], "big")
    if version != SESSION_FORMAT:
        raise SessionError("incompatible", f"session format {version}, not {SESSION_FORMAT}")


def _check_format(connection: sqlite3.Connection) -> None:
    try:
        (application,) = connection.execute("PRAGMA application_id").fetchone()
        (version,) = connection.execute("PRAGMA user_version").fetchone()
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        columns = {row[1] for row in connection.execute("PRAGMA table_info(writes)")}
    except sqlite3.DatabaseError:
        raise SessionError("unrecognized", "the file is not a session database") from None
    if application != APPLICATION_ID or tables != _TABLES:
        raise SessionError("unrecognized", "the file is not a session database")
    if version != SESSION_FORMAT or "task_path" not in columns:
        raise SessionError("incompatible", f"session format {version}, not {SESSION_FORMAT}")


def _connect(database: Path, mode: str) -> sqlite3.Connection:
    uri = f"{database.as_uri()}?mode={mode}"
    try:
        return sqlite3.connect(uri, uri=True, check_same_thread=False)
    except sqlite3.OperationalError as error:
        raise SessionError("unreadable", f"the database cannot be opened ({error})") from None


# Reading without writing. SQLite reads a write-ahead-log database through a shared-memory
# file that even a read-only connection creates or updates, so a database is never opened
# in place for reading. Its file and its log are read as bytes instead, the log's
# committed frames are laid over the file's pages exactly as SQLite's own recovery does,
# and SQLite opens the result in memory.

_WAL_MAGIC = (0x377F0682, 0x377F0683)
_WAL_HEADER = 32
_FRAME_HEADER = 24
_ATTEMPTS = 5


def _read_file(path: Path, size: int = -1) -> bytes | None:
    """The file's bytes, up to `size`, read without following a link; None if absent."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise SessionError("location", f"{path.name} is a symbolic link") from None
        raise SessionError("unreadable", f"{path.name} cannot be read ({error})") from None
    with os.fdopen(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise SessionError("unrecognized", f"{path.name} is not a file")
        return file.read(size)


def _identity(path: Path) -> tuple[int, ...] | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    return (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _checksum(data: bytes, big_endian: bool, first: int, second: int) -> tuple[int, int]:
    """SQLite's write-ahead-log checksum of `data`, continuing from (first, second)."""
    words = struct.unpack(f"{'>' if big_endian else '<'}{len(data) // 4}I", data)
    for index in range(0, len(words), 2):
        first = (first + words[index] + second) & 0xFFFFFFFF
        second = (second + words[index + 1] + first) & 0xFFFFFFFF
    return first, second


def _committed_frames(log: bytes, page_size: int) -> tuple[dict[int, bytes], int | None]:
    """The pages of a write-ahead log's committed transactions, and the database's size
    in pages after the last of them; no pages if the log holds none.

    A frame counts only while its salts match the log's and the running checksum holds,
    and only up to the last frame that commits a transaction, as SQLite recovers a log.
    """
    if len(log) < _WAL_HEADER:
        return {}, None
    magic, _, size, _, salt1, salt2, check1, check2 = struct.unpack(">8I", log[:_WAL_HEADER])
    big_endian = magic & 1 == 1
    if magic not in _WAL_MAGIC or _checksum(log[:24], big_endian, 0, 0) != (check1, check2):
        return {}, None  # SQLite treats a log without a valid header as empty
    if size != page_size:
        raise SessionError("unreadable", "the write-ahead log's page size differs")
    running = (check1, check2)
    committed: dict[int, bytes] = {}
    pending: dict[int, bytes] = {}
    pages = None
    offset = _WAL_HEADER
    while offset + _FRAME_HEADER + page_size <= len(log):
        header = log[offset : offset + _FRAME_HEADER]
        number, after, frame1, frame2, sum1, sum2 = struct.unpack(">6I", header)
        content = log[offset + _FRAME_HEADER : offset + _FRAME_HEADER + page_size]
        if number == 0 or (frame1, frame2) != (salt1, salt2):
            break
        running = _checksum(header[:8] + content, big_endian, *running)
        if running != (sum1, sum2):
            break
        pending[number] = content
        if after:
            committed |= pending
            pending, pages = {}, after
        offset += _FRAME_HEADER + page_size
    return committed, pages


def _image(database: Path) -> bytes:
    """The database as its committed transactions left it, built in memory.

    The file and its log are read until two readings agree, so a checkpoint or a new log
    written meanwhile is never half seen. Recovering a rollback journal would mean writing
    to the database, so a database with one is refused rather than read without it.
    """
    log_path = database.with_name(database.name + "-wal")
    journal = database.with_name(database.name + "-journal")
    for _ in range(_ATTEMPTS):
        before = (_identity(database), _read_file(log_path, _WAL_HEADER))
        data = _read_file(database)
        log = _read_file(log_path)
        if data is None:
            raise SessionError("missing", "no session database is there")
        if (_identity(database), _read_file(log_path, _WAL_HEADER)) == before and (
            log is None or log[:_WAL_HEADER] == before[1]
        ):
            break
    else:
        raise SessionError("busy", "the database kept changing while it was read")
    if _read_file(journal):
        raise SessionError("unreadable", "the database has a rollback journal to recover")
    if len(data) < 100:
        raise SessionError("unrecognized", "the file is not a session database")
    page_size = int.from_bytes(data[16:18], "big")
    page_size = 65536 if page_size == 1 else page_size
    image = bytearray(data)
    pages, size = _committed_frames(log or b"", page_size)
    if size is not None:
        image[size * page_size :] = b""
        image.extend(bytes(size * page_size - len(image)))
        for number, content in pages.items():
            if number <= size:
                image[(number - 1) * page_size : number * page_size] = content
    # The copy is read as a database without a log: its file format bytes say so.
    image[18:20] = b"\x01\x01"
    return bytes(image)


def _read(database: Path) -> sqlite3.Connection:
    """A connection to an in-memory copy of the database, as committed, that cannot write
    to the database or create anything beside it. No companion is read through a link."""
    for path in _companions(database):
        if path.is_symlink():
            raise SessionError("location", f"{path.name} is a symbolic link")
    image = _image(database)
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        connection.deserialize(image)
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA schema_version").fetchone()
    except sqlite3.DatabaseError as error:
        connection.close()
        raise SessionError("unreadable", f"the database cannot be read ({error})") from None
    return connection


class SessionStore:
    """An open session database and its strict checkpointer.

    `open` uses an existing database, and `create` also makes a new one where none
    exists. `read_only` reads one into memory without writing to it or beside it, for
    listing and for reading a thread's input before its location is checked.
    """

    def __init__(self, database: Path, connection: sqlite3.Connection) -> None:
        self.path = database
        self.connection = connection
        self.saver = _SessionSaver(connection, serde=StrictSerializer())

    @classmethod
    def open(cls, path: str | os.PathLike[str], *, create: bool = False) -> "SessionStore":
        database = _resolve(path)
        made = False
        if not database.exists():
            if not create:
                raise SessionError("missing", "no session database is there")
            _create_private(database)
            made = True
        elif not database.is_file():
            raise SessionError("unrecognized", "the path is not a file")
        else:
            _check_header(database)
        try:
            connection = _connect(database, "rw")
        except BaseException:
            if made:
                database.unlink()
            raise
        try:
            store = cls(database, connection)
            if made:
                connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                connection.execute(f"PRAGMA user_version = {SESSION_FORMAT}")
                store.saver.setup()
                connection.commit()
            _check_format(connection)
        except BaseException:
            connection.close()
            if made:
                for leftover in (database, *_companions(database)[:3]):
                    leftover.unlink(missing_ok=True)
            raise
        return store

    @classmethod
    def read_only(cls, path: str | os.PathLike[str]) -> "SessionStore":
        database = _resolve(path)
        if not database.exists():
            raise SessionError("missing", "no session database is there")
        if not database.is_file():
            raise SessionError("unrecognized", "the path is not a file")
        _check_header(database)
        connection = _read(database)
        try:
            _check_format(connection)
        except BaseException:
            connection.close()
            raise
        store = cls(database, connection)
        store.saver.is_setup = True  # its tables exist, and setting up would write
        return store

    def threads(self) -> list[str]:
        rows = self.connection.execute(
            "SELECT DISTINCT thread_id FROM checkpoints WHERE checkpoint_ns = '' ORDER BY 1"
        )
        return [row[0] for row in rows]

    def latest(self, thread: str) -> dict[str, Any] | None:
        """The thread's last committed state, decoded strictly, or None if it has none."""
        config: RunnableConfig = {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}
        found = self.saver.get_tuple(config)
        if found is None:
            return None
        return dict(found.checkpoint["channel_values"])

    def all_rows(self) -> Iterable[tuple[str, str, bytes]]:
        """Every stored blob, with its table and serialization type, for inspection."""
        for row in self.connection.execute("SELECT type, checkpoint FROM checkpoints"):
            yield "checkpoints", row[0], bytes(row[1] or b"")
        for row in self.connection.execute("SELECT type, value FROM writes"):
            yield "writes", row[0], bytes(row[1] or b"")

    def lock(self, thread: str) -> ThreadLock:
        return ThreadLock(self.path, valid_thread(thread))

    def forget(self, thread: str) -> None:
        """Delete the thread's rows. Not secure erasure: see the module's description."""
        self.saver.delete_thread(thread)

    def close(self) -> None:
        with closing(self.connection):
            pass
