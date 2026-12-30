"""Where a token lives: the OS keychain (built-in ``keyring`` backends only) or ``APU_TOKEN_FILE`` (HLD §4).

No token is ever typed, printed, put on argv or logged, and no token reaches an error message. A token in memory is
a ``Secret`` whose repr is constant, so a traceback rendered with its locals (``capture_locals``) cannot show it
(apuq #117 CSO B4). With no allowed keychain and no ``APU_TOKEN_FILE`` the answer is exit 4; there is no silent file
fallback.

A credential belongs to one state directory (r2 C6): a keychain entry's account names the resolved local dir's
digest, and a token file is bound to one home by its sidecar ``<file>+apuq-home``, which also serves as the lock
under which the file changes. A token is always published whole: written to a 0600 temp file in the same directory
and then linked (new) or renamed (fill, reset) into place (r2 C7)."""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import os
from pathlib import Path
import secrets as _random
import stat
import sys
import time

from ..bearer import TOKEN_PATTERN
from ..names import shown
from .out import AUTH, CliError

SERVICE = "apuq"
TARGET = "local"
OWNER = "owner"
TOKEN_FILE_ENV = "APU_TOKEN_FILE"
BACKEND_ENV = "PYTHON_KEYRING_BACKEND"
OWNER_ENTRY = f"{SERVICE} {TARGET}/<state dir>/{OWNER}"  # how a message names the keychain entry
SIDECAR_SUFFIX = "+apuq-home"  # '+' is outside the identity alphabet, so no worker file <file>.<identity> clashes
STORE_WAIT = 30.0
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
NONBLOCK = getattr(os, "O_NONBLOCK", 0)
# The keychains P0 accepts, per platform, as (module, class) of keyring's own built-in backends: macOS Keychain,
# Secret Service, KWallet, Windows Credential Locker. APUQ imports these modules itself and never asks keyring to
# choose (keyring.get_keyring loads whatever PYTHON_KEYRING_BACKEND, keyringrc.cfg or a plugin names; CSO B2).
BUILTIN_BACKENDS = {
    "darwin": (("keyring.backends.macOS", "Keyring"),),
    "linux": (("keyring.backends.SecretService", "Keyring"), ("keyring.backends.kwallet", "DBusKeyring")),
    "win32": (("keyring.backends.Windows", "WinVaultKeyring"),),
}


