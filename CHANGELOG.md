# Release notes

## 1.3.0

Upgrading: stop everything that uses the store and back up first. The first writable open adds the column
`goals.source` (`Goal.source` below). 1.2.0 cannot read goals after that, so rollback is not possible without
restoring the backup. A 1.2.0 built from main after that release may already have the column.

- `goal watch`, `goal result` and `goal export` follow, print and save answers; `conversation start`, `say` and `show`
  hold a conversation; `queue refusals` lists refused calls; `server start --lease-seconds` sets the lease.
- In a conversation the owner's own turn now joins the stored history before its answer. 1.2.0 kept only the answers,
  so a worker is given more text now and the context budget fills sooner. Revisions stored earlier keep only the answers.
- For the new commands a refused command line exits 2 with `error:` / `because:` / `try: <cmd> --help`. The `because:` line names the values argparse names, with every run of 48+ token characters replaced by `[redacted]`; an unknown command adds `did you mean '<path>'?`. `serve`, `refusals`, `mcp` and `hash-token` still print only `invalid arguments`. `add`, `watch`, `result` and `export` exist as shortcuts only in `apu`. No database migration.
- Adds `--identity NAME` to queue and goal commands, private per-worker credential storage and reissue, and worker presence/lock helpers for APU. Reissue revokes earlier credentials for that worker; a refused store revokes the new issue. Worker stop checks the lock owner and process start time before signalling one PID. No database migration.
- Releases accept optional `reason_code` (`limit`, `harness_error`,
  `timeout`, `stopped`) and `retry_after` (an ISO-8601 UTC timestamp, only with
  `limit`). Both are stored in the release event. Older workers may omit both;
  invalid metadata is rejected with 422, and worker/claim fencing is unchanged.
- New evidence events replace `evidence.answer` with its UTF-8 byte count and
  SHA-256 digest. Strings are hashed directly; non-string answers use canonical
  JSON. The event detail marks this representation with `evidence_answer_digest:
  true`. The goal row and `GET /goals/{ref}` retain the original answer, and other
  evidence fields are unchanged.
- `apuq goal logs REF` prints event time, actor, event and details. Evidence answers
  render as `answer=<N bytes, sha256 ...>`; releases from older workers show
  `reason_code=none (older worker)`. Historical events are never rewritten.
  Their raw HTTP log still contains the old answer text; this CLI computes its
  digest for display. The explicit marker distinguishes new summaries from old
  answers that themselves use the names `bytes` and `sha256`. No database migration
  is needed.

- Adds immutable `Goal.source` (at most 64 string cells and 16 KiB UTF-8 JSON), preserving input column order. Existing goals migrate to NULL. Back up the database before upgrading; restore that backup to roll back the schema.
- `POST /queues/{queue}/goals/batch` adds 1–1000 goals atomically. A failed batch leaves no goals or creation events; refusal audit rows survive rollback. Bodies above 8 MiB are rejected with 413 before parsing or writing.
- `goal add` accepts text, CSV or JSONL with strict name-only templates and required acceptance checks; `goal list --state` filters by real queue states. Every input row is checked before sending one batch. `pyyaml>=6` is now a runtime dependency.

- `apuq server start [--detach] [--port P] [--reset-owner] | stop | status`: a local server
  in `$APUQ_HOME` (default `~/.local/share/apuq`) with one owner token, kept in the OS keychain (or in
  the 0600 file `APU_TOKEN_FILE` names), never printed; only its digest goes to
  `$APUQ_HOME/local/tokens.json`. The CLI is now the package `apuq/cli/`; `apuq serve`, `hash-token`,
  `refusals` and `mcp` are unchanged. New dependency: `keyring>=24`. `server stop` signals no process: it sends
  the running instance's control key (kept in the 0600 record) over the owner-only socket
  `$APUQ_HOME/local/server.sock`, and the server ends itself within 5 s; `server status` sends the owner token
  only over that socket. `$APUQ_HOME` and every parent must be changeable only by you or root (a sticky
  parent is fine). The keychain entry is per state directory (`apuq local/<state dir>/owner`), and a token
  file is bound to one `$APUQ_HOME` by its sidecar `<file>+apuq-home`. The keychain is one of keyring's
  built-in backends, chosen by APUQ, never by keyring's own config.
