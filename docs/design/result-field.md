# Design note: a first-class `result` on a goal

Status: **built** (tests/test_result_field.py).

A goal gets a `result` field, so a caller can pull finished work without reading the log. Today the
only place a worker's output lands is `evidence` (on the goal and in full in the `evidence` log
event). This note says how `result` will work.

## 1. Setting it: on the `evidence` transition, by the worker

`POST /goals/{ref}/transition` with `{"action": "evidence", "evidence": {...}, "result": {...}}`.

- `result` is optional, and `evidence` stays required. A worker hands in its output and its proof
  in one atomic move, `in_progress → testing`, so the verifier judges the same result the caller will
  read.
- Only `evidence` takes `result`. `TransitionIn` forbids unknown fields, so `result` is an explicit
  field, and any other action carrying it is refused with 422 and the goal does not change.
- Only the claiming worker can send `evidence`, so only the worker sets `result`. The verifier and
  the owner cannot write it. An owner `override` to done leaves whatever `result` the goal already
  has, and the log records which one (§5).
- After `fail`, the goal returns to `in_progress` and keeps its previous `result`, just as it keeps
  its evidence today. The next `evidence` replaces it, and an `evidence` without `result` clears it,
  so a rejected result is never served as the answer of a later attempt. A clearing `evidence`
  logs `result: null`, so the log shows the clear (§5). Once a goal is `done`,
  nothing can change `result`, because `evidence` is refused outside `in_progress` (409).
- No separate `set_result` action: a later write would let the result change after it was verified.

## 2. Shape, size and content type

```json
{"media_type": "text/markdown", "content": "## Summary\n..."}
```

- `media_type`, required, one of `text/plain`, `text/markdown`, `application/json`,
  `text/uri-list`. For `application/json`, `content` may be any JSON value except null; for the
  others it is a string.
- Size: the canonical encoding (`result_bytes`: JSON with sorted keys, no spaces, UTF-8) must be at
  most **256 KiB** by default, set by an `APUQ(max_result_bytes=...)` / `apuq serve
  --max-result-bytes` option. Decided: a 256 KiB default.
- Over the limit, the call is refused with **422 `ResultTooLarge`** (a subclass of `InvalidGoal`),
  and the goal does not change. Not 413: main's refusal audit table only accepts
  `CHECK(code IN (400,401,403,404,409,422))`, and MCP records `e.status` as given, so a 413 would
  fail that insert inside the error handler. 422 is
  already the field-validation code, so the audit table needs no rebuild.
- Larger output goes in the caller's own storage, with a `text/uri-list` result that points to it.
- APUQ stores the content as given. It does not render it or follow a URI.

## 3. Reading it

- `Goal` gains `result`, which defaults to None. It appears in `GET /goals/{ref}` and in every item
  of `GET /queues/{queue}/goals`, including `?state=done`, which is the "pull finished work" call.
- Decided: no `include=result` switch yet. A listing of many done goals can be
  large; a switch is a follow-up, added only if a real caller needs it.

## 4. Who may read it

The same rule as the goal itself: `view` on the goal's queue. The owner has every right. `verify`,
`run` and `write` each imply `view` (`effective_rights`), so the verifier and the worker can read
it. A queue-scoped credential reads it only for its own queue. Anyone without `view` gets 403 on
`GET /goals/{ref}` and on the listing, as today. The refusals reader stays owner-only.
Decided: `result` follows the `view` rule, like `evidence`. It is not
restricted to the owner and `verify` holders, because `evidence` already follows that rule and often
carries the same content, so a stricter `result` would protect nothing.

## 5. The log and the refusal audit

- The log is append-only (triggers refuse UPDATE and DELETE), so the content is **not** copied into
  it. The `evidence` event's detail gains `result: {"media_type", "bytes", "sha256"}`, computed over
  `result_bytes`, or `result: null` when the goal had a result and this evidence clears it. An
  evidence on a goal that never had a result logs no `result` key, as today. The log then proves which result was handed in, and when, without keeping a
  second, undeletable copy of customer output. After a `fail` and a new `evidence`, the log shows
  both hashes, while the goal holds only the latest content.
- The `pass` and `override` events carry `result_sha256`, the hash of the result that was accepted,
  or null when there is none (R1). An override after a `fail` therefore records which result was
  marked done.
- The `evidence` event still stores the evidence in full, unchanged. The privacy argument holds only
  for `result`, so workers put the output in `result` and keep `evidence` to how they checked it (R2).
- Refusal rows never carry `result` content. They hold only the identity, queue, operation, code and
  a fixed reason. `REASONS` gains `ResultTooLarge: result_too_large`.
- Recording: MCP's `refused()` already records every refusal, 422s included. The core recorder
  (`record_refusals`, which serves HTTP) records only statuses 403 and 409, so as written it would
  write **no** row for a 422. It gains one rule: it also records an
  error whose type is `ResultTooLarge`, matched by exception type, never by status. Every other
  422 (`InvalidGoal`, a bad shape, a missing evidence) still writes no row, as on main. An oversized
  call over HTTP or MCP then writes exactly one row with reason `result_too_large`.

## 6. Storage and migration

- `result TEXT` (JSON) is added to the `goals` table and to `JSON_COLUMNS`. A database created by an
  earlier release has no such column, and the schema is `CREATE TABLE IF NOT EXISTS`.
