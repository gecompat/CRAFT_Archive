"""Private catalog integration exercises on fictional files and local SQLite."""

from contextlib import closing
from hashlib import sha256
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from craft_archive import reclassify, transfer
from craft_archive.batches import BatchArchive, BatchSource, DocumentApproval
from craft_archive.catalog import Catalog, CatalogError, PageReference, Provenance
from craft_archive.intake import Assignment, Intake
from craft_archive.scans import Page, ScanBatch


class CatalogTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name).resolve()
        self.root, self.journal, self.inbox = (home / name for name in ("archive", "journal", "inbox"))
        for directory in (self.root, self.journal, self.inbox):
            directory.mkdir(mode=0o700)
        self.db = home / "catalog.sqlite"
        self.events = []
        self.compare = True
        self.review = True

    def authorize(self, actor, actions, occurrences):
        if actor == "operator":
            return not ("compare" in actions and not self.compare or
                        "decide_similarity" in actions and not self.review)
        return actions == ("read",) and all(item.provenance.source == actor for item in occurrences)

    def open(self, sink=None):
        return Catalog(self.db, self.root, authorize=self.authorize,
                       diagnostics=self.events.append if sink is None else sink,
                       authorize_diagnostic=lambda actor, reference: actor == "diagnostician")

    def archive(self, key, content, *, year="2025", name=None, corrected=None):
        source = self.inbox / key
        source.write_bytes(content)
        target = self.root / year / (name or key + ".txt")
        target.parent.mkdir(exist_ok=True)
        assignment = Assignment(key, source, "year", sha256(content).hexdigest(),
                                action="archive", targets=(target,), keep_source=True,
                                corrected_revision=sha256(corrected).hexdigest() if corrected else None)
        intake = Intake(lambda _: assignment, lambda *args: True)
        preview = intake.prepare("operator", intake.observe("operator", key), self.journal, corrected=corrected)
        result = intake.execute("operator", preview)
        self.assertEqual(result.status, "retained")
        return result.placement

    def register(self, catalog, placement, source, *, year="2025", pages=(1,), job=None):
        original = self.inbox / placement.key
        revision = sha256(original.read_bytes()).hexdigest() if original.exists() else placement.revision
        return catalog.register("operator", placement, job=job or "job-" + placement.key,
                                provenance=Provenance(source, revision, pages), year=year, supplier="vendor")

    def groups(self):
        # Private white-box evidence. No public catalog response exposes group IDs or counts.
        with closing(sqlite3.connect(self.db)) as db:
            return dict(db.execute("SELECT key, content FROM occurrences"))

    def test_read_only_area_lock_excludes_writer_and_preserves_catalog_and_source(self):
        source = self.inbox / "paper"
        placement = self.archive(source.name, b"Synthetic archived page")
        with self.open() as catalog:
            self.register(catalog, placement, source.name)
        lock = self.journal / "catalog-area.lock"
        lock.touch()
        home = self.root.parent
        before = {path: (path.stat().st_ino, path.read_bytes()) for path in home.rglob("*") if path.is_file()}

        child = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from craft_archive import transfer
path = Path(sys.argv[2])
try:
    manager = (transfer._read_only_file_lock(path) if sys.argv[3] == 'read'
               else transfer._file_lock(path, create=False))
    with manager:
        pass
except transfer.CopyError:
    sys.exit(17)
