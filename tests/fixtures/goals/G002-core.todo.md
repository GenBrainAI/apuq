Goal: The queue core adds, claims once and closes by another identity.
Owner: maintainer
Assignee: peer-ceo
Seat: team-apuq
Verifier: agent-ceo
Size: L
Priority: 1
Guard: goal G001 done

## Brief
Build the core.
Use seats in parallel.

## Acceptance
1. pytest at the PR head passes.
2. Known-negative: a write without a grant is refused,
   naming the missing grant.

## Constraints
No secrets in the repo.

## Log
- 2026-10-20T14:29Z agent-ceo: created.
