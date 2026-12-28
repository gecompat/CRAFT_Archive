"""Operator review of synthetic page metadata. No file access or text extraction."""

from dataclasses import dataclass
import re
from threading import Lock
from uuid import uuid4

from .permissions import Permissions, _marker


def _identifier(value):
    return type(value) is str and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", value)


def _number(value):
    return type(value) is int and value > 0


def _angle(value):
    return type(value) is int and value in (0, 90, 180, 270)


@dataclass(frozen=True, slots=True)
class Page:
    """A physical page in an opaque input revision, with optional scanner hints."""

    source: str
    number: int
    revision: str
    first_seen: int
    rotation: int = 0
    blank: bool = False
    foreign: bool = False
    uncertain: bool = False
    sequence: int | None = None
    fingerprint: str | None = None

    def __post_init__(self):
        if (not _identifier(self.source) or not _identifier(self.revision)
                or not _number(self.number) or not _angle(self.rotation)
                or type(self.first_seen) is not int or self.first_seen < 0
                or any(type(flag) is not bool for flag in (self.blank, self.foreign, self.uncertain))
                or (self.sequence is not None and not _number(self.sequence))
                or (self.fingerprint is not None and not _identifier(self.fingerprint))):
            raise ValueError("Invalid page metadata.")


@dataclass(frozen=True, slots=True)
class SheetEvidence:
    """Trusted, batch-scoped inputs for the physical sheet review."""

    order_sheets: int | None = None
    separator_sheets: int | None = None
    separator_pages: tuple[int, ...] = ()
    multiple_feed: bool = False
    duplex: bool | None = None

    def __post_init__(self):
        if (any(value is not None and not _number(value)
                for value in (self.order_sheets, self.separator_sheets))
                or type(self.separator_pages) is not tuple
                or any(not _number(key) for key in self.separator_pages)
                or len(set(self.separator_pages)) != len(self.separator_pages)
                or type(self.multiple_feed) is not bool
                or (self.duplex is not None and type(self.duplex) is not bool)):
            raise ValueError("Invalid sheet evidence. Check the batch counts and separator observations.")


@dataclass(frozen=True, slots=True)
class SheetReview:
    """Operator-only comparison. An empty issue list does not prove completeness."""

    order_sheets: int | None
    separator_sheets: int | None
    observed_sheets: int | None
    issues: tuple[tuple[str, int | None], ...]


@dataclass(frozen=True)
class _Plan:
    letters: tuple
    rotations: tuple
    excluded: tuple
    reviewed: bool
    restored_from: int | None = None
    pending: tuple = ()


def _observations(stacks):
    pages, passes, warnings = [], [], {}
    for stack in stacks:
        order, last = [], None
        for page in stack:
            if page is None:
                order.append(None)
                continue
            if type(page) is not Page:
                raise ValueError("Expected page metadata or a missing page.")
            pages.append(page)
            key = len(pages)
            order.append(key)
            if page.sequence is not None and last is not None and page.sequence != last + 1:
                warnings[key] = "duplicate" if page.sequence == last else "sequence"
            last = page.sequence
        passes.append(order)
    if not pages:
        raise ValueError("At least one observed page is required.")
    return tuple(pages), passes, warnings


def _review(pages, order, warnings):
    seen, signatures, revisions = set(), set(), {}
    numbers = {}
    for page in pages:
        numbers.setdefault((page.source, page.revision), set()).add(page.number)
    first = {source: min(found) for source, found in numbers.items()}
    for position, key in enumerate(order, 1):
        if key is None:
            yield "gap", position
            continue
        page = pages[key - 1]
        origin = page.source, page.revision, page.number
        source = page.source, page.revision
        if page.number > first[source] and page.number - 1 not in numbers[source]:
            yield "gap", position
        repeated = origin in seen or page.fingerprint in signatures
        if repeated or warnings.get(key) == "duplicate":
            yield "duplicate", position
        if warnings.get(key) == "sequence":
            yield "sequence", position
        if revisions.setdefault(page.source, page.revision) != page.revision:
            yield "revision", position
        seen.add(origin)
        if page.fingerprint is not None:
            signatures.add(page.fingerprint)
        for kind in ("rotation", "blank", "foreign", "uncertain"):
            if getattr(page, kind):
                yield kind, position


