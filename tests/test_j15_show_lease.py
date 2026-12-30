"""J15 GAP-4 and GAP-5 (apuq half), ceo 2026-12-08 17:4xZ on team-apu's design (board 770634ae0).

S2: a conversation commit stores the ``input_chars`` and ``compaction_recommended`` of the input the worker was
given (the same ``_input_payload``), so ``conversation show`` can display them; before S2 the revision has neither.
GAP-4: ``conversation show Q ID [--summary]``. GAP-5: ``server start --lease-seconds N`` (60..3600) reaches the
server's APUQ, ``queue refusals Q`` lists the queue's refusal rows, and the 600 s lease is in the CLI help and README.
Each row carries its known-negative. Red at 313b3783: none of these exist there.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from apuq import cli
from apuq.errors import InvalidGoal
from conftest import OWNER, WORKER, acc
from protocol_fixtures import conversation_q as q  # noqa: F401 - the fixture

README = Path(__file__).resolve().parents[1] / "README.md"


def _conversation(q, budget=64000):
    q.create_conversation(OWNER, "Q", id="c", objective="objective", instructions="keep",
                          context_budget_chars=budget)


LONG = "answer turn one " + "x" * 300  # turn 1 stays under 70% of 800; turn 2's input (holding it) crosses it


def _turn(q, text="turn one", revision=0, commit="commit-1", compaction=None, response=None):
    g = q.claim(WORKER, q.add_goal(OWNER, "Q", text, acceptance=acc(), conversation="Q:c").ref)
    seen = q.execution_input(WORKER, g.ref, g.claim_generation)
    q.commit_execution(WORKER, g.ref, commit_id=commit, claim_generation=g.claim_generation,
                       expected_revision=revision, response=response or "answer " + text,
                       compaction=compaction)
    return seen


def _revision(q, n):
    return q.store.get_record("revision", f"Q:c:{n}")


# --- S2 -------------------------------------------------------------------------------------------------------------

def test_s2_commit_stores_what_the_worker_saw(q):
    _conversation(q)
    seen = _turn(q)
    stored = _revision(q, 1)
    assert stored["input_chars"] == seen["input_chars"]
    assert stored["compaction_recommended"] is seen["compaction_recommended"] is False  # KN: 64000 is far above


def test_s2_recommendation_true_once_input_crosses_70_percent(q):
    _conversation(q, budget=800)
    first = _turn(q, response=LONG)
    second = _turn(q, "turn two", revision=1, commit="commit-2")
    assert first["compaction_recommended"] is False and second["compaction_recommended"] is True
    assert _revision(q, 1)["compaction_recommended"] is False
    assert _revision(q, 2)["compaction_recommended"] is True
    assert _revision(q, 2)["input_chars"] == second["input_chars"]


def test_s2_compaction_commit_still_rescues_an_over_budget_input(q):
    """CSO-2 B2: when a goal's input is already over budget, /input refuses and sends the worker to compaction.
    S2 measured that same input with the raising _input_payload, so the compaction commit was refused too and the
    conversation was stuck for good. Red at d536e851; 313b3783 accepted this commit."""
    _conversation(q, budget=800)
    _turn(q, response=LONG)
    g = q.claim(WORKER, q.add_goal(OWNER, "Q", "turn two", acceptance=acc(), conversation="Q:c",
                                   instructions="i" * 200).ref)
    with pytest.raises(InvalidGoal, match="explicit compaction required"):
        q.execution_input(WORKER, g.ref, g.claim_generation)  # the refusal that points to compaction
    q.commit_execution(WORKER, g.ref, commit_id="commit-2", claim_generation=g.claim_generation,
                       expected_revision=1, response="short",
                       compaction={"requested_by_model": True, "summary": "turn one answered"})
    stored = _revision(q, 2)
    assert stored["compacted"] is True and stored["messages"] == []
    assert stored["input_chars"] > 800 and stored["compaction_recommended"] is True


def test_s2_initial_revision_has_no_values(q):
    _conversation(q)
    assert "input_chars" not in _revision(q, 0) and "compaction_recommended" not in _revision(q, 0)


# --- GAP-4 conversation show ----------------------------------------------------------------------------------------

def _answer(q):
    return q.get_conversation(OWNER, "Q:c")


def _fake(monkeypatch, answer, seen=None):
    from apuq.cli import conversation_show as conversation

    def call(_directory, path, **kwargs):
        if seen is not None:
            seen.append(path)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(conversation, "_selected", lambda args: (None, None))
    monkeypatch.setattr(conversation.client, "call_owner", call)


def test_show_rows_from_the_real_core_answer(q, monkeypatch, capsys):
    _conversation(q, budget=800)
    _turn(q, response=LONG)
    _turn(q, "turn two", revision=1, commit="commit-2")
    seen = []
    _fake(monkeypatch, _answer(q), seen)
    assert cli.main(["conversation", "show", "Q", "c"]) == 0
    out = capsys.readouterr().out
    assert seen == ["/queues/Q/conversations/c"]
    lines = out.splitlines()
    assert lines[:3] == ["ref: Q:c", "revision: 2", "context_budget_chars: 800"]
    assert lines[3].split() == ["revision", "goal", "by", "messages", "input_chars", "recommended", "compacted",
                                "summary_chars"]
    rows = [line.split() for line in lines[4:]]
    assert [r[0] for r in rows] == ["0", "1", "2"]
    assert rows[0][1:] == ["-", "-", "0", "-", "-", "-", "-"]
    assert rows[1][1:3] == ["Q:1", WORKER] and rows[1][5:] == ["no", "no", "-"]
    assert rows[2][1:3] == ["Q:2", WORKER] and rows[2][5:] == ["yes", "no", "-"]
    assert rows[2][4] == str(_revision(q, 2)["input_chars"])
    assert "answer turn" not in out  # message text is never printed, only counts


def test_show_compacted_row_and_summary(q, monkeypatch, capsys):
    _conversation(q, budget=800)
    _turn(q, response=LONG)
    # Turn one is still in "testing" (no verifier pass), so the compaction must carry its goal text as a
    # pending instruction (conversations.py); the summary keeps "turn one" or the commit is refused.
    summary = "turn one codeword\x1b[31m kept"
    _turn(q, "turn two", revision=1, commit="commit-2",
          compaction={"requested_by_model": True, "summary": summary})
    _fake(monkeypatch, _answer(q))
    assert cli.main(["conversation", "show", "Q", "c", "--summary"]) == 0
    out = capsys.readouterr().out
    row = [line.split() for line in out.splitlines() if line.startswith("2 ")][0]
    assert row[3] == "0" and row[6] == "yes" and row[7] == str(len(summary))
    assert "summary: turn one codeword?[31m kept" in out and "\x1b" not in out


def test_show_before_compaction_and_refused_compaction_leave_no_compacted_row(q, monkeypatch, capsys):
    from apuq.errors import InvalidGoal
    q.create_conversation(OWNER, "Q", id="c", objective="objective", instructions="keep",
                          required_markers=["MUST-KEEP"])
    _turn(q)
    g = q.claim(WORKER, q.add_goal(OWNER, "Q", "turn two", acceptance=acc(), conversation="Q:c").ref)
    with pytest.raises(InvalidGoal, match="marker"):
        q.commit_execution(WORKER, g.ref, commit_id="c2", claim_generation=g.claim_generation, expected_revision=1,
                           response="r", compaction={"requested_by_model": True, "summary": "lost it"})
    _fake(monkeypatch, _answer(q))
    assert cli.main(["conversation", "show", "Q", "c"]) == 0
    rows = [line.split() for line in capsys.readouterr().out.splitlines()[4:]]
    assert [r[6] for r in rows] == ["-", "no"]


def test_show_summary_with_no_revisions_prints_dash_not_a_list(monkeypatch, capsys):
    """Peer NIT: with no revisions ``latest`` was ``[]``, so --summary printed "[]"."""
    _fake(monkeypatch, {"ref": "Q:c", "revision": 0, "context_budget_chars": 64000, "revisions": []})
    assert cli.main(["conversation", "show", "Q", "c", "--summary"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == "summary: -" and "[]" not in out


def test_show_summary_of_a_revision_without_one_prints_dash(monkeypatch, capsys):
    """KN: a latest revision with summary None already printed "-" before the fix; it must stay so."""
    _fake(monkeypatch, {"ref": "Q:c", "revision": 0, "context_budget_chars": 64000,
                        "revisions": [{"revision": 0, "messages": [], "summary": None}]})
    assert cli.main(["conversation", "show", "Q", "c", "--summary"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "summary: -"


def test_show_goal_and_by_cells_are_redacted_like_queue_refusals(monkeypatch, capsys):
    """#141 pre-read N1: the goal and by cells went through _cell only; queue refusals redacts every
    cell, so a token-shaped run (48+ URL-safe characters) in a server value printed in full."""
    goal, actor = "Q:" + "g" * 60, "w/" + "a" * 60
    _fake(monkeypatch, {"ref": "Q:c", "revision": 1, "context_budget_chars": 64000,
                        "revisions": [{"revision": 1, "messages": [], "summary": None, "goal": goal, "actor": actor}]})
    assert cli.main(["conversation", "show", "Q", "c"]) == 0
    out = capsys.readouterr().out
    assert "g" * 48 not in out and "a" * 48 not in out
    assert out.splitlines()[4].split()[1:3] == ["Q:[redacted]", "w/[redacted]"]


def test_show_goal_and_by_under_48_characters_print_as_they_are(monkeypatch, capsys):
    """KN for N1: a run of 47 is not token-shaped and still prints whole."""
    goal, actor = "Q:" + "g" * 47, "w/" + "a" * 47
    _fake(monkeypatch, {"ref": "Q:c", "revision": 1, "context_budget_chars": 64000,
                        "revisions": [{"revision": 1, "messages": [], "summary": None, "goal": goal, "actor": actor}]})
    assert cli.main(["conversation", "show", "Q", "c"]) == 0
    assert capsys.readouterr().out.splitlines()[4].split()[1:3] == [goal, actor]


def test_show_empty_summary_counts_zero_chars(monkeypatch, capsys):
    """#141 pre-read N2: an empty-string summary printed summary_chars "-" (missing), not "0"."""
    _fake(monkeypatch, {"ref": "Q:c", "revision": 1, "context_budget_chars": 64000,
                        "revisions": [{"revision": 1, "messages": [], "summary": ""}]})
    assert cli.main(["conversation", "show", "Q", "c"]) == 0
    assert capsys.readouterr().out.splitlines()[4].split()[7] == "0"


