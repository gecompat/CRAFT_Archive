# Archive documents from one shared scan

The local pilot can store reviewed documents from one complete physical scan
while other pages are pending review. Storing a document never removes the
shared input. A separately approved batch close decides whether the input
can be removed.

## Try the synthetic exercise

Use Python 3.10 or later on Windows or Linux with a private temporary directory
on a local filesystem supporting hard links. From the repository root, run
the [batch tests](../tests/test_batches.py).

PowerShell

```powershell
$env:PYTHONPATH = "src"
python -B -m unittest discover -s tests -p test_batches.py -v
```

Linux

```sh
PYTHONPATH=src python3 -B -m unittest discover -s tests -p test_batches.py -v
```

The exercise stores pages 1Ã¢â‚¬â€œ3, 4Ã¢â‚¬â€œ5 and 9Ã¢â‚¬â€œ10 as three fictional letters.
Pages 6Ã¢â‚¬â€œ8 remain pending. A fresh review assigns them to a fourth letter.
The same three verified placements are confirmed without another publication.
The source is removed only after confirming the fourth placement and current
authority for the complete batch.

## Review and store individual documents

Use the [scan review](SCANS.md) contract with `ScanBatch.assign`. Specify
unresolved observation IDs in `pending`. Use `exclude` only for deliberate
exclusions reviewed against the original. Every observation must belong
to exactly one of these categories or one reviewed letter. The application
must supply a `BatchSource` from its confirmed private inventory, including
the exact whole-file revision, file stamp and independently confirmed
physical page count. This exercise requires one regular source with all
physical pages observed. It does not repair missing observations.

Construct `BatchArchive` with that source, the private scan review, one shared
private journal and trusted callbacks. `current_source()` binds each action
to the current assignment. Use the private `layout` token for the current
scan partition. Keep inspection, page provenance and approvals private.
Rebuilding a scan review after restart requires fresh approvals against the
new token. Older approval records and late producer outputs cannot act on it.

The trusted producer provides the confirmed output bytes and SHA-256 digest
for one letter, including its reviewed page order and orientation. The
application records a `DocumentApproval` with a random 32-character
lowercase hex approval ID, the layout token, exact source, letter, target,
rule version, approved digest and bytes. Use a protected server-side store.
The pilot takes the approval ID through `store(actor, approval_id)` and
calls `load_approval(actor, approval_id)`. Do not load an object supplied by
a client as an approval. The caller must enforce recipient access at the
target, including access to the partial file while the output is staged.

The `authorize(actor, source, approval, physical_pages, actions)` callback
checks the entire requested tuple and must return exactly `True`.
Each document requires `inspect` and `copy` for its exact physical pages,
current approval and target. The pilot checks the source digest privately
as an integrity check. Only the approved letter bytes can be published.
Access to a letter provides no original or other letter bytes.

A stored result returns the stable key, rule, exact path, revision and file
stamp in a `Placement`. The caller can convert it to an entry for a separate
[reclassification review](RECLASSIFY.md) with its trusted page and
classification metadata. While the batch is open, keep the required
placements fixed and prevent other workflows from changing them.
With approved bytes, order, rotation, rule and target unchanged, a fresh
approval can confirm an earlier placement. Changing one of them can require
a new target and explicit resolution of the old one. The pilot never
overwrites an occupied target.

## Confirm the end of the batch

Store a separate `CloseApproval` for the exact source, active layout and
approved document IDs. Set `keep_source=True` to retain the scan.
Call `close(actor, approval_id)`. This requires inspection authority for the
complete physical source and fresh rights for the required document outputs.
A pending page, open [physical sheet review](SCANS.md#compare-physical-sheet-counts),
missing output confirmation or a retained source policy blocks removal. An open
sheet review leaves separately approved placements available to store or verify.
The closure still requires its own inspection and removal authority.

A removal decision rechecks `inspect`, `copy`, `move` and `delete` for all
physical pages, including exclusions, and rechecks the approved output
rights. It takes the existing transfer locks and verifies every required
output's recorded identity and bytes, and then the original source's
identity and revision. The application must prove exclusive control through
close and recording the result. It supplies `removal_scope(actor, source, approval)`
with the same [protection conditions as single-file completion](ARCHIVE.md#assign-and-approve-the-review).
A batch whose source is protected, shared with another workflow or still
required keeps the source.

After interruption, compare the actual source, outputs and journal before
retrying. A missing source or target does not establish a successful close.
Preserve the approvals and journal. Replaying a confirmed close under the
same approved layout can confirm its durable completion. If a rebuilt
review has a different layout token and the source is missing, reconcile
that closure with the previous approved record before updating the catalog.

## Report failures safely

Return the notice message and opaque reference for a failed or deferred
request. The message describes what is known, what remains incomplete and
what to do next. Missing and hidden approvals use the same public message.
Keep placement data and approval records in the authorized caller boundary.

An optional `diagnostics` callback configured by the trusted application
receives a bounded event with the same reference and message, component,
operation, stage when known, safe category and cause. An unknown storage
cause is reported as unknown. Do not copy raw exceptions, paths, approval
IDs, content or other secrets into a notice or diagnostic event. The
reference grants no access. The last 64 events remain in a private,
process-local buffer even when no sink is configured or a sink raises an
exception. The application can configure `authorize_diagnostic(actor, reference)`
and call `read_diagnostic(actor, reference)` for a permitted operator. A denied,
missing or expired reference returns no record. If the library cannot retain
the event, it returns the safe notice without a reference. The library
implements no portal, persistent log storage or external diagnostic service.
