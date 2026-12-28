# Track confirmed archive placements

The local catalog registers only explicitly assigned, confirmed archive
placements. It preserves a stable document key and page references when a
verified move changes the file's location. It also lets a trusted operator
identify identical contents and ask for review of a possible relationship
between similar documents.

## Try the synthetic exercise

Use Python 3.10 or later on Windows or Linux, with its built-in SQLite support
and private local storage that supports hard links. From the repository root,
run the [catalog tests](../tests/test_catalog.py).

PowerShell

```powershell
$env:PYTHONPATH = "src"
python -B -m unittest discover -s tests -p test_catalog.py -v
```

Linux

```sh
PYTHONPATH=src python3 -B -m unittest discover -s tests -p test_catalog.py -v
```

The exercise archives a fictional corrected document, registers its
placement, reclassifies it and applies the verified new location to a
reopened catalog. A saved page reference then resolves at the new location.
The exercise also checks a return, a batch placement, isolated readers and
persistent similarity decisions. All documents and databases are temporary.

## Connect a trusted application

Use `Catalog(database, root, authorize=can_access)` as a context manager.
The catalog has no server or UI. The calling application owns identity,
authorization, approved jobs and the physical files. Provide an absolute
private archive root and a SQLite file in a separate private directory.
The application must protect the database, sidecars and files with the same
care as their sources and keep exclusive control of the managed paths while
validating file evidence and publishing catalog updates. Use one connection
per worker. The catalog binds an existing database to the same root path
and directory identity. It refuses an incompatible catalog or unsafe
location. Operate on local storage under the pilot's [transfer conditions](TRANSFER.md).

The trusted `can_access(actor, actions, occurrences)` callback checks all
requested actions for the exact occurrences together and returns exactly
`True` to admit the request. Bind the decision to the current actor, rights,
assignment, job, revision and location. The catalog does not issue access
rights. Keep this callback local, consistent and independent of the catalog
connection. Reads and updates use SQLite transactions. Treat the returned
paths and metadata as private adapter results, subject to current rights on
every later request. A whole-occurrence read grant is required to resolve
its location. Page-limited readers use the separate scan review interface.

- `register(actor, placement, job=..., provenance=..., year=..., supplier=...)`
  accepts a `Placement` from a confirmed [single-file result](ARCHIVE.md) or
  [batch document result](BATCHES.md). The application loads the genuine
  approved receipt and binds it to a stable opaque filing job and the
  approved source and page references. Never accept a browser-supplied
  placement as proof. `Provenance(source, revision, pages)` identifies the
  original source and its revision, with one original position for each
  stored page in stored order. Registration has its own `register` right,
  verifies identity and bytes, and confirms an exact retry without creating
  a second occurrence. Conflicting jobs, names or keys require review.
- `inventory(actor, keys)` returns only current entries for the supplied
  keys the caller may `read`. It performs no filesystem discovery.
  `PageReference(key, revision, page)` is a stable page reference.
  `resolve(actor, reference)` checks the current `read` right and the exact
  file before returning its location. `origins(actor, reference)` requires
  a separate `provenance` right and returns the original page mapping.
- `inventory_area(actor, authorize_area=check_scope)` reads all registered
  occurrences the actor can read from one bound local catalog. No occurrence
  keys are required. The trusted `check_scope(actor, catalog, root)` callback
  must explicitly authorize enumeration for the exact catalog instance and
  archive root under the same current rights generation before and after the
  read. A `read` grant alone cannot authorize enumeration. The existing
  occurrence callback must evaluate each row under that same generation and
  return exactly `True` for access or `False` for denial. Report an
  indeterminate decision by raising an error so the request stops without
  returning an incomplete inventory. An unreadable record in this protected
  catalog also prevents confirmation of the inventory. A valid request with no
  readable occurrences returns an empty tuple. The result contains only readable
  entries, ordered by key, and the operation performs no filesystem discovery.
  The caller can pass those entries directly to
  [rule preview](RECLASSIFY.md). It protects the scope and rights generation
  through delivery and separately authorizes inspection and target
  observation. The inventory describes registered placements only.
- After an independently authorized [move or return](RECLASSIFY.md), pass
  the reviewed `Move` and confirmed `Receipt` to `apply_move(actor, move, receipt)`.
  This requires `read` and distinct `update_location` permission. It verifies
  the completed journal entry and target identity and updates only the
  matching prior occurrence. Retain the approved move and receipt until
  the update is confirmed. If interruption leaves an old catalog location,
  the page reference refuses to open it. Reconcile the move and apply the
  original verified receipt. This is a separate transaction from the move.
  Replaying an already applied receipt leaves the entry unchanged.

