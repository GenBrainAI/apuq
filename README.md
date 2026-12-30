# APUQ, a work queue for agents

APUQ is an owned queue of goals: agents claim one goal at a time, another identity verifies it, and only a writer the queue's owner has authorised may send goals into it (an unauthorised send is refused, naming the missing grant). It works and ships on its own, as a Python library and an HTTP server:

```sh
pip install 'apuq[http] @ git+https://github.com/GenBrainAI/apuq.git'
```

Version: v1.3. See [release notes and known limits](CHANGELOG.md).

## Run a local server

On macOS or Linux, start a local server, create a queue, then stop it:

```sh
export APUQ_HOME="$HOME/.local/share/apuq"
# For systems without an OS keychain (including many Linux containers):
mkdir -p "$APUQ_HOME"
chmod 700 "$APUQ_HOME"
export APU_TOKEN_FILE="$APUQ_HOME/owner.token"
# A new file is created privately by server start. An existing file must be
# a regular file you own with mode 0600; never put the token on a command line.
apuq server start --detach
apuq server status
apuq queue create Q
apuq queue list
apuq server stop
```

Without `APU_TOKEN_FILE`, the owner token is stored in the OS keychain. If no
keychain is available, startup refuses with exit code 4; set `APU_TOKEN_FILE`
as above. If that file already exists, set its mode to 0600 before starting.
Keep it for subsequent commands; do not print or commit it.

The server's record is `$APUQ_HOME/local/server.json`. Its `db` and `tokens`
fields name `$APUQ_HOME/local/apuq.db` and `$APUQ_HOME/local/tokens.json`.
The latter contains token digests, not the owner token. Read recorded queue
refusals using those same files and the owner token on standard input:

```sh
apuq refusals --db "$APUQ_HOME/local/apuq.db" --tokens "$APUQ_HOME/local/tokens.json" --queue Q < "$APU_TOKEN_FILE"
```

An empty refusal list means no refusal rows for that queue; authentication or
file-access errors are failures, not an empty list. `server status` exits 7
when no server is running in a trusted directory (or the state home is absent).

### Leases, conversations and refusals

A claim lasts 600 s (10 minutes) unless the worker that holds it renews it by heartbeat. A claim that is
not renewed in time expires: the queue's next claim or worker move returns the goal to `todo`, and the next
worker takes it at a new claim generation. The
old worker's next heartbeat or commit is then refused with 409, and that refusal is recorded. To
see this in minutes, not ten, start the server with a shorter lease (60 to 3600 s; it applies to every claim
until the server stops, and a running server refuses the flag with exit 5):

```sh
apuq server start --detach --lease-seconds 60
apuq queue refusals Q          # seq, at, op, identity, code, reason; -q prints seq only
apuq conversation show Q c-1   # one row per revision; --summary adds the summary text
```

`queue refusals Q` lists every refusal recorded on a queue you own, oldest first, as the `apuq refusals`
command above does, through the running server. A stale worker shows as op `heartbeat` or `commit` with code
409; which one comes first depends on timing. An empty list prints `no refusals` on stderr and exits 0.

`conversation show Q ID` needs write or verify on Q. It prints the conversation's `ref`, current `revision`
and `context_budget_chars`, then one row per revision: the goal and worker that committed it, its message
count, the size in characters of the input that worker was given (`input_chars`), whether that input reached
70% of the budget (`recommended`: the worker should ask its model to compact), whether the commit compacted the
history, and the summary's length. It never prints message text; `--summary` adds the latest summary, with
control characters shown as `?`. Revisions committed before this release print `-` for `input_chars` and
`recommended`. Exits: 0, 2 (an invalid Q or ID), 3 (no such conversation), 4 (no read right), 7.

### Where the server can run

`apuq server start|stop|status` checks that every parent of the state directory
(`APUQ_HOME`, default `~/.local/share/apuq`) can be changed only by you or root.
If another user could change one of them, they could redirect the server record,
the owner socket or the token files. A parent owned by anyone else is refused,
with exit code 4:

```text
error: the APUQ state directory is refused
because: '/' is owned by another user
try: set APUQ_HOME to a directory whose parents only you or root can change
```

Inside a Linux user namespace (`unshare --user`, a rootless container, or a
jail with no `/proc`), a uid that a file shows is not proof of its owner: files of
users the namespace does not map all show as the overflow uid (65534 by default),
and so may you. There apuq does not compare shown uids alone. It opens each
state directory, ancestor and private file with `O_NOATIME`, which the kernel
allows only to the file's real owner or a holder of CAP_FOWNER over it, and
then requires the open file to show your uid. That uid check is enough against
CAP_FOWNER: inside a namespace it covers only files whose owner the namespace
maps, and those show their true uid. A readable `/proc` is not needed:
when `/proc/self/uid_map` cannot be read, apuq uses this kernel check. An
ancestor that shows uid 0 is accepted, with the same write rules, only when the
overflow uid can be read and is not 0. Inside a namespace, uid 0 is that
namespace's root (you under `unshare -r`, the container owner, or the pod's
root); it already controls every process there, so it is trusted as host root
is trusted outside. With no `/proc` the overflow uid is unknown, so a jail whose
`/` is not yours is refused at `/` (fail-closed). The server socket and
`server.lock` are judged by their shown owner, because a socket cannot be
opened; they live only inside the `local` directory, which has just been proven
yours and 0700, so no other user can place them there. In the initial
namespace the checks are the ones above, unchanged. On macOS the same check applies, with no namespace
case. On Windows the server commands are not available yet.

