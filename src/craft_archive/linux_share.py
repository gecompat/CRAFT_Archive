"""Opt-in Linux backing for the Share copy journal."""

from collections.abc import Callable
from contextlib import ExitStack, contextmanager
import ctypes
from dataclasses import dataclass, field
import errno
from hashlib import sha256
import os
from pathlib import Path
import stat
import struct
import sys
from threading import Lock

from .share_transfer import ShareCopyPlan, ShareObject, _NONCE, _digest_id, _filename
from .transfer import CopyError, _CHUNK, _errors, _key, _require


_BTIME_AND_INODE = 0x800 | 0x100
_UNIQUE_MOUNT = 0x4000
_CASEFOLD = 0x40000000
_DIRSYNC = 0x10000


@dataclass(frozen=True)
class DirectoryIdentity:
    """The durable part of an identity observed in an approved filesystem."""

    device: int
    inode: int
    born_seconds: int
    born_nanoseconds: int


@dataclass(frozen=True)
class Protection:
    """Independently approved directory, collision-domain and principal binding."""

    assignment: str
    destination_scope: str
    source: DirectoryIdentity
    target: DirectoryIdentity
    staging: DirectoryIdentity
    target_parent: DirectoryIdentity
    uid: int
    gid: int
    groups: tuple[int, ...]
    target_owner: int
    parent_owner: int
    reader_gid: int | None = None


@dataclass(frozen=True)
class TargetMetadataCheck:
    """One trusted, process-local channel for an independently held target.

    Share one instance across all users of the same channel. The reader must
    verify current casefold and directory-sync flags for this exact target and
    mount on every call. It must retain the readable descriptor outside the
    service. The callback receives neither names nor file handles.
    """

    binding: Protection
    mounts: tuple[int, int, int, int]
    recheck: Callable[[], bool] = field(repr=False)
    _pid: int = field(default_factory=os.getpid, init=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)

    def _verify(self, binding, mounts):
        # A fork must never enter a lock inherited from another process.
        local = self._pid == os.getpid()
        if (local and type(self.binding) is Protection and self.binding == binding
                and type(self.mounts) is tuple and len(self.mounts) == 4
                and all(type(value) is int and value > 0 for value in self.mounts)
                and self.mounts == mounts and callable(self.recheck)):
            with self._lock:
                try:
                    if self.recheck() is True:
                        return
                except Exception:
                    pass
        raise CopyError("Share copy unconfirmed. Verify the target protection and reconcile the journal before retrying.")


def _linux():
    _require(sys.platform == "linux", "The Linux Share backing is unavailable on this platform.")
    route = ctypes.CDLL(None, use_errno=True)
    _require(hasattr(route, "statx") and hasattr(route, "renameat2"),
             "The Linux Share backing requires stable identities and exclusive rename.")
    return route


def _identity(fd, route):
    result = ctypes.create_string_buffer(256)
    mask = _BTIME_AND_INODE | _UNIQUE_MOUNT
    # The Linux statx ABI places inode, birth time, and device/mount at fixed offsets.
    _require(route.statx(fd, b"", 0x1000, mask, result) == 0)
    _require(struct.unpack_from("=I", result)[0] & mask == mask)
    inode, = struct.unpack_from("=Q", result, 32)
    seconds, nanos = struct.unpack_from("=qI", result, 80)
    major, minor, mount = struct.unpack_from("=IIQ", result, 136)
    info = os.fstat(fd)
    device = os.makedev(major, minor)
    _require((device, inode) == (info.st_dev, info.st_ino)
             and inode > 0 and seconds > 0 and nanos < 10**9 and mount > 0)
    return DirectoryIdentity(device, inode, seconds, nanos), mount


def directory_identity(fd: int) -> DirectoryIdentity:
    """Observe an approved directory via a trusted FD. This grants no authority."""
    with _errors():
        route = _linux()
        _require(stat.S_ISDIR(os.fstat(fd).st_mode))
        return _identity(fd, route)[0]


def _walk(path):
    _require(isinstance(path, Path) and path.anchor == "/" and ".." not in path.parts)
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _proc(fd):
    return f"/proc/self/fd/{fd}"


