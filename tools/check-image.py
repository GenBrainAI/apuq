#!/usr/bin/env python3
"""Check Dockerfile prerequisites; does not certify a built image."""
import argparse
import json
import re
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('dockerfile', nargs='?', default='Dockerfile')
args = parser.parse_args()
lines = Path(args.dockerfile).read_text().splitlines()
froms = [line.strip() for line in lines if re.match(r'^\s*FROM\s', line, re.I)]
final_stage = lines[max(i for i, line in enumerate(lines) if re.match(r'^\s*FROM\s', line, re.I)) + 1:] if froms else []
users = [line.split(None, 1)[1].strip() for line in final_stage if re.match(r'^\s*USER\s', line, re.I)]
# Every --chown in the final stage must target /data (or below it): a --chown onto /, /etc, /usr or
# /opt hands system paths to the app uid.
chowned = [line.split()[-1] for line in final_stage
           if re.match(r'^\s*(COPY|ADD)\s', line, re.I) and re.search(r'--chown[= ]', line, re.I)]
checks = {
    'base_digest': bool(froms) and all(re.fullmatch(r'FROM\s+\S+@sha256:[0-9a-f]{64}(?:\s+AS\s+[A-Za-z0-9_-]+)?', line, re.I) for line in froms),
    'final_user_10001': bool(users) and users[-1] == '10001',
    'chown_only_data': all(re.fullmatch(r'/data(?:/\S*)?', dest) for dest in chowned),
}
print(json.dumps({'checks': checks, 'scope': 'Dockerfile prerequisites only'}, indent=2))
raise SystemExit(0 if all(checks.values()) else 1)
