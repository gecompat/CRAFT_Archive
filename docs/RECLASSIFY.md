# Review an archived collection under a new rule

The local pilot reviews confirmed rule-based placements supplied by the
calling application. It can move a selected synthetic file from a year
folder to a year and supplier folder. The original bytes, file identity,
object key, revision and page order survive the move.

## Try the synthetic exercise

Use Python 3.10 or later on Windows or Linux with a private temporary
directory on a local filesystem supporting hard links. From the repository
root, make the source package available and run the review and recovery tests.

PowerShell

```powershell
$env:PYTHONPATH = "src"
python -B -m unittest discover -s tests -p test_reclassify.py -v
```

Linux

```sh
PYTHONPATH=src python3 -B -m unittest discover -s tests -p test_reclassify.py -v
```

The [synthetic exercise](../tests/test_reclassify.py) reviews several years,
reports unchanged, manually placed and conflicting entries, and moves one
confirmed selection. It also checks interruption, fresh permissions and
return to the previous place. It removes its temporary files.

The [archive completion exercise](ARCHIVE.md) can hand a verified placement to this workflow. The calling application attaches trusted page and classification metadata and supplies current rights for the new request.

## Establish the scope

- Use an existing private managed root and a separate private journal directory
  with the [local storage requirements](TRANSFER.md#establish-the-boundary-first).
  Use absolute paths and existing year and supplier folders. Both archive
  paths must be on the same local filesystem. Links, reparse points, case
  aliases and ambiguous paths are refused. Each original starts with one name.
- The application must keep exclusive control of the paths and their directory
  trees from state validation through the inventory update. Serialize this
  workflow against other file operations, including across requests with
  unresolved moves. All workers share the same journal. The journal lock
  serializes relocation workers using that directory. It cannot prevent
  changes by external processes. Keep the whole root and its journal protected
  and preserve the original access restrictions when changing folders.
- Supply only explicitly assigned, confirmed inventory records as
  `Entry(key, path, revision, stamp, rule, pages, year, supplier)`. Use the
  stable object key, original whole-file digest and matching opaque stamp
  from the confirmed inventory, the applied rule version and the complete
  physical page count. Use a four-digit year and a lowercase supplier slug.
  Set `manual=True` for explicitly adjusted placements. Folder names and
  document content do not grant any authority.

## Preview and confirm

Call `preview(entries, rule, root, journal, authorize=can_review)` with
`Rule("year-and-supplier-v2", by_supplier=True)`. Rule versions identify
immutable definitions. Supply the entire assigned inventory for a collection
review or pass `selected` with specific object keys. A caller that wants to
inspect a complete collection must pass its entire confirmed inventory.
The pilot never discovers documents from disk. Saving or constructing a
rule makes no changes. The preview creates no files.

The trusted `can_review(entries, rule, root)` callback resolves permissions
for the exact inventory snapshot together and returns a `frozenset` of
permitted object keys. For each admitted entry, authorize seeing its metadata,
reading its whole revision, and checking the proposed target for a conflict.
Missing rights omit the entry before any filesystem inspection for that row.
Keep paths and results private and apply current rights to later requests.

Each row describes the current path and rule, proposed path and rule, and a
status. Unchanged rows retain their current assignment. Manual placements
require separate resolution. A conflicting or blocked row offers no move.
Missing directories, unverified originals and ambiguous spellings block the
proposal. Only a proposed row includes a `Move`.

Use `execute(move, approved_id=approved_id, authorize=can_move, integrity=is_current)`
for each expressly confirmed proposal. Store the exact approved operation and
its ID in the application's private request record before execution. The
trusted adapter admits the exact actor, entry revision, original and
destination, rule and operation ID as one decision in
`can_move(move, actions)`. It must check `inspect`, `copy`, `move` and `delete`
for every physical page, including authority to expose the new name and remove
the old name. The caller must enforce destination access restrictions and
reject any protection or permission expansion. A preview or earlier decision
gives no authority to execute or retry. A separate `is_current(move)` callback
verifies the live assignment, rule and cancellation state through execution.
Both callbacks must return exactly `True` to proceed.

## Reconcile or return

The journal records the approved relocation, the verified second name and the
final placement. The second name is a temporary hard link to the same file.
Creation cannot replace an existing entry. The old name can be removed only
after the identity and bytes at the destination have been checked. The pilot
does not fall back to copying.

Keep the exact approved move and journal after an interruption. While the
move is unresolved, block conflicting application operations on those paths
and keep the pending inventory update. Compare both names, identity,
revision and journal before retrying the same move with current admission.
If both names still exist they must refer to the same journaled file. If
only the target exists, success requires matching journal evidence. When
permission is unavailable, preserve the current names and report the case
for review. A failed action may temporarily leave two names for one file.

After a confirmed result, apply the returned `Receipt.entry` to the inventory
for the same key and revision, conditional on the prior approved entry. Save
the receipt with the operation ID and apply the update once. Update lookup
by object key so existing page references still resolve. The pilot returns
this contract. The optional [local catalog](CATALOG.md) can apply a confirmed
receipt as a separate step.

Use `preview_return(forward, receipt, current_entry, current_rule, authorize=can_review_return)`
to review a return to the original path. This requires the completed forward
record, the exact unchanged current inventory entry and a vacant original
location. The callback authorizes inspecting that receipt and both paths.
Confirm the returned move separately and use the same execution and admission
checks. A newly occupied original path or an altered revision blocks the
return.

This is a per-file workflow with no batch transaction. There is no catalog
discovery, scanner processing, cross-volume transfer, concurrent external
writer support or integration with other modules. Fault injection checks
interrupted operations and lost responses. Use on other storage and durability
across a system power loss require separate evidence.