def _flags(fd):
    import fcntl

    # FS_IOC_GETFLAGS uses C long to encode the ioctl size.
    argument = bytearray(ctypes.sizeof(ctypes.c_long))
    request = (2 << 30) | (len(argument) << 16) | (ord("f") << 8) | 1
    fcntl.ioctl(fd, request, argument, True)
    return struct.unpack_from("=I", argument)[0]


def _ext4(fd):
    # The legacy ID is used only to look up this held FD's filesystem type.
    info = Path(f"/proc/self/fdinfo/{fd}").read_text(encoding="ascii").splitlines()
    ids = [row.split()[1] for row in info if row.startswith("mnt_id:")]
    _require(len(ids) == 1)
    with open("/proc/self/mountinfo", encoding="ascii", errors="surrogateescape") as mounts:
        return any(row.partition(" ")[0] == ids[0] and row.partition(" - ")[2].split()[0] == "ext4"
                   for row in mounts)


def _named(directory, name):
    try:
        return os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=directory)
    except FileNotFoundError:
        return None


def _regular(fd):
    info = os.fstat(fd)
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return info


def _without_acl(fd, kind):
    try:
        os.getxattr(fd, "system.posix_acl_" + kind)
    except OSError as error:
        if error.errno == errno.ENODATA:
            return
        raise
    _require(False, "Share staging or output has an unexpected access policy. Reconfirm the storage binding.")


def _version(info):
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode, info.st_nlink, info.st_uid, info.st_gid


