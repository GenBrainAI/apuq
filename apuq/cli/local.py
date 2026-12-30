"""Local state: ``$APUQ_HOME`` (default ``~/.local/share/apuq``), the server record and the lock rules (HLD §1, §8).

Liveness is a POSIX ``lockf`` lock held for the life of the process, never ``flock``: "running" means a probe from
another process gets EAGAIN or EACCES. A probe never creates the file, and any other errno is an error naming the
path, never "not running". Lifecycle changes (start, stop, stale-record cleanup) hold ``lifecycle.lock`` so two of
them never interleave (apuq #117 CSO B7); a nested use in the same process reuses the held lock (r2 NIT 2). The
state directories must be owner-controlled (CSO B6), and so must every ancestor (r2 C2): each one is owned by root or
this user, and one that others can write is sticky or writable only by a group with no other member. The checked
path is the resolved one, so no later lookup goes through a link. The record is a ``ServerRecord`` whose control
key is a ``Secret`` (r2 C3); credentialed calls use the owner-only socket ``server.sock`` (r2 C1)."""

from __future__ import annotations

import contextlib
import errno
import grp
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import socket
import stat
import subprocess
import sys
import time

from ..names import identity_problem, shown
from .out import AUTH, CONFLICT, NO, UNREACHABLE, CliError
from .secrets import Secret

HOME_ENV = "APUQ_HOME"
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
NONBLOCK = getattr(os, "O_NONBLOCK", 0)
LIFECYCLE_WAIT = 30.0
LOOPBACK_URL = re.compile(r"http://127\.0\.0\.1:([0-9]{1,5})\Z")
INSTANCE = re.compile(r"[0-9a-f]{32}\Z")
CONTROL = re.compile(r"[A-Za-z0-9_-]{48,128}\Z")  # >= 48: inside the log redaction's token run (r2 C4)
SOCKET_NAME = "server.sock"
RECORD_MAX = 65536
_HELD: dict[str, int] = {}
INITIAL, KERNEL_PROOF = "initial", "kernel-proof"
INITIAL_MAP = [(0, 0, 4294967295)]
INITIAL_USER_NS = "user:[4026531837]"  # PROC_USER_INIT_INO
NOT_PROVEN = "is not proven yours (the kernel refused an owner open)"
_REFUSED = (errno.EPERM, errno.EACCES)  # a non-owner's O_NOATIME open; EACCES when it cannot even read the dir


def _user_namespace() -> tuple[str, int | None] | None:
    """The owner-check mode and the overflow uid (None when it cannot be read); None off Linux, which reads no /proc.

    ``initial`` only for the identity map ``0 0 4294967295`` with a readable overflow uid that is not the caller's and
    a ``/proc/self/ns/user`` that is the initial one (or unreadable): there a shown uid is the kernel uid, so the
    owner rules compare ``st_uid`` as before. Anything else (no /proc, a malformed, empty or partial map, an unmapped
    caller, another namespace) is ``kernel-proof``: a shown uid can collide (every unmapped owner shows as the
    overflow uid), so an element is the caller's only when an ``O_NOATIME`` open of it succeeds (the kernel allows
    that only to the inode's owner or a CAP_FOWNER holder) and the fstat of that fd shows ``getuid()``. Read on each
    use, never cached across a possible namespace change.
    """
    if not sys.platform.startswith("linux"):
        return None
    try:
        overflow = int(Path("/proc/sys/kernel/overflowuid").read_text(encoding="ascii").strip())
        if overflow < 0:
            raise ValueError
    except (OSError, ValueError, UnicodeError):
        overflow = None
    try:
        rows = [tuple(map(int, line.split())) for line in
                Path("/proc/self/uid_map").read_text(encoding="ascii").splitlines() if line.strip()]
    except (OSError, ValueError, UnicodeError):
        rows = None
    try:
        link = os.readlink("/proc/self/ns/user")
    except OSError:
        link = None
    if rows == INITIAL_MAP and overflow is not None and os.getuid() != overflow and link in (None, INITIAL_USER_NS):
        return INITIAL, overflow
    return KERNEL_PROOF, overflow


def _kernel_proof(namespace) -> bool:
    return namespace is not None and namespace[0] == KERNEL_PROOF


def _owner_flag(namespace) -> int:
    """The open flag that proves the owner: ``O_NOATIME`` in kernel-proof mode, 0 otherwise (initial mode and other
    platforms open exactly as before). A Linux Python without ``O_NOATIME`` cannot prove an owner: refused."""
    if not _kernel_proof(namespace):
        return 0
    flag = getattr(os, "O_NOATIME", None)
    if flag is None:
        raise CliError(AUTH, "file ownership cannot be checked",
                       "this Python has no O_NOATIME, so the kernel owner check cannot run in a user namespace",
                       "run apuq outside the user namespace")
    return flag