"""

        def claim(mode):
            package = Path(transfer.__file__).resolve().parents[1]
            result = subprocess.run([sys.executable, "-IB", "-c", child, str(package), str(lock), mode],
                                    timeout=10, capture_output=True)
            self.assertEqual((result.stdout, result.stderr), (b"", b""))
            return result.returncode

        with transfer._file_lock(lock, create=False):
            self.assertEqual(claim("read"), 17)
        with transfer._read_only_file_lock(lock):
            self.assertEqual(claim("write"), 17)
            with Catalog(self.db, self.root, authorize=self.authorize, read_only=True) as catalog:
                entries = catalog.inventory_area(source.name, authorize_area=lambda *_: True)
                self.assertEqual([entry.path for entry in entries], [placement.path])
                catalog.verify_snapshot()
        self.assertEqual(claim("write"), 0)
        self.assertEqual({path: (path.stat().st_ino, path.read_bytes()) for path in home.rglob("*") if path.is_file()},
                         before)

    def test_read_only_area_lock_neither_creates_nor_accepts_replaced_file(self):
        lock = self.journal / "catalog-area.lock"
        with self.assertRaises(transfer.CopyError), transfer._read_only_file_lock(lock):
            self.fail("A missing lock was created")
        self.assertFalse(lock.exists())
        lock.write_bytes(b"synthetic lock")
        saved = self.journal / "prior.lock"
        opened = transfer._open

        def replace_before_open(path, mode):
            self.assertEqual((path, mode), (lock, "rb"))
            lock.rename(saved)
            lock.write_bytes(saved.read_bytes())
            return opened(path, mode)

        with (patch.object(transfer, "_open", replace_before_open), self.assertRaises(transfer.CopyError),
              transfer._read_only_file_lock(lock)):
            self.fail("A replacement entered the lock")
        self.assertFalse(lock.samefile(saved))
        self.assertEqual(lock.read_bytes(), saved.read_bytes())

    def test_read_only_catalog_requires_existing_clean_rollback_database(self):
        def reader():
            return Catalog(self.db, self.root, authorize=self.authorize, read_only=True)

        with self.assertRaises(CatalogError):
            reader()
        self.assertFalse(self.db.exists())
        self.db.touch()
        with self.assertRaises(CatalogError):
            reader()
        self.assertEqual(self.db.read_bytes(), b"")
        self.db.unlink()

        with self.open():
            pass
        journal = self.db.with_name(self.db.name + "-journal")
        crash = (
            "import os, sqlite3, sys;"
            " db=sqlite3.connect(sys.argv[1]);"
            " db.execute('PRAGMA synchronous=FULL');"
            " db.execute('PRAGMA cache_size=2');"
            " db.execute('BEGIN IMMEDIATE');"
            " db.execute('UPDATE catalog_scope SET root=?', ('pending-' + 'x'*500000,));"
            " os._exit(73)"
        )
        child = subprocess.run([sys.executable, "-IB", "-c", crash, str(self.db)], timeout=15, check=False)
        self.assertEqual(child.returncode, 73)
        before = self.db.read_bytes(), self.db.stat().st_ino, journal.read_bytes()
        self.assertGreater(len(before[2]), 512)
        self.assertEqual(before[2][:8], bytes.fromhex("d9d505f920a163d7"))
        with self.assertRaises(CatalogError):
            reader()
        self.assertEqual((self.db.read_bytes(), self.db.stat().st_ino, journal.read_bytes()), before)
        # A regular writable open recovers the isolated control fixture.
        with self.open():
            pass
        self.assertFalse(journal.exists())

        with closing(sqlite3.connect(self.db)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            writer.execute("UPDATE catalog_scope SET root=root")
            writer.commit()
            files = {path.name: path.read_bytes() for path in self.db.parent.glob("catalog.sqlite*")}
            self.assertIn(self.db.name + "-wal", files)
            with self.assertRaises(CatalogError):
                reader()
            self.assertEqual({path.name: path.read_bytes() for path in self.db.parent.glob("catalog.sqlite*")},
                             files)
        self.assertEqual(list(self.db.parent.glob("catalog.sqlite*")), [self.db])
        with self.assertRaises(CatalogError):
            reader()
        self.assertEqual(list(self.db.parent.glob("catalog.sqlite*")), [self.db])

    def test_read_only_catalog_pins_snapshot_and_refuses_competing_journal(self):
        with self.open() as catalog:
            catalog.enable_batch_completion()
        before = self.db.read_bytes(), self.db.stat().st_ino
        with closing(sqlite3.connect(self.db, timeout=0)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            with self.assertRaises(CatalogError):
                Catalog(self.db, self.root, authorize=self.authorize, read_only=True)
            writer.rollback()
            with Catalog(self.db, self.root, authorize=self.authorize, read_only=True) as catalog:
                self.assertEqual(catalog.inventory_area("operator", authorize_area=lambda *_: True), ())
                with self.assertRaises(PermissionError):
                    catalog.enable_batch_completion()
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("UPDATE catalog_scope SET root='uncommitted'")
                with self.assertRaises(sqlite3.OperationalError):
                    writer.commit()
                # The read snapshot is stable, but a pending journal makes
                # the protected application lease uncertain at publication.
                with self.assertRaises(PermissionError):
                    catalog.verify_snapshot()
                writer.rollback()
                catalog.verify_snapshot()
        self.assertEqual((self.db.read_bytes(), self.db.stat().st_ino), before)
        self.assertEqual(list(self.db.parent.glob("catalog.sqlite*")), [self.db])

    def test_exact_content_groups_preserve_isolated_occurrences(self):
        data = b"first fictional original: same contents in two independently authorized documents"
        shared_a = self.archive("one", data, name="first.txt")
        shared_b = self.archive("two", data, name="second.txt")
        same_name = self.archive("three", b"completely different", year="2024", name="first.txt")
        with self.open() as catalog:
            entries = [self.register(catalog, shared_a, "owner-a"),
                       self.register(catalog, shared_b, "owner-b"),
                       self.register(catalog, same_name, "owner-b", year="2024")]
            self.assertEqual(catalog.inventory("owner-a", ("one", "two", "three", "absent")), (entries[0],))
            self.assertEqual(catalog.inventory("owner-b", ("one", "two", "three")), tuple(entries[1:]))
            one, two = (PageReference(entry.key, entry.revision, 1) for entry in entries[:2])
            self.assertEqual(catalog.resolve("owner-a", one), shared_a.path)
            with self.assertRaises(PermissionError):
                catalog.resolve("owner-a", two)
            with self.assertRaises(PermissionError):
                catalog.origins("owner-a", one)
            self.assertEqual(catalog.origins("operator", one).source, "owner-a")
        groups = self.groups()
        self.assertEqual(groups["one"], groups["two"])
        self.assertNotEqual(groups["one"], groups["three"])
        self.assertNotIn(data, self.db.read_bytes())
        self.assertEqual(shared_a.path.read_bytes(), data)
        self.assertEqual(shared_b.path.read_bytes(), data)

    def test_area_inventory_feeds_preview_and_observes_current_rights(self):
        grants = {"owner-a": {"one", "three"}, "owner-b": {"two"}, "empty-reader": set()}
        one = self.archive("one", b"first fictional file")
        two = self.archive("two", b"second fictional file", year="2024")
        three = self.archive("three", b"third fictional file", year="2024")
        for year in ("2024", "2025"):
            (self.root / year / "vendor").mkdir()

        def evidence():
            return {path: (path.stat(), path.read_bytes())
                    for path in (self.db, *self.inbox.iterdir(), *self.root.rglob("*.txt"),
                                 *self.journal.iterdir())}

        with self.open() as catalog:
            a = self.register(catalog, one, "owner-a")
            b = self.register(catalog, two, "owner-b", year="2024")
            c = self.register(catalog, three, "owner-a", year="2024")
            before = evidence()

            def scope(actor, bound, root):
                return actor in grants and bound is catalog and root == self.root

            def read(actor, actions, occurrences):
                return (actions == ("read",)
                        and all(item.entry.key in grants[actor] for item in occurrences))

            rule = reclassify.Rule("year-and-supplier", by_supplier=True)
            with patch.object(catalog, "_authorize", side_effect=read):
                with patch.object(transfer, "_open", side_effect=AssertionError("inventory opened a document")):
                    entries = catalog.inventory_area("owner-a", authorize_area=scope)
                self.assertEqual(entries, (a, c))
                self.assertEqual(catalog.inventory_area("owner-b", authorize_area=scope), (b,))
                self.assertEqual(catalog.inventory_area("empty-reader", authorize_area=scope), ())
                preview = reclassify.preview(entries, rule, self.root, self.journal,
                                             authorize=lambda *_: frozenset({"one", "three"}))
                self.assertEqual(tuple(row.entry for row in preview), entries)
                self.assertEqual(tuple(row.status for row in preview), ("proposed", "proposed"))
                grants["owner-a"].remove("one")
                self.assertEqual(catalog.inventory_area("owner-a", authorize_area=scope), (c,))
                self.assertEqual(catalog.inventory_area("owner-b", authorize_area=scope), (b,))
                self.assertEqual(catalog.inventory("owner-a", ("three", "absent", "one", "two")), (c,))
            after = evidence()
            self.assertEqual(before.keys(), after.keys())
            for path, (identity, contents) in before.items():
                actual, data = after[path]
                self.assertEqual((identity.st_dev, identity.st_ino, identity.st_mtime_ns, contents),
                                 (actual.st_dev, actual.st_ino, actual.st_mtime_ns, data))

    def test_area_inventory_checks_catalog_binding_before_reading_rows(self):
        one = self.archive("one", b"private fictional file")
        with self.open() as catalog, Catalog(self.db.with_name("other.sqlite"), self.root,
                                             authorize=self.authorize) as other:
            entry = self.register(catalog, one, "owner-a")
            statements = []
            catalog._db.set_trace_callback(statements.append)
            with self.assertRaises(PermissionError) as wrong_catalog:
                catalog.inventory_area("owner-a", authorize_area=lambda _, bound, root:
                                       bound is other and root == self.root)
            with self.assertRaises(PermissionError) as no_grant:
                catalog.inventory_area("owner-a", authorize_area=lambda *_: False)
            self.assertEqual(str(wrong_catalog.exception), str(no_grant.exception))
            self.assertEqual(statements, [])
            self.assertEqual(catalog.inventory("owner-a", ("one",)), (entry,))

    def test_area_inventory_refuses_changed_generation_and_uncertain_read(self):
        one = self.archive("one", b"first fictional file")
        two = self.archive("two", b"second fictional file")
        generation = 1

        def broken_sink(_):
            raise RuntimeError("diagnostic receiver unavailable")

        with self.open(broken_sink) as catalog:
            self.register(catalog, one, "owner-a")
            self.register(catalog, two, "owner-a")

            def pinned_scope(actor, bound, root):
                return actor == "owner-a" and bound is catalog and root == self.root and generation == 1

            def revoke_while_reading(actor, actions, occurrences):
                nonlocal generation
                generation = 2
                return self.authorize(actor, actions, occurrences)

            with patch.object(catalog, "_authorize", side_effect=revoke_while_reading):
                with self.assertRaises(PermissionError) as changed:
                    catalog.inventory_area("owner-a", authorize_area=pinned_scope)
            with self.assertRaises(PermissionError) as expired:
                catalog.inventory_area("owner-a", authorize_area=pinned_scope)
            self.assertEqual(str(changed.exception), str(expired.exception))

            generation = 1
            for uncertainty in (None, RuntimeError("private authorization details")):
                with self.subTest(kind=type(uncertainty).__name__):
                    with patch.object(catalog, "_authorize", side_effect=[True, uncertainty]):
                        with self.assertRaises(CatalogError) as unconfirmed:
                            catalog.inventory_area("owner-a", authorize_area=pinned_scope)
                    reference = unconfirmed.exception.notice.reference
                    self.assertIsNone(catalog.read_diagnostic("owner-a", reference))
                    diagnostic = catalog.read_diagnostic("diagnostician", reference)
                    self.assertEqual((diagnostic.operation, diagnostic.stage, diagnostic.cause),
                                     ("read_area_inventory", "authorization", "unknown"))
                    self.assertNotIn("private authorization details", repr(diagnostic))

    def test_area_inventory_does_not_confirm_a_partial_corrupt_catalog(self):
        one = self.archive("allowed", b"first fictional file")
        two = self.archive("foreign", b"second fictional file")
        with self.open() as catalog:
            entry = self.register(catalog, one, "owner-a")
            self.register(catalog, two, "owner-b")
            with catalog._db:
                catalog._db.execute("UPDATE occurrences SET metadata=? WHERE key=?", ("{", two.key))
            before = self.db.read_bytes()

            def scope(actor, bound, root):
                return actor == "owner-a" and bound is catalog and root == self.root

            with self.assertRaises(CatalogError) as incomplete:
                catalog.inventory_area("owner-a", authorize_area=scope)
            reference = incomplete.exception.notice.reference
            diagnostic = catalog.read_diagnostic("diagnostician", reference)
            self.assertEqual((diagnostic.operation, diagnostic.cause), ("read_area_inventory", "unknown"))
            self.assertNotIn(two.key, repr(diagnostic))
            self.assertEqual(self.db.read_bytes(), before)
            self.assertEqual(catalog.inventory("owner-a", ("allowed",)), (entry,))

    def test_no_candidate_read_without_compare_and_later_explicit_recheck(self):
        one = self.archive("one", b"same fictional content")
        two = self.archive("two", b"same fictional content")
        self.compare = False
        with self.open() as catalog:
            self.register(catalog, one, "owner-a")
            with patch.object(catalog, "_same_bytes", side_effect=AssertionError("unauthorized comparison")):
                self.register(catalog, two, "owner-b")
            self.assertNotEqual(self.groups()["one"], self.groups()["two"])
            self.compare = True
            self.register(catalog, two, "owner-b")
            self.assertEqual(self.groups()["one"], self.groups()["two"])

    def test_similarity_requires_current_rights_and_records_one_decision(self):
        with self.open() as catalog:
            for key, data, actor in (("one", b"fictional line one", "owner-a"),
                                     ("two", b"fictional line two", "owner-b"),
                                     ("three", b"fictional line three", "owner-a")):
                self.register(catalog, self.archive(key, data), actor)
            yes = catalog.suggest("operator", "one", "two")
            no = catalog.suggest("operator", "one", "three")
            with self.assertRaises(PermissionError):
                catalog.suggest("owner-a", "one", "two")
        with self.open() as catalog:
            self.assertEqual(catalog.proposal("operator", yes.proposal_id).state, "pending")
            with self.assertRaises(PermissionError):
                catalog.proposal("owner-a", yes.proposal_id)
            self.review = False
            with self.assertRaises(PermissionError):
                catalog.decide("operator", yes.proposal_id, accept=True)
            self.review = True
            accepted = catalog.decide("operator", yes.proposal_id, accept=True)
            declined = catalog.decide("operator", no.proposal_id, accept=False)
            self.assertEqual(accepted.state, "accepted")
            self.assertEqual(declined.state, "declined")
        with self.open() as catalog:
            self.assertEqual(catalog.decide("operator", yes.proposal_id, accept=True), accepted)
            self.assertEqual(catalog.suggest("operator", "three", "one"), declined)
            with self.assertRaises(CatalogError):
                catalog.decide("operator", no.proposal_id, accept=True)
        self.assertEqual(len(set(self.groups().values())), 3)

    def test_corrected_archive_move_and_return_resolve_after_restart(self):
        placement = self.archive("doc", b"fictional pages before review", corrected=b"fictional reviewed output")
        another = self.archive("other", b"similar fictional reviewed output")
        (placement.path.parent / "vendor").mkdir()
        rule = reclassify.Rule("year-and-supplier", by_supplier=True)
        with self.open() as catalog:
            entry = self.register(catalog, placement, "owner-a", pages=(3, 5))
            self.register(catalog, another, "owner-a")
            pending = catalog.suggest("operator", "doc", "other")
            ref = PageReference(entry.key, entry.revision, 2)
            move = reclassify.preview(catalog.inventory("operator", ("doc",)), rule, self.root, self.journal,
                                      authorize=lambda *args: frozenset({"doc"}))[0].move
            receipt = reclassify.execute(move, approved_id=move.operation_id,
                                         authorize=lambda *args: True, integrity=lambda *args: True)
            with self.assertRaises(CatalogError):
                catalog.resolve("owner-a", ref)
        with self.open() as catalog:
            forged = reclassify.Receipt(receipt.operation_id, entry)
            with self.assertRaises(CatalogError):
                catalog.apply_move("operator", move, forged)
            with self.assertRaises(PermissionError):
                catalog.apply_move("owner-a", move, receipt)
            self.assertEqual(catalog.apply_move("operator", move, receipt), receipt.entry)
            self.assertEqual(catalog.apply_move("operator", move, receipt), receipt.entry)
            with self.assertRaises(CatalogError):
                catalog.decide("operator", pending.proposal_id, accept=True)
        with self.open() as catalog:
            self.assertEqual(catalog.resolve("owner-a", ref), receipt.entry.path)
            self.assertEqual(catalog.origins("operator", ref).pages, (5,))
            undo = reclassify.preview_return(move, receipt, receipt.entry, rule, authorize=lambda *args: True)
            restored = reclassify.execute(undo, approved_id=undo.operation_id,
                                          authorize=lambda *args: True, integrity=lambda *args: True)
            self.assertEqual(catalog.apply_move("operator", undo, restored), restored.entry)
        with self.open() as catalog:
            self.assertEqual(catalog.resolve("owner-a", ref), placement.path)
            self.assertEqual(catalog.origins("operator", ref).revision,
                             sha256((self.inbox / "doc").read_bytes()).hexdigest())
            self.assertEqual(placement.path.read_bytes(), b"fictional reviewed output")

    def test_conflicting_job_never_replaces_existing_occurrence(self):
        one = self.archive("one", b"first fictional file")
        two = self.archive("two", b"second fictional file")
        with self.open() as catalog:
            original = self.register(catalog, one, "owner-a", job="shared-job")
            with self.assertRaises(CatalogError):
                self.register(catalog, two, "owner-b", job="shared-job")
            self.assertEqual(catalog.inventory("operator", ("one", "two")), (original,))
            self.assertEqual(catalog.resolve("owner-a", PageReference("one", original.revision, 1)), one.path)
        self.assertEqual(two.path.read_bytes(), b"second fictional file")

    def test_batch_placement_can_be_registered(self):
        source = self.inbox / "batch"
        source.write_bytes(b"fictional scan, two pages")
        revision, stamp = transfer.inspect_source(source, authorize=lambda: True)
        binding = BatchSource("batch", source, revision, stamp, 2)
        scan = ScanBatch([Page("batch", n, revision, n) for n in (1, 2)], [], authorize=lambda *args: False)
        scan.assign({"letter": (1,)}, pending=(2,))
        approvals = {}
        batch = BatchArchive(scan, binding, self.journal, current_source=lambda: binding,
                             load_approval=lambda actor, key: approvals.get(key), authorize=lambda *args: True)
        key = uuid4().hex
        output = b"fictional first letter"
        target = self.root / "letter.txt"
        approvals[key] = DocumentApproval(key, batch.layout, binding, "letter", target, "year",
                                          sha256(output).hexdigest(), output)
        result = batch.store("operator", key)
        self.assertEqual(result.status, "stored")
        with self.open() as catalog:
            entry = catalog.register("operator", result.placement, job="letter-job",
                                     provenance=Provenance("owner-a", revision, (1,)),
                                     year="2025", supplier="vendor")
            self.assertEqual(catalog.resolve("owner-a", PageReference(entry.key, entry.revision, 1)), target)
        self.assertTrue(source.exists())

    def test_replacement_hidden_and_missing_errors_and_sink_failure(self):
        item = self.archive("secret", b"fictional secret")
        with self.open() as catalog:
            entry = self.register(catalog, item, "owner-b")
        def broken(event):
            raise OSError("private sink data")

        with self.open(broken) as catalog:
            failures = []
            for key in (entry.key, "missing"):
                with self.assertRaises(PermissionError) as failure:
                    catalog.resolve("owner-a", PageReference(key, entry.revision, 1))
                failures.append(failure.exception)
            self.assertEqual(str(failures[0]), str(failures[1]))
            ref = failures[0].notice.reference
            self.assertIsNone(catalog.read_diagnostic("owner-a", ref))
            self.assertEqual(catalog.read_diagnostic("diagnostician", ref).cause, "unavailable")
            replacement = item.path.with_suffix(".new")
            replacement.write_bytes(item.path.read_bytes())
            replacement.replace(item.path)
            with self.assertRaises(CatalogError) as failure:
                catalog.resolve("owner-b", PageReference(entry.key, entry.revision, 1))
            self.assertNotIn(str(item.path), str(failure.exception))
            self.assertEqual(catalog.read_diagnostic("diagnostician", failure.exception.notice.reference).cause,
                             "catalog_conflict")
            self.assertEqual(item.path.read_bytes(), b"fictional secret")
