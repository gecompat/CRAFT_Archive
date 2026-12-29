"""Durable intake acknowledgements for explicitly watched local assignments."""

from dataclasses import dataclass
import json
from pathlib import Path

from . import transfer
from .intake import Intake, IntakeError, Pending, Receipt


@dataclass(frozen=True)
class WatchedJournal:
    """A trusted binding to a private, already provisioned local journal."""

    directory: Path
    identity: tuple[int, int]
    lock_stamp: tuple[int, ...]

    @classmethod
    def bind(cls, directory: Path):
        """Keep this binding in trusted application state and reuse it after restart."""
        with transfer._errors():
            transfer._safe_path(directory)
            identity = transfer._directory(directory)
            stamp = transfer._single(directory / "intake.lock")
            return cls(directory, identity, stamp)

    @property
    def lock(self):
        return self.directory / "intake.lock"

    def verify(self, source):
        _, _, identity = transfer._locations(source, source, self.directory)
        transfer._require(identity == self.identity and transfer._single(self.lock) == self.lock_stamp,
                          "The watched intake journal changed. Review the original binding.")


@dataclass(frozen=True)
class WatchedAcceptance:
    """A currently verified intake receipt for recovery, without transfer authority."""

    receipt: Receipt
    reference: str
    new: bool


class WatchedIntake:
    """Admit one named watched input through its existing authorization and a private receipt journal."""

    def __init__(self, current, authorize, journal: WatchedJournal):
        self._intake = Intake(current, authorize)
        self._journal = journal

    def observe(self, actor: str, key: str) -> WatchedAcceptance:
        """Acknowledge this event or return its existing acknowledgement."""
        return self._accept(actor, key)

    def reconcile(self, actor: str, key: str) -> WatchedAcceptance:
        """Check the same named assignment after a missed event or restart."""
        return self._accept(actor, key)

    def _accept(self, actor, key):
        try:
            with transfer._errors(IntakeError):
                receipt = self._intake._inspect_receipt(actor, key, watched=True)
                return self._acknowledge(actor, receipt)
        except PermissionError:
            raise PermissionError("Assignment unavailable.") from None

    def _acknowledge(self, actor, receipt):
        assignment = receipt.assignment
        identity = transfer._key([actor, assignment.key, str(assignment.source), assignment.rule,
                                  assignment.revision, assignment.mode, assignment.action,
                                  tuple(map(str, assignment.targets)), assignment.keep_source,
                                  assignment.corrected_revision, receipt.source_stamp])
        journal = self._journal
        path = journal.directory / f"intake-{identity}.json"
        record = {"schema": 1, "kind": "watched-intake", "receipt": identity}
        expected = json.dumps(record).encode("ascii")

        journal.verify(assignment.source)
        with transfer._read_only_file_lock(journal.lock) as check_lock:
            def check_source():
                if transfer._entry(assignment.source) != receipt.source_stamp:
                    raise Pending("The input changed. Confirm its current revision again.")

            def check():
                check_lock()
                journal.verify(assignment.source)
                self._intake._check(actor, assignment)
                check_source()
                self._intake._check(actor, assignment)
                check_source()

            check()
            new = transfer._entry(path) is None
            if new:
                def check_new():
                    check()
                    transfer._require(transfer._entry(path) is None,
                                      "The receipt already exists. Reconcile this input again.")

                transfer._replace_record(path, record, journal.identity, check_new)
            stamp = transfer._single(path)
            with transfer._open(path, "rb") as stream:
                transfer._require(transfer._descriptor(stream) == stamp and
                                  stream.read(len(expected) + 1) == expected and
                                  transfer._descriptor(stream) == stamp,
                                  "The intake receipt is unconfirmed. Verify the journal before retrying.")
            transfer._require(transfer._single(path) == stamp)
            check()
            return WatchedAcceptance(receipt, identity, new)