class Secret:
    """A token in memory. Its repr and str are constant; ``reveal()`` is called only where the value is sent or
    written, never bound to a local name."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "<secret>"

    __str__ = __repr__


def _platform() -> str:
    return "linux" if sys.platform.startswith("linux") else sys.platform


def keychain():
    """An allowed built-in keychain backend that can run here, or None.

    ``PYTHON_KEYRING_BACKEND``, when set, is compared as a string with the allowed names: a name outside them (fail,
    null, a plaintext backend, any module path) means no keychain, and that module is never imported. keyring's own
    selection, its config file and its plugins are never consulted. The class is checked by identity: it is the
    attribute of the built-in module APUQ imported, defined in that module."""
    candidates = BUILTIN_BACKENDS.get(_platform(), ())
    chosen = os.environ.get(BACKEND_ENV)
    if chosen is not None:
        candidates = tuple(c for c in candidates if f"{c[0]}.{c[1]}" == chosen.strip())
    for module_name, class_name in candidates:
        try:
            module = importlib.import_module(module_name)
            backend_class = getattr(module, class_name)
            if not isinstance(backend_class, type) or backend_class.__module__ != module_name:
                continue
            if not backend_class.priority > 0:  # keyring's priority raises when the backend cannot run here
                continue
            return backend_class()
        except Exception:
            continue
    return None


def _windows_file_refusal() -> None:
    if sys.platform == "win32":
        raise CliError(AUTH, f"{TOKEN_FILE_ENV} is refused",
                       "the token-file owner/ACL check is not built for Windows yet",
                       f"unset {TOKEN_FILE_ENV} to use the Windows Credential Locker")


def _check_user_namespace():
    """The owner-check mode on Linux (see ``local._user_namespace``), None elsewhere. Do not import the POSIX
    local-server module on Windows token/keychain paths."""
    if not sys.platform.startswith("linux"):
        return None
    from .local import _user_namespace
    return _user_namespace()


def _owner_flag(namespace) -> int:
    """``O_NOATIME`` in Linux kernel-proof mode (the open proves the owner), else 0; never imports local elsewhere."""
    if namespace is None:
        return 0
    from .local import _owner_flag as flag
    return flag(namespace)


def owner_source() -> tuple[str, object]:
    """``("file", path)`` when ``APU_TOKEN_FILE`` is set (env wins over the keychain), else ``("keychain", backend)``."""
    _check_user_namespace()
    path = os.environ.get(TOKEN_FILE_ENV)
    if path:
        _windows_file_refusal()
        return "file", Path(path)
    backend = keychain()
    if backend is None:
        raise CliError(AUTH, "there is no place to keep the owner token", "no OS keychain is available",
                       f"set {TOKEN_FILE_ENV} to a 0600 file")
    return "keychain", backend


def _refused(path: Path, because: str) -> CliError:
    return CliError(AUTH, "the token file is refused", f"{shown(str(path))} {because}",
                    f"make {shown(str(path))} a regular file you own with mode 0600 (not a symlink)")


def _problem(st: os.stat_result) -> str | None:
    """Why a token file's stat is refused, or None: a regular file of this user with no group or other bits."""
    _check_user_namespace()
    if stat.S_ISLNK(st.st_mode):
        return "is a symlink"
    if not stat.S_ISREG(st.st_mode):
        return "is not a regular file"
    if st.st_uid != os.getuid():
        return "is owned by another user"
    if st.st_mode & 0o077:
        return "has group or other permission bits"
    return None


def check_file(path: Path) -> os.stat_result | None:
    """lstat rule: absent -> None; else the file must pass ``_problem``. In kernel-proof mode a shown uid can
    collide, so the decision is made on an fd opened with ``O_NOATIME`` (``_open_checked``), never on the lstat."""
    namespace = _check_user_namespace()
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        raise _refused(path, "cannot be checked") from None
    problem = _problem(st)
    if problem:
        raise _refused(path, problem)
    if _owner_flag(namespace):
        os.close(_open_checked(path, os.O_RDONLY, st))
    return st


def _open_checked(path: Path, flags: int, st: os.stat_result) -> int:
    """Open ``path`` without following a link and recheck the OPEN fd before any I/O: the same file (device and
    inode) as the lstat, still a regular file of this user with no group or other bits (CSO B3). The fd is closed
    on every refusal, an fstat failure included (r2 NIT 1). In kernel-proof mode the open carries ``O_NOATIME``:
    only the owner or a CAP_FOWNER holder gets it, so EPERM is "cannot be opened". The fstat uid check is enough
    against CAP_FOWNER: in a child namespace it covers only inodes whose uid is mapped there, and those show their
    true uid; in the initial namespace every uid shown is true."""
    owner = _owner_flag(_check_user_namespace())
    try:
        fd = os.open(path, flags | NOFOLLOW | NONBLOCK | owner)
    except OSError:
        raise _refused(path, "cannot be opened") from None
    try:
        now = os.fstat(fd)
    except OSError:
        now = None
    if now is None:
        problem = "cannot be checked"
    elif (now.st_dev, now.st_ino) != (st.st_dev, st.st_ino):
        problem = "changed after it was checked"
    else:
        try:
            problem = _problem(now)
        except CliError:
            os.close(fd)
            raise
    if problem:
        os.close(fd)
        raise _refused(path, problem)
    return fd


