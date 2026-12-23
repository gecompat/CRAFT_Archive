"""ARC-23 synthetic inventory and same-volume recovery checks."""

from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from craft_archive import reclassify as r
from craft_archive.transfer import CopyError, inspect_source


class ReclassificationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.root, self.journal = home / "archive", home / "journal"
        self.root.mkdir()
        self.journal.mkdir(mode=0o700)
        self.old = r.Rule("by-year")
        self.rule = r.Rule("by-year-and-supplier", by_supplier=True)
        self.item = self.entry("one")
        self.current = self.item
        self.rights = {action: {1, 2} for action in ("inspect", "copy", "move", "delete")}

    def entry(self, key, *, year="2025", supplier="vendor-a", placed=False, manual=False):
        year_dir = self.root / year
        supplier_dir = year_dir / supplier
        supplier_dir.mkdir(parents=True, exist_ok=True)
        path = (supplier_dir if placed else year_dir) / (key + ".txt")
        path.write_bytes(b"synthetic page one\nsynthetic page two\n")
        revision, stamp = inspect_source(path, authorize=lambda: True)
        return r.Entry(key, path, revision, stamp, self.old.version, 2, year, supplier, manual)

    def review(self, entries=None, *, selected=None, authorize=None):
        return r.preview(entries or [self.item], self.rule, self.root, self.journal,
                         selected=selected, authorize=authorize or self.allow_review)

    @staticmethod
    def allow_review(entries, rule, root):
        return frozenset(entry.key for entry in entries)

    def authorize(self, move, actions):
        pages = set(range(1, move.entry.pages + 1))
        return actions == ("inspect", "copy", "move", "delete") and all(
            pages <= self.rights.get(action, set()) for action in actions)

    def integrity(self, move):
        return self.current == move.entry and self.rule == move.rule

    def execute(self, move):
        return r.execute(move, approved_id=move.operation_id, authorize=self.authorize,
                         integrity=self.integrity)

    def return_move(self, move, receipt):
        return r.preview_return(move, receipt, self.current, self.rule,
                                authorize=lambda *args: True)

    def test_inventory_preview_and_selection(self):
        unchanged = self.entry("same", year="2024", placed=True)
        manual = self.entry("manual", manual=True)
        occupied = self.entry("occupied", supplier="vendor-b")
        secret = self.entry("secret")
        self.rule.target(self.root, occupied).write_bytes(b"unrelated")
        supplied = [self.item, unchanged, manual, occupied, secret]
        snapshot = {p: p.read_bytes() for p in self.root.rglob("*.txt")}
        calls = []

        def review_grants(entries, rule, root):
            calls.append(rule)
            return frozenset(entry.key for entry in entries if entry != secret)

        reviews = self.review(supplied, authorize=review_grants)
        self.assertEqual([row.status for row in reviews], ["proposed", "unchanged", "manual", "conflict"])
        self.assertEqual(calls, [self.rule])
        self.assertEqual({p: p.read_bytes() for p in self.root.rglob("*.txt")}, snapshot)
        self.assertEqual(list(self.journal.iterdir()), [])
        choice = self.review(supplied, selected=["one", "secret"], authorize=review_grants)
        self.assertEqual([row.entry.key for row in choice], ["one"])
        self.execute(choice[0].move)
        for row in (unchanged, manual, occupied, secret):
            self.assertEqual(row.path.read_bytes(), snapshot[row.path])

    def test_exact_approval_and_page_rights(self):
        move = self.review()[0].move
        with self.assertRaises(CopyError):
            r.execute(move, approved_id="", authorize=self.authorize, integrity=self.integrity)
        for action in tuple(self.rights):
            with self.subTest(action=action):
                self.rights[action] = {1}
                with self.assertRaises(PermissionError):
                    self.execute(move)
                self.rights[action] = {1, 2}
        self.assertTrue(self.item.path.exists())
        self.assertFalse(move.destination.exists())
        self.assertEqual(list(self.journal.iterdir()), [])

    def test_changed_rule_and_replaced_source(self):
        move = self.review()[0].move
        self.rule = replace(self.rule, version="newer")
        with self.assertRaises(PermissionError):
            self.execute(move)
        self.rule = move.rule
        replacement = self.item.path.with_suffix(".new")
        replacement.write_bytes(self.item.path.read_bytes())
        replacement.replace(self.item.path)
        with self.assertRaises(CopyError):
            self.execute(move)
        self.assertFalse(move.destination.exists())

    def test_target_conflict_after_approval_including_case_alias(self):
        move = self.review()[0].move
        alias = move.destination.with_name(move.destination.name.upper())
        alias.write_bytes(b"unrelated")
        with self.assertRaises(CopyError):
            self.execute(move)
        self.assertTrue(self.item.path.exists())
        self.assertEqual(alias.read_bytes(), b"unrelated")

    def test_existing_hard_link_blocks_review(self):
        os.link(self.item.path, self.item.path.with_suffix(".alias"))
        self.assertEqual(self.review()[0].status, "blocked")

    def test_interruption_after_link_then_revocation_and_retry(self):
        move = self.review()[0].move
        link = os.link

        def publish_and_stop(source, destination):
            link(source, destination)
            raise OSError("interrupted")

        with patch.object(r.os, "link", publish_and_stop), self.assertRaises(CopyError):
            self.execute(move)
        self.assertTrue(self.item.path.samefile(move.destination))
        self.rights["delete"].clear()
        with self.assertRaises(PermissionError):
            self.execute(move)
        self.assertTrue(self.item.path.exists())
        self.rights["delete"] = {1, 2}
        receipt = self.execute(move)
        self.assertFalse(self.item.path.exists())
        self.assertEqual(receipt, self.execute(move))
        self.assertEqual(receipt.entry.stamp[:2], self.item.stamp[:2])

    def test_modified_published_file_refuses_removal(self):
        move = self.review()[0].move
        original_unlink = Path.unlink

        def locked(path, *args, **kwargs):
            if path == self.item.path:
                raise OSError("locked")
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", locked), self.assertRaises(CopyError):
            self.execute(move)
        original_unlink(move.destination)
        move.destination.write_bytes(self.item.path.read_bytes())
        with self.assertRaises(CopyError):
            self.execute(move)
        self.assertTrue(self.item.path.exists())
        self.assertFalse(self.item.path.samefile(move.destination))

    def test_lost_confirmation_after_source_unlink(self):
        move = self.review()[0].move
        save = r._save

        def interrupt(plan, record, phase, stamp, integrity):
            if phase == "complete":
                raise OSError("interrupted")
            return save(plan, record, phase, stamp, integrity)

        with patch.object(r, "_save", interrupt), self.assertRaises(CopyError):
            self.execute(move)
        self.assertFalse(self.item.path.exists())
        receipt = self.execute(move)
        self.assertEqual(receipt, self.execute(move))
        self.assertEqual(receipt.entry.stamp[:2], self.item.stamp[:2])
        self.assertEqual(receipt.entry.revision, self.item.revision)
        self.assertEqual(receipt.entry.key, self.item.key)
        self.assertEqual(receipt.entry.pages, self.item.pages)

    def test_worker_lock_and_damaged_journal(self):
        move = self.review()[0].move
        with r.storage._file_lock(self.journal / "reclassify.lock"):
            with self.assertRaises(CopyError):
                self.execute(move)
        self.assertTrue(self.item.path.exists())
        self.assertFalse(move.destination.exists())
        r._journal(move).write_bytes(b"damaged")
        with self.assertRaises(CopyError):
            self.execute(move)
        self.assertEqual(r._journal(move).read_bytes(), b"damaged")
        self.assertTrue(self.item.path.exists())

    def test_colliding_proposals(self):
        first = self.entry("invoice", supplier="vendor-b", placed=True)
        second = self.entry("invoice", placed=True)
        second = replace(second, key="another", supplier="vendor-c")
        first = replace(first, supplier="vendor-c")
        (self.root / first.year / "vendor-c").mkdir()
        self.assertEqual([row.status for row in self.review([first, second])],
                         ["conflict", "conflict"])
        self.assertEqual([row.status for row in self.review([first, second], selected=[first.key])],
                         ["proposed"])
        self.assertTrue(first.path.exists())
        self.assertTrue(second.path.exists())

    def test_return_requires_vacant_original_place_and_fresh_rights(self):
        move = self.review()[0].move
        receipt = self.execute(move)
        self.current = receipt.entry
        undo = self.return_move(move, receipt)
        self.item.path.write_bytes(b"new occupant")
        with self.assertRaises(CopyError):
            self.execute(undo)
        self.assertEqual(self.item.path.read_bytes(), b"new occupant")
        self.assertTrue(move.destination.exists())
        self.item.path.unlink()
        self.rights["move"] = {1}
        with self.assertRaises(PermissionError):
            self.execute(undo)
        self.rights["move"] = {1, 2}
        restored = self.execute(undo)
        self.assertEqual(restored.entry.path, self.item.path)
        self.assertEqual(restored.entry.rule, self.old.version)
        self.assertEqual(restored.entry.stamp[:2], self.item.stamp[:2])
        self.assertFalse(move.destination.exists())
        self.assertEqual(restored, self.execute(undo))


if __name__ == "__main__":
    unittest.main()
