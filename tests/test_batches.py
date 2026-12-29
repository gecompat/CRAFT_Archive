"""Synthetic batch completion and safe diagnostic boundary checks."""

from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from craft_archive import archive, reclassify, transfer
from craft_archive.batches import BatchArchive, BatchSource, CloseApproval, DocumentApproval
from craft_archive.intake import Assignment, Intake
from craft_archive.scans import Page, ScanBatch, SheetEvidence


INITIAL = {"first": (1, 2, 3), "second": (4, 5), "third": (9, 10)}
COMPLETE = dict(INITIAL, fourth=(6, 7, 8))


class BatchTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name).resolve()
        source = home / "input.txt"
        self.data = b"fictional input with ten pages"
        source.write_bytes(self.data)
        self.root, self.journal = home / "stored", home / "journal"
        self.root.mkdir()
        self.journal.mkdir(mode=0o700)
        revision, stamp = transfer.inspect_source(source, authorize=lambda: True)
        self.source = BatchSource("batch", source, revision, stamp, 10)
        self.records = {}
        self.events = []
        self.rights = set(range(1, 11))
        self.delete = set(range(1, 11))
        self.scope = archive.RemovalScope(True, False, False, False)
        self.restart(INITIAL, pending=(6, 7, 8))

    def restart(self, letters, *, pending=(), exclude=(), sink=None, sheet_evidence=None):
        pages = [Page(self.source.key, i, self.source.revision, i,
                      uncertain=sheet_evidence is None and 6 <= i <= 8)
                 for i in range(1, 11)]
        self.scan = ScanBatch(pages, [], authorize=lambda *args: False, sheet_evidence=sheet_evidence)
        self.scan.assign(letters, pending=pending, exclude=exclude, resolved=True)
        self.batch = BatchArchive(self.scan, self.source, self.journal,
                                  current_source=lambda: self.source, load_approval=self.load,
                                  authorize=self.authorize, removal_scope=lambda *args: self.scope,
                                  diagnostics=self.events.append if sink is None else sink,
                                  authorize_diagnostic=lambda actor, reference: actor == "diagnostician")

    def load(self, actor, approval):
        return self.records.get(approval) if actor == "operator" else None

    def authorize(self, actor, source, approval, pages, actions):
        return (actor == "operator" and source == self.source and set(pages) <= self.rights
                and ("delete" not in actions or set(pages) <= self.delete))

    def approve(self, letter, *, output=None, rule="year"):
        data = output if output is not None else ("fictional " + letter).encode()
        approval = DocumentApproval(uuid4().hex, self.batch.layout, self.source, letter,
                                    self.root / (letter + ".txt"), rule, sha256(data).hexdigest(), data)
        self.records[approval.approval_id] = approval
        return approval.approval_id

    def close_approval(self, documents):
        approval = CloseApproval(uuid4().hex, self.batch.layout, self.source, tuple(documents))
        self.records[approval.approval_id] = approval
        return approval.approval_id

    def store(self, approval):
        return self.batch.store("operator", approval)

    def close(self, approval):
        return self.batch.close("operator", approval)

    def test_partial_batch_restart_closure_and_handoff(self):
        approvals = [self.approve(letter) for letter in INITIAL]
        first = [self.store(item) for item in approvals]
        self.assertTrue(all(result.status == "stored" for result in first))
        blocked = self.close(self.close_approval(approvals))
        self.assertEqual((blocked.status, blocked.reason), ("retained", "pending_pages"))
        self.assertNotIn("placement is confirmed", blocked.notice.message)
        self.assertEqual(self.source.path.read_bytes(), self.data)
        self.assertEqual(len(list(self.root.iterdir())), 3)

        self.restart(COMPLETE)
        self.assertEqual(self.store(approvals[0]).status, "unavailable")
        approvals = [self.approve(letter) for letter in COMPLETE]
        self.assertEqual([self.store(item) for item in approvals[:3]], first)
        finished = self.close_approval(approvals)
        not_ready = self.close(finished)
        self.assertEqual((not_ready.status, not_ready.reason), ("retained", "output_not_confirmed"))
        self.assertTrue(self.source.path.exists())
        fourth = self.store(approvals[3])
        self.assertEqual(fourth.status, "stored")
        entry = fourth.placement.as_entry(pages=3, year="2025", supplier="vendor")
        self.assertEqual(entry.path.read_bytes(), b"fictional fourth")
        self.assertEqual(sha256(entry.path.read_bytes()).hexdigest(), entry.revision)
        self.delete.remove(8)
        denied = self.close(finished)
        self.assertEqual((denied.status, denied.reason), ("retained", "removal_not_authorized"))
        self.assertTrue(self.source.path.exists())
        self.delete.add(8)
        self.assertEqual(self.close(finished).status, "archived")
        self.assertEqual(self.close(finished).status, "archived")
        self.assertFalse(self.source.path.exists())
        self.assertEqual(len(list(self.root.iterdir())), 4)

        (self.root / entry.year / entry.supplier).mkdir(parents=True)
        rule = reclassify.Rule("year-and-supplier", by_supplier=True)
        row, = reclassify.preview([entry], rule, self.root, self.journal,
                                  authorize=lambda entries, rule, root: frozenset({entry.key}))
        self.assertEqual(row.status, "proposed")
        moved = reclassify.execute(row.move, approved_id=row.move.operation_id,
                                   authorize=lambda *args: True, integrity=lambda *args: True)
        self.assertEqual((moved.entry.key, moved.entry.revision, moved.entry.stamp[:2]),
                         (entry.key, entry.revision, entry.stamp[:2]))
        self.assertFalse(entry.path.exists())

    def test_open_sheet_review_keeps_source_without_blocking_verified_placements(self):
        self.restart(COMPLETE, sheet_evidence=SheetEvidence(11))
        self.assertEqual(self.scan.sheet_review.issues, (("below_expectation", None),))
        approvals = [self.approve(letter) for letter in COMPLETE]
        stored = [self.store(item) for item in approvals]
        self.assertTrue(all(result.status == "stored" for result in stored))
        before = transfer.inspect_source(self.source.path, authorize=lambda: True)
        finish = self.close_approval(approvals)

        blocked = self.close(finish)
        self.assertEqual((blocked.status, blocked.reason), ("retained", "pending_sheet_review"))
        self.assertEqual(transfer.inspect_source(self.source.path, authorize=lambda: True), before)
        self.assertEqual(self.source.path.read_bytes(), self.data)
        self.assertEqual([self.store(item) for item in approvals], stored)
        diagnosis = self.batch.read_diagnostic("diagnostician", blocked.notice.reference)
        self.assertEqual((diagnosis.operation, diagnosis.cause),
                         ("close_batch", "unresolved_sheet_evidence"))
        self.assertIsNone(self.batch.read_diagnostic("reader", blocked.notice.reference))
        denied = self.batch.close("reader", finish)
        missing = self.batch.close("operator", uuid4().hex)
        self.assertEqual(denied, missing)
        self.assertEqual(denied.notice.message, missing.notice.message)

        # A reviewed correction is rebuilt with a new approved layout.
        self.restart(COMPLETE, sheet_evidence=SheetEvidence(10))
        self.assertEqual(self.close(finish).status, "unavailable")
        renewed = [self.approve(letter) for letter in COMPLETE]
        finish = self.close_approval(renewed)
        self.delete.clear()
        self.assertEqual(self.close(finish).reason, "removal_not_authorized")
        self.delete.update(range(1, 11))
        self.assertEqual(self.close(finish).status, "archived")
        self.assertFalse(self.source.path.exists())

    def test_scope_and_verified_targets_at_final_removal(self):
        self.restart(INITIAL, exclude=(6, 7, 8))
        approvals = [self.approve(letter) for letter in INITIAL]
        results = [self.store(item) for item in approvals]
        finished = self.close_approval(approvals)
        self.scope = archive.RemovalScope(True, True, False, False)
        retained = self.close(finished)
        self.assertEqual(retained.reason, "protected_source")
        self.assertNotIn("placement is confirmed", retained.notice.message)
        self.scope = archive.RemovalScope(True, False, False, False)

        def late_change(actor, source, approval, pages, actions):
            if "delete" in actions and transfer._entry(archive._receipt_path(anchor)):
                path = results[-1].placement.path
                replacement = path.with_suffix(".new")
                replacement.write_bytes(path.read_bytes())
                replacement.replace(path)
            return self.authorize(actor, source, approval, pages, actions)

        approved = self.records[approvals[0]]
        _, pages, layout = self.scan._archive_layout()
        anchor = self.batch._document("operator", approved, pages, layout, approved.layout)
        self.batch._authorize = late_change
        outcome = self.close(finished)
        self.assertEqual((outcome.status, outcome.reason), ("retained", "close_unconfirmed"))
        self.assertEqual(self.source.path.read_bytes(), self.data)

    def test_late_document_rights_loss_keeps_confirmed_shared_input(self):
        self.restart(INITIAL, exclude=(6, 7, 8))
        approvals = [self.approve(letter) for letter in INITIAL]
        for item in approvals:
            self.assertEqual(self.store(item).status, "stored")
        finish = self.close_approval(approvals)
        checks = []

        def revoke(actor, source, approval, pages, actions):
            if "delete" in actions:
                checks.append(actions)
            if isinstance(approval, DocumentApproval) and approval.letter == "third" and len(checks) == 2:
                return False
            return self.authorize(actor, source, approval, pages, actions)

        self.batch._authorize = revoke
        result = self.close(finish)
        self.assertEqual((result.status, result.reason), ("retained", "removal_not_authorized"))
        self.assertEqual(self.source.path.read_bytes(), self.data)
        self.assertEqual(len(list(self.root.iterdir())), 3)

    def test_reassignment_and_revocation_reject_late_output(self):
        approval = self.approve("first")
        self.rights.remove(2)
        self.assertEqual(self.store(approval).status, "unavailable")
        self.rights.add(2)
        self.scan.assign(COMPLETE, rotations={2: 90}, resolved=True)
        self.assertEqual(self.store(approval).status, "unavailable")
        self.assertFalse(list(self.root.iterdir()))
        fresh = self.approve("first")
        result = self.store(fresh)
        self.assertEqual(result.status, "stored")
        self.scan.assign(COMPLETE, rotations={2: 180}, resolved=True)
        changed = self.approve("first")
        self.assertEqual(self.store(changed).status, "review")
        self.assertEqual(result.placement.path.read_bytes(), b"fictional first")
        self.assertTrue(self.source.path.exists())

    def test_interruption_after_publication_reuses_target(self):
        approval = self.approve("first")
        finish = transfer._finish

        def pause(*args):
            finish(*args)
            raise OSError("private diagnostic detail")

        with patch.object(transfer, "_finish", pause):
            uncertain = self.store(approval)
        self.assertEqual(uncertain.status, "review")
        self.assertIsNone(uncertain.placement)
        stat = (self.root / "first.txt").stat()
        self.restart(INITIAL, pending=(6, 7, 8))
        result = self.store(self.approve("first"))
        self.assertEqual(result.status, "stored")
        self.assertEqual(stat.st_ino, result.placement.path.stat().st_ino)
        self.assertTrue(self.source.path.exists())

    def test_changed_approval_before_publication_preserves_staging_and_source(self):
        key = self.approve("first")
        approved = self.records[key]
        publish = transfer._publish

        def reassign(plan, record, integrity):
            self.records[key] = replace(approved, rule="changed-rule")
            return publish(plan, record, integrity)

        with patch.object(transfer, "_publish", reassign):
            result = self.store(key)
        self.assertEqual((result.status, result.reason, result.placement), ("review", "reconcile_storage", None))
        self.assertFalse(approved.target.exists())
        staged, = self.root.iterdir()
        self.assertEqual(staged.read_bytes(), approved.output)
        staged_stamp = staged.stat()
        self.assertEqual(self.source.path.read_bytes(), self.data)

        self.records[key] = approved
        result = self.store(key)
        self.assertEqual(result.status, "stored")
        self.assertEqual(result.placement.path.stat().st_ino, staged_stamp.st_ino)
        self.assertEqual(tuple(self.root.iterdir()), (approved.target,))
        self.assertEqual(transfer._single(self.source.path), self.source.stamp)
        self.assertEqual(self.source.path.read_bytes(), self.data)

    def test_revocation_after_publication_keeps_the_output_without_a_receipt(self):
        key = self.approve("first")
        approved = self.records[key]
        publish = transfer._publish

        def revoke(plan, record, integrity):
            publish(plan, record, integrity)
            self.rights.remove(2)

        with patch.object(transfer, "_publish", revoke):
            result = self.store(key)
        self.assertEqual((result.status, result.reason, result.placement), ("review", "reconcile_storage", None))
        stamp = approved.target.stat()
        self.assertEqual(approved.target.read_bytes(), approved.output)
        before = {path: (path.stat().st_ino, path.read_bytes())
                  for folder in (self.root, self.journal) for path in folder.iterdir()}

        self.restart(INITIAL, pending=(6, 7, 8))
        renewed = self.approve("first")
        denied = self.store(renewed)
        missing = self.store(uuid4().hex)
        self.assertEqual(denied, missing)
        self.assertEqual(denied.notice.message, missing.notice.message)
        with self.assertRaises(PermissionError), self.batch._confirmed_document("operator", renewed, existing_lock=True):
            self.fail("Revoked confirmation returned evidence")
        self.assertEqual({path: (path.stat().st_ino, path.read_bytes())
                          for folder in (self.root, self.journal) for path in folder.iterdir()}, before)
        self.assertEqual(self.source.path.read_bytes(), self.data)

        self.rights.add(2)
        result = self.store(renewed)
        self.assertEqual(result.status, "stored")
        self.assertEqual(result.placement.path.stat().st_ino, stamp.st_ino)
        self.assertEqual(tuple(self.root.iterdir()), (approved.target,))
        self.assertEqual(transfer._single(self.source.path), self.source.stamp)
        self.assertEqual(self.source.path.read_bytes(), self.data)

    def test_read_only_confirmation_rechecks_rights_after_target_verification(self):
        key = self.approve("first")
        original = self.store(key)
        self.assertEqual(original.status, "stored")
        before = {path: (path.stat().st_ino, path.read_bytes())
                  for folder in (self.root, self.journal) for path in folder.iterdir()}
        verify = archive._verified_target

        def revoke(plan, integrity):
            target = verify(plan, integrity)
            self.rights.remove(2)
            return target

        with (patch.object(archive, "_verified_target", revoke), self.assertRaises(PermissionError),
              self.batch._confirmed_document("operator", key, existing_lock=True)):
            self.fail("Revoked confirmation returned evidence")
        self.assertEqual({path: (path.stat().st_ino, path.read_bytes())
                          for folder in (self.root, self.journal) for path in folder.iterdir()}, before)
        self.assertEqual(transfer._single(self.source.path), self.source.stamp)
        self.assertEqual(self.source.path.read_bytes(), self.data)

    def test_read_only_confirmation_checks_live_lock_before_returning(self):
        key = self.approve("first")
        self.assertEqual(self.store(key).status, "stored")
        (self.journal / "unrelated.lock").write_bytes(b"fictional independent lock")
        before = {path: (path.stat().st_ino, path.read_bytes())
                  for folder in (self.root, self.journal) for path in folder.iterdir()}
        read_only_lock = transfer._read_only_file_lock
        valid = True

        @contextmanager
        def lock(path):
            with read_only_lock(path) as verify:
                def verify_identity():
                    verify()
                    if not valid:
                        raise transfer.CopyError("Synthetic lock identity change.")

                yield verify_identity

        with patch.object(transfer, "_read_only_file_lock", lock):
            with self.batch._confirmed_document("operator", key, existing_lock=True) as (_, confirm):
                confirm()
                valid = False
                with self.assertRaisesRegex(transfer.CopyError, "Synthetic lock identity change"):
                    confirm()

        self.assertEqual({path: (path.stat().st_ino, path.read_bytes())
                          for folder in (self.root, self.journal) for path in folder.iterdir()}, before)
        self.assertEqual(transfer._single(self.source.path), self.source.stamp)
        self.assertEqual(self.source.path.read_bytes(), self.data)

    def test_source_replacement_and_unapproved_bytes(self):
        item = self.approve("first")
        self.records[item] = replace(self.records[item], output=b"unreviewed data")
        self.assertEqual(self.store(item).reason, "invalid_output")
        replacement = self.source.path.with_suffix(".new")
        replacement.write_bytes(self.data)
        replacement.replace(self.source.path)
        self.assertEqual(self.store(self.approve("first")).status, "review")
        self.assertFalse(list(self.root.iterdir()))
        self.assertEqual(self.source.path.read_bytes(), self.data)

    def test_missing_and_hidden_are_indistinguishable_and_sink_failure_is_safe(self):
        hidden = self.approve("first")
        missing = uuid4().hex
        responses = [self.batch.store("reader", key) for key in (hidden, missing)]
        self.assertEqual(responses[0], responses[1])
        self.assertEqual(responses[0].notice.message, responses[1].notice.message)
        for event, response in zip(self.events, responses):
            self.assertEqual(event.reference, response.notice.reference)
            self.assertEqual((event.component, event.operation, event.category),
                             ("archive", "store_document", "access_or_assignment"))
            self.assertEqual(event.message, response.notice.message)
            self.assertNotIn(hidden, repr(event))

        def broken(event):
            raise RuntimeError("private diagnostic sink failure")

        self.restart(INITIAL, pending=(6, 7, 8), sink=broken)
        outcome = self.batch.store("reader", missing)
        self.assertEqual(outcome.notice.message, responses[0].notice.message)
        event = self.batch.read_diagnostic("diagnostician", outcome.notice.reference)
        self.assertEqual(event.reference, outcome.notice.reference)
        self.assertIsNone(self.batch.read_diagnostic("reader", outcome.notice.reference))
        self.assertIsNone(self.batch.read_diagnostic("reader", missing))
        self.assertTrue(self.source.path.exists())
        self.assertFalse(list(self.root.iterdir()))


