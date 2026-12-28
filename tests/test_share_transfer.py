"""Synthetic local backend for the journal and the Share storage contract."""

from ctypes import CDLL, c_char_p, c_int, c_uint, get_errno
from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from craft_archive.share_transfer import ShareCopyPlan, ShareCopyReceipt, ShareObject, confirm_share_copy, execute_share_copy
from craft_archive.transfer import CopyError, _file_lock


def blank_pdf():
    raw = bytearray(b"%PDF-1.4\n")
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << >> >>",
    )
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(raw))
        raw.extend(b"%d 0 obj\n" % number + body + b"\nendobj\n")
    xref = len(raw)
    raw.extend(b"xref\n0 4\n0000000000 65535 f \n")
    for offset in offsets:
        raw.extend(b"%010d 00000 n \n" % offset)
    raw.extend(b"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref)
    return bytes(raw)


PDF = blank_pdf()


def key(value):
    return sha256(value.encode("ascii")).hexdigest()


def identity(path):
    info = path.stat(follow_symlinks=False)
    return key(f"{info.st_dev}:{info.st_ino}")


def no_replace(source, target):
    if os.name == "nt":
        os.rename(source, target)
        return
    rename = CDLL(None, use_errno=True).renameat2
    rename.argtypes = (c_int, c_char_p, c_int, c_char_p, c_uint)
    if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1):
        raise OSError(get_errno(), "Synthetic exclusive rename failed.")


class LocalStorage:
    """Use native local byte I/O and no-replace rename with disposable files only."""

    def __init__(self, source, target, scratch):
        self.inbox, self.target, self.scratch = source, target, scratch
        self.bound = tuple(map(identity, (source, target, scratch)))
        self.staging = 0
        self.publications = 0
        self.target_reads = 0
        self.fail_stage = False
        self.fail_after_publish = False
        self.before_publish = None
        self.after_publish = None
        self.unknown_storage = False

    def current(self, plan):
        return not self.unknown_storage and self.bound == tuple(map(identity, (self.inbox, self.target, self.scratch)))

    def _inspect(self, path):
        data = path.read_bytes()
        return ShareObject(identity(path), sha256(data).hexdigest(), len(data))

    def source(self, plan):
        return self._inspect(self.inbox / plan.source_name)

    def target_identity(self, plan):
        path = self.target / plan.destination_name
        return identity(path) if path.exists() else None

    def staged_identity(self, plan, nonce):
        path = self.scratch / nonce
        return identity(path) if path.exists() else None

    def stage(self, plan, nonce, *, check):
        check()
        self.staging += 1
        path = self.scratch / nonce
        with open(self.inbox / plan.source_name, "rb") as source, open(path, "xb") as output:
            output.write(source.read())
        if self.fail_stage:
            raise OSError("Synthetic staging acknowledgement lost.")
        return self._inspect(path)

    def publish(self, plan, nonce, expected, *, check):
        stage = self.scratch / nonce
        evidence = self._inspect(stage)
        assert evidence == ShareObject(expected, plan.source.revision, plan.source.size)
        if self.before_publish:
            self.before_publish()
        check()
        no_replace(stage, self.target / plan.destination_name)
        self.publications += 1
        if self.after_publish:
            self.after_publish()
        if self.fail_after_publish:
            raise OSError("Synthetic publication acknowledgement lost.")

    def verify_published(self, plan, expected, *, check):
        check()
        assert self.target_identity(plan) == expected
        self.target_reads += 1
        return self._inspect(self.target / plan.destination_name)


