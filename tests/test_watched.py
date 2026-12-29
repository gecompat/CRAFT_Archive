"""Exercise named watched acknowledgements with a real private journal."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from craft_archive import transfer
from craft_archive.intake import Assignment, IntakeError, Pending
from craft_archive.watched import WatchedIntake, WatchedJournal


class WatchedIntakeTests(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory(prefix="archive-watched-")
        self.addCleanup(area.cleanup)
        root = Path(area.name).resolve()
        source_dir = root / "incoming"
        source_dir.mkdir(mode=0o700)
        self.directory = root / "journal"
        self.directory.mkdir(mode=0o700)
        (self.directory / "intake.lock").touch(exist_ok=False)
        self.source = source_dir / "scan.txt"
        self.source.write_bytes(b"synthetic watched intake")
        self.item = Assignment("scan", self.source, "first", sha256(self.source.read_bytes()).hexdigest(),
                               mode="watched")
        self.allowed = True
        self.journal = WatchedJournal.bind(self.directory)

    def start(self):
        return WatchedIntake(
            lambda key: self.item if key == "scan" else None,
            lambda actor, _, actions: self.allowed and actor == "operator" and actions == ("inspect",),
            self.journal,
        )

    def records(self):
        return sorted(self.directory.glob("intake-*.json"))

    def test_only_named_authorized_complete_watched_input(self):
        watched = self.start()
        with self.assertRaises(PermissionError):
            watched.observe("operator", "missing")
        with self.assertRaises(PermissionError):
            watched.observe("other", "scan")
        original = self.item
        self.item = replace(original, mode="once")
        with self.assertRaises(IntakeError):
            watched.observe("operator", "scan")
        self.item = replace(original, revision=None)
        with self.assertRaises(Pending):
            watched.reconcile("operator", "scan")
        self.assertEqual(self.records(), [])
        self.item = original
        accepted = watched.reconcile("operator", "scan")
        self.assertTrue(accepted.new)
        self.assertEqual(accepted.receipt.assignment, original)
        recovered = self.start().observe("operator", "scan")
        self.assertEqual(recovered, replace(accepted, new=False))
        self.assertEqual([p.name for p in self.records()], [f"intake-{accepted.reference}.json"])
        self.assertEqual(self.source.read_bytes(), b"synthetic watched intake")

    def test_missing_and_foreign_assignments_are_indistinguishable(self):
        watched = self.start()
        for call in (watched.observe, watched.reconcile):
            with self.subTest(call=call.__name__):
                failures = []
                for actor, key in (("operator", "missing"), ("other", "scan")):
                    with self.assertRaises(PermissionError) as denied:
                        call(actor, key)
                    failures.append(denied.exception.args)
                self.assertEqual(failures[0], failures[1])
        self.assertEqual(self.records(), [])

    def replace_source(self):
        replacement = self.source.with_suffix(".tmp")
        replacement.write_bytes(self.source.read_bytes())
        replacement.replace(self.source)

    def test_stamp_change_under_the_journal_hold_is_pending(self):
        original_lock = transfer._read_only_file_lock

        @contextmanager
        def lock_with_replaced_source(path):
            with original_lock(path) as check:
                self.replace_source()
                yield check

        with patch.object(transfer, "_read_only_file_lock", lock_with_replaced_source):
            with self.assertRaises(Pending):
                self.start().observe("operator", "scan")
        self.assertEqual(self.records(), [])

    def test_final_authority_callback_cannot_replace_the_confirmed_source(self):
        publish = transfer._replace_record
        published = False
        checks_after_publish = 0

        def mark_published(*args):
            nonlocal published
            publish(*args)
            published = True

        def authorize(actor, assignment, actions):
            nonlocal checks_after_publish
            self.assertEqual((actor, assignment, actions), ("operator", self.item, ("inspect",)))
            if published:
                checks_after_publish += 1
                if checks_after_publish == 2:
                    self.replace_source()
            return True

        watched = WatchedIntake(lambda key: self.item if key == "scan" else None, authorize, self.journal)
        with patch.object(transfer, "_replace_record", mark_published):
            with self.assertRaises(Pending):
                watched.observe("operator", "scan")
        self.assertEqual(checks_after_publish, 2)
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.source.read_bytes(), b"synthetic watched intake")

    def test_lost_reply_is_recovered_in_a_new_process(self):
        code = """
