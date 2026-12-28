"""Exercise SMB3 CREATE and no-replace SET_INFO from two independent sessions."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier

from impacket import nt_errors, smb3structs as smb
from impacket.smb3 import SessionError
from impacket.smbconnection import SMBConnection

from share_samba_probe import prepare, require, require_disposable_container, samba, service, synthetic_account
from test_share_transfer import PDF, identity


OTHER = PDF.replace(b"612 792", b"612 793")
READ = smb.FILE_READ_DATA | smb.FILE_READ_ATTRIBUTES
MUTATE = READ | smb.FILE_WRITE_DATA | smb.DELETE
COLLISION = nt_errors.STATUS_OBJECT_NAME_COLLISION
RENAME_REJECTIONS = (COLLISION, nt_errors.STATUS_ACCESS_DENIED, nt_errors.STATUS_SHARING_VIOLATION)
CANONICAL = ("case sensitive = yes\n    default case = lower\n    preserve case = no\n"
             "    short preserve case = no\n    mangled names = no")


class Session:
    def __init__(self, client, tree):
        self.client, self.tree = client, tree

    def open(self, name, *, access=READ, disposition=smb.FILE_OPEN, options=smb.FILE_NON_DIRECTORY_FILE):
        return self.client.create(self.tree, name, access, 0, options, disposition, smb.FILE_ATTRIBUTE_NORMAL)

    def close(self, handle):
        self.client.close(self.tree, handle)

    def identity(self, handle):
        raw = self.client.queryInfo(self.tree, handle, fileInfoClass=smb.SMB2_FILE_INTERNAL_INFO)
        index = smb.FILE_INTERNAL_INFORMATION(raw)["IndexNumber"]
        require(index != 0, "Server did not return an object index.")
        return index

    def inspect(self, handle):
        raw = self.client.queryInfo(self.tree, handle, fileInfoClass=smb.SMB2_FILE_STANDARD_INFO)
        size = smb.FILE_STANDARD_INFORMATION(raw)["EndOfFile"]
        require(size == len(PDF), "The exact output has a different length.")
        return self.identity(handle), self.client.read(self.tree, handle, bytesToRead=size)

    def write(self, handle, contents):
        require(self.client.write(self.tree, handle, contents, bytesToWrite=len(contents)) == len(contents),
                "Short SMB write.")
        require(self.client.flush(self.tree, handle) is True, "SMB flush was not acknowledged.")

    def rename(self, handle, target):
        wire = target.encode("utf-16le")
        command = smb.FILE_RENAME_INFORMATION_TYPE_2()
        command["ReplaceIfExists"] = 0
        command["RootDirectory"] = b"\x00" * 8
        command["FileNameLength"] = len(wire)
        command["FileName"] = wire
        self.client.setInfo(self.tree, handle, command, fileInfoClass=smb.SMB2_FILE_RENAME_INFO)

    def create(self, name):
        return self.open(name, access=MUTATE, disposition=smb.FILE_CREATE)


@contextmanager
def session(share, account):
    name, password = account
    client = SMBConnection("127.0.0.1", "127.0.0.1", sess_port=1445, timeout=5,
                           preferredDialect=smb.SMB2_DIALECT_311)
    try:
        client.login(name, password.decode("ascii"))
        tree = client.connectTree(share)
        wire = client.getSMBServer()
        require(wire.getDialect() == smb.SMB2_DIALECT_311 and
                (wire._Session["EncryptData"] or wire._Session["TreeConnectTable"][tree]["EncryptData"]),
                "A session did not negotiate encrypted SMB 3.1.1.")
        yield Session(wire, tree)
    finally:
        client.close()


def denied(operation, allowed):
    try:
        operation()
    except SessionError as error:
        require(error.get_error_code() in allowed, "Unexpected SMB rejection class.")
        return
    raise RuntimeError("An SMB operation succeeded unexpectedly.")


def assert_no_directory_list(peer):
    denied(lambda: peer.open("", access=smb.FILE_LIST_DIRECTORY, options=smb.FILE_DIRECTORY_FILE),
           (nt_errors.STATUS_ACCESS_DENIED,))


def contest(backing, clients, pool, name, uppercase, mode):
    barrier = Barrier(2, timeout=8)
    targets = name, name.upper() if uppercase else name

    def competing_action(number):
        peer, destination = clients[number], targets[number]
        contents = (PDF, OTHER)[number]
        handle = None
        try:
            if mode == "rename":
                handle = peer.create(f".stage-{number}\\{name}")
                peer.write(handle, contents)
                before, staged = peer.inspect(handle)
                require(staged == contents, "Staged bytes changed.")
            barrier.wait()
            try:
                if mode == "rename":
                    peer.rename(handle, destination)
                else:
                    handle = peer.create(destination)
            except SessionError as error:
                allowed = RENAME_REJECTIONS if mode == "rename" else (COLLISION,)
                require(error.get_error_code() in allowed, "Race returned an unexpected SMB rejection.")
                if mode == "rename":
                    require(peer.inspect(handle) == (before, contents), "The failed rename changed the staged object.")
                return None
            if mode == "create":
                peer.write(handle, contents)
            result = peer.inspect(handle)
            require(result[1] == contents and (mode != "rename" or result[0] == before),
                    "The winning handle no longer attests the same object and bytes.")
            return result[0]
        finally:
            if handle is not None:
                peer.close(handle)

    jobs = [pool.submit(competing_action, number) for number in range(2)]
    winners = [job.result(timeout=12) for job in jobs]
    winning_roles = [number for number, result in enumerate(winners) if result is not None]
    require(bool(winning_roles), "Both SMB writers lost an unused name.")
    for role in winning_roles:
        handle = clients[role].open(targets[role])
        try:
            require(clients[role].inspect(handle) == (winners[role], (PDF, OTHER)[role]),
                    "Named readback did not match the winning handle.")
        finally:
            clients[role].close(handle)
    if len(winning_roles) == 2:
        require(uppercase and identity(backing / name) != identity(backing / name.upper()),
                "Two successful operations did not represent separate case-variant objects.")
    return len(winning_roles)


def counters(root, share, accounts, *, count, modes):
    backing = root / ("out" if share == "scratch" else share)
    with session(share, accounts[0]) as first, session(share, accounts[1]) as second, ThreadPoolExecutor(2) as pool:
        require(first.client._Session["SessionID"] != second.client._Session["SessionID"],
                "The SMB sessions were not independent.")
        assert_no_directory_list(first)
        assert_no_directory_list(second)
        doubles = {}
        for mode in modes:
            doubles[mode] = 0
            require(contest(backing, (first, second), pool, f"exact-{mode}.pdf", False, mode) == 1,
                    "Exact-name race did not have one winner.")
            for index in range(count):
                name = f"alias-{mode}-{index}.pdf"
                doubles[mode] += contest(backing, (first, second), pool, name, True, mode) == 2
                if share == "canonical":
                    require((backing / name).is_file() and not (backing / name.upper()).exists(),
                            "Server did not bind both request spellings to the lowercase backing name.")
        return doubles


def ordinary_rename_requires_list(root, account):
    with session("scratch", account) as peer:
        assert_no_directory_list(peer)
        handle = peer.create(".stage-0\\idle.pdf")
        try:
            peer.write(handle, PDF)
            before = peer.inspect(handle)
            denied(lambda: peer.rename(handle, "idle.pdf"), (nt_errors.STATUS_ACCESS_DENIED,))
            require(peer.inspect(handle) == before and not (root / "out" / "idle.pdf").exists(),
                    "Denied ordinary rename changed the staged or target object.")
        finally:
            peer.close(handle)


def uppercase_only(root, account):
    with session("canonical", account) as peer:
        for mode in ("create", "rename"):
            for name in (f"{mode[0].upper()}.PDF", f"UPPER-ONLY {mode.upper()}_LONG.PDF"):
                target = name if mode == "create" else ".stage-0\\single.pdf"
                handle = peer.create(target)
                try:
                    peer.write(handle, PDF)
                    before = peer.inspect(handle)
                    if mode == "rename":
                        peer.rename(handle, name)
                    require(peer.inspect(handle) == before and (root / "canonical" / name.lower()).is_file()
                            and not (root / "canonical" / name).exists(), "Uppercase request escaped lowercase binding.")
                finally:
                    peer.close(handle)


def occupied_name(root, accounts):
    with session("canonical", accounts[0]) as owner, session("canonical", accounts[1]) as competitor:
        published = owner.create("occupied.pdf")
        try:
            owner.write(published, PDF)
            recorded = owner.inspect(published)
        finally:
            owner.close(published)
        denied(lambda: competitor.create("OCCUPIED.PDF"), (COLLISION,))
        staged = competitor.create(".stage-1\\occupied.pdf")
        try:
            competitor.write(staged, OTHER)
            before = competitor.inspect(staged)
            denied(lambda: competitor.rename(staged, "OCCUPIED.PDF"), RENAME_REJECTIONS)
            require(competitor.inspect(staged) == before, "Occupied rename altered the staged object.")
        finally:
            competitor.close(staged)
        published = owner.open("occupied.pdf")
        try:
            require(owner.inspect(published) == recorded and not (root / "canonical" / "OCCUPIED.PDF").exists(),
                    "Occupied rename replaced the owner object or introduced a case variant.")
        finally:
            owner.close(published)
        require(not try_mutation(competitor, "occupied.pdf", recorded, OTHER), "Another effective owner wrote the output.")


def try_mutation(peer, name, recorded, contents):
    try:
        handle = peer.open(name, access=MUTATE)
    except SessionError as error:
        require(error.get_error_code() in (nt_errors.STATUS_SHARING_VIOLATION, nt_errors.STATUS_ACCESS_DENIED),
                "Unexpected rejection when testing the other's writable handle.")
        return False
    try:
        require(peer.inspect(handle) == recorded, "Competing open did not refer to the recorded object.")
        peer.write(handle, contents)
        require(peer.inspect(handle) == (recorded[0], contents), "Competing write did not affect the same object.")
        return True
    finally:
        peer.close(handle)


def close_after_trial(peer, handle, changed):
    try:
        peer.close(handle)
    except SessionError as error:
        require(changed and error.get_error_code() == nt_errors.STATUS_NOT_FOUND,
                "Unexpected close status without a verified competing mutation.")


def same_uid_held(accounts, rename):
    target = "held-rename.pdf" if rename else "held-stage.pdf"
    with session("sameid", accounts[0]) as owner, session("sameid", accounts[1]) as competitor:
        name = f".stage-0\\{target}"
        handle = owner.create(name)
        changed = False
        try:
            owner.write(handle, PDF)
            recorded = owner.inspect(handle)
            if rename:
                owner.rename(handle, target)
                name = target
            changed = try_mutation(competitor, name, recorded, OTHER)
            current = (recorded[0], OTHER) if changed else recorded
            require(owner.inspect(handle) == current, "Held handle no longer attests the observed object.")
        finally:
            close_after_trial(owner, handle, changed)
        return changed


def same_uid(root, accounts):
    staged_changed = same_uid_held(accounts, rename=False)
    renamed_changed = same_uid_held(accounts, rename=True)
    with session("sameid", accounts[0]) as owner:
        handle = owner.create(".stage-0\\same-id.pdf")
        try:
            owner.write(handle, PDF)
            recorded = owner.inspect(handle)
            owner.rename(handle, "same-id.pdf")
        finally:
            owner.close(handle)
    with session("sameid", accounts[0]) as reopened, session("sameid", accounts[1]) as competitor:
        handle = reopened.open("same-id.pdf")
        reopened_changed = False
        try:
            require(reopened.inspect(handle) == recorded, "A new SMB session could not confirm the prior output.")
            reopened_changed = try_mutation(competitor, "same-id.pdf", recorded, OTHER)
            current = (recorded[0], OTHER) if reopened_changed else recorded
            require(reopened.inspect(handle) == current, "Reopened handle did not attest current bytes.")
        finally:
            close_after_trial(reopened, handle, reopened_changed)
        final = OTHER if current[1] == PDF else PDF
        require(try_mutation(competitor, "same-id.pdf", current, final), "Same UID mutation after close was not exercised.")
    require((root / "sameid" / "same-id.pdf").read_bytes() == final, "Same UID mutation did not reach the backing.")
    print(f"Same effective UID mutation: staging hold={staged_changed} rename hold={renamed_changed} "
          f"reopened hold={reopened_changed} after close=True", flush=True)


def direct_writer_bypasses_mapping(root, account, other):
    target = root / "canonical"
    with session("canonical", account) as peer:
        handle = peer.create("DIRECT-BYPASS.PDF")
        try:
            peer.write(handle, PDF)
        finally:
            peer.close(handle)
    with service(other):
        with (target / "DIRECT-BYPASS.PDF").open("xb") as stream:
            stream.write(OTHER)
    require((target / "direct-bypass.pdf").read_bytes() == PDF and (target / "DIRECT-BYPASS.PDF").read_bytes() == OTHER
            and identity(target / "direct-bypass.pdf") != identity(target / "DIRECT-BYPASS.PDF"),
            "Direct writer did not demonstrate a case alias outside Samba.")


def second_share_bypasses_mapping(root, accounts):
    target = root / "canonical"
    for share, account, contents in (("canonical", accounts[0], PDF), ("legacyroute", accounts[1], OTHER)):
        with session(share, account) as peer:
            assert_no_directory_list(peer)
            handle = peer.create("LEGACY-ALIAS.PDF")
            try:
                peer.write(handle, contents)
            finally:
                peer.close(handle)
    require((target / "legacy-alias.pdf").read_bytes() == PDF and (target / "LEGACY-ALIAS.PDF").read_bytes() == OTHER
            and identity(target / "legacy-alias.pdf") != identity(target / "LEGACY-ALIAS.PDF"),
            "The second export did not demonstrate a case alias in the same backing directory.")


def qualify(root):
    config = prepare(root)
    config.write_text(config.read_text(encoding="ascii").replace("[global]", "[global]\n    smb3 unix extensions = no"),
                      encoding="ascii")
    with config.open("a", encoding="ascii") as stream:
        for share, folder_name, additions in (
            ("canonical", "canonical", CANONICAL),
            ("sameid", "sameid", CANONICAL + "\n    force user = archiveprobe"),
            ("legacyroute", "canonical", "case sensitive = no"),
        ):
            folder = root / folder_name
            folder.mkdir(exist_ok=True)
            folder.chmod(0o1733)
            stream.write(f"\n[{share}]\n    path = {folder}\n    browseable = no\n    read only = no\n"
                         f"    create mask = 0600\n    force create mode = 0600\n    {additions}\n")
    effective = subprocess.run(["testparm", "-s", "--parameter-name=smb3 unix extensions", str(config)],
                               capture_output=True, timeout=5)
    require(effective.returncode == 0 and effective.stdout.strip().lower() == b"no",
            "The lab configuration did not explicitly exclude SMB3 POSIX extensions.")
    original = root / "in" / "original.pdf"
    original_id = identity(original)
    with synthetic_account("archiveprobe", config) as craft, synthetic_account("archivepeer", config) as other:
        for share in ("out", "canonical", "sameid"):
            for number, account in enumerate((craft[0], other[0])):
                folder = root / share / f".stage-{number}"
                folder.mkdir(mode=0o700)
                os.chown(folder, account.pw_uid, account.pw_gid)
        accounts = tuple((account.pw_name, password) for account, password in (craft, other))
        with samba(config):
            default = counters(root, "scratch", accounts, count=64, modes=("create",))
            ordinary_rename_requires_list(root, accounts[0])
            print(f"Ordinary SMB share: dual successes create={default['create']}/64, idle rename refused without list",
                  flush=True)
            uppercase_only(root, accounts[0])
            canonical = counters(root, "canonical", accounts, count=64, modes=("create", "rename"))
            print(f"Canonical SMB share: dual successes create={canonical['create']}/64 rename={canonical['rename']}/64",
                  flush=True)
            require(not any(canonical.values()), "Share-local canonicalization left a case race.")
            occupied_name(root, accounts)
            same_uid(root, accounts)
            direct_writer_bypasses_mapping(root, accounts[0], other[0])
            second_share_bypasses_mapping(root, accounts)
    require(identity(original) == original_id and original.read_bytes() == PDF, "Synthetic source changed.")


def main():
    require_disposable_container()
    with TemporaryDirectory(prefix="archive-samba-probe-") as temp:
        qualify(Path(temp))
    print("Archive SMB name probe passed: exclusive races, named object readback and effective-owner boundary.")


if __name__ == "__main__":
    main()
