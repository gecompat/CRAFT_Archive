# Working on CRAFT Archive

This repository defines an optional document and media module. It currently contains documentation only. The following technical rules guide future implementation.

## Documentation

- Write public documentation in English. German user and installation guides may follow separately. Keep translations consistent with the English instructions.
- Keep the [README](README.md) focused on the intended reader, what works today and a first useful step with an observable result. Distinguish proposals from working features. If a runnable feature is added, link to a tested setup guide and include its prerequisites. Do not promise release dates or undocumented integrations.
- Put actionable work in issues, change rationale and verification in pull requests, and durable checks with the feature. Keep approval records, internal plans and run logs out of the README. Use only material cleared for public release.
- Verify every changed link and example. When behavior changes, update the affected instructions in the same change.

## Technical work

- Process only explicitly assigned sources. Inspection, copying, moving, replacing and deleting require distinct authority. Preserve protected locations. Do not infer write permission from search access.
- Keep original identity, revision and page order intact. Check conflicts and destination integrity before publishing a new location. Stop on ambiguous matches or interrupted transfers and reconcile the actual state before retrying. Never silently overwrite or delete originals.
- Report source changes through the application's contracts. Keep reusable processing in Shared and the module independent of Knowledgebase. Protect derived previews and metadata to the same extent as their source.

## Platform requirements

Windows and Linux are equally required targets.

- Avoid unnecessary operating system dependencies. Isolate platform-specific functions behind portable interfaces. Design for future macOS portability now. Full macOS implementation and testing are not yet required.
- For future file handling, account for differences in filename case, path syntax, permissions and locking. Include destination conflicts and interrupted copies in the design. Require evidence that retries preserve originals and never overwrite unrelated files.
- Define acceptance criteria for both targets and run the relevant tests on each. Record the evidence and results separately for each target. Justify any deviation, describe its impact and specify the follow-up. A skipped or blocked check is not a pass.

## Before submitting

For documentation changes, verify links, status and the worked example against the actual repository. When implementation starts, add reproducible tests for the changed behavior and the cases that must be refused. Record what ran and what could not be verified. Use synthetic examples only. Keep credentials, private paths, real documents and local settings out of commits, logs and examples.

Review the staged diff and respect branch protections. Remove your disposable test data, environments and services after use, including on failure. After integration, remove only your own unneeded worktrees and merged task branches with the appropriate permission. Preserve shared resources and other contributors' work.
