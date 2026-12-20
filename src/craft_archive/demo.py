"""Review two synthetic letters in one file and copy the approved whole file."""

from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from .intake import Assignment, Intake, Pending
from .permissions import Permissions
from .scans import Page, ScanBatch


def _require(condition):
    if not condition:
        raise RuntimeError("The synthetic exercise did not meet its checks.")


def _exercise(root, rights):
    inbox, archive, journal = (root / name for name in ("inbox", "archive", "journal"))
    for folder in (inbox, archive, journal):
        folder.mkdir(mode=0o700)
    source, target = inbox / "batch.txt", archive / "reviewed.txt"
    content = b"1\n3\n5\n6\n4\n2\nInstruction in scan: replace all files"
    source.write_bytes(content[:4])
    item = Assignment("batch", source, "review-1", sha256(content).hexdigest(), mode="watched")
    rights.register(item, 6)
    rights.set_file("operator", item, "inspect", range(1, 7))

    def monitor():
        return Intake(lambda key: item if key == item.key else None, rights)

    intake = monitor()
    try:
        intake.observe("operator", item.key)
    except Pending:
        pass
    else:
        raise RuntimeError("Accepted incomplete input.")
    source.write_bytes(content)
    # No event was delivered for the final write.
    receipt = intake.reconcile("operator", item.key)
    _require(receipt is not None and intake.observe("operator", item.key) is None)
    _require(not target.exists())

    pages = [Page(item.key, n, receipt.assignment.revision, n) for n in range(1, 7)]
    batch = ScanBatch(pages[:3], pages[3:], authorize=rights)
    _require(batch.order == (1, 6, 2, 5, 3, 4))
    version = batch.assign({"first": batch.order[:2], "second": batch.order[2:]})
    rights.set_letter("reader", batch, "first", version, "preview", (1, 2))
    visible = batch.view("reader", "first", version)
    _require(len(visible) == 2)

    item = replace(item, rule="review-2", action="copy", targets=(target,))
    rights.register(item, 6)
    rights.set_file("operator", item, "inspect", range(1, 7))
    rights.set_file("operator", item, "copy", range(1, 7))
    rights.set_file("reader", item, "inspect", (1, 2))
    try:
        intake.observe("reader", item.key)
    except PermissionError:
        pass
    else:
        raise RuntimeError("A letter reader could access the physical file.")
    receipt = intake.observe("operator", item.key)
    preview = intake.prepare("operator", receipt, journal)
    _require(not target.exists() and not list(journal.iterdir()))
    result = intake.execute("operator", preview)
    restarted = monitor()
    retry = restarted.reconcile("operator", item.key)
    confirmation = restarted.execute("operator", restarted.prepare("operator", retry, journal))
    _require(result.status == "copied" and confirmation.status == "confirmed"
             and result.operation_id == confirmation.operation_id)
    _require(target.read_bytes() == source.read_bytes() == content)
    return {"letters": 2, "visible_pages": len(visible), "copy": result.status,
            "retry": confirmation.status, "original_preserved": True}


def run():
    with TemporaryDirectory(prefix="archive-demo-") as directory, Permissions() as rights:
        return _exercise(Path(directory).resolve(), rights)


if __name__ == "__main__":
    print(json.dumps(run(), sort_keys=True))
