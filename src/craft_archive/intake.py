"""Admit one request at a time and keep checking the physical assignment."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
import re
from threading import Lock
from typing import Callable
from uuid import uuid4

from . import archive, transfer
from .archive import ArchiveResult, RemovalScope, _complete, _safe_scope
from .diagnostics import ArchiveUnavailable, DiagnosticBuffer, notice
from .transfer import CopyError, CopyPlan, CopyResult, _key, execute_copy, inspect_source, plan_copy


class IntakeError(ValueError):
    """Resolve the assignment or obtain a new review before continuing."""


class Pending(IntakeError):
    """The expected complete file has not been confirmed."""


@dataclass(frozen=True)
class Assignment:
    """Trusted application input. The rule and revision are versioned independently."""

    key: str
    source: Path
    rule: str
    revision: str | None
    mode: str = field(default="once", kw_only=True)
    action: str = field(default="inspect", kw_only=True)
    targets: tuple[Path, ...] = field(default=(), kw_only=True)
    keep_source: bool = field(default=False, kw_only=True)
    corrected_revision: str | None = field(default=None, kw_only=True)

    @property
    def removes_source(self):
        return self.action == "archive" and not self.keep_source

    def __post_init__(self):
        if type(self.keep_source) is not bool or (self.keep_source and self.action != "archive"):
            raise IntakeError("Select retention for an archive request.")
        if self.corrected_revision is not None and (
                self.action != "archive" or type(self.corrected_revision) is not str
                or not re.fullmatch("[0-9a-f]{64}", self.corrected_revision)):
            raise IntakeError("Confirm the corrected archive revision.")
        if (not all(isinstance(s, str) and s.strip() for s in (self.key, self.rule))
                or self.mode not in ("once", "watched") or self.action not in ("inspect", "copy", "archive")):
            raise IntakeError("Select one source, a versioned rule and a supported action.")
        if self.revision is not None and not (
                isinstance(self.revision, str) and re.fullmatch("[0-9a-f]{64}", self.revision)):
            raise IntakeError("Confirm the full source revision.")
        if type(self.targets) is not tuple or len(self.targets) != int(self.action != "inspect"):
            raise IntakeError("Resolve the destination before assigning a copy.")
        for path in (self.source, *self.targets):
            if (not isinstance(path, Path) or not path.is_absolute()
                    or ".." in path.parts or path.anchor.startswith("\\\\")):
                raise IntakeError("Choose an absolute local path.")

    def matches(self, other):
        # Windows Path equality can ignore a spelling change.
        return (type(other) is Assignment and self == other and str(self.source) == str(other.source)
                and tuple(map(str, self.targets)) == tuple(map(str, other.targets)))


@dataclass(frozen=True)
class Receipt:
    assignment: Assignment
    source_stamp: tuple[int, ...]


@dataclass(frozen=True)
class Preview:
    receipt: Receipt
    transfer: CopyPlan
    approval_id: str | None = None
    retention_reason: str | None = None


class Intake:
    """A trusted caller owns the rule registry, identity and current access decisions."""

    def __init__(self, current: Callable[[str], Assignment | None],
                 authorize: Callable[[str, Assignment, tuple[str, ...]], bool], *,
                 removal_scope: Callable[[str, Assignment, CopyPlan], RemovalScope] | None = None,
                 approved_archive: Callable[[str, str], Preview | None] | None = None,
                 diagnostics=None, authorize_diagnostic=None):
        self._current = current
        self._authorize = authorize
        self._removal_scope = removal_scope
        self._approved_archive = approved_archive
        self._diagnostics = DiagnosticBuffer(diagnostics, authorize_diagnostic)
        self._receipts = {}
        self._previews = {}
        self._lock = Lock()

    def read_diagnostic(self, actor, reference):
        """Read a recent safe event only under a separate diagnosis grant."""
        return self._diagnostics.read(actor, reference)

    def _lookup(self, key):
        try:
            item = self._current(key)
        except Exception:
            raise PermissionError("Assignment unavailable.") from None
        if type(item) is not Assignment or item.key != key:
            raise PermissionError("Assignment unavailable.")
        return item

    def _check(self, actor, item, *, copy=False, remove=False):
        if (not isinstance(actor, str) or not actor.strip()
                or (copy and item.action == "inspect")):
            raise PermissionError("Unavailable.")
        if not item.matches(self._lookup(item.key)):
            raise IntakeError("Assignment changed. Review the current rule.")
        try:
            required = ("inspect", "copy") if copy else ("inspect",)
            if remove:
                required += ("move", "delete")
            allowed = self._authorize(actor, item, required) is True
        except Exception:
            allowed = False
        if not allowed or not item.matches(self._lookup(item.key)):
            raise PermissionError("Unavailable.")
        return True

    def observe(self, actor: str, key: str) -> Receipt | None:
        """Process a single explicit submission or event. A duplicate returns None."""
        return self._inspect(actor, key, watched=False)

    def reconcile(self, actor: str, key: str) -> Receipt | None:
        """Poll only a named watched assignment, including after a missed event."""
        return self._inspect(actor, key, watched=True)

    def _inspect(self, actor, key, *, watched):
        receipt = self._inspect_receipt(actor, key, watched=watched)
        item, stamp = receipt.assignment, receipt.source_stamp
        with self._lock:
            identity = actor, key
            prior = self._receipts.get(identity)
            if prior and item.matches(prior.assignment) and prior.source_stamp == stamp:
                return None
            self._previews.pop(identity, None)
            self._receipts[identity] = receipt
            return receipt

    def _inspect_receipt(self, actor, key, *, watched):
        item = self._lookup(key)
        admitted = self._check(actor, item)
        if watched and item.mode != "watched":
            raise IntakeError("Only watched assignments can be polled.")
        if item.revision is None:
            raise Pending("Await the producer's completion confirmation.")
        revision, stamp = inspect_source(item.source, authorize=lambda: admitted,
                                         integrity=lambda: item.matches(self._lookup(key)))
        if revision != item.revision:
            raise Pending("The input does not match the confirmed revision.")
        if not item.matches(self._lookup(key)):
            raise IntakeError("Assignment changed.")
        return Receipt(item, stamp)

    def _guard(self, actor, receipt, preview=None):
        item = receipt.assignment
        if not item.matches(self._lookup(item.key)):
            raise IntakeError("Assignment changed.")
        with self._lock:
            identity = actor, item.key
            if self._receipts.get(identity) is not receipt:
                raise PermissionError("Review this input first.")
            if preview is not None and (self._previews.get(identity) is not preview
                                        or preview.transfer.revision != item.revision
                                        or preview.transfer.source_stamp != receipt.source_stamp):
                raise IntakeError("Review the copy again.")
        return True

    def prepare(self, actor: str, receipt: Receipt, journal_dir: Path, *,
                corrected: bytes | None = None) -> Preview:
        """Review one transfer. A new review replaces the previous preview."""
        try:
            return self._prepare(actor, receipt, journal_dir, corrected)
        except (PermissionError, CopyError, IntakeError) as error:
            if receipt.assignment.action == "archive":
                self._archive_error("prepare_file", error)
            raise

    def _prepare(self, actor, receipt, journal_dir, corrected):
        item = receipt.assignment
        admitted = self._check(actor, item, copy=True)
        self._guard(actor, receipt)
        transfer = plan_copy(item.source, item.targets[0], journal_dir, corrected=corrected,
                             authorize=lambda: admitted, integrity=lambda: self._guard(actor, receipt))
        if ((corrected is None) != (item.corrected_revision is None)
                or transfer.output_revision != (item.corrected_revision or item.revision)):
            raise IntakeError("Review the approved output again.")
        if transfer.revision != item.revision or transfer.source_stamp != receipt.source_stamp:
            raise IntakeError("Source changed. Inspect the current file again.")
        if item.action == "archive":
            reason = self._retention_reason(actor, item, transfer)
            preview = Preview(receipt, transfer, uuid4().hex, reason)
        else:
            preview = Preview(receipt, transfer)
        self._guard(actor, receipt)
        with self._lock:
            self._previews[actor, item.key] = preview
        return preview

    def execute(self, actor: str, preview: Preview) -> CopyResult | ArchiveResult:
        item = preview.receipt.assignment
        try:
            admitted = self._check(actor, item, copy=True)
            self._guard(actor, preview.receipt, preview)
        except (PermissionError, IntakeError) as error:
            if item.action == "archive":
                self._archive_error("complete_file", error)
            raise

        def current():
            return self._guard(actor, preview.receipt, preview)

        if item.action == "archive":
            try:
                return self._archive(actor, preview, current)
            except IntakeError as error:
                self._archive_error("complete_file", error)
        return execute_copy(preview.transfer, authorize=lambda: admitted, integrity=current)

    def resume_archive(self, actor: str, approval_id: str) -> ArchiveResult:
        """Load the exact previously approved archive from the trusted application."""
        try:
            return self._resume_archive(actor, approval_id)
        except (PermissionError, IntakeError) as error:
            self._archive_error("resume_file", error)

    @contextmanager
    def confirmed_archive(self, actor: str, approval_id: str):
        """Yield an existing retention result and its recheck under the transfer lock.

        The trusted application must load the original approved operation and
        hold its live approval and authority through the handoff. Call the
        recheck immediately before the dependent commit. It is valid only
        inside this context. This reader requires an existing complete
        transfer and never creates, repairs or resumes one.
        """
        def unavailable():
            return ArchiveUnavailable(notice("confirm_file", "unavailable", self._diagnostics, stage="verification"))

        with ExitStack() as locks:
            try:
                preview = self._load_approved_archive(actor, approval_id)
                item = preview.receipt.assignment
                if not item.keep_source or preview.retention_reason != "requested_retention":
                    raise PermissionError
                plan = self._archive_plan(preview)

                def current():
                    active = self._load_approved_archive(actor, approval_id)
                    active_plan = self._archive_plan(active)
                    return (active == preview and item.matches(active.receipt.assignment)
                            and str(active_plan.journal_dir) == str(plan.journal_dir))

                def verified_target():
                    check_lock()
                    stamp = archive._verified_target(plan, current)
                    transfer._guard(plan, current, content=True)
                    transfer._require(transfer._entry(archive._receipt_path(plan)) is None
                                      and transfer._single(plan.destination) == stamp)
                    transfer._allow(current)
                    check_lock()
                    return stamp

                transfer._plan_guard(plan, current)
                lock_path = transfer._journal(plan).with_suffix(".lock")
                check_lock = locks.enter_context(transfer._read_only_file_lock(lock_path))
                stamp = verified_target()
            except (IntakeError, OSError):
                raise unavailable() from None

            held = True

            def recheck():
                try:
                    transfer._allow(lambda: held)
                    transfer._require(verified_target() == stamp)
                    return True
                except (IntakeError, OSError):
                    raise unavailable() from None

            placement = archive.Placement(item.key, item.rule, plan.destination, plan.output_revision, stamp)
            try:
                yield ArchiveResult(plan.operation_id, "retained", "requested_retention", placement), recheck
            finally:
                held = False

    def _archive_error(self, operation, error):
        if isinstance(error, PermissionError):
            raise ArchiveUnavailable(notice(operation, "unavailable", self._diagnostics, stage="admission")) from None
        reason = "invalid_output" if isinstance(error, IntakeError) else "reconcile_storage"
        error.notice = notice(operation, reason, self._diagnostics, stage="review")
        raise error from None

    def _load_approved_archive(self, actor, approval_id):
        if (not isinstance(actor, str) or not actor.strip()
                or self._approved_archive is None or type(approval_id) is not str
                or not re.fullmatch("[0-9a-f]{32}", approval_id)):
            raise PermissionError("Approved archive unavailable.")
        try:
            preview = self._approved_archive(actor, approval_id)
        except Exception:
            raise PermissionError("Approved archive unavailable.") from None
        if (type(preview) is not Preview or preview.approval_id != approval_id
                or type(preview.receipt) is not Receipt or type(preview.receipt.assignment) is not Assignment
                or type(preview.transfer) is not CopyPlan):
            raise PermissionError("Approved archive unavailable.")
        item = preview.receipt.assignment
        if item.action != "archive":
            raise PermissionError("Approved archive unavailable.")
        self._check(actor, item, copy=True)
        return preview

    def _resume_archive(self, actor, approval_id):
        preview = self._load_approved_archive(actor, approval_id)
        item = preview.receipt.assignment

        def current():
            return item.matches(self._lookup(item.key))

        return self._archive(actor, preview, current)

    def _may_remove(self, actor, item):
        try:
            return self._check(actor, item, copy=True, remove=True)
        except (PermissionError, IntakeError):
            return False

    def _scope(self, actor, item, plan):
        if self._removal_scope is not None:
            return self._removal_scope(actor, item, plan)
        return None

    def _retention_reason(self, actor, item, plan):
        if item.keep_source:
            return "requested_retention"
        if not self._may_remove(actor, item):
            return "removal_not_authorized"
        return _safe_scope(lambda: self._scope(actor, item, plan))

    @staticmethod
    def _archive_plan(preview):
        item = preview.receipt.assignment
        plan = preview.transfer
        if (preview.approval_id is None or str(plan.source) != str(item.source)
                or str(plan.destination) != str(item.targets[0])
                or plan.revision != item.revision or plan.source_stamp != preview.receipt.source_stamp
                or ((plan.corrected is None) != (item.corrected_revision is None))
                or plan.output_revision != (item.corrected_revision or item.revision)):
            raise IntakeError("Review this exact archive assignment and output.")
        return plan

    def _archive(self, actor, preview, current):
        item = preview.receipt.assignment
        plan = self._archive_plan(preview)
        reason = preview.retention_reason or self._retention_reason(actor, item, plan)
        scope_id = _key([preview.approval_id, preview.retention_reason, item.key, item.rule,
                         item.mode, item.keep_source, str(item.source), str(item.targets[0]),
                         item.revision, item.corrected_revision])
        return _complete(plan, scope_id=scope_id, key=item.key, rule=item.rule,
                         retention_reason=reason,
                         authorize_removal=lambda: self._may_remove(actor, item),
                         get_scope=lambda: self._scope(actor, item, plan), integrity=current,
                         diagnostics=self._diagnostics)