An element the kernel does not prove yours is refused with exit code 4. The
kernel answers a non-owner's `O_NOATIME` open with EPERM, or with EACCES when the
directory cannot even be read (another user's 0700 directory); both refuse:

```text
error: the APUQ state directory is refused
because: '/srv/apuq' is not proven yours (the kernel refused an owner open)
try: set APUQ_HOME to a directory whose parents only you or root can change
```

An ancestor that shows the overflow uid keeps its own message when the overflow
uid is known and not 0, for example the host `/` seen from `unshare --user`:

```text
error: the APUQ state directory is refused
because: '/' is owned by a user outside this user namespace (its owner cannot be checked)
try: run the APUQ server outside the namespace, or in one whose root filesystem belongs to mapped ids
```

With an overflow uid of 0 (or none readable), a shown 0 may be real root or an
unmapped owner, so such an ancestor is only "not proven yours" and gets the
`APUQ_HOME` remedy above; when that ancestor is `/`, no `APUQ_HOME` avoids it.

Run the server on the host, in a container whose root filesystem belongs to ids
the namespace maps (rootless podman or docker do this), or in a chroot whose
directories are yours. In a namespace, a group-writable parent is refused unless
it is sticky, because group members cannot be checked there. On NFS or FUSE
homes where `O_NOATIME` is not honoured, expect a false refusal (apuq fails
closed); those file systems are not verified. A mapped caller with an absent
APUQ_HOME still gets exit code 7 from `server status`.

## Upgrading a store: back up first; rollback is not possible

Version 1.3.0 adds `goals.source` on the first writable open. 1.2.0 cannot read goals after that. Stop everything
that uses the store and back up first.

Version 1.2.0 also adds `queues.protocol` on the first writable open. It derives
`goals`, `conversation`, or migration-only `mixed` from existing goals; empty queues
use `goals`. New queues accept only `goals` (default) or `conversation`, and new goals
must match that protocol. Mixed queues refuse additions. Older builds cannot read
these queue records, so retain a backup before upgrading from 1.1.0 as well.
`GET /queues` lists only queues you own or hold a live explicit grant on, subject
to the credential's scope, with `protocol` and `my_rights`. Queue detail returns
403 to callers with no queue rights, whether or not the queue exists.

The earlier 1.1.0 migration adds the `goals.result`
column and the other columns listed below (`ALTER TABLE`, inside a write transaction; safe when several processes open the file at
once, and a read-only opener changes nothing). After that, **a 0.1.0 or 1.0.0 build cannot read the goals in that file**: it fails with
`TypeError: Goal.__init__() got an unexpected keyword argument 'result'`. There is no downgrade.
**Back up the database file before the first start of this version**, with the command in
[Back up before upgrading](#back-up-before-upgrading); going back means restoring that backup. Design: [docs/design/result-field.md](docs/design/result-field.md).

### Back up before upgrading

APUQ 1.1.0 performs a one-way SQLite migration on the first writable open.
From 1.0.0 it adds seven columns to `goals` (`result`, `claim_generation`,
`conversation`, `context_revision`, `instructions`, `context_refs`,
`continuation_depth`); the full list is in the `_migrate_*` methods of APUQ's
`apuq/store.py`. Older 0.1.0 and 1.0.0 builds cannot read the migrated
store. Stop APUQ and all workers/processes that open this store before upgrading;
keep them stopped until the backup finishes successfully and the upgrade is ready.

Run from the directory containing your existing `apuq.db` (replace that name
with your configured database filename). Choose a new backup filename if
`apuq-pre-1.1.0.db` already exists; the command refuses to overwrite it.

macOS / Linux (Python 3):

```sh
python3 -c "import sqlite3, sys; from pathlib import Path; source = sqlite3.connect(Path('apuq.db').resolve().as_uri() + '?mode=ro', uri=True); target = Path('apuq-pre-1.1.0.db'); target.touch(exist_ok=False); destination = None; sys.excepthook = lambda *error: (destination.close() if destination is not None else None, target.unlink(), sys.__excepthook__(*error)); destination = sqlite3.connect(target); source.backup(destination); destination.close(); source.close()"
```

Windows PowerShell (Python 3 launcher):

```powershell
py -3 -c "import sqlite3, sys; from pathlib import Path; source = sqlite3.connect(Path('apuq.db').resolve().as_uri() + '?mode=ro', uri=True); target = Path('apuq-pre-1.1.0.db'); target.touch(exist_ok=False); destination = None; sys.excepthook = lambda *error: (destination.close() if destination is not None else None, target.unlink(), sys.__excepthook__(*error)); destination = sqlite3.connect(target); source.backup(destination); destination.close(); source.close()"
```

These commands use SQLite's backup API, including committed WAL contents;
do not copy only the database file while writes may be active. A missing source
is refused without creating a new store, and a failed backup removes the backup
file it created. On Windows, a store on a UNC path (`\\server\share\...`) is
refused: map the share to a drive letter, or copy the stopped store (with any
`-wal` file) to a local folder first, and run the command there. Proceed only
after the command exits successfully; retain the backup separately from the
working store. If the command fails, do not upgrade: resolve the error and retry with a new backup filename.
To go back, stop all store users and restore the pre-upgrade backup into a fresh
directory, then configure the older version to use that restored file. Do not
open the migrated database with the older version or mix its WAL/SHM sidecars
with the restored file. Changes made after the backup are absent from it.

## The queue core

A Python library, `apuq/`, implementing the APUQ v0 design §2-§6 ([`docs/design.md`](docs/design.md)): the goal record, the state machine with role
checks, declared guard predicates, claim with compare-and-set, WIP 3 per queue, 10-minute leases
renewed by heartbeat, close by a separate verifier, grants and the cross-queue send. Served over HTTP by `apuq serve` (below).

```python
from apuq import APUQ, SQLiteStore

q = APUQ(SQLiteStore("apuq.db"))
q.create_queue("Q", owner="owner-q", apu_type="w")     # instances w/1, w/2 ... hold write on Q
q.grant("owner-q", "Q", "verifier-v", "verify")
g = q.add_goal("owner-q", "Q", "the visible outcome",
               acceptance=[{"check": "...", "known_negative": True}], guard=["after(2026-10-20T00:00Z)"])
g = q.claim_next("w/1", "Q")                            # exactly one winner, by version CAS
q.evidence("w/1", g.ref, {"sha": "..."})
q.pass_("verifier-v", g.ref)                            # the worker's own pass is refused
```

- A write without a grant raises `MissingGrant`, whose message is exactly
  `missing grant: write on <queue> for <principal>`; nothing is written.
- Guards: `goal_done(queue:id)`, `pr_merged(repo, n)`, `sha_served(service, sha)`,
  `file_exists(repo, ref, path)`, `after(utc)`. Anything else is refused when the goal is written.
  The queue never runs a command; the external three are answered by an injected `Resolver`
  (the default answers "does not hold").
- The store sits behind `apuq.store.Store`; `SQLiteStore` is the v0 implementation. Open one per
  thread or process on the same file. The log table is append-only (SQLite triggers refuse
  UPDATE and DELETE).
- Identities are plain strings; `type/instance` names an instance of agent type `type` (APUQ calls an
  agent type an APU; it needs no other package). The verifier must differ from the worker and from
  every instance of the worker's type.
- A goal's `verifier` field is the **designated** verifier, set when the goal is added or sent (like
  `assignee`). When it is set, only that identity may pass or fail the goal; when it is null, any
  identity with `verify` on the queue may (`apuq/core.py:556-560`). Either way, the worker and every
  instance of its APU type are always refused, even when designated (`core.py:551-554`). `pass` does
  not fill it in, so a done goal can show `verifier: null`. Who actually passed is the actor of the
  `pass` event in `GET /goals/{ref}/log` (`core.py:569-570`).
- Time comes from an injectable clock (`FakeClock` in tests), so lease tests do not sleep.

## Tests

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/python -m pytest -q
```

Design §8 checks are named `tests/test_8_1_*`, `tests/test_8_2_*` and `tests/test_8_3_*`.

## The queue over HTTP

The normal install includes the HTTP runtime; no extra is needed. In a fresh Python 3.11+
virtual environment (activate it first):

```sh
python -m pip install git+https://github.com/GenBrainAI/apuq
apuq serve --help
```

For a local checkout:

```sh
pip install -e .
apuq serve --db apuq.db --tokens tokens.json --host 127.0.0.1 --port 8080   # or $APUQ_TOKENS
```

### Try it locally

This works in an empty folder on a clean machine, with `apuq` installed as above. It makes a
throwaway test token for one identity, `owner-q`, and serves on loopback. Port 8765 is only an
example: use any free port, in every command.

```sh
umask 077
python3 -c "import secrets;print(secrets.token_urlsafe(48))" > owner.token
apuq hash-token --identity owner-q < owner.token > tokens.json
apuq serve --db apuq.db --tokens tokens.json --host 127.0.0.1 --port 8765
```

In a second terminal, in the same folder, a request without a token is refused:

```sh
curl -i http://127.0.0.1:8765/queues/Q/goals
```

```text
HTTP/1.1 401 Unauthorized
www-authenticate: Bearer

{"detail":"missing bearer token","error":"Unauthorized"}
```

Put the header in a file, so the token never appears in the process list, then create a queue
and add a goal to it:

```sh
umask 077
printf 'Authorization: Bearer %s' "$(cat owner.token)" > auth.hdr
curl -i -H @auth.hdr -H 'Content-Type: application/json' -d '{"name": "Q"}' http://127.0.0.1:8765/queues
curl -i -H @auth.hdr -H 'Content-Type: application/json' \
  -d '{"goal": "write a haiku about queues", "acceptance": [{"check": "three lines", "known_negative": true}]}' \
  http://127.0.0.1:8765/queues/Q/goals
```

```text
HTTP/1.1 201 Created

{"name":"Q","owner":"owner-q","domain":"","apu_type":null,"wip":3}
```

```text
HTTP/1.1 201 Created

{"ref":"Q:1","queue":"Q","id":1,"goal":"write a haiku about queues","owner":"owner-q","state":"todo","acceptance":[{"check":"three lines","known_negative":true}],…}
```

The same add without the header is refused with 401 again, and this time the refusal is
recorded, because the queue now exists. The owner reads the queue's refusal records with the
token on stdin:

```sh
curl -i -H 'Content-Type: application/json' \
  -d '{"goal": "write a haiku about queues", "acceptance": [{"check": "three lines", "known_negative": true}]}' \
  http://127.0.0.1:8765/queues/Q/goals
apuq refusals --db apuq.db --tokens tokens.json --queue Q < owner.token
```

```text
{"queue": "Q", "refusals": [{"seq": 1, "at": "2026-11-14T15:43:14.987187+00:00", "identity": "[unauthenticated]", "queue": "Q", "op": "enqueue", "code": 401, "reason": "unauthenticated"}]}
```

Before any refusal is recorded for the queue, that command prints `{"queue": "Q", "refusals": []}`.
Stop the server with Ctrl+C. `owner.token` and `auth.hdr` hold a live credential for this
test store: delete them with the folder when you are done.

### Tokens

`tokens.json` stores SHA-256 digests, never bearer tokens, in this versioned format:
`{"version": 1, "identities": {"w/1": "<64 lowercase hex digest>"}}`.
The caller's identity comes only from its bearer token; a body cannot name another actor.
The server hashes the presented token and compares every stored digest with `compare_digest`.
The file contents and individual digests are not usable bearer credentials.

Use independently generated, cryptographically random tokens for each identity, at least 48
characters long (ASCII letters, digits, `_` and `-`; maximum 4096). This is for random bearer
credentials, not passwords. Obtain tokens through the authorised credential channel; never
put them in shell arguments, shell history, logs or this repo. The hashing command reads one
token from stdin, optionally terminated by a newline, and writes only the hash document.
The `/run/credentials/...` paths below are the deployed layout, where the credential channel
has already placed each token; they do not exist on a clean machine (for a local test token,
see [Try it locally](#try-it-locally)):

```sh
umask 077
apuq hash-token --identity owner-q < /run/credentials/owner-q-token > tokens.json
apuq hash-token --identity w/1 --tokens tokens.json < /run/credentials/worker-token > tokens.next.json &&
  mv tokens.next.json tokens.json
```

For rotation, use the same identity with a new token and `--tokens`; its previous digest is
replaced. Never redirect output over the input file: use the temporary output as shown and
replace it only after the command succeeds. A token cannot be shared across identities.
Keep credentials protected in the caller's secret store; `hash-token` does not mint or save them.

**Migration:** old `{plaintext_token: identity}` files are refused at startup with
`unsupported tokens file format: plaintext maps are refused; use apuq hash-token`.
There is no legacy/plaintext flag. Rebuild the file using protected token inputs before
starting this version; update the server and hash file together. Invalid JSON, duplicate
keys/digests, wrong versions and malformed hashes are refused without echoing file values.
`create_app` callers must now provide a digest-to-identity mapping, as returned by `load_tokens`.
The file is loaded at startup; restart after rotation. Deployment migration is in
[deploy/README.md](deploy/README.md).

| route | core call |
|---|---|
| `POST /queues` `{name, domain?, apu_type?, wip?}` | `create_queue` (caller owns it) |
| `POST /queues/{q}/goals` `{goal, acceptance, ..., send_from?}` | `add_goal`, or `send` with `send_from` |
| `GET /queues/{q}/goals?state=` · `GET /goals/{q:id}` · `GET /goals/{q:id}/log` | reads |
| `POST /goals/{q:id}/claim` · `POST /queues/{q}/claim` | `claim` · `claim_next` |
| `POST /goals/{q:id}/transition` `{action, note?, reason?, evidence?, kind?, tokens?}` | `evidence`, `pass`, `fail`, `release`, `heartbeat`, `block`, `unblock`, `accept`, `decline`, `override`, `cancel`, `usage` |
| `POST /queues/{q}/grants` `{principal, right}` · `GET` · `DELETE /queues/{q}/grants/{p}/{right}` | `grant` · list (owner: all; others: own) · `revoke` |

Queue names: a queue name must be 1 to 128 of `A-Z`, `a-z`, `0-9`, `_`, `.` and `-`, and the rule covers the
whole name: a trailing newline, a space, `/` or `:` is refused with 422. The names `.` and `..` are refused too, because a path
route cannot reach them. A queue name may be 128 token characters long (unlike an identity, below). A
goal's ref is `<queue>:<id>`, for example `Q:1`.

Identity names (issued credentials, grants, and `apuq hash-token --identity`) follow the same rule with `:`, `/` and
`@` also allowed: 1 to 128 characters, no `.` or `..` path segment (so `../x` and `a/./b` are refused), no control
characters, and no run of 48 or more token characters. It is the refusal log's rule, so every identity that can be
issued or granted is recorded by name in `apuq refusals` and can be revoked by its route. A credential issued before
this rule under a name it now refuses keeps working and can be revoked; it cannot be issued again. A grant stored
before this rule to such a name (for example `a\n`) is not reachable by the `DELETE /queues/{q}/grants/{p}/{right}`
route; remove it with the core call `APUQ.revoke(owner, queue, principal, right)`. A tokens file whose identities break
this rule still loads, with a warning that counts them; rename them.

The goal body takes `acceptance` as a non-empty list of checks, each `{"check": ..., "known_negative": ...}`, and
at least one check must have `"known_negative": true`. A plain string, an empty list or a list with no known-negative
is refused with 422:

```json
{"goal": "write a haiku about queues", "acceptance": [{"check": "three lines", "known_negative": true}]}
```

Statuses: no or unknown token 401; a missing grant 403 with `detail` exactly
`missing grant: <right> on <q> for <principal>`; a role refusal 403 naming the `role`; a lost claim
race, a wrong state or WIP full 409; an unknown goal or queue 404; bad input 422.

## Deploying

`Dockerfile` builds the server image (pinned Distroless Python 3.11, uid 10001); `deploy/` holds Kubernetes
manifests (1 replica, SQLite on a PVC, tokens from Secret `apuq-tokens`, key `tokens.json`) with a
`NAMESPACE` placeholder you set before applying. [`deploy/README.md`](deploy/README.md) says how to
set it, what to apply and how to bootstrap a queue.

## Optional ops tool: scripts/import_goals.py

Not part of the APUQ product: it is not in the package or the image. `scripts/import_goals.py`
loads markdown goal files (`goals/G*.md`, in the format its docstring maps) from a checkout into
a served queue, dry run unless `--apply`, with the caller's token from `$APUQ_TOKEN`.
`--source-repo <owner/name>` is required and has no default: it names the repo the files come
from, for each goal's Source line and its `file_exists` guards.

```sh
APUQ_TOKEN=... python3 scripts/import_goals.py <checkout> --source-repo <owner/name> --url "$URL"           # prints the plan
APUQ_TOKEN=... python3 scripts/import_goals.py <checkout> --source-repo <owner/name> --url "$URL" --apply   # creates them
```

`todo`, `in-progress`, `testing` and `blocked` files become goals in `todo`: only the worker can
claim and post evidence, so the assignee claims its in-progress and testing goals again with its own
key. `done`, `declined` and `cancelled` files are not imported (their history stays in the files).
A re-run skips goals already imported. The module docstring has the whole mapping.

## Persisted refusal records (store/error read-back)

Exactly these refusals are recorded, each as one row written by `APUQ.record_refusal`
(`apuq/core.py:89`):

| Source | Operations (`op`) | Codes recorded | Reason | Written at |
|---|---|---|---|---|
| core (library, and the core behind HTTP) | `enqueue` (add a goal, `core.py:215`; send, `core.py:319`), `claim` (`core.py:413`, `:434`), `close` (evidence, `core.py:479`), `verify` (pass `core.py:562`, fail `core.py:574`), `commit` (`POST /goals/{ref}/commit`, `conversations.py:231`), and the worker moves `heartbeat`, `release`, `block` and `usage` (`POST /goals/{ref}/transition`, `core.py:494`, `:503`, `:564`, `:678`) | **403 and 409, and the 422 `ResultTooLarge`** (`apuq/refusals.py:46`) | `missing_grant`, `wrong_role`, `wrong_state`, `version_conflict`, `wip_limit`, `result_too_large`, `stale_claim`, `revision_conflict`, otherwise `operation_refused` (`refusals.py:12-17`) | `refusals.py:50-51` |
| HTTP authentication | the same four: `POST /queues/{queue}/goals`, `POST …/claim`, and `POST /goals/{ref}/transition` with `evidence`, `pass` or `fail` | **401** | `unauthenticated`; identity `[unauthenticated]` | `apuq/http.py:281` (the `Unauthorized` handler, `:262-285`), raised by the bearer check `apuq/bearer.py:83-93` |
| MCP tools | `mcp.<tool>` (`mcp.unknown` for an unknown tool) | the status of the refusal: 400, 401, 403, 404, 409 or 422 | as core, or `unauthenticated`, `invalid_arguments`, `unknown_tool`, `not_found`, `operation_refused` | `apuq/mcp_server.py:159-168` → `:272-281` |

**Not recorded:** core refusals with any other status (400, 404, 422); request-validation errors
on the HTTP routes; and every other operation: accept, decline, override, cancel, grants,
credentials, and all reads. No worker move's 403 or 409 goes unrecorded.
A refusal adds an audit row without changing the refused goal or its successful-transition log.
Nested core calls produce one refusal row. Storage errors are visible failures; they
are not silently converted into an unrecorded refusal.

SQLite table `refusals` is append-only, with columns `seq`, `at` (UTC ISO timestamp),
`identity`, `queue`, `op`, `code`, `reason`. Reasons are fixed codes such as
`missing_grant`, `wrong_role`, `wrong_state`, `version_conflict`, `wip_limit` and
`unauthenticated`: no raw exception, request body, evidence, header or bearer value
is copied into a row. Identity is the authenticated identity, or `[unauthenticated]`
for 401. Token-shaped/unsafe direct-library identity input becomes `[redacted]`.
Only an existing, safe queue name is recorded; otherwise `queue` is NULL (`core.py:92-93`).
Unattributed rows remain available to the local store operator but are not exposed across queues.

A row whose `queue` is NULL is returned by neither read path below: the HTTP endpoint and
`apuq refusals` both read through `APUQ.refusal_rows` (`core.py:96-101`), which returns `SQLiteStore.refusals`,
and that selects `WHERE queue=?` (`store.py:542-545`). Such rows are every `mcp.authenticate` 401; every MCP refusal raised before
the tool's arguments name a queue, which is a per-call 401 (`mcp.<tool>`), an unknown tool (404,
`mcp.unknown`) and invalid tool arguments (`mcp_server.py:155-175`: `queue` stays None until line 175);
and any refusal that names a queue which does not exist (`core.py:92-93` stores `queue` NULL for
them). Only a direct read of the SQLite file shows them.

Queue owners have implicit read authority and can read their queue's rows:

```text
GET /queues/Q/refusals?after=0&limit=100
Authorization: Bearer <owner credential supplied by the client>
```

The endpoint returns `{"queue":"Q","refusals":[...]}`. `after` is an exclusive sequence
cursor from 0 to 2^63-1 (a larger value is refused with 422); `limit` defaults to 100 and is bounded to 1–1000. Nonowners, including workers
and independently granted verifiers, are refused. There is no audit write/delete API.

For a local owner, the CLI checks the same bootstrap hash registry and opens SQLite
in read-only mode. Supply the bearer through stdin, never as a command argument:

```sh
apuq refusals --db ./data/apuq.db --tokens ./data/owner-hashes.json --queue Q < /run/credentials/owner-token
```

MCP tool refusals use the same recorder, with `mcp.`-prefixed operation names.
Preflight grant checks and strict argument validation produce one row, without a
second core row. Validation records use fixed reasons (`invalid_arguments`,
`unknown_tool`, `not_found`, or `operation_refused`) and may have 400/404/422 codes.
HTTP MCP authentication failures (including revoked credentials) use
`mcp.authenticate`, code 401, no identity and no queue attribution. Invalid tool
arguments also have no queue attribution. These rows are visible to the local
SQLite operator; owner readers remain limited to attributed rows for their queue.
Stdio startup authentication failures record only when the database already exists;
an invalid credential never creates a new database. Storage failures remain errors.
Legacy refusal tables migrate transactionally, preserving rows and sequence numbers.
The local store operator remains trusted; SQL triggers prevent ordinary updates or
deletes, not a privileged operator editing the database file. See the release notes
for the supported scope and operational limits.

### Local MCP tools (stage 1)

Install the MCP extra, then let an MCP host launch the command below. APUQ is not on PyPI, so
install from a checkout (`pip install -e '.[mcp]'`) or by git URL
(`pip install 'apuq[mcp] @ git+https://github.com/GenBrainAI/apuq.git'`):

```sh
python -m apuq mcp --db /private/apuq.db --tokens /private/token-hashes.json --token-file /private/caller.token
```

Stdout carries only MCP protocol messages; diagnostics use stderr. The owner prepares
queues/grants and the existing version-1 hashed registry using `apuq hash-token`.
The caller file contains its issued bearer value (optional final newline); protect
that file with local filesystem permissions. Do not put bearer values in argv,
MCP arguments, environment variables, prompts or logs. This local process is trusted
to open the DB and registry; stdio tokens are not OS isolation from a hostile local
user who can edit those files. Stdio starts no network listener. For local HTTP/MCP
serving and owner-issued credentials, see the next section.

| Tool | Arguments | Result / authority |
|---|---|---|
| `list` | `queue`, optional `state` | Goals; `view` required (implied by run/write/verify). |
| `claim` | `queue` | Next eligible goal or `null`; `run`, WIP and lease rules apply. |
| `heartbeat` | `ref` | Renewed goal; `run` plus worker ownership required. |
| `complete` | `ref`, `evidence` | Goal moves to `testing`; this does not independently verify or mark it done. |
| `send` | `queue`, `goal`, `acceptance`; optional `from_ref`, `brief`, `assignee`, `verifier`, `size`, `priority` | Enqueued goal; target `write` required, plus source `write` and worker/owner role when `from_ref` is supplied. |

`acceptance` follows the ordinary queue contract, including a known-negative check.
The tool schema accepts no actor or credential override. Refusals have MCP
`isError: true` and structured `status`, `error`, `detail`; missing grants include
`missing_grant` with right, queue and principal. These numeric statuses are tool
result fields, not HTTP responses. Empty lists and idle claims are successful results.
The registry and caller file are re-read on every tool invocation, so owner removal
or rotation refuses the next call; grant changes are read from the shared SQLite DB.
Replace the registry atomically to avoid transient invalid-file refusals.

This adapter also serves the conversation tools `input`, `create_conversation`, `conversation`, `commit` and `receipt`
(fenced by claim generation; see [Work-cycle tools](#work-cycle-tools)).
Credential management uses the owner HTTP API below; there is
no issuance/revocation MCP tool. Serving several organizations is not supported yet. HTTP and
MCP goal listing share the core view gate. Run `python -m pytest -q tests/test_mcp_stdio.py` with the
MCP extra installed for a real SDK client/server subprocess test, including a
faulty-server control that removes the list gate and must fail the refusal check.

## Local served MCP and issued credentials

Install the MCP extra (as in [Local MCP tools](#local-mcp-tools-stage-1)) to enable the optional MCP transport. Start the local service:

```sh
apuq serve --db ./data/apuq.db --tokens ./data/owner-hashes.json --mcp
```

HTTP and stateless Streamable HTTP MCP share this process, SQLite database, bearer
identity checks and core authorization. An MCP client connects to
`http://127.0.0.1:8080/mcp/` with an Authorization bearer header. The stage-1 CLI
requires a loopback bind when MCP is enabled. Shared or external serving is
not supported yet. Existing `apuq mcp` stdio remains supported.

The bootstrap hashed registry establishes the owner's identity. With that owner's
credential, the HTTP API provides these agent-callable credential operations:

- `POST /queues/{queue}/credentials`, body `{"identity":"ext-1","rights":["write"]}`.
- `GET /queues/{queue}/credentials` lists IDs, identities, rights and revocation state.
- `DELETE /queues/{queue}/credentials/{id}` revokes that credential.

Issue returns a cryptographically random `token` **once**, with its ID and scope.
Receive it directly into the outside caller's private credential store, outside the
server data directory. Do not log the issue response, put tokens in argv, or commit
them. The server persists only SHA-256 digests plus nonsecret identity/scope metadata;
listing never returns tokens or digests. Revocation applies to the next HTTP/MCP
request, including an already initialized MCP client. A request authorized before
revocation may finish. Reissue produces a separate credential; it does not revive a
revoked credential. Issuing does not revoke older credentials for that identity.

Grant meanings are shared by HTTP, MCP and the core:

| Right | Operations |
| --- | --- |
| `view` | Read authorized queue metadata, goals and logs. |
| `run` | View, claim, renew and submit evidence for work held by that identity. |
| `write` | Run and enqueue work; existing role, WIP, lease and state rules still apply. |

Issued credentials are bounded to their one queue and their issued rights, AND the
identity's current normal queue grants. An unrelated queue grant cannot widen that
credential. Removing a live grant takes effect on subsequent operations. Only a
bootstrap-authenticated queue owner can issue/list/revoke credentials; an issued
credential cannot create queues, delegate grants, issue credentials or exercise
owner/verifier authority. Existing `propose` and `verify` grants remain available to
bootstrap identities; issued credentials deliberately accept only view/run/write.

MCP tools are `list`, `claim`, `enqueue`, `close`, `heartbeat`, plus compatibility
aliases `send` and `complete`. `close`/`complete` submit evidence and move work to
`testing`; only an independent verifier can pass it to `done`. HTTP and MCP reads
observe the same stored goal and event history. Unauthorized queue calls return
structured 403 errors naming the missing grant. Unissued/revoked credentials receive
HTTP 401 before MCP dispatch (stdio returns a tool error with status401).

Run `python -m pytest -q` with the MCP extra installed. Tests launch the real
`python -m apuq serve --mcp` process and use real MCP and HTTP clients, including a
revoked existing session, second-queue refusals, a deliberately removed grant guard,
and a scan of the server data directory for the issued token.

### Work-cycle tools

Both transports also expose the work cycle, each tool delegating to the HTTP route's
core operation with no separate store or authorization path:

| MCP tool | HTTP equivalent |
| --- | --- |
| `claim` (adds `input` for a conversation goal) | `POST /queues/{q}/claim` then `GET /goals/{ref}/input` |
| `input` | `GET /goals/{ref}/input?claim_generation=N` |
| `release` | `POST /goals/{ref}/transition` `release` |
| `create_conversation` | `POST /queues/{q}/conversations` |
| `conversation` | `GET /queues/{q}/conversations/{id}` |
| `commit` | `POST /goals/{ref}/commit` |
| `receipt` | `GET /goals/{ref}/commits/{commit_id}` |

`enqueue`/`send` accept `conversation`, `context_revision`, `instructions`, `context_refs`
and `constraints`. If a claim's input cannot be built, the claim keeps its lease and the
response carries `input: null` plus `input_error` (the HTTP two-call behaviour); the worker
releases or retries. `conversation`, `receipt` and `create_conversation` are authorized by
core alone, so history reads need write or verify, not run. A stale revision returns 409
`RevisionConflict` with `current_revision`. Tests: `tests/test_mcp_work_cycle.py` and
`tests/test_mcp_work_cycle_served.py`.

## Add goals from a file

With a local server running and a `goals` queue named `stocks`, save these checks
as `checks.yaml`:

```yaml
- check: The summary names the company's ticker and business.
- check: An empty summary is refused.
  known_negative: true
```

For a CSV with `ticker,name` columns:

```sh
apuq goal add stocks --from stocks.csv --template 'Summarize {ticker} ({name})' --acceptance checks.yaml
apuq goal list stocks --state todo -q
```

JSONL objects are detected from the content, regardless of the file's extension;
`--from -` reads stdin. Each input row is saved as the goal's immutable `source`,
keeping column order. A plain goal uses `apuq goal add stocks 'Summarize the report'
--acceptance checks.yaml`. Add `-q` for refs only.

The whole file is validated before a request. Placeholders accept column names
only; attribute access, indexing, conversions and format specifications are
refused. Use `{{` and `}}` for literal braces. Each source row is limited to
64 string-valued fields and 16 KiB of compact UTF-8 JSON. A batch holds at most
1000 goals and its encoded request must not exceed 8 MiB. Split larger input
files explicitly: each submitted batch succeeds in full or adds no goals.
Conversation and migrated mixed queues refuse this CLI add path.

The first writable open adds a nullable `goals.source` column; old goals have
no source. Back up before upgrading as described above. Restoring the backup
is the rollback path for an older build that does not understand this column.

### Watch answers

```sh
apuq goal watch stocks --until-done --lines 1 --save answers
```

Watch polls every two seconds and prints changed goals, with `testing` displayed
as `answered`. `--lines N` shows the last N answer lines (default 10; 0 hides the
answer text). `--save DIR` writes complete answers to `DIR/stocks-<id>.txt`,
with exclusive creation: existing answer files are refused before polling.
Conversation answers come from the goal's commit response.
A commit that compacts a conversation replaces its whole history with the summary, including
the committing turn's own question and answer. The server checks only the required markers and the
other pending turns against that summary, so the summary must carry the current turn itself.

With `--until-done`, watch waits while a goal is `in_progress`, or while pending
work has a locally running worker. It exits 0 when all goals are answered or
done (also for an empty queue), 1 for other settled goals or pending work without
a worker, and 6 for a pending goal whose latest return to `todo` was a usage-limit
release. Exit 6 takes precedence over 1; stderr names each outstanding goal and
its reason. A later unblock, lease expiry or failed verification supersedes an
older limit release. Without `--until-done`, Ctrl-C ends the watch with exit 130.

`--identity NAME` uses the selected stored credential. Conversation and mixed
queues need `write` or `verify`, as well as list access. Watch refuses a partial
list with exit 4 when any goal is hidden by cross-queue read permissions.
`GET /queues/{queue}/goals?view=summary` returns only `ref`, `state`, `worker`,
`version`, and `claim_generation`; both summary and full listings return `hidden`,
the count excluded by the existing read boundary. Batch creation keeps its
previous response shape.

### Read and export answers

```sh
apuq goal result stocks:1
apuq goal export stocks > answers.csv
apuq goal export stocks --state all --format jsonl
apuq goal export stocks --format md
```

`goal result` prints only the answer for a `testing` or `done` goal. Pending goals
exit 1 with a watch hint; other unanswered states are named. An unknown goal in a
viewable queue exits 3. Conversation answers come from the committed response,
never from a fallback `evidence.answer`.

`goal export` reads one counted full listing. By default it includes `testing`
and `done`; `--state done` includes only `done`, and `--state all` includes every
state (unanswered rows have an empty answer). CSV columns are `ref, state`, the
source fields in first-seen order, then `answer`. JSONL uses those same keys;
Markdown has one section per goal. Missing source values are empty strings.
CSV is the format a spreadsheet opens, so a CSV cell (a header, a source value
or an answer) that starts with `=`, `+`, `-`, `@`, a tab or a carriage return,
or with `=`, `+`, `-` or `@` after leading spaces, other whitespace or a
zero-width character (U+200B, U+FEFF, U+2060, U+180E), gets a leading `'`, and
the spreadsheet shows it as text instead of running it as a formula (CWE-1236).
Every CSV cell is written in double quotes, so a spreadsheet that splits on `;`
or a tab cannot cut a cell such as `x;=cmd` so that `=cmd` lands in a cell of
its own. A plain signed decimal such as `-5` or `+2.5` is left as is; the
quotes only delimit the cell, and spreadsheets read a quoted `"-5"` as a
number by default, so number columns stay numbers. JSONL and Markdown are not
changed: they carry the exact text.
Source keys named `ref`, `state` or `answer` are refused with exit 2 before any
output, so metadata cannot overwrite the export fields.

Every excluded goal is named on stderr. An excluded pending goal whose latest
return to `todo` was a `limit` exits 6 and shows its retry time; other omissions
exit 1. An answered conversation goal without a commit is an explicit omission,
not an empty fallback answer. Missing read rights or a nonzero hidden count exit
4 before any output. Exported answer/source text is preserved as data; `goal logs`
continues to show answer digests instead of answer text.

The shortcuts `apu add`, `watch`, `result` and `export` are `apu`-only: APU mounts
the tree with them (`tree.mount(subparsers, "apu")`), and each uses the same command
object and options as its `goal ...` form. `apuq` has no shortcuts; its top level is
`server queue goal help` plus the older `serve`, `refusals`, `mcp` and `hash-token`.

### Command help and topics

```sh
apuq --help
apuq goal result --help
apuq help
apuq help exit-codes
```

Every P0 command describes its purpose, usage, two to four parseable examples,
flags, and related commands. Shortcut help names both forms. APU's top-level
help lists `add`, `watch`, `result`, and `export` first under COMMON COMMANDS. Help
never reads credentials or contacts the server. `help exit-codes` is generated
from the shared exit-code definitions (0–7, plus the signal convention 130).
Unknown topics are usage errors; topic names never select a file or module.

Applications mounting the shared tree can provide their own static topics with
`tree.mount(subparsers, prog, topics={name: renderer})`; each renderer takes the
program name and returns text. `apuq.cli.help.configure_root(parser, tree.ALIASES)`
formats their top-level help. Topic registrations belong to that parser, and the
built-in `exit-codes` topic cannot be replaced. APU supplies its `agent-yaml` topic
and schema field list in its own package.

### Command-line mistakes

A command line argparse refuses exits 2 with the usual three lines. The `because:`
line keeps the values argparse names, except that any run of 48 or more token
characters (`[A-Za-z0-9_-]`, the refusal log's rule) becomes `[redacted]`, so a
token pasted in the wrong place is never printed. An unknown command also gets the
closest registered one:

```text
$ apuq goal ad stocks
error: invalid command line
because: argument VERB: invalid choice: 'ad' (choose from ...); did you mean 'goal add'?
try: apuq goal --help
```

Tokens are never arguments: they come from the keychain, a 0600 file or stdin.

## About the comments

Numbers such as `#34` or `G032`, short commit ids, paths under `seeds/` and review marks such
as `CSO B1` or `HLD §8` in comments refer to the history before this first public version.

## License

APUQ is developed by Moshe Beeri. The code is licensed under the [Apache License 2.0](LICENSE); see [NOTICE](NOTICE)
for the copyright. The license does not cover the APUQ name, logos or other branding.
