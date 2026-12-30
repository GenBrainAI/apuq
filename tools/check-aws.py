#!/usr/bin/env python3
"""Offline policy checks for the bundled AWS examples, not deployment certification."""
import argparse
import json
import re
from pathlib import Path
import jsonschema

ROOT = Path(__file__).resolve().parents[1]
IMAGE = re.compile(r'(?:<marketplace-ecr-path>|[0-9]{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com/aws-marketplace/[a-z0-9/_-]+)/apuq:1\.0\.0')
SECRET = re.compile(r'arn:aws:secretsmanager:[a-z0-9-]+:[0-9]{12}:secret:[A-Za-z0-9/_+=.@-]+')

def require(ok, message):
    if not ok:
        raise ValueError(message)

def walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)

def check(eks, ecs):
    images = []
    for document in (eks, ecs):
        for row in walk(document):
            for key in ('image', 'Image'):
                if key in row:
                    images.append(row[key])
                    require(isinstance(row[key], str) and IMAGE.fullmatch(row[key]), 'image must use Marketplace ECR path and apuq:1.0.0')
            require(row.get('kind') not in ('ConfigMap', 'Secret'), 'example must reference external Secret, never embed token data')
            require(not any(k in row for k in ('configMap', 'configMapRef', 'configMapKeyRef', 'env', 'envFrom', 'Environment', 'EnvironmentFiles')), 'literal/ConfigMap/environment token source is forbidden')
    require(len(images) == 3, 'expected exactly one EKS and two ECS image references')
    items = eks['items']
    dep = next(x for x in items if x['kind'] == 'Deployment')
    pod = dep['spec']['template']['spec']
    require(dep['spec']['replicas'] == 1 and dep['spec']['strategy']['type'] == 'Recreate', 'SQLite requires one writer and Recreate strategy')
    volumes = {v['name']: v for v in pod['volumes']}
    require(volumes['tokens'].get('secret', {}).get('secretName') == 'apuq-tokens' and volumes['tokens']['secret'].get('optional') is False, 'required Kubernetes Secret missing')
    require(volumes['data'].get('persistentVolumeClaim', {}).get('claimName') == 'apuq-data', 'persistent data PVC missing')
    mounts = {m['name']: m for m in pod['containers'][0]['volumeMounts']}
    require(mounts['tokens']['mountPath'] == '/etc/apuq' and mounts['tokens'].get('readOnly') is True, 'Secret must mount read-only at token path')
    require(mounts['data']['mountPath'] == '/data', 'data mount missing')
    require(ecs['Type'] == 'AWS::ECS::TaskDefinition', 'expected CloudFormation task resource')
    props = ecs['Properties']
    schema = json.loads((ROOT / 'tools/schemas/aws-ecs-taskdefinition.json').read_text())
    jsonschema.Draft7Validator(schema).validate(props)
    containers = {c['Name']: c for c in props['ContainerDefinitions']}
    init, app = containers['tokens-init'], containers['apuq']
    require(init['Essential'] is False and app['DependsOn'] == [{'ContainerName': 'tokens-init', 'Condition': 'SUCCESS'}], 'secret initializer must succeed first')
    require(len(init['Secrets']) == 1 and init['Secrets'][0]['Name'] == 'APUQ_TOKEN_DOCUMENT' and SECRET.fullmatch(init['Secrets'][0]['ValueFrom']), 'token document must reference Secrets Manager')
    require(not app.get('Secrets'), 'main must read token file, not environment')
    require(props['RequiresCompatibilities'] == ['EC2'] and props['Volumes'] == [{'Name': 'data', 'Host': {'SourcePath': '/mnt/apuq-ebs/data'}}], 'persistent EC2 EBS host mount required')
    for container in containers.values():
        require(container['User'] == '10001' and container['MountPoints'] == [{'SourceVolume': 'data', 'ContainerPath': '/data', 'ReadOnly': False}], 'UID/data mount mismatch')
    require('--tokens' in app['Command'] and app['Command'][app['Command'].index('--tokens') + 1] == '/data/tokens.json', 'application token file mismatch')
    return {'images': len(images), 'ecs_official_schema': 'pass', 'scope': 'offline example policy only'}

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--examples', type=Path, default=ROOT / 'docs/examples/aws')
    args = parser.parse_args()
    try:
        print(json.dumps(check(json.loads((args.examples / 'eks.json').read_text()), json.loads((args.examples / 'ecs-task-definition.json').read_text()))))
    except (ValueError, KeyError, StopIteration, TypeError, jsonschema.ValidationError) as error:
        # Do not print supplied values; a rejected fixture may contain a secret.
        print(json.dumps({'result': 'FAIL', 'error_type': type(error).__name__}))
        raise SystemExit(1)
