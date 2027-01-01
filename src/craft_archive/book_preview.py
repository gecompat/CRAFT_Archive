"""Read-only topic previews using a trusted, operator-supplied V4 classifier."""
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import PureWindowsPath
import re
import ntpath
from .diagnostics import ArchiveUnavailable, notice


@dataclass(frozen=True)
class BookProposal:
    key: str
    revision: str
    topic: str
    relative_target: str
    status: str
    rules: tuple[str, ...]
    collision: bool = False


def _safe(part):
    return (part and part not in {".", ".."} and not part.endswith((" ", "."))
            and not re.search(r'[<>:"/\\|?*\x00-\x1f]', part)
            and not (ntpath.isreserved(part) if hasattr(ntpath, "isreserved") else PureWindowsPath(part).is_reserved()))


def preview_books(records, *, authorize, read, classify, catalog, diagnostics=None):
    """Pin one authorized inventory snapshot. Never construct a Move or touch a target."""
    try:
        records = tuple(records)
        if len({k for k, _ in records}) != len(records):
            raise ValueError
        allowed = authorize(records)
        if type(allowed) is not frozenset or not allowed.issubset(records):
            raise PermissionError
        result = []
        for key, revision in records:
            if (key, revision) not in allowed:
                continue
            if not re.fullmatch('[a-f0-9]{64}', revision):
                raise ValueError
            # Trusted reader checks the revision before returning extracted evidence.
            name, evidence = read(key, revision)
            if not _safe(name) or evidence['id'] != key:
                raise ValueError
            if any(evidence.get(k) for k in ('gesperrt', 'manuell', 'verbund')):
                continue
            proposed = classify(evidence)
            if proposed['id'] != key:
                raise ValueError
            topic = proposed['thema']
            path = ''
            if topic:
                path = catalog[topic]
                if not all(_safe(p) for p in path.split('/')) or path != proposed['pfad']:
                    raise ValueError
                path += '/' + name
            result.append(BookProposal(key, revision, topic, path, proposed['status'],
                                       tuple(proposed.get('regeln', ()))))
        counts = Counter(p.relative_target.casefold() for p in result if p.relative_target)
        return tuple(replace(p, collision=counts[p.relative_target.casefold()] > 1)
                     for p in result)
    except Exception:
        raise ArchiveUnavailable(notice("preview_books", "unavailable", diagnostics)) from None