## Register a confirmed single-file placement

For an unchanged whole file with explicit source retention, call
`register_confirmed_archive(actor, confirmation, key=..., provenance=...,
year=..., supplier=..., before_commit=...)`. The trusted application provides
the unentered [retention confirmation](ARCHIVE.md#read-the-result-and-reconcile)
with its existing transfer lock. Keep the area and current authority held
through return. Bind the occurrence key to the approved filing and use
the same key on retry. Supply the verified source revision, full physical
page order starting at page 1, and approved classification. The catalog
derives the job from the confirmed transfer and rechecks the placement
and registration right before the SQLite commit. The trusted
`before_commit` callback confirms the current approval and authority
without opening another transaction or requesting another transfer lock.

After an uncertain reply, use `confirm_only=True` to check the exact
registered occurrence under both `register` and `read` rights. Open the
existing catalog with `read_only=True` to keep the catalog open itself
read-only. A new occurrence may share a content group when the caller
authorizes comparison of both occurrences and their bytes match. Each
occurrence keeps its own location, provenance and access decision. An
exact retry returns the same occurrence without comparing again or changing
group membership. The source, target and transfer journal stay unchanged.
Inventory and page-reference methods continue to require their own rights.

## Register a confirmed batch document

For a shared scan with its original still available, the trusted application
can call `catalog.register_batch_document(actor, batch, approval_id, year=...,
supplier=...)`. Pass the same trusted `BatchArchive` workflow that [stored the
document](BATCHES.md#review-and-store-individual-documents). The caller supplies
an approval identifier rather than a placement object or an origin list.
The workflow loads the current document approval, checks rights to the exact
pages and target, and verifies the completed transfer record against both
files. The catalog derives the registration job and original page order
from that evidence. The registration grant covers the resulting occurrence
and its classification metadata.

A new request checks rights and the current approved layout again. If a
restart rebuilds that layout, use a fresh current document approval. When
the approved document, source and destination are unchanged, the existing
transfer record supplies the same registration job and exact retry confirms
the same entry. Register before closing a batch whose original may be
removed. The general `register` method remains a private adapter contract
for callers that independently authenticate their placement and provenance.

The handoff only writes the catalog. A failed validation or catalog
transaction leaves the existing files alone. Resolve the approval, file
evidence and catalog state before retrying registration. The placement
workflow and application must protect the paths from conflicting changes
through the catalog commit.

Use the same [local test setup](../CONTRIBUTING.md#check-the-pilot) with
`python -B -m unittest discover -s tests -p test_handoff.py` to check original
page order, unchanged replay and failure without refiling.

### Confirm a complete registered batch

A trusted local caller can opt in by calling `Catalog.enable_batch_completion()`
on its dedicated catalog. This checks and upgrades the supported catalog from
schema version 1 to 2 in a transaction. Opening a version 1 catalog leaves
its schema unchanged. Existing catalog calls also work after the upgrade
with a version 2-aware package.

Call `Catalog.complete_batch(actor, batch, documents, operation_id=...,
area_key=..., binding_digest=..., confirm_only=..., before_commit=...)`.
Use an existing `BatchArchive` with every physical page assigned. Pending
and excluded pages are outside this completion contract. Pass a tuple of
`(approval_id, expected_transfer_job, year, supplier)` for the approved
outputs. Approval and operation IDs use 32 lowercase hexadecimal characters.
Transfer job IDs, the area key and the binding digest use 64. The caller
supplies the canonical area key and the digest of its stable authorized
operation binding.

Hold the application's area lease, active approval and authorization boundary
through the call. Catalog checks the same `register` action for each expected
output. Archive verifies the completed transfer journals, page origins and
target identities under the transfer locks, then compares the exact source's
catalog set. The callback takes no arguments and runs immediately before the
SQLite commit, after final Archive checks. Raise on lost authority or a changed
binding. Every caller that can change the active operation or its rights must
participate in the application's coordination.

The return value is an opaque receipt ID. The initial operation can create
one receipt per area and operation ID. An exact retry returns that receipt.
Use `confirm_only=True` to confirm an existing receipt after restart. Each
retry requires live approvals. Confirming a batch leaves the original and the
published outputs in place. It performs no transfer and grants no removal
authority.

Use the [local test setup](../CONTRIBUTING.md#check-the-pilot) with
`python -B -m unittest discover -s tests -p test_batch_completion.py`.

## Confirm a manual exception for a retained batch output

Use a private catalog designated for this workflow. The trusted operator
explicitly calls `enable_manual_exceptions()` once under the application's
exclusive area lease. It adds a receipt table in the same SQLite database.
Schema 3 enables exceptions alone. Schema 4 also supports batch completion.
The two features can be enabled in either order. Catalogs on schema 1 or 2
remain unchanged until opt-in. Opening an opted-in catalog requires a
version of Archive that supports its schema.

Call `confirm_manual_exception(actor, batch, approval_id, key=...,
operation_id=..., before_commit=...)` for a registered output. The caller
supplies the existing approval of the exact completed batch document and
a stable 32-character lowercase hexadecimal operation ID from the human
confirmation. The catalog matches the retained source and page references,
transfer job, registered occurrence, verified output location and file
identity. It requires the existing whole-file inspection and copying
rights, plus current `read` and `confirm_manual_exception` rights on the
original occurrence. It holds the transfer's existing lock and the catalog
transaction through confirmation.

Keep the area lease through return. The final `before_commit` callback must
return exactly `True` only for the current approved actor, operation,
occurrence and authority generation. Hold that authority decision through
commit. An exact retry or `confirm_only=True` returns the same opaque
receipt under current rights. A status check never creates an exception.
Retain the original operation ID for an uncertain response. A fresh batch
approval after restart must verify the exact same original transfer job and
occurrence. The operation changes neither the registered occurrence nor its files.

For a rule preview, call `inventory_area(..., include_manual_exceptions=True)`.
The normal read decision still sees the exact registered occurrence. Only
authorized results project a bound exception as `Entry.manual`. Default
inventory and registration replays keep their existing results. A changed
file or occurrence invalidates the exception's evidence for preview.

This workflow depends on the retained batch source and original completed
transfer journal. Single-file placements and batch outputs after source
closure need a separately confirmed, read-only provenance contract. Before
adding moves to an opted-in area, the application must use the same area
lease and recheck the effective exception state immediately before physical
relocation. The catalog update after relocation is too late to serve as
that guard.

## Compare exact and similar contents

For exact grouping the catalog uses equal recorded digest and byte size to
find candidates. It only opens a candidate file when the application grants
`compare` for both exact occurrences. Before grouping it verifies the two
file identities and compares the complete byte streams. It reuses one
internal content record while preserving each file, occurrence, original
name, provenance and access decision. A name match alone never groups files.
The content group, matching candidates and internal counts never appear in
inventory or page responses. Where authorized comparison was unavailable,
the catalog keeps separate records. The operator can re-register the exact
approved occurrence to reconcile now-permitted comparisons. Grouping never
changes or deletes a file.

An authorized producer can propose an explicit pair of similar occurrences
with `suggest(actor, first, second)`. There is no similarity search or
automatic acceptance. The application must grant `read` and
`propose_similarity` for both occurrences. `proposal(actor, id)` requires
`read` and `review_similarity` for both. The human decision uses
`decide(actor, id, accept=True)` or `accept=False`, with current `read` and
`decide_similarity` rights for both. Pending, accepted and declined outcomes
survive restart. Repeating the same terminal decision returns that outcome.
A changed or unverified occurrence requires a fresh review. Acceptance
records a relationship and preserves both contents and their distinct
permissions. Neither decision changes a file.

## Recover and diagnose

Preserve the private SQLite catalog, verified archive files, transfer
journals and trusted approval records together under the application's
backup policy. Close the catalog during a file-level backup or use SQLite's
consistent backup mechanism. Reopen a restored catalog against its validated
root. Recheck permissions and verified placements before resolving old
references. If only approved placement records survive, populate an empty
catalog with `register`, keeping occurrence keys, source page references and
filing jobs unchanged. Reconcile confirmed moves to their final location
first. An empty rebuild does not restore missing similarity decisions.

The database stores approved metadata, including private paths, revision
identifiers, page mappings and decisions. No original file bytes, staged
bytes or extracts are written to SQL. Use the same [safe diagnostics](BATCHES.md#report-failures-safely)
as archive completion. A missing or hidden occurrence or proposal gives
the same unavailable response. A stale or conflicting authorized change
requires review and never replaces an existing record. A diagnostic sink
failure leaves the recent event available to separately authorized
callers through the bounded in-memory buffer.

This is a local library pilot. Installed CRAFT integration, administration of
real accounts and permissions, cross-host recovery and production backup
verification remain separate work.
