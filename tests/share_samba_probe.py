"""Opt-in backing/SMB trial confined to a disconnected disposable Ubuntu container."""

from contextlib import contextmanager
from dataclasses import replace
import os
from pathlib import Path
import pwd
from secrets import token_hex
import signal
import socket
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from craft_archive.share_transfer import ShareCopyPlan, confirm_share_copy, execute_share_copy
from craft_archive.transfer import CopyError

from test_share_backing import ProbeStorage
from test_share_transfer import PDF, identity, key


def require(condition, stage):
    if not condition:
        raise RuntimeError(stage)


def refuses(operation):
    try:
        operation()
    except CopyError:
        return
    raise RuntimeError("Archive accepted an unconfirmed object.")


def command(args, stage, **options):
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=12, **options)
    require(result.returncode == 0, stage)


def smb(root, user, password, operation, *, success):
    read_end, write_end = os.pipe()
    try:
        try:
            os.write(write_end, password + b"\n")
        finally:
            os.close(write_end)
        result = subprocess.run(
            ["smbclient", "//127.0.0.1/scratch", "-p", "1445", "-m", "SMB3", "--client-protection=encrypt",
             "-U", user, "-c", operation], cwd=root, pass_fds=(read_end,), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=os.environ | {"PASSWD_FD": str(read_end)}, timeout=12,
        )
    finally:
        os.close(read_end)
    if success:
        require(result.returncode == 0 and b"NT_STATUS_" not in result.stdout, "Expected SMB request failed.")
    else:
        require(b"NT_STATUS_ACCESS_DENIED" in result.stdout or b"NT_STATUS_ACCESS_DENIED" in result.stderr,
                "SMB request did not report the expected access denial.")


@contextmanager
def service(account_info):
    groups = os.getgroups()
    os.setgroups([])
    os.setegid(account_info.pw_gid)
    os.seteuid(account_info.pw_uid)
    try:
        yield
    finally:
        os.seteuid(0)
        os.setegid(0)
        os.setgroups(groups)


@contextmanager
def synthetic_account(name, config):
    command(["useradd", "--no-create-home", "--no-log-init", name], "Synthetic local account setup failed.")
    try:
        password = token_hex(16).encode("ascii")
        command(["smbpasswd", "-c", str(config), "-s", "-a", name], "Synthetic Samba account setup failed.",
                input=(password + b"\n") * 2)
        yield pwd.getpwnam(name), password
    finally:
        command(["userdel", name], "Synthetic local account cleanup failed.")


@contextmanager
def samba(config):
    process = subprocess.Popen(["smbd", "--foreground", "--no-process-group", "-s", str(config)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True)
    try:
        deadline = monotonic() + 8
        while True:
            require(process.poll() is None and monotonic() < deadline, "Synthetic Samba listener failed.")
            try:
                with socket.create_connection(("127.0.0.1", 1445), timeout=0.25):
                    break
            except OSError:
                sleep(0.05)
        yield
    finally:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)


def prepare(root):
    root.chmod(0o711)
    for folder in ("state", "cache", "private", "locks", "pid", "rpc", "in", "out", "journal", "out/.staging"):
        (root / folder).mkdir(mode=0o700)
    (root / "out").chmod(0o1733)
    (root / "in").chmod(0o755)
    (root / "in" / "original.pdf").write_bytes(PDF)
    (root / "second.pdf").write_bytes(PDF.replace(b"612 792", b"612 793"))
    config = root / "smb.conf"
    config.write_text(f"""[global]
    server role = standalone server
    server min protocol = SMB3
    server smb encrypt = required
    interfaces = lo
    bind interfaces only = yes
    smb ports = 1445
    disable netbios = yes
    map to guest = never
    log file = {root}/log
    state directory = {root}/state
    cache directory = {root}/cache
    private dir = {root}/private
    lock directory = {root}/locks
    pid directory = {root}/pid
    ncalrpc dir = {root}/rpc
[scratch]
    path = {root}/out
    read only = no
    browseable = no
    case sensitive = no
    create mask = 0600
    force create mode = 0600
    directory mask = 0700
""", encoding="ascii")
    return config


