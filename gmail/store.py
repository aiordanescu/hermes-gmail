"""What happened to every mail, and how far the mailbox was read. SQLite, so it survives a restart.

This file is the truth about what was answered. A row exists from the moment the intake saw a mail, and each change
of its state is one transaction. No subject or text of a mail is kept. The composed reply is kept until it was sent,
because only the very same bytes, with the same reply id, may ever be sent again.
"""

import os
import sqlite3
import time
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

SCHEMA_VERSION = 1
BUSY_SECONDS = 10
KEEP_SECONDS = 90 * 86400
MAX_SENDS = 3

UNFINISHED = ("new", "running", "ready", "sending")
FINAL = ("ignored", "stale", "sent", "mismatch", "uncertain")
STATES = UNFINISHED + FINAL
# The states each of these can follow. claim(), ready(), sending() and not_sent() have conditions of their own.
_FROM = {
    "new": ("running",),
    "ignored": ("new", "running", "ready"),
    "stale": ("new", "running", "ready"),
    "sent": ("sending", "uncertain"),
    "mismatch": ("sending", "sent", "uncertain"),
    "uncertain": ("sending",),
}

_SCHEMA = (
    f"""CREATE TABLE messages (
        gmail_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, rfc_id TEXT NOT NULL DEFAULT '',
        sender TEXT NOT NULL DEFAULT '', state TEXT NOT NULL CHECK (state IN {STATES}),
        reason TEXT NOT NULL DEFAULT '', runs INTEGER NOT NULL DEFAULT 0, sends INTEGER NOT NULL DEFAULT 0,
        reply_id TEXT NOT NULL DEFAULT '', raw BLOB, sent_id TEXT NOT NULL DEFAULT '',
        received_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, sent_at INTEGER)""",
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE private (conversation TEXT PRIMARY KEY)",
    f"PRAGMA user_version = {SCHEMA_VERSION}",
)


class StoreError(sqlite3.Error):
    """The store cannot be used."""


class IllegalMove(StoreError):
    """The mail is not in a state this step may follow. Nothing was changed."""


@dataclass(frozen=True, slots=True)
class Row:
    gmail_id: str
    thread_id: str
    rfc_id: str
    sender: str  # empty until the sender was authenticated
    state: str
    reason: str
    runs: int
    sends: int
    reply_id: str
    raw: bytes | None
    sent_id: str
    received_at: int
    updated_at: int
    sent_at: int | None


