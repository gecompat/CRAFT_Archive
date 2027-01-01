# CRAFT Archive

CRAFT Archive helps people who receive scanned correspondence review which pages belong together and file documents in the right place. The standalone Python pilot lets operators and developers try that workflow with fictional documents before connecting it to a real collection.

Archive is the optional filing module in [CRAFT Universe](https://github.com/gecompat/CRAFT#readme). CRAFT provides search, source references and access checks. Archive handles decisions about page grouping and placement. The local catalog registers confirmed placements. After a caller verifies and records a move or a separately approved return, the same page reference resolves at the new location, including after restart. The caller supplies current rights and must connect catalog updates to any installed CRAFT search index or portal.

## What the pilot checks

Imagine scanning two letters in one batch. The operator checks the page order and corrects the boundary between the letters using supplied page metadata. A reader approved for one letter sees only its pages. Copying the physical scan requires separate approval covering every page in both letters. [Page review guide](docs/SCANS.md)

| Task | What happens in the pilot |
| --- | --- |
| Reconcile a watched input | The caller supplies one confirmed assignment. A private journal lets a new process recover the same acknowledgement after a missed event or lost response. [Watched inputs](docs/PILOT.md#acknowledge-a-watched-input-after-restart) |
| Copy an incoming scan | The caller supplies the approved whole file, expected revision and destination. The pilot refuses incomplete input or conflicting destinations, verifies the copy and leaves the original in place. [Copy exercise](docs/PILOT.md) |
| Archive reviewed letters from one shared scan | Store approved letters while other pages await review. Keep the shared input until every required placement and removal condition is verified. [Batch exercise](docs/BATCHES.md) |
| Archive one approved file | Verify the stored output before separately authorizing removal. Keep the source on request or when safe removal cannot be confirmed. [Single-file archive exercise](docs/ARCHIVE.md) |
| Review an existing archive under a new rule | Preview how confirmed items in year folders would be placed in year and supplier folders. The preview shows unchanged placements, manual decisions and conflicts. The operator chooses which proposed moves to confirm. [Reclassification exercise](docs/RECLASSIFY.md) |
| Keep a stable document reference | Register confirmed placements in a local catalog. Each occurrence keeps its own name, page references and access checks even when it shares identical content with another file. [Catalog exercise](docs/CATALOG.md) |
| Recover or return a moved file | On one local volume with exclusive control of the managed paths, the pilot checks its journal after interruption. A return to the previous place requires separate approval and a vacant destination. The move preserves file identity, revision and page order. [Recovery and return](docs/RECLASSIFY.md#reconcile-or-return) |

Use synthetic data only. The pilot uses supplied page metadata. Synthetic integration exercises passed selected page images to a local WinRT or Tesseract worker and checked whether its results could be returned under current rights. Archive supplies the review and completion checks. The caller provides the OCR engine and decides how approved results are used. [OCR boundary](docs/SCANS.md#ocr-worker-boundary)

## Try the pilot

Use Python 3.10 or later on Windows or Linux with a private temporary directory on a local filesystem that supports hard links. From the repository root, enter the source directory and run the [synthetic example](docs/PILOT.md).

```sh
cd src
python -B -m craft_archive.demo
```

Use `python3` if that is the Python command on your system. The example creates temporary fictional inputs and cleans them up. Its JSON report shows two letters, two visible pages, a completed copy, confirmation on retry and preservation of the original.

```json
{"copy": "copied", "letters": 2, "original_preserved": true, "retry": "confirmed", "visible_pages": 2}
```

The example uses Python's built-in SQLite support in memory. It needs no separate database service, scanner or Knowledgebase installation.

To follow a page reference through a confirmed move and return, run the [catalog exercise](docs/CATALOG.md#try-the-synthetic-exercise) from the repository root. It also checks that separate readers see only their own occurrences.

## Help shape the module

Describe a fictional filing decision with the expected destination and one case where the operation must stop. Keep personal scans, actual folder names and file listings private.

[Project plan](docs/PLAN.md) · [Contribute](CONTRIBUTING.md) · [Report a security concern](SECURITY.md) · [Apache 2.0 license](LICENSE)

The [read-only book preview](docs/BOOK_PREVIEW.md) accepts an operator-supplied V4 classifier and returns relative topic suggestions without a transfer action.
