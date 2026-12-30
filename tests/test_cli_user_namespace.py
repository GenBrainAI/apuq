"""Unmapped owners must never be trusted as the caller (G101 CSO ruling)."""
import errno
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import pytest

from apuq.cli import local, secrets
from apuq.cli.out import CliError
from cli_harness import run, user_env
from quiet_env import quiet, quiet_start

NOT_PROVEN = 'is not proven yours (the kernel refused an owner open)'
OUTSIDE = "'/' is owned by a user outside this user namespace (its owner cannot be checked)"
ROOTFS = 'run the APUQ server outside the namespace, or in one whose root filesystem belongs to mapped ids'


def namespace(monkeypatch, mapping, uid=1000, overflow=65534):
    original = Path.read_text
    def read(path, *args, **kwargs):
        if str(path) == '/proc/self/uid_map':
            return mapping
        if str(path) == '/proc/sys/kernel/overflowuid':
            return str(overflow)
        return original(path, *args, **kwargs)
    monkeypatch.setattr(local.sys, 'platform', 'linux')
    monkeypatch.setattr(Path, 'read_text', read)
    monkeypatch.setattr(os, 'getuid', lambda: uid)


UNMAPPED_MAPS = [('', 65534), ('0 1000 1', 65534), ('0 1000 1', None)]  # None: the overflow uid is the caller's


def unmapped(monkeypatch, mapping, overflow):
    """An unmapped (kernel-proof) namespace over the real caller: the files tmp_path holds are really the caller's."""
    namespace(monkeypatch, mapping, os.getuid(), os.getuid() if overflow is None else overflow)
    assert local._user_namespace()[0] == 'kernel-proof'


def kernel_refuses(monkeypatch):
    """Every owner open (O_NOATIME) gets EPERM, as the kernel answers a caller that does not own the inode."""
    original = os.open
    def guarded(path, flags, *args, **kwargs):
        if flags & getattr(os, 'O_NOATIME', 0):
            raise PermissionError(errno.EPERM, 'Operation not permitted')
        return original(path, flags, *args, **kwargs)
    monkeypatch.setattr(os, 'open', guarded)


def existing_state(tmp_path):
    (tmp_path / 'home').mkdir(mode=0o700)
    for name in ('token', 'record', 'log', 'lock', 'token+apuq-home'):
        (tmp_path / name).touch(mode=0o600)


def unmapped_calls(tmp_path):
    return {
        'state': lambda: local.local_dir(),
        'create': lambda: local.local_dir(create=True),
        'token': lambda: secrets.check_file(tmp_path / 'token'),
        'record': lambda: local.read_record(tmp_path / 'record'),
        'socket': lambda: local.check_owner_socket(local.local_dir()),
        'log': lambda: local.open_private_append(tmp_path / 'log'),
    }


@pytest.mark.skipif(not hasattr(os, 'O_NOATIME'), reason='Linux O_NOATIME only')
@pytest.mark.parametrize('mapping,overflow', UNMAPPED_MAPS)
@pytest.mark.parametrize('operation', ['state', 'create', 'token', 'record', 'socket', 'log'])
def test_unmapped_caller_refused_before_io(tmp_path, monkeypatch, mapping, overflow, operation):
    unmapped(monkeypatch, mapping, overflow)
    existing_state(tmp_path)
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / ('absent' if operation == 'create' else 'home')))
    before = sorted(tmp_path.iterdir())
    kernel_refuses(monkeypatch)
    with pytest.raises(CliError) as error:
        unmapped_calls(tmp_path)[operation]()
    assert error.value.code == (1 if operation == 'record' else 4)  # a refused record is NO, as before
    assert sorted(tmp_path.iterdir()) == before, 'refusal must precede file creation'


@pytest.mark.skipif(not hasattr(os, 'O_NOATIME'), reason='Linux O_NOATIME only')
@pytest.mark.parametrize('mapping,overflow', UNMAPPED_MAPS)
@pytest.mark.parametrize('operation', ['state', 'create', 'token', 'record', 'socket', 'log'])
def test_unmapped_caller_proven_over_own_files_passes(tmp_path, monkeypatch, mapping, overflow, operation):
    """The new positive: the kernel proves the caller-owned files, so the #125 blanket refusal is gone."""
    unmapped(monkeypatch, mapping, overflow)
    existing_state(tmp_path)
    (tmp_path / 'record').unlink()
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / ('absent' if operation == 'create' else 'home')))
    try:
        result = unmapped_calls(tmp_path)[operation]()
    except CliError as error:
        assert operation == 'socket' and error.code == 7, 'a proven caller must not be refused'
        return
    if operation == 'log':
        os.close(result)


