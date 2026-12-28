"""Exercise the gated adapter with a synthetic backing and independent Linux UID."""

from contextlib import contextmanager
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

from craft_archive import linux_share as backing
from craft_archive.share_transfer import ShareCopyPlan, confirm_share_copy, execute_share_copy
from craft_archive.transfer import CopyError

from test_share_transfer import PDF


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
    def as_writer(self):
        gid, groups = os.getegid(), os.getgroups()
        os.setgroups([])
        os.setegid(self.uid)
        os.seteuid(self.uid)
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
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o444)

    def test_refuses_unqualified_protection_and_replacements(self):
        with patch.object(backing, "_ext4", return_value=False), self.as_writer(), self.assertRaises(CopyError), self.open():
            self.fail("An unqualified filesystem was opened.")
        with self.modeled_capabilities(), self.as_writer():
            with self.assertRaises(CopyError), self.open(attest=lambda *_: True):
                self.fail("An unbound authority was accepted.")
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


if __name__ == "__main__":
    unittest.main()
