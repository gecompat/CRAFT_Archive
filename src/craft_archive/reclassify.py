"""Review and relocate explicitly registered files in one private local archive."""

from collections import Counter
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re

from . import transfer as storage


@dataclass(frozen=True)
class Entry:
    """Trusted inventory record for a confirmed rule-based placement."""

    key: str
    path: Path
    revision: str
    stamp: tuple[int, ...]
    rule: str
    pages: int
    year: str
    supplier: str
    manual: bool = False

    def __post_init__(self):
        if (not self.key or not self.rule or not re.fullmatch("[0-9a-f]{64}", self.revision)
                or len(self.stamp) != 6 or self.stamp[-1] != 1
                or type(self.pages) is not int or self.pages < 1
                or not re.fullmatch("[0-9]{4}", self.year)
                or not re.fullmatch("[a-z0-9][a-z0-9_-]{0,62}", self.supplier)
                or type(self.manual) is not bool):
            raise ValueError("Invalid archive entry.")


@dataclass(frozen=True)
class Rule:
    version: str
    by_supplier: bool = False

    def __post_init__(self):
        if type(self.version) is not str or not self.version or type(self.by_supplier) is not bool:
            raise ValueError("Invalid archive rule.")

    def target(self, root, entry):
        folder = root / entry.year
        if self.by_supplier:
            folder /= entry.supplier
        return folder / entry.path.name


@dataclass(frozen=True)
class Move:
    root: Path
    journal: Path
    entry: Entry
    destination: Path
    rule: Rule
    parents: tuple[tuple[int, int], ...]
    return_of: str | None = None
    restored_rule: str | None = None

    @property
    def operation_id(self):
        item = self.entry
        return storage._key([str(self.root), str(self.journal), item.key, str(item.path),
                             item.revision, item.stamp, item.rule, item.pages, item.year,
                             item.supplier, item.manual, str(self.destination), self.rule.version,
                             self.rule.by_supplier, self.parents, self.return_of, self.restored_rule])


@dataclass(frozen=True)
class Review:
    entry: Entry
    rule: Rule
    destination: Path
    status: str
    move: Move | None = None


@dataclass(frozen=True)
class Receipt:
    operation_id: str
    entry: Entry


_REQUIRED = ("inspect", "copy", "move", "delete")


def _exact_name(path, *, missing=False):
    """Refuse case aliases on both platforms even on case-sensitive storage."""
    with os.scandir(path.parent) as children:
        matches = [child.name for child in children if child.name.casefold() == path.name.casefold()]
    if missing and not matches:
        return
    storage._require(matches == [path.name], "Name is missing or ambiguous.")


def _paths(root, journal, source, target):
    for path in (root, journal, source, target):
        storage._safe_path(path)
    storage._require(root not in (*journal.parents, journal)
                     and journal not in root.parents, "Use a separate private journal.")
    for path in (source, target):
        storage._require(root in path.parents, "Path is outside the managed archive.")
    parents = storage._locations(source, target, journal)
    storage._require(parents[0][0] == parents[1][0], "Use a single local filesystem.")
    for path in (source, target):
        for folder in reversed(path.parents):
            if root in folder.parents:
                _exact_name(folder)
        _exact_name(path, missing=True)
    return parents


def preview(entries, rule, root, journal, *, authorize, selected=None):
    """Return read-only proposals, after one consistent authorization for the request.

    authorize(entries, rule, root) returns the frozenset of keys allowed for
    metadata, whole-file inspection and observing the exact prospective target.
    """
    with storage._errors():
        entries = tuple(entries)
        keys = frozenset(entry.key for entry in entries)
        storage._require(len(keys) == len(entries), "Duplicate inventory keys.")
        wanted = keys if selected is None else frozenset(selected)
        candidates = tuple(entry for entry in entries if entry.key in wanted)
        try:
            visible = authorize(candidates, rule, root)
        except Exception:
            raise PermissionError("Archive review unavailable.") from None
        if type(visible) is not frozenset or not visible <= {entry.key for entry in candidates}:
            raise PermissionError("Archive review unavailable.")
        reviews = [_review(entry, rule, root, journal) for entry in candidates if entry.key in visible]
        targets = Counter(str(row.destination).casefold() for row in reviews if row.move)
        return tuple(replace(row, status="conflict", move=None)
                     if row.move and targets[str(row.destination).casefold()] > 1 else row
                     for row in reviews)


def _review(entry, rule, root, journal):
    target = rule.target(root, entry)
    if entry.manual:
        return Review(entry, rule, target, "manual")
    try:
        parents = _paths(root, journal, entry.path, target)
        source = storage._single(entry.path)
        storage._require(source == entry.stamp and storage._digest(entry.path, source) == entry.revision)
        if str(target) == str(entry.path):
            return Review(entry, rule, target, "unchanged")
        if storage._entry(target) is not None:
            return Review(entry, rule, target, "conflict")
        storage._require(entry.rule != rule.version, "Use a new rule version for a different placement.")
    except OSError:
        return Review(entry, rule, target, "blocked")
    return Review(entry, rule, target, "proposed", Move(root, journal, entry, target, rule, parents))


def _journal(move):
    return move.journal / ("move-" + move.operation_id + ".json")


