"""Confirm an approved single-file archive and report the disposition of its source."""

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Literal

from . import transfer as storage
from .reclassify import Entry
from .diagnostics import Notice, notice


@dataclass(frozen=True)
class RemovalScope:
    """Current facts supplied by the trusted application for this exact transfer."""

    exclusive: bool
    protected: bool
    shared: bool
    needed: bool

    def retention_reason(self):
        for value, reason in ((self.protected, "protected_source"),
                              (self.shared, "shared_source"),
                              (self.needed, "source_still_needed")):
            if value is not False:
                return reason
        if self.exclusive is not True:
            return "exclusive_control_unconfirmed"
        return None


@dataclass(frozen=True)
class Placement:
    """Confirmed location and file evidence for a trusted catalog handoff."""

    key: str
    rule: str
    path: Path
    revision: str
    stamp: tuple[int, ...]

    def as_entry(self, *, pages: int, year: str, supplier: str) -> Entry:
        """Attach independently approved inventory metadata for a separate ARC review."""
        return Entry(self.key, self.path, self.revision, self.stamp, self.rule,
                     pages, year, supplier)


@dataclass(frozen=True)
class ArchiveResult:
    operation_id: str
    status: Literal["archived", "retained", "review"]
    reason: str | None = None
    placement: Placement | None = None
    notice: Notice | None = field(default=None, compare=False)


def _receipt_path(plan):
    return plan.journal_dir / ("archive-" + plan.operation_id + ".json")


def _receipt(plan, scope_id):
    path = _receipt_path(plan)
    if storage._entry(path) is None:
        return None
    stamp = storage._single(path)
    storage._require(stamp[2] <= 4096)
    with storage._open(path, "rb") as stream:
        storage._require(storage._descriptor(stream) == stamp)
        data = json.loads(stream.read(4097))
    storage._require(storage._single(path) == stamp
                     and data in ({"scope": scope_id, "phase": "removing"},
                                  {"scope": scope_id, "phase": "removed"}),
                     "Archive receipt does not match the approved assignment.")
    return data


def _save(plan, scope_id, previous, phase, check):
    def validate():
        check()
        storage._require(_receipt(plan, scope_id) == previous)

    result = {"scope": scope_id, "phase": phase}
    storage._replace_record(_receipt_path(plan), result, plan._parents[2], validate)
    return result


def _verified_target(plan, integrity):
    storage._plan_guard(plan, integrity)
    record = storage._record(plan)
    storage._require(record and record["phase"] == "complete")
    target = storage._published(plan, record)
    storage._plan_guard(plan, integrity)
    storage._require(storage._record(plan) == record and storage._single(plan.destination) == target)
    return target


def _safe_scope(get_scope):
    try:
        scope = get_scope()
    except Exception:
        return "exclusive_control_unconfirmed"
    if type(scope) is not RemovalScope:
        return "exclusive_control_unconfirmed"
    return scope.retention_reason()


def _try_remove(plan, scope_id, receipt, authorize_removal, get_scope, integrity, *, extra_targets=()):
    def targets():
        return tuple((item.destination, _verified_target(item, integrity))
                     for item in (plan, *extra_targets))

    def verify():
        verified = targets()
        storage._guard(plan, integrity, content=True)
        storage._plan_guard(plan, integrity)
        storage._require(all(storage._single(path) == target for path, target in verified)
                         and storage._single(plan.source) == plan.source_stamp)
        return verified

    reason = _safe_scope(get_scope)
    if reason:
        return reason
    if receipt is None:
        receipt = _save(plan, scope_id, None, "removing", verify)
    storage._sync(plan.journal_dir)
    verified = verify()
    if not authorize_removal():
        return "removal_not_authorized"
    # Recheck current policy after the separate rights decision. The caller
    # holds exclusive control through this check, unlink and confirmation.
    reason = _safe_scope(get_scope)
    if reason:
        return reason
    storage._plan_guard(plan, integrity)
    storage._require(_receipt(plan, scope_id) == receipt
                     and all(storage._single(path) == target for path, target in verified)
                     and storage._single(plan.source) == plan.source_stamp)
    try:
        plan.source.unlink()
    except OSError:
        verify()
        return "source_removal_failed"
    storage._sync(plan.source.parent)

    def verify_removed():
        targets()
        storage._require(storage._entry(plan.source) is None)

    _save(plan, scope_id, receipt, "removed", verify_removed)
    return None


def _complete(plan, *, scope_id, key, rule, retention_reason, authorize_removal, get_scope, integrity,
              diagnostics=None):
    """Run after intake grants whole-file inspection and copying for this request."""
    stage = "reconcile"
    try:
        with storage._errors():
            storage._plan_guard(plan, integrity)
            with storage._lock(plan):
                storage._plan_guard(plan, integrity)
                receipt = _receipt(plan, scope_id)
                if receipt and receipt["phase"] == "removed":
                    storage._require(storage._entry(plan.source) is None)
                    reason = None
                else:
                    stage = "store_output"
                    storage._execute_locked(plan, integrity)
                    stage = "source_disposition"
                    reason = retention_reason or _try_remove(
                        plan, scope_id, receipt, authorize_removal, get_scope, integrity)
                stage = "confirm_result"
                target = _verified_target(plan, integrity)
                if reason:
                    storage._guard(plan, integrity, content=True)
                else:
                    storage._require(storage._entry(plan.source) is None)
                storage._require(storage._single(plan.destination) == target)
                placement = Placement(key, rule, plan.destination, plan.output_revision, target)
                return ArchiveResult(plan.operation_id, "retained" if reason else "archived",
                                     reason, placement,
                                     notice("complete_file", reason, diagnostics, stage="source_disposition") if reason else None)
    except OSError:
        # A failed request may have published a destination or even removed the
        # source. Withhold a placement until the exact outcome can be verified.
        return ArchiveResult(plan.operation_id, "review", "reconcile_storage",
                             notice=notice("complete_file", "reconcile_storage", diagnostics, stage=stage))
