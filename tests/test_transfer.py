"""Local synthetic transfer and recovery checks. No external files or services."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import errno
import hashlib
import json
import os
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
from uuid import uuid4

from craft_archive import transfer as t


def allowed():
    return True


class TransferTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory(prefix=f"archive-copy-{uuid4().hex}-")
        self.addCleanup(area.cleanup)
        self.area = Path(area.name).resolve()
        self.journal = self.area / "journal"
        self.journal.mkdir(mode=0o700)
        self.source = self.area / "input.bin"
        self.target = self.area / "output.bin"
        self.content = b"First page\nSecond page\n"
        self.source.write_bytes(self.content)

    def plan(self, authorize=allowed):
        return t.plan_copy(self.source, self.target, self.journal, authorize=authorize)

    def execute(self, plan, authorize=allowed, *, integrity=allowed):
        return t.execute_copy(plan, authorize=authorize, integrity=integrity)

    def test_exactly_one_decision_per_inspection_plan_execution_and_retry(self):
        decisions = []

        def authorize():
            decisions.append(True)
            return len(decisions) <= 3

        t.inspect_source(self.source, authorize=authorize)
        plan = self.plan(authorize)
        self.assertEqual(self.execute(plan, authorize).status, "copied")
        self.assertRaises(PermissionError, self.execute, plan, authorize)
        self.assertEqual(len(decisions), 4)
        self.assertEqual(self.target.read_bytes(), self.content)

    def test_preview_commit_and_second_worker_confirmation(self):
        before = set(self.area.rglob("*"))
        plan = self.plan()
        self.assertEqual(set(self.area.rglob("*")), before)
        self.assertEqual(plan.revision, hashlib.sha256(self.content).hexdigest())
        self.assertEqual(plan.revision, t.revision_of(self.source, authorize=allowed))
        self.assertEqual(plan.size, len(self.content))
        first = self.execute(plan)
        self.assertEqual(first.status, "copied")
        self.assertEqual(first.destination, self.target)
        self.assertFalse(self.source.samefile(self.target))
        self.assertEqual(self.target.read_bytes(), self.content)
        second = self.execute(self.plan())
        self.assertEqual(second.operation_id, first.operation_id)
        self.assertEqual(second.status, "confirmed")
        self.assertEqual(self.source.read_bytes(), self.content)
        self.assertEqual(len(list(self.journal.glob("*.json"))), 1)
        self.assertFalse(list(self.area.glob("*.part")))
        for file in self.journal.iterdir():
            self.assertNotIn(self.content, file.read_bytes())
            self.assertNotIn(self.source.name.encode(), file.read_bytes())

    def test_empty_file_and_multiple_blocks(self):
        for index, content in enumerate((b"", b"abcdefghij" * 100)):
            with self.subTest(index=index), patch.object(t, "_CHUNK", 101):
                self.source.write_bytes(content)
                self.target = self.area / f"output-{index}.bin"
                self.execute(self.plan())
                self.assertEqual(self.target.read_bytes(), content)

    def test_source_inspection_binds_the_exact_file_even_with_equal_bytes(self):
        digest, stamp = t.inspect_source(self.source, authorize=allowed)
        plan = self.plan()
        self.assertEqual((digest, stamp), (plan.revision, plan.source_stamp))
        with self.assertRaises(AttributeError):
            plan.source_stamp = ()
        self.source.rename(self.area / "prior.bin")
        self.source.write_bytes(self.content)
        current, replacement = t.inspect_source(self.source, authorize=allowed)
        self.assertEqual(digest, current)
        self.assertNotEqual(stamp, replacement)

    def test_unrecorded_staging_identity_requires_manual_review(self):
        plan = self.plan()
        sync = t._sync

        def interrupted(directory):
            if directory == self.target.parent:
                raise OSError(errno.EIO, "interrupted before identity was recorded")
            sync(directory)

        with patch.object(t, "_sync", interrupted), self.assertRaises(t.CopyError):
            self.execute(plan)
        stage, = self.area.glob("*.part")
        original = stage.stat()
        self.assertEqual(t._record(plan)["phase"], "reserved")
        self.assertEqual(t._record(plan)["stamp"], [])
        with self.assertRaisesRegex(t.CopyError, "Inspect ownership"):
            self.execute(self.plan())
        self.assertTrue(os.path.samestat(original, stage.stat()))
        self.assertEqual(stage.read_bytes(), b"")
        self.assertEqual(self.source.read_bytes(), self.content)
        self.assertFalse(self.target.exists())

    def test_missing_rights_and_callback_failure(self):
        def error():
            raise RuntimeError("private message")
        plan = self.plan()
        for auth in (lambda: False, lambda: 1, lambda: None, error):
            with self.assertRaises(PermissionError):
                self.plan(auth)
            with self.assertRaises(PermissionError):
                self.execute(plan, auth)
        self.assertEqual(list(self.journal.iterdir()), [])
        self.assertFalse(self.target.exists())

    def test_rule_changes_immediately_before_publication(self):
        plan = self.plan()

        def still_allowed():
            return not any(json.loads(path.read_bytes())["phase"] == "prepared"
                           for path in self.journal.glob("*.json"))

        with self.assertRaises(PermissionError):
            self.execute(plan, integrity=still_allowed)
        self.assertFalse(self.target.exists())
        with self.assertRaises(PermissionError):
            self.execute(plan, lambda: False)
        self.assertEqual(self.execute(self.plan()).status, "copied")

    def test_new_path_and_same_bytes_in_new_source_are_not_the_plan(self):
        plan = self.plan()
        with self.assertRaises(t.CopyError):
            self.execute(replace(plan, destination=self.area / "other.bin"))
        self.source.rename(self.area / "prior.bin")
        self.source.write_bytes(self.content)
        with self.assertRaises(t.CopyError):
            self.execute(plan)
        self.assertFalse(self.target.exists())

    def test_cancellation_during_final_checksum_prevents_publication(self):
        digest = t._digest
        denied = Event()
        plan = self.plan()

        def verify(path, stamp):
            value = digest(path, stamp)
            if path.suffix == ".part" and t._record(plan)["phase"] == "prepared":
                denied.set()
            return value

        with patch.object(t, "_digest", verify), self.assertRaises(PermissionError):
            self.execute(plan, integrity=lambda: not denied.is_set())
        self.assertTrue(denied.is_set())
        self.assertFalse(self.target.exists())
        self.assertEqual(self.source.read_bytes(), self.content)

    def test_cancellation_during_last_confirmation_withholds_result(self):
        digest = t._digest
        denied = Event()
        plan = self.plan()

        def verify(path, stamp):
            value = digest(path, stamp)
            if path == self.target and t._record(plan)["phase"] == "complete":
                denied.set()
            return value

        with patch.object(t, "_digest", verify), self.assertRaises(PermissionError):
            self.execute(plan, integrity=lambda: not denied.is_set())
        self.assertTrue(denied.is_set())
        self.assertEqual(self.execute(self.plan()).status, "confirmed")

    def test_failed_journal_write_removes_only_owned_scratch(self):
        plan = self.plan()
        keep = self.journal / "other.tmp"
        keep.write_bytes(b"other")
        with patch.object(t.os, "replace", side_effect=OSError), self.assertRaises(t.CopyError):
            self.execute(plan)
        self.assertEqual(list(self.journal.glob("*.tmp")), [keep])
        self.assertEqual(keep.read_bytes(), b"other")
        self.assertFalse(self.target.exists())

    def test_identical_foreign_destination_and_replacement_are_preserved(self):
        plan = self.plan()
        self.target.write_bytes(self.content)
        with self.assertRaises(t.CopyError):
            self.plan()
        with self.assertRaises(t.CopyError):
            self.execute(plan)
        self.assertEqual(self.target.read_bytes(), self.content)
        self.target = self.area / "other.bin"
        plan = self.plan()
        self.execute(plan)
        self.target.rename(self.area / "previous.bin")
        with self.assertRaises(t.CopyError):
            self.execute(plan)
        self.target.write_bytes(self.content)
        with self.assertRaises(t.CopyError):
            self.execute(plan)

    def test_no_replace_if_another_process_wins_the_last_race(self):
        link = os.link

        def race(staged, destination):
            destination.write_bytes(b"other")
            link(staged, destination)

        plan = self.plan()
        with patch.object(t.os, "link", race), self.assertRaises(t.CopyError):
            self.execute(plan)
        with self.assertRaises(t.CopyError):
            self.execute(plan)
        self.assertEqual(self.target.read_bytes(), b"other")
        self.assertEqual(self.source.read_bytes(), self.content)

    def test_lost_confirmation_after_publication(self):
        link = os.link

        def lost(*args):
            link(*args)
            raise OSError(errno.EIO, "unconfirmed")

        plan = self.plan()
        with patch.object(t.os, "link", lost), self.assertRaises(t.CopyError):
            self.execute(plan)
        self.assertEqual(self.target.read_bytes(), self.content)
        with self.assertRaises(PermissionError):
            self.execute(plan, lambda: False)
        with patch.object(t.os, "link", side_effect=AssertionError):
            self.assertEqual(self.execute(self.plan()).status, "confirmed")
        self.assertFalse(list(self.area.glob("*.part")))

    def test_changed_source_after_partial_copy_is_preserved(self):
        plan = self.plan()

        def changed():
            for stage in self.area.glob("*.part"):
                if stage.stat().st_size and self.source.stat().st_size == plan.size:
                    self.source.write_bytes(b"foreign")
            return True

        with patch.object(t, "_CHUNK", 4), self.assertRaises(t.CopyError):
            self.execute(plan, integrity=changed)
        with self.assertRaises(t.CopyError):
            self.plan()
        self.assertEqual(self.source.read_bytes(), b"foreign")
        self.assertFalse(self.target.exists())

    def test_resume_after_insufficient_space_and_detect_tampered_prefix(self):
        def partial(plan, stage, stamp, authorize):
            with stage.open("ab") as stream:
                stream.write(self.content[:4])
            raise OSError(errno.ENOSPC, "full")

        for damaged in (False, True):
            with self.subTest(damaged=damaged):
                self.target = self.area / f"target-{damaged}.bin"
                plan = self.plan()
                with patch.object(t, "_copy_bytes", partial), self.assertRaises(t.CopyError):
                    self.execute(plan)
                self.assertFalse(self.target.exists())
                if damaged:
                    stage, = self.area.glob("*.part")
                    stage.write_bytes(b"bad")
                    with self.assertRaises(t.CopyError):
                        self.execute(self.plan())
                    self.assertEqual(stage.read_bytes(), b"bad")
                else:
                    self.assertEqual(self.execute(self.plan()).status, "copied")
                    self.assertEqual(self.target.read_bytes(), self.content)


    def test_journal_boundaries_resume_without_repeating_publication(self):
        save = t._save
        for phase in ("reserved", "copying", "prepared", "published", "complete"):
            with self.subTest(phase=phase):
                self.target = self.area / (phase + ".bin")
                plan = self.plan()

                def interrupt(*args):
                    saved = save(*args)
                    if saved["phase"] == phase:
                        raise OSError(errno.EIO, "interrupted")
                    return saved

                with patch.object(t, "_save", interrupt), self.assertRaises(t.CopyError):
                    self.execute(plan)
                self.assertEqual(self.execute(self.plan()).operation_id, plan.operation_id)
                self.assertEqual(self.target.read_bytes(), self.content)
                self.assertFalse(list(self.area.glob("*.part")))

    def test_worker_lock_and_retry(self):
        plan = self.plan()
        started, release = Event(), Event()
        write = t._copy_bytes

        def blocked(*args):
            started.set()
            self.assertTrue(release.wait(10))
            return write(*args)

        with patch.object(t, "_copy_bytes", blocked), ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.execute, plan)
            try:
                self.assertTrue(started.wait(10))
                with self.assertRaises(t.CopyError):
                    self.execute(plan)
            finally:
                release.set()
            self.assertEqual(first.result().status, "copied")
        self.assertEqual(self.execute(plan).status, "confirmed")

    def test_source_links_and_parent_traversal_are_rejected(self):
        with self.assertRaises(t.CopyError):
            t.plan_copy(self.source, self.journal / ".." / "other", self.journal, authorize=allowed)
        with self.assertRaises(t.CopyError):
            t.plan_copy(self.source, self.journal / "other", self.journal, authorize=allowed)
        os.link(self.source, self.area / "alias")
        with self.assertRaises(t.CopyError):
            self.plan()

    def test_reject_symbolic_directory(self):
        linked = self.area / "linked"
        separate = self.area / "separate"
        separate.mkdir()
        try:
            linked.symlink_to(separate, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Directory symlinks unavailable")
        with self.assertRaises(t.CopyError):
            t.plan_copy(self.source, linked / "file", self.journal, authorize=allowed)

    @unittest.skipUnless(os.name == "nt", "Windows directory junctions only")
    def test_reject_windows_junction(self):
        import _winapi

        separate = self.area / "separate"
        separate.mkdir()
        linked = self.area / "junction"
        _winapi.CreateJunction(str(separate), str(linked))
        try:
            with self.assertRaises(t.CopyError):
                t.plan_copy(self.source, linked / "file", self.journal, authorize=allowed)
            self.assertEqual(list(separate.iterdir()), [])
        finally:
            linked.rmdir()

    def test_modified_staging_and_altered_journal_fail_closed(self):
        plan = self.plan()
        with patch.object(t, "_publish", side_effect=OSError), self.assertRaises(t.CopyError):
            self.execute(plan)
        stage, = self.area.glob("*.part")
        stage.write_bytes(b"changed")
        with self.assertRaises(t.CopyError):
            self.execute(plan)
        self.assertFalse(self.target.exists())
        record, = self.journal.glob("*.json")
        record.write_text("{}")
        with self.assertRaises(t.CopyError):
            self.execute(plan)
        self.assertEqual(stage.read_bytes(), b"changed")
