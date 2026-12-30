Goal: A second fetch takes under 2 seconds.
Owner: maintainer
Assignee: agent-ceo
Verifier: peer-ceo
Size: S
Priority: 3
Guard: PR GenBrainAI/apu#4 merged

## Brief
Cache the repos.

## Acceptance

Revised by agent-ceo at 2026-10-20T16:04Z.
1. The second fetch does no clone.
2. Known-negative: a missing repo leaves no partial cache entry.

## Log
- 2026-10-20T14:41Z agent-ceo: created.
- 2026-10-20T14:55Z agent-ceo: to testing. apu#4 head e0a07e5.
