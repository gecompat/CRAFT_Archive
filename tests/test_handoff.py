"""Exercise an approved batch-to-catalog handoff without starting a transfer."""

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
from craft_archive.catalog import Catalog, CatalogError, PageReference
from craft_archive.scans import Page, ScanBatch


class HandoffTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name).resolve()
        source = home / "input.txt"
        self.original = b"fictional scan, three observed pages"
        source.write_bytes(self.original)
        revision, stamp = transfer.inspect_source(source, authorize=lambda: True)
        self.source = self.live_source = BatchSource("batch", source, revision, stamp, 3)
        self.root, self.journal = home / "archive", home / "journal"
        for folder in (self.root, self.journal):
            folder.mkdir(mode=0o700)
        self.db = home / "catalog.sqlite"
        self.target = self.root / "letter.txt"
        self.payload = b"fictional reviewed output for two pages"
        self.approvals = {}
        self.can_copy = True
        self.allowed_order = (3, 1)
        self.can_register = True
        self.seen = []
        self.restart_batch()

    def restart_batch(self):
        revision = self.source.revision
        self.scan = ScanBatch([Page(self.source.key, i, revision, i) for i in (1, 2, 3)], [],
                              authorize=lambda *args: False)
        self.scan.assign({"letter": (3, 1)}, pending=(2,))
        self.batch = BatchArchive(self.scan, self.source, self.journal,
                                  current_source=lambda: self.live_source,
                                  load_approval=lambda actor, key: self.approvals.get(key)
                                  if actor == "operator" else None,
                                  authorize=self.archive_rights)

    def archive_rights(self, actor, source, approval, pages, actions):
        return (actor == "operator" and source == self.source and pages == self.allowed_order
                and actions == ("inspect", "copy") and self.can_copy)

    def catalog_rights(self, actor, actions, occurrences):
        if actor != "operator":
            return False
        if actions == ("register",):
            item, = occurrences
            self.seen.append(item)
            return self.can_register and item.provenance.pages == (3, 1)
        return True

    def catalog(self, diagnostics=None):
        return Catalog(self.db, self.root, authorize=self.catalog_rights, diagnostics=diagnostics,
                       authorize_diagnostic=lambda actor, ref: actor == "diagnostician")

    def approve(self):
        key = uuid4().hex
        self.approvals[key] = DocumentApproval(key, self.batch.layout, self.source, "letter",
                                               self.target, "review", sha256(self.payload).hexdigest(),
                                               self.payload)
        return key

    def deposit(self):
        key = self.approve()
        result = self.batch.store("operator", key)
        self.assertEqual(result.status, "stored")
        return key, result.placement

    def handoff(self, catalog, approval, actor="operator"):
        return catalog.register_batch_document(actor, self.batch, approval, year="2025", supplier="vendor")

    def assert_deposit(self, stamp):
        self.assertEqual(transfer.inspect_source(self.target, authorize=lambda: True)[1], stamp)
        self.assertEqual(self.target.read_bytes(), self.payload)
        self.assertEqual(self.source.path.read_bytes(), self.original)
        self.assertEqual(list(self.root.iterdir()), [self.target])

    def test_completed_journal_required_even_for_identical_existing_bytes(self):
        approval = self.approve()
        with self.catalog() as catalog:
            with self.assertRaises(CatalogError):
                self.handoff(catalog, approval)
            self.assertFalse(self.target.exists())
            self.assertFalse(list(self.journal.iterdir()))
            self.target.write_bytes(self.payload)
            self.assertFalse(list(self.journal.iterdir()))
            with self.assertRaises(CatalogError) as failure:
                self.handoff(catalog, approval)
            event = catalog.read_diagnostic("diagnostician", failure.exception.notice.reference)
            self.assertEqual(event.cause, "placement_unverified")
            self.assertEqual(catalog.inventory("operator", ("missing",)), ())
        self.assertEqual(self.target.read_bytes(), self.payload)
        self.assertFalse(list(self.journal.iterdir()))

    def test_verified_order_and_exact_retry_after_reopen_with_current_rights(self):
        approval, placement = self.deposit()
        with self.catalog() as catalog:
            initial = self.handoff(catalog, approval)
            self.assertEqual(catalog.origins("operator", PageReference(initial.key, initial.revision, 1)).pages, (3,))
            self.assertEqual(catalog.origins("operator", PageReference(initial.key, initial.revision, 2)).pages, (1,))
        original_job = self.seen[0].job
        self.restart_batch()
        fresh = self.approve()
        with self.catalog() as catalog:
            with self.assertRaises(PermissionError):
                self.handoff(catalog, approval)
            self.can_copy = False
            with self.assertRaises(PermissionError):
                self.handoff(catalog, fresh)
            self.can_copy = True
            self.can_register = False
            with self.assertRaises(PermissionError):
                self.handoff(catalog, fresh)
            self.can_register = True
            with patch.object(catalog, "_matching_groups", side_effect=AssertionError("unexpected comparison")):
                self.assertEqual(self.handoff(catalog, fresh), initial)
            self.assertEqual(catalog.inventory("operator", (initial.key,)), (initial,))
        self.assertEqual({item.job for item in self.seen}, {original_job})
        self.assert_deposit(placement.stamp)

    def test_target_replacement_with_same_bytes_and_new_source_revision_are_refused(self):
        approval, placement = self.deposit()
        with self.catalog() as catalog:
            self.live_source = replace(self.source, revision=sha256(b"new source revision").hexdigest())
            with self.assertRaises(PermissionError):
                self.handoff(catalog, approval)
            self.live_source = self.source
            replacement = self.target.with_suffix(".new")
            replacement.write_bytes(self.payload)
            replacement.replace(self.target)
            with self.assertRaises(CatalogError):
                self.handoff(catalog, approval)
            self.assertEqual(catalog.inventory("operator", (placement.key,)), ())
        self.assertEqual(self.target.read_bytes(), self.payload)
        self.assertEqual(self.source.path.read_bytes(), self.original)

    def test_current_approval_for_changed_page_order_cannot_reuse_old_deposit(self):
        old, placement = self.deposit()
        self.scan.assign({"letter": (1, 3)}, pending=(2,))
        self.allowed_order = (1, 3)
        fresh = self.approve()
        with self.catalog() as catalog:
            with self.assertRaises(PermissionError):
                self.handoff(catalog, old)
            with self.assertRaises(CatalogError) as failure:
                self.handoff(catalog, fresh)
            event = catalog.read_diagnostic("diagnostician", failure.exception.notice.reference)
            self.assertEqual(event.cause, "placement_unverified")
            self.assertEqual(catalog.inventory("operator", (placement.key,)), ())
        self.assert_deposit(placement.stamp)

    def test_source_disappearance_refuses_registration_without_touching_target(self):
        approval, placement = self.deposit()
        self.source.path.unlink()
        with self.catalog() as catalog:
            with self.assertRaises(CatalogError):
                self.handoff(catalog, approval)
            self.assertEqual(catalog.inventory("operator", (placement.key,)), ())
        self.assertEqual(transfer.inspect_source(self.target, authorize=lambda: True)[1], placement.stamp)
        self.assertFalse(self.source.path.exists())

    def test_late_revocation_rolls_back_the_candidate_entry(self):
        approval, placement = self.deposit()
        with self.catalog() as catalog:
            real_register = catalog._register

            def revoke_after_write(*args, **kwargs):
                entry = real_register(*args, **kwargs)
                self.approvals.pop(approval)
                return entry

            with patch.object(catalog, "_register", revoke_after_write):
                with self.assertRaises(PermissionError):
                    self.handoff(catalog, approval)
            self.assertEqual(catalog.inventory("operator", (placement.key,)), ())
            self.assertEqual(self.handoff(catalog, self.approve()).key, placement.key)
        self.assert_deposit(placement.stamp)

    def test_catalog_failure_preserves_placement_and_has_safe_diagnostic_with_failed_sink(self):
        approval, placement = self.deposit()

        def broken_sink(_):
            raise OSError("synthetic private sink failure")

        with self.catalog(broken_sink) as catalog:
            real_register = catalog._register

            def fail_after_write(*args, **kwargs):
                real_register(*args, **kwargs)
                raise sqlite3.OperationalError("synthetic private catalog failure")

            with patch.object(catalog, "_register", fail_after_write):
                with self.assertRaises(CatalogError) as failure:
                    self.handoff(catalog, approval)
            report = failure.exception.notice
            event = catalog.read_diagnostic("diagnostician", report.reference)
            self.assertEqual((event.component, event.operation, event.cause),
                             ("archive", "register_batch_document", "unknown"))
            self.assertEqual(event.message, report.message)
            self.assertIsNone(catalog.read_diagnostic("reader", report.reference))
            self.assertNotIn(approval, repr(event))
            self.assertNotIn(str(self.target), repr(event))
            self.assertNotIn("private", repr(event))
            self.assertEqual(catalog.inventory("operator", (placement.key,)), ())
        self.assert_deposit(placement.stamp)
        with self.catalog() as catalog:
            self.assertEqual(self.handoff(catalog, approval).key, placement.key)

    def test_non_sqlite_catalog_failure_after_write_keeps_catalog_diagnosis(self):
        approval, placement = self.deposit()
        with self.catalog() as catalog:
            real_register = catalog._register

            def fail_after_write(*args, **kwargs):
                real_register(*args, **kwargs)
                raise ValueError("synthetic private decoding error")

            with patch.object(catalog, "_register", fail_after_write):
                with self.assertRaises(CatalogError) as failure:
                    self.handoff(catalog, approval)
            report = failure.exception.notice
            event = catalog.read_diagnostic("diagnostician", report.reference)
            self.assertEqual((event.operation, event.stage, event.category, event.cause),
                             ("register_batch_document", "catalog", "catalog", "unknown"))
            self.assertNotIn("decoding error", repr(event))
            self.assertEqual(catalog.inventory("operator", (placement.key,)), ())
        self.assert_deposit(placement.stamp)
        with self.catalog() as catalog:
            self.assertEqual(self.handoff(catalog, approval).key, placement.key)

    def test_hidden_and_missing_approvals_share_the_same_public_response(self):
        approval, placement = self.deposit()
        with self.catalog() as catalog:
            messages = []
            for key in (approval, uuid4().hex):
                with self.assertRaises(PermissionError) as failure:
                    self.handoff(catalog, key, actor="reader")
                messages.append(str(failure.exception))
            self.assertEqual(messages[0], messages[1])
            self.assertEqual(catalog.inventory("operator", (placement.key,)), ())
        self.assert_deposit(placement.stamp)
