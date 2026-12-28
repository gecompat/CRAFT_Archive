"""Exercise the Linux adapter against an actual casefold ext4 guest and SMB peer."""

from contextlib import contextmanager
import ctypes
import errno
import grp
import os
from pathlib import Path
import pwd
import socket
import stat
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch

from craft_archive.linux_share import Protection, directory_identity, open_linux_share
from craft_archive.share_transfer import ShareCopyPlan, confirm_share_copy, execute_share_copy

from share_samba_probe import command, prepare, refuses, require, samba, service, smb, synthetic_account
from share_smb_name_probe import COLLISION, MUTATE, OTHER, assert_no_directory_list, denied, nt_errors, session
from test_share_transfer import PDF, identity, key


def inventory():
    deadline = monotonic() + 3
    while True:
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            pass
        processes = 0
        for path in Path("/proc").glob("[0-9]*/comm"):
            try:
                processes += path.read_text().startswith(("smbd", "smbclient", "samba-dcerpcd"))
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                pass
        if not processes or monotonic() > deadline:
            break
        sleep(0.05)
    names = {"archiveprobe", "archivepeer"}
    accounts = sum(user.pw_name in names for user in pwd.getpwall())
    groups = sum(group.gr_name in names for group in grp.getgrall())
    fixtures = sum(any(Path(path).iterdir()) for path in ("/casefold/trial", "/tmp/share-journals"))
    with socket.socket() as check:
        port = int(check.connect_ex(("127.0.0.1", 1445)) == 0)
    print(f"Guest inventory: fixtures={fixtures} accounts={accounts} groups={groups} SMB_processes={processes} ports={port}",
          flush=True)
    require((fixtures, accounts, groups, processes, port) == (0, 0, 0, 0, 0), "Unexpected guest inventory.")


def directory_id(path):
    fd = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return directory_identity(fd)
    finally:
        os.close(fd)


def source_observation(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NOATIME), "rb") as stream:
        info = os.fstat(stream.fileno())
        return (identity(path), info.st_atime_ns, info.st_mtime_ns, info.st_ctime_ns, stream.read())


class Binding:
    """Synthetic operator approval for a known export and separate writer."""

    def __init__(self, source, target, stage, craft, smbd_writer):
        self.source, self.target, self.stage = source, target, stage
        self.record = Protection(key("synthetic QEMU approval"), key(target.name),
                                 *(directory_id(path) for path in (source, target, stage, target.parent)),
                                 craft.pw_uid, craft.pw_gid, (), target.stat().st_uid, target.parent.stat().st_uid)
        self.smbd_writer = smbd_writer
        self.mounts = None
        self.rejected = False

    def attest(self, record, mounts):
        if record != self.record or self.smbd_writer == self.record.uid:
            self.rejected = True
            return None
        if self.mounts is None:
            self.mounts = mounts
        return self.record if mounts == self.mounts else None

    @contextmanager
    def open(self, metadata, destination):
        with open_linux_share(self.source, self.target, self.stage, target_metadata_fd=metadata, binding=self.record,
                              source_name="original.pdf", destination_name=destination, attest=self.attest) as storage:
            plan = ShareCopyPlan(self.record.assignment, self.record.destination_scope, "original.pdf", destination,
                                 storage.review_source())
            yield storage, plan


def stage_for(target, stage, craft):
    target.chmod(0o1733)
    os.chown(stage, craft.pw_uid, craft.pw_gid)
    stage.chmod(0o700)
    command(["chattr", "+D", str(target), str(stage)], "Cannot set real directory synchronization.")


def execute(storage, plan, journal):
    return execute_share_copy(plan, plan.approval, journal, storage, held=lambda: True)


def confirm(storage, plan, journal):
    return confirm_share_copy(plan, plan.approval, journal, storage, held=lambda: True)


def cross_route_collision(binding, metadata, journal, peer):
    with binding.open(metadata, "case-race.pdf") as (storage, plan):
        native_publish = storage.publish
        errors = []

        def publish_after_peer(*args, **kwargs):
            handle = peer.create("CASE-RACE.PDF")
            try:
                peer.write(handle, OTHER)
            finally:
                peer.close(handle)
            try:
                native_publish(*args, **kwargs)
            except OSError as error:
                errors.append(error.errno)
                raise

        # Schedule the real SMB create after the journal's last vacant-name check.
        # The adapter's own descriptor checks and renameat2 still run unchanged.
        with patch.object(storage, "publish", publish_after_peer):
            refuses(lambda: execute(storage, plan, journal))
        require(errors == [errno.EEXIST], "The actual kernel rename did not reject the SMB case alias.")
        refuses(lambda: confirm(storage, plan, journal))


