"""One confirmed Share copy through an independently qualified storage port."""

from collections.abc import Callable
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from typing import Protocol
from uuid import uuid4

from .transfer import (_allow, _descriptor, _directory, _entry, _errors, _file_lock, _key, _open,
                       _read_only_file_lock, _replace_record, _require, _safe_path, _single)


_DIGEST = re.compile(r"[a-f0-9]{64}")
_NONCE = re.compile(r"[a-f0-9]{32}")
_PDF_NAME = re.compile(r"[A-Z0-9][A-Z0-9 ._-]{0,95}\.pdf", re.IGNORECASE | re.ASCII)
_DEVICE = re.compile(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", re.IGNORECASE | re.ASCII)


def _digest_id(value):
    return type(value) is str and _DIGEST.fullmatch(value) is not None and value != "0" * 64


def _filename(value):
    return (type(value) is str and _PDF_NAME.fullmatch(value) is not None
            and _DEVICE.fullmatch(value.split(".", 1)[0].rstrip()) is None)


@dataclass(frozen=True)
class ShareObject:
    """An identity distinct from its content digest and stable across a qualified publish."""

    identity: str
    revision: str
    size: int

    def __post_init__(self):
        if not (_digest_id(self.identity) and _digest_id(self.revision) and type(self.size) is int
                and 0 < self.size < 2**63):
            raise ValueError("An exact file identity and revision are required.")


@dataclass(frozen=True)
class ShareCopyPlan:
    """A fully reviewed whole PDF and one exact name in the approved destination."""

    assignment: str
    destination_scope: str
    source_name: str
    destination_name: str
    source: ShareObject

    def __post_init__(self):
        if not (_digest_id(self.assignment) and _digest_id(self.destination_scope)
                and _filename(self.source_name) and _filename(self.destination_name) and type(self.source) is ShareObject):
            raise ValueError("An exact Share assignment and PDF filename are required.")

    @property
    def approval(self):
        return _key(("share-copy-v1", self.assignment, self.destination_scope, self.source_name, self.destination_name,
                     self.source.identity, self.source.revision, self.source.size))


@dataclass(frozen=True)
class ShareCopyReceipt:
    """Reduced, repeatable confirmation of the published file."""

    operation: str
    revision: str
    size: int


class ShareStorage(Protocol):
    """Trusted, already held source, staging and destination capabilities.

    An adapter qualifies filesystem identity, namespace and atomicity before
    supplying this port. Its methods may not enumerate the destination or
    mutate the source. The private staging scope is inside the approved
    destination area and isolated from other writers. An object's identity
    must survive publication and distinguish it from later replacements.
    The storage hold protects verified objects from modification through the
    caller's final check, or detects interference and fails that check.
    """

    def current(self, plan: ShareCopyPlan) -> bool:
        """Attest the same assignment, source object and live directory and mount bindings."""

    def source(self, plan: ShareCopyPlan) -> ShareObject:
        """Read the exact approved source by bound handle and verify its current identity."""

    def target_identity(self, plan: ShareCopyPlan) -> str | None:
        """Return the identity at this one destination name, without reading its contents."""

    def staged_identity(self, plan: ShareCopyPlan, nonce: str) -> str | None:
        """Return the identity at this one private staging name."""

    def stage(self, plan: ShareCopyPlan, nonce: str, *, check: Callable[[], None]) -> ShareObject:
        """Call check before creation and exclusively stage and verify one complete copy."""

    def publish(self, plan: ShareCopyPlan, nonce: str, identity: str, *, check: Callable[[], None]) -> None:
        """Verify staged bytes and call check before an atomic, no-replace move of this object."""

    def verify_published(self, plan: ShareCopyPlan, identity: str, *, check: Callable[[], None]) -> ShareObject:
        """Verify this object's bytes and durable publication by a bound, read-only operation."""


def _journal_directory(journal_dir):
    directory = _directory(journal_dir)
    if os.name == "posix":
        info = journal_dir.lstat()
        _require(info.st_uid == os.geteuid() and not info.st_mode & 0o077,
                 "Restrict the local Share journal to its owner.")
    return directory


def _journal(plan, journal_dir):
    _safe_path(journal_dir)
    key = _key(("share-copy-v1", plan.destination_scope, plan.destination_name.casefold()))
    return journal_dir / (key + ".share.json"), _journal_directory(journal_dir)


def _read(path, approval):
    if _entry(path) is None:
        return None
    stamp = _single(path)
    with _open(path, "rb") as stream:
        _require(_descriptor(stream) == stamp)
        raw = stream.read(1025)
    _require(len(raw) <= 1024 and _single(path) == stamp)
    record = json.loads(raw)
    _require(type(record) is dict and record.keys() == {"approval", "nonce", "identity", "phase"}
             and record["approval"] == approval and type(record["nonce"]) is str and _NONCE.fullmatch(record["nonce"])
             and (record["phase"] == "reserved" and record["identity"] is None
                  or record["phase"] in ("prepared", "complete") and _digest_id(record["identity"])),
             "Share journal does not match the approved copy. Review the existing operation.")
    return record


def _verify_copy(plan, evidence, identity):
    _require(type(evidence) is ShareObject and evidence.identity == identity and identity != plan.source.identity
             and (evidence.revision, evidence.size) == (plan.source.revision, plan.source.size),
             "The destination object is different from the verified copy.")


def _receipt(plan, storage, record, check):
    nonce, identity = record["nonce"], record["identity"]
    check()
    _require(storage.target_identity(plan) == identity and storage.staged_identity(plan, nonce) is None,
             "Share destination or staging ownership is unconfirmed. Reconcile before retrying.")
    _verify_copy(plan, storage.verify_published(plan, identity, check=check), identity)
    check()
    _require(storage.source(plan) == plan.source and storage.target_identity(plan) == identity
             and storage.staged_identity(plan, nonce) is None)
    check()
    return ShareCopyReceipt(plan.approval, plan.source.revision, plan.source.size)


def _check_bound(plan, approval, storage, held):
    _allow(held)
    _require(type(plan) is ShareCopyPlan and _digest_id(approval) and plan.approval == approval,
             "An independently confirmed Share copy is required.")

    def check():
        _allow(held)
        _require(storage.current(plan) is True, "The approved Share storage binding changed.")

    check()
    return check


def execute_share_copy(plan: ShareCopyPlan, approval: str, journal_dir: Path, storage: ShareStorage, *,
                       held: Callable[[], bool]) -> ShareCopyReceipt:
    """Execute or reconcile a confirmed copy under a live read and publication grant."""
    with _errors():
        check = _check_bound(plan, approval, storage, held)
        path, directory = _journal(plan, journal_dir)

        def verify():
            check()
            _require(_journal_directory(journal_dir) == directory)

        def save(previous, record):
            def guard():
                verify()
                _require(_read(path, approval) == previous)

            _replace_record(path, record, directory, guard)
            return record

        verify()
        with _file_lock(path.with_suffix(".lock")):
            verify()
            record = _read(path, approval)
            _require(storage.source(plan) == plan.source, "The approved source changed.")
            if record is None:
                _require(storage.target_identity(plan) is None, "The destination is already occupied.")
                record = save(None, {"approval": approval, "nonce": uuid4().hex, "identity": None, "phase": "reserved"})
            nonce = record["nonce"]
            if record["phase"] == "reserved":
                _require(storage.target_identity(plan) is None and storage.staged_identity(plan, nonce) is None,
                         "Unrecorded staging or destination object. Reconcile before retrying.")
                verify()
                staged = storage.stage(plan, nonce, check=verify)
                identity = storage.staged_identity(plan, nonce)
                _verify_copy(plan, staged, identity)
                record = save(record, record | {"identity": identity, "phase": "prepared"})
            if record["phase"] == "prepared" and storage.target_identity(plan) is None:
                identity = record["identity"]
                _require(storage.staged_identity(plan, nonce) == identity and storage.source(plan) == plan.source,
                         "The prepared file or its source changed.")
                verify()
                storage.publish(plan, nonce, identity, check=verify)
            receipt = _receipt(plan, storage, record, verify)
            if record["phase"] != "complete":
                save(record, record | {"phase": "complete"})
            verify()
            return receipt


def confirm_share_copy(plan: ShareCopyPlan, approval: str, journal_dir: Path, storage: ShareStorage, *,
                       held: Callable[[], bool]) -> ShareCopyReceipt:
    """Confirm one already published object using current read authority. Write nothing."""
    with _errors():
        check = _check_bound(plan, approval, storage, held)
        path, directory = _journal(plan, journal_dir)

        with _read_only_file_lock(path.with_suffix(".lock")) as verify_lock:
            def verify():
                check()
                _require(_journal_directory(journal_dir) == directory)
                verify_lock()

            verify()
            record = _read(path, approval)
            _require(record is not None and record["phase"] in ("prepared", "complete"),
                     "The approved Share copy has no publication record.")
            return _receipt(plan, storage, record, verify)
