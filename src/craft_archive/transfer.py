"""Copy one approved whole file to a new local name. See docs/TRANSFER.md."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import stat
from typing import Callable
from uuid import uuid4


class CopyError(OSError):
    """Stop for review. Never infer that a failed call left no destination."""


@dataclass(frozen=True)
class CopyPlan:
    source: Path
    destination: Path
    journal_dir: Path
    revision: str
    size: int
    operation_id: str
    _source_stamp: tuple[int, ...]
    _parents: tuple[tuple[int, int], ...]

    corrected: bytes | None = field(default=None, repr=False)
    binding: str | None = None

    @property
    def output_revision(self):
        return self.revision if self.corrected is None else hashlib.sha256(self.corrected).hexdigest()

    @property
    def source_stamp(self) -> tuple[int, ...]:
        """Opaque identity and metadata observed when the source was read."""
        return self._source_stamp


@dataclass(frozen=True)
class CopyResult:
    destination: Path
    revision: str
    size: int
    operation_id: str
    status: str


_CHUNK = 1024 * 1024
_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
_CONFLICT = "File or directory changed. Preserve the inventory and review the transfer."


def _require(condition, message=_CONFLICT):
    if not condition:
        raise CopyError(message)


def _allow(authorize):
    try:
        if authorize() is True:
            return
    except Exception:
        pass
    raise PermissionError("Whole-file copy is not authorized.")


@contextmanager
def _errors(*passthrough):
    try:
        yield
    except passthrough:
        raise
    except (CopyError, PermissionError) as error:
        if isinstance(error, CopyError) or error.filename is None:
            raise
        raise CopyError("Storage access unavailable. Inspect the transfer.") from None
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise CopyError("Storage or journal unavailable. Reconcile before retrying.") from None


def _safe_path(path):
    _require(path.is_absolute() and ".." not in path.parts and not path.anchor.startswith("\\\\"),
             "Use absolute local paths without parent traversal.")
    if os.name == "nt":
        for name in path.parts[1:]:
            reserved = os.path.isreserved(name) if hasattr(os.path, "isreserved") else Path(name).is_reserved()
            _require(":" not in name and not name.endswith((" ", "."))
                     and not reserved, "Choose a regular local path.")


def _plain(info):
    _require(info.st_ino and not stat.S_ISLNK(info.st_mode)
             and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
             "Links, reparse points and unidentified objects are unavailable.")
    return info.st_dev, info.st_ino


def _directory(path):
    for folder in (*reversed(path.parents), path):
        info = folder.lstat()
        identity = _plain(info)
        _require(stat.S_ISDIR(info.st_mode))
    return identity


def _locations(source, destination, journal):
    directories = (source.parent, destination.parent, journal)
    parents = tuple(_directory(path) for path in directories)
    _require(parents[2] not in parents[:2] and journal not in source.parents
             and journal not in destination.parents,
             "Use a separate private journal directory.")
    if os.name == "posix":
        info = journal.lstat()
        _require(info.st_uid == os.geteuid() and not info.st_mode & 0o077,
                 "Restrict the journal directory to its owner.")
    return parents


def _stamp(info):
    identity = _plain(info)
    _require(stat.S_ISREG(info.st_mode))
    # Windows path and handle queries can report different change times.
    # Match the stable creation time there, retaining inode change time on POSIX.
    change = info.st_ctime_ns
    if os.name == "nt":
        change = getattr(info, "st_birthtime_ns", change)
    return (*identity, info.st_size, info.st_mtime_ns, change, info.st_nlink)


def _entry(path):
    try:
        return _stamp(path.lstat())
    except FileNotFoundError:
        return None


def _single(path):
    stamp = _entry(path)
    _require(stamp and stamp[-1] == 1, "Expected a single, regular file.")
    return stamp


def _descriptor(file):
    return _stamp(os.fstat(file.fileno()))


@contextmanager
def _open(path, mode):
    def opener(name, flags):
        return os.open(name, flags | _FLAGS, 0o600)
    with open(path, mode, buffering=0, opener=opener) as stream:
        yield stream


def _digest(path, stamp):
    _require(_entry(path) == stamp)
    checksum = hashlib.sha256()
    with _open(path, "rb") as stream:
        _require(_descriptor(stream) == stamp)
        while block := stream.read(_CHUNK):
            checksum.update(block)
        _require(_descriptor(stream) == stamp)
    _require(_entry(path) == stamp)
    return checksum.hexdigest()


def _key(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("ascii")).hexdigest()


def _name(path):
    return os.path.normcase(str(path))


def _operation(source, destination, journal, stamp, parents, revision, corrected=None, binding=None):
    fields = [_name(source), _name(destination), _name(journal), stamp, parents, revision]
    if corrected is not None:
        _require(type(corrected) is bytes and corrected, "Expected a complete corrected scan.")
        fields.append(hashlib.sha256(corrected).hexdigest())
    if binding is not None:
        _require(type(binding) is str and re.fullmatch("[0-9a-f]{64}", binding))
        fields.append(binding)
    return _key(fields)


def _plan_guard(plan, integrity):
    _allow(integrity)
    for path in (plan.source, plan.destination, plan.journal_dir):
        _safe_path(path)
    _require(plan.operation_id == _operation(plan.source, plan.destination, plan.journal_dir,
                                             plan._source_stamp, plan._parents, plan.revision, plan.corrected, plan.binding))
    _require(_locations(plan.source, plan.destination, plan.journal_dir) == plan._parents)
    expected_size = plan.source_stamp[2] if plan.corrected is None else len(plan.corrected)
    _require(plan.size == expected_size)


def _guard(plan, integrity, *, content=False):
    _plan_guard(plan, integrity)
    stamp = _single(plan.source)
    _require(stamp == plan.source_stamp)
    if content:
        _require(_digest(plan.source, stamp) == plan.revision)


def _journal(plan):
    return plan.journal_dir / (_key(_name(plan.destination)) + ".json")


def _stage(plan, record):
    return plan.destination.parent / (".craft-copy-" + record["nonce"] + ".part")


def _record(plan):
    path = _journal(plan)
    if _entry(path) is None:
        return None
    stamp = _single(path)
    with _open(path, "rb") as stream:
        _require(_descriptor(stream) == stamp)
        raw = stream.read(4097)
    _require(len(raw) <= 4096 and _entry(path) == stamp)
    data = json.loads(raw)
    _require(isinstance(data, dict) and set(data) == {"operation", "phase", "nonce", "stamp"}
             and data["operation"] == plan.operation_id
             and re.fullmatch("[0-9a-f]{32}", data["nonce"])
             and data["phase"] in ("reserved", "copying", "prepared", "published", "complete")
             and isinstance(data["stamp"], list)
             and len(data["stamp"]) == (0 if data["phase"] == "reserved" else 6)
             and all(type(n) is int for n in data["stamp"]),
             "Journal does not match the approved plan. Review the existing operation.")
    return data


def _sync(directory):
    if os.name == "posix":
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _lock(plan):
    return _file_lock(_journal(plan).with_suffix(".lock"))


@contextmanager
def _file_lock(path, *, create=True):
    if _entry(path) is not None:
        _single(path)
    with _open(path, "a+b" if create else "r+b") as lock:
        _require(_descriptor(lock) == _single(path))
        _acquire_exclusive(lock)
        yield


@contextmanager
def _read_only_file_lock(path):
    """Lock an existing file read-only and yield its live identity check."""
    _safe_path(path)
    parent = _directory(path.parent)
    expected = _single(path)

    def verify(lock):
        _require(_directory(path.parent) == parent and _descriptor(lock) == expected
                 and _single(path) == expected)

    with _open(path, "rb") as lock:
        verify(lock)
        _acquire_exclusive(lock)
        verify(lock)
        try:
            yield lambda: verify(lock)
        finally:
            verify(lock)


def _acquire_exclusive(lock):
    lock.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise CopyError("Another worker may be active. Reconcile before retrying.") from None


def _save(plan, previous, phase, stamp, integrity):
    def check():
        _guard(plan, integrity)
        _require(_record(plan) == previous)

    data = {"operation": plan.operation_id, "phase": phase, "stamp": list(stamp),
            "nonce": previous["nonce"] if previous else uuid4().hex}
    _replace_record(_journal(plan), data, plan._parents[2], check)
    return data


def _replace_record(path, data, directory_identity, check):
    check()
    scratch = path.parent / (uuid4().hex + ".tmp")
    owner = None
    try:
        with _open(scratch, "xb") as stream:
            owner = _descriptor(stream)[:2]
            raw = json.dumps(data).encode("ascii")
            _require(stream.write(raw) == len(raw))
            os.fsync(stream.fileno())
        check()
        _require(_single(scratch)[:2] == owner)
        # Replacement applies only to our private metadata under the worker lock.
        os.replace(scratch, path)
    finally:
        if owner and _directory(path.parent) == directory_identity:
            leftover = _entry(scratch)
            if leftover and leftover[:2] == owner and leftover[-1] == 1:
                scratch.unlink()
    _sync(path.parent)


def _published(plan, record):
    """Distinguish our published link from an unrelated equal-content file."""
    target = _entry(plan.destination)
    _require(target and record and record["phase"] in ("prepared", "published", "complete"),
             "Destination conflict. Choose an unused name or review the previous transfer.")
    stage = _entry(_stage(plan, record))
    stamp = tuple(record["stamp"])
    if record["phase"] == "complete":
        _require(not stage and target == stamp and target[-1] == 1)
    else:
        _require(target[:4] == stamp[:4])
        if stage:
            _require(target == stage and target[-1] == 2)
        else:
            _require(record["phase"] == "published" and target[-1] == 1)
    _require(_digest(plan.destination, target) == plan.output_revision)
    return target


def inspect_source(path: Path, *, authorize: Callable[[], bool],
                   integrity: Callable[[], bool] = lambda: True) -> tuple[str, tuple[int, ...]]:
    """Return the digest and matching file stamp from the same authorized read."""
    with _errors():
        _allow(authorize)
        _allow(integrity)
        _safe_path(path)
        parent = _directory(path.parent)
        stamp = _single(path)
        revision = _digest(path, stamp)
        _allow(integrity)
        _require(_directory(path.parent) == parent and _single(path) == stamp)
        return revision, stamp


def revision_of(path: Path, *, authorize: Callable[[], bool]) -> str:
    """Read the SHA-256 revision of one approved local file."""
    return inspect_source(path, authorize=authorize)[0]


def plan_copy(source: Path, destination: Path, journal_dir: Path, *, corrected: bytes | None = None,
              authorize: Callable[[], bool], integrity: Callable[[], bool] = lambda: True) -> CopyPlan:
    """Simulate a single copy without creating files or reserving names."""
    with _errors():
        _allow(authorize)
        _allow(integrity)
        for path in (source, destination, journal_dir):
            _safe_path(path)
        _require(_name(source) != _name(destination), "Choose a separate destination.")
        parents = _locations(source, destination, journal_dir)
        stamp = _single(source)
        revision = _digest(source, stamp)
        operation = _operation(source, destination, journal_dir, stamp, parents, revision, corrected)
        size = stamp[2] if corrected is None else len(corrected)
        plan = CopyPlan(source, destination, journal_dir, revision, size, operation, stamp, parents, corrected)
        _guard(plan, integrity)
        record = _record(plan)
        if _entry(destination) is not None:
            _published(plan, record)
        elif record:
            _require(record["phase"] not in ("published", "complete"),
                     "Previously published destination missing. Review before retrying.")
        _guard(plan, integrity)
        return plan


def _copy_bytes(plan, stage, stamp, integrity):
    """Resume only the identified staging file and only after checking its prefix."""
    _guard(plan, integrity)
    current = _single(stage)
    _require(current[:2] == tuple(stamp[:2]) and current[2] <= plan.size)
    payload = _open(plan.source, "rb") if plan.corrected is None else BytesIO(plan.corrected)
    with payload as source, _open(stage, "r+b") as output:
        _require(_descriptor(output) == current)
        if plan.corrected is None:
            _require(_descriptor(source) == plan.source_stamp)
        remaining = current[2]
        while remaining:
            size = min(_CHUNK, remaining)
            prefix = output.read(size)
            _require(len(prefix) == size and source.read(size) == prefix)
            remaining -= size
        while block := source.read(_CHUNK):
            _guard(plan, integrity)
            if plan.corrected is None:
                _require(_descriptor(source) == plan.source_stamp)
            before = _descriptor(output)
            _require(before[:2] == current[:2] and before[2] == output.tell()
                     and before[-1] == 1 and _single(stage)[:3] == before[:3])
            _require(output.write(block) == len(block), "Incomplete write. Check available space.")
        os.fsync(output.fileno())
    _sync(stage.parent)
    _guard(plan, integrity, content=True)
    ready = _single(stage)
    _require(ready[:2] == current[:2] and _digest(stage, ready) == plan.output_revision)
    return ready


def _prepare(plan, record, integrity):
    if not record:
        record = _save(plan, None, "reserved", (), integrity)
    stage = _stage(plan, record)
    if record["phase"] == "reserved":
        _guard(plan, integrity)
        _require(_entry(plan.destination) is None and _entry(stage) is None,
                 "Unexpected staging file or destination. Inspect ownership.")
        with _open(stage, "xb") as output:
            stamp = _descriptor(output)
        _sync(stage.parent)
        _require(_single(stage)[:2] == stamp[:2])
        record = _save(plan, record, "copying", stamp, integrity)
    if record["phase"] == "copying":
        stamp = _copy_bytes(plan, stage, record["stamp"], integrity)
        record = _save(plan, record, "prepared", stamp, integrity)
    _require(record["phase"] == "prepared", "Published destination missing. Review its history.")
    return record


def _publish(plan, record, integrity):
    stage = _stage(plan, record)
    _guard(plan, integrity, content=True)
    _require(_record(plan) == record and _entry(plan.destination) is None,
             "Destination conflict. Preserve both files.")
    stamp = _single(stage)
    _require(stamp == tuple(record["stamp"]) and _digest(stage, stamp) == plan.output_revision)
    _guard(plan, integrity)
    _require(_single(stage) == stamp and _entry(plan.destination) is None)
    # Atomic create-if-absent. Never fall back to replacement or a direct write.
    os.link(stage, plan.destination)
    _sync(plan.destination.parent)


def _finish(plan, record, integrity):
    _guard(plan, integrity, content=True)
    stamp = _published(plan, record)
    if record["phase"] == "prepared":
        record = _save(plan, record, "published", stamp, integrity)
    if record["phase"] == "published":
        _guard(plan, integrity)
        stage = _stage(plan, record)
        stamp = _published(plan, record)
        if stamp[-1] == 2:
            _require(_entry(stage) == stamp and _entry(plan.destination) == stamp)
            stage.unlink()  # Only the second, temporary name of our verified copy.
            _sync(stage.parent)
        stamp = _published(plan, record)
        record = _save(plan, record, "complete", stamp, integrity)
    _guard(plan, integrity, content=True)
    _require(_record(plan) == record)
    final = _published(plan, record)
    _guard(plan, integrity)
    _require(_single(plan.destination) == final and _record(plan) == record)


def _execute_locked(plan, integrity):
    _guard(plan, integrity, content=True)
    record = _record(plan)
    existing = _entry(plan.destination) is not None
    if not existing:
        record = _prepare(plan, record, integrity)
        _publish(plan, record, integrity)
    _finish(plan, record, integrity)
    return CopyResult(plan.destination, plan.output_revision, plan.size, plan.operation_id,
                      "confirmed" if existing else "copied")


def execute_copy(plan: CopyPlan, *, authorize: Callable[[], bool],
                 integrity: Callable[[], bool] = lambda: True) -> CopyResult:
    """Execute or reconcile under a per-destination local worker lock."""
    with _errors():
        _allow(authorize)
        _guard(plan, integrity, content=True)
        with _lock(plan):
            return _execute_locked(plan, integrity)