def _review_sheets(evidence, order, issues, *, duplex, unbalanced):
    if evidence is None:
        return None
    separators = set(evidence.separator_pages)
    if not separators.issubset(order):
        raise ValueError("Unknown separator observation. Check which input belongs to this batch.")

    findings = []
    if unbalanced or (evidence.duplex is True and not duplex):
        findings.append(("unbalanced_passes", None))
    if evidence.duplex is False and duplex:
        findings.append(("capture_mode_conflict", None))
    for kind, position in issues:
        if kind in ("rotation", "blank"):
            continue
        if kind == "gap" and order[position - 1] is None:
            # The proposal pads the shorter pass. This does not locate a loss.
            if not unbalanced:
                findings.append(("missing_side", position))
        else:
            findings.append((kind, None if unbalanced else position))

    observed = None
    if not findings:
        width = 2 if duplex else 1
        observed = 0
        for start in range(0, len(order), width):
            sheet = order[start:start + width]
            marked = [position for position, key in enumerate(sheet, start + 1)
                      if key in separators]
            if not marked:
                observed += 1
            elif len(marked) != width:
                findings.append(("separator_pair_conflict", marked[0]))
        if findings:
            observed = None

    expected = evidence.order_sheets
    if expected is None:
        expected = evidence.separator_sheets
    if (evidence.order_sheets is not None and evidence.separator_sheets is not None
            and evidence.order_sheets != evidence.separator_sheets):
        findings.append(("conflicting_expectations", None))
    elif expected is not None and observed is not None:
        if observed < expected:
            findings.append(("below_expectation", None))
        elif observed > expected:
            findings.append(("above_expectation", None))

    if evidence.multiple_feed:
        findings.append(("multiple_feed", None))
    return SheetReview(evidence.order_sheets, evidence.separator_sheets, observed,
                       tuple(dict.fromkeys(findings)))


