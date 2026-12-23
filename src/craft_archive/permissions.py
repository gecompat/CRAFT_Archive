"""Request admission for a local, synthetic review. SQL holds opaque scope markers only."""

from hashlib import sha256
import json
import sqlite3
from threading import Lock


def _marker(*fields):
    return sha256(json.dumps(fields, separators=(",", ":")).encode("ascii")).hexdigest()


def _file(item):
    return _marker("file", item.key, str(item.source), item.rule, item.revision, item.mode,
                   item.action, item.keep_source, item.corrected_revision, tuple(map(str, item.targets)))


def _actor(actor):
    if type(actor) is not str or not actor.strip():
        raise ValueError("Invalid actor.")
    return _marker("actor", actor)


class Permissions:
    """A trusted operator maintains the inventory and grants. Rebuild on every restart."""

    def __init__(self):
        self._lock = Lock()
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        self._db.executescript("""
            CREATE TABLE inventory(subject TEXT PRIMARY KEY, size INTEGER NOT NULL CHECK(size > 0));
            CREATE TABLE grants(
                actor TEXT NOT NULL, subject TEXT NOT NULL, action TEXT NOT NULL,
                page INTEGER NOT NULL CHECK(page > 0), PRIMARY KEY(actor, subject, action, page)
            );
        """)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        with self._lock:
            self._db.close()

    def register(self, item, size):
        """Declare the producer's complete physical page count for this exact assignment."""
        if type(size) is not int or size < 1:
            raise ValueError("Invalid inventory.")
        with self._lock, self._db:
            self._inventory(_file(item), size)

    def _inventory(self, subject, size):
        self._db.execute("INSERT OR IGNORE INTO inventory VALUES (?, ?)", (subject, size))
        row = self._db.execute("SELECT size FROM inventory WHERE subject=?", (subject,)).fetchone()
        if row != (size,):
            raise ValueError("Conflicting inventory.")

    def set_file(self, actor, item, action, pages):
        """Replace an actor's physical page grants. Copy includes the exact destination."""
        if (action not in ("inspect", "copy", "move", "delete")
                or (action == "copy" and item.action == "inspect")
                or (action in ("move", "delete") and not item.removes_source)):
            raise ValueError("Invalid file action.")
        self._replace(_actor(actor), _file(item), action, pages)

    def set_letter(self, actor, batch, letter, revision, action, pages):
        """Replace grants on one version of a letter, using logical page positions."""
        if action not in ("preview", "origins", "search", "ocr"):
            raise ValueError("Invalid letter action.")
        subject, size = batch._subject(letter, revision)
        self._replace(_actor(actor), subject, action, pages, size)

    def _replace(self, actor, subject, action, pages, size=None):
        numbers = tuple(pages)
        with self._lock, self._db:
            if size is not None:
                self._inventory(subject, size)
            row = self._db.execute("SELECT size FROM inventory WHERE subject=?", (subject,)).fetchone()
            if not row or any(type(n) is not int or not 1 <= n <= row[0] for n in numbers):
                raise ValueError("Invalid page grant.")
            key = actor, subject, action
            self._db.execute("DELETE FROM grants WHERE actor=? AND subject=? AND action=?", key)
            self._db.executemany("INSERT INTO grants VALUES (?, ?, ?, ?)",
                                 ((*key, n) for n in set(numbers)))

    def __call__(self, actor, item, actions):
        if actions not in (("inspect",), ("inspect", "copy"), ("inspect", "copy", "move", "delete")):
            return False
        return self._allows(actor, _file(item), actions)

    def _allows(self, actor, subject, actions):
        # The primary key prevents duplicate pages from covering a missing position.
        # All requested actions must cover the entire immutable subject in this one read.
        with self._lock:
            row = self._db.execute("""
                SELECT 1 FROM inventory AS i WHERE i.subject=? AND
                    (SELECT count(*) FROM grants AS g
                     WHERE g.actor=? AND g.subject=i.subject AND g.action IN (?, ?, ?, ?)
                       AND g.page BETWEEN 1 AND i.size) = i.size * ?
            """, (subject, _actor(actor), *(actions + (None,) * (4 - len(actions))), len(actions))).fetchall()
        return row == [(1,)]
