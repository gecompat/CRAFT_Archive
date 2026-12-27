"""Verify catalog completion of already registered synthetic scan outputs."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from craft_archive import transfer
from craft_archive.batches import BatchArchive, BatchSource, DocumentApproval
from craft_archive.catalog import Catalog, CatalogError
from craft_archive.diagnostics import ArchiveUnavailable
from craft_archive.scans import Page, ScanBatch


GROUPS = {"letter": (3, 1), "second": (2,)}
BINDING = "b" * 64
AREA = "a" * 64


class BatchCompletionTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name).resolve()
        source = home / "input.txt"
        source.write_bytes(b"synthetic scan")
        revision, stamp = transfer.inspect_source(source, authorize=lambda: True)
        self.source = BatchSource("batch", source, revision, stamp, 3)
        self.root, self.journal = home / "archive", home / "journal"
        for folder in (self.root, self.journal):
            folder.mkdir(mode=0o700)
        self.db = home / "catalog.sqlite"
        self.operation = uuid4().hex
        self.approvals = {}
        self.can_copy = True
        self.denied_catalog = set()
        self.bind()
        for letter in GROUPS:
            key = uuid4().hex
            output = f"synthetic reviewed {letter}".encode()
            self.approvals[key] = DocumentApproval(key, self.batch.layout, self.source, letter,
                                                   self.root / (letter + ".txt"), "review",
                                                   sha256(output).hexdigest(), output)
            self.assertEqual(self.batch.store("operator", key).status, "stored")
        self.addCleanup(self.assert_files, self.file_evidence())
        for owner, name in ((BatchArchive, "store"), (BatchArchive, "close"), (transfer, "_execute_locked")):
            guard = patch.object(owner, name, side_effect=AssertionError(name))
            mocked = guard.start()
            self.addCleanup(guard.stop)
            self.addCleanup(mocked.assert_not_called)

    def bind(self, groups=GROUPS, **review):
        scan = ScanBatch([Page(self.source.key, page, self.source.revision, page) for page in (1, 2, 3)],
                         (), authorize=lambda *_: False)
        scan.assign(groups, **review)
        self.batch = BatchArchive(scan, self.source, self.journal, current_source=lambda: self.source,
                                  load_approval=lambda actor, key: self.approvals.get(key)
                                  if actor == "operator" else None,
                                  authorize=lambda actor, source, approval, pages, actions:
                                  self.can_copy and actor == "operator" and source == self.source
                                  and pages == GROUPS[approval.letter] and actions == ("inspect", "copy"))

    def catalog(self, diagnostics=None):
        def authorize(actor, actions, items):
            return (actor == "operator" and actions == ("register",)
                    and all(item.entry.path.name not in self.denied_catalog for item in items))

        return Catalog(self.db, self.root, authorize=authorize, diagnostics=diagnostics,
                       authorize_diagnostic=lambda actor, _: actor == "diagnostician")

    def register(self, catalog, keys=None):
        for key in self.approvals if keys is None else keys:
            catalog.register_batch_document("operator", self.batch, key, year="2025", supplier="vendor")

    def documents(self):
        records = []
        for key in self.approvals:
            with self.batch._confirmed_document("operator", key) as (proof, _):
                records.append((key, proof.job, "2025", "vendor"))
        return tuple(records)

    def complete(self, catalog, documents, *, actor="operator", confirm_only=False,
                 before_commit=lambda: None, binding_digest=BINDING):
        return catalog.complete_batch(actor, self.batch, documents, operation_id=self.operation,
                                      area_key=AREA, binding_digest=binding_digest,
                                      confirm_only=confirm_only, before_commit=before_commit)

    def sql(self, sql, args=()):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            return conn.execute(sql, args).fetchall()

    def receipts(self):
        return self.sql("SELECT * FROM batch_completions")

    def file_evidence(self):
        paths = (self.source.path, *sorted(self.root.iterdir()), *sorted(self.journal.iterdir()))
        return {path: (path.lstat(), path.read_bytes()) for path in paths}

    def assert_files(self, expected):
        actual = self.file_evidence()
        self.assertEqual(actual.keys(), expected.keys())
        for path, (info, data) in actual.items():
            previous, original = expected[path]
            self.assertEqual((info.st_dev, info.st_ino, info.st_mtime_ns, data),
                             (previous.st_dev, previous.st_ino, previous.st_mtime_ns, original))

    def test_explicit_migration_preserves_legacy_registration_and_retry(self):
        documents = self.documents()
        with self.catalog() as catalog:
            self.register(catalog)
            with self.assertRaises(CatalogError):
                self.complete(catalog, documents)
        state = self.db.read_bytes()
        with self.catalog() as catalog:
            self.assertEqual(self.sql("PRAGMA user_version"), [(1,)])
            self.assertEqual(self.db.read_bytes(), state)
            self.assertFalse(self.sql("SELECT name FROM sqlite_master WHERE name='batch_completions'"))
            catalog.enable_batch_completion()
            catalog.enable_batch_completion()
            self.register(catalog)
            with self.assertRaises(ArchiveUnavailable):
                self.complete(catalog, documents, confirm_only=True)
            self.assertEqual(self.receipts(), [])
            receipt = self.complete(catalog, documents)
        self.assertRegex(receipt, r"^[0-9a-f]{32}$")
        self.bind()
        self.approvals = {fresh: replace(old, approval_id=fresh, layout=self.batch.layout)
                          for old in self.approvals.values() for fresh in (uuid4().hex,)}
        documents = self.documents()[::-1]
        with self.catalog() as catalog:
            self.assertEqual(self.complete(catalog, documents, confirm_only=True), receipt)
            self.assertEqual(self.complete(catalog, documents), receipt)
            with self.assertRaises(ArchiveUnavailable):
                self.complete(catalog, documents, binding_digest="c" * 64)
        self.assertEqual(self.sql("PRAGMA user_version"), [(2,)])
        self.assertEqual(len(self.receipts()), 1)
        self.assertEqual(self.sql("SELECT count(*) FROM occurrences"), [(2,)])

    def test_migration_rolls_back_ddl_and_rejects_unexpected_legacy_schema(self):
        with self.catalog() as catalog:
            def authorize(action, arg1, arg2, database, trigger):
                if action == sqlite3.SQLITE_PRAGMA and arg1 == "user_version" and arg2 == "2":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            catalog._db.set_authorizer(authorize)
            with self.assertRaises(CatalogError):
                catalog.enable_batch_completion()
            catalog._db.set_authorizer(None)
            self.assertEqual(self.sql("PRAGMA user_version"), [(1,)])
            self.assertFalse(self.sql("SELECT name FROM sqlite_master WHERE name='batch_completions'"))
            self.sql("DROP INDEX occurrence_content")
            with self.assertRaises(CatalogError):
                catalog.enable_batch_completion()
            self.assertEqual(self.sql("PRAGMA user_version"), [(1,)])
            self.assertFalse(self.sql("SELECT name FROM sqlite_master WHERE name='batch_completions'"))

    def test_manual_exception_opt_in_preserves_batch_completion_in_both_upgrade_orders(self):
        documents = self.documents()
        with self.catalog() as catalog:
            catalog.enable_batch_completion()
            self.register(catalog)
            receipt = self.complete(catalog, documents)
            self.assertFalse(catalog.manual_exceptions_enabled())
            catalog.enable_manual_exceptions()
        with self.catalog() as catalog:
            self.assertTrue(catalog.manual_exceptions_enabled())
            self.assertEqual(self.complete(catalog, documents, confirm_only=True), receipt)
            self.assertEqual(self.receipts()[0][-1], receipt)
        self.assertEqual(self.sql("PRAGMA user_version"), [(4,)])
        with Catalog(self.db, self.root, authorize=lambda actor, *_: actor == "operator") as catalog:
            ids = tuple(self.approvals)
            entries = tuple(catalog.register_batch_document("operator", self.batch, approval,
                                                            year="2025", supplier="vendor") for approval in ids)
            operation = uuid4().hex
            catalog.confirm_manual_exception("operator", self.batch, ids[0], key=entries[0].key,
                                             operation_id=operation, before_commit=lambda: True)
            with self.assertRaises(ArchiveUnavailable):
                catalog.confirm_manual_exception("operator", self.batch, ids[1], key=entries[1].key,
                    operation_id=operation, before_commit=lambda: self.fail("different occurrence for this operation"))
            self.assertEqual(self.sql("SELECT occurrence_key FROM manual_exceptions"), [(entries[0].key,)])

        self.db = self.db.with_name("exception-first.sqlite")
        with self.catalog() as catalog:
            catalog.enable_manual_exceptions()
            self.assertEqual(self.sql("PRAGMA user_version"), [(3,)])
            self.register(catalog)
            with self.assertRaises(CatalogError):
                self.complete(catalog, documents)
            catalog.enable_batch_completion()
            self.assertTrue(catalog.manual_exceptions_enabled())
            receipt = self.complete(catalog, documents)
        with self.catalog() as catalog:
            self.assertEqual(self.complete(catalog, documents, confirm_only=True), receipt)
        self.assertEqual(self.sql("PRAGMA user_version"), [(4,)])

    def test_missing_extra_and_hidden_occurrences_fail_without_disclosing_state(self):
        documents = self.documents()
        def broken_sink(_):
            raise OSError("private diagnostic detail")

        with self.catalog(broken_sink) as catalog:
            catalog.enable_batch_completion()
            self.register(catalog, (documents[0][0],))
            with self.assertRaises(ArchiveUnavailable) as missing:
                self.complete(catalog, documents)
            ref = missing.exception.notice.reference
            finding = catalog.read_diagnostic("diagnostician", ref)
            self.assertEqual((finding.operation, finding.cause), ("complete_batch", "catalog_set_unconfirmed"))
            self.assertIsNone(catalog.read_diagnostic("reader", ref))
            self.denied_catalog.add("second.txt")
            with self.assertRaises(ArchiveUnavailable) as hidden:
                self.complete(catalog, documents)
            self.assertEqual(str(hidden.exception), str(missing.exception))
            self.denied_catalog.clear()
            self.register(catalog, (documents[1][0],))
            self.sql("INSERT INTO occurrences SELECT 'extra','extra','extra',content,metadata "
                     "FROM occurrences ORDER BY key LIMIT 1")
            with self.assertRaises(ArchiveUnavailable) as extra:
                self.complete(catalog, documents)
            self.assertEqual(str(extra.exception), str(missing.exception))
            self.sql("DELETE FROM occurrences WHERE key='extra'")
            job = documents[1][1]
            self.sql("UPDATE occurrences SET job='wrong' WHERE job=?", (job,))
            with self.assertRaises(ArchiveUnavailable):
                self.complete(catalog, documents)
            self.assertEqual(self.receipts(), [])

    def test_partial_partition_or_wrong_expected_transfer_cannot_complete(self):
        documents = self.documents()
        with self.catalog() as catalog:
            catalog.enable_batch_completion()
            self.register(catalog)
            for invalid in (documents[:1], (documents[0], documents[0]),
                            ((documents[0][0], "1" * 64, "2025", "vendor"), documents[1])):
                with self.assertRaises(ArchiveUnavailable):
                    self.complete(catalog, invalid)
            self.bind({"letter": (3, 1)}, pending=(2,))
            with self.assertRaises(ArchiveUnavailable):
                self.complete(catalog, documents)
            self.assertEqual(self.receipts(), [])

    def test_final_authority_failure_rolls_back_and_retry_rechecks_current_rights(self):
        documents = self.documents()
        with self.catalog() as catalog:
            catalog.enable_batch_completion()
            self.register(catalog)

            def revoke():
                self.denied_catalog.add("second.txt")
                raise PermissionError

            with self.assertRaises(ArchiveUnavailable):
                self.complete(catalog, documents, before_commit=revoke)
            self.assertEqual(self.receipts(), [])
            self.denied_catalog.clear()

            def fail():
                raise RuntimeError("private callback failure")

            with self.assertRaises(CatalogError) as failed:
                self.complete(catalog, documents, before_commit=fail)
            self.assertNotIn("private", str(failed.exception))
            info = catalog.read_diagnostic("diagnostician", failed.exception.notice.reference)
            self.assertEqual((info.stage, info.cause), ("commit_check", "unknown"))
            self.assertEqual(self.receipts(), [])
            receipt = self.complete(catalog, documents)
            self.can_copy = False
            with self.assertRaises(ArchiveUnavailable):
                self.complete(catalog, documents, confirm_only=True)
            self.can_copy = True
            self.assertEqual(self.complete(catalog, documents, confirm_only=True), receipt)
            self.assertEqual(len(self.receipts()), 1)

    def test_concurrent_worker_cannot_pass_transfers_before_commit(self):
        documents = self.documents()
        with self.catalog() as catalog, ThreadPoolExecutor(max_workers=1) as pool:
            catalog.enable_batch_completion()
            self.register(catalog)

            def competing_worker():
                with self.catalog() as peer:
                    return self.complete(peer, documents[::-1])

            def compete():
                with self.assertRaises(ArchiveUnavailable):
                    pool.submit(competing_worker).result(timeout=10)
                self.assertEqual(self.receipts(), [])

            receipt = self.complete(catalog, documents, before_commit=compete)
            self.assertEqual(pool.submit(competing_worker).result(timeout=10), receipt)
            self.assertEqual(len(self.receipts()), 1)
