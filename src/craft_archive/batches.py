"""Publish approved document outputs and close one physically complete scan batch."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re

from . import archive, transfer
from .diagnostics import DiagnosticBuffer, Notice, notice


@dataclass(frozen=True)
class BatchSource:
    key: str
    path: Path
    revision: str
    stamp: tuple[int, ...]
    pages: int


@dataclass(frozen=True)
class DocumentApproval:
    approval_id: str
    layout: str
    source: BatchSource
    letter: str
    target: Path
    rule: str
    revision: str
    output: bytes = field(repr=False)


@dataclass(frozen=True)
class CloseApproval:
    approval_id: str
    layout: str
    source: BatchSource
    documents: tuple[str, ...]
    keep_source: bool = False


@dataclass(frozen=True)
class BatchResult:
    status: str
    placement: archive.Placement | None = None
    reason: str | None = None
    notice: Notice | None = field(default=None, compare=False)


@dataclass(frozen=True)
class _ConfirmedDocument:
    placement: archive.Placement
    job: str
    source: BatchSource
    physical_pages: tuple[int, ...]


class BatchArchive:
    """The calling application holds the inventory, approvals and exclusive path lease.

    load_approval(actor, approval_id) retrieves a previously authorized private
    record. authorize(actor, source, approval, physical_pages, actions) makes a
    fresh decision for the request. The source callback resolves its live assignment.
    """

    def __init__(self, scan, source, journal, *, current_source, load_approval,
                 authorize, removal_scope=None, diagnostics=None, authorize_diagnostic=None):
        self._scan = scan
        self._source = source
        self._journal = journal
        self._current_source = current_source
        self._load = load_approval
        self._authorize = authorize
        self._scope = removal_scope
        self._diagnostics = DiagnosticBuffer(diagnostics, authorize_diagnostic)

    def read_diagnostic(self, actor, reference):
        """Read a recent safe event only under a separate diagnosis grant."""
        return self._diagnostics.read(actor, reference)

    @property
    def layout(self):
        """Opaque live revision for the trusted application to bind approvals."""
        return self._scan._archive_layout()[0]

    def _result(self, operation, status, reason, *, stage=None):
        return BatchResult(status, reason=reason,
                           notice=notice(operation, reason, self._diagnostics, stage=stage))

    def _approval(self, actor, approval_id, kind):
        if (type(actor) is not str or not actor.strip() or type(approval_id) is not str
                or not re.fullmatch("[0-9a-f]{32}", approval_id)):
            raise PermissionError
        try:
            approval = self._load(actor, approval_id)
        except Exception:
            raise PermissionError from None
        if (type(approval) is not kind or approval.approval_id != approval_id
                or approval.source != self._source
                or str(approval.source.path) != str(self._source.path)):
            raise PermissionError
        return approval

    def _current(self, token):
        try:
            source = self._current_source()
            return (source == self._source and str(source.path) == str(self._source.path)
                    and self.layout == token)
        except Exception:
            return False

    def _allowed(self, actor, approval, pages, actions):
        try:
            return self._authorize(actor, self._source, approval, pages, actions) is True
        except Exception:
            return False

    def _layout(self, token):
        transfer._allow(lambda: self._current(token))
        actual, pages, plan = self._scan._archive_layout()
        source = self._source
        transfer._allow(lambda: actual == token and type(source.pages) is int and source.pages > 0
                        and len(pages) == source.pages
                        and {page.number for page in pages} == set(range(1, source.pages + 1))
                        and all((page.source, page.revision) == (source.key, source.revision)
                                for page in pages))
        return pages, plan

    def _selection(self, approval, pages, layout, token):
        keys = dict(layout.letters).get(approval.letter)
        transfer._allow(lambda: keys and approval.layout == token)
        return keys, tuple(pages[key - 1].number for key in keys)

    def _document(self, actor, approval, pages, layout, token):
        keys, origins = self._selection(approval, pages, layout, token)
        transfer._allow(lambda: self._allowed(actor, approval, origins, ("inspect", "copy")))
        if (type(approval.output) is not bytes or not approval.output
                or hashlib.sha256(approval.output).hexdigest() != approval.revision
                or type(approval.rule) is not str or not approval.rule):
            raise _OutputMismatch
        source = self._source
        for path in (source.path, approval.target, self._journal):
            transfer._safe_path(path)
        transfer._require(transfer._name(source.path) != transfer._name(approval.target))
        parents = transfer._locations(source.path, approval.target, self._journal)
        # Reapproving an unchanged letter after regrouping or restart can
        # reconcile the original receipt. Changed pages or rotations cannot.
        binding = transfer._key([source.key, approval.letter, approval.rule, source.pages,
                                 tuple(zip(origins, (layout.rotations[key - 1] for key in keys)))])
        operation = transfer._operation(source.path, approval.target, self._journal, source.stamp,
                                        parents, source.revision, approval.output, binding)
        return transfer.CopyPlan(source.path, approval.target, self._journal, source.revision,
                                 len(approval.output), operation, source.stamp, parents,
                                 approval.output, binding)

    def _placement(self, approval, stamp):
        return archive.Placement(transfer._key([self._source.key, approval.letter]),
                                 approval.rule, approval.target, approval.revision, stamp)

    def _current_document(self, actor, approved, origins):
        if not self._current(approved.layout):
            return False
        active = self._approval(actor, approved.approval_id, DocumentApproval)
        return (active == approved and str(active.target) == str(approved.target)
                and self._allowed(actor, active, origins, ("inspect", "copy")))

    @contextmanager
    def _confirmed_document(self, actor, approval_id, *, expected=None, existing_lock=False):
        """Check the existing deposit without publishing or resuming a transfer."""
        with ExitStack() as locks:
            with transfer._errors():
                approved = self._approval(actor, approval_id, DocumentApproval)
                transfer._allow(lambda: expected is None or (
                    approved == expected and str(approved.target) == str(expected.target)))
                pages, layout = self._layout(approved.layout)
                try:
                    plan = self._document(actor, approved, pages, layout, approved.layout)
                except _OutputMismatch:
                    raise transfer.CopyError("Approved document output does not match.") from None
                _, origins = self._selection(approved, pages, layout, approved.layout)

                def current():
                    return self._current(approved.layout)

                def current_approval():
                    return self._current_document(actor, approved, origins)

                # A missing copy record is not a request to create a new destination.
                transfer._plan_guard(plan, current_approval)
                record = transfer._record(plan)
                transfer._require(record and record["phase"] == "complete")

                def verified_stamp():
                    transfer._allow(current_approval)
                    target = archive._verified_target(plan, current)
                    transfer._guard(plan, current, content=True)
                    transfer._require(transfer._single(plan.destination) == target)
                    transfer._allow(current_approval)
                    return target

                lock = (transfer._read_only_file_lock(transfer._journal(plan).with_suffix(".lock"))
                        if existing_lock else transfer._lock(plan))
                verify_lock = locks.enter_context(lock)
                stamp = verified_stamp()
                evidence = _ConfirmedDocument(self._placement(approved, stamp), plan.operation_id,
                                              self._source, origins)

            def confirm():
                with transfer._errors():
                    transfer._require(verified_stamp() == stamp)
                    if existing_lock:
                        verify_lock()

            # The lock spans the catalog commit, but its errors belong to the catalog.
            yield evidence, confirm

    def _completion_documents(self, actor, approval_ids):
        """Resolve an exact, fully assigned partition before ordering transfer locks."""
        token = self.layout
        pages, layout = self._layout(token)
        documents = tuple(self._approval(actor, key, DocumentApproval) for key in approval_ids)
        letters = {item.letter for item in documents}
        transfer._allow(lambda: not layout.pending and not layout.excluded
                        and len(letters) == len(documents) and letters == dict(layout.letters).keys()
                        and all(item.layout == token for item in documents))
        order = sorted(documents, key=lambda item: str(item.target).casefold())
        transfer._allow(lambda: len({str(item.target).casefold() for item in order}) == len(order))
        return pages, layout, order

    def store(self, actor, approval_id):
        """Publish only the approved letter; never remove the shared input here."""
        started = False
        try:
            with transfer._errors():
                approved = self._approval(actor, approval_id, DocumentApproval)
                pages, layout = self._layout(approved.layout)
                plan = self._document(actor, approved, pages, layout, approved.layout)
                _, origins = self._selection(approved, pages, layout, approved.layout)

                def current():
                    return self._current_document(actor, approved, origins)

                transfer._plan_guard(plan, current)
                with transfer._lock(plan):
                    started = True
                    transfer._execute_locked(plan, current)
                    target = archive._verified_target(plan, current)
                    transfer._guard(plan, current, content=True)
                    transfer._allow(current)
                    return BatchResult("stored", self._placement(approved, target))
        except PermissionError:
            if started:
                return self._result("store_document", "review", "reconcile_storage",
                                    stage="store_output" if started else "prepare_output")
            return self._result("store_document", "unavailable", "unavailable")
        except _OutputMismatch:
            return self._result("store_document", "review", "invalid_output")
        except (OSError, AttributeError):
            return self._result("store_document", "review", "reconcile_storage",
                                    stage="store_output" if started else "prepare_output")

    def close(self, actor, approval_id):
        """Reconcile the entire approved partition and use the shared removal boundary."""
        started = False
        try:
            with transfer._errors():
                approved = self._approval(actor, approval_id, CloseApproval)
                pages, layout = self._layout(approved.layout)
                physical_pages = tuple(range(1, self._source.pages + 1))
                transfer._allow(lambda: self._allowed(actor, approved, physical_pages, ("inspect",)))
                transfer._require(type(approved.documents) is tuple and type(approved.keep_source) is bool)
                def current():
                    return self._current(approved.layout)

                if layout.pending:
                    self._verify_source(current)
                    return self._result("close_batch", "retained", "pending_pages")

                sheets = self._scan.sheet_review
                if sheets is not None and sheets.issues:
                    self._verify_source(current)
                    return self._result("close_batch", "retained", "pending_sheet_review")

                documents = tuple(self._approval(actor, item, DocumentApproval)
                                  for item in approved.documents)
                if (len(documents) != len(layout.letters)
                        or {item.letter for item in documents} != dict(layout.letters).keys()):
                    self._verify_source(current)
                    return self._result("close_batch", "retained", "output_not_confirmed")

                plans = sorted((self._document(actor, item, pages, layout, approved.layout)
                                for item in documents), key=lambda plan: str(plan.destination).casefold())
                transfer._require(len({str(p.destination).casefold() for p in plans}) == len(plans))
                with ExitStack() as locks:
                    for plan in plans:
                        transfer._plan_guard(plan, current)
                        locks.enter_context(transfer._lock(plan))
                    started = True
                    def outputs_allowed():
                        groups = dict(layout.letters)
                        return all(self._allowed(actor, item, tuple(pages[key - 1].number
                                        for key in groups[item.letter]), ("inspect", "copy"))
                                   for item in documents)

                    return self._finish_batch(actor, approved, plans, current, physical_pages,
                                              outputs_allowed)
        except PermissionError:
            if not started:
                return self._result("close_batch", "unavailable", "unavailable")
        except _OutputMismatch:
            return self._result("close_batch", "review", "invalid_output")
        except (OSError, AttributeError):
            if not started:
                return self._result("close_batch", "review", "reconcile_storage", stage="verify_outputs")
        return self._reconcile_close(actor, approved, physical_pages, current)

    def _reconcile_close(self, actor, approved, pages, current):
        # The failure may have happened after unlink. Claim retention only
        # after independently verifying the exact original again.
        if self._allowed(actor, approved, pages, ("inspect",)):
            try:
                self._verify_source(current)
            except OSError:
                pass
            else:
                return self._result("close_batch", "retained", "close_unconfirmed",
                                    stage="source_disposition")
        return self._result("close_batch", "review", "reconcile_storage", stage="source_disposition")

    def _verify_source(self, current):
        revision, stamp = transfer.inspect_source(self._source.path, authorize=lambda: True, integrity=current)
        transfer._require((revision, stamp) == (self._source.revision, self._source.stamp))

    def _finish_batch(self, actor, approved, plans, current, physical_pages, outputs_allowed):
        anchor, *others = plans
        scope_id = transfer._key(["batch", approved.approval_id, approved.layout,
                                  approved.keep_source, [plan.operation_id for plan in plans]])
        prior = archive._receipt(anchor, scope_id)
        for plan in plans:
            record = transfer._record(plan)
            if not record or record["phase"] != "complete":
                self._verify_source(current)
                return self._result("close_batch", "retained", "output_not_confirmed")
            archive._verified_target(plan, current)
        if prior and prior["phase"] == "removed":
            transfer._require(transfer._entry(self._source.path) is None)
            return BatchResult("archived")

        self._verify_source(current)

        def can_remove():
            return (self._allowed(actor, approved, physical_pages, ("inspect", "copy", "move", "delete"))
                    and outputs_allowed())

        def scope():
            if self._scope is not None:
                return self._scope(actor, self._source, approved)

        reason = "requested_retention" if approved.keep_source else None
        if reason is None and not can_remove():
            reason = "removal_not_authorized"
        if reason is None:
            reason = archive._try_remove(anchor, scope_id, prior, can_remove, scope, current,
                                         extra_targets=tuple(others))
        if reason:
            self._verify_source(current)
            for plan in plans:
                archive._verified_target(plan, current)
            return self._result("close_batch", "retained", reason)
        return BatchResult("archived")


class _OutputMismatch(Exception):
    pass