- A conversation goal is claimable only with write on its own queue, as its input, heartbeat and
  release already require. Before, run on the goal's queue plus write on
  the conversation's queue claimed it: the claimant got the goal body that reading the goal refuses
  it, and held the goal until its lease expired. Claim by reference now refuses such a caller the
  way reading the goal does, and both transports return a claimed goal only through the read
  check. Goals without a conversation still need only run.
- That claim rule needs no migration. A conversation goal already claimed this way returns to todo only when
  its lease expires (sweep).

## 1.2.0

- D1: queues declare `protocol` as `goals` (default) or `conversation`. Existing stores
  derive it from their goals; queues containing both kinds become migration-only `mixed`.
- D2: enqueue refuses conversation bindings on `goals`, missing bindings on
  `conversation`, and every addition to `mixed`, after checking the caller's grant.
- D5: `GET /queues` returns owned or granted queues with owner, protocol and `my_rights`;
  scoped credentials remain limited to their queue and current rights.
- Upgrading: stop all store users and back up before upgrading. This is a one-way
  migration of the queues table; rollback is not possible without restoring the backup.
  Older builds cannot read the new queue records. Read-only openers do not migrate.
  Original goals and conversation history are preserved. Split mixed queues before
  adding new work; no new mixed queue can be created.

## 1.1.0

- A goal `result`, set by the worker with its evidence and read with `view`.
- Upgrading to 1.1.0: back up first; rollback is not possible. It adds the `result` column and six
  others to the goals table (listed below) the first time it opens an existing store for writing. After that, a 0.1.0 or 1.0.0
  build cannot read the goals in that file: it fails with
  `TypeError: Goal.__init__() got an unexpected keyword argument 'result'`. Going back means
  restoring the backup. Read-only openers make no schema change.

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

## 1.0.0

APUQ v1.0 provides a standalone SQLite work queue, HTTP service, and optional local
MCP transport. The release includes:

- Owned queues and explicit grants; goal assignment, claim leases, heartbeats,
  WIP limits, evidence submission, and closure by an independent verifier.
- Persistent goal and event records with compare-and-set updates.
- Hashed bootstrap credentials and owner-issued queue-scoped credentials with
  view/run/write rights, listing and revocation. Issued credentials cannot become
  queue owners or independently verify work.
- Optional stdio and loopback HTTP MCP tools for listing, enqueueing, claiming,
  renewing and submitting evidence under the shared grant checks.
- Sanitized refusal records for covered HTTP/core operations and MCP authentication,
  grant and argument failures; owner-only HTTP and read-only CLI audit readers.
  Existing refusal schemas migrate while preserving records and sequence numbers.
- Apache-2.0 licensing, Beeri B.V. attribution, and LICENSE/NOTICE in wheel and sdist.
- `apuq --version` and HTTP API metadata report 1.0.0.

### Upgrading

1.0.0 makes no change to the store's schema: `apuq/store.py` is unchanged since 0.1.0, and a store
that 1.0.0 has written still opens and reads with 0.1.0. Back up the database file before any
upgrade all the same.

### Known limits

- This release implements the goal/evidence protocol. Rolling conversation input,
  atomic response/follow-up commits, compaction and fenced claim generations are
  separate work and are not provided by this release's MCP adapter or queue API.
- Local MCP is a trusted-host interface. CLI HTTP MCP serving is restricted to
  loopback; direct application embedding must enforce its own bind policy. Shared
  cross-organization serving is not certified here. No TLS termination or network
  rate limiter is provided by this package.
- The operator protects the database and credential files. SQL append-only triggers
  do not prevent a privileged local operator changing the schema or database file.
- Credentials have no automatic expiration. Revocation affects subsequent
  authentication; it does not cancel a request already authorized. Normal identity
  grants remain after credential revocation.
- Refusal auditing covers specified operations, not every HTTP error. Unattributed
  rows are local-operator-visible; queue readers only see their queue's rows. There
  is no built-in audit retention limit.
- MCP `close`/`complete` submits evidence to testing; it does not independently
  approve the work. Model execution and OS sandboxing belong to worker applications.
- Packaging and local fixture checks do not establish AWS Marketplace acceptance,
  production deployment, or real-model rolling conversation acceptance.

The v1.0.0 tag is created only after this version and its dependencies are merged
and independently verified on main. These notes do not imply a published artifact.
