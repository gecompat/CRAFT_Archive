"""Safe notices and diagnostics for the trusted application boundary."""

from collections import deque
from dataclasses import dataclass
from threading import Lock
from uuid import uuid4


@dataclass(frozen=True)
class Notice:
    reference: str | None
    message: str


@dataclass(frozen=True)
class Diagnostic:
    reference: str
    component: str
    operation: str
    stage: str | None
    category: str
    cause: str
    message: str


_UNAVAILABLE_MESSAGE = "Archive request unavailable. No action was taken. Check the request or contact an operator."

_REASONS = {
    "catalog_conflict": ("verification", "catalog_conflict",
                         "The catalog change was not confirmed. Verify the approved placement and current reference before retrying."),
    "catalog_unconfirmed": ("catalog", "unknown",
                            "The catalog operation could not be confirmed. Reconcile the current catalog and placement before retrying."),
    "handoff_unverified": ("verification", "placement_unverified",
                           "The catalog registration did not finish. Verify the approved stored document and journal before retrying registration."),
    "handoff_unconfirmed": ("catalog", "unknown",
                            "The catalog registration could not be confirmed. Reconcile the approved placement and catalog before retrying registration."),
    "unavailable": ("access_or_assignment", "unavailable", _UNAVAILABLE_MESSAGE),
    "completion_evidence": ("verification", "completed_transfer_unconfirmed", _UNAVAILABLE_MESSAGE),
    "completion_coverage": ("verification", "catalog_set_unconfirmed", _UNAVAILABLE_MESSAGE),
    "completion_receipt": ("verification", "receipt_unconfirmed", _UNAVAILABLE_MESSAGE),
    "completion_disabled": ("catalog", "completion_not_enabled",
                            "The batch completion was not confirmed. Ask an operator to check catalog setup."),
    "completion_unconfirmed": ("catalog", "unknown",
                               "The batch completion could not be confirmed. Reconcile the catalog before retrying."),
    "invalid_output": ("approval", "unconfirmed_output",
                       "The document output could not be matched to the approval. Review the current document before retrying."),
    "pending_pages": ("review", "unresolved_pages",
                      "The shared scan was kept. Resolve the pending pages before closing the batch."),
    "pending_sheet_review": ("review", "unresolved_sheet_evidence",
                             "The shared scan was kept. Resolve the sheet review before closing the batch."),
    "output_not_confirmed": ("verification", "unconfirmed_destination",
                             "The shared scan was kept. Verify each required document placement before closing the batch."),
    "reconcile_storage": ("storage", "unknown",
                          "The archive outcome could not be confirmed. Reconcile the current files and journal before retrying."),
    "close_unconfirmed": ("storage", "unknown",
                          "The shared scan was verified and kept. Reconcile the document placements before retrying the close."),
    "requested_retention": ("retention", "requested",
                            "The source was kept as requested."),
    "protected_source": ("retention", "protected",
                         "The protected source was kept."),
    "shared_source": ("retention", "shared",
                      "The shared source was kept."),
    "source_still_needed": ("retention", "needed",
                            "The source was kept because it is still needed."),
    "exclusive_control_unconfirmed": ("retention", "exclusive_control_unconfirmed",
                                      "The source was kept. Confirm exclusive control before reviewing removal."),
    "removal_not_authorized": ("retention", "removal_not_authorized",
                               "The source was kept. Obtain removal approval before reviewing it again."),
    "source_removal_failed": ("storage", "unknown",
                              "Source removal did not finish. Check the source before retrying."),
}


class DiagnosticBuffer:
    """Bounded, process-local fallback for a trusted application."""

    def __init__(self, sink=None, authorize=None):
        self._events = deque(maxlen=64)
        self._lock = Lock()
        self._sink = sink
        self._authorize = authorize

    def record(self, event):
        with self._lock:
            self._events.append(event)
        if self._sink is not None:
            try:
                self._sink(event)
            except Exception:
                pass

    def read(self, actor, reference):
        if self._authorize is None or type(reference) is not str:
            return None
        try:
            if self._authorize(actor, reference) is not True:
                return None
        except Exception:
            return None
        with self._lock:
            return next((event for event in self._events if event.reference == reference), None)


def notice(operation, reason, buffer, *, stage=None):
    category, cause, message = _REASONS[reason]
    if operation == "complete_file" and (category == "retention" or reason == "source_removal_failed"):
        message = "The placement is confirmed. " + message
    if buffer is None:
        return Notice(None, message)
    reference = uuid4().hex
    try:
        buffer.record(Diagnostic(reference, "archive", operation, stage, category, cause, message))
    except Exception:
        return Notice(None, message)
    return Notice(reference, message)


class ArchiveUnavailable(PermissionError):
    def __init__(self, report):
        super().__init__(report.message)
        self.notice = report
