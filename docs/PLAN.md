# CRAFT Archive plan

## Current baseline

The local Python pilot reviews supplied scan metadata and separates logical letters within one synthetic input. Its [page review guide](SCANS.md) describes the assignment and authorization boundaries. The [copy exercise](PILOT.md) copies one approved original, preserves it and confirms the existing copy after a restart. The [transfer contract](TRANSFER.md) describes destination conflicts and the conditions for a safe retry. Try the [synthetic example](../README.md#try-the-pilot) to see the review and copy result.

The [local reclassification exercise](RECLASSIFY.md) reviews confirmed synthetic archive entries under a new rule, relocates selected files on a single local volume, and checks restart reconciliation and return. A calling application must supply the inventory, approval and permission decisions and record the confirmed location.

The [single-file archive exercise](ARCHIVE.md) checks source retention, confirmed removal, recovery and an explicit placement handoff for a later rule review. It uses synthetic files and a trusted caller. The [batch exercise](BATCHES.md) covers independent outputs and one verified shared-source closure. The [local catalog exercise](CATALOG.md) records placements, verifies identical contents for authorized comparisons and preserves page references through reclassification. The synthetic caller also verified access and location updates after restart. The archive review interface has been exercised with real page images and local WinRT and Tesseract workers. An installed portal and search index still need a caller that records placement updates and controls use of OCR results.

The [local batch confirmation API](CATALOG.md#confirm-a-complete-registered-batch)
records one receipt for a verified set of registered outputs and preserves the
shared original. The caller supplies the stable operation binding and current
authority for a retry.

The [optional Linux storage binding](TRANSFER.md#optional-linux-storage-binding)
can use a separate reader for target directory flags. Each deployment must
qualify its protected channel and effective filesystem permissions before use.

## Planned work and evidence

| Proposed work | Evidence needed |
| --- | --- |
| Extend synthetic coverage of file and page assignments at the intake boundary. | A grant for one letter cannot authorize copying the entire file. A replacement or corrected scan requires review of the exact approved revision. Revocation applies to the next request. |
| Extend copy and recovery checks on supported local filesystems. | Separate Windows and Linux records cover conflicting files, interruption at journal transitions, repeat confirmation and preservation of the source when a destination cannot be verified. |
| Evaluate reclassification with an installed catalog and storage controls. | Verify that portal and search references follow the confirmed local catalog update and that the caller enforces destination rights in the installed environment. |
| Connect scanner input and a supported local OCR worker. | Define trusted scanning and completion inputs, operational limits and caller safeguards for the deployed environment. The synthetic OCR exercise covers selected images and result admission. |

These items are proposals. Future integration, deployment and use with real documents require separate approval and evidence.
