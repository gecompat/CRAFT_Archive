"""Concurrent admission, immutable page scopes and late results using synthetic markers."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch
from uuid import uuid4

from craft_archive import transfer
from craft_archive.intake import Assignment, Intake
from craft_archive.permissions import Permissions
from craft_archive.scans import Page, ScanBatch


@contextmanager
def paused(owner, method, operation):
    """Stop one admitted operation while another thread changes the live state."""
    entered, resume = Event(), Event()
    original = getattr(owner, method)

    def rendezvous(*args):
        entered.set()
        if not resume.wait(10):
            raise TimeoutError("Missing state change.")
        return original(*args)

    with patch.object(owner, method, rendezvous), ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(operation)
        try:
            if not entered.wait(10):
                future.result(timeout=1)
                raise AssertionError("Operation ended before the checkpoint.")
            yield future
        finally:
            resume.set()


class ScopeTests(unittest.TestCase):
    def setUp(self):
        self.rights = Permissions()
        self.addCleanup(self.rights.__exit__)
        self.pages = [Page("source", n, "version", 1) for n in range(1, 4)]
        self.batch = ScanBatch(self.pages, [], authorize=self.rights)
        self.rev = self.batch.assign({"one": [1, 2], "other": [3]})
        self.read = ("reader", "one", self.rev)

    def grant(self, action, pages=(1, 2)):
        self.rights.set_letter("reader", self.batch, "one", self.rev, action, pages)

    @contextmanager
    def one_read(self):
        statements = []
        self.rights._db.set_trace_callback(statements.append)
        try:
            yield
        finally:
            self.rights._db.set_trace_callback(None)
            self.assertEqual(len([s for s in statements if s.strip().startswith("SELECT 1 FROM")]), 1)
            self.assertFalse(self.rights._db.in_transaction)

    def test_partial_grants_missing_subject_wrong_batch_and_closed_authority(self):
        self.grant("preview", (1, 1))
        with self.one_read(), self.assertRaises(PermissionError):
            self.batch.view(*self.read)
        self.grant("preview")
        with self.assertRaises(ValueError):
            self.grant("preview", (1, 3))
        self.assertEqual(len(self.batch.view(*self.read)), 2)
        twin = ScanBatch(self.pages, [], authorize=self.rights)
        twin.assign({"one": [1, 2], "other": [3]})
        for operation in (lambda: self.batch.view("reader", "other", self.rev),
                          lambda: self.batch.view("reader", "missing", self.rev),
                          lambda: self.batch.origins(*self.read),
                          lambda: self.batch.view("second", "one", self.rev),
                          lambda: twin.view(*self.read)):
            with self.assertRaisesRegex(PermissionError, "^Unavailable[.]$"):
                operation()
        self.rights._db.close()
        self.assertRaises(PermissionError, self.batch.view, *self.read)

    def test_revocation_and_grant_while_rendering_keep_only_original_positions(self):
        for action in ("preview", "search", "origins"):
            self.grant(action)
            read = (lambda: self.batch.origins(*self.read)) if action == "origins" else (
                lambda: self.batch.view(*self.read, action))
            expected = read()
            with self.one_read(), paused(self.batch, "_render", read) as result:
                self.assertFalse(self.rights._db.in_transaction)
                self.grant(action, ())
                self.rights.set_letter("reader", self.batch, "other", self.rev, action, (1,))
            self.assertEqual(result.result(), expected)
            with self.one_read(), self.assertRaises(PermissionError):
                read()
            other = ("reader", "other", self.rev)
            new = (self.batch.origins(*other) if action == "origins"
                   else self.batch.view(*other, action))
            self.assertEqual(len(new), 1)

    def test_resplit_while_preview_open_invalidates_cached_hit_and_pending_processing(self):
        for action in ("preview", "search", "ocr"):
            self.grant(action)
        self.batch.view(*self.read, "ocr")
        self.batch.view(*self.read, "search")
        expected = self.batch.view(*self.read)
        with paused(self.batch, "_render", lambda: self.batch.view(*self.read)) as result:
            revision = self.batch.assign({"one": [3], "other": [2, 1]}, rotations={3: 90})
        self.assertEqual(result.result(), expected)
        for action in ("preview", "search", "ocr"):
            self.assertRaises(PermissionError, self.batch.view, *self.read, action)
            self.assertRaises(PermissionError, self.batch.view, "reader", "one", revision, action)
        self.assertRaises(PermissionError, self.batch.complete_ocr, *self.read)
        self.rights.set_letter("reader", self.batch, "one", revision, "preview", (1,))
        self.assertEqual(self.batch.view("reader", "one", revision), ({"page": 1, "rotation": 90},))
        restored = self.batch.undo()
        self.assertRaises(PermissionError, self.batch.view, "reader", "one", restored)

    def test_late_result_is_fresh_and_cannot_publish_across_a_split(self):
        self.grant("ocr")
        self.batch.view(*self.read, "ocr")
        self.grant("ocr", ())
        with self.one_read(), self.assertRaises(PermissionError):
            self.batch.complete_ocr(*self.read)
        self.grant("ocr")
        self.batch.view(*self.read, "ocr")
        with self.one_read(), paused(self.batch, "_render",
                                     lambda: self.batch.complete_ocr(*self.read)) as result:
            self.batch.assign({"one": [3, 2], "other": [1]})
        self.assertRaises(PermissionError, result.result)
        self.assertEqual(self.batch.revision, 2)

    def test_abort_discards_result_and_retry_requires_new_admission(self):
        self.grant("ocr")
        with self.one_read(), patch.object(self.batch, "_render", side_effect=InterruptedError):
            self.assertRaises(InterruptedError, self.batch.view, *self.read, "ocr")
        self.assertRaises(PermissionError, self.batch.complete_ocr, *self.read)
        self.grant("ocr", ())
        with self.one_read(), self.assertRaises(PermissionError):
            self.batch.view(*self.read, "ocr")

    def test_shared_original_needs_every_page_and_retry_uses_current_rights(self):
        with TemporaryDirectory(prefix=f"archive-pages-{uuid4().hex}-") as name:
            root = Path(name).resolve()
            source, target, journal = root / "batch", root / "copy", root / "journal"
            journal.mkdir(mode=0o700)
            original = b"synthetic first\nsecond\nrestricted third"
            source.write_bytes(original)
            item = Assignment("batch", source, "rule", sha256(original).hexdigest(),
                              action="copy", targets=(target,))
            intake = Intake(lambda key: item, self.rights)
            self.grant("preview")
            self.rights.register(item, 3)
            self.assertRaises(ValueError, self.rights.register, item, 2)
            self.rights.set_file("reader", item, "inspect", (1, 2))
            with self.one_read(), patch.object(transfer, "_digest") as digest:
                self.assertRaises(PermissionError, intake.observe, "reader", item.key)
                digest.assert_not_called()
            self.rights.set_file("reader", item, "inspect", (1, 2, 3))
            with self.one_read():
                receipt = intake.observe("reader", item.key)
            self.rights.set_file("reader", item, "copy", (1, 2))
            with self.one_read(), self.assertRaises(PermissionError):
                intake.prepare("reader", receipt, journal)
            self.assertFalse(target.exists())
            self.assertFalse(list(journal.iterdir()))
            self.rights.set_file("reader", item, "copy", (1, 2, 3))
            with self.one_read():
                preview = intake.prepare("reader", receipt, journal)
            self.rights.set_file("reader", item, "inspect", (2, 3))
            with self.one_read(), self.assertRaises(PermissionError):
                intake.execute("reader", preview)
            self.assertFalse(target.exists())
            self.rights.set_file("reader", item, "inspect", (1, 2, 3))
            with self.one_read(), paused(transfer, "_publish",
                                         lambda: intake.execute("reader", preview)) as result:
                self.assertFalse(self.rights._db.in_transaction)
                self.rights.set_file("reader", item, "copy", ())
            self.assertEqual(result.result().status, "copied")
            with self.one_read(), self.assertRaises(PermissionError):
                intake.execute("reader", preview)
            retry = Intake(lambda key: item, self.rights)
            receipt = retry.observe("reader", item.key)
            self.assertRaises(PermissionError, retry.prepare, "reader", receipt, journal)
            with Permissions() as fresh:
                self.assertRaises(PermissionError, Intake(lambda key: item, fresh).observe,
                                  "reader", item.key)
            for changed in (replace(item, rule="new"), replace(item, revision="a" * 64),
                            replace(item, targets=(root / "second",))):
                self.assertFalse(self.rights("reader", changed, ("inspect",)))
            self.assertEqual(target.read_bytes(), original)
            self.assertEqual(source.read_bytes(), original)
            # Check every column and value, including any rows used for denied operations.
            db = self.rights._db
            tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            self.assertEqual({name for name, in tables}, {"inventory", "grants"})
            for subject, size in db.execute("SELECT * FROM inventory"):
                self.assertRegex(subject, "^[0-9a-f]{64}$")
                self.assertIn(size, (2, 3))
            for actor, subject, action, page in db.execute("SELECT * FROM grants"):
                self.assertRegex(actor, "^[0-9a-f]{64}$")
                self.assertRegex(subject, "^[0-9a-f]{64}$")
                self.assertIn(action, ("inspect", "copy", "preview"))
                self.assertIn(page, (1, 2, 3))
