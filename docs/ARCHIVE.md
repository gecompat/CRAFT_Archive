# Complete an approved archive for one file

The local pilot can store one explicitly assigned file and verify its
placement. An archive request normally removes the source after confirmed
storage and a separate removal decision. An application can request source
retention. The [copy exercise](PILOT.md) still uses an explicit copy, which
always keeps the source.

## Try the synthetic exercise

Use Python 3.10 or later on Windows or Linux with a private temporary directory
on a local filesystem supporting hard links. Run this from the repository root.

PowerShell

```powershell
$env:PYTHONPATH = "src"
python -B -m unittest discover -s tests -p test_archive.py -v
```

Linux

```sh
PYTHONPATH=src python3 -B -m unittest discover -s tests -p test_archive.py -v
```

The [exercise](../tests/test_archive.py) verifies a corrected archive, keeps
protected and shared originals, and checks restart reconciliation. It also
passes one confirmed placement to a separately approved [rule review](RECLASSIFY.md).
All exercise files are temporary and synthetic.

## Assign and approve the review

Follow the [intake contract](PILOT.md#what-the-calling-application-must-supply) and the
[local storage requirements](TRANSFER.md#establish-the-boundary-first).
Provide an `Assignment` with `action="archive"`, exactly one target and the
confirmed revision of the complete original. An assignment without a
transfer action still defaults to inspection. Set `keep_source=True` to
explicitly retain the input.

For a corrected scan, the trusted producer must verify completeness, page
order, orientation and readability against the reviewed original. Set
`corrected_revision` to the approved output's SHA-256 digest and pass the
exact output bytes as `corrected` to `prepare`. The output is held in memory.
Its byte verification cannot establish visual quality. When correction is
required, the application must withhold approval for the uncorrected version.
This workflow accepts one complete output for one source.

Register the full physical page count. Use `observe` and `prepare` to obtain
the private preview. Confirm the original identity, target, original and
output revisions, and `preview.retention_reason` before calling
`execute(actor, preview)`. A retention reason restricts that preview to a
copy even if rights are later granted. To reconsider removal after a
restricted preview, obtain and approve a fresh preview for the unchanged
assignment. The existing verified destination can be reused.

The trusted `authorize(actor, assignment, actions)` callback binds the
whole-file decision to the exact assignment and destination. Storing the
file requires `inspect` and `copy` for every page. When removal is intended,
require all of `inspect`, `copy`, `move` and `delete` for every page at review,
at execution start and immediately before removal. A pure copy or explicit
retention needs no removal grant.

For removal the caller supplies `removal_scope(actor, assignment, plan)` to
`Intake`. Return a `RemovalScope` with current facts for this plan. Only
`exclusive=True, protected=False, shared=False, needed=False` permits removal
when the distinct rights are also granted. Exclusive control must cover both
paths and their parent trees through the operation, including against external
writers and competing workflows. The caller must enforce source and target
access restrictions. The pilot cannot discover protected or shared originals
from file bytes. Keep shared scan inputs. The local pilot has no group
completion proof for outstanding pages or outputs in a shared scan.

## Read the result and reconcile

| Status | Meaning |
| --- | --- |
| `archived` | Confirmed placement and a durable record of removing the verified source. |
| `retained` | Confirmed placement and unchanged source, with a reason such as requested retention, protection, missing removal rights or a refused source unlink. |
| `review` | The state requires reconciliation. No placement is returned for automatic recording. |

Admission failure can raise `PermissionError` before the operation starts.
A rejected archive or a storage interruption can leave a fully published
copy. Stop and compare the actual source, destination and private journal.
An unrelated destination, even with identical bytes, never authorizes
source removal. A missing source alone cannot establish successful removal.
If interruption happened after unlink and before the completion record was
stored, the pilot leaves a review case.

For restart recovery, the application records the exact approved preview
server-side before executing it. Keep the approved plan, its
`approval_id`, and the journal under the same protections as the source.
Provide `approved_archive(actor, approval_id)` to `Intake`. The callback
loads only an authentic approved preview that the actor may resume from
that protected store. Return no preview for a missing or unauthorized
approval. Never deserialize a client-supplied preview as approval.
`resume_archive(actor, approval_id)` loads the record and checks the current
assignment and rights again. With unchanged state it reuses the already
verified destination, or confirms a completed removal from its receipt.
After a review result preserve the journal and resolve the discrepancy
before another action.

For a read-only handoff of an explicitly retained source, use
`with intake.confirmed_archive(actor, approval_id) as (result, recheck):`.
The original approval, current inspection and copy rights, and the complete
journal must still match. The context holds the existing transfer lock and
verifies both file identities and revisions. The trusted caller holds its
own approval and authority through the handoff and calls `recheck()` before
committing the dependent operation. Keep the result private. This reader
leaves unfinished transfers for a separately authorized reconciliation.

A confirmed result returns `placement` with the stable key, applied rule,
current path, stored revision and file stamp. Keep it private.
`placement.as_entry(pages=2, year="2025", supplier="vendor-a")` attaches
trusted catalog metadata for a separate rule review. The application must
register the exact approved placement once, check access for the new
request and separately approve any proposed move and return. A receipt
confers no ARC-23 permissions. This pilot does not update an external
catalog or coordinate other modules.

See [batch completion](BATCHES.md) for reviewed outputs from a shared scan.

Single-file outcomes include safe notices on retention and review. For a
recent notice reference, an authorized caller can use `read_diagnostic` under
a separately configured diagnostic grant. See [safe error reporting](BATCHES.md#report-failures-safely).

Use only synthetic files here. A real collection, network shares, recovery from system power loss and a
production storage or backup policy require separate evidence.
