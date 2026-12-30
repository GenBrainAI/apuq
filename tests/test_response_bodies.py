"""Every HTTP response body stays byte-for-byte what the server returned before typed responses.

tests/fixtures/responses.json was recorded at 7af531e, before any response_model existed:
    python3 tests/test_response_bodies.py --record
Q-T6 adds only hidden=0 to the two GET goal-list fixtures. The scenario calls every route, including one tools/call on the /mcp/ mount, with a fake clock, and
compares each status code and response body (headers are not compared). Exactly two kinds of value
are masked in the bodies, everything else is compared byte for byte:
- the token and the credential id returned by POST /queues/Q/credentials, replaced by <random>
  wherever they appear (that response and the later credential list and revoke);
- an ISO-8601 UTC timestamp written as a bare JSON string ("YYYY-MM-DDTHH:MM:SS[.ffffff]+00:00",
  regex TS), replaced by <ts>. A timestamp inside an escaped JSON string is NOT masked: the MCP
  tools/call body carries the goal again as JSON text (\"created_at\": \"2026-...\"), which TS
  does not match, so that copy is compared byte for byte. In this scenario every timestamp in a body
  comes from the fake clock (created_at, log and refusal "at"), so both forms are deterministic.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "responses.json"
TS = re.compile(r'"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?\+00:00"')
IDENTITIES = ("owner-q", "w/1", "verifier-v", "principal-p")


def scenario(tmp: Path) -> list[dict]:
    sys.path.insert(0, str(ROOT))
    from fastapi.testclient import TestClient
    from apuq import FakeClock
    from apuq.http import create_app

    tokens = {identity: hashlib.sha256(identity.encode()).hexdigest() * 2 for identity in IDENTITIES}
    app = create_app(str(tmp / "q.db"), {hashlib.sha256(t.encode()).hexdigest(): i for i, t in tokens.items()},
                     enable_mcp=True, clock=FakeClock())
    secrets: list[str] = []
    out: list[dict] = []

    with TestClient(app, raise_server_exceptions=False) as c:  # a 500 is recorded, not raised
        def call(name, method, url, who=None, **kw):
            headers = {"Authorization": f"Bearer {tokens[who]}"} if who else {}
            headers.update(kw.pop("headers", {}))
            r = c.request(method, url, headers=headers, **kw)
            body = r.content.decode()
            for s in secrets:
                body = body.replace(s, "<random>")
            out.append({"name": name, "status": r.status_code, "body": TS.sub('"<ts>"', body)})
            return r

        acc = [{"check": "the summary names all three findings"},
               {"check": "an empty report is refused", "known_negative": True}]
        call("healthz", "GET", "/healthz")
        call("whoami", "GET", "/whoami", "owner-q")
        call("create queue", "POST", "/queues", "owner-q", json={"name": "Q", "domain": "demo", "apu_type": "w"})
        call("get queue", "GET", "/queues/Q", "owner-q")
        call("get queue as worker", "GET", "/queues/Q", "w/1")
        call("grant", "POST", "/queues/Q/grants", "owner-q", json={"principal": "verifier-v", "right": "verify"})
        call("grants as owner", "GET", "/queues/Q/grants", "owner-q")
        call("grants as verifier", "GET", "/queues/Q/grants", "verifier-v")
        issued = call("issue credential", "POST", "/queues/Q/credentials", "owner-q",
                      json={"identity": "reader", "rights": ["view"]})
        secrets += [issued.json()["token"], issued.json()["id"]]
        out[-1]["body"] = issued.content.decode().replace(secrets[-2], "<random>").replace(secrets[-1], "<random>")
        call("list credentials", "GET", "/queues/Q/credentials", "owner-q")
        call("add goal", "POST", "/queues/Q/goals", "owner-q", json={"goal": "Summarise the report", "size": "S",
                                                                      "acceptance": acc})
        call("add goal with fields", "POST", "/queues/Q/goals", "owner-q",
             json={"goal": "Second", "acceptance": acc, "priority": 1, "brief": "b", "constraints": "c",
                   "verifier": "verifier-v", "guard": ["goal_done(Q:1)"]})
        call("list goals", "GET", "/queues/Q/goals", "owner-q")
        call("claim next", "POST", "/queues/Q/claim", "w/1")  # Q:1: Q:2 waits on goal_done(Q:1)
        call("get goal", "GET", "/goals/Q:1", "w/1")
        call("heartbeat", "POST", "/goals/Q:1/transition", "w/1", json={"action": "heartbeat"})
        call("usage", "POST", "/goals/Q:1/transition", "w/1", json={"action": "usage", "tokens": 1200})
        call("evidence with result", "POST", "/goals/Q:1/transition", "w/1",
             json={"action": "evidence", "evidence": {"checked": "all three"},
                   "result": {"media_type": "application/json", "content": {"findings": ["A", "B", "C"]}}})
        call("worker pass refused", "POST", "/goals/Q:1/transition", "w/1", json={"action": "pass"})
        call("fail", "POST", "/goals/Q:1/transition", "verifier-v", json={"action": "fail", "note": "missing C"})
        call("evidence again", "POST", "/goals/Q:1/transition", "w/1",
             json={"action": "evidence", "evidence": "e2",
                   "result": {"media_type": "text/plain", "content": "A, B, C"}})
        call("pass", "POST", "/goals/Q:1/transition", "verifier-v", json={"action": "pass", "note": "ok"})
        call("done listing", "GET", "/queues/Q/goals?state=done", "owner-q")
        call("goal log", "GET", "/goals/Q:1/log", "verifier-v")
        call("claim by ref", "POST", "/goals/Q:2/claim", "w/1")
        call("block", "POST", "/goals/Q:2/transition", "w/1", json={"action": "block", "kind": "credential", "note": "n"})
        call("unblock", "POST", "/goals/Q:2/transition", "owner-q", json={"action": "unblock"})
        call("release", "POST", "/goals/Q:2/transition", "w/1", json={"action": "release"})
        call("cancel", "POST", "/goals/Q:2/transition", "owner-q", json={"action": "cancel", "reason": "r"})
        call("claim next when none ready", "POST", "/queues/Q/claim", "w/1")
        call("outsider refused", "GET", "/goals/Q:1", "principal-p")
        call("refusals", "GET", "/queues/Q/refusals", "owner-q")
        call("refusals page", "GET", "/queues/Q/refusals?after=0&limit=1", "owner-q")
        call("revoke grant", "DELETE", "/queues/Q/grants/verifier-v/verify", "owner-q")
        call("revoke credential", "DELETE", f"/queues/Q/credentials/{secrets[1]}", "owner-q")
        call("unauthenticated", "GET", "/whoami")
        mcp = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        call("mcp tools/call list", "POST", "/mcp/", "w/1", headers=mcp,
             content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": "list", "arguments": {"queue": "Q", "state": "done"}}}))
    return out


def mismatches(got: list[dict], want: list[dict]) -> list[str]:
    assert [x["name"] for x in got] == [x["name"] for x in want]
    return [g["name"] for g, w in zip(got, want) if (g["status"], g["body"]) != (w["status"], w["body"])]


def test_every_response_body_is_unchanged(tmp_path):
    assert mismatches(scenario(tmp_path), json.loads(FIXTURE.read_text())) == []


def goal_model(drop=None, swap=None, extra="forbid"):
    """apuq.schemas.Goal rebuilt with one field dropped or two fields swapped."""
    from pydantic import ConfigDict, create_model
    from apuq import schemas
    names = list(schemas.Goal.model_fields)
    if drop:
        names.remove(drop)
    if swap:
        i, j = names.index(swap[0]), names.index(swap[1])
        names[i], names[j] = names[j], names[i]
    fields = {n: (schemas.Goal.model_fields[n].annotation, ...) for n in names}
    return create_model("Goal", __config__=ConfigDict(extra=extra), **fields)


@pytest.mark.parametrize("variant", [
    {"drop": "result"},                        # forbid: the handler's extra key becomes a 500
    {"drop": "result", "extra": "ignore"},     # ignore: the field would be silently dropped
    {"swap": ("queue", "id")},                 # same fields, different wire order
])
def test_known_negative_a_goal_model_that_differs_fails(tmp_path, monkeypatch, variant):
    from apuq import schemas
    monkeypatch.setattr(schemas, "Goal", goal_model(**variant))
    bad = mismatches(scenario(tmp_path), json.loads(FIXTURE.read_text()))
    assert "get goal" in bad and "pass" in bad, bad


def test_models_follow_the_dataclasses_field_for_field():
    from dataclasses import fields
    from apuq import model, schemas
    assert list(schemas.Goal.model_fields) == ["ref"] + [f.name for f in fields(model.Goal)]
    assert list(schemas.Queue.model_fields) == [f.name for f in fields(model.Queue)]
    assert list(schemas.LogEvent.model_fields) == [f.name for f in fields(model.Event)]



# Claim fencing re-recorded the fixture. Removing every claim_generation key must give back the
# exact bodies recorded at 8e57b5c (sha256 of [(name, status, body)] below), so nothing else changed.
BEFORE_FENCING = "6ba9b8bfe7003e754b912500ddebf61cb50d5590b9f812263bd624033d963c2a"
CG = r'(?:"claim_generation":(?:\d+|null)|\\"claim_generation\\": (?:\d+|null))'


def without_claim_generation(body: str) -> str:
    body = re.sub(r',\s*' + CG, '', body)
    body = re.sub(CG + r',\s*', '', body)
    return re.sub(r'\{' + CG + r'\}', '{}', body)


# G032 (apuq#12, merged on #33, B-0471) adds five keys to every goal. On these fixtures every goal is an
# ordinary one, so the keys must sit exactly at their defaults; anything else would not be stripped.
# Q-T3 appends source:null only at this exact goal-field suffix, including the MCP text copy.
G032 = (r'(?:,"conversation":null,"context_revision":null,"instructions":"","context_refs":\[\],"continuation_depth":0,"source":null'
        r'|, \\"conversation\\": null, \\"context_revision\\": null, \\"instructions\\": \\"\\", '
        r'\\"context_refs\\": \[\], \\"continuation_depth\\": 0, \\"source\\": null)')


def without_fencing_and_g032(body: str) -> str:
    return without_claim_generation(re.sub(G032, '', body))


QUEUE_RESPONSES = {"create queue", "get queue", "get queue as worker"}


def queue_compat_body(entry):
    """Strip only the declared queue protocol and zero-hidden listing additions."""
    body = entry["body"]
    if entry["name"] in {"list goals", "done listing"}:
        pairs = json.loads(body, object_pairs_hook=list)
        assert [key for key, _ in pairs].count("hidden") == 1
        assert body.endswith(',"hidden":0}')
        return body.removesuffix(',"hidden":0}') + '}'
    if entry["name"] not in QUEUE_RESPONSES:
        return body
    pairs = json.loads(body, object_pairs_hook=list)
    assert [key for key, _ in pairs].count("protocol") == 1
    assert dict(pairs)["protocol"] == "goals"
    decoder = json.JSONDecoder()
    cursor = body.index('{') + 1
    preceding_comma = None
    while True:
        while body[cursor].isspace():
            cursor += 1
        field_start = cursor
        key, cursor = decoder.raw_decode(body, cursor)
        while body[cursor].isspace():
            cursor += 1
        assert body[cursor] == ':'
        cursor += 1
        while body[cursor].isspace():
            cursor += 1
        _, value_end = decoder.raw_decode(body, cursor)
        cursor = value_end
        while body[cursor].isspace():
            cursor += 1
        if key == 'protocol':
            if preceding_comma is not None:
                return body[:preceding_comma] + body[value_end:]
            # The first field owns its following comma instead.
            end = cursor + 1 if body[cursor] == ',' else cursor
            return body[:field_start] + body[end:]
        assert body[cursor] == ','
        preceding_comma = cursor
        cursor += 1


def bodies_sha(entries) -> str:
    return hashlib.sha256(json.dumps([(x["name"], x["status"], x["body"]) for x in entries],
                                     ensure_ascii=False).encode()).hexdigest()


def test_fixture_differs_from_8e57b5c_only_by_claim_generation_and_default_g032_keys():
    new = json.loads(FIXTURE.read_text())
    assert sum(len(re.findall(CG, x["body"])) for x in new) >= 20
    assert sum(len(re.findall(G032, x["body"])) for x in new) >= 20
    assert bodies_sha([{**x, "body": without_fencing_and_g032(queue_compat_body(x))} for x in new]) == BEFORE_FENCING


def test_known_negative_any_other_change_breaks_the_hash():
    new = json.loads(FIXTURE.read_text())
    stripped = [{**x, "body": without_fencing_and_g032(queue_compat_body(x))} for x in new]
    stripped[0] = {**stripped[0], "body": stripped[0]["body"].replace("ok", "OK")}
    assert bodies_sha(stripped) != BEFORE_FENCING


def test_known_negative_a_non_default_g032_value_is_not_stripped():
    new = json.loads(FIXTURE.read_text())
    i = next(n for n, x in enumerate(new) if '"continuation_depth":0' in x["body"])
    changed = [*new[:i], {**new[i], "body": new[i]["body"].replace('"continuation_depth":0', '"continuation_depth":1', 1)},
               *new[i + 1:]]
    assert bodies_sha([{**x, "body": without_fencing_and_g032(queue_compat_body(x))} for x in changed]) != BEFORE_FENCING

def test_known_negative_a_non_default_protocol_is_not_stripped():
    new = json.loads(FIXTURE.read_text())
    changed = [{**x, "body": x["body"].replace('"protocol":"goals"',
                                              '"protocol":"mixed"')} for x in new]
    with pytest.raises(AssertionError):
        [queue_compat_body(x) for x in changed]


if __name__ == "__main__" and "--record" in sys.argv:
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        FIXTURE.write_text(json.dumps(scenario(Path(d)), indent=1, ensure_ascii=False) + "\n")
    print(FIXTURE)


def test_protocol_on_non_queue_response_is_not_normalized():
    body = '{"ok":true,"protocol":"goals"}'
    assert without_fencing_and_g032(body) == body


@pytest.mark.parametrize("body", [
    '{"name":"Q"}',
    '{"name":"Q","protocol":"goals","protocol":"goals"}',
    '{"name":"Q","nested":{"protocol":"goals"}}',
])
def test_queue_protocol_compat_requires_exactly_one_top_level_field(body):
    with pytest.raises(AssertionError):
        queue_compat_body({"name": "get queue", "body": body})


def test_protocol_added_to_other_response_breaks_historic_hash():
    entries = json.loads(FIXTURE.read_text())
    entries[0]["body"] = entries[0]["body"][:-1] + ',"protocol":"goals"}'
    assert bodies_sha([{**x, "body": without_fencing_and_g032(queue_compat_body(x))}
                       for x in entries]) != BEFORE_FENCING


def test_source_on_non_goal_response_is_not_normalized():
    body = '{"ok":true,"source":null}'
    assert without_fencing_and_g032(body) == body


def test_non_default_source_breaks_historic_hash():
    entries = json.loads(FIXTURE.read_text())
    changed = [{**entry, "body": entry["body"].replace('"source":null', '"source":{}', 1)} for entry in entries]
    assert bodies_sha([{**entry, "body": without_fencing_and_g032(queue_compat_body(entry))} for entry in changed]) != BEFORE_FENCING


def test_listing_compatibility_never_hides_a_nonzero_hidden_count():
    entry = next(x for x in json.loads(FIXTURE.read_text()) if x["name"] == "list goals")
    with pytest.raises(AssertionError):
        queue_compat_body({**entry, "body": entry["body"].replace(',"hidden":0}', ',"hidden":1}')})
