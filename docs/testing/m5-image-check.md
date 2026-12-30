# Native M5 image acceptance

On the maintainer's M5, install Docker Desktop and Python 3. From the reviewed commit:

```sh
set -eu
python3 tools/m5-image-check.py
```

The runner checks the Docker engine is arm64, checks the Dockerfile, and performs a
new native arm64 build with `--iidfile` in a fresh temporary directory. Every later
Docker invocation uses that exact image ID, never a reusable tag. A failed build or
prerequisite exits before any acceptance checks. It records the result only after
checked container/volume removal and a read-back confirming neither remains.
A cleanup error exits nonzero and names the scoped resource prefix for recovery.

Checks: image and actual runtime UID10001, serve help, read-only mounted hash-token
file, missing/invalid token401, authenticated200, queue write201, missingqueue404,
and persistence across restart on a named data volume. The bearer stays in memory,
never in argv or output. No registry push or AWS operation occurs. Successful output
and `.m5-image-result.json` identify the image from this run; a stale result file is
removed at startup. Save the JSON with `git rev-parse HEAD`.

Local Linux mapped-root help is not UID10001 or mounted-volume proof. This M5 runner
has not run in the pod. Vulnerability/layer scans and final-tag rebuild remain
separate gates. Never override the user or make the volume world-writable to pass.

## Local kind AWS walkthrough

Prerequisites: Docker Desktop on M5, kind, kubectl, Python3 and jsonschema. From the
reviewed repository root:

```sh
set -eu
python3 tools/m5-kind-check.py
```

The runner checks AWS examples, invokes a fresh successful M5 image build and its
runtime checks, then reads the image ID produced by that run. It refuses to touch
an existing cluster named apuq-review. It runs these exact kind operations:

```sh
kind create cluster --name apuq-review
# docker tag uses the new image ID from this run, never an old apuq:m5-check tag.
kind load docker-image --name apuq-review 000000000000.dkr.ecr.us-east-1.amazonaws.com/aws-marketplace/local/apuq:1.0.0
# The helper uses only --context kind-apuq-review.
kind delete cluster --name apuq-review
kind get clusters
```

The kind helper substitutes standard PVC storage and imagePullPolicy Never, creates
a hash-only Secret through stdin, tests token401/invalid401/auth200 and missingqueue404,
then deletes the Secret and restarts the Deployment. A new Pending pod must have a
matching-UID FailedMount event naming apuq-tokens/not found. Secret restoration and
port-forward cleanup are checked. The outer runner removes the cluster, verifies
absence and only then prints the kind verdict. Any cleanup error is nonzero; inspect
only the named local cluster and remove it before retrying. No registry push or AWS
operation occurs. Cluster deletion removes test PVC data; it is not an EBS retention
test. This walkthrough has not been executed in the agent pod.