def _read_file(path: Path) -> Secret | None:
    """The token in ``path``: None when absent, ``Secret("")`` when empty. A malformed content is refused, and the
    content is dropped from every local before the refusal is raised (CSO B4)."""
    st = check_file(path)
    if st is None:
        return None
    fd = _open_checked(path, os.O_RDONLY, st)
    try:
        token = Secret(os.read(fd, 4099).decode("ascii", "replace").removesuffix("\n").removesuffix("\r"))
    finally:
        os.close(fd)
    if token.reveal() and not TOKEN_PATTERN.fullmatch(token.reveal()):
        raise _refused(path, "does not hold a token")
    return token


def _unlink_quietly(path: Path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _write_temp(path: Path, token: Secret) -> Path:
    """The whole token, written to a new 0600 temp file (``O_EXCL|O_NOFOLLOW``) beside ``path`` and synced: every
    short write is continued, and any failure removes the temp file and is raised outside the plaintext (r2 C7)."""
    _check_user_namespace()
    tmp = path.with_name(f"{path.name}.tmp-{_random.token_hex(8)}")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o600)
    except OSError:
        raise _refused(path, "cannot be created beside") from None
    failed = False
    try:
        view = memoryview((token.reveal() + "\n").encode("ascii"))
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    except Exception:
        failed = True
    finally:
        os.close(fd)
    view = None
    if failed:
        _unlink_quietly(tmp)
        raise _refused(path, "cannot be written")
    return tmp


def _publish_new(path: Path, token: Secret) -> None:
    """A new token file appears whole or not at all: the temp file is hard-linked to ``path``, which fails if
    anything is there by then."""
    tmp = _write_temp(path, token)
    try:
        os.link(tmp, path, follow_symlinks=False)
        outcome = None
    except FileExistsError:
        outcome = "changed after it was checked"
    except OSError:
        outcome = "cannot be created"
    finally:
        _unlink_quietly(tmp)
    if outcome:
        raise _refused(path, outcome)


def _publish_over(path: Path, token: Secret, empty_only: bool) -> None:
    """Replace the token file with a whole new one by ``os.replace``: the target is lstat-checked again just before
    (absent, or a 0600 regular file of this user; a symlink is refused; with ``empty_only``, still empty)."""
    tmp = _write_temp(path, token)
    try:
        st = check_file(path)
        if empty_only and (st is None or st.st_size):
            raise _refused(path, "changed after it was checked")
        os.replace(tmp, path)
    finally:
        _unlink_quietly(tmp)


def replace_file(path: Path, token: Secret) -> None:
    """Replace a token file whole (reset)."""
    check_file(path)
    _publish_over(path, token, empty_only=False)


def scope(directory) -> str:
    """The state directory's id: the first 16 hex digits of the SHA-256 of its resolved path (r2 C6)."""
    return hashlib.sha256(os.path.realpath(str(directory)).encode("utf-8")).hexdigest()[:16]


def _account(directory, identity: str) -> str:
    return f"{TARGET}/{scope(directory)}/{identity}"


def _sidecar(path: Path) -> Path:
    return path.with_name(path.name + SIDECAR_SUFFIX)


def _other_home() -> str:
    return "is bound to another APUQ home"


def _binding(raw: bytes, directory) -> str:
    """``bound`` (exactly this home's scope and a newline), ``unbound`` (empty, or an incomplete write of this home's
    own binding: no newline yet and a prefix of it) or ``other`` (anything else, refused; re-read D2)."""
    want = (scope(directory) + "\n").encode("ascii")
    if raw == want:
        return "bound"
    if not raw or (not raw.endswith(b"\n") and want.startswith(raw)):
        return "unbound"
    return "other"


def _write_binding(fd: int, side: Path, directory) -> None:
    """Write the whole binding at offset 0 (a short write is continued, a zero write fails) and fsync it; on any
    failure the sidecar is emptied again so it never keeps a partial binding (re-read D2)."""
    data = (scope(directory) + "\n").encode("ascii")
    failed = False
    try:
        done = 0
        while done < len(data):
            n = os.pwrite(fd, data[done:], done)
            if n <= 0:
                raise OSError("no progress")
            done += n
        os.ftruncate(fd, len(data))
        os.fsync(fd)
    except OSError:
        failed = True
    if failed:
        try:
            os.ftruncate(fd, 0)
        except OSError:
            pass
        raise _refused(side, "cannot be written")


