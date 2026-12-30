# APUQ on EKS and ECS

These are review examples, not a Marketplace release or an AWS deployment claim.
Runtime, arm64 and vulnerability checks must pass before a release. EKS behavior
is tested on local kind using the M5 procedure below; that run is still pending.
ECS currently has offline schema validation and review only.

The versioned examples are [EKS manifests](examples/aws/eks.json) and an
[ECS CloudFormation task definition resource](examples/aws/ecs-task-definition.json).
Every application and initializer image is `<marketplace-ecr-path>/apuq:1.0.0`.
Replace the placeholder with the approved listing's ECR path, for example
`123456789012.dkr.ecr.us-east-1.amazonaws.com/aws-marketplace/REPLACE/apuq:1.0.0`
(use the actual lower-case repository name). No public image is substituted.
The task definition is CloudFormation `Type` plus `Properties`, **not** the
lower-case JSON accepted by `aws ecs register-task-definition`.

## Storage and identity prerequisites

APUQ uses SQLite WAL and one writer. EKS uses one replica, Recreate deployment,
and an EBS-backed ReadWriteOnce PVC. Provide an approved `apuq-ebs` StorageClass
using the EBS CSI driver, ext4, WaitForFirstConsumer and Retain reclaim policy.
The pod runs as UID/GID 10001 with fsGroup 10001. Back up the database using SQLite's
backup API; do not copy just a live `.db` file. There is no multi-writer HA claim.
SQLite documents the [WAL network-filesystem limitation](https://www.sqlite.org/wal.html).

ECS uses EC2, not Fargate: an existing retained EBS volume formatted with a local
filesystem is mounted at `/mnt/apuq-ebs`; its `data` directory must be owned by
10001:10001 with mode 0700. Give its designated ECS instance the custom attribute
`apuq-volume=apuq-data`. Run one task on that instance, stop the old task before
replacement, and preserve/reattach the EBS volume for recovery. The placement
constraint selects this host; it does not provision or mount EBS, enforce a singleton,
or provide failover. Do not substitute EFS/NFS or ephemeral task storage.
AWS documents [persistent EC2 bind mounts](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/bind-mount-examples.html).

## EKS configuration

Prepare a version-1 token document outside the repository:
`{"version":1,"identities":{"owner":"<SHA256-of-bearer>"}}`.
Keep the bearer in the client's secret store; the server receives only its SHA256.
Create Kubernetes Secret `apuq-tokens` in namespace `apuq`, key `tokens.json`,
from that document using your approved secret-delivery process. Do not put it in
an environment literal, ConfigMap, image or checked-in manifest. The Secret mount
is required, read-only and projects only that key at `/etc/apuq/tokens.json`.
Token rotation requires restarting the pod so the server reloads its hashes.
The ClusterIP service exposes no public endpoint; use an authenticated private
network or your approved TLS ingress. The example does not configure TLS.

After approved infrastructure, image access and secret provisioning exist, render
the image placeholder and apply `eks.json`. ECR pull authorization belongs to the
node/platform; this example does not grant IAM privileges. A missing Secret prevents
a new pod from starting and records `FailedMount` with `apuq-tokens` and `not found`.
Deleting a Secret does not reliably revoke an already-running pod: restart to test
missing-secret behavior, and rotate credentials for revocation.

## ECS configuration

Replace the example region/account, execution-role ARN and Secrets Manager secret ARN.
The Secrets Manager **SecretString** must be the complete version-1 hash document.
The execution role needs access to that exact secret (and its KMS key if applicable),
plus the approved image-pull permissions. No IAM policy is provisioned by these files.

ECS injects the secret by `Secrets.ValueFrom` into the short-lived `tokens-init`
container. It validates the document and atomically writes `/data/tokens.json` with
mode 0600; both containers run as UID 10001. The application waits for initializer
`SUCCESS`, then reads the file, never an environment value. No token value is a
literal in the definition. The generated hash file persists on the protected EBS
volume and is replaced at each task start; rotate by replacing the task. Initializer
failure keeps the application from starting. AWS describes [secret references and
sidecar file delivery](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/specifying-sensitive-data.html).
The ARM64 task example requires an ARM64 EC2 host and matching released image.

## Offline checks

Install `jsonschema` in your development environment, then from repository root:

```sh
python3 tools/check-aws.py
```

The checker validates all three image references, expected secret sources and mounts,
and ECS Properties against the vendored official AWS resource schema. It requires
no AWS credentials or network. Schema provenance is in
[tools/schemas/README.md](../tools/schemas/README.md). It does not prove that AWS
resources, permissions, image paths or storage exist, nor certify arbitrary manifests.
Secret initialization and deployment security require independent review before use.

For actual local behavior, run the [M5 kind walkthrough](testing/m5-image-check.md#local-kind-aws-walkthrough).
It retags the reviewed local image to a syntactically valid test-only Marketplace
path, loads it into kind, and sets imagePullPolicy Never; it never contacts ECR.