- On a writable open, the store runs the migration inside `_tx()` (BEGIN IMMEDIATE). It re-reads
  `PRAGMA table_info(goals)` after taking the lock, and runs `ALTER TABLE goals ADD COLUMN result
  TEXT` only if the column is still missing. This is the pattern `_migrate_refusal_codes` already
  uses, so two openers racing on an old file add the column once and both succeed (E2). The race is
  tested deterministically, not by thread timing (F3): the test interleaves the two openers itself
  (§8 row 13).
- A `read_only=True` opener skips schema and migrations. On an old file, `SELECT *` returns no
  `result` column, and `_goal` today indexes every JSON column with `d[k]`, which would raise
  `KeyError: 'result'` (F2). `_goal` changes to decode only the JSON columns present in the row
  (`if d.get(k) is not None`), so the missing column falls to the dataclass default `result: null`.
  A read-only opener cannot write anyway.
- Old goals read `result: null`. This is the first change to the goals table after release, so it
  ships with its migration tests (§8, rows 10, 13 and 14).

## 7. OpenAPI and MCP

- `TransitionIn` gains `result: Result | None`, and a `Result` component (`media_type` enum,
  `content`) appears in the request schema. Running `python3 tools/gen-openapi.py` regenerates
  `docs/api/openapi.yaml`, and `tests/test_openapi.py::test_spec_is_current_with_its_generator`
  fails until it is regenerated.
- Responses: since the typed-response follow-up (`apuq/schemas.py`), the `Goal` response schema in
  `openapi.yaml` lists `result` (any JSON, null until set) with every other goal field.
- The MCP `close` and `complete` tools (`CompleteArgs`) take the same optional `result`, through the
  same core call and the same limit (`apuq serve --max-result-bytes` also reaches the `/mcp/` mount).

## 8. Tests that prove it (each must fail on main b7804b3, except the regression guards: row 3b and row 9's "first evidence logs no `result` key")

| # | Check | Known-negative |
|---|---|---|
| 1 | worker `evidence` with `result` → `testing`; the verifier passes; `GET /goals/{ref}` and `?state=done` return the same `result` | on main the field is absent from the response |
| 2 | `result` on `pass`, `heartbeat`, `fail` or any other action → 422, goal unchanged | — |
| 3 | `result` one byte over the limit → 422 `ResultTooLarge` over HTTP, state and version unchanged, no log event, exactly one refusal row `result_too_large` without content; exactly at the limit → accepted; `--max-result-bytes` sets the limit | a limit below 1 is refused at startup; on main's recorder (403/409 only) the oversized call writes 0 rows (F1) |
| 3b | **regression guard** (passes on main too): other 422s over HTTP, including a core-raised one (a missing evidence), a bad `media_type` and `result` on `heartbeat`, still write **no** refusal row | the recorder matches `ResultTooLarge` by type, so a recorder matching status 422 would write rows here and fail this row |
| 4 | an unknown `media_type`, non-string `content` for a text type, null content, or an extra key → 422; the same call with a well-formed result → 200 | on main every `result` is 422, so the follow-up 200 fails |
| 5 | an outsider without `view` → 403 on `GET /goals/{ref}` and on the listing; a scoped `view` credential for another queue → 403 | — |
| 6 | the verifier or owner sending `evidence` with `result` → 403, `result` unchanged | — |
| 7 | the `evidence` log event holds `bytes` and `sha256`, and the sha256 matches the stored content | the content string is **not** found anywhere in `GET /goals/{ref}/log` or the refusals rows |
| 8 | after `done`, `evidence` with a new `result` → 409 and `result` unchanged | — |
| 9 | `fail` keeps the old `result`; the next `evidence` replaces it; the log has two hashes; an `evidence` without `result` clears it and logs `result: null`; a first evidence without a result logs no `result` key | — |
| 10 | a DB file in main's schema (one goal, no `result` column) opens, gains the column, and old goals read `result: null` | with the migration disabled, `evidence` with `result` on that file fails with `no such column: result` (E3) |
| 11 | `tests/test_openapi.py`: the route parity still holds (refusals route included); the spec is regenerated and shows the `Result` schema | the old yaml fails `test_spec_is_current_with_its_generator` |
| 12 | an oversized result over MCP `close` and `complete` → refused cleanly (`isError`, 422 `ResultTooLarge`), goal unchanged, exactly one refusal row `result_too_large` with no content; a fitting result is stored | — |
| 13 | forced interleaving, no threads: opener A reads `table_info` (no column), then opener B opens the file and migrates it, then A continues; A finds the column inside its lock and skips; both succeed; `table_info` has exactly one `result` column | the same interleaving with A's re-check inside the lock removed (A acts on its first read) fails with `duplicate column name` |
| 14 | a `read_only=True` store on an un-migrated main-era file reads the old goal with `result: null`, and the file still has no `result` column | with `_goal` indexing `d["result"]` as on main, the same read raises `KeyError: 'result'` (F2) |
| 15 | `pass` logs `result_sha256` equal to the handed-in hash; an `override` after a `fail` logs the kept result's hash; a goal without a result logs null | — |

The full suite and these tests are run by a non-author before merge.

## Not in scope

There is no rendering, no blob storage, no result streaming, and no change to `evidence` or to who
may close a goal. Billing and metering for the hosted API are phase D.