def home() -> Path:
    value = os.environ.get(HOME_ENV)
    return Path(value) if value else Path.home() / ".local" / "share" / "apuq"


def _dir_problem(path: Path, private: bool) -> str | None:
    """Why a state directory is refused, or None when absent or owner-controlled: a real directory (not a link) of
    this user, not writable by group or others, and readable, writable and searchable by its owner; ``private`` (the
    local dir, which holds digests and records) also allows no group or other bits at all. In kernel-proof mode the
    owner is read from a directory fd opened with ``O_NOATIME`` (the lstat only finds an absent path); a refused open
    (EPERM, or EACCES for a directory the caller cannot even read) is "not proven yours". The owner rwx check runs in
    both modes, on the proven fd's mode in kernel-proof mode."""
    namespace = _user_namespace()
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return "cannot be checked"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return "is not a directory (or is a symlink)"
    if _kernel_proof(namespace):
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | NOFOLLOW | _owner_flag(namespace)
        try:
            fd = os.open(path, flags)
        except OSError as e:
            return NOT_PROVEN if e.errno in _REFUSED else "cannot be checked"
        try:
            st = os.fstat(fd)
        except OSError:
            return "cannot be checked"
        finally:
            os.close(fd)
        if not stat.S_ISDIR(st.st_mode):
            return "is not a directory (or is a symlink)"
    if st.st_uid != os.getuid():
        return "is owned by another user"
    if st.st_mode & (0o077 if private else 0o022):
        return "has group or other permission bits" if private else "is writable by group or others"
    if st.st_mode & 0o700 != 0o700:
        # The CLI opens, creates and locks files in it: without owner rwx that would be a PermissionError traceback
        # (task-60303935). Refuse with the mode; never chmod it.
        return f"is not readable, writable and searchable by you (mode {stat.S_IMODE(st.st_mode):03o})"
    return None


def _dir_refused(path: Path, problem: str, lock_file: bool = False) -> CliError:
    # Both chmod hints inline as literals, so the raw-echo guard sees only shown() in each branch (no reviewed {mode}).
    return CliError(AUTH, "the APUQ state directory is refused", f"{shown(str(path))} {problem}",
                    f"chmod 600 {shown(str(path))} (it must be yours)" if lock_file
                    else f"chmod 700 {shown(str(path))} (it must be yours)")


def _check_dir(path: Path, private: bool) -> None:
    problem = _dir_problem(path, private)
    if problem:
        raise _dir_refused(path, problem)


def _group_is_private(gid: int) -> bool:
    """True when no account but root and this user is in group ``gid`` (as a member or by primary group)."""
    allowed = {"root"}
    try:
        allowed.add(pwd.getpwuid(os.getuid()).pw_name)
        members = set(grp.getgrgid(gid).gr_mem)
        members.update(p.pw_name for p in pwd.getpwall() if p.pw_gid == gid)
    except (KeyError, OSError):
        return False
    return members <= allowed


def _ancestor_problem(st: os.stat_result) -> str | None:
    """Why an ancestor directory lets another user replace an entry in it, or None."""
    _user_namespace()
    if st.st_uid not in (0, os.getuid()):
        return "is owned by another user"
    sticky = bool(st.st_mode & stat.S_ISVTX)
    if st.st_mode & 0o002 and not sticky:
        return "is writable by others and not sticky"
    if st.st_mode & 0o020 and not sticky and not _group_is_private(st.st_gid):
        return "is writable by a group with other members"
    return None


def _proof_ancestor_problem(st: os.stat_result, proven: bool, overflow: int | None) -> str | None:
    """Kernel-proof mode: why an ancestor is refused, or None. It passes when it is (a) proven the caller's (the
    O_NOATIME open succeeded and fstat shows ``getuid()``) or (b) shows uid 0 while the overflow uid is known and not
    0 (an unmapped owner shows as the overflow uid, never 0); in both cases it must not be writable by others or by
    its group unless sticky. Group members are not read here: /etc cannot be trusted across a namespace.

    In a namespace, uid 0 is that namespace's root (the caller itself under ``unshare -r``, the container owner
    under a subuid map, the pod root in a Kubernetes user-namespace pod). Rule (b) trusts it as the initial-namespace
    rule trusts host root: that id already controls every process in the namespace, the caller included. With the
    overflow uid unreadable (no /proc, the BAgent jail) rule (b) is off, so a jail whose '/' is not proven the
    caller's is refused at '/': fail-closed, an availability cost, not a hole. An overflow uid of 0 (the sysctl
    allows it) keeps no R3 diagnostic: a shown 0 may then be real root or an unmapped owner, so it is only "not
    proven" (G09)."""
    if not (proven and st.st_uid == os.getuid()) and not (st.st_uid == 0 and overflow not in (None, 0)):
        return "outside" if overflow not in (None, 0) and st.st_uid == overflow else NOT_PROVEN
    sticky = bool(st.st_mode & stat.S_ISVTX)
    if st.st_mode & 0o002 and not sticky:
        return "is writable by others and not sticky"
    if st.st_mode & 0o020 and not sticky:
        return "is writable by its group and not sticky"
    return None


