"""Exercise the gated adapter with a synthetic backing and independent Linux UID."""

from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from pathlib import Path
import stat
import struct
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from craft_archive import linux_share as backing
from craft_archive.share_transfer import ShareCopyPlan, confirm_share_copy, execute_share_copy
from craft_archive.transfer import CopyError

from test_share_transfer import PDF


class TargetChecks(unittest.TestCase):
    def setUp(self):
        self.binding = backing.Protection("a" * 64, "b" * 64,
            *(backing.DirectoryIdentity(7, index, 100, 1) for index in range(1, 5)), 101, 101, (), 0, 0)
        self.mounts = (10, 20, 20, 10)

    def test_exact_fresh_proof_and_safe_failure(self):
        replies = iter([True, False, 1, None])
        check = backing.TargetMetadataCheck(self.binding, self.mounts, lambda: next(replies))
        with patch.object(os, "getpid", return_value=os.getpid() + 1), self.assertRaises(CopyError):
            check._verify(self.binding, self.mounts)
        with self.assertRaises(CopyError):
            check._verify(replace(self.binding, assignment="c" * 64), self.mounts)
        with self.assertRaises(CopyError):
            check._verify(self.binding, (10, 21, 21, 10))
        check._verify(self.binding, self.mounts)
        for _ in range(4):
            with self.assertRaises(CopyError):
                check._verify(self.binding, self.mounts)

        def disconnected():
            raise TimeoutError("synthetic transport detail")

        failed = backing.TargetMetadataCheck(self.binding, self.mounts, disconnected)
        with self.assertRaises(CopyError) as error:
            failed._verify(self.binding, self.mounts)
        self.assertNotIn("synthetic transport detail", str(error.exception))
        self.assertIsNone(error.exception.__context__)

    def test_one_outstanding_request_per_channel(self):
        entered, waiting, concurrent, release = Event(), Event(), Event(), Event()

        def reader():
            if entered.is_set():
                concurrent.set()
                return True
            entered.set()
            return release.wait(5)

        check = backing.TargetMetadataCheck(self.binding, self.mounts, reader)

        def second():
            waiting.set()
            check._verify(self.binding, self.mounts)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(check._verify, self.binding, self.mounts)
            self.assertTrue(entered.wait(5))
            other = pool.submit(second)
            try:
                self.assertTrue(waiting.wait(5))
                self.assertFalse(concurrent.wait(0.1))
            finally:
                release.set()
            first.result(timeout=5)
            other.result(timeout=5)
            self.assertTrue(concurrent.is_set())


class UnsupportedPlatform(unittest.TestCase):
    @unittest.skipIf(sys.platform == "linux", "only non-Linux hosts")
    def test_import_and_opt_out(self):
        with self.assertRaises(CopyError), backing.open_linux_share(
                Path("source"), Path("target"), Path("stage"), target_metadata_fd=-1,
                binding=None, source_name="Source.pdf", destination_name="Target.pdf", attest=None):
            self.fail("An unsupported backing was opened.")