import json
import os
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from craft_archive import transfer
from craft_archive.intake import Assignment
from craft_archive.watched import WatchedIntake, WatchedJournal
source, directory, revision, identity, stamp, action = sys.argv[2:]
journal = WatchedJournal(Path(directory), tuple(json.loads(identity)), tuple(json.loads(stamp)))
item = Assignment("scan", Path(source), "first", revision, mode="watched")
intake = WatchedIntake(lambda key: item if key == item.key else None,
                       lambda actor, *_: actor == "operator", journal)
if action == "observe":
    publish = transfer._replace_record
    def exit_after_publish(*args):
        publish(*args)
        os._exit(73)
    transfer._replace_record = exit_after_publish
    intake.observe("operator", "scan")
    sys.exit(1)
original = intake.reconcile("operator", "scan")
print(json.dumps([original.new, original.reference, original.receipt.assignment.revision]))
"""
        src = str(Path(transfer.__file__).resolve().parents[1])
        command = [sys.executable, "-I", "-B", "-c", code, src, str(self.source), str(self.directory),
                   self.item.revision, json.dumps(self.journal.identity), json.dumps(self.journal.lock_stamp)]
        interrupted = subprocess.run([*command, "observe"], capture_output=True, timeout=30)
        self.assertEqual(interrupted.returncode, 73, interrupted.stderr)
        self.assertEqual(interrupted.stdout, b"")
        [path] = self.records()
        confirmation = json.loads(path.read_bytes())
        result = subprocess.run([*command, "reconcile"], check=True, capture_output=True, timeout=30)
        self.assertEqual(json.loads(result.stdout), [False, confirmation["receipt"], self.item.revision])
        self.assertEqual(self.records(), [path])

    def test_competing_instances_use_one_acknowledgement(self):
        entered = Event()
        release = Event()
        publish = transfer._replace_record

        def blocked_publish(*args):
            entered.set()
            if not release.wait(timeout=10):
                raise AssertionError("competing intake did not finish")
            publish(*args)

        other = self.start()
        with patch.object(transfer, "_replace_record", blocked_publish), ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.start().observe, "operator", "scan")
            try:
                self.assertTrue(entered.wait(timeout=10))
                with self.assertRaises(transfer.CopyError):
                    other.reconcile("operator", "scan")
            finally:
                release.set()
            accepted = first.result(timeout=10)
        self.assertTrue(accepted.new)
        self.assertEqual(other.reconcile("operator", "scan"), replace(accepted, new=False))
        self.assertEqual(len(self.records()), 1)

    def test_revoke_after_publish_or_during_readback_withholds_receipt(self):
        publish = transfer._replace_record

        def revoke_after_publish(*args):
            publish(*args)
            self.allowed = False

        with patch.object(transfer, "_replace_record", revoke_after_publish):
            with self.assertRaises(PermissionError):
                self.start().observe("operator", "scan")
        [path] = self.records()
        saved = path.read_bytes()
        self.allowed = True
        descriptor = transfer._descriptor

        def revoke_while_reading(stream):
            stamp = descriptor(stream)
            if stream.name == path or stream.name == str(path):
                self.allowed = False
            return stamp

        with patch.object(transfer, "_descriptor", revoke_while_reading):
            with self.assertRaises(PermissionError):
                self.start().reconcile("operator", "scan")
        self.assertEqual(path.read_bytes(), saved)
        self.allowed = True
        self.assertFalse(self.start().reconcile("operator", "scan").new)

    def test_replaced_source_and_replaced_lock_are_distinct(self):
        watched = self.start()
        initial = watched.observe("operator", "scan")
        self.replace_source()
        different = watched.reconcile("operator", "scan")
        self.assertTrue(different.new)
        self.assertNotEqual(different.reference, initial.reference)
        lock = self.journal.lock
        lock.rename(lock.with_suffix(".old"))
        lock.touch(exist_ok=False)
        with self.assertRaises(transfer.CopyError):
            self.start().reconcile("operator", "scan")
        self.assertEqual(len(self.records()), 2)


if __name__ == "__main__":
    unittest.main()