class FileDiagnosticsTests(unittest.TestCase):
    def test_no_sink_has_authorized_bounded_diagnosis(self):
        intake = Intake(lambda key: None, lambda *args: False,
                        authorize_diagnostic=lambda actor, ref: actor == "diagnostician")
        with self.assertRaises(PermissionError) as first:
            intake.resume_archive("reader", uuid4().hex)
        ref = first.exception.notice.reference
        self.assertEqual(intake.read_diagnostic("diagnostician", ref).cause, "unavailable")
        self.assertIsNone(intake.read_diagnostic("reader", ref))
        for _ in range(64):
            with self.assertRaises(PermissionError) as recent:
                intake.resume_archive("reader", uuid4().hex)
        self.assertIsNone(intake.read_diagnostic("diagnostician", ref))
        self.assertIsNotNone(intake.read_diagnostic("diagnostician", recent.exception.notice.reference))

    def test_failed_local_diagnosis_does_not_offer_an_unavailable_reference(self):
        intake = Intake(lambda key: None, lambda *args: False)
        with patch.object(intake._diagnostics, "record", side_effect=RuntimeError):
            with self.assertRaises(PermissionError) as outcome:
                intake.resume_archive("reader", uuid4().hex)
        self.assertIsNone(outcome.exception.notice.reference)
        self.assertIn("Archive request unavailable", outcome.exception.notice.message)

    def test_file_completion_reports_same_safe_message_and_private_category(self):
        with TemporaryDirectory() as temp:
            home = Path(temp).resolve()
            source = home / "input"
            source.write_bytes(b"synthetic file")
            target, journal = home / "target", home / "journal"
            journal.mkdir(mode=0o700)
            revision, _ = transfer.inspect_source(source, authorize=lambda: True)
            item = Assignment("input", source, "year", revision, action="archive", targets=(target,))
            events = []
            intake = Intake(lambda key: item, lambda *args: True, diagnostics=events.append)
            preview = intake.prepare("operator", intake.observe("operator", "input"), journal)
            with patch.object(transfer, "_execute_locked", side_effect=OSError("sensitive/raw error")):
                outcome = intake.execute("operator", preview)
            self.assertEqual(outcome.status, "review")
            event, = events
            self.assertEqual(event.reference, outcome.notice.reference)
            self.assertEqual((event.operation, event.category, event.cause),
                             ("complete_file", "storage", "unknown"))
            self.assertEqual(event.message, outcome.notice.message)
            self.assertNotIn("sensitive", repr(event))
            self.assertTrue(source.exists())
