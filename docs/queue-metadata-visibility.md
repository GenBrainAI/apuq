# Who can see queue metadata

The rules below supersede the earlier bootstrap
exception for queue detail. Queue detail and discovery have distinct checks.

## Queue detail

`GET /queues/{queue}` checks current rights before reading or building metadata.
A caller with no rights receives 403 `MissingGrant`, whether the queue exists or
not. This includes bootstrap identities. At the same URL, the refusal status and
body are byte-identical before and after another caller creates the queue; neither
owner nor protocol is returned. Refusals may name the queue supplied by the caller.

With rights, the response contains name, owner, domain, apu_type, WIP, protocol and
sorted `my_rights`. A scoped credential additionally needs effective `view` within
its queue and rights ceiling. The grant check and response construction use one
deferred read transaction, so concurrent revocation cannot produce an authorized response
with an empty rights set. A subsequent request after revocation is refused. Reads do not reserve SQLite's
writer lock.

## Queue discovery

`GET /queues` requires ownership or an explicit live grant for each listed queue,
then applies current rights and the credential's queue/right ceiling. Type-derived
write alone does not discover a queue; its existing operation rights are unchanged.
An explicit grant can make a type-matched queue discoverable until that grant is
revoked, while the type-derived operation rights remain usable.

## Grants route and the existence-blindness guard

`GET /queues/{queue}/grants` retains the earlier bootstrap exception: a bootstrap
caller can read the owner's name and its own grants, with 200 for an existing queue
and 404 for a missing one. Scoped callers require view before lookup. The
queue-detail rule does not change that separate route.

`tests/test_existence_blind_matrix.py` derives HTTP routes and MCP tools from the
registered surfaces and checks outsiders against existing and missing inputs.
Only the grants route remains in its bootstrap exception set. The queue-detail
regression also compares raw response bytes at one URL before creation, after
creation without a grant, and after grant revocation, with an authorized read as
the positive control.