class ScanBatch:
    """Keep operator edits private. Only authorized views cross the reader boundary."""

    def __init__(self, fronts, backs, *, authorize, reverse_backs=True,
                 sheet_evidence: SheetEvidence | None = None):
        if (not callable(authorize) or type(reverse_backs) is not bool
                or any(type(stack) not in (list, tuple) for stack in (fronts, backs))):
            raise ValueError("Supply two ordered passes and an authority.")
        pages, (odd, even), warnings = _observations((fronts, backs))
        if sheet_evidence is not None and type(sheet_evidence) is not SheetEvidence:
            raise ValueError("Supply verified sheet evidence for the batch.")
        self._pages = pages
        duplex = bool(even)
        unbalanced = duplex and len(odd) != len(even)
        if duplex:
            if reverse_backs:
                even.reverse()
            size = max(len(odd), len(even))
            odd.extend([None] * (size - len(odd)))
            even.extend([None] * (size - len(even)))
            self._order = tuple(key for pair in zip(odd, even) for key in pair)
        else:
            self._order = tuple(odd)
        self._issues = tuple(_review(pages, self._order, warnings))
        self._sheet_review = _review_sheets(sheet_evidence, self._order, self._issues,
                                          duplex=duplex, unbalanced=unbalanced)
        self._authorize = authorize
        self._identity = uuid4().hex
        self._lock = Lock()
        self._pending = set()
        self._ids = tuple(range(1, len(pages) + 1))
        self._history = [_Plan((), tuple(p.rotation for p in pages), self._ids, False)]
        self._undo = []

    @property
    def order(self):
        return self._order

    @property
    def issues(self):
        return self._issues

    @property
    def sheet_review(self) -> SheetReview | None:
        """Return the physical sheet review to the trusted batch operator."""
        return self._sheet_review

    @property
    def revision(self):
        return len(self._history) - 1

    def assign(self, letters, *, rotations=None, exclude=(), resolved=False, pending=()):
        """Replace the entire logical partition, retaining all observations for review."""
        if (type(letters) is not dict or not letters or type(exclude) not in (list, tuple)
                or type(pending) not in (list, tuple)
                or type(resolved) is not bool or (rotations is not None and type(rotations) is not dict)):
            raise ValueError("Invalid assignment.")
        if (self.issues or exclude) and not resolved:
            raise ValueError("Review all reported issues and exclusions before assigning pages.")
        groups, used, origins, revisions = [], set(), set(), {}
        for letter, keys in letters.items():
            if not _identifier(letter) or type(keys) not in (list, tuple) or not keys:
                raise ValueError("Use a nonempty letter and ordered page list.")
            keys = tuple(keys)
            for key in keys:
                if not _number(key) or key > len(self._pages):
                    raise ValueError("Unknown observation.")
                page = self._pages[key - 1]
                origin = page.source, page.revision, page.number
                if origin in origins or revisions.setdefault(page.source, page.revision) != page.revision:
                    raise ValueError("Resolve repeated pages or competing revisions first.")
                origins.add(origin)
                used.add(key)
            groups.append((letter, keys))
        excluded, pending = tuple(exclude), tuple(pending)
        unassigned = excluded + pending
        if (any(not _number(key) for key in unassigned)
                or len(used) + len(unassigned) != len(self._pages)
                or used.union(unassigned) != set(self._ids)):
            raise ValueError("Assign, exclude or defer every observation exactly once.")
        changes = dict(rotations or {})
        if any(not _number(key) or key not in used or not _angle(angle)
               for key, angle in changes.items()):
            raise ValueError("Invalid rotation.")
        with self._lock:
            angles = list(self._history[-1].rotations)
            for key, angle in changes.items():
                angles[key - 1] = angle
            self._undo.append(self.revision)
            self._history.append(_Plan(tuple(groups), tuple(angles), excluded, resolved, pending=pending))
            self._pending.clear()
            return self.revision

    def undo(self):
        """Restore the preceding partition as a new revision without restoring grants."""
        with self._lock:
            if not self._undo:
                raise ValueError("No previous assignment.")
            prior = self._undo.pop()
            plan = self._history[prior]
            self._history.append(_Plan(plan.letters, plan.rotations, plan.excluded,
                                       plan.reviewed, restored_from=prior, pending=plan.pending))
            self._pending.clear()
            return self.revision

    def _archive_layout(self):
        """Return a private snapshot for archival admission, not a reader view."""
        with self._lock:
            if not self.revision or None in self._order:
                raise PermissionError("Unavailable.")
            plan = self._history[-1]
            return _marker("batch-layout", self._identity, self.revision), self._pages, plan

    def _subject(self, letter, revision):
        with self._lock:
            if not _identifier(letter) or not _number(revision) or revision != self.revision:
                raise PermissionError("Unavailable.")
            keys = dict(self._history[revision].letters).get(letter)
            if not keys:
                raise PermissionError("Unavailable.")
            return self._marker(letter, revision), len(keys)

    def _marker(self, letter, revision):
        # The batch identity and append-only revision bind order, rotations and origins.
        return _marker("letter", self._identity, revision, letter)

    def _allowed(self, actor, letter, revision, action):
        try:
            if isinstance(self._authorize, Permissions):
                return self._authorize._allows(actor, self._marker(letter, revision), (action,))
            return self._authorize(actor, letter, revision, action) is True
        except Exception:
            return False

    def _render(self, plan, keys, action):
        if action == "origins":
            return tuple(self._pages[key - 1] for key in keys)
        return tuple({"page": n, "rotation": plan.rotations[key - 1]}
                     for n, key in enumerate(keys, 1))

    def _read(self, actor, letter, revision, action, *, finish=False):
        if (not _identifier(actor) or not _identifier(letter) or not _number(revision)
                or type(action) is not str or action not in ("search", "preview", "ocr", "origins")):
            raise PermissionError("Unavailable.")
        job = actor, letter, revision
        if finish:
            # Consume a single attempt even when a fresh permission check fails.
            with self._lock:
                if job not in self._pending:
                    raise PermissionError("Unavailable.")
                self._pending.remove(job)
        # Keep external callbacks outside the lock. The local SQL decision can
        # run under it, binding the exact partition through the single read.
        local = isinstance(self._authorize, Permissions)
        if not local and not self._allowed(actor, letter, revision, action):
            raise PermissionError("Unavailable.")
        with self._lock:
            if revision != self.revision:
                raise PermissionError("Unavailable.")
            plan = self._history[revision]
            keys = dict(plan.letters).get(letter)
            if not keys or (local and not self._allowed(actor, letter, revision, action)):
                raise PermissionError("Unavailable.")
        result = self._render(plan, keys, action)
        if action != "ocr":
            return result
        # A late job cannot publish against a replaced partition.
        with self._lock:
            if revision != self.revision:
                raise PermissionError("Unavailable.")
            if finish:
                return None
            self._pending.add(job)
            return result

    def view(self, actor, letter, revision, action="preview"):
        """Return logical page positions and orientation only. OCR starts a pending job."""
        if type(action) is not str or action not in ("preview", "search", "ocr"):
            raise PermissionError("Unavailable.")
        return self._read(actor, letter, revision, action)

    def complete_ocr(self, actor, letter, revision):
        """Accept one completion for a current authorized job. No payload is stored."""
        self._read(actor, letter, revision, "ocr", finish=True)

    def origins(self, actor, letter, revision):
        """Return original metadata only to an authorized provenance reviewer."""
        return self._read(actor, letter, revision, "origins")
