"""Probe exact-name publication on disposable native filesystems."""

from ctypes import CDLL, c_char_p, c_int, c_uint, get_errno
from dataclasses import replace
import os
import unittest

from craft_archive.transfer import CopyError

import test_share_transfer as fixtures


def linux_move_and_sync(staging, target, nonce, name):
    """Use named entries through held directory descriptors, including without list rights."""
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    route = CDLL(None, use_errno=True)
    rename, sync = route.renameat2, route.syncfs
    rename.argtypes = c_int, c_char_p, c_int, c_char_p, c_uint
    sync.argtypes = (c_int,)
    source = os.open(staging, flags)
    try:
        destination = os.open(target, flags)
        try:
            own_file = os.open(nonce, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=source)
            try:
                os.fsync(own_file)
                if rename(source, os.fsencode(nonce), destination, os.fsencode(name), 1):
                    raise OSError(get_errno(), "Exclusive backing rename failed.")
                if sync(own_file):
                    raise OSError(get_errno(), "Backing synchronization failed after rename.")
            finally:
                os.close(own_file)
        finally:
            os.close(destination)
    finally:
        os.close(source)


class ProbeStorage(fixtures.LocalStorage):
    """Lab adapter with Linux backing writeback before recording success."""

    def publish(self, plan, nonce, expected, *, check):
        if os.name == "nt":
            super().publish(plan, nonce, expected, check=check)
            return
        staged = self._inspect(self.scratch / nonce)
        if (staged.identity, staged.revision, staged.size) != (expected, plan.source.revision, plan.source.size):
            raise CopyError("The staged object changed.")
        if self.before_publish:
            self.before_publish()
        check()
        linux_move_and_sync(self.scratch, self.target, nonce, plan.destination_name)
        self.publications += 1
        if self.after_publish:
            self.after_publish()
        if self.fail_after_publish:
            raise OSError("Synthetic publication acknowledgement lost.")


class BackingTests(unittest.TestCase):
    # Use the same synthetic full-PDF fixture and operation, without inheriting its test suite.
    setUp = fixtures.ShareTransferTest.setUp
    execute = fixtures.ShareTransferTest.execute
    confirm = fixtures.ShareTransferTest.confirm
    held = fixtures.ShareTransferTest.held
    assert_original = fixtures.ShareTransferTest.assert_original

    def backing(self):
        self.store = ProbeStorage(self.store.inbox, self.store.target, self.store.scratch)

    def test_native_move_recovery_with_a_new_adapter(self):
        self.backing()
        self.store.fail_after_publish = True
        with self.assertRaises(CopyError):
            self.execute()
        published = fixtures.identity(self.output)
        self.backing()
        self.assertEqual(self.confirm(), self.execute())
        self.assertEqual(fixtures.identity(self.output), published)
        self.assertEqual(self.store.publications, 0)
        self.assertEqual(self.output.read_bytes(), fixtures.PDF)
        self.assert_original()

    def test_backing_case_domain_is_distinct_from_the_archive_journal_domain(self):
        self.backing()
        alias = self.output.with_name(self.output.name.upper())
        alias.write_bytes(fixtures.PDF)
        before = fixtures.identity(alias)
        aliases_resolve = self.output.exists()
        claimed = os.getenv("ARC_BACKING_CASE")
        if claimed:
            self.assertIn(claimed, ("folded", "distinct"))
            self.assertEqual(aliases_resolve, claimed == "folded")
        if aliases_resolve:
            with self.assertRaises(CopyError):
                self.execute()
            self.assertEqual(self.store.publications, 0)
        else:
            self.execute()
            self.assertNotEqual(fixtures.identity(self.output), before)
        self.assertEqual(fixtures.identity(alias), before)
        self.assert_original()

    def test_at_publish_the_kernel_rechecks_its_own_case_domain(self):
        self.backing()
        alias = self.output.with_name(self.output.name.upper())
        alias.write_bytes(fixtures.PDF)
        aliases_resolve = self.output.exists()
        alias.unlink()
        self.store.before_publish = lambda: alias.write_bytes(fixtures.PDF)
        if aliases_resolve:
            with self.assertRaises(CopyError):
                self.execute()
            self.assertEqual(self.store.publications, 0)
        else:
            self.execute()
            self.assertNotEqual(fixtures.identity(self.output), fixtures.identity(alias))
            other = replace(self.plan, destination_name=alias.name)
            with self.assertRaises(CopyError):
                self.execute(other)
        self.assert_original()
