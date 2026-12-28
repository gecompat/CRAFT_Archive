# Review synthetic scans

Use `craft_archive.scans` to propose a reading order and separate letters in memory. The caller supplies synthetic metadata only. This module never opens an original, runs a scanner, recognizes text, approves a transfer or stores a preview.

## Trust boundary

Keep the entire `ScanBatch` with the trusted operator. Its proposed order, issues and internal history span all letters. Check administrative authority before calling `assign` or `undo`. Give readers only the selected result of `view`. Keep `origins` for separately authorized provenance reviews. Do not send the batch, physical identifiers, paths, or input file to a reader.

Pass the [local SQL authority](PILOT.md#one-decision-per-request) as `authorize`. Call `rights.set_letter(actor, batch, letter, revision, action, pages)` with all permitted logical page numbers starting at one. A partial grant cannot open a letter. The authority binds each grant to the batch's unique identity, actor, letter, immutable revision and action. For isolated tests a callback can implement the same contract with its own batch identity. Reusing the same letter name and revision in another batch must never reuse a grant. A new batch needs a fresh identity, including after a process restart. Derive the actor from the live session. Grant only on an explicit `True` response. A lookup failure, stale revision or denial yields the same `PermissionError`.

## Read a proposal

- Supply ordered lists of immutable `Page` observations to `ScanBatch(fronts, backs, authorize=callback)`. Supply opaque synthetic identifiers for `source` and `revision`, the physical page `number` starting at one and a nonnegative integer `first_seen` from the original intake. Never put filenames or document text in these fields.
- Input IDs count observed pages from one, first the fronts and then the backs in the order received. Use `None` to mark a known missing side. An empty back pass means single-sided input. Otherwise the proposal reverses the second pass before interleaving. Set `reverse_backs=False` for an already ordered back pass.
- Inspect `order` for proposed IDs and gaps. With fronts 1, 3, 5 and backs 6, 4, 2, the proposed input IDs are 1, 6, 2, 5, 3, 4. These refer to physical pages 1 through 6 in reading order.
- Each entry in `issues` gives a reason and a one-based position in the proposal. Missing sides, physical gaps, repeated observations, conflicting source revisions and repeated fingerprints require review. Optional ascending scanner sequence numbers serve as hints within a pass. A discontinuity signals uncertainty. A shorter pass alone cannot identify where a page was lost. Mark known gaps explicitly.
- The caller supplies orientation and quality hints. A nonzero clockwise rotation, blank side, foreign sheet or uncertain recognition also requires review. A blank side is still an observed page. Scanner hints and document contents cannot authorize an assignment.

## Compare physical sheet counts

Pass `sheet_evidence=SheetEvidence(...)` to `ScanBatch` to review sheets before
closing the batch. Supply the optional positive integer `order_sheets` from the
scan order and `separator_sheets` from separator information already verified
for that same batch. The caller must validate the association and any rules
or rights independently. Set `multiple_feed=True` when the scanner reports a
potential multiple feed for this batch. If the order establishes the capture
mode, set `duplex=True` or `duplex=False` so that a wholly missing back pass or
a pass contrary to the order remains open for review. With `duplex=None` the
review uses the observed passes.

Set `separator_pages` to a tuple of the observed input IDs confirmed to belong
to pure separator sheets. In duplex mode, include both IDs of the paired sheet,
even for a blank back. The two sides of a document sheet count once. An observed
blank back remains part of its sheet. Use an explicit missing-side marker when
the position is known and keep the original observations.

Read `scan.sheet_review` in the same private operator boundary as `order` and
`issues`. It returns both expectations, the observed document sheet count when
the proposal supports one, and pairs of issue code and one-based proposal
position. An issue without a supported position uses `None`. This includes a
count mismatch (`below_expectation` or `above_expectation`), conflicting counts
(`conflicting_expectations`), an unmatched or missing back pass
(`unbalanced_passes`), an unexpected back pass (`capture_mode_conflict`) and a
batch-level `multiple_feed` report. A marked separator side paired with an
unmarked side has `separator_pair_conflict`. Duplicates, sequence discontinuities
and other ambiguous observations can also prevent a usable count. The proposal's
position marks the relevant observation or an explicitly marked gap.

The reported count describes the scan proposal. Even a matching count with no
issues does not establish that it captured every physical document sheet.
Use a fresh review with the retained original passes when verified evidence
changes. Bind any subsequent archival approvals to that review's new layout.
The sheet review does not decode codes, detect a physical multi-feed itself
or change the original order or page assignments. Without supplied sheet
evidence, `sheet_review` is `None` and the existing page review applies.

## Correct a group

`assign(letters, *, rotations=None, exclude=(), resolved=False)` accepts a complete mapping of opaque letter IDs to ordered input ID lists. Use keyword arguments for rotations, exclusions and resolution. Include every observation exactly once, either in one letter or in the exclusion list. Repeated copies of the same physical page or competing revisions of one source cannot both be assigned. Keep unresolved material at intake. Set `resolved=True` only after an operator has reviewed every warning and exclusion. This decision never fills gaps or deletes an original.

Use `pending` to defer unresolved observations explicitly when reviewing a batch for partial archival. A pending observation is distinct from a deliberate exclusion. See the [batch exercise](BATCHES.md) for whole-source closure requirements.

Reorder the lists, split a group or move a page between letters by submitting a new complete partition. Supply absolute clockwise corrections of 0, 90, 180 or 270 degrees by input ID. Omitted corrections retain their previous value. `undo()` restores the preceding partition and orientation. Both operations return a fresh batch revision. Original observations, exclusions and earlier assignments remain in memory. This pilot provides no persistent history.

## Reader and processing checks

Call `view(actor, letter, revision, action)` for `preview`, `search` or `ocr`. The result contains only logical page numbers starting at one and current rotations. One permission decision fixes the original positions and orientation through the end of the request. A concurrent correction leaves that response on the earlier version. Never cache or publish it as the corrected view. Refreshing a preview, following a cached hit or requesting origins starts a new decision. An old revision cannot be reopened. Previously delivered information cannot be recalled.

An OCR view starts one pending request per actor, letter and revision. Serialize work for each such key. Call `complete_ocr(actor, letter, revision)` when processing finishes. Completion makes a fresh decision and verifies the assignment is still current before accepting a result. An attempted completion consumes the request even if rights have been revoked. A later retry needs a new authorized request. Corrections and undo discard all pending requests. Completion accepts no text and never changes page assignments.

## OCR worker boundary

The calling application renders only the authorized pages in logical order and applies their reviewed rotations. It can submit those images to a local OCR worker and associate the result with the exact pending request. It must discard the result on cancellation, changed page assignment, source revision or lost authorization. A retry requires a fresh authorized request.

Synthetic integration exercises used WinRT on Windows and Tesseract with German language data on Ubuntu. They checked image selection and orientation, result delivery and refusal after changes or worker failure. Archive supplies no OCR engine. Recording recognized text or exposing it through a search index or portal requires a separate integration and rights decision.

Run the synthetic checks from the repository root with Python 3.10 or later using [the test setup](../CONTRIBUTING.md#check-the-pilot). Select the file with `python -B -m unittest discover -s tests -p test_scans.py` after adding `src` to the Python import path. Repeat with `test_permissions.py` for concurrent changes, cancellation, delayed completions and shared-file isolation.