def test_show_old_revision_without_s2_prints_dash(monkeypatch, capsys):
    answer = {"ref": "Q:c", "revision": 1, "context_budget_chars": 64000,
              "revisions": [{"revision": 0, "messages": [], "summary": None},
                            {"revision": 1, "messages": [{"role": "assistant", "content": "x"}], "summary": None,
                             "goal": "Q:1", "actor": "w/1", "compacted": False}]}
    _fake(monkeypatch, answer)
    assert cli.main(["conversation", "show", "Q", "c"]) == 0
    row = capsys.readouterr().out.splitlines()[5].split()
    assert row == ["1", "Q:1", "w/1", "1", "-", "-", "no", "-"]


@pytest.mark.parametrize("status,code", [(404, 3), (403, 4), (409, 5), (500, 7)])
def test_show_refusals_map_to_exit_codes(status, code, monkeypatch, capsys):
    from apuq.cli.out import CliError, exit_for_status
    _fake(monkeypatch, CliError(exit_for_status(status), "the APUQ server refused the request", "conversation not found"))
    assert cli.main(["conversation", "show", "Q", "nope"]) == code
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("answer", [None, [], {"ref": "Q:c"}, {"ref": "Q:c", "revision": 0, "context_budget_chars": 1,
                                                               "revisions": [None]},
                                    {"ref": "Q:c", "revision": "0", "context_budget_chars": 1, "revisions": []}])