@unittest.skipUnless(sys.platform == "linux" and os.geteuid() == 0, "disposable Linux root test")
class LinuxBacking(unittest.TestCase):
    uid = 65534

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="archive-native-share-")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.home.chmod(0o711)
        self.source = self.home / "source"
        self.target = self.home / "target"
        self.stage = self.target / "stage"
        self.journal = self.home / "journal"
        for directory in (self.source, self.target, self.stage, self.journal):
            directory.mkdir()
        self.target.chmod(0o1733)
        for directory in (self.stage, self.journal):
            os.chown(directory, self.uid, self.uid)
            directory.chmod(0o700)
        self.original = self.source / "Source.pdf"
        self.original.write_bytes(PDF)
        os.chown(self.original, self.uid, self.uid)
        self.original.chmod(0o444)
        self.metadata = os.open(self.target, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.metadata)
        self.binding = backing.Protection("a" * 64, "b" * 64,
            *(self.identity(path) for path in (self.source, self.target, self.stage, self.home)),
            self.uid, self.uid, (), 0, 0)
        self.mounts = None
        self.approved = True

    def identity(self, path):
        fd = os.open(path, os.O_PATH | os.O_DIRECTORY)
        try:
            return backing.directory_identity(fd)
        finally:
            os.close(fd)

    @contextmanager
    def as_writer(self, *, uid=None, memberships=()):
        gid, groups = os.getegid(), os.getgroups()
        principal = self.uid if uid is None else uid
        os.setgroups(list(memberships))
        os.setegid(principal)
        os.seteuid(principal)
        try:
            yield
        finally:
            os.seteuid(0)
            os.setegid(gid)
            os.setgroups(groups)

    def attest(self, binding, mounts):
        if self.mounts is None:
            self.mounts = mounts
        if self.approved and binding == self.binding and mounts == self.mounts:
            return self.binding
        return None

    def open(self, **change):
        options = dict(binding=self.binding, target_metadata_fd=self.metadata, source_name="Source.pdf",
                       destination_name="Target.pdf", attest=self.attest) | change
        return backing.open_linux_share(self.source, self.target, self.stage, **options)

    @contextmanager
    def modeled_capabilities(self):
        # Only the filesystem feature checks are modeled. FD, rename, ownership,
        # exact-name access, hashes and directory/file identities are real.
        with patch.object(backing, "_ext4", return_value=True), patch.object(
                backing, "_flags", return_value=backing._CASEFOLD | backing._DIRSYNC):
            yield

    def test_cold_confirmation_and_original_preserved(self):
        def held():
            return True

        with self.modeled_capabilities(), self.as_writer():
            with self.open() as storage:
                self.assertFalse(os.access(self.target, os.R_OK, effective_ids=True))
                plan = ShareCopyPlan(self.binding.assignment, self.binding.destination_scope, "Source.pdf", "Target.pdf",
                                     storage.review_source())
                original_publish = storage.publish

                def lost(*args, **kwargs):
                    original_publish(*args, **kwargs)
                    raise OSError("Lost synthetic acknowledgement.")

                with patch.object(storage, "publish", lost), self.assertRaises(CopyError):
                    execute_share_copy(plan, plan.approval, self.journal, storage, held=held)
            with self.assertRaises(CopyError):
                storage.review_source()
            output = self.target / "Target.pdf"
            before = output.stat()
            with self.open() as fresh:
                readback = confirm_share_copy(plan, plan.approval, self.journal, fresh, held=held)
                self.assertEqual(readback, execute_share_copy(plan, plan.approval, self.journal, fresh, held=held))
            after = output.stat()
            self.assertEqual((before.st_ino, before.st_mtime_ns, before.st_ctime_ns),
                             (after.st_ino, after.st_mtime_ns, after.st_ctime_ns))
        self.assertEqual(self.original.read_bytes(), PDF)
        self.assertEqual(output.read_bytes(), PDF)
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o400)
        with self.as_writer(uid=65532), self.assertRaises(PermissionError):
            output.read_bytes()

    def _acl(self, path, kind, entries):
        raw = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
        os.setxattr(path, "system.posix_acl_" + kind, raw)

    def test_only_the_nominated_group_can_read_by_exact_name(self):
        reader, outsider, reader_gid = 65533, 65532, 49870
        self.binding = replace(self.binding, reader_gid=reader_gid, groups=(reader_gid,))

        def held():
            return True

        with self.modeled_capabilities(), self.as_writer(memberships=(reader_gid,)), self.open() as storage:
            plan = ShareCopyPlan(self.binding.assignment, self.binding.destination_scope, "Source.pdf", "Target.pdf",
                                 storage.review_source())
            original_stage = storage.stage

            def restrictive_umask(*args, **kwargs):
                previous = os.umask(0o777)
                try:
                    return original_stage(*args, **kwargs)
                finally:
                    os.umask(previous)

            with patch.object(storage, "stage", restrictive_umask):
                receipt = execute_share_copy(plan, plan.approval, self.journal, storage, held=held)
            self.assertEqual(receipt, confirm_share_copy(plan, plan.approval, self.journal, storage, held=held))
        output = self.target / "Target.pdf"
        info = output.stat()
        self.assertEqual((info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)), (self.uid, reader_gid, 0o440))
        with self.as_writer(uid=reader, memberships=(reader_gid,)):
            self.assertFalse(os.access(self.target, os.R_OK, effective_ids=True))
            self.assertEqual(output.read_bytes(), PDF)
        with self.as_writer(uid=outsider):
            self.assertTrue(os.access(self.target, os.W_OK | os.X_OK, effective_ids=True))
            with self.assertRaises(PermissionError):
                output.read_bytes()

        # Keep the same 0440 mode but grant the outsider an unexpected named ACL entry.
        self._acl(output, "access", ((1, 4, 0xffffffff), (2, 4, outsider), (4, 4, 0xffffffff),
                                     (16, 4, 0xffffffff), (32, 0, 0xffffffff)))
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o440)
        with self.modeled_capabilities(), self.as_writer(memberships=(reader_gid,)), self.open() as storage:
            with self.assertRaises(CopyError):
                confirm_share_copy(plan, plan.approval, self.journal, storage, held=held)

    def test_refuses_setgid_and_default_acl_in_staging(self):
        self.stage.chmod(0o2700)
        with self.modeled_capabilities(), self.as_writer(), self.assertRaises(CopyError), self.open():
            self.fail("A setgid staging directory was accepted.")
        self.stage.chmod(0o700)
        self._acl(self.stage, "default", ((1, 7, 0xffffffff), (2, 4, 65532), (4, 0, 0xffffffff),
                                          (16, 4, 0xffffffff), (32, 0, 0xffffffff)))
        with self.modeled_capabilities(), self.as_writer(), self.assertRaises(CopyError), self.open():
            self.fail("A default staging ACL was accepted.")
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_refuses_unqualified_protection_and_replacements(self):
        with patch.object(backing, "_ext4", return_value=False), self.as_writer(), self.assertRaises(CopyError), self.open():
            self.fail("An unqualified filesystem was opened.")
        with self.modeled_capabilities(), self.as_writer():
            with self.assertRaises(CopyError), self.open(attest=lambda *_: True):
                self.fail("An unbound authority was accepted.")
            with self.assertRaises(CopyError), self.open(binding=replace(self.binding, reader_gid=49870)):
                self.fail("A reader group outside the bound service groups was accepted.")
            with self.open() as storage:
                self.approved = False
                with self.assertRaises(CopyError):
                    storage.review_source()
        self.approved = True
        self.source.rename(self.home / "previous")
        self.source.mkdir()
        with self.modeled_capabilities(), self.as_writer(), self.assertRaises(CopyError), self.open():
            self.fail("A replacement directory was accepted.")

    def test_casefold_and_sync_are_required_and_metadata_fd_cannot_be_substituted(self):
        with patch.object(backing, "_ext4", return_value=True), self.as_writer():
            for value in (backing._CASEFOLD, backing._DIRSYNC):
                with self.subTest(value=value), patch.object(backing, "_flags", return_value=value):
                    with self.assertRaises(CopyError), self.open():
                        self.fail("An incomplete filesystem qualification was accepted.")
        replacement = os.open(self.source, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with self.modeled_capabilities(), self.as_writer(), self.assertRaises(CopyError):
                with self.open(target_metadata_fd=replacement):
                    self.fail("An unrelated metadata FD was accepted.")
        finally:
            os.close(replacement)

    def test_metadata_reply_lost_on_either_side_of_publication(self):
        output = self.target / "Target.pdf"
        lost = False

        def recheck():
            if lost:
                raise TimeoutError
            return True

        with self.modeled_capabilities(), self.as_writer():
            with self.open():
                pass
            reader = backing.TargetMetadataCheck(self.binding, self.mounts, recheck)
            with self.open(target_metadata_fd=None, target_metadata_check=reader) as storage:
                plan = ShareCopyPlan(self.binding.assignment, self.binding.destination_scope, "Source.pdf", "Target.pdf",
                                     storage.review_source())
                args = plan, plan.approval, self.journal, storage

                def lose_at(step):
                    original = getattr(storage, step)

                    def interrupt(*a, **kw):
                        nonlocal lost
                        lost = True
                        return original(*a, **kw)

                    with patch.object(storage, step, interrupt), self.assertRaises(CopyError):
                        execute_share_copy(*args, held=lambda: True)
                    self.assertTrue(lost)

                lose_at("publish")
                self.assertFalse(output.exists())
                staged, = self.stage.iterdir()
                inode = staged.stat().st_ino
                lost = False
                lose_at("verify_published")
                before = output.stat()
                self.assertEqual(inode, before.st_ino)
                with self.assertRaises(CopyError):
                    confirm_share_copy(*args, held=lambda: True)
                lost = False
                self.assertEqual(confirm_share_copy(*args, held=lambda: True).operation, plan.approval)
                after = output.stat()
                self.assertEqual((before.st_ino, before.st_mtime_ns, before.st_ctime_ns),
                                 (after.st_ino, after.st_mtime_ns, after.st_ctime_ns))
        self.assertEqual(output.read_bytes(), PDF)
        self.assertEqual(self.original.read_bytes(), PDF)

    def test_alternate_port_checks_every_live_use_and_preserves_local_checks(self):
        with self.modeled_capabilities(), self.as_writer():
            with self.open():
                pass
        allowed = True
        reader = backing.TargetMetadataCheck(self.binding, self.mounts, lambda: allowed)
        with self.modeled_capabilities(), self.as_writer():
            for value in (None, True, lambda: True):
                with self.assertRaises(CopyError), self.open(target_metadata_fd=None, target_metadata_check=value):
                    self.fail("An unbound check was accepted.")
            with self.assertRaises(CopyError), self.open(target_metadata_check=reader):
                self.fail("Two metadata providers were accepted.")
            options = dict(target_metadata_fd=None, target_metadata_check=reader)
            with self.open(**options) as storage:
                plan = ShareCopyPlan(self.binding.assignment, self.binding.destination_scope, "Source.pdf", "Target.pdf",
                                     storage.review_source())
                allowed = False
                with self.assertRaises(CopyError):
                    execute_share_copy(plan, plan.approval, self.journal, storage, held=lambda: True)
                allowed = True
                receipt = execute_share_copy(plan, plan.approval, self.journal, storage, held=lambda: True)
                allowed = False
                with self.assertRaises(CopyError):
                    confirm_share_copy(plan, plan.approval, self.journal, storage, held=lambda: True)
            allowed = True
            with self.open(**options) as fresh:
                self.assertEqual(receipt, confirm_share_copy(plan, plan.approval, self.journal, fresh, held=lambda: True))
            with patch.object(backing, "_flags", return_value=0), self.assertRaises(CopyError), self.open(**options):
                self.fail("An unsynchronized staging directory was accepted.")
            with self.assertRaises(CopyError), self.open(**options, attest=lambda *_: False):
                self.fail("An unconfirmed protection hold was accepted.")
        self.assertEqual(self.original.read_bytes(), PDF)


if __name__ == "__main__":
    unittest.main()
