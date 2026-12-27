"""Exercise an approved batch-to-catalog handoff without starting a transfer."""

from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from craft_archive import reclassify, transfer
from craft_archive.batches import BatchArchive, BatchSource, DocumentApproval
from craft_archive.catalog import Catalog, CatalogError, PageReference
from craft_archive.diagnostics import ArchiveUnavailable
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

    def test_manual_exception_reconciles_exact_commit_without_changing_original_reads(self):
        approval, placement = self.deposit()
        operation = uuid4().hex
        read_occurrences = []

        def authorize(actor, actions, occurrences):
            if actions == ("read",):
                read_occurrences.extend(occurrences)
            return self.catalog_rights(actor, actions, occurrences)

        def confirm(catalog, *, status=False, original=approval):
            return catalog.confirm_manual_exception("operator", self.batch, original, key=placement.key,
                operation_id=operation, before_commit=lambda: True, confirm_only=status)

        def inventory(catalog, *, project=False):
            return catalog.inventory_area("operator", authorize_area=lambda *_: True,
                                          include_manual_exceptions=project)

        files = (self.source.path, self.target, *self.journal.iterdir())
        stable = {path: (transfer._single(path), path.read_bytes()) for path in files}
        with Catalog(self.db, self.root, authorize=authorize) as catalog:
            initial = self.handoff(catalog, approval)
            self.assertFalse(catalog.manual_exceptions_enabled())
            self.assertEqual(inventory(catalog, project=True), (initial,))
            with self.assertRaises(ArchiveUnavailable):
                confirm(catalog)
            catalog.enable_manual_exceptions()
            catalog.enable_manual_exceptions()
            with self.assertRaises(ArchiveUnavailable):
                confirm(catalog, status=True)
            transaction = catalog._transaction

            @contextmanager
            def lost_reply(*, write):
                with transaction(write=write):
                    yield
                if write:
                    raise PermissionError("synthetic commit acknowledgement lost")

            with patch.object(catalog, "_transaction", lost_reply), self.assertRaises(CatalogError):
                confirm(catalog)

        self.restart_batch()
        current_approval = self.approve()
        with Catalog(self.db, self.root, authorize=authorize, read_only=True) as catalog:
            self.assertTrue(catalog.manual_exceptions_enabled())
            with self.assertRaises(ArchiveUnavailable):
                confirm(catalog, status=True)
            receipt = confirm(catalog, status=True, original=current_approval)
            self.assertRegex(receipt, r"^[0-9a-f]{32}$")
            self.assertEqual(catalog.inventory("operator", (placement.key,)), (initial,))
            self.assertEqual(inventory(catalog), (initial,))
            entries = inventory(catalog, project=True)
            self.assertEqual(entries, (replace(initial, manual=True),))
            reviews = reclassify.preview(entries, reclassify.Rule("revised", by_supplier=True), self.root,
                                         self.journal, authorize=lambda *_: frozenset((placement.key,)))
            self.assertEqual((reviews[0].status, reviews[0].move), ("manual", None))
        self.assertTrue(read_occurrences)
        self.assertTrue(all(item.entry == initial for item in read_occurrences))
        with self.catalog() as catalog:
            self.assertEqual(confirm(catalog, original=current_approval), receipt)
            self.assertEqual(self.handoff(catalog, current_approval), initial)
        self.assertEqual(set(files), {self.source.path, self.target, *self.journal.iterdir()})
        self.assertEqual({path: (transfer._single(path), path.read_bytes()) for path in files}, stable)

    def test_manual_exception_requires_current_rights_and_an_existing_transfer_lock(self):
        approval, placement = self.deposit()
        operation = uuid4().hex
        actions = ("read", "confirm_manual_exception")
        decisions = iter((True, True, False))

        def authorize(actor, requested, occurrences):
            if requested == actions and actor == "operator":
                return next(decisions)
            return self.catalog_rights(actor, requested, occurrences)

        def confirm(catalog, *, actor="operator", key=placement.key, status=False, before_commit=lambda: True):
            return catalog.confirm_manual_exception(actor, self.batch, approval, key=key, operation_id=operation,
                                                    before_commit=before_commit, confirm_only=status)

        with Catalog(self.db, self.root, authorize=authorize) as catalog:
            initial = self.handoff(catalog, approval)
            catalog.enable_manual_exceptions()
            with self.assertRaises(ArchiveUnavailable) as revoked:
                confirm(catalog, before_commit=lambda: self.fail("revoked right must stop before commit"))
            with self.assertRaises(ArchiveUnavailable) as foreign:
                confirm(catalog, actor="outsider")
            with self.assertRaises(ArchiveUnavailable) as absent:
                confirm(catalog, key="missing")
            self.assertEqual(str(revoked.exception), str(foreign.exception))
            self.assertEqual(str(revoked.exception), str(absent.exception))
        with self.catalog() as catalog:
            with self.assertRaises(ArchiveUnavailable):
                confirm(catalog, before_commit=lambda: False)
            with self.assertRaises(ArchiveUnavailable):
                confirm(catalog, status=True)
            lock, = self.journal.glob("*.lock")
            with transfer._read_only_file_lock(lock), self.assertRaises(ArchiveUnavailable):
                confirm(catalog)
            lock.unlink()
            with self.assertRaises(ArchiveUnavailable):
                confirm(catalog)
            self.assertFalse(lock.exists())
            self.assertEqual(catalog.inventory_area("operator", authorize_area=lambda *_: True,
                                                    include_manual_exceptions=True), (initial,))
        self.assert_deposit(placement.stamp)

    def test_manual_exception_rejects_proof_of_a_different_registered_location(self):
        approval, original = self.deposit()
        other = self.approve()
        alternate = self.root / "other.txt"
        self.approvals[other] = replace(self.approvals[other], target=alternate)
        self.assertEqual(self.batch.store("operator", other).status, "stored")
        with self.catalog() as catalog:
            item = self.handoff(catalog, other)
            catalog.enable_manual_exceptions()
            with self.assertRaises(ArchiveUnavailable):
                catalog.confirm_manual_exception("operator", self.batch, approval, key=item.key,
                    operation_id=uuid4().hex, before_commit=lambda: self.fail("different filing"))
            self.assertEqual(catalog.inventory_area("operator", authorize_area=lambda *_: True,
                                                    include_manual_exceptions=True), (item,))
        self.assertEqual(item.path, alternate)
        self.assertEqual(alternate.read_bytes(), self.payload)
        self.assertEqual(self.target.read_bytes(), self.payload)
        self.assertEqual(transfer._single(self.target), original.stamp)
        self.assertEqual(self.source.path.read_bytes(), self.original)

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
