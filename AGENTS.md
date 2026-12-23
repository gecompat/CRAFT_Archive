# Working on CRAFT Archive

This repository contains a local pilot for an optional document and media module. Use synthetic data for every example and test.

## Documentation

- Write public documentation in English. German user and installation guides may follow separately. Keep translations consistent with the English instructions.
- Keep the [README](README.md) focused on the intended reader, what works today and a first useful step with an observable result. Distinguish proposals from working features. If a runnable feature is added, link to a tested setup guide and include its prerequisites. Do not promise release dates or undocumented integrations.
- Put actionable work in issues, change rationale and verification in pull requests, and durable checks with the feature. Keep approval records, internal plans and run logs out of the README. Use only material cleared for public release.
- Keep the [public project plan](docs/PLAN.md) current with supported workflows, planned work, dependencies and pending evidence.
- Verify every changed link and example. When behavior changes, update the affected instructions in the same change.

## Error reporting

For new or changed behavior, give users a clear operation, effect and safe next step. Provide authorized diagnosis with a safe category, component, operation, cause (or unknown), and an opaque reference matching the message. Keep missing and hidden objects indistinguishable to unauthorized readers. Exclude paths, secrets, content and raw exceptions. Verify partial effects and diagnostic failure. Issue a reference only when a diagnostic record is available.

## Technical work

- Process only explicitly assigned sources. Inspection, copying, moving, replacing and deleting require distinct authority. Preserve protected locations. Do not infer write permission from search access.
- Keep original identity, revision and page order intact. Check conflicts and destination integrity before publishing a new location. Stop on ambiguous matches or interrupted transfers and reconcile the actual state before retrying. Never silently overwrite or delete originals.
- Report source changes through the application's contracts. Keep reusable processing in Shared and the module independent of Knowledgebase. Protect derived previews and metadata to the same extent as their source.

## Work scope and integration

- Before starting or resuming, confirm the approved task, scope and expected evidence. Verify the origin URL, repository ID and visibility against GitHub. Query remote `main` directly and reconcile it with the intended base. Check the current branch, worktree and index. Isolate your work if changes are already in progress. Preserve other contributors' branches, staged changes and test resources.
- Use a focused `codex/` task branch and the confirmed GitHub noreply identity for public commits. Check the staged diff, metadata and destination before committing. Recheck the branch range and pull request text before publishing. With authorization, push the branch and open a draft pull request. Complete review and required checks before merging, respecting branch protection. After integration, query remote `main` directly and verify that it contains the integrated commit. Recheck the worktree and index.
- Record the result, tests, cleanup, remaining limitations and, where applicable, the integrated commit and verified remote revision. Report to the coordinator through an authorized channel using cleared material. Record technical completion, integration and formal acceptance separately.

## Platform requirements

Windows and Linux are equally required targets.

- Avoid unnecessary operating system dependencies. Isolate platform-specific functions behind portable interfaces. Design for four macOS stages in sequence. Start with browser access to an existing installation, then a native desktop client connected to an existing installation, then local installation with all modules, and finally full server operation with background services. Defer macOS implementation and testing until authorized.
- For file handling, account for differences in filename case, path syntax, permissions and locking. Include destination conflicts and interrupted copies in the design. Require evidence that retries preserve originals and never overwrite unrelated files.
- Define acceptance criteria for both targets and run the relevant tests on each. Record the evidence and results separately for each target. Justify any deviation, describe its impact and specify the follow-up. A skipped or blocked check is not a pass.

## Before submitting

For documentation changes, verify links, status and the worked example against the actual repository. Add reproducible tests for the changed behavior and the cases that must be refused. Run the [test suite](CONTRIBUTING.md#check-the-pilot). Record what ran and what could not be verified. Use synthetic examples only. Keep credentials, private paths, real documents and local settings out of commits, logs and examples.

Before a test run, assign a unique run ID and record the baseline on every host and runtime used. Track the files, environments, services and other resources created by that run. Tear down your own disposable resources after use, including on failure or interruption. Compare the final state with the baseline, and record any unresolved residue with its run ID and follow-up. After integration, remove only your own unneeded worktrees and merged task branches with the appropriate permission. Preserve shared resources and other contributors' work.