def run(root, craft, other, craft_password, other_password):
    inbox, target, scratch, journal = (root / name for name in ("in", "out", "out/.staging", "journal"))
    for folder in (scratch, journal):
        os.chown(folder, craft.pw_uid, craft.pw_gid)
    store = ProbeStorage(inbox, target, scratch)
    source_path = inbox / "original.pdf"
    original = store._inspect(source_path)
    exact = ShareCopyPlan(key("synthetic assignment"), key("synthetic target"), source_path.name, "exact.pdf", original)
    alias = replace(exact, destination_name="alias.pdf")
    cold = replace(exact, destination_name="cold.pdf")

    def execute(plan, storage):
        return execute_share_copy(plan, plan.approval, journal, storage, held=lambda: True)

    def confirm(plan, storage):
        return confirm_share_copy(plan, plan.approval, journal, storage, held=lambda: True)

    def second(operation, success=True):
        smb(root, other.pw_name, other_password, operation, success=success)

    with service(craft):
        store.before_publish = lambda: second("put second.pdf exact.pdf")
        refuses(lambda: execute(exact, store))
        refuses(lambda: confirm(exact, store))
        require(store.publications == 0 and store.target_reads == 0, "Foreign exact-name object was used.")
        store.before_publish = lambda: second("put second.pdf ALIAS.PDF")
        execute(alias, store)
        require(identity(target / "alias.pdf") != identity(target / "ALIAS.PDF"), "No distinct backing alias detected.")

        store.before_publish = None
        child = os.fork()
        if child == 0:
            store.after_publish = lambda: os._exit(73)
            try:
                execute(cold, store)
            finally:
                os._exit(74)
        _, status = os.waitpid(child, 0)
        require(os.waitstatus_to_exitcode(status) == 73, "Child did not exit immediately after synchronized rename.")
        reopened = ProbeStorage(inbox, target, scratch)
        require(confirm(cold, reopened) == execute(cold, reopened) and reopened.publications == 0,
                "A cold receipt did not confirm the prior publication.")
        try:
            list(target.iterdir())
        except PermissionError:
            pass
        else:
            raise RuntimeError("Service identity could list the protected destination.")

    require((target / "exact.pdf").read_bytes() == (target / "ALIAS.PDF").read_bytes() == (root / "second.pdf").read_bytes(),
            "SMB competitor output changed.")
    second("ls", success=False)
    second("put second.pdf cold.pdf", success=False)
    second("del cold.pdf", success=False)
    second("rename cold.pdf changed.pdf", success=False)
    require((target / "cold.pdf").read_bytes() == PDF, "Distinct SMB writer changed the published bytes.")
    published = identity(target / "cold.pdf")
    smb(root, craft.pw_name, craft_password, "put second.pdf cold.pdf", success=True)
    require(identity(target / "cold.pdf") == published and (target / "cold.pdf").read_bytes() != PDF,
            "Same-identity SMB write did not demonstrate in-place mutation.")
    with service(craft):
        refuses(lambda: confirm(cold, ProbeStorage(inbox, target, scratch)))
    require(store._inspect(source_path) == original, "Synthetic source identity or bytes changed.")


def require_disposable_container():
    require(os.geteuid() == 0 and Path("/.dockerenv").is_file() and socket.if_nameindex() == [(1, "lo")]
            and Path("/proc/1/comm").read_text().strip() in ("docker-init", "tini"),
            "Use a fresh disposable Docker container with --init and only loopback networking.")


def main():
    require_disposable_container()
    with TemporaryDirectory(prefix="archive-samba-probe-") as temp:
        root = Path(temp)
        config = prepare(root)
        with synthetic_account("archiveprobe", config) as (craft, craft_password), synthetic_account(
                "archivepeer", config) as (other, other_password), samba(config):
            run(root, craft, other, craft_password, other_password)
    print("Archive Samba probe passed: exact collision, case alias, cold receipt, isolated permissions and source.")


if __name__ == "__main__":
    main()
