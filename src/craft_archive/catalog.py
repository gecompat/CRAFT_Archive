"""Private, metadata-only catalog for explicitly registered archive placements."""

from contextlib import ExitStack, contextmanager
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


class _CompletionUnavailable(_Unavailable):
    def __init__(self, reason):
        self.reason = reason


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

_COMPLETION_SCHEMA = """
CREATE TABLE batch_completions (
    area_key TEXT NOT NULL, operation_id TEXT NOT NULL,
    binding_digest TEXT NOT NULL, evidence_digest TEXT NOT NULL,
    receipt TEXT NOT NULL UNIQUE,
    PRIMARY KEY (area_key, operation_id)
)
"""

_EXCEPTION_SCHEMA = """
CREATE TABLE manual_exceptions (
    occurrence_key TEXT NOT NULL PRIMARY KEY REFERENCES occurrences(key),
    operation_id TEXT NOT NULL UNIQUE,
    actor TEXT NOT NULL,
    occurrence_digest TEXT NOT NULL,
    receipt TEXT NOT NULL UNIQUE
)
"""

_COMPLETION_UPGRADES = {1: 2, 3: 4}
_EXCEPTION_UPGRADES = {1: 3, 2: 4}
_SCHEMA_EXTENSIONS = {1: (), 2: (_COMPLETION_SCHEMA,), 3: (_EXCEPTION_SCHEMA,),
                      4: (_COMPLETION_SCHEMA, _EXCEPTION_SCHEMA)}


def _hex_id(value, size):
    return type(value) is str and len(value) == size and re.fullmatch(r"[0-9a-f]+", value)


def _completion_inputs(documents, operation_id, area_key, binding_digest, confirm_only, before_commit):
    if (not _hex_id(operation_id, 32) or not _hex_id(area_key, 64)
            or not _hex_id(binding_digest, 64) or type(confirm_only) is not bool
            or not callable(before_commit) or type(documents) is not tuple or not documents):
        raise _Unavailable
    fields = {}
    jobs = set()
    for row in documents:
        if type(row) is not tuple or len(row) != 4:
            raise _Unavailable
        approval_id, job, year, supplier = row
        if (not _hex_id(approval_id, 32) or not _hex_id(job, 64)
                or approval_id in fields or job in jobs
                or type(year) is not str or type(supplier) is not str):
            raise _Unavailable
        fields[approval_id] = (job, year, supplier)
        jobs.add(job)
    return fields


