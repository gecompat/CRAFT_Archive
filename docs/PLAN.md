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

## Original files and storage

Keep the original at its source when CRAFT can reliably resolve and access the correct revision under the current permissions. Search and later processing need the source reference, revision, provenance and access rules. Create a separate copy only for a configured purpose such as backup or archival. A source change or loss of access must be visible to the caller before it retries processing.

When a user transfers a file to CRAFT and no reliable external original remains available, retain the submitted revision under the applicable retention rules. This supports repeat OCR, new embeddings or chunking, reclassification, analysis of previously unprocessed content, migration and restoration. Extracted text, metadata and embeddings describe the source and cannot in general restore the submitted file.

Storage technology is a separate choice. Local files and authorized file shares remain the supported design baseline. Review future storage classes and backends against portability, rights, capacity, performance, replication and recovery. A new backend needs its own approval and evidence. Keep an archival transfer and permission to remove the source as separate decisions.

## Optional document and media integrations

Keep text extraction, OCR and media processing behind defined inputs and outputs so that a suitable provider can be replaced without changing source identity or Archive's filing and catalog rules. Prefer the smallest integration that meets the need. A library, a program invoked on demand, a worker or a service may provide a specific function. An existing document or media application can be connected when its data or workflow adds value. These providers are optional. The standalone workflow can operate without a separate full application.

For each connection, identify the systems responsible for the original, metadata, revisions and access rules. Keep a stable reference and provenance for an original that remains in another system. Apply the [original files and storage rules](#original-files-and-storage) when a user transfers the original to CRAFT. Derived text, previews and metadata inherit the applicable source restrictions. Give a provider only the inputs it is authorized to receive.

Authorize reads and writes independently in each direction and honor the permissions of the system that owns the affected data. A provider may read an approved scan to extract text when processing and transfer are permitted. It needs separate authorization to write the result back to a source application. Filing, replacement or removal of an original remains subject to its own approval and verification.

Before choosing an integration, check its interfaces, compatibility, license terms, operating costs and failure behavior. Verify that retries preserve the original, respect current rights and avoid duplicate records or repeated writes. This section describes design requirements for future integrations.

## Book preview

The [read-only adapter](BOOK_PREVIEW.md) supports a trusted classifier and a revision-bound inventory. Live portal rollout, end-to-end rights verification on the target and future transfer approvals remain separate work.
