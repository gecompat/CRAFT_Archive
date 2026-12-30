# Copy one approved file

Use `craft_archive.transfer` only with synthetic files in an isolated local
exercise. A copy preserves the entire byte stream, including every page.
If only some pages are approved, decline the whole-file transfer. No
metadata extraction, page transformation, move or source cleanup is included.

For a separate authorized removal phase and a confirmed placement receipt, see the [single-file archive exercise](ARCHIVE.md).

## Share copy contract

`craft_archive.share_transfer` supplies the single-copy journal and recovery
contract for a separately qualified storage adapter. The application resolves
the approved assignment and opens its storage bindings. It builds a
`ShareCopyPlan` for one complete PDF using the observed source identity, digest
and size, then obtains the operator's confirmation of that exact plan. Supply
the independently confirmed `plan.approval` to `execute_share_copy`. Use
`confirm_share_copy` for a read-only check after a lost reply. Both methods
return the same reduced receipt when they confirm the same published object.

- Hold current request authority for the full operation. Execution requires
  source access and the specific destination publication rights. Confirmation
  requires source access and readback authority for this exact output. The
  `ShareStorage` adapter also holds and validates the bound source object,
  directories and mounts, including immediately before staging and publication.
  The hold protects verified objects through the final check or detects any
  intervening modification and refuses confirmation.
- Keep one shared journal for the destination collision domain in a separate,
  private local directory. All participating jobs addressing the same physical
  destination use the same domain and journal, including after a remount.
  Protect the directory and its ancestors against replacement and use a
  restrictive ACL on Windows.
- Qualify exclusive staging within the approved destination area, verification
  of full bytes, and an atomic no-replace move preserving the staged object's
  identity. The move removes the private staging name and makes only the one
  confirmed destination name visible. The adapter verifies its own durable
  output by identity and exact name, without enumerating the destination or
  changing the source. Identity must distinguish equal-byte replacements.
- Following an uncertain publication, retry the same plan or use read-only
  confirmation. A recorded staged object can be published by execution if the
  destination remains unoccupied. An unrecorded staging object, missing
  completed output or conflicting destination requires reconciliation. The
  transfer preserves those objects for review.

The included tests qualify the contract against disposable local files on
Windows and Linux. A Share storage adapter must separately qualify these
filesystem, permission and recovery guarantees on its supported share before
any real use.

### Optional Linux storage binding

The trusted operator supplies previously approved directories and principals to
`craft_archive.linux_share.open_linux_share`. The app supplies only the two
server-resolved PDF names for that assignment. The context yields a
`ShareStorage` adapter. Call `storage.review_source()` to obtain the exact
source object for `ShareCopyPlan`. Keep the context and the operator's
protection hold open through plan confirmation, execution or read-only
confirmation. Reopen using the same approved name and durable binding after a
process exit. An unsupported platform or a changed binding stops the operation.

- Build the approved `Protection` from trusted directory descriptors using
  `directory_identity(fd)` and the approved assignment, destination scope,
  service UID, GID and supplementary groups, and the target and parent owners.
  Preserve these durable directory identities across processes. At runtime the
  adapter reopens names without following symlinks, matches identities and pins
  the new mount's kernel-unique IDs. A changed device number is grounds for a
  separate operator review. Keep the same protected journal and collision scope.
- Choose exactly one way to check the target flags. The service needs write
  and search access without ordinary directory read permission.
  - For a service that must never receive a readable directory handle, pass
    `target_metadata_check=TargetMetadataCheck(binding, mounts, recheck)`.
    Construct it in the service process using the approved protection and
    kernel-unique mount IDs for source, target, staging and target parent, in
    that order. Share one instance per authenticated channel. Each live check
    serializes a fresh call to `recheck()`. The independent reader must hold
    the exact target in the service's mount view, verify its identity,
    casefold and directory-sync flags, and return exactly `True` only for
    the current request. Bind the channel to that service process and
    approval. Never cache a successful answer. Rebind after a restart.
  - Only a caller authorized to hold a readable directory handle may pass
    `target_metadata_fd` for the exact target in the same mount view.
    Although the adapter never lists that directory, the descriptor itself
    can allow enumeration. Keep it outside processes that lack that authority.
- Use an ext4 casefold and directory-sync target with a pre-existing, private
  directory-sync staging subdirectory on the same mount. Use trusted owners other
  than the service UID for the sticky target and its parent, and
  protect the parent against replacement by other writers. The input must be
  non-writable by the service at the directory level. Check the effective
  service UID and source mount from the final service namespace before using
  the adapter. If the service does not own the source inode, its input bind
  must be read-only or run on a noatime mount. A writable relatime or
  strictatime mount does not qualify for a foreign-owned source. The adapter
  opens the exact source read-only without atime updates, synchronizes the
  staged file and publishes with `renameat2(RENAME_NOREPLACE)`.