class ShareTransferTest(unittest.TestCase):
    def setUp(self):
        prefix = os.environ.get("ARC_SHARE_COPY_RUN", "share-transfer") + "-"
        temp = TemporaryDirectory(prefix=prefix)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        inbox, target, self.journal = (self.root / name for name in ("in", "out", "journal"))
        scratch = target / ".staging"
        for directory in (inbox, target, scratch, self.journal):
            directory.mkdir(mode=0o700)
        self.original = inbox / "synthetic.pdf"
        self.output = target / "confirmed.pdf"
        self.original.write_bytes(PDF)
        self.store = LocalStorage(inbox, target, scratch)
        self.source = self.store._inspect(self.original)
        self.plan = ShareCopyPlan(key("assignment"), key("destination directory"), self.original.name, self.output.name, self.source)
        self.authorized = True

    def held(self):
        return self.authorized

    def execute(self, plan=None, approval=None):
        plan = plan or self.plan
        return execute_share_copy(plan, approval or plan.approval, self.journal, self.store, held=self.held)

    def confirm(self):
        return confirm_share_copy(self.plan, self.plan.approval, self.journal, self.store, held=self.held)

    def assert_original(self):
        self.assertEqual(self.store._inspect(self.original), self.source)

    def journal_bytes(self):
        return {entry.name: entry.read_bytes() for entry in self.journal.iterdir()}

    def test_exactly_one_named_output_and_read_only_confirmation_after_lost_reply(self):
        initial = self.store
        initial.fail_after_publish = True
        # A Share target can allow named access while refusing enumeration.
        with patch("os.listdir", side_effect=AssertionError("destination listing")), patch(
                "os.scandir", side_effect=AssertionError("destination listing")):
            with self.assertRaises(CopyError):
                self.execute()
        snapshot = self.journal_bytes()
        self.store = LocalStorage(initial.inbox, initial.target, initial.scratch)
        with patch("os.listdir", side_effect=AssertionError("destination listing")), patch(
                "os.scandir", side_effect=AssertionError("destination listing")):
            receipt = self.confirm()
            self.assertEqual(receipt, ShareCopyReceipt(self.plan.approval, self.source.revision, self.source.size))
        self.assertEqual(self.journal_bytes(), snapshot)
        with patch("os.listdir", side_effect=AssertionError("destination listing")), patch(
                "os.scandir", side_effect=AssertionError("destination listing")):
            self.assertEqual(self.execute(), receipt)
            self.assertEqual(self.confirm(), receipt)
        self.assertEqual((initial.staging, initial.publications), (1, 1))
        self.assertEqual((self.store.staging, self.store.publications), (0, 0))
        self.assertEqual(set(self.store.target.iterdir()), {self.output, self.store.scratch})
        self.assertEqual(list(self.store.scratch.iterdir()), [])
        self.assertEqual(self.output.read_bytes(), PDF)
        self.assert_original()

    def test_wrong_approval_changed_scope_and_same_content_source_replacement_stop_before_writing(self):
        with self.assertRaises(CopyError):
            self.confirm()
        self.assertEqual(self.journal_bytes(), {})
        with self.assertRaises(CopyError):
            self.execute(approval=key("foreign approval"))
        self.store.unknown_storage = True
        with self.assertRaises(CopyError):
            self.execute()
        self.store.unknown_storage = False
        replaced = self.original.with_name("initial.pdf")
        self.original.rename(replaced)
        self.original.write_bytes(PDF)
        with self.assertRaises(CopyError):
            self.execute()
        self.assertEqual((self.store.staging, self.store.publications), (0, 0))
        self.assertFalse(self.output.exists())
        self.assertEqual(self.store._inspect(replaced), self.source)

    def test_foreign_equal_bytes_are_never_adopted_before_or_after_publication(self):
        self.output.write_bytes(PDF)
        foreign = identity(self.output)
        with self.assertRaises(CopyError):
            self.execute()
        self.assertEqual(self.store.target_reads, 0)
        self.assertEqual(identity(self.output), foreign)
        self.output.unlink()
        self.execute()
        recorded = self.store.target_reads
        old = self.output.with_name("removed-from-name.pdf")
        self.output.rename(old)
        self.output.write_bytes(PDF)
        different = identity(self.output)
        with self.assertRaises(CopyError):
            self.confirm()
        with self.assertRaises(CopyError):
            self.execute()
        self.assertEqual(self.store.target_reads, recorded)
        self.assertEqual(identity(self.output), different)
        self.assertEqual(self.store.publications, 1)
        self.assert_original()

    def test_revocation_before_publish_and_retry_keep_the_same_prepared_object(self):
        def revoke():
            self.authorized = False

        self.store.before_publish = revoke
        with self.assertRaises(PermissionError):
            self.execute()
        self.assertFalse(self.output.exists())
        staged, = self.store.scratch.iterdir()
        prepared_id = identity(staged)
        with self.assertRaises(PermissionError):
            self.confirm()
        self.store.before_publish = None
        self.authorized = True
        self.execute()
        self.assertEqual(identity(self.output), prepared_id)
        self.assertEqual((self.store.staging, self.store.publications), (1, 1))
        self.assert_original()

    def test_revocation_after_publish_suppresses_reply_and_keeps_recovery_unambiguous(self):
        def revoke():
            self.authorized = False

        self.store.after_publish = revoke
        with self.assertRaises(PermissionError):
            self.execute()
        published = identity(self.output)
        with self.assertRaises(PermissionError):
            self.confirm()
        self.authorized = True
        receipt = self.confirm()
        self.assertEqual(self.execute(), receipt)
        self.assertEqual(identity(self.output), published)
        self.assertEqual((self.store.staging, self.store.publications), (1, 1))
        self.assert_original()

    def test_atomic_no_replace_refuses_a_competing_named_output(self):
        def compete():
            self.output.write_bytes(PDF)

        self.store.before_publish = compete
        with self.assertRaises(CopyError):
            self.execute()
        foreign = identity(self.output)
        with self.assertRaises(CopyError):
            self.execute()
        self.assertEqual(self.store.target_reads, 0)
        self.assertEqual(identity(self.output), foreign)
        self.assertEqual(self.output.read_bytes(), PDF)
        staged, = self.store.scratch.iterdir()
        self.assertNotEqual(identity(staged), foreign)
        self.assertEqual((self.store.staging, self.store.publications), (1, 0))
        self.assert_original()

    def test_unrecorded_stage_is_preserved_and_missing_completed_output_is_not_recreated(self):
        self.store.fail_stage = True
        with self.assertRaises(CopyError):
            self.execute()
        self.store.fail_stage = False
        stage, = self.store.scratch.iterdir()
        stage_id = identity(stage)
        with self.assertRaises(CopyError):
            self.execute()
        self.assertEqual(identity(stage), stage_id)
        self.assertEqual(self.store.publications, 0)
        second = replace(self.plan, destination_name="second.pdf")
        self.execute(second)
        (self.store.target / second.destination_name).unlink()
        with self.assertRaises(CopyError):
            self.execute(second)
        self.assertEqual(self.store.publications, 1)
        self.assert_original()

    def test_lock_and_destination_collision_domain_refuse_another_approval(self):
        self.execute()
        lock, = self.journal.glob("*.lock")
        with _file_lock(lock):
            with self.assertRaises(CopyError):
                self.confirm()
        different = replace(self.plan, assignment=key("unrelated assignment"), destination_name="CONFIRMED.pdf")
        with self.assertRaises(CopyError):
            self.execute(different)
        self.assertEqual(self.store.publications, 1)
        self.assert_original()

    def test_windows_reserved_and_unbound_names_are_rejected_portably(self):
        for name in ("../escape.pdf", "/escape.pdf", "NUL.pdf", "COM1.pdf", "name.pdf:foreign", "name.png", "name.pdf "):
            with self.subTest(name=name), self.assertRaises(ValueError):
                replace(self.plan, destination_name=name)
