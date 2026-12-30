"""G014: scripts/import_goals.py moves markdown goal files into a served queue."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import AGENT_CEO, PEER_CEO, MAINTAINER, OUTSIDER
from quiet_env import QuietEnv, quiet, quiet_start

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "import_goals.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
REPO = "example-org/planning"  # the --source-repo the fixtures are read as

_spec = importlib.util.spec_from_file_location("import_goals", SCRIPT)
imp = importlib.util.module_from_spec(_spec)
sys.modules["import_goals"] = imp
_spec.loader.exec_module(imp)


def run(*args: str, token: str | None = None,
        source_repo: str | None = REPO) -> subprocess.CompletedProcess:
    # A QuietEnv inside quiet_start(): a failed start renders neither env nor stdlib's env_list
    # under -l (apuq #110 CSO NIT 1: 11 cases printed both canaries when this start failed).
    env = QuietEnv({k: v for k, v in os.environ.items() if k not in (imp.TOKEN_ENV, imp.URL_ENV)})
    if token:
        env[imp.TOKEN_ENV] = token
    if source_repo:
        args = (*args, "--source-repo", source_repo)
    with quiet_start():
        return quiet(subprocess.run([sys.executable, str(SCRIPT), *args], env=env, capture_output=True,
                                    text=True, timeout=120))


# the parser

def test_parse_header_sections_and_state():
    g = imp.parse_file(FIXTURES / "goals" / "G002-core.todo.md", REPO)
    assert (g.num, g.state) == ("G002", "todo")
    assert g.header["Assignee"] == PEER_CEO and g.header["Verifier"] == AGENT_CEO
    assert g.header["Seat"] == "team-apuq"
    assert g.brief == "Build the core.\nUse seats in parallel."
    assert g.constraints == "No secrets in the repo."
    assert g.acceptance == [
        {"check": "pytest at the PR head passes.", "known_negative": False},
        {"check": "Known-negative: a write without a grant is refused, naming the missing grant.",
         "known_negative": True}]
    assert g.log == ["- 2026-10-20T14:29Z agent-ceo: created."]
    assert g.guards == [("goal", "G001")]


def test_parse_guards_kn_marker_and_acceptance_note():
    g = imp.parse_file(FIXTURES / "goals" / "G005-cache.testing.md", REPO)
    assert g.state == "testing"
    assert g.guards == [("pred", "pr_merged(GenBrainAI/apu, 4)")]
    assert g.acceptance_note == "Revised by agent-ceo at 2026-10-20T16:04Z."
    assert [a["known_negative"] for a in g.acceptance] == [False, True]
    assert imp.parse_file(FIXTURES / "goals" / "G003-served.in-progress.md", REPO
                          ).acceptance[1]["known_negative"]  # "KN:"
    assert imp.parse_guard("file docs/spec.md exists", REPO) == [
        ("pred", f"file_exists({REPO}, main, docs/spec.md)")]
    assert imp.parse_guard("none", "r") == []


@pytest.mark.parametrize("edit, named", [
    (lambda t: t.replace("Known-negative: ", ""), "known-negative"),
    (lambda t: t.replace("Guard: goal G001 done", "Guard: when ready"), "Guard"),
    (lambda t: t.replace("Size: L", "Size: XL"), "Size"),
    (lambda t: t.replace("Priority: 1", "Priority: 9"), "Priority"),
    (lambda t: t.replace("Seat: team-apuq", "Colour: blue"), "Colour"),
    (lambda t: t.replace("Verifier: agent-ceo\n", ""), "Verifier"),
])
def test_known_negative_unmappable_file_refused_naming_the_field(tmp_path, edit, named):
    text = (FIXTURES / "goals" / "G002-core.todo.md").read_text()
    (tmp_path / "G002-core.todo.md").write_text(edit(text))
    files, errors = imp.parse_dir(tmp_path, REPO)
    assert files == [] and len(errors) == 1
    assert named in errors[0][1]
    r = run(str(tmp_path))
    assert r.returncode == 1 and "Nothing written" in r.stdout and named in r.stdout


def test_plan_orders_by_guard_and_maps_states():
    files, errors = imp.parse_dir(FIXTURES, REPO)
    assert errors == []
    steps = imp.plan(files, "Q", [], REPO)
    assert [(s.file.num, s.action, s.ref) for s in steps] == [
        ("G001", "skip", ""), ("G002", "create", "Q:1"), ("G003", "create", "Q:2"),
        ("G005", "create", "Q:3"), ("G004", "create", "Q:4")]  # G005 first: G004 waits on it
    refs = {s.file.num: s.ref for s in steps}
    g2, g4 = (imp.payload(s, refs, REPO) for s in steps if s.file.num in ("G002", "G004"))
    assert g2["guard"] == []  # goal G001 done already holds
    assert "Guard held at import: goal G001 done" in g2["brief"]
    assert g2["brief"].startswith(f"Source: {REPO} goals/G002-core.todo.md")
    assert "Seat: team-apuq" in g2["brief"] and "Log (from the file" in g2["brief"]
    assert (g2["size"], g2["priority"], g2["owner"]) == ("L", 1, MAINTAINER)
    assert g4["guard"] == ["goal_done(Q:3)"]


def test_dry_run_offline_writes_nothing_and_prints_every_file():
    r = run(str(FIXTURES))
    response_matches = r.returncode == 0
    assert response_matches, 'unexpected command or HTTP response'
    assert "G001  done         skip" in r.stdout
    assert "G005  testing      create  goals:3" in r.stdout
    assert "dry run: 4 create, 0 exists, 1 skip, 0 error. Nothing written" in r.stdout
    assert run(str(FIXTURES), "--apply").returncode == 2  # --apply needs a server


def test_token_is_never_an_argument():
    r = run(str(FIXTURES), "--token", "x")
    assert r.returncode == 2 and "unrecognized arguments: --token" in r.stderr


def test_known_negative_source_repo_has_no_default():
    r = run(str(FIXTURES), source_repo=None)
    assert r.returncode == 2 and "the following arguments are required: --source-repo" in r.stderr
    assert r.stdout == ""


# against a started server (conftest's `apuq serve` subprocess)

def goals_queue(server, name: str) -> None:
    """The bootstrap of deploy/README.md: maintainer owns the queue, both CEOs hold write."""
    with server.client(MAINTAINER) as c:
        assert c.post("/queues", json={"name": name, "domain": "goals"}).status_code == 201
        for ceo in (AGENT_CEO, PEER_CEO):
            assert c.post(f"/queues/{name}/grants", json={"principal": ceo, "right": "write"}
                          ).status_code == 201


def test_known_negative_import_without_write_grant_refused_nothing_written(server):
    goals_queue(server, "IMP1")
    # Dry-run reads existing goals; view does not authorize the apply write.
    with server.client(MAINTAINER) as owner:
        assert owner.post("/queues/IMP1/grants",
                          json={"principal": OUTSIDER, "right": "view"}).status_code == 201
    r = run(str(FIXTURES), "--url", server.url, "--queue", "IMP1", token=server.token[OUTSIDER])
    assert r.returncode == 0  # the dry run says what the server will do
    assert f"new goals land refused: missing grant: write on IMP1 for {OUTSIDER}" in r.stdout
    r = run(str(FIXTURES), "--url", server.url, "--queue", "IMP1", "--apply",
            token=server.token[OUTSIDER])
    assert r.returncode == 1
    assert f"G002 refused: 403 missing grant: write on IMP1 for {OUTSIDER}" in r.stdout
    assert "stopped: 0 created" in r.stdout
    with server.client(MAINTAINER) as c:
        assert c.get("/queues/IMP1/goals").json()["goals"] == []


def test_dry_run_against_server_writes_nothing(server):
    goals_queue(server, "IMP2")
    r = run(str(FIXTURES), "--url", server.url, "--queue", "IMP2", token=server.token[PEER_CEO])
    response_matches = r.returncode == 0
    assert response_matches, 'unexpected command or HTTP response'
    assert f"queue: IMP2 ({server.url} as {PEER_CEO}); new goals land todo" in r.stdout
    assert "G004  todo         create  IMP2:4" in r.stdout
    with server.client(MAINTAINER) as c:
        assert c.get("/queues/IMP2/goals").json()["goals"] == []


def test_apply_creates_goals_then_each_ceo_claims_and_the_other_closes(server):
    goals_queue(server, "IMP3")
    r = run(str(FIXTURES), "--url", server.url, "--queue", "IMP3", "--apply",
            token=server.token[PEER_CEO])
    response_matches = r.returncode == 0
    assert response_matches, 'unexpected command or HTTP response'
    assert "applied: 4 created, 0 already there, 1 skipped." in r.stdout
    with server.client(MAINTAINER) as c:
        goals = {g["brief"].split()[2].split("-")[0][len("goals/"):]: g
                 for g in c.get("/queues/IMP3/goals").json()["goals"]}
        assert sorted(goals) == ["G002", "G003", "G004", "G005"]
        assert {g["state"] for g in goals.values()} == {"todo"}
        assert goals["G004"]["guard"] == [f"goal_done({goals['G005']['ref']})"]
        assert (goals["G002"]["assignee"], goals["G002"]["verifier"]) == (PEER_CEO, AGENT_CEO)
        assert goals["G002"]["constraints"] == "No secrets in the repo."
        assert c.get(f"/goals/{goals['G002']['ref']}/log").json()["log"][0]["actor"] == PEER_CEO

    # a re-run creates nothing twice
    r = run(str(FIXTURES), "--url", server.url, "--queue", "IMP3", "--apply",
            token=server.token[PEER_CEO])
    assert r.returncode == 0 and "applied: 0 created, 4 already there" in r.stdout

    # G014 acceptance 1, in miniature: each CEO claims with its own key, the other one closes
    for goal, worker, verifier in (("G002", PEER_CEO, AGENT_CEO), ("G003", AGENT_CEO, PEER_CEO)):
        ref = goals[goal]["ref"]
        with server.client(verifier) as v:  # the verifier never works the goal it closes
            assert v.post(f"/goals/{ref}/claim").status_code == 403
        with server.client(worker) as w:
            assert w.post(f"/goals/{ref}/claim").json()["worker"] == worker
            w.post(f"/goals/{ref}/transition",
                   json={"action": "evidence", "evidence": {"sha": "abc"}}).raise_for_status()
            assert w.post(f"/goals/{ref}/transition", json={"action": "pass"}).status_code == 403
        with server.client(verifier) as v:
            r = v.post(f"/goals/{ref}/transition", json={"action": "pass", "note": "ran it"})
            assert r.status_code == 200 and r.json()["state"] == "done"
