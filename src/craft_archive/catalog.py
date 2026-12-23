"""Private, metadata-only catalog for explicitly registered archive placements."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
import json
import os
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from . import archive, reclassify, transfer
from .batches import BatchArchive
from .diagnostics import ArchiveUnavailable, DiagnosticBuffer, notice


def _identifier(value):
    return type(value) is str and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", value)


@dataclass(frozen=True)
class Provenance:
    source: str
    revision: str
    pages: tuple[int, ...]

    def __post_init__(self):
        if (not _identifier(self.source) or type(self.revision) is not str
                or not re.fullmatch("[0-9a-f]{64}", self.revision)
                or type(self.pages) is not tuple or not self.pages
                or any(type(page) is not int or page < 1 for page in self.pages)
                or len(set(self.pages)) != len(self.pages)):
            raise ValueError("Invalid source page references.")


@dataclass(frozen=True)
class Occurrence:
    """Private authority input; content group membership is never included."""

    entry: reclassify.Entry
    job: str
    original_name: str
    provenance: Provenance


@dataclass(frozen=True)
class PageReference:
    key: str
    revision: str
    page: int


@dataclass(frozen=True)
class Similarity:
    proposal_id: str
    left: str
    right: str
    state: str


class CatalogError(RuntimeError):
    def __init__(self, report):
        super().__init__(report.message)
        self.notice = report


class _Unavailable(Exception):
    pass


class _Conflict(Exception):
    pass


def _encode(occurrence):
    data = asdict(occurrence)
    data["entry"]["path"] = str(occurrence.entry.path)
    return json.dumps(data, sort_keys=True)


def _decode(raw):
    data = json.loads(raw)
    item, origin = data["entry"], data["provenance"]
    item["path"], item["stamp"] = Path(item["path"]), tuple(item["stamp"])
    origin["pages"] = tuple(origin["pages"])
    return Occurrence(reclassify.Entry(**item), data["job"], data["original_name"],
                      Provenance(**origin))


_SCHEMA = """
CREATE TABLE catalog_scope (
    root TEXT NOT NULL, device TEXT NOT NULL, identity TEXT NOT NULL
);
CREATE TABLE contents (
    id TEXT PRIMARY KEY, digest TEXT NOT NULL, size INTEGER NOT NULL
);
CREATE INDEX content_candidates ON contents(digest, size);
CREATE TABLE occurrences (
    key TEXT PRIMARY KEY, job TEXT NOT NULL UNIQUE, location TEXT NOT NULL UNIQUE,
    content TEXT NOT NULL REFERENCES contents(id), metadata TEXT NOT NULL
);
CREATE INDEX occurrence_content ON occurrences(content);
CREATE TABLE proposals (
    id TEXT PRIMARY KEY, left_key TEXT NOT NULL REFERENCES occurrences(key),
    right_key TEXT NOT NULL REFERENCES occurrences(key),
    left_state TEXT NOT NULL, right_state TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending', 'accepted', 'declined')),
    UNIQUE(left_key, right_key, left_state, right_state)
);
"""


class Catalog:
    """Local trusted adapter. The application controls the DB, root and live rights.

    authorize(actor, actions, occurrences) decides the complete tuple together.
    Use one connection per worker and an exclusive application lease on the
    archive paths through verification, any move, and catalog publication.
    """

    def __init__(self, path, root, *, authorize, diagnostics=None, authorize_diagnostic=None):
        self._diagnostics = DiagnosticBuffer(diagnostics, authorize_diagnostic)
        self._root = root
        self._authorize = authorize
        self._db = None
        try:
            for location in (path, root):
                transfer._safe_path(location)
            identity = transfer._directory(root)
            transfer._directory(path.parent)
            transfer._require(root not in path.parents and path.parent != root)
            info = path.parent.lstat()
            # On Windows the application applies an equivalent private ACL.
            if os.name == "posix":
                transfer._require(info.st_uid == os.geteuid() and not info.st_mode & 0o077)
            for candidate in (path, *(path.with_name(path.name + suffix)
                                      for suffix in ("-journal", "-wal", "-shm"))):
                if transfer._entry(candidate) is not None:
                    transfer._single(candidate)
            self._db = sqlite3.connect(path)
            self._db.execute("PRAGMA foreign_keys=ON")
            version, = self._db.execute("PRAGMA user_version").fetchone()
            if version == 0:
                tables = self._db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                if tables:
                    raise _Conflict
                self._db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
                self._db.execute("INSERT INTO catalog_scope VALUES (?, ?, ?)",
                                 (str(root), *map(str, identity)))
                self._db.execute("PRAGMA user_version=1")
                self._db.commit()
            elif version != 1 or self._db.execute("SELECT * FROM catalog_scope").fetchall() != [
                    (str(root), *map(str, identity))]:
                raise _Conflict
            self._root_identity = identity
        except (_Conflict, sqlite3.Error, OSError, TypeError, ValueError, AttributeError):
            if self._db is not None:
                self._db.close()
            raise self._error("open_catalog", "catalog_unconfirmed") from None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._db.close()

    def read_diagnostic(self, actor, reference):
        return self._diagnostics.read(actor, reference)

    def _error(self, operation, reason, *, stage="catalog"):
        return CatalogError(notice(operation, reason, self._diagnostics, stage=stage))

    @contextmanager
    def _request(self, operation, *, write=False):
        with self._failures(operation), self._transaction(write=write):
            yield

    @contextmanager
    def _transaction(self, *, write):
        with self._db:
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield

    @contextmanager
    def _failures(self, operation, *, unconfirmed="catalog_unconfirmed"):
        try:
            yield
        except _Unavailable:
            raise ArchiveUnavailable(notice(operation, "unavailable", self._diagnostics,
                                            stage="admission")) from None
        except (_Conflict, sqlite3.IntegrityError):
            raise self._error(operation, "catalog_conflict") from None
        except (sqlite3.Error, OSError, TypeError, ValueError, KeyError, AttributeError):
            raise self._error(operation, unconfirmed) from None

    def _allowed(self, actor, actions, items):
        try:
            return (type(actor) is str and bool(actor.strip())
                    and self._authorize(actor, actions, items) is True)
        except Exception:
            return False

    def _admit(self, actor, actions, *items):
        if any(item is None for item in items) or not self._allowed(actor, actions, items):
            raise _Unavailable

    def _fetch(self, key):
        if not _identifier(key):
            return None
        row = self._db.execute("SELECT metadata FROM occurrences WHERE key=?", (key,)).fetchone()
        return _decode(row[0]) if row else None

    def _path(self, entry):
        transfer._safe_path(entry.path)
        transfer._require(self._root in entry.path.parents
                          and transfer._directory(self._root) == self._root_identity)
        transfer._directory(entry.path.parent)
        return entry.path

    def _verify(self, entry):
        path = self._path(entry)
        stamp = transfer._single(path)
        if stamp != entry.stamp or transfer._digest(path, stamp) != entry.revision:
            raise _Conflict

    def _same_bytes(self, first, second):
        # Both subjects were authorized before either candidate was opened.
        try:
            left, right = self._path(first), self._path(second)
            with transfer._open(left, "rb") as a, transfer._open(right, "rb") as b:
                if transfer._descriptor(a) != first.stamp or transfer._descriptor(b) != second.stamp:
                    return False
                while True:
                    block = a.read(transfer._CHUNK)
                    if block != b.read(transfer._CHUNK):
                        return False
                    if not block:
                        break
                return (transfer._descriptor(a) == transfer._single(left) == first.stamp
                        and transfer._descriptor(b) == transfer._single(right) == second.stamp)
        except OSError:
            return False

    def _check_collision(self, actor, item, *, registration):
        if registration:
            rows = self._db.execute("""
                SELECT metadata FROM occurrences WHERE key<>? AND (location=? OR job=?)
            """, (item.entry.key, str(item.entry.path).casefold(), item.job)).fetchall()
        else:
            rows = self._db.execute("SELECT metadata FROM occurrences WHERE location=? AND key<>?",
                                    (str(item.entry.path).casefold(), item.entry.key)).fetchall()
        if rows:
            self._admit(actor, ("read",), *(_decode(raw) for (raw,) in rows))
            raise _Conflict

    def register(self, actor, placement, *, job, provenance, year, supplier):
        """Register or confirm an approved placement from a trusted archive result."""
        with self._request("register_placement", write=True):
            item = self._registration(placement, job, provenance, year, supplier)
            return self._register(actor, item)

    def register_batch_document(self, actor, batch, approval_id, *, year, supplier):
        """Register only an already completed document under its current approval."""
        with self._failures("register_batch_document", unconfirmed="handoff_unconfirmed"):
            if type(batch) is not BatchArchive:
                raise _Unavailable
            try:
                with batch._confirmed_document(actor, approval_id) as (proof, confirm):
                    origin = Provenance(proof.source.key, proof.source.revision, proof.physical_pages)
                    item = self._registration(proof.placement, proof.job, origin, year, supplier)
                    with self._transaction(write=True):
                        entry = self._register(actor, item, reconcile_groups=False)
                        self._admit(actor, ("register",), item)
                        confirm()
                        return entry
            except PermissionError:
                raise _Unavailable from None
            except transfer.CopyError:
                raise self._error("register_batch_document", "handoff_unverified",
                                  stage="verify_placement") from None

    @staticmethod
    def _registration(placement, job, provenance, year, supplier):
        if (type(placement) is not archive.Placement or not _identifier(job)
                or type(provenance) is not Provenance):
            raise _Unavailable
        entry = placement.as_entry(pages=len(provenance.pages), year=year, supplier=supplier)
        return Occurrence(entry, job, entry.path.name, provenance)

    def _register(self, actor, item, *, reconcile_groups=True):
        self._admit(actor, ("register",), item)
        entry = item.entry
        previous = self._fetch(entry.key)
        if previous is not None and _encode(previous) != _encode(item):
            # Visibility of a colliding key cannot be inferred by a registrar.
            if not self._allowed(actor, ("read",), (previous,)):
                raise _Unavailable
            raise _Conflict
        self._check_collision(actor, item, registration=True)
        self._verify(entry)
        if previous is not None and not reconcile_groups:
            return entry
        groups = self._matching_groups(actor, item)
        current = self._db.execute("SELECT content FROM occurrences WHERE key=?", (entry.key,)).fetchone()
        if current:
            groups.add(current[0])
        content = min(groups) if groups else uuid4().hex
        if not groups:
            self._db.execute("INSERT INTO contents VALUES (?, ?, ?)", (content, entry.revision, entry.stamp[2]))
        if previous is None:
            self._db.execute("INSERT INTO occurrences VALUES (?, ?, ?, ?, ?)",
                             (entry.key, item.job, str(entry.path).casefold(), content, _encode(item)))
        for redundant in groups - {content}:
            self._db.execute("UPDATE occurrences SET content=? WHERE content=?", (content, redundant))
            self._db.execute("DELETE FROM contents WHERE id=?", (redundant,))
        return entry

    def _matching_groups(self, actor, item):
        rows = self._db.execute("""
            SELECT occurrences.content, occurrences.metadata
            FROM contents JOIN occurrences ON contents.id=occurrences.content
            WHERE contents.digest=? AND contents.size=? AND occurrences.key<>?
        """, (item.entry.revision, item.entry.stamp[2], item.entry.key)).fetchall()
        found = set()
        for content, raw in rows:
            candidate = _decode(raw)
            if (content not in found and self._allowed(actor, ("compare",), (item, candidate))
                    and self._same_bytes(item.entry, candidate.entry)):
                found.add(content)
        return found

    def inventory(self, actor, keys):
        """Return current entries for authorized, explicitly requested keys only."""
        with self._request("read_inventory"):
            if type(keys) is not tuple or any(not _identifier(key) for key in keys):
                raise _Unavailable
            results = []
            for key in dict.fromkeys(keys):
                item = self._fetch(key)
                if item is not None and self._allowed(actor, ("read",), (item,)):
                    results.append(item.entry)
            return tuple(results)

    def _page(self, actor, reference, actions):
        if type(reference) is not PageReference:
            raise _Unavailable
        item = self._fetch(reference.key)
        self._admit(actor, actions, item)
        if (reference.revision != item.entry.revision or type(reference.page) is not int
                or not 1 <= reference.page <= item.entry.pages):
            raise _Unavailable
        self._verify(item.entry)
        return item

    def resolve(self, actor, reference):
        """Resolve a stable page reference to a freshly verified location."""
        with self._request("resolve_page"):
            return self._page(actor, reference, ("read",)).entry.path

    def origins(self, actor, reference):
        with self._request("read_provenance"):
            origin = self._page(actor, reference, ("read", "provenance")).provenance
            return Provenance(origin.source, origin.revision, (origin.pages[reference.page - 1],))

    def apply_move(self, actor, move, receipt):
        """Apply a confirmed relocation or return once, after checking the journal."""
        with self._request("update_location", write=True):
            if type(move) is not reclassify.Move or type(receipt) is not reclassify.Receipt:
                raise _Unavailable
            prior = self._fetch(move.entry.key)
            self._admit(actor, ("read",), prior)
            new = replace(prior, entry=receipt.entry)
            self._admit(actor, ("update_location",), prior, new)
            if receipt.operation_id != move.operation_id or str(move.root) != str(self._root):
                raise _Conflict
            if reclassify._paths(move.root, move.journal, move.entry.path, move.destination) != move.parents:
                raise _Conflict
            record = reclassify._record(move)
            if not record or record["phase"] != "complete":
                raise _Conflict
            _, stamp = reclassify._check_destination(move, record)
            expected = replace(move.entry, path=move.destination, stamp=stamp,
                               rule=move.restored_rule or move.rule.version)
            self._path(expected)
            if receipt.entry != expected or str(receipt.entry.path) != str(expected.path):
                raise _Conflict
            if _encode(prior) == _encode(new):
                return receipt.entry
            if prior.entry != move.entry or str(prior.entry.path) != str(move.entry.path):
                raise _Conflict
            self._check_collision(actor, new, registration=False)
            self._db.execute("UPDATE occurrences SET location=?, metadata=? WHERE key=?",
                             (str(receipt.entry.path).casefold(), _encode(new), prior.entry.key))
            return receipt.entry

    def suggest(self, actor, first, second):
        """Record a caller-supplied similarity candidate requiring human review."""
        with self._request("propose_similarity", write=True):
            items = self._pair(actor, first, second, ("read", "propose_similarity"))
            left, right = (item.entry.key for item in items)
            states = tuple(transfer._key(_encode(item)) for item in items)
            if left == right or items[0].entry.revision == items[1].entry.revision:
                raise _Conflict
            row = self._db.execute("""
                SELECT id, state FROM proposals WHERE left_key=? AND right_key=? AND left_state=? AND right_state=?
            """, (left, right, *states)).fetchone()
            if row:
                return Similarity(row[0], left, right, row[1])
            proposal = uuid4().hex
            self._db.execute("INSERT INTO proposals VALUES (?, ?, ?, ?, ?, 'pending')",
                             (proposal, left, right, *states))
            return Similarity(proposal, left, right, "pending")

    def _pair(self, actor, first, second, actions):
        if not _identifier(first) or not _identifier(second):
            raise _Unavailable
        items = tuple(self._fetch(key) for key in sorted((first, second)))
        self._admit(actor, actions, *items)
        for item in items:
            self._verify(item.entry)
        return items

    def _proposal(self, actor, proposal, actions):
        if not _identifier(proposal):
            raise _Unavailable
        row = self._db.execute("""
            SELECT left_key, right_key, left_state, right_state, state FROM proposals WHERE id=?
        """, (proposal,)).fetchone()
        if row is None:
            raise _Unavailable
        left, right, left_state, right_state, state = row
        items = self._pair(actor, left, right, actions)
        if tuple(transfer._key(_encode(item)) for item in items) != (left_state, right_state):
            raise _Conflict
        return Similarity(proposal, left, right, state)

    def proposal(self, actor, proposal):
        with self._request("read_similarity"):
            return self._proposal(actor, proposal, ("read", "review_similarity"))

    def decide(self, actor, proposal, *, accept):
        with self._request("decide_similarity", write=True):
            item = self._proposal(actor, proposal, ("read", "decide_similarity"))
            if type(accept) is not bool:
                raise _Conflict
            state = "accepted" if accept else "declined"
            if item.state == state:
                return item
            if item.state != "pending":
                raise _Conflict
            self._db.execute("UPDATE proposals SET state=? WHERE id=?", (state, proposal))
            return replace(item, state=state)
