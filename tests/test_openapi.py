"""docs/api/openapi.yaml describes exactly the routes `apuq serve` registers, no more and no fewer."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import re
from pathlib import Path

import pytest
import yaml
from fastapi.routing import APIRoute

from apuq.http import create_app

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "docs" / "api" / "openapi.yaml"
METHODS = {"get", "post", "put", "patch", "delete"}


def app():
    return create_app(":memory:", {hashlib.sha256(b"x").hexdigest(): "t"})


def served(a) -> set[tuple[str, str]]:
    # A path converter ({principal:path}, apuq#12's slash-principal grants route) is published as {principal}.
    return {(m.lower(), re.sub(r"\{(\w+):\w+\}", r"{\1}", r.path)) for r in a.routes if isinstance(r, APIRoute)
            for m in r.methods if m.lower() in METHODS}


def documented(spec: dict) -> set[tuple[str, str]]:
    return {(m, p) for p, ops in spec["paths"].items() for m in ops if m in METHODS}


def mismatch(a, spec: dict) -> dict[str, set]:
    s, d = served(a), documented(spec)
    return {"undocumented": s - d, "not served": d - s}


@pytest.fixture(scope="module")
def spec() -> dict:
    return yaml.safe_load(SPEC.read_text())


def test_every_served_route_is_documented_and_every_documented_route_is_served(spec):
    assert len(served(app())) >= 17
    assert mismatch(app(), spec) == {"undocumented": set(), "not served": set()}


def test_known_negative_a_route_removed_from_the_spec_fails(spec):
    cut = copy.deepcopy(spec)
    del cut["paths"]["/goals/{ref}/log"]
    assert mismatch(app(), cut)["undocumented"] == {("get", "/goals/{ref}/log")}
    cut = copy.deepcopy(spec)
    del cut["paths"]["/queues/{queue}/goals"]["post"]
    assert mismatch(app(), cut)["undocumented"] == {("post", "/queues/{queue}/goals")}


def test_known_negative_a_spec_route_the_server_lacks_fails(spec):
    extra = copy.deepcopy(spec)
    extra["paths"]["/goals/{ref}/result"] = {"get": {"responses": {}}}
    assert mismatch(app(), extra)["not served"] == {("get", "/goals/{ref}/result")}


def test_known_negative_a_new_server_route_fails(spec):
    a = app()
    a.get("/queues/{queue}/stats")(lambda queue: {})
    assert mismatch(a, spec)["undocumented"] == {("get", "/queues/{queue}/stats")}


def test_spec_is_current_with_its_generator(spec):
    """Schemas too: a changed request body or response must be regenerated (tools/gen-openapi.py)."""
    gen = importlib.util.spec_from_file_location("gen_openapi", ROOT / "tools" / "gen-openapi.py")
    module = importlib.util.module_from_spec(gen)
    gen.loader.exec_module(module)
    assert spec == module.build()


def test_bearer_is_required_everywhere_but_healthz(spec):
    assert spec["security"] == [{"bearer": []}]
    open_ops = {p for p, ops in spec["paths"].items() for op in ops.values() if op.get("security") == []}
    assert open_ops == {"/healthz"}


# Query bounds: what the spec publishes must be what the server enforces.

def probe_client():
    from fastapi.testclient import TestClient
    token = "t" * 48
    c = TestClient(create_app(":memory:", {hashlib.sha256(token.encode()).hexdigest(): "owner-q"}))
    c.headers["Authorization"] = f"Bearer {token}"
    assert c.post("/queues", json={"name": "Q"}).status_code == 201
    return c


def query_params(spec: dict):
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            for p in op.get("parameters", []):
                if p["in"] == "query":
                    yield method, path, p


def bound_mismatches(spec: dict) -> list[str]:
    """Probe the server at and just past every bound the spec states. Where the spec states none,
    probe far out and expect acceptance, so an unpublished server limit also fails."""
    c, out = probe_client(), []
    for method, path, p in query_params(spec):
        url = path.replace("{queue}", "Q")
        if "{" in url:
            continue  # needs a goal in a given state (e.g. /goals/{ref}/input); covered by its own test (fencing row 16)
        schema = p["schema"]
        options = [s for s in schema.get("anyOf", [schema]) if s.get("type") != "null"][0]
        if options.get("type") == "integer":
            lo, hi = options.get("minimum"), options.get("maximum")
            cases = ([(lo, 200), (lo - 1, 422)] if lo is not None else [(-10**6, 200)]) + \
                    ([(hi, 200), (hi + 1, 422)] if hi is not None else [(10**9, 200)])
        else:
            enum = options.get("enum")
            cases = [(v, 200) for v in enum] + [("not-a-state", 422)] if enum else [("anything", 200)]
        for value, want in cases:
            got = c.request(method.upper(), url, params={p["name"]: value}).status_code
            if got != want:
                out.append(f"{method} {path} {p['name']}={value!r}: spec implies {want}, server gave {got}")
    return out


def test_published_query_bounds_match_what_the_server_enforces(spec):
    names = {(path, p["name"]) for _, path, p in query_params(spec)}
    assert ("/queues/{queue}/refusals", "limit") in names  # the probe covers the bounded params
    assert bound_mismatches(spec) == []


@pytest.mark.parametrize("change", ["widen-max", "widen-min", "drop-max", "add-enum-value"])
def test_known_negative_a_wrong_bound_in_the_spec_fails(spec, change):
    cut = copy.deepcopy(spec)
    params = {(path, p["name"]): p for _, path, p in query_params(cut)}
    limit = params[("/queues/{queue}/refusals", "limit")]["schema"]
    after = params[("/queues/{queue}/refusals", "after")]["schema"]
    state = params[("/queues/{queue}/goals", "state")]["schema"]["anyOf"][0]
    if change == "widen-max":
        limit["maximum"] += 1
    elif change == "widen-min":
        after["minimum"] -= 1
    elif change == "drop-max":
        del limit["maximum"]
    else:
        state["enum"].append("archived")
    assert bound_mismatches(cut) != []


def test_generator_refuses_a_bound_for_a_parameter_that_does_not_exist(monkeypatch):
    gen = importlib.util.spec_from_file_location("gen_openapi", ROOT / "tools" / "gen-openapi.py")
    module = importlib.util.module_from_spec(gen)
    gen.loader.exec_module(module)
    monkeypatch.setitem(module.QUERY_BOUNDS, ("/goals/{ref}/log", "limit"), {"maximum": 1000})
    with pytest.raises(SystemExit, match="does not have"):
        module.build()


def test_served_openapi_equals_generator(server):
    """The schema consumed by /docs must match the published client contract."""
    gen = importlib.util.spec_from_file_location("gen_openapi", ROOT / "tools" / "gen-openapi.py")
    module = importlib.util.module_from_spec(gen)
    gen.loader.exec_module(module)
    with server.client() as client:
        response = client.get("/openapi.json")
        assert response.status_code == 200
        actual = response.json()
        assert actual == module.build()
        assert actual["security"] == [{"bearer": []}]
        assert client.get("/docs").status_code == 200
        # Publishing a security scheme must not change actual authentication.
        assert client.get("/queues/Q/goals").status_code == 401