def test_show_malformed_answer_is_exit_7(answer, monkeypatch, capsys):
    _fake(monkeypatch, answer)
    assert cli.main(["conversation", "show", "Q", "c"]) == 7
    assert capsys.readouterr().out == ""


def test_show_usage_bad_id_is_exit_2_before_any_call(monkeypatch, capsys):
    seen = []
    _fake(monkeypatch, {}, seen)
    assert cli.main(["conversation", "show", "Q", "a/b"]) == 2
    assert seen == []


# --- GAP-5 queue refusals ------------------------------------------------------------------------------------------

def _fake_refusals(monkeypatch, pages, seen):
    from apuq.cli import queue

    def call(_directory, path, **kwargs):
        seen.append(path)
        return pages.pop(0)
    monkeypatch.setattr(queue, "_selected", lambda args: (None, None))
    monkeypatch.setattr(queue.client, "call_owner", call)


def test_refusals_lists_rows_and_pages(monkeypatch, capsys):
    from apuq.cli.queue import REFUSAL_PAGE
    row = {"seq": 1, "at": "2026-12-08T18:00:00Z", "identity": "w/1", "queue": "Q", "op": "commit", "code": 409,
           "reason": "stale_claim: Q:1 claim generation 1 is not current (2)"}
    first = [dict(row, seq=i + 1) for i in range(REFUSAL_PAGE)]
    seen = []
    _fake_refusals(monkeypatch, [{"queue": "Q", "refusals": first},
                                 {"queue": "Q", "refusals": [dict(row, seq=REFUSAL_PAGE + 1, reason="x\x1b[2J")]}],
                   seen)
    assert cli.main(["queue", "refusals", "Q"]) == 0
    out = capsys.readouterr().out
    assert seen == [f"/queues/Q/refusals?after=0&limit={REFUSAL_PAGE}",
                    f"/queues/Q/refusals?after={REFUSAL_PAGE}&limit={REFUSAL_PAGE}"]
    lines = out.splitlines()
    assert lines[0].split() == ["seq", "at", "op", "identity", "code", "reason"]
    assert len(lines) == REFUSAL_PAGE + 2 and "stale_claim" in lines[1] and "\x1b" not in out


