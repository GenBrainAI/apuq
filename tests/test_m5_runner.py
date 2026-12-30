"""Failure injection for the manual M5 runner without Docker or provider calls."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from quiet_env import QuietEnv, quiet, quiet_start

ROOT = Path(__file__).resolve().parents[1]


def test_failed_build_never_runs_acceptance_on_a_stale_image(tmp_path):
    (tmp_path / 'tools').mkdir()
    for name in ('m5-image-check.py', 'check-image.py'):
        shutil.copyfile(ROOT / 'tools' / name, tmp_path / 'tools' / name)
    shutil.copyfile(ROOT / 'Dockerfile', tmp_path / 'Dockerfile')
    (tmp_path / '.m5-image-result.json').write_text('{"stale":true}')
    fake = tmp_path / 'docker'
    fake.write_text('#!' + sys.executable + '\n' + '''import json, pathlib, sys
p = pathlib.Path(__file__).with_name('calls.jsonl')
with p.open('a') as f: f.write(json.dumps(sys.argv[1:]) + '\\n')
if sys.argv[1] == 'info': print('arm64')
elif sys.argv[1] == 'build': raise SystemExit(37)
else: raise SystemExit(99)
''')
    fake.chmod(0o755)
    with quiet_start():
        result = quiet(subprocess.run(
            [sys.executable, str(tmp_path / 'tools/m5-image-check.py')],
            env=QuietEnv({**os.environ, 'PATH': str(tmp_path) + os.pathsep + os.environ['PATH']}),
            capture_output=True, text=True))
    assert result.returncode != 0
    calls = [json.loads(line) for line in (tmp_path / 'calls.jsonl').read_text().splitlines()]
    assert [args[0] for args in calls] == ['info', 'build']
    assert '--iidfile' in calls[1]
    assert not (tmp_path / '.m5-image-result.json').exists()
    assert 'volume_write_and_restart' not in result.stdout


# security-review CSO-CHANGES on apuq#19: only /data may belong to the app uid.

def check_image(dockerfile):
    r = subprocess.run([sys.executable, str(ROOT / 'tools' / 'check-image.py'), str(dockerfile)],
                       capture_output=True, text=True)
    return r.returncode, json.loads(r.stdout)['checks']


def test_dockerfile_chowns_only_data():
    code, checks = check_image(ROOT / 'Dockerfile')
    assert code == 0 and checks['chown_only_data'] is True


def test_known_negative_a_chown_onto_root_or_etc_fails(tmp_path):
    text = (ROOT / 'Dockerfile').read_text()
    for bad in ('COPY --from=builder --chown=10001:10001 /runtime/ /',            # the old line
                'COPY --from=builder --chown=10001:10001 /runtime/etc/apuq /etc/apuq',
                'ADD --chown=10001 app.tar /opt/apuq'):
        f = tmp_path / 'Dockerfile'
        f.write_text(text.replace('USER 10001', bad + '\nUSER 10001'))
        code, checks = check_image(f)
        assert code == 1 and checks['chown_only_data'] is False, bad


def fake_docker(tmp_path, owners):
    """A docker stand-in that builds, inspects and runs just far enough to reach the ownership check."""
    (tmp_path / 'tools').mkdir()
    for name in ('m5-image-check.py', 'check-image.py'):
        shutil.copyfile(ROOT / 'tools' / name, tmp_path / 'tools' / name)
    shutil.copyfile(ROOT / 'Dockerfile', tmp_path / 'Dockerfile')
    image = 'sha256:' + 'c' * 64
    fake = tmp_path / 'docker'
    fake.write_text('#!' + sys.executable + '\n' + f'''import json, pathlib, sys
a = sys.argv[1:]
with pathlib.Path(__file__).with_name('calls.jsonl').open('a') as f: f.write(json.dumps(a) + '\\n')
if a[0] == 'info': print('arm64')
elif a[0] == 'build': pathlib.Path(a[a.index('--iidfile') + 1]).write_text({image!r})
elif a[:2] == ['image', 'inspect']: print(json.dumps([{{"Id": {image!r}, "Architecture": "arm64", "Config": {{"User": "10001"}}}}]))
elif a[0] == 'run' and 'getuid' in a[-1]: print('10001')
elif a[0] == 'run' and 'st_uid' in a[-1]: print(json.dumps({owners!r}))
else: raise SystemExit(99)
''')
    fake.chmod(0o755)
    with quiet_start():
        result = quiet(subprocess.run(
            [sys.executable, str(tmp_path / 'tools/m5-image-check.py')],
            env=QuietEnv({**os.environ, 'PATH': str(tmp_path) + os.pathsep + os.environ['PATH']}),
            capture_output=True, text=True))
    calls = [json.loads(line) for line in (tmp_path / 'calls.jsonl').read_text().splitlines()]
    return result, calls


ROOT_OWNED = {"/": 0, "/etc": 0, "/etc/apuq": 0, "/usr": 0, "/opt/apuq": 0, "/data": 10001}


def test_known_negative_etc_owned_by_the_app_uid_is_refused_before_any_container(tmp_path):
    result, calls = fake_docker(tmp_path, {**ROOT_OWNED, "/etc": 10001})   # what the old COPY produced
    assert result.returncode != 0 and 'system paths must be owned by uid 0' in result.stderr
    assert not any('serve' in c for c in calls) and not any(c[:2] == ['run', '-d'] for c in calls)
    assert not (tmp_path / '.m5-image-result.json').exists()


def test_known_negative_data_not_owned_by_the_app_uid_is_refused(tmp_path):
    result, _ = fake_docker(tmp_path, {**ROOT_OWNED, "/data": 0})
    assert result.returncode != 0 and '/data must be owned by uid 10001' in result.stderr


def test_correct_ownership_passes_the_check_and_moves_on(tmp_path):
    result, calls = fake_docker(tmp_path, ROOT_OWNED)
    assert 'must be owned' not in result.stderr
    assert any(c[-2:] == ['serve', '--help'] for c in calls)   # reached the next step (the fake stops there)