def _record(move):
    path = _journal(move)
    if storage._entry(path) is None:
        return None
    stamp = storage._single(path)
    with storage._open(path, "rb") as stream:
        storage._require(storage._descriptor(stream) == stamp)
        data = json.loads(stream.read(4097))
    storage._require(storage._single(path) == stamp and stamp[2] <= 4096
                     and type(data) is dict and set(data) == {"operation", "phase", "stamp"}
                     and data["operation"] == move.operation_id
                     and data["phase"] in ("prepared", "linked", "complete")
                     and type(data["stamp"]) is list and len(data["stamp"]) == 6
                     and all(type(value) is int for value in data["stamp"]),
                     "Invalid move journal. Reconcile before continuing.")
    return data


def _guard(move, integrity):
    storage._allow(lambda: integrity(move))
    storage._require(not move.entry.manual and str(move.entry.path) != str(move.destination))
    if move.return_of is None:
        storage._require(str(move.destination) == str(move.rule.target(move.root, move.entry))
                         and move.entry.rule != move.rule.version and move.restored_rule is None)
    storage._require(_paths(move.root, move.journal, move.entry.path, move.destination) == move.parents)


def _save(move, old, phase, stamp, integrity):
    def check():
        _guard(move, integrity)
        storage._require(_record(move) == old)

    data = {"operation": move.operation_id, "phase": phase, "stamp": list(stamp)}
    storage._replace_record(_journal(move), data, move.parents[2], check)
    return data


def _check_destination(move, record):
    """Relate both names and link count to the durable state before removing a name."""
    source = storage._entry(move.entry.path)
    target = storage._entry(move.destination)
    expected = tuple(record["stamp"])
    storage._require(target and target[:4] == expected[:4]
                     and target[:4] == move.entry.stamp[:4])
    if source is not None:
        storage._require(record["phase"] != "complete" and source == target and target[-1] == 2)
        if record["phase"] == "linked":
            storage._require(target == expected)
    else:
        storage._require(record["phase"] in ("linked", "complete") and target[-1] == 1)
        if record["phase"] == "complete":
            storage._require(target == expected)
    storage._require(storage._digest(move.destination, target) == move.entry.revision)
    return source, target


def _prepare(move, record, integrity):
    if record is None or (record["phase"] == "prepared" and storage._entry(move.destination) is None):
        source = storage._single(move.entry.path)
        storage._require(source == move.entry.stamp
                         and storage._digest(move.entry.path, source) == move.entry.revision
                         and storage._entry(move.destination) is None)
        if record is None:
            record = _save(move, None, "prepared", source, integrity)
        storage._sync(move.journal)
        _guard(move, integrity)
        storage._require(_record(move) == record and storage._single(move.entry.path) == source)
        os.link(move.entry.path, move.destination)
    return record


def execute(move, *, approved_id, authorize, integrity):
    """Execute one confirmed move or reconcile its journal under fresh authorization."""
    with storage._errors():
        storage._require(approved_id == move.operation_id, "Confirm this exact move first.")
        storage._allow(lambda: authorize(move, _REQUIRED))
        _guard(move, integrity)
        with storage._file_lock(move.journal / "reclassify.lock"):
            _guard(move, integrity)
            record = _prepare(move, _record(move), integrity)
            if record["phase"] == "prepared":
                _, target = _check_destination(move, record)
                storage._sync(move.destination.parent)
                record = _save(move, record, "linked", target, integrity)
            if record["phase"] == "linked":
                storage._sync(move.journal)
                _guard(move, integrity)
                source, target = _check_destination(move, record)
                _guard(move, integrity)
                storage._require(_record(move) == record and storage._entry(move.destination) == target
                                 and storage._entry(move.entry.path) == source)
                if source is not None:
                    move.entry.path.unlink()
                storage._sync(move.entry.path.parent)
                _, target = _check_destination(move, record)
                record = _save(move, record, "complete", target, integrity)
            _guard(move, integrity)
            _, target = _check_destination(move, record)
            _guard(move, integrity)
            storage._require(_record(move) == record and storage._single(move.destination) == target
                             and storage._entry(move.entry.path) is None)
            updated = replace(move.entry, path=move.destination, stamp=target,
                              rule=move.restored_rule or move.rule.version)
            return Receipt(move.operation_id, updated)


def preview_return(forward, receipt, current, rule, *, authorize):
    """Review a separate reverse move against the current inventory and original receipt."""
    with storage._errors():
        storage._allow(lambda: authorize(forward, receipt, current, rule))
        storage._require(forward.return_of is None and receipt.operation_id == forward.operation_id)
        storage._require(_paths(forward.root, forward.journal, forward.entry.path,
                                forward.destination) == forward.parents)
        record = _record(forward)
        storage._require(record and record["phase"] == "complete", "Original move is not confirmed.")
        _, stamp = _check_destination(forward, record)
        expected = replace(forward.entry, path=forward.destination, stamp=stamp,
                           rule=forward.rule.version)
        storage._require(current == receipt.entry == expected
                         and str(current.path) == str(expected.path), "Archive entry changed.")
        parents = _paths(forward.root, forward.journal, current.path, forward.entry.path)
        return Move(forward.root, forward.journal, current, forward.entry.path, rule, parents,
                    forward.operation_id, forward.entry.rule)