def test_refusals_none_is_exit_0_with_a_note_and_quiet_prints_seq(monkeypatch, capsys):
    seen = []
    _fake_refusals(monkeypatch, [{"queue": "Q", "refusals": []}], seen)
    assert cli.main(["queue", "refusals", "Q"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "" and "no refusals" in captured.err
    _fake_refusals(monkeypatch, [{"queue": "Q", "refusals": [{"seq": 7, "at": "t", "identity": "i", "op": "o",
                                                             "code": 403, "reason": "r"}]}], seen)
    assert cli.main(["queue", "refusals", "Q", "-q"]) == 0
    assert capsys.readouterr().out == "7\n"


@pytest.mark.parametrize("answer", [{}, {"refusals": {}}, {"refusals": [None]}, {"refusals": [{"seq": "1"}]}])
def test_refusals_malformed_is_exit_7(answer, monkeypatch, capsys):
    _fake_refusals(monkeypatch, [answer], [])
    assert cli.main(["queue", "refusals", "Q"]) == 7
    assert capsys.readouterr().out == ""


def test_refusals_real_core_rows_after_a_stale_commit(q):
    """The rows `queue refusals` lists exist: a stale-generation commit is audited on the queue (KN: none before)."""
    from apuq.errors import StaleClaim
    _conversation(q)
    assert q.refusal_rows(OWNER, "Q") == []
    g = q.claim(WORKER, q.add_goal(OWNER, "Q", "turn", acceptance=acc(), conversation="Q:c").ref)
    with pytest.raises(StaleClaim):
        q.commit_execution(WORKER, g.ref, commit_id="c1", claim_generation=g.claim_generation + 1,
                           expected_revision=0, response="r")
    rows = q.refusal_rows(OWNER, "Q")
    assert [(r["op"], r["code"]) for r in rows] == [("commit", 409)]


# --- GAP-5 server start --lease-seconds -----------------------------------------------------------------------------

@pytest.mark.parametrize("value", ["59", "3601", "0", "-5", "nan", "60.5"])
def test_lease_seconds_out_of_range_is_usage_before_anything(value, monkeypatch, capsys):
    from apuq.cli import local
    monkeypatch.setattr(local, "local_dir", lambda **kw: pytest.fail("touched the local dir"))
    try:
        code = cli.main(["server", "start", "--lease-seconds", value])
    except SystemExit as e:  # argparse refuses a non-integer before the handler
        code = e.code
    assert code == 2


@pytest.mark.parametrize("given,passed", [(None, None), ("60", "60"), ("3600", "3600")])
def test_lease_seconds_reaches_the_server_command(given, passed, monkeypatch, tmp_path):
    from apuq.cli import local, server

    class Stop(Exception):
        pass
    commands = []

    def popen(command, **kwargs):
        commands.append(command)
        raise Stop
    monkeypatch.setattr(local, "local_dir", lambda **kw: tmp_path)
    monkeypatch.setattr(server, "_running", lambda d: False)
    monkeypatch.setattr(server, "_store_owner", lambda d, r: None)
    monkeypatch.setattr(server, "_reserve", lambda port: __import__("socket").socket())
    monkeypatch.setattr(server.subprocess, "Popen", popen)
    argv = ["server", "start", "--detach", "--port", "18999"] + (["--lease-seconds", given] if given else [])
    with pytest.raises(Stop):
        cli.main(argv)
    command = commands[0]
    if passed is None:
        assert "--lease-seconds" not in command  # KN: no flag, the server's own 600 s default
    else:
        assert command[command.index("--lease-seconds") + 1] == passed


def test_lease_seconds_on_a_running_server_is_a_conflict(monkeypatch, tmp_path, capsys):
    from apuq.cli import local, server
    monkeypatch.setattr(local, "local_dir", lambda **kw: tmp_path)
    monkeypatch.setattr(server, "_running", lambda d: True)
    monkeypatch.setattr(server, "_print_status", lambda stream: None)
    assert cli.main(["server", "start", "--lease-seconds", "60"]) == 5
    assert "only at start" in capsys.readouterr().err
    assert cli.main(["server", "start"]) == 0  # KN: without the flag a running server is still exit 0


@pytest.mark.parametrize("given,expected", [([], {}), (["--lease-seconds", "90"], {"lease_seconds": 90}),
                                            (["--lease-seconds", "60"], {"lease_seconds": 60}),  # KN: bounds pass
                                            (["--lease-seconds", "3600"], {"lease_seconds": 3600})])
def test_serverproc_passes_lease_to_the_app(given, expected, monkeypatch, tmp_path):
    from apuq.cli import local, serverproc
    import apuq.http as http

    class Stop(Exception):
        pass
    options = []

    def create_app(db, tokens, **kw):
        options.append(kw)
        raise Stop
    monkeypatch.setattr(local, "local_dir", lambda **kw: tmp_path)
    monkeypatch.setattr(local, "take_lock", lambda *a, **kw: None)
    monkeypatch.setattr(local, "bind_owner_socket", lambda d: (__import__("socket").socket(), None))
    monkeypatch.setattr(local, "remove_owner_socket", lambda d, i: None)
    monkeypatch.setattr(http, "create_app", create_app)
    monkeypatch.setattr(http, "load_tokens", lambda path: {})
    with pytest.raises(Stop):
        serverproc.main(["--port", "18998"] + given)
    assert options == [expected]


@pytest.mark.parametrize("value", ["59", "3601", "0", "-5"])
def test_serverproc_rechecks_the_lease_range_before_anything(value, monkeypatch, tmp_path, capsys):
    """Peer NIT: serverproc is a module anyone can run, so it re-checks 60..3600 itself
    instead of trusting `server start`; nothing is locked, bound or created."""
    from apuq.cli import local, serverproc
    import apuq.http as http
    monkeypatch.setattr(local, "local_dir", lambda **kw: pytest.fail("touched the local dir"))
    monkeypatch.setattr(http, "create_app", lambda *a, **kw: pytest.fail("built the app"))
    assert serverproc.main(["--port", "18997", "--lease-seconds", value]) == 2
    err = capsys.readouterr().err
    assert "60 to 3600" in err


# --- GAP-5 docs -----------------------------------------------------------------------------------------------------

def test_lease_is_documented_in_cli_help(capsys):
    with pytest.raises(SystemExit):
        cli.main(["server", "start", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "--lease-seconds" in out and "600" in out and "60 to 3600" in out


def test_readme_names_the_lease_and_the_new_commands():
    text = " ".join(README.read_text(encoding="utf-8").split())
    assert "--lease-seconds" in text and "600 s" in text
    assert "conversation show" in text and "queue refusals" in text


def test_apuq_docs_do_not_state_apus_renewal_schedule(capsys):
    """N4: the renewal cadence is APU's worker policy, not APUQ's; APUQ's README and
    `server start --help` name the lease and what happens when it is not renewed, never how often APU renews."""
    with pytest.raises(SystemExit):
        cli.main(["server", "start", "--help"])
    help_text = " ".join(capsys.readouterr().out.split())
    readme = " ".join(README.read_text(encoding="utf-8").split())
    for text in (help_text, readme):
        assert "every 30 s" not in text and "APU worker renews" not in text
    assert "not renewed in time" in help_text and "not renewed in time" in readme  # KN: the lease rule stays


def test_readme_no_longer_says_mcp_lacks_conversations():
    """README:486-488 at 313b3783 said the MCP adapter lacks G032 conversation input, commits and compaction;
    apuq/mcp_server.py serves the input, create_conversation, conversation, commit and receipt tools."""
    text = " ".join(README.read_text(encoding="utf-8").split())
    assert "are not implemented in this adapter yet" not in text
    assert "`input`, `create_conversation`, `conversation`, `commit` and `receipt`" in text