def _open_ancestor(name: str, flags: int, owner: int, dir_fd: int | None) -> tuple[int, bool]:
    """``(fd, proven)``: the directory opened with the owner flag when there is one, proven only when that open
    succeeds; a refused owner open (EPERM) is retried plainly for the uid-0 rule and the diagnostic."""
    if owner:
        try:
            return os.open(name, flags | owner, dir_fd=dir_fd), True
        except OSError as e:
            if e.errno != errno.EPERM:
                raise
    return os.open(name, flags, dir_fd=dir_fd), False


def _check_chain(path: Path) -> None:
    """Walk every ancestor of the resolved ``path`` from ``/`` by directory fds opened without following links,
    and refuse one another user could change (r2 C2). Every fd is closed on every path."""
    namespace = _user_namespace()
    if _kernel_proof(namespace):
        _check_chain_proof(path, namespace)
        return
    parts = path.parts[1:-1]
    fd = os.open("/", os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        where = Path("/")
        for name in (None, *parts):
            if name is not None:
                child = os.open(name, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd, where = child, where / name
            st = os.fstat(fd)
            problem = _ancestor_problem(st)
            if problem:
                raise CliError(AUTH, "the APUQ state directory is refused", f"{shown(str(where))} {problem}",
                               "set APUQ_HOME to a directory whose parents only you or root can change")
    except OSError:
        raise CliError(AUTH, "the APUQ state directory is refused",
                       f"the parents of {shown(str(path))} cannot be checked",
                       "set APUQ_HOME to a directory whose parents only you or root can change") from None
    finally:
        os.close(fd)


def _check_chain_proof(path: Path, namespace) -> None:
    """``_check_chain`` in kernel-proof mode: the same walk, each directory opened with ``O_NOATIME`` and judged by
    ``_proof_ancestor_problem`` on that fd. An owner shown as the overflow uid, when the overflow uid is known and not
    0, keeps the #125 diagnostic; with overflow 0 or unknown it is only not proven (G09), with the APUQ_HOME remedy of
    every other not-proven refusal. A directory
    the kernel will not open at all (EPERM or EACCES, e.g. another user's 0700 dir) is named as not proven, like
    ``_dir_problem`` does."""
    owner, overflow = _owner_flag(namespace), namespace[1]
    directory = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = None
    target = Path("/")
    try:
        fd, proven = _open_ancestor("/", directory, owner, None)
        where = Path("/")
        for name in (None, *path.parts[1:-1]):
            if name is not None:
                target = where / name
                child, proven = _open_ancestor(name, directory | NOFOLLOW, owner, fd)
                os.close(fd)
                fd, where = child, where / name
            problem = _proof_ancestor_problem(os.fstat(fd), proven, overflow)
            if problem == "outside":
                raise CliError(AUTH, "the APUQ state directory is refused",
                               f"{shown(str(where))} is owned by a user outside this user namespace (its owner cannot be checked)",
                               "run the APUQ server outside the namespace, or in one whose root filesystem belongs to mapped ids")
            if problem:
                raise CliError(AUTH, "the APUQ state directory is refused", f"{shown(str(where))} {problem}",
                               "set APUQ_HOME to a directory whose parents only you or root can change")
    except OSError as e:
        # Both branches inline, so the raw-echo guard checks each one's shown() call (not a reviewed `because`).
        raise CliError(AUTH, "the APUQ state directory is refused",
                       f"{shown(str(target))} {NOT_PROVEN}" if e.errno in _REFUSED
                       else f"the parents of {shown(str(path))} cannot be checked",
                       "set APUQ_HOME to a directory whose parents only you or root can change") from None
    finally:
        if fd is not None:
            os.close(fd)


def _make_dir(directory: Path, namespace) -> None:
    """mkdir 0700. In kernel-proof mode a failure (EOVERFLOW for an unmapped caller) is a clean refusal."""
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
    except OSError:
        if not _kernel_proof(namespace):
            raise
        raise CliError(AUTH, "the APUQ state directory is refused", f"{shown(str(directory))} cannot be created",
                       "set APUQ_HOME to a directory you own (an unmapped user cannot create files)") from None


def local_dir(create: bool = False) -> Path:
    """``$APUQ_HOME/local``: server.json, server.lock, lifecycle.lock, server.log, apuq.db, tokens.json and
    server.sock. ``$APUQ_HOME``, ``local`` and every ancestor are checked on every use, and ``local`` is returned
    resolved, so later lookups follow no link (r2 C2). They are made 0700 when ``create``; in kernel-proof mode the
    existing chain is proven before anything is created."""
    namespace = _user_namespace()
    base = home()
    if create:
        # Each missing ancestor is made 0700 too: mkdir(parents=True) would make them 0777 minus umask, leaving
        # dirs open to others behind under umask 000 before the chain check refuses (CSO r3/r4 NIT on #117).
        missing, at = [], base
        while not os.path.lexists(at) and at.parent != at:
            missing.append(at)
            at = at.parent
        if missing and _kernel_proof(namespace):
            _check_chain(Path(os.path.realpath(at)) / missing[-1].name)
        for directory in reversed(missing):
            _make_dir(directory, namespace)
    elif not base.exists():
        return base.absolute() / "local"  # nothing exists: every reader answers "no server"
    base = Path(os.path.realpath(base))
    _check_chain(base / "local")
    _check_dir(base, private=False)
    path = base / "local"
    if create:
        _make_dir(path, namespace)
    _check_dir(path, private=True)
    return path


class ServerRecord:
    """``server.json`` in memory. Its repr is constant and its control key is a ``Secret``, revealed only where it is
    serialized or sent, so no frame's locals print it (r2 C3)."""

    FIELDS = ("url", "pid", "db", "tokens", "version", "instance")
    __slots__ = FIELDS + ("control",)

    def __init__(self, url=None, pid=None, db=None, tokens=None, version=None, instance=None, control=None):
        self.url, self.pid, self.db, self.tokens, self.version, self.instance = url, pid, db, tokens, version, instance
        self.control = control

    def __repr__(self) -> str:
        return "<server record>"

    def get(self, key, default=None):
        return getattr(self, key, default) if key in self.__slots__ else default

    def serialized(self) -> bytes:
        return json.dumps({**{k: getattr(self, k) for k in self.FIELDS},
                           "control": self.control.reveal() if isinstance(self.control, Secret) else None},
                          sort_keys=True).encode("utf-8")


def _record_from(raw: bytes) -> ServerRecord | None:
    """The record in ``raw``, or None when it is not a JSON object. The parsed dict never leaves this frame."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    control = data.get("control")
    return ServerRecord(**{k: data.get(k) for k in ServerRecord.FIELDS},
                        control=Secret(control) if isinstance(control, str) else None)


def _record_refused(path: Path, because: str) -> CliError:
    return CliError(NO, "the server record is refused", f"{shown(str(path))} {because}",
                    f"remove {shown(str(path))} if no APUQ process is running")


def read_record(path: Path) -> ServerRecord | None:
    """``server.json`` opened without following a link, checked on the open fd (a regular file of this user with no
    group or other bits) and parsed outside the frame that holds its bytes (r2 C2, C3). None when absent."""
    owner = _owner_flag(_user_namespace())
    try:
        fd = os.open(path, os.O_RDONLY | NOFOLLOW | NONBLOCK | owner)
    except FileNotFoundError:
        return None
    except OSError:
        raise _record_refused(path, "cannot be opened (or is a symlink)") from None
    problem = None
    raw = b""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            problem = "is not a private regular file of yours"
        else:
            raw = os.read(fd, RECORD_MAX + 1)
    except OSError:
        problem = "cannot be read"
    finally:
        os.close(fd)
    record = None if problem else _record_from(raw)
    del raw
    if problem or record is None:
        raise _record_refused(path, problem or "is not a JSON record")
    return record


def record_problem(record) -> str | None:
    """Why a server record is not one ``serverproc`` writes, or None (CSO B5): a ``http://127.0.0.1:<port>`` URL,
    a pid > 1 that is not this process, a hex instance id and a control key of >= 48 token characters (r2 C4)."""
    url, pid, instance, control = (record.get(k) for k in ("url", "pid", "instance", "control"))
    match = LOOPBACK_URL.fullmatch(url) if isinstance(url, str) else None
    if not match or not 0 < int(match.group(1)) < 65536:
        return "its URL is not http://127.0.0.1:<port>"
    if type(pid) is not int or pid <= 1 or pid == os.getpid():
        return "its pid is not another process"
    if not isinstance(instance, str) or not INSTANCE.fullmatch(instance):
        return "it names no server instance"
    if isinstance(control, Secret):
        if not CONTROL.fullmatch(control.reveal()):
            return "it holds no control key"
    elif not isinstance(control, str) or not CONTROL.fullmatch(control):
        return "it holds no control key"
    return None


def valid_identity(value) -> bool:
    """An identity the server may print: a name by the identity rule (no 48+ token run)."""
    return isinstance(value, str) and not identity_problem(value)


def _write_whole(path: Path, data: bytes) -> None:
    """``data`` as a 0600 file written whole: a temp file in the same directory, then ``os.replace``. A failure is
    raised outside this frame's plaintext (r2 C3): ``data`` is dropped first."""
    tmp = path.with_name(f"{path.name}.tmp-{secrets.token_hex(8)}")
    failed = False
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o600)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except Exception:
        failed = True
    del data
    if failed:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise CliError(NO, "the local record was not written", f"{shown(str(path))} cannot be written",
                       f"check the free space and permissions of {shown(str(path.parent))}")


def write_private(path: Path, data: dict) -> None:
    """A 0600 JSON record (no credential in it) written whole."""
    _user_namespace()
    _write_whole(path, json.dumps(data, sort_keys=True).encode("utf-8"))


def publish_record(path: Path, record: ServerRecord) -> None:
    """The server record written whole; its control key is revealed only into the bytes written (r2 C3). In
    kernel-proof mode its directory is proven first, before any byte is serialized."""
    if _kernel_proof(_user_namespace()):
        _check_dir(path.parent, private=True)
    _write_whole(path, record.serialized())


def remove(path: Path) -> None:
    _user_namespace()
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def remove_if_instance(path: Path, instance: str) -> bool:
    """Remove the record only when it is still the one ``instance`` published (CSO B7): a replacement server's
    record is kept. True when removed."""
    try:
        current = read_record(path)
    except CliError:
        return False
    if current is None or current.instance != instance:
        return False
    remove(path)
    return True


def open_private_append(path: Path) -> int:
    """An append fd on a log file: created 0600, or an existing one that is a regular file of this user with no
    group or other bits, checked on the open fd (CSO B6). The caller closes it."""
    owner = _owner_flag(_user_namespace())
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | NOFOLLOW | NONBLOCK | owner, 0o600)
    except OSError:
        raise CliError(AUTH, "the server log is refused", f"{shown(str(path))} cannot be opened (or is a symlink)",
                       f"remove {shown(str(path))}") from None
    try:
        st = os.fstat(fd)
    except OSError:
        st = None
    if st is None or not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        os.close(fd)  # on every refusal, the fstat failure included (r2 NIT 1)
        raise CliError(AUTH, "the server log is refused",
                       f"{shown(str(path))} must be a regular file you own with mode 0600",
                       f"chmod 600 {shown(str(path))}")
    return fd