@pytest.mark.skipif(not hasattr(os, 'O_NOATIME'), reason='Linux O_NOATIME only')
def test_overflow_ancestor_diagnostic_from_open_fd(tmp_path, monkeypatch):
    namespace(monkeypatch, '1000 1000 1')
    original = os.fstat
    def foreign_directory(fd):
        st = original(fd)
        if not stat.S_ISDIR(st.st_mode):
            return st
        fields = list(st)
        fields[0], fields[4], fields[5] = stat.S_IFDIR | 0o755, 65534, 0
        return os.stat_result(fields)
    monkeypatch.setattr(os, 'fstat', foreign_directory)
    with pytest.raises(CliError) as error:
        local._check_chain(tmp_path / 'local')
    assert (error.value.code, error.value.because, error.value.try_) == (4, OUTSIDE, ROOTFS)


def test_initial_namespace_foreign_owner_still_refused(tmp_path, monkeypatch):
    namespace(monkeypatch, '0 0 4294967295')
    link = os.readlink
    monkeypatch.setattr(os, 'readlink', lambda path, *args, **kwargs:  # also where this test runs in a container
                        local.INITIAL_USER_NS if str(path) == '/proc/self/ns/user' else link(path, *args, **kwargs))
    original = os.fstat
    def foreign_directory(fd):
        st = original(fd)
        if not stat.S_ISDIR(st.st_mode):
            return st
        fields = list(st)
        fields[0], fields[4], fields[5] = stat.S_IFDIR | 0o755, 65534, 0
        return os.stat_result(fields)
    monkeypatch.setattr(os, 'fstat', foreign_directory)
    with pytest.raises(CliError) as error:
        local._check_chain(tmp_path / 'local')
    assert error.value.code == 4
    assert error.value.because == "'/' is owned by another user"


def in_namespace(env, flag):
    if not sys.platform.startswith('linux') or not shutil.which('unshare'):
        pytest.skip('Linux unshare is not available')
    with quiet_start():
        probe = quiet(subprocess.run(['unshare', flag, 'true'], capture_output=True, text=True, timeout=10))
    if probe.returncode:
        pytest.skip('unshare is not permitted by this environment')
    return run(env, 'server', 'status', prefix=('unshare', flag), timeout=30)


@pytest.mark.parametrize('flag,because', [('-U', OUTSIDE), ('--map-current-user', OUTSIDE)])
def test_real_namespace_status(tmp_path, flag, because):
    env = user_env(tmp_path)
    Path(env['APUQ_HOME']).mkdir(mode=0o700)
    result = in_namespace(env, flag)
    assert result.returncode == 4, 'namespace status must refuse ownership'
    assert 'because: ' + because in result.stderr.splitlines(), 'wrong namespace diagnostic'


def test_status_known_negatives(tmp_path):
    env = user_env(tmp_path)
    outside = run(env, 'server', 'status')
    assert outside.returncode == 7, 'absent home outside namespace must report no server'
    Path(env['APUQ_HOME']).mkdir(mode=0o700)
    outside = run(env, 'server', 'status')
    assert outside.returncode == 7, 'trusted empty home must report no server'
    Path(env['APUQ_HOME']).rmdir()
    absent = in_namespace(env, '--map-current-user')
    assert absent.returncode == 7, 'mapped caller with absent home must report no server'


@pytest.mark.skipif(not hasattr(os, 'O_NOATIME'), reason='Linux O_NOATIME only')
@pytest.mark.parametrize('operation', ['token_stat', 'lock', 'token_store'])
def test_unmapped_low_level_owners_refused(tmp_path, monkeypatch, operation):
    """lifecycle.lock has no owner decision of its own (its directory is the proven local dir), so it is covered
    by the positive in test_cli_userns_noatime.py, not here."""
    unmapped(monkeypatch, '', 65534)
    existing_state(tmp_path)
    before = sorted(tmp_path.iterdir())
    kernel_refuses(monkeypatch)
    with pytest.raises(CliError) as error:
        if operation == 'token_stat':
            secrets.check_file(tmp_path / 'token')
        elif operation == 'lock':
            local.take_lock(tmp_path / 'lock', 'test')
        else:
            with secrets._file_store(tmp_path / 'token', tmp_path):
                pytest.fail('unproven token store entered')
    assert error.value.code == (1 if operation == 'lock' else 4)  # a refused lock is NO, as before
    assert sorted(tmp_path.iterdir()) == before


