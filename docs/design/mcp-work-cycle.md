# MCP work cycle: exposing the execution protocol through MCP

The MCP adapter exposes the existing execution protocol to local and served MCP
clients. It claims work with the execution input, and offers release,
conversation read, commit and receipt read. The core, the credential service, the
refusal recorder and the SQLite records stay authoritative; the adapter maps
operations and never decides authorization on its own.

## Operation mapping

| MCP operation | HTTP equivalent | Core operation |
| --- | --- | --- |
| claim, returning goal plus input for conversation tasks | POST /queues/{queue}/claim plus GET /goals/{ref}/input | claim_next, execution_input |
| input | GET /goals/{ref}/input | execution_input |
| heartbeat | POST /goals/{ref}/transition action heartbeat | heartbeat |
| release | POST /goals/{ref}/transition action release | release |
| conversation | GET /queues/{queue}/conversations/{name} | get_conversation |
| commit | POST /goals/{ref}/commit | commit_execution |
| receipt | GET /goals/{ref}/commits/{commit_id} | get_commit |

Tool names for conversation and receipt reads are proposed; each must enumerate
identically on stdio and on the served transport.

## Commit

Commit accepts the existing CommitIn fields, including optional compaction and
followups. Compaction is part of the atomic commit; conversation reads expose the
persisted revisions. There is no separate compaction store and no new
authorization path.

Strict MCP models reject extra fields and non-integer generations or revisions.
Tool arguments never carry an actor or credentials. Each call authenticates through
the current adapter and delegates grant and concurrency checks to the core.
Typed conflict fields are preserved, especially `current_revision` and
`claim_generation`.

Commit recovery checks actor, request fingerprint, goal, commit id and generation.
A changed replay, or a changed actor, must fail.

## Claim input failure

When the input build fails after a claim, the claim keeps its lease and returns
`input: null` with `input_error`, which matches HTTP's two-call behaviour and needs
no new core transaction. The failure is recorded as `mcp.claim.input`. Recovery is
an explicit, generation-fenced release.

Open design question: whether a failed input build should instead release the
claim, or use an atomic core helper. The transport must not release silently or
introduce its own transaction design.

Claim input failures return the core refusal without leaking context.

Queue claim remains next-goal selection, including its existing null response when
the queue is empty. Explicit-ref claim, goal and log reads, and owner or verifier
transitions are outside this design.

Current goal state remains readable through list. A receipt describes the
historical commit and never implies current status. Legacy close and complete remain
evidence submission: they cannot replace the atomic commit for conversation tasks,
or verify the caller's own work.

## Authorization

Each core operation's authorization applies in addition to the adapter's credential
checks. History reads do not inherit execution write requirements. A generic run
check does not replace the source and target queue checks.

Enqueue and send extend to the HTTP conversation, `context_revision`, instructions
and `context_refs` fields; `send_from` source authorization is preserved.
`create_conversation` goes through the existing core creation operation, so a local
MCP client can start the cycle without an HTTP bootstrap.

## Validation plan

- Two distinct context-bearing inputs; each claim returns its input.
- Stale release is rejected with a generation conflict (409), and a current release succeeds.
- A real stdio continuation across two workers and a process restart. HTTP and MCP
  reads on one lineage are compared.
- An ambiguous commit is retried; exactly one response and one child result.
- Stale revision, expired lease, cross-queue followup rollback (no partial writes),
  revoked conversation access, and recorded refusals.
- Absence of protected content in error responses.
- Controls: dropping compaction, or refusing the second worker's commit, must make the
  matching acceptance fail. Removing commit dedup must make the replay check fail.
- Strict-schema controls: boolean, string and negative generations, missing fields
  and unknown fields.
- Invalid compaction with a followup refuses with 422 and leaves the lease, history
  and task count unchanged; a corrected retry of the same commit publishes one
  revision and one child.
- Cross-queue followup without a target write grant is denied with 403 and leaves
  the conversation, lease and task counts unchanged; a retry after the grant succeeds.
- Conversation reads need only verify permission, and are refused after that
  permission is revoked, without disclosing the content or changing history.

Acceptance runs the full suite at the final head.