def cold_readback(binding, metadata, journal):
    chosen = "cold.pdf"
    child = os.fork()
    if child == 0:
        try:
            with binding.open(metadata, chosen) as (storage, plan):
                native_publish = storage.publish

                def publish_then_exit(*args, **kwargs):
                    native_publish(*args, **kwargs)
                    os._exit(73)

                with patch.object(storage, "publish", publish_then_exit):
                    execute(storage, plan, journal)
        finally:
            os._exit(74)
    _, status = os.waitpid(child, 0)
    require(os.waitstatus_to_exitcode(status) == 73, "Child did not exit after the actual rename and before receipt.")
    before = (binding.target / chosen).stat()
    with binding.open(metadata, chosen) as (fresh, plan):
        with patch.object(fresh, "publish", side_effect=AssertionError("Retry attempted a second publication.")):
            receipt = confirm(fresh, plan, journal)
            require(receipt == execute(fresh, plan, journal), "Cold confirmation changed the published receipt.")
    after = (binding.target / chosen).stat()
    require((before.st_ino, before.st_mtime_ns, before.st_ctime_ns) == (after.st_ino, after.st_mtime_ns, after.st_ctime_ns)
            and stat.S_IMODE(after.st_mode) == 0o400, "Cold recovery changed the private output.")


def reject_equal_uid(root, source, craft, peer, password):
    target = root / "unqualified"
    with session("sameid", (peer.pw_name, password)) as external:
        assert_no_directory_list(external)
        handle = external.create("OWNER-WITNESS.PDF")
        try:
            external.write(handle, OTHER)
        finally:
            external.close(handle)
    mapped_uid = (target / "owner-witness.pdf").stat().st_uid
    require(peer.pw_uid != craft.pw_uid and mapped_uid == craft.pw_uid, "Same-UID negative was not observed.")
    binding = Binding(source, target, target / ".staging", craft, mapped_uid)
    metadata = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with service(craft):
            def open_unqualified():
                with binding.open(metadata, "refused.pdf"):
                    raise AssertionError("Same effective writer received a storage binding.")

            refuses(open_unqualified)
            require(binding.rejected and not (target / "refused.pdf").exists(),
                    "Same-UID denial did not come from the operator binding.")
    finally:
        os.close(metadata)


def trial(root, journal):
    config = prepare(root)
    unqualified = root / "unqualified"
    unqualified.mkdir()
    unsafe_stage = unqualified / ".staging"
    unsafe_stage.mkdir()
    with config.open("a", encoding="ascii") as output:
        output.write(f"\n[sameid]\n    path = {unqualified}\n    read only = no\n    case sensitive = no\n"
                     "    create mask = 0600\n    force create mode = 0600\n    force user = archiveprobe\n")
    source, target, stage = (root / path for path in ("in", "out", "out/.staging"))
    origin = source / "original.pdf"
    with synthetic_account("archiveprobe", config) as (craft, _), synthetic_account("archivepeer", config) as (peer, password):
        os.chown(origin, craft.pw_uid, craft.pw_gid)
        origin.chmod(0o400)
        os.chown(journal, craft.pw_uid, craft.pw_gid)
        stage_for(target, stage, craft)
        stage_for(unqualified, unsafe_stage, craft)
        before = source_observation(origin)
        allowed = Binding(source, target, stage, craft, peer.pw_uid)
        metadata = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with samba(config), session("scratch", (peer.pw_name, password)) as external:
                assert_no_directory_list(external)
                with service(craft):
                    require(not os.access(target, os.R_OK, effective_ids=True), "The service has target-list permission.")
                    cross_route_collision(allowed, metadata, journal, external)
                    cold_readback(allowed, metadata, journal)
                    denied(lambda: external.create("COLD.PDF"), (COLLISION, nt_errors.STATUS_ACCESS_DENIED))
                    denied(lambda: external.open("COLD.PDF"), (nt_errors.STATUS_ACCESS_DENIED,))
                    denied(lambda: external.open("COLD.PDF", access=MUTATE), (nt_errors.STATUS_ACCESS_DENIED,))
                smb(root, peer.pw_name, password, "del COLD.PDF", success=False)
                smb(root, peer.pw_name, password, "rename cold.pdf moved.pdf", success=False)
                reject_equal_uid(root, source, craft, peer, password)
        finally:
            os.close(metadata)
        require(identity(target / "case-race.pdf") == identity(target / "CASE-RACE.PDF")
                and (target / "case-race.pdf").read_bytes() == OTHER, "Foreign SMB object changed or split into aliases.")
        require(identity(target / "cold.pdf") == identity(target / "COLD.PDF")
                and (target / "cold.pdf").read_bytes() == PDF, "Recovered object changed or split into aliases.")
        require(source_observation(origin) == before, "The synthetic source changed.")
    print("Adapter evidence: Casefold and DIRSYNC; no listing; live SMB/Linux collision in both orders; exact cold receipt",
          flush=True)
    print("Object evidence: different UID cannot read, write, delete or rename; same UID operator binding denied; source preserved",
          flush=True)


def main():
    require(os.geteuid() == 0 and socket.if_nameindex() == [(1, "lo")]
            and "archive_share_qemu=1" in Path("/proc/cmdline").read_text().split(),
            "Use only the dedicated offline guest.")
    require(ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) == 0, "No scoped child reaper.")
    inventory()
    with TemporaryDirectory(dir="/casefold/trial", prefix="adapter-") as root, \
            TemporaryDirectory(dir="/tmp/share-journals", prefix="adapter-") as journal:
        trial(Path(root), Path(journal))
    inventory()


if __name__ == "__main__":
    main()
