#!/usr/bin/env python3
"""Check release contents and, by default, the annotated tag of pyproject's version on main."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import tomllib


# Stale pre-release wording. "in progress" with a space is a status phrase anywhere; the hyphenated
# form is also the goal-file state name (`in-progress`, as in todo / in-progress / testing / blocked),
# so it counts as stale only on a Status or Version line.
STALE_README = re.compile(r'(?im)\bin progress\b|\bbeta\b|\bpre-release\b'
                          r'|^[^\n]*\b(?:status|version)\b[^\n]*\bin-progress\b')
STALE_METADATA = re.compile(r'(?i)\bin[ -]progress\b|\bbeta\b|\bpre-release\b')


def stale_readme(text):
    """True if the README still carries pre-release status wording."""
    return bool(STALE_README.search(text))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--repo', type=Path, default=Path(__file__).resolve().parents[1])
    p.add_argument('--ref', help='inspect committed files at this ref instead of working files')
    p.add_argument('--prepare', action='store_true', help='check contents only; never certify a tag/release')
    args = p.parse_args()
    def git(*parts):
        return subprocess.check_output(['git', '-C', str(args.repo), *parts], stderr=subprocess.DEVNULL).decode().strip()
    def read(name):
        if args.ref:
            return git('show', args.ref+':'+name)
        return (args.repo/name).read_text()
    checks = {}
    version = ''
    try:
        project = tomllib.loads(read('pyproject.toml'))['project']
        version = project.get('version') or ''
        checks['version'] = bool(re.fullmatch(r'\d+\.\d+\.\d+', version))
        checks['package_metadata'] = not STALE_METADATA.search(json.dumps(project))
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError):
        checks['version'] = checks['package_metadata'] = False
    try:
        readme = read('README.md')
        checks['readme'] = bool('v' + '.'.join(version.split('.')[:2]) in readme and 'CHANGELOG.md' in readme and
            not stale_readme(readme))
        notes = read('CHANGELOG.md')
        checks['release_notes'] = bool(version) and f'\n## {version}\n' in notes and 'Known limits' in notes
    except (OSError, subprocess.CalledProcessError):
        checks['readme'] = checks.get('readme', False)
        checks['release_notes'] = False
    if not args.prepare:
        try:
            head = git('rev-parse', args.ref or 'HEAD')
            checks['tag'] = (git('cat-file', '-t', f'refs/tags/v{version}') == 'tag' and
                             git('rev-parse', f'refs/tags/v{version}^{{}}') == head)
            subprocess.run(['git', '-C', str(args.repo), 'merge-base', '--is-ancestor', head,
                            'refs/remotes/origin/main'], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            checks['on_main'] = True
            checks['clean'] = bool(args.ref) or not git('status', '--porcelain', '--untracked-files=no')
        except subprocess.CalledProcessError:
            checks['tag'] = checks.get('tag', False)
            checks['on_main'] = False
    print(json.dumps({'mode': 'preparation' if args.prepare else 'release', 'version': version, 'checks': checks,
                      'result': 'pass' if all(checks.values()) else 'fail'}, sort_keys=True))
    return 0 if all(checks.values()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