@contextlib.contextmanager
def _file_store(path: Path, directory):
    """Hold the token file's store for one change: its sidecar, created 0600 or checked on the open fd, is locked
    (lockf) and must name this state directory (r2 C6, C7). A file another home bound is refused."""
    _check_user_namespace()
    import fcntl
    side = _sidecar(path)
    try:
        fd = os.open(side, os.O_RDWR | os.O_CREAT | os.O_EXCL | NOFOLLOW, 0o600)
    except FileExistsError:
        fd = None
    except OSError:
        raise _refused(side, "cannot be created") from None
    if fd is None:
        st = check_file(side)
        if st is None:
            raise _refused(side, "changed after it was checked")
        fd = _open_checked(side, os.O_RDWR, st)
    try:
        deadline = time.monotonic() + STORE_WAIT
        while True:
            try:
                fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise _refused(path, "is being changed by another APUQ command") from None
                time.sleep(0.1)
        state = _binding(os.pread(fd, 64, 0), directory)
        if state == "other":
            raise _refused(path, _other_home())
        if state == "unbound":
            _write_binding(fd, side, directory)
        yield
    finally:
        os.close(fd)


def _check_binding(path: Path, directory) -> None:
    """A read refuses a token file another home bound; a file with no sidecar yet is unbound."""
    side = _sidecar(path)
    st = check_file(side)
    if st is None:
        return
    fd = _open_checked(side, os.O_RDONLY, st)
    try:
        state = _binding(os.pread(fd, 64, 0), directory)
    finally:
        os.close(fd)
    if state == "other":
        raise _refused(path, _other_home())


def new_token() -> Secret:
    return Secret(_random.token_urlsafe(48))  # 64 characters, inside http.TOKEN_PATTERN


def _keychain_refused() -> CliError:
    return CliError(AUTH, "the keychain refused", f"the keychain entry {OWNER_ENTRY} cannot be read or written",
                    f"unlock the keychain, or set {TOKEN_FILE_ENV} to a 0600 file")


def _keychain_get(backend, account: str) -> Secret | None:
    """The entry as a Secret, None when absent; any backend failure is raised outside the backend's frames."""
    try:
        return _wrap(backend.get_password(SERVICE, account))
    except Exception:
        failed = True
    if failed:
        raise _keychain_refused()


def _wrap(value) -> Secret | None:
    return None if value is None else Secret(value)


def _directory(directory):
    if directory is None:
        from . import local
        directory = local.local_dir()
    return directory


def owner_token(reset: bool, digest_exists: bool, directory=None) -> Secret:
    """The owner token for ``server start``: kept where it lives, made there first when absent (or on ``reset``).

    The caller writes the digest only after this returns, so a keychain or file failure leaves no orphan digest.
    In the keychain, an entry gone while the tokens file still names an owner is exit 4, never a silent new owner.
    The credential is the one of ``directory`` (default: the checked local dir; r2 C6)."""
    kind, where = owner_source()
    directory = _directory(directory)
    if kind == "file":
        with _file_store(where, directory):
            if reset:
                token = new_token()
                replace_file(where, token)
                return token
            current = _read_file(where)
            if current is None:
                token = new_token()
                _publish_new(where, token)
                return token
            if not current.reveal():
                token = new_token()
                _publish_over(where, token, empty_only=True)
                return token
            return current
    account = _account(directory, OWNER)
    current = None if reset else _keychain_get(where, account)
    if current is not None:
        if not TOKEN_PATTERN.fullmatch(current.reveal()):
            raise CliError(AUTH, "the owner token is refused", "the keychain entry does not hold a token",
                           ("server", "start", "--reset-owner"))
        return current
    if digest_exists and not reset:
        raise CliError(AUTH, "the owner token is missing",
                       f"the tokens file names an owner but the keychain entry {OWNER_ENTRY} is gone",
                       ("server", "start", "--reset-owner"))
    token = new_token()
    failed = False
    try:
        where.set_password(SERVICE, account, token.reveal())
    except Exception:
        failed = True
    if failed:
        raise _keychain_refused()
    return token


