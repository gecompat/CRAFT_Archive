# CRAFT Archive plan

## Current baseline

The local Python pilot reviews supplied scan metadata and separates logical letters within one synthetic input. Its [page review guide](SCANS.md) describes the assignment and authorization boundaries. The [copy exercise](PILOT.md) copies one approved original, preserves it and confirms the existing copy after a restart. The [transfer contract](TRANSFER.md) describes destination conflicts and the conditions for a safe retry. Try the [synthetic example](../README.md#try-the-pilot) to see the review and copy result.

The [local reclassification exercise](RECLASSIFY.md) reviews confirmed synthetic archive entries under a new rule, relocates selected files on a single local volume, and checks restart reconciliation and return. A calling application must supply the inventory, approval and permission decisions and record the confirmed location.

The [single-file archive exercise](ARCHIVE.md) checks source retention, confirmed removal, recovery and an explicit placement handoff for a later rule review. It uses synthetic files and a trusted caller. The [batch exercise](BATCHES.md) covers independent outputs and one verified shared-source closure. The [local catalog exercise](CATALOG.md) records placements, verifies identical contents for authorized comparisons and preserves page references through reclassification. Installed catalog and storage integration need separate evidence.

## Planned work and evidence

| Proposed work | Evidence needed |
| --- | --- |
| Extend synthetic coverage of file and page assignments at the intake boundary. | A grant for one letter cannot authorize copying the entire file. A replacement or corrected scan requires review of the exact approved revision. Revocation applies to the next request. |
| Extend copy and recovery checks on supported local filesystems. | Separate Windows and Linux records cover conflicting files, interruption at journal transitions, repeat confirmation and preservation of the source when a destination cannot be verified. |
| Evaluate reclassification with an installed catalog and storage controls. | Show that a confirmed location update is applied once after interruption, references still resolve, and destination rights stay within scope. The synthetic local pilot does not establish this evidence. |
| Specify the boundary for future scanner input and OCR. | A reviewed contract identifies who supplies trusted completion and page metadata, when a result must be withheld and what synthetic tests would support a later integration. |

These items are proposals. Future integration, deployment and use with real documents require separate approval and evidence.
