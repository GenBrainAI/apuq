# APUQ HTTP API quickstart

This walks one goal through an APUQ queue with `curl`: create a queue, add work, let a worker
claim and finish it, have a different identity verify it, then pull the done work and read its
log. The full contract is [`openapi.yaml`](openapi.yaml), which is generated from the server's
own routes (`python3 tools/gen-openapi.py`) and checked against them by `tests/test_openapi.py`.

## 1. Start a server with three identities

Each caller is identified only by its bearer token. The server stores SHA-256 digests of the
tokens, never the tokens themselves. Here we make three random tokens for the local example:
`owner-q` owns the queue, `w/1` is a worker and `verifier-v` closes the work.

```sh
mkdir -p tokens
for id in owner-q w-1 verifier-v; do
  python3 -c 'import secrets; print(secrets.token_urlsafe(48))' > "tokens/$id"
done
apuq hash-token --identity owner-q < tokens/owner-q > tokens.json
apuq hash-token --identity w/1 --tokens tokens.json < tokens/w-1 > tokens.next.json && mv tokens.next.json tokens.json
apuq hash-token --identity verifier-v --tokens tokens.json < tokens/verifier-v > tokens.next.json && mv tokens.next.json tokens.json
PORT=${PORT:-8080}   # set PORT first if 8080 is taken on this machine
apuq serve --db apuq.db --tokens tokens.json --host 127.0.0.1 --port "$PORT" &
# wait until the server answers (up to 10 s); a busy port or a failed start prints a warning
for i in $(seq 50); do curl -sf "http://127.0.0.1:$PORT/healthz" >/dev/null && break; sleep 0.2; done
curl -sf "http://127.0.0.1:$PORT/healthz" >/dev/null \
  || echo "apuq serve is not answering on port $PORT: stop here and check the port" >&2
```

In production, take each token from your secret store instead of generating it next to the
server, and never put a token on a command line or in a log.

```sh
APUQ=http://127.0.0.1:$PORT
OWNER="Authorization: Bearer $(cat tokens/owner-q)"
WORKER="Authorization: Bearer $(cat tokens/w-1)"
VERIFIER="Authorization: Bearer $(cat tokens/verifier-v)"

curl -s $APUQ/healthz                   # {"status":"ok"}  (no token needed)
curl -s -H "$OWNER" $APUQ/whoami        # {"identity":"owner-q"}
```

## 2. Create a work queue

The caller who creates a queue owns it. `apu_type` names the kind of worker the queue serves:
every instance of that type (`w/1`, `w/2`, …) may work on it without a further grant.

```sh
curl -s -H "$OWNER" -H 'Content-Type: application/json' -X POST $APUQ/queues \
  -d '{"name": "Q", "domain": "demo", "apu_type": "w"}'
# 201 {"name":"Q","owner":"owner-q","domain":"demo","apu_type":"w","wip":3}
```

The verifier needs the `verify` right on the queue:

```sh
curl -s -H "$OWNER" -H 'Content-Type: application/json' -X POST $APUQ/queues/Q/grants \
  -d '{"principal": "verifier-v", "right": "verify"}'
# 201 {"queue":"Q","principal":"verifier-v","right":"verify"}
```

## 3. Add work

A goal states one outcome and its acceptance checks. Its ref is `<queue>:<id>`.

```sh
curl -s -H "$OWNER" -H 'Content-Type: application/json' -X POST $APUQ/queues/Q/goals \
  -d '{"goal": "Summarise the report", "size": "S",
       "acceptance": [{"check": "the summary names all three findings"},
                      {"check": "an empty report is refused", "known_negative": true}]}'
# 201 {"ref":"Q:1","queue":"Q","id":1,"goal":"Summarise the report","owner":"owner-q","state":"todo",...}
```

## 4. A worker takes the work

The worker claims the next goal, keeps its lease alive with a heartbeat, and hands in evidence
(how it checked the work) together with its `result` (the work itself). That moves the goal to
`testing`.