class Store:
    """Every call opens its own connection, because calls come from worker threads."""

    def __init__(self, path: Path, *, readonly: bool = False):
        self._path = Path(path)
        # "rw" and not "rwc": a file deleted while we run is an error, not a new and empty memory.
        self._uri = f"{self._path.absolute().as_uri()}?mode={'ro' if readonly else 'rw'}"
        if readonly:
            if not self._path.exists():
                raise StoreError("There is no store yet")
        else:
            self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.close(os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600))
            self._path.chmod(0o600)
        self._prepare(readonly)

    def _prepare(self, readonly: bool) -> None:
        with self._open() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise StoreError("The store was written by a newer version of this plugin")
            if conn.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                raise StoreError("The store is damaged. Restore or move the file away; it is not replaced by itself")
            if version == 0:
                if readonly or conn.execute("SELECT 1 FROM sqlite_master").fetchone():
                    raise StoreError("The file is not a store of this plugin")
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("PRAGMA user_version").fetchone()[0] == 0:  # nobody else was faster
                    for statement in _SCHEMA:
                        conn.execute(statement)
                conn.execute("COMMIT")

    @contextmanager
    def _open(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        """A connection; with ``write`` also one transaction, which an exception rolls back."""
        try:
            with closing(sqlite3.connect(self._uri, uri=True, timeout=BUSY_SECONDS, isolation_level=None)) as conn:
                conn.execute("PRAGMA synchronous = FULL")
                conn.execute("PRAGMA secure_delete = ON")  # overwrite a sent reply, not only unlink it
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
                if write:
                    conn.execute("COMMIT")
        except StoreError:
            raise
        except sqlite3.Error as exc:
            raise StoreError(f"The store cannot be used: {exc}") from exc

    # -- Intake -------------------------------------------------------------

    def bind(self, address: str) -> None:
        """Tie the store to one mailbox. The ids and the cursor of another mailbox mean nothing here."""
        with self._open(write=True) as conn:
            conn.execute("INSERT OR IGNORE INTO meta VALUES ('mailbox', ?)", (address,))
            if _meta(conn, "mailbox") != address:
                raise StoreError("The store belongs to another mailbox")

    def cursor(self) -> str | None:
        return self.meta("cursor")

    def advance(self, history_id: str, ids: Iterable[tuple[str, str]], *, reset: bool = False) -> None:
        """Commit the new cursor together with the ``(gmail_id, thread_id)`` it covers, in order of arrival. Known ids
        keep their state. An older cursor is not taken over, unless with ``reset``."""
        if not history_id.isdecimal():
            raise ValueError("A history id is a number")
        now = int(time.time())
        with self._open(write=True) as conn:
            conn.executemany("INSERT OR IGNORE INTO messages (gmail_id, thread_id, state, received_at, updated_at)"
                             " VALUES (?, ?, 'new', ?, ?)", ((*pair, now, now) for pair in ids))
            cursor = _meta(conn, "cursor")
            if reset or cursor is None or int(history_id) > int(cursor):
                _set_meta(conn, "cursor", history_id)
            _set_meta(conn, "last_sync", str(now))

    def ignore(self, gmail_id: str, reason: str) -> None:
        self.mark(gmail_id, "ignored", reason)

    def admit(self, gmail_id: str, sender: str, rfc_id: str) -> bool:
        """Note the authenticated sender. False: this mail is a second copy of one we have, and is now ignored."""
        with self._open(write=True) as conn:
            copy = rfc_id and conn.execute(
                "SELECT 1 FROM messages WHERE sender = ? AND rfc_id = ? AND gmail_id <> ?"
                " AND state NOT IN ('ignored', 'stale')", (sender, rfc_id, gmail_id)).fetchone()
            if copy:
                _move(conn, gmail_id, "ignored", reason="duplicate")
            elif conn.execute("UPDATE messages SET sender = ?, rfc_id = ?, updated_at = ?"
                              " WHERE gmail_id = ? AND state = 'new'",
                              (sender, rfc_id, int(time.time()), gmail_id)).rowcount != 1:
                raise IllegalMove("Only a new mail can be admitted")
            return not copy

    # -- The turn -----------------------------------------------------------

    def claim(self, gmail_id: str) -> bool:
        """Take an admitted mail right before the first model call. False when it is not waiting for a turn."""
        with self._open(write=True) as conn:
            return conn.execute("UPDATE messages SET state = 'running', runs = runs + 1, updated_at = ?"
                                " WHERE gmail_id = ? AND state = 'new' AND sender <> ''",
                                (int(time.time()), gmail_id)).rowcount == 1

    def release(self, gmail_id: str, *, ran: bool = False) -> None:
        """Let a claimed mail wait for a turn again. ``ran``: its turn had begun and was cut off, so that run counts."""
        with self._open(write=True) as conn:
            _move(conn, gmail_id, "new")
            if not ran:
                conn.execute("UPDATE messages SET runs = runs - 1 WHERE gmail_id = ?", (gmail_id,))

    # -- The reply ----------------------------------------------------------

    def ready(self, gmail_id: str, raw: bytes, reply_id: str) -> None:
        """Keep the finished reply. There is one per mail: a second one is refused."""
        with self._open(write=True) as conn:
            if conn.execute("UPDATE messages SET state = 'ready', raw = ?, reply_id = ?, updated_at = ?"
                            " WHERE gmail_id = ? AND state IN ('new', 'running') AND sender <> ''",
                            (raw, reply_id, int(time.time()), gmail_id)).rowcount != 1:
                raise IllegalMove("This mail cannot take a reply")

    def sending(self, gmail_id: str, previous: int = 0) -> bool:
        """Note that the reply goes out now. False when it must not: there is none waiting, or it went out
        ``MAX_SENDS`` times already, or another connection has sent it since we looked."""
        with self._open(write=True) as conn:
            return conn.execute("UPDATE messages SET state = 'sending', sends = sends + 1, updated_at = ?"
                                " WHERE gmail_id = ? AND state IN ('ready', 'sending') AND sends = ? AND sends < ?",
                                (int(time.time()), gmail_id, previous, MAX_SENDS)).rowcount == 1

    def not_sent(self, gmail_id: str) -> None:
        """Take the last :meth:`sending` back: Gmail certainly did not get it. An earlier send that may have
        arrived still counts, and then the state stays ``sending``."""
        with self._open(write=True) as conn:
            if conn.execute("UPDATE messages SET state = iif(sends = 1, 'ready', 'sending'), sends = sends - 1,"
                            " updated_at = ? WHERE gmail_id = ? AND state = 'sending'",
                            (int(time.time()), gmail_id)).rowcount != 1:
                raise IllegalMove("This mail is not being sent")

    def sent(self, gmail_id: str, sent_id: str) -> None:
        now = int(time.time())
        with self._open(write=True) as conn:
            _move(conn, gmail_id, "sent")
            conn.execute("UPDATE messages SET sent_id = ?, sent_at = ? WHERE gmail_id = ?", (sent_id, now, gmail_id))

    def mark(self, gmail_id: str, state: str, reason: str) -> None:
        """End with ``ignored``, ``stale``, ``mismatch`` or ``uncertain``. The other states have a method each."""
        if state not in ("ignored", "stale", "mismatch", "uncertain"):
            raise ValueError("Not a state to mark a mail with")
        with self._open(write=True) as conn:
            _move(conn, gmail_id, state, reason=reason)

    # -- Looking ------------------------------------------------------------

    def pending(self) -> list[Row]:
        """Every mail that is not finished, oldest first: all that the next start has to look at."""
        with self._open() as conn:
            return [Row(*row) for row in conn.execute(
                f"SELECT * FROM messages WHERE state IN {UNFINISHED} ORDER BY rowid")]

    def get(self, gmail_id: str) -> Row | None:
        with self._open() as conn:
            row = conn.execute("SELECT * FROM messages WHERE gmail_id = ?", (gmail_id,)).fetchone()
        return Row(*row) if row else None

    def counts(self) -> dict[str, int]:
        """Every state with its number of mails, also when that is 0."""
        with self._open() as conn:
            return dict.fromkeys(STATES, 0) | dict(
                tuple(row) for row in conn.execute("SELECT state, count(*) FROM messages GROUP BY state"))

    def ids(self, state: str) -> list[str]:
        with self._open() as conn:
            return [row[0] for row in conn.execute(
                "SELECT gmail_id FROM messages WHERE state = ? ORDER BY rowid", (state,))]

    def meta(self, key: str) -> str | None:
        with self._open() as conn:
            return _meta(conn, key)

    def set_meta(self, key: str, value: str) -> None:
        if key in ("cursor", "mailbox"):
            raise ValueError("Only advance() and bind() set this")
        with self._open(write=True) as conn:
            _set_meta(conn, key, value)

    def keep_private(self, conversation: str) -> None:
        """Nothing of this conversation may get into memory or skills, from now on and for good."""
        with self._open(write=True) as conn:
            conn.execute("INSERT OR IGNORE INTO private VALUES (?)", (conversation,))

    def is_private(self, conversation: str) -> bool:
        with self._open() as conn:
            return conn.execute("SELECT 1 FROM private WHERE conversation = ?", (conversation,)).fetchone() is not None

    # -- Upkeep -------------------------------------------------------------

    def import_rows(self, rows: Iterable[tuple[str, str, str]]) -> None:
        """Take over ``(gmail_id, thread_id, final state)`` from an earlier gateway, so none is answered again. A mail
        that only waits here takes the imported state."""
        rows = list(rows)
        if any(state not in FINAL for _, _, state in rows):
            raise ValueError("Only finished mail can be imported")
        now = int(time.time())
        with self._open(write=True) as conn:
            conn.executemany(
                "INSERT INTO messages (gmail_id, thread_id, state, reason, received_at, updated_at)"
                " VALUES (?, ?, ?, 'imported', ?, ?) ON CONFLICT (gmail_id) DO UPDATE"
                " SET state = excluded.state, reason = excluded.reason WHERE state = 'new'",
                ((*row, now, now) for row in rows))

    def prune(self, older_than: float) -> int:
        """Forget finished mail that did not change for ``older_than`` seconds, at least ``KEEP_SECONDS``."""
        limit = int(time.time() - max(older_than, KEEP_SECONDS))
        with self._open(write=True) as conn:
            return conn.execute(f"DELETE FROM messages WHERE state IN {FINAL} AND updated_at < ?", (limit,)).rowcount


def open_readonly(path: Path) -> Store:
    """The store for looking only. It never creates or changes the file."""
    return Store(path, readonly=True)


def _meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))


def _move(conn: sqlite3.Connection, gmail_id: str, state: str, *, reason: str = "") -> None:
    """Change the state if that is legal. Only a reply that perhaps never arrived keeps its bytes."""
    sources = _FROM[state]
    if conn.execute(
            "UPDATE messages SET state = ?, reason = ?, updated_at = ?, raw = iif(? = 'uncertain', raw, NULL)"
            f" WHERE gmail_id = ? AND state IN ({', '.join('?' * len(sources))})",
            (state, reason, int(time.time()), state, gmail_id, *sources)).rowcount != 1:
        raise IllegalMove(f"This mail cannot become {state} now")
