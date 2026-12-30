# Serving APUQ on Kubernetes

One `apuq serve`: a Deployment of 1 replica, a ClusterIP Service and a 1Gi PVC holding the SQLite
file. Nothing here creates a Secret or holds a token.

## Set the namespace, then apply

Every manifest says `namespace: NAMESPACE`, a placeholder that is not a valid namespace name, so an
unedited apply is refused. Put your namespace in first, for example:

```sh
NS=my-namespace
sed "s/NAMESPACE/$NS/" deploy/pvc.yaml deploy/service.yaml deploy/deployment.yaml | kubectl apply -f -
```

| file | object |
|---|---|
| `pvc.yaml` | PVC `apuq-data`, 1Gi, ReadWriteOnce: `/data/apuq.db` |
| `deployment.yaml` | Deployment `apuq`, 1 replica, `Recreate` (never two pods on the one volume) |
| `service.yaml` | Service `apuq`, ClusterIP, port 80 -> container 8080: `http://apuq.<namespace>.svc.cluster.local` |

Before applying, also fill in these two:

- **Image.** `deployment.yaml` has `image: REGISTRY/apuq:<sha>`, a placeholder for your
  registry. Build the repo's `Dockerfile` at the sha you deploy, push it where your cluster pulls
  from, and put that path in. The image runs as uid 10001 with
  `apuq serve --db /data/apuq.db --tokens /etc/apuq/tokens.json --host 0.0.0.0 --port 8080`
  (the Deployment repeats the same args; `tests/test_deploy.py` checks they match the CLI).
- **Route.** If you expose it outside the cluster, add one to Service `apuq` port 80;
  otherwise clients reach it in-cluster through the ClusterIP. Either way, every call needs a
  bearer token; only `/healthz` and FastAPI's `/docs` and `/openapi.json` answer without one.

The pod: non-root (uid/gid/fsGroup 10001), read-only root filesystem, all capabilities dropped,
no service-account token, `/data` (PVC) and `/tmp` (memory, 16Mi) the only writable paths.
Readiness and liveness probe `GET /healthz`. Requests 50m CPU / 96Mi memory, limit 256Mi.

## Upgrading: back up first; rollback is not possible

Rolling this Deployment to an image that adds `goals.result` migrates `/data/apuq.db` on the
first start. After that, **an older (0.1.0) image cannot read its goals** (`TypeError: Goal.__init__()
got an unexpected keyword argument 'result'`), so rolling back the image does not work. Before the
roll, scale the Deployment to 0 and copy the database file off the PVC (or snapshot the volume); to
go back, restore that copy and then roll back the image.

## The Secret it expects

| name | key | mounted at |
|---|---|---|
| `apuq-tokens` | `tokens.json` | `/etc/apuq/tokens.json` (read-only) |

`tokens.json` is a v1 hash-only document:
`{"version": 1, "identities": {"<identity>": "<64 lowercase SHA-256 hex digest>"}}`.
The credential owner authorises token issuance; the deployment operator rebuilds the Secret from the hash file.
The repo, manifests and image carry neither credentials nor the generated file.
Identities, one independently generated random token each (48+ URL-safe characters), none shared:

Give the queue owner, each worker and each verifier its own identity and token.

The pod does not start without a valid Secret. **Plaintext token maps are refused, with no
compatibility flag.** The deployment operator must coordinate the new image and hash-file change; the old
image does not understand this versioned format. Do not roll the new image against the old file.

On the authorised credential host, with shell tracing disabled and protected input files,
run the merged image's CLI (token values travel only on stdin):

```sh
umask 077
apuq hash-token --identity owner < /run/credentials/owner-token > tokens.json
apuq hash-token --identity writer-a --tokens tokens.json < /run/credentials/writer-a-token > tokens.next.json
# Only after successful exit:
mv tokens.next.json tokens.json
# Repeat for every remaining identity, keeping one token per identity.
```

Do not put tokens into `echo`, CLI flags, command substitutions or pasted shell commands.
Do not hash the whole old JSON as a token. Re-provision each identity from its protected
credential input; if an old credential does not meet the new length/character rules, coordinate
rotation and client updates through its owner. Never overwrite the input hash file via redirection.

The deployment operator, after checking the identity list and final file with `load_tokens`, rebuilds the
Secret using a file (not `--from-literal`), then rolls the reviewed image through the existing
release process:

```sh
kubectl create secret generic apuq-tokens -n "$NS" --from-file=tokens.json=tokens.json --dry-run=client -o yaml | kubectl apply -f -
```

The file is read at start; restart after any Secret change. Verify `/whoami` using each caller's
real credential through a protected client, and verify that a stored digest used as bearer gets
401. Neither credentials nor request Authorization headers belong in logs. A rollback must restore
a compatible image/file pair under the release owner; never silently re-enable plaintext support.

## Bootstrapping a queue

Once `/healthz` answers, use protected caller-specific curl header files supplied by the credential
owner. Each contains its Authorization header; curl reads it from disk, so the token never appears
in process arguments. These are client credential files, distinct from the server's hash-only file:

```sh
URL=http://apuq.$NS.svc.cluster.local
# the owner creates the queue `goals`; the caller owns it
curl -fsS -X POST "$URL/queues" -H @/run/credentials/owner-authorization-header \
     -H 'content-type: application/json' -d '{"name": "goals", "domain": "goals"}'
# the owner grants write to a writer
curl -fsS -X POST "$URL/queues/goals/grants" -H @/run/credentials/owner-authorization-header \
     -H 'content-type: application/json' -d '{"principal": "writer-a", "right": "write"}'
```

Check: an identity without a grant is refused, naming it:

```sh
curl -s -X POST "$URL/queues/goals/goals" -H @/run/credentials/other-authorization-header \
     -H 'content-type: application/json' \
     -d '{"goal": "x", "acceptance": [{"check": "c", "known_negative": true}]}'
# 403 {"detail": "missing grant: write on goals for <other identity>", ...}
```

To load existing markdown goal files into the queue, see the optional
[`scripts/import_goals.py`](../README.md#optional-ops-tool-scriptsimport_goalspy).

## Backups and limits

SQLite on one RWO volume means one writer pod: do not scale past 1 replica. Back up by copying
`/data/apuq.db` (with its `-wal` file) while the Deployment is scaled to 0.
`pr_merged`, `sha_served` and `file_exists` guards are answered by a resolver `apuq serve` does not
configure yet, so such a guard does not hold on this server.