- The new output is private by default (service owner and mode `0400`).
  To grant read access, explicitly approve a separate `Protection.reader_gid`
  and put that group in the attested service supplementary groups. This
  yields service-owned output with exactly that group and mode `0440`.
  Attest the group's effective member identities, including Samba mappings.
  Check a nominated reader and a nonmember who can traverse the target and
  knows the exact output name. Stage ownership and mode must be exactly
  private. A setgid stage or stage access/default ACL is refused. The
  adapter rejects an output access ACL and checks owner, group and mode
  again on readback. It never sets ACLs or directory flags.
- Supply an independently authenticated and held `attest(binding, mounts)`
  operation that returns the exact approved `Protection` when it confirms the
  live mount IDs and effective permissions. It must cover external local
  writers, SMB identity mapping, privileged access, and ancestor replacement.
  In particular it must exclude other writers using the service UID and
  writers who can modify, replace or remove the published output. This module
  checks local structural prerequisites. The application or operator must
  verify the effective Samba policy and other write paths independently.
- Read-only confirmation checks one named output against the recorded identity
  and digest without flushing or rewriting it. A cold readback after a lost
  reply cannot demonstrate recovery after power loss. Actual storage durability
  and effective share protection require separate qualification before use.

`test_linux_share.py` checks platform refusal and supports an isolated Linux
test with distinct service, reader and traverser effective identities, real
descriptors and exclusive rename. That test models the casefold and directory-sync capabilities in its positive
case. Qualify those capabilities on the actual disposable backing separately.

### Linux backing with concurrent SMB writers

`test_share_backing.py` checks the filesystem's actual case behavior. The
journal serializes participating Archive jobs that fold to the same name.
It cannot serialize an SMB writer making a different spelling directly in a
case-sensitive backing directory. Linux `renameat2` with `RENAME_NOREPLACE`
rejects an exact kernel name collision. Samba's case-insensitive lookup does
not make the local backing lookup case-insensitive. Refuse a shared
publication profile unless the backing or a cooperating server enforces the
same filename equivalence for every writer.

The opt-in `tests/share_samba_probe.py` requires a fresh disposable Ubuntu
Docker container started with `--init` and with Python, Samba and `smbclient`.
Install the packages from Ubuntu
before disconnecting the container from all networks. Run
`PYTHONPATH=src python3 -B tests/share_samba_probe.py` under container root with
only loopback available. The probe creates two synthetic Samba accounts and
its own files, checks encrypted SMB3 traffic on loopback and uses Linux
directory descriptors for publication against the same backing. It checks
exact and case-variant collisions, refusal to list or touch another owner's
output, in-place writes by the same effective owner, and readback after an
Archive worker exits before recording success. Destroy the container after
the probe.

Preserve the intended output ownership and access policy even during recovery.
The sticky directory and per-user file mode in the lab protect against the
distinct second writer. A worker and an SMB account with the same effective
UID can still mutate the output in place. The held production adapter must
exclude or detect such interference until its final verified receipt. On
Linux the probe uses `fsync` on the staged file and `syncfs` on its descriptor
after the atomic rename. This tests a cold process readback after a successful
flush on the tested backing. Power-loss recovery and filesystem-specific
durability still require their own qualification.

### SMB3 publication and a canonical name domain

`tests/share_smb_name_probe.py` adds a second opt-in experiment using the
same disconnected Ubuntu container and the Ubuntu `python3-impacket`
package. Run `PYTHONPATH=src python3 -B tests/share_smb_name_probe.py`. The
two independent encrypted SMB 3.1.1 sessions request `FILE_CREATE` and use
`SET_INFO` with `ReplaceIfExists=0` on the original open handle. The server
returns the object's index for a named readback. A newly connected client
checks the same index and bytes. The probe never enumerates the destination.

The ordinary case-insensitive share allowed both concurrent case variants
of a new name. With write/search and no directory read, it rejected even an
idle no-replace rename when resolving the destination by scanning the
directory. A separate canonical share used `case sensitive = yes`,
`default case = lower`, `preserve case = no`, `short preserve case = no` and
`mangled names = no`. For the tested ASCII PDF names, uppercase-only
requests reached the lowercase backing path. Concurrent create and rename
requests with case variants had one winner, and an occupied name preserved
both the published object and the loser's private staged object.

The canonical policy only covers requests through that export. The probe
explicitly excludes SMB3 POSIX extensions and does not qualify clients using
them. A direct Linux writer or another export of the same backing directory
can still create a case variant. A distinct authorized SMB account mapped
to the worker's effective UID could also modify the same object while the
staging, rename or readback handle remained open. Keep actual writers and
effective identities within the qualified boundary through the verified
receipt. A new export on its own cannot close older write paths.

A service-only writable child directory within a destination is a separate
candidate. It needs a bound directory identity and effective protection at
its parent as well as within the child. Prove that other writers cannot
rename, remove or replace the child, create an ambiguous sibling name, or
reach the child's files through a different export or a direct filesystem
path. On a sticky Linux parent, verify the parent and child owners and the
effective SMB delete and rename policy. Also verify the intended readers can
still use the output. This would place output at a different location within
the destination and requires its own agreement and qualification.

