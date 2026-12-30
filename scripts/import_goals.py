#!/usr/bin/env python3
"""Import a checkout's markdown goal files ``goals/G*.md`` into a served APUQ queue (goal G014).

An optional ops tool, not part of the APUQ package or image. The file format is the one mapped
below. ``--source-repo`` (required, no default) names the repo the files come from, as ``owner/name``:
it goes in each goal's Source line and in ``file_exists`` guards.

    APUQ_TOKEN=... python scripts/import_goals.py <checkout or its goals/ dir> \\
        --source-repo <owner/name> --url http://apuq.<namespace>.svc.cluster.local \\
        [--queue goals] [--apply]

Dry run by default: it prints what each file becomes and writes nothing. ``--apply`` creates the
goals, each with the caller's own token, read from ``$APUQ_TOKEN`` (never an argument, so it does not
show in ``ps``). Without ``--url`` the dry run works offline and predicts refs from ``<queue>:1``.

How a file maps (goal-file header and sections -> docs/design.md §2):

- ``Goal Owner Assignee Verifier Size Priority`` -> the record's fields of the same name.
  ``Seat:`` (the seat working it inside the assignee's org) has no field; it goes in the brief.
- ``Guard: none | goal G<NNN> done | PR <repo>#<n> merged | file <path> exists`` ->
  ``[] | goal_done(<queue>:<id>) | pr_merged(<repo>, <n>) | file_exists(<source-repo>, main, <path>)``.
  A ``goal G<NNN> done`` on a goal that is done in the files already holds; it is dropped and the
  brief says so. Goals are created in guard order, so ``goal_done`` names the referenced goal's real ref.
- ``## Acceptance`` items -> ``acceptance`` checks; an item that mentions a known-negative is
  ``known_negative: true``. A file without one is refused (the queue requires one; none is invented).
- ``## Brief``, ``## Constraints`` -> ``brief``, ``constraints``. ``## Log`` cannot be replayed: the
  served log records only what happens through the API, with the actor's own identity. The file's
  Log lines are kept as text at the end of the brief.
- State (the filename suffix). Only the worker claims and posts evidence, only the verifier passes,
  so the importer, one identity, cannot truthfully reach a later state:
  ``blocked`` is created atomically as blocked and requires write; only an owner can unblock it.
  ``todo``, ``in-progress`` and ``testing`` are created as new goals (``todo`` with a
  write grant, ``proposed`` with only propose); for the last two the assignee claims again
  (and posts its evidence again) with its own key. ``done``, ``declined`` and ``cancelled`` are not
  imported: their history stays in the files.

The brief's first line, ``Source: <source-repo> goals/G<NNN>-...``, marks an imported goal; a goal
already in the queue is not created twice, so a re-run after a refusal continues where it stopped.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TOKEN_ENV = "APUQ_TOKEN"
URL_ENV = "APUQ_URL"

FILE = re.compile(r"^(G\d{3,})-([A-Za-z0-9_-]+)\.([a-z-]+)\.md$")
OPEN_STATES = ("todo", "in-progress", "testing", "blocked")
CLOSED_STATES = ("done", "declined", "cancelled")
REQUIRED = ("Goal", "Owner", "Assignee", "Verifier", "Size", "Priority", "Guard")
OPTIONAL = ("Seat", "Proposed")
SECTIONS = ("Brief", "Acceptance", "Constraints", "Log")

ITEM = re.compile(r"^\s*(?:\d+[.)]|[-*])\s+(.*)$")
KNOWN_NEGATIVE = re.compile(r"known[- ]negative|\bKN\b", re.IGNORECASE)
GUARD_GOAL = re.compile(r"^goal\s+(G\d{3,})\s+done$", re.IGNORECASE)
GUARD_PR = re.compile(r"^PR\s+(\S+)#(\d+)\s+merged$", re.IGNORECASE)
GUARD_FILE = re.compile(r"^file\s+(\S+)\s+exists$", re.IGNORECASE)


class GoalFileError(Exception):
    """A goal file that cannot be mapped faithfully; the message names the field."""


@dataclass
class GoalFile:
    num: str  # G014
    name: str  # G014-shared-apuq.in-progress.md
    state: str  # the filename suffix
    header: dict[str, str]
    brief: str
    acceptance: list[dict[str, Any]]
    acceptance_note: str
    constraints: str
    log: list[str]
    guards: list[tuple[str, ...]]  # ("goal", "G006") | ("pred", "pr_merged(r, 4)")
    extra: dict[str, str] = field(default_factory=dict)  # sections not in SECTIONS

    @property
    def closed(self) -> bool:
        return self.state in CLOSED_STATES


# parsing

def parse_guard(text: str, source_repo: str) -> list[tuple[str, ...]]:
    text = text.strip()
    if text.lower() == "none":
        return []
    out: list[tuple[str, ...]] = []
    for part in re.split(r"\s*;\s*|\s+and\s+", text):
        if m := GUARD_GOAL.match(part):
            out.append(("goal", m.group(1)))
        elif m := GUARD_PR.match(part):
            out.append(("pred", f"pr_merged({m.group(1)}, {m.group(2)})"))
        elif m := GUARD_FILE.match(part):
            out.append(("pred", f"file_exists({source_repo}, main, {m.group(1)})"))
        else:
            raise GoalFileError(f"Guard: not a declared form (goal G<NNN> done, PR <repo>#<n> merged,"
                               f" file <path> exists): {part!r}")
    return out


def parse_acceptance(lines: list[str]) -> tuple[list[dict[str, Any]], str]:
    items: list[list[str]] = []
    note: list[str] = []
    for line in lines:
        if not line.strip():
            continue
        if m := ITEM.match(line):
            items.append([m.group(1).strip()])
        elif items:
            items[-1].append(line.strip())
        else:
            note.append(line.strip())
    checks = [{"check": " ".join(i), "known_negative": bool(KNOWN_NEGATIVE.search(" ".join(i)))}
              for i in items]
    return checks, " ".join(note)


def parse_file(path: Path, source_repo: str) -> GoalFile:
    m = FILE.match(path.name)
    if not m:
        raise GoalFileError("file name: expected G<NNN>-<slug>.<state>.md")
    num, _, state = m.groups()
    if state not in OPEN_STATES + CLOSED_STATES:
        raise GoalFileError(f"state: unknown suffix .{state}.md")
    lines = path.read_text(encoding="utf-8").splitlines()

    header: dict[str, str] = {}
    i = 0
    while i < len(lines) and lines[i].strip() and not lines[i].startswith("## "):
        key, sep, value = lines[i].partition(":")
        if not sep or key not in REQUIRED + OPTIONAL:
            raise GoalFileError(f"header line {i + 1}: unknown field {key!r}")
        if key in header:
            raise GoalFileError(f"header: {key} given twice")
        header[key] = value.strip()
        i += 1
    missing = [k for k in REQUIRED if not header.get(k)]
    if missing:
        raise GoalFileError(f"header: missing {', '.join(missing)}")

    sections: dict[str, list[str]] = {}
    current = None
    for line in lines[i:]:
        if line.startswith("## "):
            current = line[3:].strip()
            if current in sections:
                raise GoalFileError(f"section ## {current} given twice")
            sections[current] = []
        elif current is not None:
            sections[current].append(line)
        elif line.strip():
            raise GoalFileError(f"text before the first section: {line.strip()[:60]!r}")

    def text(name: str) -> str:
        return "\n".join(sections.get(name, [])).strip()

    acceptance, note = parse_acceptance(sections.get("Acceptance", []))
    if not acceptance:
        raise GoalFileError("Acceptance: no numbered checks")
    if not any(a["known_negative"] for a in acceptance):
        raise GoalFileError("Acceptance: no check names a known-negative")
    if header["Size"] not in ("S", "M", "L"):
        raise GoalFileError(f"Size: expected S, M or L: {header['Size']!r}")
    if not re.fullmatch(r"[1-5]", header["Priority"]):
        raise GoalFileError(f"Priority: expected 1-5: {header['Priority']!r}")

    return GoalFile(
        num=num, name=path.name, state=state, header=header, brief=text("Brief"),
        acceptance=acceptance, acceptance_note=note, constraints=text("Constraints"),
        log=[ln.rstrip() for ln in sections.get("Log", []) if ln.strip()],
        guards=parse_guard(header["Guard"], source_repo),
        extra={k: text(k) for k in sections if k not in SECTIONS})


def goals_dir(source: Path) -> Path:
    return source / "goals" if (source / "goals").is_dir() else source


def parse_dir(source: Path, source_repo: str) -> tuple[list[GoalFile], list[tuple[str, str]]]:
    """Every ``G*.md`` under ``source`` (a checkout or its goals/ dir): the parsed files, and
    (file name, error) for the ones that cannot be mapped."""
    parsed, errors = [], []
    for path in sorted(goals_dir(source).glob("G*.md")):
        try:
            parsed.append(parse_file(path, source_repo))
        except GoalFileError as e:
            errors.append((path.name, str(e)))
    seen: dict[str, str] = {}
    for g in parsed:
        if g.num in seen:
            errors.append((g.name, f"{g.num} is also {seen[g.num]}"))
        seen[g.num] = g.name
    return parsed, errors


# planning

def marker(source_repo: str, g: GoalFile) -> str:
    return f"Source: {source_repo} goals/{g.num}-"


@dataclass
class Step:
    file: GoalFile
    action: str  # create | exists | skip | error
    ref: str = ""  # actual (exists) or predicted (create)
    note: str = ""
    held: list[str] = field(default_factory=list)  # goal guards dropped because they hold


def plan(files: list[GoalFile], queue: str, existing: list[dict[str, Any]], source_repo: str,
         next_id: int = 1) -> list[Step]:
    """Order the files so a goal_done guard's goal comes first, and decide each one's step."""
    by_num = {g.num: g for g in files}
    existing_ref = {}
    for g in files:
        for e in existing:
            if e.get("brief", "").startswith(marker(source_repo, g)):
                existing_ref[g.num] = e["ref"]

    order: list[GoalFile] = []
    state: dict[str, str] = {}
    errors: dict[str, str] = {}

    def visit(g: GoalFile, path: tuple[str, ...]) -> None:
        if state.get(g.num) == "done":
            return
        if g.num in path:
            errors[g.num] = f"Guard: cycle {' -> '.join(path + (g.num,))}"
            return
        for kind, *rest in g.guards:
            if kind == "goal" and rest[0] in by_num and not by_num[rest[0]].closed:
                visit(by_num[rest[0]], path + (g.num,))
        state[g.num] = "done"
        order.append(g)

    for g in sorted(files, key=lambda f: f.num):
        visit(g, ())

    steps: list[Step] = []
    refs: dict[str, str] = {}
    for g in order:
        if g.closed:
            steps.append(Step(g, "skip", note=f"{g.state} in the files; its history stays there"))
            continue
        held, error = [], errors.get(g.num, "")
        for kind, *rest in g.guards:
            if kind != "goal":
                continue
            dep = by_num.get(rest[0])
            if dep is None:
                error = error or f"Guard: goal {rest[0]} done names a goal with no file"
            elif dep.state == "done":
                held.append(rest[0])
            elif dep.closed:
                error = error or f"Guard: goal {rest[0]} done can never hold ({rest[0]} is {dep.state})"
            elif rest[0] not in refs:
                error = error or f"Guard: goal {rest[0]} done, but {rest[0]} has an error"
        if error:
            steps.append(Step(g, "error", note=error))
            continue
        if g.num in existing_ref:
            refs[g.num] = existing_ref[g.num]
            steps.append(Step(g, "exists", ref=existing_ref[g.num], held=held,
                              note="already in the queue (Source line); not created again"))
            continue
        refs[g.num] = f"{queue}:{next_id}"
        next_id += 1
        note = "preserve blocked; owner must unblock before claim" if g.state == "blocked" else "" if g.state == "todo" else (
            f"file state {g.state}: the assignee claims it again with its own key"
            + (" and posts its evidence again" if g.state == "testing" else ""))
        steps.append(Step(g, "create", ref=refs[g.num], held=held, note=note))
    return steps


def payload(step: Step, refs: dict[str, str], source_repo: str) -> dict[str, Any]:
    """The POST /queues/{q}/goals body; ``refs`` maps G<NNN> to the ref each goal really got."""
    g = step.file
    guard = [f"goal_done({refs[rest[0]]})" if kind == "goal" else rest[0]
             for kind, *rest in g.guards if not (kind == "goal" and rest[0] in step.held)]
    head = [f"{marker(source_repo, g)}{g.name.split('-', 1)[1]} (file state {g.state})"]
    if g.header.get("Seat"):
        head.append(f"Seat: {g.header['Seat']}")
    if g.header.get("Proposed"):
        head.append(f"Proposed: {g.header['Proposed']}")
    for num in step.held:
        head.append(f"Guard held at import: goal {num} done ({num} is done in the files)")
    if g.acceptance_note:
        head.append(f"Acceptance note: {g.acceptance_note}")
    parts = ["\n".join(head)]
    if g.brief:
        parts.append(g.brief)
    for name, body in g.extra.items():
        parts.append(f"## {name}\n{body}")
    if g.log:
        parts.append("Log (from the file, before import):\n" + "\n".join(g.log))
    return {
        **({"initially_blocked": True} if g.state == "blocked" else {}),
        "goal": g.header["Goal"], "acceptance": g.acceptance, "size": g.header["Size"],
        "priority": int(g.header["Priority"]), "guard": guard, "brief": "\n\n".join(parts),
        "constraints": g.constraints, "assignee": g.header["Assignee"],
        "verifier": g.header["Verifier"], "owner": g.header["Owner"],
    }


# HTTP (stdlib only, so the importer runs anywhere Python does)

class Client:
    def __init__(self, url: str, token: str):
        self.url = url.rstrip("/")
        self._token = token

    def call(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.url + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self._token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, {"detail": raw.decode(errors="replace")}


def detail(body: Any) -> str:
    return body.get("detail", "") if isinstance(body, dict) else str(body)


def landing(rights: set[str] | None, queue: str, me: str | None) -> str:
    if rights is None:
        return "todo (with write; proposed with propose only)"
    if "write" in rights:
        return "todo"
    if "propose" in rights:
        return "proposed"
    return f"refused: missing grant: write on {queue} for {me}"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="import_goals.py", description=__doc__.split("\n\n")[0])
    p.add_argument("source", type=Path, help="a checkout with markdown goal files, or its goals/ dir")
    p.add_argument("--url", default=os.environ.get(URL_ENV),
                   help=f"the served APUQ (default ${URL_ENV}); omit for an offline dry run")
    p.add_argument("--queue", default="goals")
    p.add_argument("--source-repo", required=True, metavar="OWNER/NAME",
                   help="required: the repo the files come from (Source line, file_exists guards)")
    p.add_argument("--apply", action="store_true", help="create the goals (default: dry run)")
    args = p.parse_args(argv)

    files, errors = parse_dir(args.source, args.source_repo)
    if not files and not errors:
        print(f"no G*.md under {goals_dir(args.source)}", file=sys.stderr)
        return 2

    client, me, rights, existing, next_id = None, None, None, [], 1
    if args.url:
        token = os.environ.get(TOKEN_ENV)
        if not token:
            print(f"--url needs the caller's token in ${TOKEN_ENV}", file=sys.stderr)
            return 2
        client = Client(args.url, token)
        status, body = client.call("GET", "/whoami")
        if status != 200:
            print(f"GET /whoami: {status} {detail(body)}", file=sys.stderr)
            return 1
        me = body["identity"]
        status, body = client.call("GET", f"/queues/{args.queue}")
        if status != 200:
            print(f"GET /queues/{args.queue}: {status} {detail(body)}"
                  " (bootstrap the queue first: deploy/README.md)", file=sys.stderr)
            return 1
        rights = set(body["my_rights"])
        status, body = client.call("GET", f"/queues/{args.queue}/goals")
        if status != 200:
            print(f"GET /queues/{args.queue}/goals: {status} {detail(body)}", file=sys.stderr)
            return 1
        existing = body["goals"]
        next_id = max((g["id"] for g in existing), default=0) + 1
    elif args.apply:
        print("--apply needs --url (or $APUQ_URL)", file=sys.stderr)
        return 2

    steps = plan(files, args.queue, existing, args.source_repo, next_id)
    where = f"{args.url} as {me}" if args.url else "offline, refs predicted"
    print(f"source: {goals_dir(args.source)} ({len(files) + len(errors)} goal files)")
    print(f"queue: {args.queue} ({where}); new goals land {landing(rights, args.queue, me)}")
    for name, error in errors:
        print(f"{name.split('-', 1)[0]:<5} {'?':<12} error   {error}")
    for s in steps:
        g = s.file
        if s.action == "create":
            pl = payload(s, {st.file.num: st.ref for st in steps if st.ref}, args.source_repo)
            line = (f"{s.ref:<10} {g.header['Assignee']} -> {g.header['Verifier']}, "
                    f"{g.header['Size']} P{g.header['Priority']}, guard {', '.join(pl['guard']) or 'none'}, "
                    f"{len(g.acceptance)} checks"
                    f" ({sum(a['known_negative'] for a in g.acceptance)} KN)")
            line += "".join(f"; guard goal {n} done held" for n in s.held)
            line += "".join(f"; {pred} is external: it holds only once the server has a resolver"
                            for kind, pred in (gd for gd in g.guards if gd[0] == "pred"))
            line += f"; {s.note}" if s.note else ""
        else:
            line = f"{s.ref + ' ' if s.ref else ''}{s.note}"
        print(f"{g.num:<5} {g.state:<12} {s.action:<7} {line}")
    count = {a: sum(s.action == a for s in steps) for a in ("create", "exists", "skip", "error")}
    count["error"] += len(errors)
    summary = ", ".join(f"{n} {a}" for a, n in count.items())

    if count["error"]:
        print(f"{summary}. Nothing written: fix the errors first.")
        return 1
    if not args.apply:
        print(f"dry run: {summary}. Nothing written; pass --apply to create.")
        return 0

    refs = {s.file.num: s.ref for s in steps if s.action == "exists"}
    created = 0
    for s in steps:
        if s.action != "create":
            continue
        status, body = client.call("POST", f"/queues/{args.queue}/goals",
                                   payload(s, refs, args.source_repo))
        if status != 201:
            print(f"{s.file.num} refused: {status} {detail(body)}")
            print(f"stopped: {created} created before the refusal; a re-run continues from here.")
            return 1
        refs[s.file.num] = body["ref"]
        created += 1
        print(f"{s.file.num} created {body['ref']} {body['state']}")
    print(f"applied: {created} created, {count['exists']} already there, {count['skip']} skipped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