```sh
curl -s -H "$WORKER" -X POST $APUQ/queues/Q/claim
# 200 {"goal":{"ref":"Q:1","state":"in_progress","worker":"w/1",...}}   ({"goal":null} if nothing is ready)

curl -s -H "$WORKER" -H 'Content-Type: application/json' -X POST $APUQ/goals/Q:1/transition \
  -d '{"action": "heartbeat"}'

curl -s -H "$WORKER" -H 'Content-Type: application/json' -X POST $APUQ/goals/Q:1/transition \
  -d '{"action": "evidence", "evidence": {"checked": "all three findings cited"},
       "result": {"media_type": "text/markdown", "content": "## Summary\nthree findings: A, B, C"}}'
# 200 {"ref":"Q:1","state":"testing","evidence":{"checked":"all three findings cited"},
#      "result":{"media_type":"text/markdown","content":"## Summary\nthree findings: A, B, C"},...}
```

The worker can't close its own work; it is refused with 403 and `"role": "verifier"`:

```sh
curl -s -H "$WORKER" -H 'Content-Type: application/json' -X POST $APUQ/goals/Q:1/transition \
  -d '{"action": "pass"}'
# 403 {"detail":"refused: pass on Q:1 needs verifier; ...","error":"RoleRefused","role":"verifier"}
```

## 5. A different identity verifies

```sh
curl -s -H "$VERIFIER" -H 'Content-Type: application/json' -X POST $APUQ/goals/Q:1/transition \
  -d '{"action": "pass", "note": "checked all three findings"}'
# 200 {"ref":"Q:1","state":"done",...}
```

`{"action": "fail", "note": "..."}` sends the goal back to the worker (`in_progress`) instead.

## 6. Pull done work and read its log

```sh
curl -s -H "$OWNER" "$APUQ/queues/Q/goals?state=done"
# 200 {"queue":"Q","goals":[{"ref":"Q:1","state":"done","result":{"media_type":"text/markdown",...},...}]}

curl -s -H "$OWNER" $APUQ/goals/Q:1/log
# 200 {"ref":"Q:1","log":[{"event":"created","actor":"owner-q",...},{"event":"claim","actor":"w/1",...},
#      {"event":"heartbeat",...},{"event":"evidence",...},{"event":"pass","actor":"verifier-v",...}]}
```

The finished work is the goal's `result`. Only the worker sets it, and only with `evidence`.
`media_type` is one of `text/plain`, `text/markdown`, `application/json` (where `content` may be any
JSON value) or `text/uri-list`. The limit is 256 KiB by default (`apuq serve --max-result-bytes`);
a bigger result is refused with 422 `ResultTooLarge` and one refusal row without the content.
Larger output belongs in your own storage, with a `text/uri-list` result that points to it. After a `fail`, the old result stays until the worker's
next evidence replaces it; once the goal is `done` it can't change. The log records the result's
size and sha256, not its content. Design: [docs/design/result-field.md](../design/result-field.md).

## Errors

Every refusal returns JSON with `detail` (readable text) and `error` (the refusal class):

| Status | Meaning |
|---|---|
| 401 | missing or unknown bearer token |
| 403 | a missing grant (`missing_grant` names the right, queue and principal) or the wrong role (`role`) |
| 404 | no such queue, goal or credential |
| 409 | the goal's state, a concurrent change or the queue's WIP limit refuses the call |
| 422 | the request is invalid, including a `result` over the server's limit (`ResultTooLarge`). A body that fails validation comes back in FastAPI's `detail` list form |

## Other calls

- `GET /queues/{queue}`: the queue and the caller's `my_rights`, only with queue rights.
  Without rights, bootstrap and scoped callers receive the same 403 whether or not
  the queue exists. Scoped callers additionally require `view` within their ceiling.
- `GET /queues/{queue}/goals`: every goal; `?state=` takes one of proposed, todo, in_progress,
  testing, blocked, done, declined, cancelled.
- `GET /goals/{ref}`, `POST /goals/{ref}/claim`: read or claim one goal by ref.
- `POST /goals/{ref}/transition`, other actions: `release`, `block` (`kind`: money or credential),
  `unblock`, `accept`, `decline`, `override`, `cancel` (with `reason`), and `usage` (`tokens`).
- `GET` and `DELETE /queues/{queue}/grants...`: list or revoke grants (the owner sees all of them).
- `GET /queues/{queue}/refusals?after=0&limit=100`: the owner reads the queue's refused calls (an
  audit trail without request content), paged by `after`, with `limit` from 1 to 1000.
- `POST|GET /queues/{queue}/credentials`, `DELETE /queues/{queue}/credentials/{cid}`: the owner
  issues, lists and revokes queue-scoped tokens with `view`, `run` or `write`. The new token is
  returned once, at issue.
