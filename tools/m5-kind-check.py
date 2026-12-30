#!/usr/bin/env python3
"""Fresh M5 build followed by a scoped local kind test and checked cluster cleanup."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
NAME = 'apuq-review'
IMAGE = '000000000000.dkr.ecr.us-east-1.amazonaws.com/aws-marketplace/local/apuq:1.0.0'

def run(*args):
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def require_jsonschema():
    """tools/check-aws.py needs jsonschema; refuse with one named line before any kind or docker call."""
    if importlib.util.find_spec('jsonschema') is None:
        raise RuntimeError('missing prerequisite: jsonschema (install it in this interpreter: '
                           f'{sys.executable} -m pip install jsonschema)')


def main():
    result_file = ROOT / '.m5-kind-result.json'
    image_result = ROOT / '.m5-image-result.json'
    # Clear BOTH results first: an early refusal must never leave an older image result
    # that could be attached as this attempt's evidence (RQ-M5-day finding 3).
    result_file.unlink(missing_ok=True)
    image_result.unlink(missing_ok=True)
    require_jsonschema()
    if NAME in run('kind', 'get', 'clusters').splitlines():
        raise RuntimeError('existing apuq-review cluster: refuse to touch it')
    subprocess.run([sys.executable, 'tools/check-aws.py'], cwd=ROOT, check=True)
    subprocess.run([sys.executable, 'tools/m5-image-check.py'], cwd=ROOT, check=True, stdout=subprocess.DEVNULL)
    image_id = json.loads(image_result.read_text())['image_id']
    run('docker', 'tag', image_id, IMAGE)
    try:
        run('kind', 'create', 'cluster', '--name', NAME)
        run('kind', 'load', 'docker-image', '--name', NAME, IMAGE)
        spec = importlib.util.spec_from_file_location('kind_check', ROOT / 'tools/kind-aws-check.py')
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        verdict = helper.main()
    finally:
        run('kind', 'delete', 'cluster', '--name', NAME)
        if NAME in run('kind', 'get', 'clusters').splitlines():
            raise RuntimeError('cleanup failed: apuq-review cluster still exists')
    verdict['image_id'] = image_id
    verdict['cluster_cleanup'] = 'pass'
    result_file.write_text(json.dumps(verdict) + '\n')
    print(json.dumps(verdict))

if __name__ == '__main__':
    main()
