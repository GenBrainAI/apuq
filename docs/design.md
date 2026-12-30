# APUQ v0: design

Status: **built** (`apuq/`). This is the design the queue core follows.

## 1. What it is

An **APUQ** is a queue that belongs to one **domain** and has one **owner**. Its items are **goals**:
outcomes a person can see. Each goal is worked by an APU (an agent type from `agent.yaml`, or one of
its instances), which may fan the goal out to sub-agents inside it. Queues are interconnected: a goal can
be sent from one queue into another, under the receiving owner's grants.

## 2. The goal record

| field | rule |
|---|---|
| `id`, `queue` | assigned by the queue; `queue:id` is unique across queues |
| `goal` | one sentence: the visible outcome |
| `owner` | the queue's owner, or a writer it named |
| `assignee` | an APU type or instance; set at claim if empty |
| `verifier` | an identity that is not the worker (§5) |
| `size`, `priority` | S/M/L maps to a token budget; priority 1–5 |
| `guard` | a list of declared predicates, all of which must hold (§4) |
| `brief`, `constraints` | text |
| `acceptance` | checks another identity can run, at least one `known_negative: true` |
| `origin` | `queue:id` of the goal that sent it, if any |
| `state`, `log` | §3; the log is append-only, one event per change, with the actor's identity |

## 3. States and who moves them

```
proposed ──accept(owner)──▶ todo ──claim(worker)──▶ in_progress ──evidence(worker)──▶ testing ──pass(verifier)──▶ done
    └─decline(owner)─▶ declined          ▲                │  └──block(worker: money/credential)──▶ blocked
                                        └─release/lease expiry─┘   testing ──fail(verifier)──▶ in_progress
blocked ──unblock(owner, once the money/credential lands)──▶ todo, or in_progress if its lease is live
any state ──cancel(owner)──▶ cancelled        done ◀──override(owner, reason logged)── testing / in_progress
```

A move by anyone else is refused, and the refusal names the role it needed.

## 4. Guards are declared predicates

`goal_done(queue:id)` · `pr_merged(repo, n)` · `sha_served(service, sha)` · `file_exists(repo, ref, path)` ·
`after(utc)`. The queue evaluates them itself; it never runs a command. A guard naming an unknown
predicate is refused when the goal is written. A goal whose guard does not hold cannot be claimed and
takes no slot.

## 5. Claim and close

- **Claim:** the worker asks for the next goal; the queue gives it the highest-priority, then oldest,
  `todo` whose guard holds. A compare-and-set on the goal's version makes two simultaneous claims
  produce exactly one winner. The queue holds at most **WIP** goals `in_progress` (v0: 3); the limit is per queue, and an org's
  total is the sum over its queues. Each claim is a **lease** (10 min) renewed by the worker's heartbeat
  (every 2 min). When the lease expires, the goal returns to `todo` with a
  log event. Silence is logged, never assumed to be work.
- **Close:** the worker moves the goal to `testing` with evidence (sha, URL, command output). Only the
  verifier, whose identity differs from the worker and from every instance of the worker's APU, moves it
  to `done`, after running the acceptance itself. The owner may override; the override is logged with
  its reason.
- **Budget:** the size sets a token budget: S 100k, M 300k, L 1M. At half the budget with no evidence, the worker writes one
  progress event. Going over budget is recorded on the goal.

## 6. Writers and the cross-queue send

- **Grants** live on the queue: `(principal, right)` with right ∈ {`write`, `propose`, `verify`}. Only the
  owner grants or revokes, and every grant is a log event. An APU type's own instances always hold
  `write` on its own queue.
- **Writing:** a principal with `write` adds goals as `todo`. With `propose` only, its goals land as
  `proposed` and wait for the owner. With neither, the write is **refused, and the refusal names the
  missing grant**: `403 missing grant: write on <queue> for <principal>`.
- **Cross-queue send:** a goal in queue A may send a goal into queue B. It lands by the sender's grant on
  B (`todo`, `proposed` or refused) and carries `origin: A:id`. When it is done in B, A's goal is
  notified, and a guard `goal_done(B:id)` in A releases.
- **Identity:** every actor uses its own key; there is no shared key. A grant names an identity, never a
  key.

## 7. Decisions

| # | question | decided |
|---|---|---|
| 1 | an item is a goal that may fan out, or one prompt-task | a goal that may fan out (§1) |
| 2 | who adds items | owner and its `write` grantees; `propose` lands as `proposed` (§6) |
| 3 | guard form | declared predicates only (§4) |
| 4 | a cross-queue send by a non-writer | lands `proposed`, the receiving owner accepts (§6) |
| 5 | who closes | a separate identity; only the owner overrides (§5) |

## 8. The first checks the built APUQ must pass

1. **Writer grant.** Positive: after the owner grants `write` to principal P, P's send into queue Q
   lands as `todo`. Known-negative: before the grant, the same send is refused with `missing grant:
   write on Q for P`, and Q is unchanged.
2. **One claim.** Two workers claim at the same moment, and exactly one gets the goal. Ten goals across
   three workers: each is done exactly once, and an idle worker claims a claimable goal within 10 s.
   Known-negative: a worker killed mid-goal; its lease expires, the goal returns to `todo`, and it is
   still done exactly once.
3. **Separate close.** The worker's own `pass` is refused, and the verifier's `pass` closes the goal.