class Catalog:
    """Local trusted adapter. The application controls the DB, root and live rights.

    authorize(actor, actions, occurrences) decides the complete tuple together.
    Use one connection per worker and an exclusive application lease on the
    archive paths through verification, any move, and catalog publication.
    """

    def __init__(self, path, root, *, authorize, diagnostics=None, authorize_diagnostic=None,
                 read_only=False):
        """With read_only=True, pin an existing clean rollback-mode catalog.

        Hold the application's archive-area lease through close. The reader
        acquires a SQLite read snapshot and refuses WAL and rollback journals.
        Other workers must use that lease for journal-mode or path changes.
        """
        self._diagnostics = DiagnosticBuffer(diagnostics, authorize_diagnostic)
        self._root = root
        self._authorize = authorize
        self._db = None
        self._snapshot = None
        try:
            if type(read_only) is not bool:
                raise _Unavailable
            for location in (path, root):
                transfer._safe_path(location)
            identity = transfer._directory(root)
            transfer._directory(path.parent)
            transfer._require(root not in path.parents and path.parent != root)
            info = path.parent.lstat()
            # On Windows the application applies an equivalent private ACL.
            if os.name == "posix":
                transfer._require(info.st_uid == os.geteuid() and not info.st_mode & 0o077)
            if read_only:
                self._snapshot = (path, transfer._directory(path.parent), self._rollback_stamp(path))
                self._db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)
            else:
                for candidate in (path, *self._sidecars(path)):
                    if transfer._entry(candidate) is not None:
                        transfer._single(candidate)
                self._db = sqlite3.connect(path)
            self._db.execute("PRAGMA foreign_keys=ON")
            if read_only:
                self._db.execute("BEGIN")
            version, = self._db.execute("PRAGMA user_version").fetchone()
            if version == 0 and not read_only:
                tables = self._db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                if tables:
                    raise _Conflict
                self._db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
                self._db.execute("INSERT INTO catalog_scope VALUES (?, ?, ?)",
                                 (str(root), *map(str, identity)))
                self._db.execute("PRAGMA user_version=1")
                self._db.commit()
            elif version not in _SCHEMA_EXTENSIONS or self._db.execute("SELECT * FROM catalog_scope").fetchall() != [
                    (str(root), *map(str, identity))]:
                raise _Conflict
            elif version != 1 or read_only:
                self._check_schema(version)
            self._root_identity = identity
            if read_only:
                self._verify_snapshot()
        except (_Unavailable, _Conflict, sqlite3.Error, OSError, TypeError, ValueError, AttributeError):
            if self._db is not None:
                self._db.close()
            raise self._error("open_catalog", "catalog_unconfirmed") from None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._db.close()

    @staticmethod
    def _sidecars(path):
        return tuple(path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm"))

    @classmethod
    def _rollback_stamp(cls, path):
        stamp = transfer._single(path)
        if any(transfer._entry(part) is not None for part in cls._sidecars(path)):
            raise _Unavailable
        with transfer._open(path, "rb") as stream:
            if transfer._descriptor(stream) != stamp:
                raise _Unavailable
            header = stream.read(20)
            if (header[:16] != b"SQLite format 3\0" or header[18:20] != b"\x01\x01"
                    or transfer._descriptor(stream) != stamp):
                raise _Unavailable
        if transfer._single(path) != stamp:
            raise _Unavailable
        return stamp

    def _verify_snapshot(self):
        if self._snapshot is None or not self._db.in_transaction:
            raise _Unavailable
        path, parent, stamp = self._snapshot
        if (transfer._directory(path.parent) != parent
                or transfer._directory(self._root) != self._root_identity
                or self._rollback_stamp(path) != stamp):
            raise _Unavailable

    def verify_snapshot(self):
        """Reconfirm the protected read-only snapshot before delivering results."""
        with self._failures("verify_catalog_snapshot"):
            self._verify_snapshot()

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
        if self._snapshot is not None:
            if write:
                raise _Unavailable
            self._verify_snapshot()
            yield
            self._verify_snapshot()
            return
        with self._db:
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield

    @contextmanager
    def _failures(self, operation, *, unconfirmed="catalog_unconfirmed"):
        try:
            yield
        except _CompletionUnavailable as error:
            raise ArchiveUnavailable(notice(operation, error.reason, self._diagnostics,
                                            stage="verification")) from None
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

    def register_confirmed_archive(self, actor, confirmation, *, key, provenance, year, supplier,
                                   before_commit, confirm_only=False):
        """Register one verified whole-file placement or read back its exact row.

        The trusted application supplies an unentered context that yields
        the retained ArchiveResult and its live recheck. Keep the area and
        authority bound through return. The context must hold the original
        transfer lock. Supply the approved stable occurrence key, complete
        one-based source pages and classification from the application.
        Readback also requires current read access to that occurrence.
        before_commit must confirm the same live authority without reentry.
        """
        operation = "register_confirmed_archive"
        commit_attempted = False
        with self._failures(operation):
            if (not _identifier(key) or type(provenance) is not Provenance
                    or type(confirm_only) is not bool or not callable(before_commit)
                    or not callable(getattr(confirmation, "__enter__", None))
                    or not callable(getattr(confirmation, "__exit__", None))):
                raise _Unavailable
            try:
                with confirmation as proof:
                    if type(proof) is not tuple or len(proof) != 2:
                        raise _Unavailable
                    result, recheck = proof
                    if (type(result) is not archive.ArchiveResult or type(result.placement) is not archive.Placement
                            or result.status != "retained" or result.reason != "requested_retention"
                            or not _hex_id(result.operation_id, 64) or not callable(recheck)
                            or provenance.revision != result.placement.revision
                            or any(page != index for index, page in enumerate(provenance.pages, 1))):
                        raise _Unavailable
                    placement = replace(result.placement, key=key)
                    item = self._registration(placement, result.operation_id, provenance, year, supplier)
                    with self._transaction(write=not confirm_only):
                        if confirm_only:
                            self._admit(actor, ("register",), item)
                            self._admit(actor, ("read",), item)
                        else:
                            self._register(actor, item, reconcile_groups=False, compare=False)
                        self._confirm_registered(item)
                        self._path(item.entry)
                        if recheck() is not True:
                            raise _Unavailable
                        self._admit(actor, ("register",), item)
                        if confirm_only:
                            self._admit(actor, ("read",), item)
                        try:
                            approved = before_commit()
                        except PermissionError:
                            raise _Unavailable from None
                        except Exception:
                            raise self._error(operation, "catalog_unconfirmed", stage="commit_check") from None
                        if approved is not True:
                            raise _Unavailable
                        commit_attempted = not confirm_only
                        return item.entry
            except (PermissionError, transfer.CopyError):
                if commit_attempted:
                    raise self._error(operation, "catalog_unconfirmed", stage="commit") from None
                raise _Unavailable from None

    def _confirm_registered(self, item):
        entry = item.entry
        row = self._db.execute("""
            SELECT o.job, o.location, o.metadata, c.digest, c.size
            FROM occurrences AS o JOIN contents AS c ON c.id=o.content
            WHERE o.key=?
        """, (entry.key,)).fetchone()
        if row != (item.job, str(entry.path).casefold(), _encode(item), entry.revision, entry.stamp[2]):
            raise _Unavailable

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

    def _check_schema(self, version):
        if version not in _SCHEMA_EXTENSIONS:
            raise _Conflict
        expected = (_SCHEMA, *_SCHEMA_EXTENSIONS[version])
        statements = self._db.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*'"
        ).fetchall()
        if {" ".join(sql.split()) for sql, in statements} != {
                " ".join(sql.split()) for schema in expected for sql in schema.split(";") if sql.strip()}:
            raise _Conflict

    def enable_batch_completion(self):
        """Explicitly enable completion on the supported local catalog schema."""
        self._enable_feature("enable_batch_completion", _COMPLETION_SCHEMA, _COMPLETION_UPGRADES)

    def enable_manual_exceptions(self):
        """Enable confirmed exceptions on a separately authorized local catalog."""
        self._enable_feature("enable_manual_exceptions", _EXCEPTION_SCHEMA, _EXCEPTION_UPGRADES)

    def _enable_feature(self, operation, schema, upgrades):
        with self._request(operation, write=True):
            version, = self._db.execute("PRAGMA user_version").fetchone()
            self._check_schema(version)
            if (self._db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                    or self._db.execute("PRAGMA foreign_key_check").fetchone() is not None
                    or self._db.execute("SELECT * FROM catalog_scope").fetchall() != [
                        (str(self._root), *map(str, transfer._directory(self._root)))]):
                raise _Conflict
            if version in upgrades:
                self._db.execute(schema)
                self._db.execute(f"PRAGMA user_version={upgrades[version]}")

    def complete_batch(self, actor, batch, documents, *, operation_id, area_key, binding_digest,
                       confirm_only, before_commit):
        """Confirm the full registered partition under the caller's live area lease."""
        operation = "complete_batch"
        with self._failures(operation, unconfirmed="completion_unconfirmed"), ExitStack() as locks:
            if type(batch) is not BatchArchive:
                raise _Unavailable
            fields = _completion_inputs(documents, operation_id, area_key, binding_digest,
                                        confirm_only, before_commit)
            try:
                pages, layout, approvals = batch._completion_documents(actor, tuple(fields))
                items, checks = [], []
                for approval in approvals:
                    job, year, supplier = fields[approval.approval_id]
                    proof, confirm = locks.enter_context(
                        batch._confirmed_document(actor, approval.approval_id, expected=approval))
                    if proof.job != job:
                        raise _CompletionUnavailable("completion_evidence")
                    origin = Provenance(proof.source.key, proof.source.revision, proof.physical_pages)
                    items.append(self._registration(proof.placement, proof.job, origin, year, supplier))
                    checks.append(confirm)
                self._admit_completion(actor, items)
                for item in items:
                    self._path(item.entry)
            except PermissionError:
                raise _Unavailable from None
            except transfer.CopyError:
                raise _CompletionUnavailable("completion_evidence") from None

            source = approvals[0].source
            expected = [(item.entry.key, item.job, str(item.entry.path).casefold(), _encode(item),
                         item.entry.revision, item.entry.stamp[2]) for item in items]
            source_data = asdict(source)
            source_data["path"] = str(source.path)
            evidence_digest = transfer._key([source_data, [asdict(page) for page in pages],
                                             asdict(layout), sorted(expected)])
            with self._transaction(write=True):
                version, = self._db.execute("PRAGMA user_version").fetchone()
                if _COMPLETION_SCHEMA not in _SCHEMA_EXTENSIONS[version]:
                    raise self._error(operation, "completion_disabled", stage="catalog")
                rows = self._db.execute("""
                    SELECT o.key, o.job, o.location, o.metadata, c.digest, c.size
                    FROM occurrences AS o LEFT JOIN contents AS c ON c.id=o.content
                    WHERE json_extract(o.metadata,'$.provenance.source')=?
                """, (source.key,)).fetchall()
                if sorted(rows) != sorted(expected):
                    raise _CompletionUnavailable("completion_coverage")
                receipt = self._completion_receipt(area_key, operation_id, binding_digest,
                                                   evidence_digest, confirm_only)
                self._completion_commit_check(actor, items, checks, before_commit)
                return receipt

    def _admit_completion(self, actor, items):
        for item in items:
            self._admit(actor, ("register",), item)

    def _completion_receipt(self, area_key, operation_id, binding_digest, evidence_digest, confirm_only):
        row = self._db.execute("""
            SELECT binding_digest, evidence_digest, receipt FROM batch_completions
            WHERE area_key=? AND operation_id=?
        """, (area_key, operation_id)).fetchone()
        if row is not None:
            if row[:2] != (binding_digest, evidence_digest) or not _hex_id(row[2], 32):
                raise _CompletionUnavailable("completion_receipt")
            return row[2]
        if confirm_only:
            raise _CompletionUnavailable("completion_receipt")
        receipt = uuid4().hex
        self._db.execute("INSERT INTO batch_completions VALUES (?, ?, ?, ?, ?)",
                         (area_key, operation_id, binding_digest, evidence_digest, receipt))
        return receipt

    def _completion_commit_check(self, actor, items, checks, before_commit):
        try:
            for confirm in checks:
                confirm()
        except PermissionError:
            raise _Unavailable from None
        except transfer.CopyError:
            raise _CompletionUnavailable("completion_evidence") from None
        self._admit_completion(actor, items)
        try:
            if before_commit() is False:
                raise PermissionError
        except PermissionError:
            raise _Unavailable from None
        except Exception:
            raise self._error("complete_batch", "completion_unconfirmed", stage="commit_check") from None

    def confirm_manual_exception(self, actor, batch, approval_id, *, key, operation_id, before_commit,
                                 confirm_only=False):
        """Confirm one exception for an already filed batch output and return its opaque receipt.

        Hold the application's exclusive area lease through the call. The final
        callback must confirm the exact current approval under an authority
        lease held through return. An exact replay still needs current rights
        and the original transfer proof. A status check never inserts a row.
        """
        operation = "confirm_manual_exception"
        actions = ("read", operation)
        with self._failures(operation):
            if (type(batch) is not BatchArchive or not _hex_id(approval_id, 32)
                    or not _hex_id(operation_id, 32) or operation_id == "0" * 32
                    or type(confirm_only) is not bool or not callable(before_commit)):
                raise _Unavailable
            with self._transaction(write=False):
                initial = self._fetch(key)
                self._admit(actor, actions, initial)
                if not self._manual_exceptions_enabled():
                    raise _Unavailable
            commit_attempted = False
            try:
                with batch._confirmed_document(actor, approval_id, existing_lock=True) as (proof, confirm):
                    with self._transaction(write=not confirm_only):
                        item = self._fetch(key)
                        self._admit(actor, actions, item)
                        origin = Provenance(proof.source.key, proof.source.revision, proof.physical_pages)
                        placement = self._registration(proof.placement, proof.job, origin,
                                                       item.entry.year, item.entry.supplier)
                        registration = _encode(item)
                        if registration != _encode(initial) or registration != _encode(placement):
                            raise _Unavailable
                        self._path(item.entry)
                        identity = (key, operation_id, actor, transfer._key(registration))
                        receipt = self._manual_receipt(identity, confirm_only)
                        confirm()
                        self._admit(actor, actions, item)
                        try:
                            approved = before_commit()
                        except PermissionError:
                            raise _Unavailable from None
                        except Exception:
                            raise self._error(operation, "catalog_unconfirmed", stage="commit_check") from None
                        if approved is not True:
                            raise _Unavailable
                        commit_attempted = not confirm_only
                        return receipt
            except (PermissionError, transfer.CopyError):
                if commit_attempted:
                    raise self._error(operation, "catalog_unconfirmed", stage="commit") from None
                raise _Unavailable from None

    def manual_exceptions_enabled(self):
        """Report whether this catalog snapshot has explicitly opted in."""
        with self._request("manual_exceptions_enabled"):
            return self._manual_exceptions_enabled()

    def _manual_exceptions_enabled(self):
        version, = self._db.execute("PRAGMA user_version").fetchone()
        return _EXCEPTION_SCHEMA in _SCHEMA_EXTENSIONS[version]

    def _manual_receipt(self, identity, confirm_only):
        key, operation_id = identity[:2]
        rows = self._db.execute("""
            SELECT occurrence_key, operation_id, actor, occurrence_digest, receipt
            FROM manual_exceptions WHERE occurrence_key=? OR operation_id=?
        """, (key, operation_id)).fetchall()
        if rows:
            if len(rows) != 1 or rows[0][:-1] != identity or not _hex_id(rows[0][-1], 32):
                raise _Unavailable
            return rows[0][-1]
        if confirm_only:
            raise _Unavailable
        receipt = uuid4().hex
        self._db.execute("INSERT INTO manual_exceptions VALUES (?, ?, ?, ?, ?)", (*identity, receipt))
        return receipt

    @staticmethod
    def _registration(placement, job, provenance, year, supplier):
        if (type(placement) is not archive.Placement or not _identifier(job)
                or type(provenance) is not Provenance):
            raise _Unavailable
        entry = placement.as_entry(pages=len(provenance.pages), year=year, supplier=supplier)
        return Occurrence(entry, job, entry.path.name, provenance)

    def _register(self, actor, item, *, reconcile_groups=True, compare=True):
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
        groups = self._matching_groups(actor, item) if compare else set()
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

    def inventory_area(self, actor, *, authorize_area, include_manual_exceptions=False):
        """Return readable occurrences in this catalog's bound archive root.

        The trusted authorize_area(actor, catalog, root) callback must confirm the
        same current authorization for this request before and after the read.
        The existing occurrence callback must use that authorization and return
        an explicit boolean for each read decision.
        Manual exceptions affect only the explicitly requested preview
        projection. The authorization callback still sees the original row.
        """
        operation = "read_area_inventory"

        def confirm_scope():
            try:
                confirmed = (authorize_area(actor, self, self._root) is True
                             and transfer._directory(self._root) == self._root_identity)
            except Exception:
                confirmed = False
            if not confirmed:
                raise _Unavailable

        with self._failures(operation):
            if (type(actor) is not str or not actor.strip() or not callable(authorize_area)
                    or type(include_manual_exceptions) is not bool):
                raise _Unavailable
            confirm_scope()
            with self._transaction(write=False):
                results = []
                if include_manual_exceptions and self._manual_exceptions_enabled():
                    rows = self._db.execute("""
                        SELECT o.key, o.metadata, e.occurrence_digest, e.receipt
                        FROM occurrences AS o LEFT JOIN manual_exceptions AS e ON e.occurrence_key=o.key
                        ORDER BY o.key
                    """)
                else:
                    rows = self._db.execute("SELECT key, metadata, NULL, NULL FROM occurrences ORDER BY key")
                for key, raw, exception, receipt in rows:
                    item = _decode(raw)
                    try:
                        allowed = self._authorize(actor, ("read",), (item,))
                    except PermissionError:
                        raise _Unavailable from None
                    except Exception:
                        raise self._error(operation, "catalog_unconfirmed", stage="authorization") from None
                    if type(allowed) is not bool:
                        raise self._error(operation, "catalog_unconfirmed", stage="authorization")
                    if allowed:
                        entry = item.entry
                        transfer._safe_path(entry.path)
                        if key != entry.key or self._root not in entry.path.parents:
                            raise self._error(operation, "catalog_unconfirmed", stage="verification")
                        if exception is not None:
                            if exception != transfer._key(_encode(item)) or not _hex_id(receipt, 32):
                                raise _Conflict
                            self._verify(entry)
                            entry = replace(entry, manual=True)
                        results.append(entry)
                confirm_scope()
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