def lock_held(path: Path, *, private: bool = True) -> bool:
    """True when another process holds ``path``'s lock. Opens O_RDWR, never O_CREAT (lockf needs a writable fd);
    a lock it gets is released at once. The fd is closed on every path. Worker locks are private by default;
    the server explicitly keeps its existing lock-file policy with private=False."""
    _user_namespace()
    import fcntl
    try:
        fd = _open_lock(path, os.O_RDWR) if private else os.open(path, os.O_RDWR | NOFOLLOW)
    except OSError as e:
        raise CliError(NO, "the lock cannot be probed", f"{shown(path.name)}: {shown(os.strerror(e.errno))}") from None
    try:
        try:
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.EACCES):
                return True
            raise CliError(NO, "the lock cannot be probed",
                           f"{shown(path.name)}: {shown(os.strerror(e.errno))}") from None
        fcntl.lockf(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def take_lock(path: Path, what: str, *, private: bool = True) -> int:
    """Create (only the holder creates it) and lock ``path`` for this process's life; write ``pid start_time``.
    The fd stays open and is never opened twice: closing any fd on the file would drop a POSIX lock. A probe holds
    a free lock for microseconds, so EAGAIN is retried for 1 s before CONFLICT."""
    _user_namespace()
    import fcntl
    fd = (_open_lock(path, os.O_RDWR | os.O_CREAT) if private else
          os.open(path, os.O_RDWR | os.O_CREAT | NOFOLLOW, 0o600))
    deadline = time.monotonic() + 1.0
    while True:
        try:
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError as e:
            if e.errno not in (errno.EAGAIN, errno.EACCES) or time.monotonic() > deadline:
                os.close(fd)
                raise CliError(CONFLICT, f"{what} did not start", f"{what} is already running") from None
            time.sleep(0.05)
    try:
        start = process_start(os.getpid())
        if start is None:
            raise CliError(NO, f"{what} did not start", "the process start time cannot be read")
        os.ftruncate(fd, 0)
        os.pwrite(fd, f"{os.getpid()} {start}\n".encode("ascii"), 0)
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextlib.contextmanager
def lifecycle(directory: Path):
    """Hold ``lifecycle.lock`` (lockf) for one start, stop or stale-record cleanup; wait up to 30 s for another.
    A nested use in this process reuses the held lock and opens no second fd: closing any fd on the file would drop
    the outer POSIX lock (r2 NIT 2)."""
    _user_namespace()
    import fcntl
    key = str(directory / "lifecycle.lock")
    if _HELD.get(key):
        _HELD[key] += 1
        try:
            yield
        finally:
            _HELD[key] -= 1
        return
    try:
        fd = os.open(directory / "lifecycle.lock", os.O_RDWR | os.O_CREAT | NOFOLLOW, 0o600)
    except PermissionError:
        # The owner removed the rights after local_dir checked the directory (task-e9e72bf7): the same refusal,
        # never a traceback. A directory that reads fine again names the lock file itself.
        problem = _dir_problem(directory, private=True)
        if problem:
            raise _dir_refused(directory, problem) from None
        raise _dir_refused(directory / "lifecycle.lock", "cannot be opened for writing", lock_file=True) from None
    try:
        deadline = time.monotonic() + LIFECYCLE_WAIT
        while True:
            try:
                fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                if e.errno not in (errno.EAGAIN, errno.EACCES) or time.monotonic() > deadline:
                    raise CliError(CONFLICT, "the server lifecycle is busy",
                                   "another server start or stop is still running", ("server", "status")) from None
                time.sleep(0.1)
        _HELD[key] = 1
        try:
            yield
        finally:
            _HELD.pop(key, None)
    finally:
        os.close(fd)


def read_lock_owner(path: Path, *, private: bool = True) -> tuple[int, str] | None:
    """``(pid, start_time)`` the holder wrote, or None when the content is not that form."""
    _user_namespace()
    try:
        fd = _open_lock(path, os.O_RDONLY) if private else os.open(path, os.O_RDONLY | NOFOLLOW)
    except (OSError, CliError):
        return None
    try:
        text = os.read(fd, 256).decode("ascii", "replace").split()
    finally:
        os.close(fd)
    if len(text) != 2 or not text[0].isdigit():
        return None
    return int(text[0]), text[1]


def process_start(pid: int) -> str | None:
    """A pid's start time as a token that changes when the pid is reused: Linux ``/proc/<pid>/stat`` field 22 (clock
    ticks since boot); macOS ``ps -o lstart=`` (seconds), joined without spaces. None when the pid is gone."""
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/stat", encoding="ascii") as f:
                return f.read().rsplit(")", 1)[1].split()[19]
        except (OSError, IndexError):
            return None
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = "_".join(out.stdout.split())
    return value or None


def socket_path(directory: Path) -> str:
    """The owner-only socket's full path, for lstat and messages. bind and connect never use it: AF_UNIX holds only
    104 (macOS) or 108 (Linux) bytes, so they use the short name inside ``in_dir`` (ceo 23:2xZ)."""
    return str(directory / SOCKET_NAME)


@contextlib.contextmanager
def in_dir(directory: Path):
    """Run the body with the checked local dir as the working directory, entered by an fd opened without following
    a link and checked again on that fd (this user's, no group or other bits); the previous working directory is
    restored by its fd. This lets bind and connect use the short name ``server.sock`` for any APUQ_HOME length.
    The CLI and the server child are single-threaded when they call it."""
    owner = _owner_flag(_user_namespace())
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    # The way back needs only search permission where O_PATH exists (Linux): a working dir mode 0311 must not
    # read as "nothing answers" while the server runs (CSO r3/r4 NIT on #117). Elsewhere it stays O_RDONLY.
    back = (os.O_PATH if hasattr(os, "O_PATH") else os.O_RDONLY) | getattr(os, "O_DIRECTORY", 0)
    try:
        here = os.open(".", back)
    except OSError:
        raise CliError(NO, "the server socket cannot be reached", "the current directory cannot be opened",
                       "run the command from a directory you can read") from None
    try:
        try:
            target = os.open(directory, flags | NOFOLLOW | owner)
        except OSError:
            raise CliError(NO, "the server socket cannot be reached", f"{shown(str(directory))} cannot be opened",
                           ("server", "status")) from None
        try:
            st = os.fstat(target)
            if st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise CliError(AUTH, "the APUQ state directory is refused",
                               f"{shown(str(directory))} changed after it was checked", ("server", "status"))
            os.fchdir(target)
        finally:
            os.close(target)
        try:
            yield
        finally:
            os.fchdir(here)
    finally:
        os.close(here)


def bind_owner_socket(directory: Path) -> tuple[socket.socket, int]:
    """Bind ``server.sock`` (0600, in the 0700 local dir) for credentialed calls (r2 C1). The caller holds
    server.lock, so a socket file left by a dead server (this user's) is removed first; anything else there is
    refused. Returns the listening socket and its inode, for cleanup by this instance only.

    The owner here is read by lstat in every mode: a socket cannot be opened (ENXIO), so it cannot get an O_NOATIME
    proof. That is safe because it sits in the local dir, which ``local_dir()`` proves 0700 and the caller's, and
    ``in_dir`` proves again before the bind, so no other user can plant a socket there. The same holds for
    server.lock (opened with ``private=False``) and lifecycle.lock."""
    _user_namespace()
    path = socket_path(directory)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    if st is not None:
        if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
            raise CliError(NO, "the server socket is refused", f"{shown(path)} is not a socket of yours",
                           f"remove {shown(path)}")
        os.unlink(path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        with in_dir(directory):
            sock.bind(SOCKET_NAME)
    except OSError:
        sock.close()
        raise CliError(NO, "the server socket was not created", f"{shown(path)} cannot be bound") from None
    except CliError:
        sock.close()
        raise
    finally:
        os.umask(old)
    os.chmod(path, 0o600)
    sock.listen(64)
    return sock, os.lstat(path).st_ino


def remove_owner_socket(directory: Path, inode: int) -> None:
    """Remove ``server.sock`` only while it is still the one this instance bound."""
    _user_namespace()
    path = directory / SOCKET_NAME
    try:
        if os.lstat(path).st_ino == inode:
            os.unlink(path)
    except OSError:
        pass


def check_owner_socket(directory: Path) -> str:
    """The socket path when it is a socket of this user, else exit 7 (no server) or a refusal. The owner is read by
    lstat in every mode, safe inside the proven 0700 local dir (see ``bind_owner_socket``)."""
    _user_namespace()
    path = socket_path(directory)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise CliError(UNREACHABLE, "no APUQ server answers", "the server socket does not exist",
                       ("server", "start")) from None
    if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
        raise CliError(NO, "the server socket is refused", f"{shown(path)} is not a socket of yours",
                       ("server", "stop"))
    return path



def _open_lock(path: Path, flags: int) -> int:
    """Open a private regular lock file, without following links or blocking on a FIFO (with the owner flag in
    kernel-proof mode)."""
    owner = _owner_flag(_user_namespace())
    try:
        fd = os.open(path, flags | NOFOLLOW | NONBLOCK | owner, 0o600)
    except OSError as error:
        raise CliError(NO, "the lock cannot be probed", f"{shown(path.name)}: {shown(os.strerror(error.errno))}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_nlink != 1:
            raise CliError(NO, "the lock is refused", f"{shown(path.name)} is not a private regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def worker_dir(queue: str, create: bool = False) -> Path:
    """Checked private worker directory. Read-only calls never create state."""
    from ..names import queue_problem
    if queue_problem(queue):
        raise CliError(NO, 'the worker queue is refused', 'queue must be a single safe path component')
    base = local_dir(create=create).parent
    root = base / 'workers'
    path = root / queue
    for directory in (root, path):
        if create:
            try:
                directory.mkdir(mode=0o700, exist_ok=True)
            except OSError:
                raise CliError(NO, 'the worker directory is refused', f'{shown(str(directory))} cannot be created') from None
        _check_dir(directory, private=True)
    return path


def _presence_path(queue: str, identity: str, suffix: str, create=False) -> Path:
    if not valid_identity(identity) or '/' in identity:
        raise CliError(NO, 'the worker identity is refused', 'identity must be a single safe path component')
    return worker_dir(queue, create=create) / (identity + suffix)


def _presence_problem(record, queue, identity):
    if not isinstance(record, dict) or set(record) != {'identity', 'queue', 'pid', 'started_at', 'state', 'last_error', 'exit_code'}:
        return 'it does not have the presence record fields'
    if record['identity'] != identity or record['queue'] != queue:
        return 'its identity or queue does not match its path'
    if type(record['pid']) is not int or record['pid'] <= 1:
        return 'its pid must be greater than 1'
    if not isinstance(record['started_at'], str) or not record['started_at'] or len(record['started_at']) > 128:
        return 'its process start time is missing'
    if record['state'] not in ('starting', 'running', 'stopped', 'failed'):
        return 'its state is unknown'
    if record['exit_code'] is not None and type(record['exit_code']) is not int:
        return 'its exit code is not an integer'
    error = record['last_error']
    if error is not None and (not isinstance(error, dict) or set(error) != {'reason_code', 'message', 'retry_after'}
            or error['reason_code'] not in ('limit', 'harness_error', 'timeout', 'stopped')
            or not isinstance(error['message'], str)
            or (error['retry_after'] is not None and not isinstance(error['retry_after'], str))):
        return 'its last error is not a reason, message and retry time'
    return None


def write_presence(queue: str, identity: str, record: dict) -> None:
    """Publish only the presence schema, with errors redacted and no credential fields."""
    from .out import redact
    path = _presence_path(queue, identity, '.json', create=True)
    problem = _presence_problem(record, queue, identity)
    if problem:
        raise CliError(NO, 'the worker record is refused', problem)
    safe = dict(record)
    if safe['last_error'] is not None:
        safe['last_error'] = {k: redact(v) if isinstance(v, str) else v
                              for k, v in safe['last_error'].items()}
    write_private(path, safe)


def read_presence(queue: str, identity: str) -> dict | None:
    """Read a private regular presence record without following links. None only if absent."""
    path = _presence_path(queue, identity, '.json')
    owner = _owner_flag(_user_namespace())
    try:
        fd = os.open(path, os.O_RDONLY | NOFOLLOW | NONBLOCK | owner)
    except FileNotFoundError:
        return None
    except OSError:
        raise CliError(NO, 'the worker record is refused', f'{shown(str(path))} cannot be opened') from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_nlink != 1:
            raise CliError(NO, 'the worker record is refused', f'{shown(str(path))} is not a private regular file')
        raw = os.read(fd, RECORD_MAX + 1)
        try:
            record = json.loads(raw)
        except (ValueError, UnicodeError):
            raise CliError(NO, 'the worker record is refused', f'{shown(str(path))} is not JSON') from None
        problem = _presence_problem(record, queue, identity)
        if len(raw) > RECORD_MAX or problem:
            raise CliError(NO, 'the worker record is refused', f'{shown(str(path))}: {shown(problem or "too large", False)}')
        return record
    finally:
        os.close(fd)


def worker_running(queue: str, identity: str) -> bool:
    """Probe from outside the worker; never call this from the lock holder itself."""
    return lock_held(_presence_path(queue, identity, '.lock'))


_PID_T_MAX = 2**31 - 1  # pid_t is a signed 32-bit int on Linux and macOS
_ANCESTOR_DEPTH = 64


def _proc_parent(pid: int) -> int | None:
    """Linux: ``pid``'s parent from ``/proc/<pid>/stat`` field 4. None when it cannot be read."""
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as f:
            return int(f.read().rsplit(")", 1)[1].split()[1])
    except (OSError, IndexError, ValueError):
        return None


def _ps_parents() -> dict[int, int]:
    """Off Linux: every pid's parent from ONE ``ps -A -o pid=,ppid=`` read (#159 r3 NIT-1: was one ps per level).
    A line that is not two integers is skipped; an empty map when ps cannot be run."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    table: dict[int, int] = {}
    for line in out.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0].isdigit() and fields[1].isdigit():
            table[int(fields[0])] = int(fields[1])
    return table


def _ancestors() -> set[int]:
    """Every ancestor of this process above pid 1 (the parent always), at most ``_ANCESTOR_DEPTH``: a record naming
    any of them is refused, not only the direct parent (#157 CSO NIT-1: worker -> harness -> shell -> apu)."""
    parent_of = _proc_parent if sys.platform.startswith("linux") else _ps_parents().get
    seen: set[int] = set()
    pid = os.getppid()
    while pid is not None and pid > 1 and pid not in seen and len(seen) < _ANCESTOR_DEPTH:
        seen.add(pid)
        pid = parent_of(pid)
    return seen


def signal_worker(queue: str, identity: str, sig=None) -> bool:
    """Signal one live worker only after record, lock pid and process birth agree.

    ``sig`` is SIGTERM (the default: `worker stop`), SIGSTOP or SIGCONT (`worker pause` and `resume`, J15 GAP-5);
    any other value is a ValueError before the record is read. False means absent or no longer locked. A changed
    record refuses, and so does a pid <= 1, a pid outside pid_t, this process or any ancestor of it, at the kill site
    itself, each with its own reason. The
    check-to-kill PID reuse window is the explicitly accepted HLD R7; no group is ever signalled. After SIGTERM the caller waits for worker_running to become false (up to 20 seconds).
    """
    import signal
    allowed = tuple(getattr(signal, name) for name in ('SIGTERM', 'SIGSTOP', 'SIGCONT') if hasattr(signal, name))
    sig = signal.SIGTERM if sig is None else sig
    if type(sig) not in (int, signal.Signals) or sig not in allowed:
        raise ValueError('signal_worker sends only SIGTERM, SIGSTOP or SIGCONT')
    record = read_presence(queue, identity)
    if record is None:
        return False
    path = _presence_path(queue, identity, '.lock')
    if not lock_held(path):
        return False
    owner = read_lock_owner(path)
    pid = record['pid']
    # The kill site keeps its own floor, whatever the record reader checked: os.kill(0) signals our own group,
    # os.kill(1) init, and macOS ps answers for pid 0 (kernel_task), so process_start alone does not stop it.
    # A pid outside pid_t would make os.kill raise OverflowError, and our parent is the shell that asked.
    # Each refusal names its real reason (#157 peer NIT-2), so an operator does not chase the lock for a bad pid.
    # Every reason is a literal at its raise, so the raw-echo guard sees only shown() (2147483647 is _PID_T_MAX).
    if type(pid) is not int or not 1 < pid <= _PID_T_MAX:
        raise CliError(NO, 'the worker was not signalled',
                       f'{shown(identity)} has no signallable pid (a worker pid is 2..2147483647)')
    if pid == os.getpid():
        raise CliError(NO, 'the worker was not signalled', f'{shown(identity)} names this apuq process')
    if pid in _ancestors():
        raise CliError(NO, 'the worker was not signalled',
                       f'{shown(identity)} names a parent of this apuq process (the shell or a runner above it)')
    if owner != (pid, record['started_at']) or process_start(pid) != record['started_at']:
        raise CliError(NO, 'the worker was not signalled',
                       f'{shown(identity)} process identity does not match its lock')
    try:
        os.kill(pid, sig)
    except (OSError, OverflowError):
        raise CliError(NO, 'the worker was not signalled', f'{shown(identity)} cannot be signalled') from None
    return True