## Establish the boundary first

- Use existing private directories on a local filesystem with stable file
  identifiers, standard file locks, atomic metadata replacement and hard links
  within the destination directory. Network shares are outside this exercise.
- Protect the source, destination, journal and their ancestor directories
  against untrusted writes, renames and link changes. Only authorized readers
  may see the destination directory, including partial files. Use restrictive
  inherited ACLs on Windows. The separate journal directory must belong to
  the operator on Linux with no group or other access.
- Supply absolute paths with no parent traversal, symbolic links or junctions.
  Start with a single regular source file, one unused destination name and
  enough free space for the copy and its metadata. All workers for a destination
  must share the same journal. Keep the journal and the caller's approved
  inventory together under access control. Treat plans and results as private.
- The trusted caller binds a live, zero-argument authorization callback to
  this exact request. It must check assignment, source revision, full-file
  read and copy rights, destination scope, current rules and the operator's
  authority. Only the literal Boolean `True` permits an action. A filename,
  document instruction or previous approval cannot substitute for this check.

Each call to `inspect_source`, `plan_copy` or `execute_copy` resolves authorization
once at entry. Later grants and revocations affect the next request. Pass a
separate zero-argument `integrity` callback for mutable assignments or
cancellation. It must keep returning exactly `True` while the same physical
assignment remains valid. The worker checks it throughout the operation,
including before publication and confirmation. Keep permission lookups out
of this callback. The [intake example](PILOT.md) binds both checks.

## Review and execute

In the calling application, obtain the three paths and callback from the
approved request. Use `inspect_source(source, authorize=can_read)` to read
the permitted source revision and its opaque file stamp together. Compare
both with `plan.revision` and `plan.source_stamp` before accepting the plan.
A replacement can have the same digest and a different file identity.
`revision_of` returns the digest alone.

```python
from craft_archive.transfer import plan_copy, execute_copy

plan = plan_copy(source, destination, journal_dir, authorize=may_copy)
```

Planning reads the current source, checks for conflicts and returns a
`CopyPlan`. Review the source and destination, byte count (`size`), SHA-256
`revision` and `operation_id`. Planning creates no files and reserves no
destination. The only proposed change to the collection is a new complete
copy. There is no automatic undo. Removing a published copy or correcting
a conflicting file requires a separate authorized operation.

After approval of that plan, use the same live policy to execute it.

```python
result = execute_copy(plan, authorize=may_copy)
```

The result contains the destination, revision, size and operation ID.
`copied` means this call published the new name. `confirmed` means the same
verified object was already published. A different file with identical
bytes is a conflict. The application must check current destination rights
again before showing the copy or recording a new location.

## Reconcile a failure

A `PermissionError` requires a fresh authorization decision. A `CopyError`
requires checking the storage and inventory. Either error can happen after
publication. Never infer that the destination is absent, repeat a write
blindly or delete another worker's lock file.

1. Pause competing work. Check the original assignment, source revision,
   destination and journal against the approved inventory. The journal
   filename is derived from the destination. Its private JSON record binds
   the operation, phase, random staging suffix and file identity. It contains
   no original bytes. Preserve the journal even after success.
2. With current permission, repeat planning with the same paths and journal.
   Compare the returned operation ID with the approved plan. Resume only
   that operation. Execution starts a new decision and acquires
   a per-destination operating system lock.
3. During `copying`, the worker checks the identified partial file against
   the source prefix before appending. During `prepared`, it verifies the
   completed staging file and publishes through an atomic hard link that
   cannot replace an existing name. If confirmation was lost, it verifies
   both names refer to that same file. During `published`, it removes only
   the verified temporary name. During `complete`, it rechecks the recorded
   identity and bytes without recopying.
4. Keep ambiguous files for authorized review. In particular, a crash between
   staging-file creation and recording its identity can leave a `reserved`
   record and an unidentified `.part` file. Never claim it based on its
   name alone. An interrupted metadata write can leave a `.tmp` in the
   journal. Normal error handling removes only its own identified scratch
   file. Preserve unexpected, altered or unidentifiable entries. Do not
   delete a missing copy's receipt to force another publication.

Authorization checks, filesystem operations and the caller's inventory are
separate operations. No cross-system transaction can recall an already
published name. The worker flushes file contents and, on POSIX, directory
entries. The interruption tests do not establish power-loss durability on
every filesystem.

## Check the behavior

Run `python -B -m unittest discover -s tests -p test_transfer.py` from the
checkout with the package available. The [synthetic tests](../tests/test_transfer.py)
exercise the journal boundaries, a competing worker, lost confirmation,
insufficient space, path conflicts, replacement and revoked permission. Record
Windows and Linux results independently, including any unavailable link
types. The tests remove their own temporary directories after each case.
