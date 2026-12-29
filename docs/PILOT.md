# Review a scan and verify one copy

Use Python 3.10 or later on Windows or Linux. The example uses only the standard library. Choose a private temporary location on a local filesystem with stable file identities and hard links. On Windows, ensure the temporary area inherits permissions restricted to the operator. On Linux, use an owner-only directory. Use synthetic data throughout.

From the repository root, run the following commands. Use `python3` if needed.

```sh
cd src
python -B -m craft_archive.demo
```

The example prints one line and removes its temporary files.

```json
{"copy": "copied", "letters": 2, "original_preserved": true, "retry": "confirmed", "visible_pages": 2}
```

The first write is incomplete. A targeted check finds the completed file even though its final event was missed. A duplicate notification produces no second receipt. The example supplies page metadata for two passes in one file, reconstructs the order and separates two letters. The reader can preview the first two logical pages. Only the operator can review and copy the whole file. A fresh intake instance checks the same destination against the journal and confirms the existing copy.

## What the calling application must supply

This pilot exercises a local contract. A trusted application such as CRAFT must authenticate the actor and provide both callbacks to `Intake(current, authorize)`. Keep these callbacks, receipts, previews, physical paths and journals private. They are operator interfaces. Never expose them to a letter reader.

- `current(key)` returns one explicit `Assignment` or no assignment. The key identifies a single original at an absolute local path. Supply a unique rule revision in `rule`. Change it whenever the physical assignment changes, even when restoring an earlier assignment. A change to reader permissions alone leaves the assignment intact. Use the complete file's SHA-256 digest from a trusted producer or independent confirmation as `revision`. Leave it unset with `None` while incomplete. Elapsed time, a stable size and instructions in the file confer no authority.
- `authorize(actor, assignment, actions)` must decide the entire tuple in one step and return exactly `True` to admit the request. This replaces the earlier single-action callback. Check the live session, source, exact revision and whole-file scope for `("inspect",)`. For `("inspect", "copy")`, also verify the entire original may be copied to the exact approved target, including the resulting access of every destination reader. Check inherited permissions and storage restrictions outside this library. A grant for one logical letter cannot authorize its shared original. Deny when any decision is uncertain.
- Use `mode="once"` for a single submission. For `mode="watched"`, deliver individual events to `observe(actor, key)` and call `reconcile(actor, key)` to catch a missed event. The caller schedules checks. The module never enumerates folders. A pending input requires confirmation or a corrected file. With `Intake`, duplicate suppression is local to the instance and actor.

## Acknowledge a watched input after restart

Use `WatchedIntake` when two workers or a restarted process must share acknowledgements. Provision a separate private local journal directory and an empty, regular `intake.lock` once. The trusted caller supplies the Windows ACL or uses an owner-only directory on Linux. Keep the directory identity and lock stamp from `WatchedJournal.bind` in trusted application state, and reuse that binding after restart. A missing or replaced directory or lock requires operator review.

```python
from craft_archive.watched import WatchedIntake, WatchedJournal

journal = WatchedJournal.bind(journal_dir)
watched = WatchedIntake(current, authorize, journal)
accepted = watched.observe(actor, assignment.key)
recovered = WatchedIntake(current, authorize, journal).reconcile(actor, assignment.key)
assert recovered.reference == accepted.reference and not recovered.new
```

Each call receives one explicit assignment key. A current whole-file inspect grant, a complete trusted revision and the same physical file are required for new and recovered acknowledgements. Under the journal lock, one worker publishes the receipt. An overlap can report busy, in which case the caller can reconcile again. A process that lost its response can recover the same reference and receipt with `new=False`. If authorization is withdrawn before the final check, the call withholds the receipt and leaves any published acknowledgement intact. Treat a recovered reference as a continuation of the same operation. The journal tracks acceptance through a process restart. Downstream work has its own completion and authorization checks, and power-loss guarantees depend on the filesystem.

The acknowledgement supplies a reference and the currently confirmed revision. The full receipt includes the assignment and local paths. Keep it inside the trusted caller and expose only the result intended for the application’s authorized response channel. For filing, obtain a fresh receipt from the existing explicit `Intake.observe` workflow, then review the approved destination before calling `prepare`. The watched receipt cannot be passed directly to `prepare` as a transfer authorization.

The journal stores only opaque acknowledgement metadata. The calling application supplies events and targeted reconciliation, and decides what to do next. This contract does not watch directories or file, copy, move or remove originals.

## One decision per request

Use `with Permissions() as rights` from `craft_archive.permissions` and pass `rights` to both `Intake` and `ScanBatch` as shown in [the example](../src/craft_archive/demo.py). Only the trusted operator may change inventory or grants.

1. Call `rights.register(item, size)` with the producer's confirmed total physical page count including excluded sheets and other letters. The pilot cannot verify this count from file bytes. Decline an uncertain inventory. A different count requires a corrected assignment.
2. Use `rights.set_file(actor, item, action, pages)` to replace the physical positions allowed for each action. Empty positions revoke the grant. Grant `inspect` and `copy` separately. Every position must be covered under both actions for a copy. Grants are bound to the exact assignment including the destination. [Letter grants](SCANS.md) are separate.
3. Each observation, reconciliation, preview, preparation, execution, late completion and retry starts a new request. A single SQLite query checks complete coverage of the selected immutable version. The query finishes before processing starts. Permission changes during processing apply on the next request. Cancellation ends the request. A previous receipt or journal entry cannot authorize a retry.

The database holds opaque actor and subject hashes, action names, counts and page positions only. Keep file bytes, staging files, journal records and page metadata outside SQL. No text extraction, model input, external transfer or content logging occurs. The operator must authorize any separate delivery. The local example relies on trusted, previously resolved grants. Session authentication, group membership and expiry belong to the calling system at admission. Closing the authority discards its state. After restart reconstruct it from current decisions.

## Review before copying

Each receipt binds the confirmed content to the physical file identity and metadata observed during inspection. Replacing a file with identical bytes invalidates the old review. Inspect the replacement explicitly, then review a new preview. A targeted reconciliation of a watched input returns a fresh receipt for the replacement.

The default action is `inspect` with no destination. For a copy, the trusted caller must issue a new rule with `action="copy"` and exactly one approved path in `targets`. Resolve conflicting assignments before proceeding. Inspect the new assignment and pass its receipt to `prepare(actor, receipt, journal_dir)`. Review the source, destination, revision and byte count in `preview.transfer`. Preparation reserves nothing and writes nothing.

Call `execute(actor, preview)` only after review. The operation creates a separate copy and keeps the original. It cannot move, replace, delete or automatically undo a file. If the source, assignment or destination changes, stop and reconcile. An interruption can leave staged data or a published copy. Keep the private journal and inspect the actual destination before retrying. After restart, check the current assignment and rights again, obtain a fresh receipt and prepare the same operation against the original journal.

The [single-file archive exercise](ARCHIVE.md) adds an explicit archive action with optional source retention and a separately authorized removal phase. This copy walkthrough keeps the source in place.

See [page review](SCANS.md) and [copy and recovery](TRANSFER.md) for the separate contracts. This pilot uses supplied page metadata and synthetic grants. It does not connect to a scanner, run OCR, monitor a live directory, perform access-control administration or support network filesystems and encrypted archives.