class LinuxShareStorage:
    """One exact pair of names inside a caller-held native protection scope."""

    def __init__(self, route, binding, paths, dirs, mounts, metadata, source_fd, names, attest):
        self._active = True
        self._route = route
        self._binding = binding
        self._paths = paths
        self._dirs = dirs
        self._mounts = mounts
        self._metadata = metadata
        self._source = source_fd
        self._source_version = _version(_regular(source_fd))
        self._names = names
        self._attest = attest

    def _live(self):
        _require(self._active)
        expected = (self._binding.source, self._binding.target, self._binding.staging, self._binding.target_parent)
        for path, directory, identity, mount in zip(self._paths, self._dirs, expected, self._mounts, strict=True):
            fd = _walk(path)
            try:
                _require(_identity(fd, self._route) == _identity(directory, self._route) == (identity, mount))
            finally:
                os.close(fd)
        source, target, stage, parent = self._dirs
        uids = (os.geteuid(), os.getegid(), tuple(sorted(os.getgroups())))
        _require(uids == (self._binding.uid, self._binding.gid, self._binding.groups)
                 and self._binding.uid > 0
                 and not {self._binding.target_owner, self._binding.parent_owner} & {self._binding.uid})
        target_info, stage_info, parent_info = os.fstat(target), os.fstat(stage), os.fstat(parent)
        _require(target_info.st_uid == self._binding.target_owner and target_info.st_mode & stat.S_ISVTX
                 and parent_info.st_uid == self._binding.parent_owner
                 and (not parent_info.st_mode & 0o022 or parent_info.st_mode & stat.S_ISVTX)
                 and stage_info.st_uid == self._binding.uid and stat.S_IMODE(stage_info.st_mode) == 0o700
                 and not os.access(_proc(target), os.R_OK, effective_ids=True)
                 and os.access(_proc(target), os.W_OK | os.X_OK, effective_ids=True)
                 and not os.access(_proc(source), os.W_OK, effective_ids=True))
        _without_acl(stage, "access")
        _without_acl(stage, "default")
        if type(self._metadata) is TargetMetadataCheck:
            self._metadata._verify(self._binding, self._mounts)
        else:
            _require(_identity(self._metadata, self._route) == _identity(target, self._route)
                     and _flags(self._metadata) & (_CASEFOLD | _DIRSYNC) == _CASEFOLD | _DIRSYNC)
        _require(_flags(stage) & _DIRSYNC)
        attested = self._attest(self._binding, self._mounts)
        _require(type(attested) is Protection and attested == self._binding,
                 "The approved Share protection is unavailable. Reconfirm the storage binding.")
        fd = _named(source, self._names[0])
        _require(fd is not None)
        try:
            _require(_identity(fd, self._route) == _identity(self._source, self._route)
                     and _version(_regular(fd)) == _version(_regular(self._source)) == self._source_version)
        finally:
            os.close(fd)

    def _plan(self, plan):
        _require(type(plan) is ShareCopyPlan and (plan.source_name, plan.destination_name) == self._names
                 and (plan.assignment, plan.destination_scope) ==
                 (self._binding.assignment, self._binding.destination_scope))
        self._live()

    def _inspect(self, fd):
        before = _regular(fd)
        identity, _ = _identity(fd, self._route)
        checksum = sha256()
        size = 0
        while data := os.pread(fd, _CHUNK, size):
            size += len(data)
            _require(size <= before.st_size)
            checksum.update(data)
        _require(size == before.st_size and _version(_regular(fd)) == _version(before))
        return ShareObject(self._object_key(identity), checksum.hexdigest(), size)

    def _object_key(self, identity):
        return _key(("linux-share-object-v1", identity.device, identity.inode,
                     identity.born_seconds, identity.born_nanoseconds))

    def review_source(self):
        """Read the exact server-selected source before constructing ShareCopyPlan."""
        with _errors():
            self._live()
            result = self._inspect(self._source)
            self._live()
            return result

    def current(self, plan):
        self._plan(plan)
        result = self._object_key(_identity(self._source, self._route)[0])
        return result == plan.source.identity

    def source(self, plan):
        self._plan(plan)
        return self.review_source()

    def _entry(self, directory, name):
        fd = _named(directory, name)
        if fd is None:
            return None
        try:
            _regular(fd)
            identity, mount = _identity(fd, self._route)
            _require(mount == _identity(directory, self._route)[1])
            return self._object_key(identity)
        finally:
            os.close(fd)

    def target_identity(self, plan):
        self._plan(plan)
        return self._entry(self._dirs[1], self._names[1])

    def _stage_name(self, nonce):
        _require(type(nonce) is str and _NONCE.fullmatch(nonce))
        return nonce

    def staged_identity(self, plan, nonce):
        self._plan(plan)
        return self._entry(self._dirs[2], self._stage_name(nonce))

    def _output_access(self):
        reader = self._binding.reader_gid
        if reader is None:
            return self._binding.gid, 0o400
        return reader, 0o440

    def _private_output(self, fd):
        info = _regular(fd)
        gid, mode = self._output_access()
        _require((info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (self._binding.uid, gid, mode),
                 "Share output ownership or access policy changed. Reconcile before retrying.")
        _without_acl(fd, "access")

    def stage(self, plan, nonce, *, check):
        self._plan(plan)
        name = self._stage_name(nonce)
        check()
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW | os.O_NOATIME
        fd = os.open(name, flags, 0o600, dir_fd=self._dirs[2])
        try:
            _without_acl(fd, "access")
            read = 0
            while data := os.pread(self._source, _CHUNK, read):
                read += len(data)
                _require(read <= plan.source.size)
                remaining = memoryview(data)
                while remaining:
                    written = os.write(fd, remaining)
                    _require(written > 0)
                    remaining = remaining[written:]
            gid, mode = self._output_access()
            if os.fstat(fd).st_gid != gid:
                os.fchown(fd, -1, gid)
            os.fchmod(fd, mode)
            self._private_output(fd)
            os.fsync(fd)
            result = self._inspect(fd)
            _require((result.revision, result.size) == (plan.source.revision, plan.source.size))
            check()
            return result
        finally:
            os.close(fd)

    @contextmanager
    def _output(self, directory, name):
        fd = _named(directory, name)
        _require(fd is not None)
        try:
            _regular(fd)
            _require(_identity(fd, self._route)[1] == _identity(directory, self._route)[1])
            reader = os.open(_proc(fd), os.O_RDONLY | os.O_NOATIME | os.O_NONBLOCK)
            try:
                _require(_identity(fd, self._route) == _identity(reader, self._route))
                self._private_output(reader)
                yield reader
                self._private_output(reader)
            finally:
                os.close(reader)
        finally:
            os.close(fd)

    def _verified_output(self, fd, plan, identity):
        result = self._inspect(fd)
        _require((result.identity, result.revision, result.size) == (identity, plan.source.revision, plan.source.size))
        return result

    def publish(self, plan, nonce, identity, *, check):
        self._plan(plan)
        _, target, stage, _ = self._dirs
        name = self._stage_name(nonce)
        with self._output(stage, name) as fd:
            self._verified_output(fd, plan, identity)
            os.fsync(fd)
            check()
            _require(self._entry(stage, name) == identity)
            rename = self._route.renameat2
            # RENAME_NOREPLACE evaluates the target directory's real name domain.
            if rename(stage, os.fsencode(name), target, os.fsencode(self._names[1]), 1) != 0:
                raise OSError(ctypes.get_errno(), "Exclusive Share publication failed.")
            _require(self._entry(target, self._names[1]) == identity)

    def verify_published(self, plan, identity, *, check):
        self._plan(plan)
        target = self._dirs[1]
        check()
        with self._output(target, self._names[1]) as fd:
            result = self._verified_output(fd, plan, identity)
            check()
            _require(self._entry(target, self._names[1]) == identity)
            return result


@contextmanager
def open_linux_share(source: Path, target: Path, staging: Path, *, target_metadata_fd: int | None = None,
                     target_metadata_check: TargetMetadataCheck | None = None,
                     binding: Protection, source_name: str, destination_name: str,
                     attest: Callable[[Protection, tuple[int, ...]], Protection]):
    """Open one bound ShareStorage. Attest under the operator's held protection scope."""
    with _errors(), ExitStack() as stack:
        route = _linux()
        _require((type(target_metadata_fd) is int and target_metadata_fd >= 0 and target_metadata_check is None)
                 or (target_metadata_fd is None and type(target_metadata_check) is TargetMetadataCheck),
                 "Share copy unavailable. Confirm exactly one target metadata provider.")
        _require(type(binding) is Protection and callable(attest)
                 and _digest_id(binding.assignment) and _digest_id(binding.destination_scope)
                 and _filename(source_name) and _filename(destination_name)
                 and all(isinstance(path, Path) for path in (source, target, staging))
                 and staging.parent == target and target != target.parent)
        reader = binding.reader_gid
        _require(reader is None or (type(reader) is int and 0 < reader < 2**32 - 1
                 and reader != binding.gid and reader in binding.groups),
                 "An independently approved Share output reader group is required.")
        paths = (source, target, staging, target.parent)
        dirs = []
        for path in paths:
            fd = _walk(path)
            stack.callback(os.close, fd)
            dirs.append(fd)
        stage = os.open(_proc(dirs[2]), os.O_RDONLY | os.O_DIRECTORY | os.O_NOATIME)
        stack.callback(os.close, stage)
        _require(_identity(dirs[2], route) == _identity(stage, route))
        dirs[2] = stage
        expected = (binding.source, binding.target, binding.staging, binding.target_parent)
        observed, mounts = zip(*(_identity(fd, route) for fd in dirs), strict=True)
        _require(observed == expected and len(set(observed)) == 4 and mounts[1] == mounts[2] and _ext4(dirs[1]))
        metadata = target_metadata_check
        if target_metadata_fd is not None:
            metadata = os.dup(target_metadata_fd)
            stack.callback(os.close, metadata)
        raw_source = _named(dirs[0], source_name)
        _require(raw_source is not None)
        stack.callback(os.close, raw_source)
        info = _regular(raw_source)
        _require(_identity(raw_source, route)[1] == mounts[0])
        no_atime = os.O_NOATIME
        if info.st_uid != binding.uid:
            mount_flags = os.fstatvfs(raw_source).f_flag
            _require(mount_flags & (os.ST_RDONLY | os.ST_NOATIME))
            no_atime = 0
        source_fd = os.open(_proc(raw_source), os.O_RDONLY | os.O_NONBLOCK | no_atime)
        stack.callback(os.close, source_fd)
        _require(_identity(source_fd, route) == _identity(raw_source, route))
        storage = LinuxShareStorage(route, binding, paths, tuple(dirs), mounts, metadata, source_fd,
                                    (source_name, destination_name), attest)
        try:
            storage._live()
            yield storage
        finally:
            storage._active = False
