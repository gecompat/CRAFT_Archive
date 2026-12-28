"""Confirm single-file archive results using only fictional local files."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from craft_archive import archive, reclassify, transfer
from craft_archive.archive import RemovalScope
from craft_archive.diagnostics import ArchiveUnavailable
from craft_archive.intake import Assignment, Intake, IntakeError
from craft_archive.permissions import Permissions


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        home = Path(directory.name).resolve()
        self.source = home / "incoming"
        self.root = home / "archive"
        self.target = self.root / "2025" / "scan.txt"
        self.target.parent.mkdir(parents=True)
        self.journal = home / "journal"
        self.journal.mkdir(mode=0o700)
        self.original = b"page1:90 page2:0"
        self.corrected = b"page1:0 page2:0"
        self.source.write_bytes(self.original)
        self.rights = Permissions()
        self.addCleanup(self.rights.__exit__)
        self.approved = {}
        self.scope = RemovalScope(exclusive=True, protected=False, shared=False, needed=False)

    def start(self):
        return Intake(lambda key: self.item if key == self.item.key else None, self.rights,
                      removal_scope=lambda actor, assignment, plan: self.scope,
                      approved_archive=lambda actor, approval_id: self.approved.get((actor, approval_id)))

    def assign(self, *, keep=False, corrected=None):
        self.item = Assignment("scan", self.source, "by-year", sha256(self.original).hexdigest(),
                               action="archive", targets=(self.target,), keep_source=keep,
                               corrected_revision=sha256(corrected).hexdigest() if corrected else None)
        self.rights.register(self.item, 2)
        for action in (("inspect", "copy") if keep else ("inspect", "copy", "move", "delete")):
            self.rights.set_file("operator", self.item, action, (1, 2))
        self.intake = self.start()
        self.receipt = self.intake.observe("operator", "scan")

    def prepare(self, corrected=None, *, approve=True):
        preview = self.intake.prepare("operator", self.receipt, self.journal, corrected=corrected)
        if approve:
            self.approved["operator", preview.approval_id] = preview
        return preview

    def resume(self, preview):
        return self.start().resume_archive("operator", preview.approval_id)

    def placement_inventory(self):
        return {path: (transfer._single(path), path.read_bytes())
                for path in (self.source, *self.target.parent.iterdir(), *self.journal.iterdir())}

    def test_corrected_only(self):
        self.assign(corrected=self.corrected)
        for wrong in (None, self.original):
            with self.assertRaises(IntakeError):
                self.prepare(wrong)
        preview = self.prepare(self.corrected)
        self.assertEqual(self.source.read_bytes(), self.original)
        result = self.intake.execute("operator", preview)
        self.assertEqual(result.status, "archived")
        self.assertEqual(result.placement.revision, self.item.corrected_revision)
        self.assertFalse(self.source.exists())
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])
        self.assertEqual(self.target.read_bytes(), self.corrected)
        self.assertEqual(self.resume(preview), result)

    def test_optional_retention(self):
        self.assign(keep=True, corrected=self.corrected)
        result = self.intake.execute("operator", self.prepare(self.corrected))
        self.assertEqual((result.status, result.reason), ("retained", "requested_retention"))
        self.assertEqual(result.placement.path, self.target)
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(self.target.read_bytes(), self.corrected)

    def test_confirmed_archive_holds_the_existing_lock_and_leaves_every_file_unchanged(self):
        self.assign(keep=True)
        preview = self.prepare()
        completed = self.intake.execute("operator", preview)
        self.assertEqual(completed.status, "retained")
        before = self.placement_inventory()
        with patch.object(transfer, "_execute_locked", side_effect=AssertionError("unexpected transfer")):
            with self.start().confirmed_archive("operator", preview.approval_id) as (observed, recheck):
                self.assertEqual(observed, completed)
                self.assertIs(recheck(), True)
                with self.assertRaises(transfer.CopyError), transfer._file_lock(
                        transfer._journal(preview.transfer).with_suffix(".lock")):
                    self.fail("the existing journal lock was released")
        with self.assertRaises(ArchiveUnavailable):
            recheck()
        self.assertEqual(self.placement_inventory(), before)

    def test_confirmed_archive_requires_a_completed_existing_transfer(self):
        self.assign(keep=True)
        preview = self.prepare()
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                if interrupted:
                    with patch.object(transfer, "_publish", side_effect=OSError("interrupted publication")):
                        self.assertEqual(self.intake.execute("operator", preview).status, "review")
                    self.assertEqual(transfer._record(preview.transfer)["phase"], "prepared")
                before = self.placement_inventory()
                with self.assertRaises(ArchiveUnavailable), self.start().confirmed_archive("operator", preview.approval_id):
                    self.fail("an unfinished transfer returned a placement")
                self.assertEqual(self.placement_inventory(), before)
                self.assertFalse(self.target.exists())

    def test_confirmed_archive_rejects_an_equal_bytes_replacement_target(self):
        self.assign(keep=True)
        preview = self.prepare()
        completed = self.intake.execute("operator", preview)
        replacement = self.target.with_suffix(".replacement")
        replacement.write_bytes(self.original)
        replacement.replace(self.target)
        self.assertNotEqual(transfer._single(self.target)[:2], completed.placement.stamp[:2])
        before = self.placement_inventory()
        with self.assertRaises(ArchiveUnavailable), self.start().confirmed_archive("operator", preview.approval_id):
            self.fail("an unrelated target returned a placement")
        self.assertEqual(self.placement_inventory(), before)

    def test_confirmed_archive_rechecks_current_rights_and_the_exact_approval(self):
        self.assign(keep=True)
        preview = self.prepare()
        self.assertEqual(self.intake.execute("operator", preview).status, "retained")
        before = self.placement_inventory()
        with self.start().confirmed_archive("operator", preview.approval_id) as (_, recheck):
            self.rights.set_file("operator", self.item, "copy", (1,))
            with self.assertRaises(ArchiveUnavailable) as revoked:
                recheck()
            self.rights.set_file("operator", self.item, "copy", (1, 2))
            read_digest = transfer._digest

            def revoke_after_read(path, stamp):
                result = read_digest(path, stamp)
                if path == self.source:
                    self.rights.set_file("operator", self.item, "copy", (1,))
                return result

            with patch.object(transfer, "_digest", revoke_after_read), self.assertRaises(ArchiveUnavailable):
                recheck()
            self.rights.set_file("operator", self.item, "copy", (1, 2))
            del self.approved["operator", preview.approval_id]
            with self.assertRaises(ArchiveUnavailable) as missing:
                recheck()
            self.assertEqual(str(revoked.exception), str(missing.exception))
        with self.assertRaises(ArchiveUnavailable), self.start().confirmed_archive("reader", preview.approval_id):
            self.fail("a foreign approval returned a placement")
        self.assertEqual(self.placement_inventory(), before)

    def test_retained_correction_reconciles_after_lost_confirmation(self):
        self.assign(keep=True, corrected=self.corrected)
        preview = self.prepare(self.corrected)
        original_stamp = transfer._single(self.source)
        verify_target = archive._verified_target

        def lose_confirmation(plan, integrity):
            verify_target(plan, integrity)
            self.assertEqual(transfer._record(plan)["phase"], "complete")
            raise OSError("lost confirmation")

        def inventory():
            return {path: (transfer._single(path), path.read_bytes())
                    for path in (self.source, *self.target.parent.iterdir(), *self.journal.iterdir())}

        with patch.object(archive, "_try_remove") as remove:
            with patch.object(archive, "_verified_target", lose_confirmation):
                uncertain = self.intake.execute("operator", preview)
            self.assertEqual((uncertain.status, uncertain.reason), ("review", "reconcile_storage"))
            self.assertIsNone(uncertain.placement)
            self.assertEqual(list(self.target.parent.iterdir()), [self.target])
            self.assertEqual(transfer._single(self.source), original_stamp)
            self.assertEqual(self.source.read_bytes(), self.original)
            self.assertEqual(self.target.read_bytes(), self.corrected)
            completed = inventory()

            with patch.object(transfer, "_publish") as publish:
                with self.assertRaises(PermissionError):
                    self.start().resume_archive("reader", preview.approval_id)
                self.assertEqual(inventory(), completed)
                result = self.resume(preview)
                self.assertEqual((result.status, result.reason), ("retained", "requested_retention"))
                self.assertEqual(result.operation_id, uncertain.operation_id)
                self.assertEqual(result.placement, archive.Placement(
                    self.item.key, self.item.rule, self.target, self.item.corrected_revision,
                    completed[self.target][0]))
                self.assertEqual(self.resume(preview), result)
            publish.assert_not_called()
        remove.assert_not_called()
        self.assertEqual(inventory(), completed)

    def test_protected_shared_needed_and_unconfirmed_sources_stay(self):
        self.assign()
        preview = self.prepare()
        cases = (("protected", True, "protected_source"), ("shared", True, "shared_source"),
                 ("needed", True, "source_still_needed"),
                 ("exclusive", False, "exclusive_control_unconfirmed"))
        original_scope = self.scope
        inode = None
        for field, value, reason in cases:
            with self.subTest(field=field):
                self.scope = replace(original_scope, **{field: value})
                result = self.intake.execute("operator", preview)
                self.assertEqual((result.status, result.reason), ("retained", reason))
                inode = inode or result.placement.stamp[:2]
                self.assertEqual(result.placement.stamp[:2], inode)
                self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_copy_only_preview_cannot_gain_removal_after_review(self):
        self.assign()
        self.rights.set_file("operator", self.item, "delete", (1,))
        preview = self.prepare()
        self.assertEqual(preview.retention_reason, "removal_not_authorized")
        self.rights.set_file("operator", self.item, "delete", (1, 2))
        copied = self.intake.execute("operator", preview)
        self.assertEqual(copied.status, "retained")
        self.assertEqual(self.resume(preview), copied)
        self.assertTrue(self.source.exists())
        approved_removal = self.prepare()
        self.assertIsNone(approved_removal.retention_reason)
        archived = self.intake.execute("operator", approved_removal)
        self.assertEqual(archived.status, "archived")
        self.assertEqual(archived.placement, copied.placement)
        self.assertFalse(self.source.exists())

    def test_resume_rejects_unapproved_and_client_generated_plans(self):
        self.assign()
        preview = self.prepare(approve=False)
        with self.assertRaises(PermissionError):
            self.resume(preview)
        with self.assertRaises(PermissionError):
            self.start().resume_archive("operator", preview)
        with self.assertRaises(IntakeError):
            self.intake.execute("operator", replace(preview))
        self.approved["operator", preview.approval_id] = preview
        with self.assertRaises(PermissionError):
            self.start().resume_archive("reader", preview.approval_id)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.resume(preview).status, "archived")

    def test_conflict(self):
        self.assign()
        preview = self.prepare()
        self.target.write_bytes(b"unrelated")
        result = self.intake.execute("operator", preview)
        self.assertEqual(result.status, "review")
        self.assertIsNone(result.placement)
        self.assertEqual(self.target.read_bytes(), b"unrelated")
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_missing_page_right(self):
        self.assign()
        preview = self.prepare()
        for action in ("move", "delete"):
            self.rights.set_file("operator", self.item, action, (1,))
            result = self.intake.execute("operator", preview)
            self.assertEqual((result.status, result.reason), ("retained", "removal_not_authorized"))
            self.assertEqual(result.placement.path, self.target)
            self.rights.set_file("operator", self.item, action, (1, 2))
        self.rights.set_file("operator", self.item, "copy", (1,))
        with self.assertRaises(PermissionError):
            self.resume(preview)
        self.assertEqual(self.source.read_bytes(), self.original)

    def interrupt(self):
        self.assign()
        preview = self.prepare()
        unlink = Path.unlink

        def fail(path, *args, **kwargs):
            if path == self.source:
                self.assertEqual(self.target.read_bytes(), self.original)
                raise OSError("locked")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail):
            result = self.intake.execute("operator", preview)
        self.assertEqual((result.status, result.reason), ("retained", "source_removal_failed"))
        self.assertEqual(self.source.read_bytes(), self.original)
        return preview

    def test_retry_after_locked_source(self):
        preview = self.interrupt()
        stamp = self.target.stat()
        result = self.resume(preview)
        self.assertEqual(result.status, "archived")
        self.assertEqual(self.target.stat().st_ino, stamp.st_ino)
        self.assertFalse(self.source.exists())

    def test_same_bytes_at_replaced_destination_block_cleanup(self):
        preview = self.interrupt()
        replacement = self.target.with_suffix(".new")
        replacement.write_bytes(self.original)
        replacement.replace(self.target)
        result = self.resume(preview)
        self.assertEqual(result.status, "review")
        self.assertIsNone(result.placement)
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_same_bytes_at_replaced_source_block_cleanup(self):
        preview = self.interrupt()
        replacement = self.source.with_suffix(".new")
        replacement.write_bytes(self.original)
        replacement.replace(self.source)
        result = self.resume(preview)
        self.assertEqual(result.status, "review")
        self.assertIsNone(result.placement)
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_revocation_after_publication(self):
        self.assign()
        preview = self.prepare()

        def authorize(actor, item, actions):
            if self.target.exists():
                self.rights.set_file(actor, item, "delete", (1,))
            return self.rights(actor, item, actions)

        self.intake._authorize = authorize
        result = self.intake.execute("operator", preview)
        self.assertEqual((result.status, result.reason), ("retained", "removal_not_authorized"))
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_late_replacement_is_preserved_and_removal_rights_are_checked_three_times(self):
        decisions = []

        def authorize(actor, item, actions):
            if "delete" in actions:
                decisions.append(actions)
                if self.target.exists():
                    replacement = self.source.with_suffix(".new")
                    replacement.write_bytes(self.original)
                    replacement.replace(self.source)
            return self.rights(actor, item, actions)

        self.assign()
        self.intake._authorize = authorize
        preview = self.prepare()
        result = self.intake.execute("operator", preview)
        self.assertEqual(len(decisions), 3)
        self.assertEqual(result.status, "review")
        self.assertIsNone(result.placement)
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_interruption_after_publication_before_copy_confirmation(self):
        self.assign()
        preview = self.prepare()
        finish = transfer._finish

        def interrupt_after_finish(*args):
            finish(*args)
            raise OSError("lost copy response")

        with patch.object(transfer, "_finish", interrupt_after_finish):
            result = self.intake.execute("operator", preview)
        self.assertEqual(result.status, "review")
        self.assertIsNone(result.placement)
        self.assertTrue(self.source.exists())
        stamp = self.target.stat()
        result = self.resume(preview)
        self.assertEqual(result.status, "archived")
        self.assertEqual(self.target.stat().st_ino, stamp.st_ino)

    def test_missing_source_after_uncertain_removal_requires_review(self):
        self.assign()
        preview = self.prepare()
        save = archive._save

        def lost_receipt(plan, scope_id, previous, phase, check):
            if phase == "removed":
                raise OSError("lost completion")
            return save(plan, scope_id, previous, phase, check)

        with patch.object(archive, "_save", lost_receipt):
            result = self.intake.execute("operator", preview)
        self.assertEqual(result.status, "review")
        self.assertFalse(self.source.exists())
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(self.resume(preview), result)

    def test_confirmed_placement_is_explicit_handoff_to_rule_review(self):
        self.assign(corrected=self.corrected)
        preview = self.prepare(self.corrected)
        placed = self.intake.execute("operator", preview)
        entry = placed.placement.as_entry(pages=2, year="2025", supplier="vendor-a")
        self.assertEqual(entry.revision, self.item.corrected_revision)
        reference = (entry.key, entry.revision, 2)
        catalog = {entry.key: entry}
        (self.target.parent / entry.supplier).mkdir()
        rule = reclassify.Rule("year-and-supplier", by_supplier=True)
        actions = ("inspect", "copy", "move", "delete")
        rights = {action: (1, 2) for action in actions}

        def review_as(pages):
            return reclassify.preview(catalog.values(), rule, self.root, self.journal, selected=["scan"],
                                      authorize=lambda entries, rule, root: frozenset(
                                          e.key for e in entries if set(pages) >= set(range(1, e.pages + 1))))

        self.assertEqual(review_as((1,)), ())
        row, = review_as((1, 2))
        self.assertEqual(row.status, "proposed")
        self.assertTrue(self.target.exists())

        def move(candidate, allowed_pages):
            return reclassify.execute(
                candidate, approved_id=candidate.operation_id,
                authorize=lambda movement, requested: requested == actions and all(
                    set(allowed_pages.get(action, ())) == {1, 2} for action in requested),
                integrity=lambda movement: movement.entry == catalog[entry.key] and movement.rule == rule)

        with self.assertRaises(PermissionError):
            move(row.move, dict(rights, delete=(1,)))
        self.assertFalse(row.destination.exists())
        moved = move(row.move, rights)
        self.assertEqual(move(row.move, rights), moved)
        catalog[entry.key] = moved.entry
        self.assertFalse(self.target.exists())
        undo = reclassify.preview_return(row.move, moved, catalog[entry.key], rule,
                                         authorize=lambda *args: True)
        returned = move(undo, rights)
        self.assertEqual(move(undo, rights), returned)
        catalog[entry.key] = returned.entry
        self.assertEqual((returned.entry.key, returned.entry.revision, returned.entry.pages), reference)
        self.assertEqual(returned.entry.stamp[:2], entry.stamp[:2])
        self.assertEqual(returned.entry.path, self.target)
        self.assertFalse(row.destination.exists())
        self.assertFalse(self.source.exists())
        self.assertEqual(self.target.read_bytes(), self.corrected)


if __name__ == "__main__":
    unittest.main()