def test_macos_does_not_read_linux_proc(tmp_path, monkeypatch):
    monkeypatch.setattr(local.sys, 'platform', 'darwin')
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'absent'))
    def no_proc(*args, **kwargs):
        pytest.fail('macOS must not read Linux proc metadata')
    monkeypatch.setattr(Path, 'read_text', no_proc)
    assert local.local_dir() == tmp_path / 'absent' / 'local'
    assert secrets.check_file(tmp_path / 'absent-token') is None


@pytest.mark.skipif(not hasattr(os, 'O_NOATIME'), reason='Linux O_NOATIME only')
def test_unreadable_mapping_refuses(tmp_path, monkeypatch):
    """Unreadable /proc selects kernel-proof mode; only an unproven element refuses."""
    monkeypatch.setattr(local.sys, 'platform', 'linux')
    original = Path.read_text
    def denied(path, *args, **kwargs):
        if str(path).startswith('/proc/'):
            raise PermissionError
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', denied)
    assert local._user_namespace() == ('kernel-proof', None)
    (tmp_path / 'home').mkdir(mode=0o700)
    monkeypatch.setenv('APUQ_HOME', str(tmp_path / 'home'))
    kernel_refuses(monkeypatch)
    with pytest.raises(CliError) as error:
        local.local_dir()
    assert error.value.code == 4
    assert error.value.because == "'/' " + NOT_PROVEN, 'with the overflow uid unknown, a uid-0 root is not proven'


def test_local_server_readme_commands_resolve(tmp_path):
    import shlex
    readme = (Path(__file__).resolve().parents[1] / 'README.md').read_text()
    section = readme.split('## Run a local server\n', 1)[1].split('## Upgrading', 1)[0]
    commands = [line for line in section.splitlines() if line.startswith('apuq ')]
    assert len(commands) == 9, 'local server guide commands missing'  # + #141 lease/refusals/show block
    env = user_env(tmp_path)
    for line in commands:
        words = shlex.split(line.split(' < ', 1)[0], comments=True)[1:]  # a '# ...' note is not an argument
        result = run(env, *words, '--help')
        assert result.returncode == 0, 'documented command does not resolve through --help'
        assert 'usage:' in result.stdout.lower(), 'help did not return command usage'
    bad = run(env, 'server', 'nonexistent-command', '--help')
    assert bad.returncode == 2, 'unknown-command control did not fail'


@pytest.mark.skipif(not hasattr(os, 'O_NOATIME'), reason='Linux O_NOATIME only')
def test_token_fd_closes_if_namespace_check_becomes_unreadable(tmp_path, monkeypatch):
    """The second check fails by a refused owner proof: the open (O_NOATIME) succeeded, but the fd shows another
    uid (a CAP_FOWNER holder), so the fd is closed and refused."""
    path = tmp_path / 'token'
    path.touch(mode=0o600)
    st = path.stat()
    unmapped(monkeypatch, '', 65534)
    opened = []
    original = os.open
    def record_open(*args, **kwargs):
        fd = original(*args, **kwargs)
        opened.append((fd, args[1]))
        return fd
    original_fstat = os.fstat
    def foreign(fd):
        fields = list(original_fstat(fd))
        fields[4] = os.getuid() + 1
        return os.stat_result(fields)
    monkeypatch.setattr(os, 'open', record_open)
    monkeypatch.setattr(os, 'fstat', foreign)
    with pytest.raises(CliError) as error:
        secrets._open_checked(path, os.O_RDONLY, st)
    assert error.value.because.endswith('is owned by another user')
    assert len(opened) == 1 and opened[0][1] & os.O_NOATIME
    opened = [fd for fd, _ in opened]
    with pytest.raises(OSError):
        os.fstat(opened[0])


@pytest.mark.skipif(not hasattr(os, 'O_NOATIME'), reason='Linux O_NOATIME only')
def test_unmapped_record_publish_refuses_before_serialization(tmp_path, monkeypatch):
    unmapped(monkeypatch, '', 65534)
    kernel_refuses(monkeypatch)
    serialized = []
    class Record:
        def serialized(self):
            serialized.append(True)
            return b'private record bytes'
    with pytest.raises(CliError) as error:
        local.publish_record(tmp_path / 'server.json', Record())
    assert error.value.code == 4 and error.value.because.endswith(NOT_PROVEN)
    assert not serialized, 'ownership must be checked before revealing record bytes'
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('platform', ['darwin', 'win32'])
def test_token_namespace_guard_does_not_import_posix_local_elsewhere(monkeypatch, platform):
    import builtins
    original = builtins.__import__
    def no_local(name, *args, **kwargs):
        if name == 'local':
            raise AssertionError('non-Linux token path must not import POSIX local module')
        return original(name, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(secrets.sys, 'platform', platform)
        patch.setattr(builtins, '__import__', no_local)
        secrets._check_user_namespace()