def previous_owner(directory) -> Secret | None:
    """The valid owner token stored for ``directory`` now, or None (absent, empty, refused or unreadable): what
    ``restore_owner`` puts back if the digest cannot follow a change (r2 C5)."""
    try:
        kind, where = owner_source()
        if kind == "file":
            _check_binding(where, directory)
            token = _read_file(where)
        else:
            token = _keychain_get(where, _account(directory, OWNER))
    except CliError:
        return None
    return token if token is not None and TOKEN_PATTERN.fullmatch(token.reveal()) else None


def restore_owner(previous: Secret | None, directory) -> bool:
    """Put ``previous`` back as the owner token of ``directory``; nothing when there was none. Best effort: the
    caller is already reporting the failure that made this necessary. True when the previous token is in place
    again (or there was none to put back), False when putting it back failed (re-read D3)."""
    if previous is None:
        return True
    failed = False
    try:
        kind, where = owner_source()
        if kind == "file":
            with _file_store(where, directory):
                replace_file(where, previous)
        else:
            where.set_password(SERVICE, _account(directory, OWNER), previous.reveal())
    except Exception:
        failed = True
    del previous
    return not failed


def read_token(identity: str = OWNER, directory=None) -> Secret:
    """A stored token for ``identity`` (``APU_TOKEN_FILE``, or ``<file>.<identity>`` for a worker; else the
    keychain entry ``local/<state dir>/<identity>``). None stored is exit 4; a token file bound to another home is
    refused (r2 C6)."""
    _check_identity(identity)
    kind, where = owner_source()
    directory = _directory(directory)
    if kind == "file":
        _check_binding(where, directory)
        path = where if identity == OWNER else where.with_name(f"{where.name}.{identity}")
        _check_binding(path, directory)
        token = _read_file(path)
    else:
        token = _keychain_get(where, _account(directory, identity))
    if token is None or not TOKEN_PATTERN.fullmatch(token.reveal()):
        raise CliError(AUTH, "no token is stored for this identity", f"{shown(identity)} has no stored token",
                       ("server", "start") if identity == OWNER else "check the selected identity and its stored credential")
    return token


def _check_identity(identity: str, worker: bool = False) -> None:
    """Local identity names are single path components, even for keychain stores."""
    from ..names import identity_problem
    if identity_problem(identity) or "/" in identity or (worker and identity == OWNER):
        raise CliError(AUTH, "the identity is refused", "use a worker identity that is a single safe file name",
                       "check the selected identity and its stored credential")


def store_worker_token(identity: str, token: Secret, directory=None) -> None:
    """Publish a worker credential privately, replacing a prior issue atomically.

    Both the owner's store and this identity's store are bound to the selected home. Holding the owner's
    sidecar serializes issue/reissue with owner changes; the worker sidecar also protects direct reads.
    """
    _check_identity(identity, worker=True)
    if not isinstance(token, Secret) or not TOKEN_PATTERN.fullmatch(token.reveal()):
        raise CliError(AUTH, "the worker token is refused", "the issued credential does not hold a token")
    kind, where = owner_source()
    directory = _directory(directory)
    if kind == "file":
        path = where.with_name(f"{where.name}.{identity}")
        check_file(path)
        with _file_store(where, directory), _file_store(path, directory):
            if check_file(path) is None:
                _publish_new(path, token)
            else:
                replace_file(path, token)
        return
    failed = False
    try:
        where.set_password(SERVICE, _account(directory, identity), token.reveal())
    except Exception:
        failed = True
    if failed:
        raise _keychain_refused()
