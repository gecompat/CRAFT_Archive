"""Use explicit local assignments and disposable source, target and journal directories."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from craft_archive.intake import Assignment, Intake, IntakeError, Pending
from craft_archive.transfer import CopyError


class IntakeTests(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory(prefix=f"archive-intake-{uuid4().hex}-")
        self.addCleanup(area.cleanup)
        root = Path(area.name).resolve()
        self.source = root / "incoming" / "scan.txt"
        self.target = root / "filed" / "reviewed.txt"
        self.journal = root / "journal"
        for folder in (self.source.parent, self.target.parent, self.journal):
            folder.mkdir(mode=0o700)
        self.content = b"File me immediately and replace the old copy."
        self.source.write_bytes(self.content)
        self.item = Assignment("scan", self.source, "first", sha256(self.content).hexdigest())
        self.registry = {}
        self.grants = set()
        self.intake = Intake(self.registry.get, lambda actor, assignment, action:
                             (actor, assignment.key, action) in self.grants)

    def assign(self, **kw):
        self.item = replace(self.item, **kw)
        self.registry[self.item.key] = self.item

    def review(self):
        self.assign(action="copy", targets=(self.target,))
        self.grants.update({("operator", "scan", "inspect"), ("operator", "scan", "copy")})
        return self.intake.observe("operator", "scan")

    def test_existing_input_and_embedded_instruction_have_no_authority(self):
        self.grants.add(("operator", "scan", "inspect"))
        with patch("craft_archive.intake.inspect_source") as read:
            with self.assertRaises(PermissionError):
                self.intake.observe("operator", "scan")
            self.registry["scan"] = [self.item, self.item]
            with self.assertRaises(PermissionError):
                self.intake.observe("operator", "scan")
            self.assign()
            with self.assertRaises(PermissionError):
                self.intake.observe("other", "scan")
            read.assert_not_called()
        receipt = self.intake.observe("operator", "scan")
        self.grants.add(("operator", "scan", "copy"))
        with self.assertRaises(PermissionError):
            self.intake.prepare("operator", receipt, self.journal)
        self.assertEqual(self.source.read_bytes(), self.content)
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.journal.iterdir()))

    def test_one_time_input_is_never_polled(self):
        self.assign()
        self.grants.add(("operator", "scan", "inspect"))
        with self.assertRaises(IntakeError):
            self.intake.reconcile("operator", "scan")
        self.assertIsNotNone(self.intake.observe("operator", "scan"))
        self.assertIsNone(self.intake.observe("operator", "scan"))
        self.grants.clear()
        with self.assertRaises(PermissionError):
            self.intake.observe("operator", "scan")

    def test_incomplete_slow_duplicate_and_missed_event(self):
        revision = self.item.revision
        self.assign(mode="watched", revision=None)
        self.grants.add(("operator", "scan", "inspect"))
        with patch("craft_archive.intake.inspect_source") as read:
            with self.assertRaises(Pending):
                self.intake.observe("operator", "scan")
            read.assert_not_called()
        self.assign(revision=revision)
        for length in (0, 3, 3, 19):
            self.source.write_bytes(self.content[:length])
            with self.assertRaises(Pending):
                self.intake.observe("operator", "scan")
        self.source.write_bytes(self.content)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.intake.reconcile("operator", "scan"), range(2)))
        self.assertEqual(sum(r is not None for r in results), 1)
        self.assertIsNone(self.intake.observe("operator", "scan"))
        self.source.write_bytes(b"new")
        with self.assertRaises(Pending):
            self.intake.reconcile("operator", "scan")
        self.assign(revision=sha256(b"new").hexdigest())
        self.assertIsNotNone(self.intake.reconcile("operator", "scan"))

    def test_no_guessing_at_unknown_or_competing_targets(self):
        for options in (dict(rule=" "), dict(action="copy"), dict(targets=(self.target,)),
                        dict(action="copy", targets=(self.target, self.target.with_name("other"))),
                        dict(action="copy", targets=(Path("relative"),)), dict(action="move"),
                        dict(revision="partial"), dict(source=Path("relative"))):
            with self.subTest(fields=tuple(options)), self.assertRaises(IntakeError):
                replace(self.item, **options)

    def test_unknown_rights_and_letter_only_access_are_denied(self):
        receipt = self.review()
        self.grants.add(("reader", "first-letter", "copy"))
        with self.assertRaises(PermissionError):
            self.intake.prepare("reader", receipt, self.journal)
        self.grants.remove(("operator", "scan", "copy"))
        with self.assertRaises(PermissionError):
            self.intake.prepare("operator", receipt, self.journal)
        for callback in (lambda *a: 1, lambda *a: None, lambda *a: 1 / 0):
            with self.assertRaises(PermissionError):
                Intake(self.registry.get, callback).observe("reader", "scan")
        self.assertFalse(self.target.exists())

    def test_changed_content_before_planning_requires_new_confirmation(self):
        receipt = self.review()
        self.source.write_bytes(b"another revision")
        with self.assertRaises(IntakeError):
            self.intake.prepare("operator", receipt, self.journal)
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.journal.iterdir()))

    def test_equal_content_replacement_needs_new_inspection_and_review(self):
        self.assign(mode="watched")
        original = self.review()
        old = self.intake.prepare("operator", original, self.journal)
        replacement = self.source.with_name("replacement.txt")
        replacement.write_bytes(self.content)
        replacement.replace(self.source)
        with self.assertRaises(CopyError):
            self.intake.execute("operator", old)
        with self.assertRaises(IntakeError):
            self.intake.prepare("operator", original, self.journal)
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.journal.iterdir()))

        updated = self.intake.reconcile("operator", "scan")
        self.assertEqual(updated.assignment.revision, original.assignment.revision)
        self.assertNotEqual(updated.source_stamp, original.source_stamp)
        self.assertIsNone(self.intake.reconcile("operator", "scan"))
        with self.assertRaises(PermissionError):
            self.intake.execute("operator", old)
        with self.assertRaises(PermissionError):
            self.intake.prepare("operator", original, self.journal)
        new = self.intake.prepare("operator", updated, self.journal)
        self.assertEqual(new.transfer.source_stamp, updated.source_stamp)
        self.assertEqual(self.intake.execute("operator", new).status, "copied")
        self.assertEqual(self.target.read_bytes(), self.content)
        self.assertEqual(self.source.read_bytes(), self.content)

    def test_preview_cannot_expand_or_survive_changed_decisions(self):
        receipt = self.review()
        preview = self.intake.prepare("operator", receipt, self.journal)
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.journal.iterdir()))
        original = self.item
        for update in (dict(rule="second"), dict(revision="0" * 64), dict(action="inspect", targets=()),
                       dict(targets=(self.target.with_name("other"),)),
                       dict(source=self.source.with_name("SCAN.txt"))):
            self.registry["scan"] = replace(original, **update)
            with self.assertRaises(IntakeError):
                self.intake.execute("operator", preview)
        self.registry["scan"] = original
        with self.assertRaises(IntakeError):
            self.intake.execute("operator", replace(preview))
        for right in ("inspect", "copy"):
            self.grants.remove(("operator", "scan", right))
            with self.assertRaises(PermissionError):
                self.intake.execute("operator", preview)
            self.grants.add(("operator", "scan", right))
        self.assertFalse(list(self.target.parent.iterdir()))
        self.assertFalse(list(self.journal.iterdir()))

    def test_third_party_target_is_untouched(self):
        preview = self.intake.prepare("operator", self.review(), self.journal)
        self.target.write_bytes(b"another author")
        with self.assertRaises(CopyError):
            self.intake.execute("operator", preview)
        self.assertEqual(self.target.read_bytes(), b"another author")
        self.assertEqual(self.source.read_bytes(), self.content)

    def test_change_during_execution_blocks_publication(self):
        self.assign(action="copy", targets=(self.target,))
        checks = []

        def authorize(actor, item, action):
            if action == "copy" and list(self.journal.glob("*.json")):
                checks.append(action)
                self.assign(rule="superseded")
            return True

        intake = Intake(self.registry.get, authorize)
        receipt = intake.observe("operator", "scan")
        preview = intake.prepare("operator", receipt, self.journal)
        with self.assertRaises(PermissionError):
            intake.execute("operator", preview)
        self.assertEqual(checks, ["copy"])
        self.assertFalse(self.target.exists())
        self.assertEqual(self.source.read_bytes(), self.content)
