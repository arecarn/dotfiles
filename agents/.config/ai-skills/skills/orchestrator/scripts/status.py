#!/usr/bin/env python3
"""Show an orchestrator board's status at a glance: `orchestrator-status`.

Reads a board's board.json under ~/.local/share/orchestrator-board/<slug>/
(schema in ../paseo.md), the GitLab API for each MR it names, Paseo's agent
list and its own watch and schedule stores, and each recorded worktree's git
HEAD. Prints five sections: Waiting on you, MRs, Triggers, Workers, Drift.
Read-only: it never writes to a board, to GitLab, to Paseo or to git.

Deterministic and fast by design: no LLM, MR requests run in parallel, and
every outside call degrades to a per-item error rather than a crash.

Exit status: 0 on success, 2 when no board resolves (the boards are listed).
"""

# One file on purpose: the ~/bin launcher runs it with runpy and a bare
# python3, with no package or import path to find sibling modules. For the
# same reason it is standard-library only and avoids syntax newer than 3.9.

# One file on purpose: the ~/bin launcher runs it with runpy and a bare
# python3, with no package or import path to find sibling modules.
# pylint: disable=too-many-lines

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import http.client
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Optional

BOARDS_ROOT = pathlib.Path.home() / ".local/share/orchestrator-board"
BOARD_FILE = "board.json"

# Matches a GitLab MR web URL; group 1 is the origin, 2 the project path, 3 the iid.
MR_URL_RE = re.compile(r"(https?://[^/\s]+)/(\S+?)/-/merge_requests/(\d+)")

# fetch_json(url, headers) -> (decoded JSON, response headers with a
# case-insensitive .get); runner(argv) -> (exit code, stdout). Both are
# injectable so the tests never reach a network or a real binary.
FetchJson = Callable[[str, dict], "tuple[object, object]"]
Runner = Callable[[list], "tuple[int, str]"]


# --------------------------------------------------------------------------
# Board file


def _str(record: dict, key: str) -> str:
    """`record[key]` as a stripped string; empty when absent or null."""
    value = record.get(key)
    return "" if value is None else str(value).strip()


def _dicts(value: object) -> list:
    """The dict entries of a JSON list; anything else reads as empty."""
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _strs(value: object) -> list:
    """The non-empty string entries of a JSON list; anything else reads as empty."""
    if not isinstance(value, list):
        return []
    return [v.strip() for v in value if isinstance(v, str) and v.strip()]


# The `status` values paseo.md allows for each item kind.
ITEM_STATUSES = {
    "questions": ("open", "answered", "dismissed"),
    "triggers": ("open", "fired", "dismissed"),
}


@dataclass
class Board:
    """One board directory's board.json, read tolerantly.

    `error` is set when the file is missing, unreadable, not an object, or a
    pre-JSON markdown board; `data` is then empty. Accessors never raise on a
    wrong-typed field: it reads as empty.
    """

    slug: str
    data: dict
    error: str = ""

    @property
    def owner(self) -> str:
        """The owning orchestrator's agent id, or empty."""
        return _str(self.data, "owner")

    @property
    def mrs(self) -> list:
        """`mrs`: every open MR the campaign owns, as full URLs."""
        return _strs(self.data.get("mrs"))

    @property
    def done(self) -> frozenset:
        """`done`: stream labels whose archived workers are finished, not orphaned."""
        return frozenset(_strs(self.data.get("done")))

    def items(self, kind: str, status: str = "open") -> list:
        """The `questions` or `triggers` entries whose `status` is `status`."""
        return [
            i
            for i in _dicts(self.data.get(kind))
            if _str(i, "status").lower() == status
        ]

    @property
    def worktrees(self) -> dict:
        """{agent id: worktree path} from `workers`; entries without both are skipped."""
        found = {}
        for worker in _dicts(self.data.get("workers")):
            if _str(worker, "id") and _str(worker, "worktree"):
                found[_str(worker, "id")] = _str(worker, "worktree")
        return found


def load_board(path: pathlib.Path) -> Board:
    """Read one board directory. Never raises and never writes."""
    file = path / BOARD_FILE
    if not file.is_file():
        legacy = path / "board.md"
        if legacy.is_file():
            # Keep the owner so the legacy board still resolves for
            # $PASEO_AGENT_ID and its owner sees the migration line.
            owner = re.search(
                r"^owner:\s*(\S+)", legacy.read_text(encoding="utf-8"), re.M
            )
            return Board(
                path.name,
                {"owner": owner.group(1)} if owner else {},
                "markdown board: migrate board.md to board.json (paseo.md)",
            )
        return Board(path.name, {}, "no board.json")
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return Board(path.name, {}, f"board.json unreadable: {error}")
    if not isinstance(data, dict):
        return Board(path.name, {}, "board.json is not a JSON object")
    return Board(path.name, data)


def list_board_dirs(root: pathlib.Path) -> list:
    """Every board directory under `root`, JSON or legacy markdown, sorted."""
    if not root.is_dir():
        return []
    return sorted(
        p
        for p in root.iterdir()
        if (p / BOARD_FILE).is_file() or (p / "board.md").is_file()
    )


# --------------------------------------------------------------------------
# GitLab


def normalise_mr_url(url: str) -> Optional[str]:
    """Reduce an MR URL to `<origin>/<project>/-/merge_requests/<iid>`.

    Trailing tabs (`/diffs`), fragments and queries are dropped so two
    spellings of the same MR compare equal. Returns None for a non-MR URL.
    """
    match = MR_URL_RE.search(url)
    if not match:
        return None
    return f"{match.group(1)}/{match.group(2)}/-/merge_requests/{match.group(3)}"


def mr_ref(url: str) -> str:
    """A short `project!iid` name for an MR URL, for terminal output."""
    match = MR_URL_RE.search(url)
    if not match:
        return url
    return f"{match.group(2).rsplit('/', 1)[-1]}!{match.group(3)}"


def urlopen_json(url: str, headers: dict) -> "tuple[object, object]":
    """GET `url` and return (decoded JSON, response headers). Raises on error.

    The headers are the HTTPMessage itself, whose `.get` ignores case, so a
    proxy that lowercases `X-Next-Page` does not cut paging short.
    """
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response), response.headers


def mr_api_url(url: str, base: Optional[str]) -> Optional[str]:
    """The REST endpoint for an MR web URL, or None for a non-MR URL.

    `base` overrides the API origin (from $GITLAB_URL); by default the MR
    URL's own origin is used.
    """
    match = MR_URL_RE.search(url)
    if not match:
        return None
    origin, project, iid = match.groups()
    quoted = urllib.parse.quote(project, safe="")
    return (
        f"{(base or origin).rstrip('/')}/api/v4/projects/{quoted}/merge_requests/{iid}"
    )


def _all_discussions(api: str, headers: dict, fetch_json: FetchJson) -> list:
    """Every discussion on an MR, following GitLab's X-Next-Page header."""
    discussions: list = []
    page = "1"
    while page:
        batch, response_headers = fetch_json(
            f"{api}/discussions?per_page=100&page={page}", headers
        )
        discussions += _dicts(batch)
        page = response_headers.get("X-Next-Page", "") or ""
    return discussions


def _is_unresolved(discussion: dict) -> bool:
    return any(
        n.get("resolvable") and not n.get("resolved")
        for n in _dicts(discussion.get("notes"))
    )


def fetch_mr(url: str, token: str, base: Optional[str], fetch_json: FetchJson) -> dict:
    """Fetch one MR's status. Never raises: failures come back as `error`.

    Makes three calls: the MR, its approvals, and every page of its
    discussions. `base` is as for `mr_api_url`. `token` is sent as given;
    `fetch_mrs` decides which hosts may receive it.
    """
    api = mr_api_url(url, base)
    match = MR_URL_RE.search(url)
    if not api or not match:
        return {"url": url, "error": "not a GitLab merge request URL"}
    headers = {"PRIVATE-TOKEN": token} if token else {}
    result: dict = {"url": url, "ref": f"!{match.group(3)}", "project": match.group(2)}
    try:
        mr, _ = fetch_json(api, headers)
        approvals, _ = fetch_json(f"{api}/approvals", headers)
        discussions = _all_discussions(api, headers, fetch_json)
    except urllib.error.HTTPError as error:
        hint = (
            " (no token sent: set GITLAB_TOKEN, and GITLAB_URL or GITLAB_HOST to this host)"
            if error.code in (401, 403, 404) and not token
            else ""
        )
        return {**result, "error": f"HTTP {error.code} {error.reason}{hint}"}
    except (OSError, ValueError, http.client.HTTPException) as error:
        return {**result, "error": f"{type(error).__name__}: {error}"}
    if not isinstance(mr, dict) or not isinstance(approvals, dict):
        return {**result, "error": "GitLab returned an unexpected response"}
    try:
        fields = _mr_fields(mr, approvals, discussions)
    except (AttributeError, TypeError, ValueError) as error:
        return {**result, "error": f"GitLab returned an unexpected field: {error}"}
    return {**result, **fields}


def _mr_fields(mr: dict, approvals: dict, discussions: list) -> dict:
    """The status fields of one MR. Raises on a wrong-typed field; fetch_mr catches it."""
    return {
        "title": str(mr.get("title") or ""),
        "draft": bool(mr.get("draft") or mr.get("work_in_progress")),
        "state": str(mr.get("state") or ""),
        "pipeline": (mr.get("head_pipeline") or {}).get("status") or "none",
        "unresolved_threads": sum(1 for d in discussions if _is_unresolved(d)),
        "approved_by": [
            (a.get("user") or {}).get("username", "")
            for a in _dicts(approvals.get("approved_by"))
        ],
        "approvals_required": approvals.get("approvals_required"),
        "approvals_left": approvals.get("approvals_left"),
        "conflicts": bool(mr.get("has_conflicts")),
        "labels": [str(label) for label in mr.get("labels") or []],
    }


def fetch_mrs(urls: list, fetch_json: FetchJson = urlopen_json) -> dict:
    """Fetch every MR in parallel; returns {URL: fetch_mr result}."""
    token = os.environ.get("GITLAB_TOKEN", "")
    base = os.environ.get("GITLAB_URL") or None
    trusted = token_hosts(base, os.environ.get("GITLAB_HOST", ""))
    unique = list(dict.fromkeys(urls))
    if not unique:
        return {}

    def fetch(url: str) -> dict:
        target = urllib.parse.urlsplit(mr_api_url(url, base) or "")
        safe = target.scheme == "https" and target.hostname in trusted
        return fetch_mr(url, token if safe else "", base, fetch_json)

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=min(16, len(unique))
    ) as pool:
        return dict(zip(unique, pool.map(fetch, unique)))


def token_hosts(gitlab_url: Optional[str], gitlab_host: str) -> set:
    """Hosts that may receive GITLAB_TOKEN: those of $GITLAB_URL and $GITLAB_HOST.

    A board's MR URLs are written by agents, so the token never follows one
    to a host the user did not configure, and never over plain http.
    """
    hosts = set()
    for value in (gitlab_url or "", gitlab_host):
        value = value.strip()
        if value:
            host = urllib.parse.urlsplit(
                value if "://" in value else f"https://{value}"
            )
            if host.hostname:
                hosts.add(host.hostname)
    return hosts


# --------------------------------------------------------------------------
# Paseo and git


def run_command(argv: list) -> "tuple[int, str]":
    """Run `argv`, returning (exit code, stdout).

    A timeout is code 124 and a binary that cannot start is 127, each with
    the reason in place of stdout.
    """
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=15, check=False
        )
    except subprocess.TimeoutExpired:
        return 124, "timed out after 15s"
    except OSError as error:
        return 127, str(error)
    return done.returncode, done.stdout


def list_agents(runner: Runner = run_command) -> "tuple[Optional[list], str]":
    """Every Paseo agent, archived included, as (agents, error).

    Uses `paseo ls -a -g --json`; agents is None with a reason when paseo is
    absent or its output is not a JSON list.
    """
    if runner is run_command and not shutil.which("paseo"):
        return None, "paseo not found on PATH"
    code, out = runner(["paseo", "ls", "-a", "-g", "--json"])
    if code in (124, 127):
        return None, f"paseo ls: {out.strip()}"
    if code != 0:
        return None, f"paseo ls exited {code}"
    try:
        agents = json.loads(out)
    except ValueError:
        return None, "paseo ls --json printed non-JSON"
    if not isinstance(agents, list):
        return None, "paseo ls --json did not print a list"
    return _dicts(agents), ""


def git_head(path: str, runner: Runner = run_command) -> Optional[dict]:
    """{branch, head} for the checkout at `path`, or None when it is not one.

    `branch` is empty when HEAD is detached; `head` is 9 characters.
    """
    code, head = runner(["git", "-C", path, "rev-parse", "--short=9", "HEAD"])
    if code != 0 or not head.strip():
        return None
    _, branch = runner(["git", "-C", path, "symbolic-ref", "-q", "--short", "HEAD"])
    return {"branch": branch.strip(), "head": head.strip()}


def paseo_home() -> pathlib.Path:
    """The local Paseo daemon home: $PASEO_HOME, else ~/.paseo."""
    return pathlib.Path(os.environ.get("PASEO_HOME") or pathlib.Path.home() / ".paseo")


def load_watches(home: pathlib.Path) -> dict:
    """{normalised MR URL: [watcher agent ids]} from Paseo's watch store.

    That file (change-request-watches.json) is Paseo's own record of live
    `subscribe_change_request` subscriptions; an absent, unreadable or
    unexpectedly shaped file reads as no watches.
    """
    try:
        entries = json.loads(
            (home / "change-request-watches.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return {}
    watches: dict = {}
    for entry in _dicts(entries):
        url = normalise_mr_url(_str(entry, "url"))
        if url:
            watches[url] = [_str(w, "agentId") for w in _dicts(entry.get("watchers"))]
    return watches


def load_schedules(home: pathlib.Path) -> dict:
    """{schedule or heartbeat id: {status, agent}} from Paseo's schedules directory.

    `agent` is the agent a heartbeat wakes (`target.agentId`), empty for a
    schedule that starts a new agent.
    """
    schedules: dict = {}
    for path in sorted((home / "schedules").glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            target = data.get("target") if isinstance(data.get("target"), dict) else {}
            schedules[_str(data, "id") or path.stem] = {
                "status": _str(data, "status") or "?",
                "agent": _str(target, "agentId"),
            }
    return schedules


# --------------------------------------------------------------------------
# Status assembly (pure: every outside fact is passed in)


@dataclass
class World:
    """Everything outside the board file that the status reads.

    `heads` is {expanded worktree path: git_head result or None}.
    """

    mrs: dict
    agents: Optional[list]
    agents_error: str
    watches: dict
    schedules: dict
    heads: dict
    today: datetime.date


def age_days(created: str, today: datetime.date) -> Optional[int]:
    """Whole days since a `YYYY-MM-DD` date, or None if unparsable."""
    try:
        return (today - datetime.date.fromisoformat(created[:10])).days
    except ValueError:
        return None


def _natural_key(label: str) -> list:
    """Sort key that orders R9 before R10."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", label)]


def _question_rows(board: Board, today: datetime.date) -> "tuple[list, list]":
    """(open questions sorted by label, warnings for any without a label)."""
    rows, warnings = [], []
    for index, question in enumerate(board.items("questions")):
        label = _str(question, "label")
        if not label:
            label = f"#{index + 1}"
            warnings.append(f"open question {label} has no label")
        rows.append(
            {
                "label": label,
                "ask": _str(question, "ask"),
                "recommendation": _str(question, "recommendation"),
                "age_days": age_days(_str(question, "created"), today),
                "blocks": _str(question, "blocks"),
            }
        )
    rows.sort(key=lambda q: _natural_key(q["label"]))
    return rows, warnings


def _item_status_warnings(board: Board) -> list:
    """A warning for each question or trigger whose `status` paseo.md does not allow.

    Such an item is in no section, so without this it would vanish silently.
    """
    warnings = []
    for kind, allowed in ITEM_STATUSES.items():
        for index, item in enumerate(_dicts(board.data.get(kind))):
            value = _str(item, "status").lower()
            if value not in allowed:
                name = _str(item, "label") or _str(item, "id") or f"#{index + 1}"
                warnings.append(
                    f"{kind[:-1]} {name} has status {value or '(none)'!r},"
                    f" not one of {', '.join(allowed)}"
                )
    return warnings


def wiring_state(
    mr_url: Optional[str], heartbeat: str, world: World, archived: set
) -> str:
    """Whether a trigger's wiring is live: `live` or `dead: <why>`.

    An MR trigger is live while an unarchived agent watches the MR; a
    heartbeat trigger while Paseo has that schedule active and the agent it
    wakes is not archived. `archived` holds the ids of archived agents.
    """
    if mr_url:
        watchers = world.watches.get(mr_url)
        if not watchers:
            return "dead: no Paseo watch on the MR"
        return (
            "dead: every watcher is archived" if set(watchers) <= archived else "live"
        )
    if heartbeat:
        return _heartbeat_state(world.schedules.get(heartbeat), archived)
    return "dead: neither mr nor heartbeat set"


def _heartbeat_state(schedule: Optional[dict], archived: set) -> str:
    """Wiring state of one heartbeat, given its load_schedules entry or None."""
    if schedule is None:
        return "dead: heartbeat not in Paseo schedules"
    if schedule["status"] != "active":
        return f"dead: heartbeat {schedule['status']}"
    if schedule["agent"] in archived:
        return "dead: heartbeat wakes an archived agent"
    return "live"


def _trigger_rows(board: Board, world: World) -> "tuple[list, list]":
    """(open triggers with their wiring state, warnings for ones whose MR ended)."""
    archived = {_str(a, "id") for a in world.agents or [] if a.get("archivedAt")}
    rows, warnings = [], []
    for index, trigger in enumerate(board.items("triggers")):
        name = _str(trigger, "id") or f"#{index + 1}"
        mr_url = normalise_mr_url(_str(trigger, "mr"))
        heartbeat = _str(trigger, "heartbeat")
        rows.append(
            {
                "id": name,
                "when": _str(trigger, "when"),
                "mr": mr_url,
                "heartbeat": heartbeat,
                "wiring": wiring_state(mr_url, heartbeat, world, archived),
                "blocks": _str(trigger, "blocks"),
            }
        )
        if mr_url and heartbeat:
            warnings.append(
                f"trigger {name} sets both mr and heartbeat; only mr is checked"
            )
        mr_state = (world.mrs.get(mr_url) or {}).get("state") if mr_url else None
        if mr_state in ("merged", "closed"):
            warnings.append(
                f"trigger {name} is open but {mr_ref(mr_url)} is {mr_state}"
            )
    return rows, warnings


def worker_worktree(agent: dict, board: Board) -> str:
    """The worktree an agent works in: board.json's record, else the owner's cwd.

    A tab worker runs in its orchestrator's directory, so only the owner's
    Paseo cwd is taken as its own worktree.
    """
    recorded = board.worktrees.get(_str(agent, "id"))
    if recorded:
        return recorded
    return _str(agent, "cwd") if _str(agent, "id") == board.owner else ""


def _worker_rows(board: Board, world: World) -> "tuple[list, list]":
    """(agents labelled with this board, live first; warnings about them).

    Every agent is returned, archived included; rendering decides what to
    hide. Warns when the board owner is archived or unknown, when a stream's
    agents are all archived and `done` does not list it, when board.json
    records a worker Paseo does not know, and when a recorded worktree is not
    a git checkout.
    """
    agents = [
        a
        for a in world.agents or []
        if (a.get("labels") or {}).get("orchestrator.board") == board.slug
    ]
    rows, warnings = [], []
    for agent in agents:
        labels = agent.get("labels") or {}
        worktree = worker_worktree(agent, board)
        head = world.heads.get(os.path.expanduser(worktree)) if worktree else None
        rows.append(
            {
                "id": _str(agent, "id"),
                "title": _str(agent, "name") or _str(agent, "title"),
                "role": str(labels.get("orchestrator.role", "")),
                "stream": str(labels.get("orchestrator.stream", "")),
                "status": _str(agent, "status"),
                "archived": bool(agent.get("archivedAt")),
                "worktree": worktree,
                "branch": (head["branch"] or "(detached)") if head else "",
                "head": head["head"] if head else "",
            }
        )
        if worktree in board.worktrees.values() and head is None:
            warnings.append(
                f"worker {rows[-1]['id'][:8]}'s worktree {worktree} is not a git checkout"
            )

    live_streams = {r["stream"] for r in rows if not r["archived"]}
    orphaned = sorted(
        {r["stream"] for r in rows if r["archived"] and r["stream"]}
        - live_streams
        - board.done
    )
    warnings += [f"stream {s} has no live worker and is not in done" for s in orphaned]

    if world.agents is not None:
        # Looked up across every agent: an adopted owner may lack the board label.
        owner = [a for a in world.agents if _str(a, "id") == board.owner]
        if board.owner and not owner:
            warnings.append(f"the board owner {board.owner[:8]} is not a Paseo agent")
        elif owner and owner[0].get("archivedAt"):
            warnings.append(f"the board owner {board.owner[:8]} is archived")
        known = {r["id"] for r in rows}
        warnings += [
            f"board.json lists worker {i[:8]}, which is not a Paseo agent on this board"
            for i in sorted(board.worktrees)
            if i not in known
        ]
    rows.sort(key=lambda w: (w["archived"], w["role"] != "orchestrator", w["title"]))
    return rows, warnings


def build_status(board: Board, world: World) -> dict:
    """Assemble one board's five sections as plain data (what --json prints)."""
    status: dict = {
        "board": board.slug,
        "owner": board.owner,
        "goal": _str(board.data, "goal"),
        "questions": [],
        "mrs": [],
        "triggers": [],
        "workers": [],
        "workers_error": world.agents_error,
        "warnings": [board.error] if board.error else [],
    }
    if board.error:
        return status
    questions, warnings = _question_rows(board, world.today)
    warnings += _item_status_warnings(board)
    triggers, trigger_warnings = _trigger_rows(board, world)
    workers, worker_warnings = _worker_rows(board, world)
    mr_urls = [normalise_mr_url(u) or u for u in board.mrs]
    for url in mr_urls:
        state = (world.mrs.get(url) or {}).get("state")
        if state in ("merged", "closed"):
            warnings.append(f"{mr_ref(url)} is {state} but still in mrs")
    status.update(
        {
            "questions": questions,
            "mrs": [
                world.mrs.get(u) or {"url": u, "error": "not fetched"} for u in mr_urls
            ],
            "triggers": triggers,
            "workers": workers,
            "warnings": warnings + trigger_warnings + worker_warnings,
        }
    )
    return status


# --------------------------------------------------------------------------
# Text rendering


def _trunc(text: str, width: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 1] + "…"


def _table(rows: list, indent: str = "  ") -> list:
    """Left-align every column but the last; return the lines."""
    if not rows:
        return []
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]) - 1)]
    return [
        (
            indent + "  ".join(c.ljust(w) for c, w in zip(r, widths)) + "  " + r[-1]
        ).rstrip()
        for r in rows
    ]


def _approvals(mr: dict) -> str:
    given = len(mr.get("approved_by") or [])
    required = mr.get("approvals_required")
    if required is None and mr.get("approvals_left") is not None:
        required = given + mr["approvals_left"]
    return f"{given}/{required}" if required is not None else str(given)


def _home_relative(path: str) -> str:
    home = str(pathlib.Path.home())
    path = os.path.expanduser(path)
    return (
        "~" + path[len(home) :] if path == home or path.startswith(home + "/") else path
    )


def _mr_line(mr: dict) -> list:
    if "error" in mr:
        return [
            mr_ref(mr["url"]),
            "ERROR",
            _trunc(mr["error"], 60),
            "",
            "",
            "",
            "",
            "",
            mr["url"],
        ]
    labels = "  [" + ", ".join(mr["labels"]) + "]" if mr["labels"] else ""
    return [
        f"{mr['project'].rsplit('/', 1)[-1]}{mr['ref']}",
        "Draft" if mr["draft"] else "Ready",
        mr["state"],
        f"pipeline={mr['pipeline']}",
        f"threads={mr['unresolved_threads']}",
        f"approvals={_approvals(mr)}",
        "CONFLICTS" if mr["conflicts"] else "no-conflicts",
        _trunc(re.sub(r"^Draft:\s*", "", mr["title"]), 50) + labels,
        mr["url"],
    ]


def render_text(status: dict, show_archived: bool = False) -> str:
    """One board's status as compact, aligned terminal text.

    Archived workers are left out unless `show_archived`; the heading counts them.
    """
    out = [
        f"== {status['board']}  owner {status['owner'][:8] or '?'}  {_trunc(status['goal'], 90)}"
    ]

    out.append(f"Waiting on you ({len(status['questions'])})")
    out += _table(
        [
            [
                q["label"],
                "?" if q["age_days"] is None else f"{q['age_days']}d",
                _trunc(q["ask"], 80),
                "➡️ " + _trunc(q["recommendation"] or "(none)", 20),
                "blocks: " + _trunc(q["blocks"] or "-", 40),
            ]
            for q in status["questions"]
        ]
    ) or ["  (none)"]

    out.append(f"MRs ({len(status['mrs'])})")
    out += _table([_mr_line(mr) for mr in status["mrs"]]) or ["  (none)"]

    out.append(f"Triggers ({len(status['triggers'])})")
    out += _table(
        [
            [
                t["id"],
                t["wiring"],
                "when: " + _trunc(t["when"], 60),
                mr_ref(t["mr"]) if t["mr"] else f"heartbeat {t['heartbeat'] or '-'}",
            ]
            for t in status["triggers"]
        ]
    ) or ["  (none)"]

    workers = [w for w in status["workers"] if show_archived or not w["archived"]]
    hidden = len(status["workers"]) - len(workers)
    note = f", {hidden} archived hidden (--archived)" if hidden else ""
    out.append(f"Workers ({len(workers)}{note})")
    if status["workers_error"]:
        out.append(f"  unavailable: {status['workers_error']}")
    out += _table(
        [
            [
                w["id"][:8],
                "archived" if w["archived"] else w["status"],
                w["role"] or "-",
                _trunc(w["title"], 50),
                f"{w['branch']}@{w['head']}" if w["head"] else "-",
                _home_relative(w["worktree"]) if w["worktree"] else "-",
            ]
            for w in workers
        ]
    ) or ([] if status["workers_error"] else ["  (none)"])

    out.append(f"Drift ({len(status['warnings'])})")
    out += [f"  ! {w}" for w in status["warnings"]] or ["  (none)"]
    return "\n".join(out)


def md_cell(value: object) -> str:
    """`value` as one GitHub-flavoured Markdown table cell.

    Whitespace runs (newlines included) become one space; `|` and `*` are
    escaped as `\\|` and `\\*`, since backticks do not protect them in a cell.
    An empty value becomes `-` so the row keeps its shape.
    """
    text = " ".join(str(value if value is not None else "").split())
    return text.replace("|", "\\|").replace("*", "\\*") or "-"


def _md_table(header: list, rows: list) -> list:
    """A Markdown table, or `(none)` when there are no rows. Cells are escaped here."""
    if not rows:
        return ["(none)"]
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(md_cell(c) for c in row) + " |" for row in rows]
    return lines


def _md_mr_row(mr: dict) -> list:
    link = f"[{mr_ref(mr['url'])}]({mr['url']})"
    if "error" in mr:
        return [link, f"ERROR: {mr['error']}", "", "", "", "", ""]
    title = re.sub(r"^Draft:\s*", "", mr["title"])
    if mr["conflicts"]:
        title += " (conflicts)"
    return [
        link,
        title,
        "Draft" if mr["draft"] else "Ready",
        mr["pipeline"],
        mr["unresolved_threads"],
        _approvals(mr),
        ", ".join(mr["labels"]),
    ]


def render_markdown(status: dict, show_archived: bool = False) -> str:
    """One board's status as GitHub-flavoured Markdown: a heading, four tables, a list.

    Cells carry the full text (no truncation), escaped by `md_cell`. The link
    text in the MR column is built here and holds no `|` or `*`. Archived
    workers are left out unless `show_archived`, as in `render_text`.
    """
    goal = " ".join(status["goal"].split())
    heading = f"## {status['board']} (owner {status['owner'][:8] or '?'})"
    out = [f"{heading}: {goal}" if goal else heading, ""]

    out += ["### Waiting on you", ""]
    out += _md_table(
        ["Label", "Age", "Question", "Recommendation", "Blocks"],
        [
            [
                q["label"],
                "?" if q["age_days"] is None else f"{q['age_days']}d",
                q["ask"],
                q["recommendation"],
                q["blocks"],
            ]
            for q in status["questions"]
        ],
    )

    out += ["", "### Merge requests", ""]
    out += _md_table(
        ["MR", "Title", "Draft", "Pipeline", "Threads", "Approvals", "Labels"],
        [_md_mr_row(mr) for mr in status["mrs"]],
    )

    out += ["", "### Triggers", ""]
    out += _md_table(
        ["Id", "When", "Wiring"],
        [[t["id"], t["when"], t["wiring"]] for t in status["triggers"]],
    )

    workers = [w for w in status["workers"] if show_archived or not w["archived"]]
    hidden = len(status["workers"]) - len(workers)
    out += ["", "### Workers", ""]
    if status["workers_error"]:
        out += [f"Unavailable: {status['workers_error']}", ""]
    out += _md_table(
        ["Id", "Status", "Role", "Title", "Branch"],
        [
            [
                w["id"][:8],
                "archived" if w["archived"] else w["status"],
                w["role"],
                w["title"],
                f"{w['branch']}@{w['head']}" if w["head"] else "",
            ]
            for w in workers
        ],
    )
    if hidden:
        out += ["", f"{hidden} archived worker(s) hidden (`--archived` to list them)."]

    out += ["", "### Drift", ""]
    out += [f"- {' '.join(w.split())}" for w in status["warnings"]] or ["(none)"]
    return "\n".join(out)


# --------------------------------------------------------------------------
# Entry point


def resolve_boards(args: argparse.Namespace, root: pathlib.Path) -> "tuple[list, str]":
    """The boards to show, or ([], reason) when none resolves."""
    dirs = list_board_dirs(root)
    if args.all:
        return [load_board(d) for d in dirs], "" if dirs else f"no boards under {root}"
    if args.board:
        if root / args.board in dirs:
            return [load_board(root / args.board)], ""
        return [], f"no board named {args.board!r}"
    agent_id = os.environ.get("PASEO_AGENT_ID", "")
    if not agent_id:
        return [], "PASEO_AGENT_ID is not set and no --board was given"
    owned = [b for b in (load_board(d) for d in dirs) if b.owner == agent_id]
    if owned:
        return owned, ""
    return [], f"no board is owned by PASEO_AGENT_ID {agent_id}"


def gather_world(boards: list) -> World:
    """Fetch every outside fact for `boards`: MRs in the background, then the rest."""
    mr_urls = [
        normalise_mr_url(u) or u
        for b in boards
        for u in b.mrs + [_str(t, "mr") for t in b.items("triggers")]
        if u
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        mrs_future = pool.submit(fetch_mrs, mr_urls)
        agents, agents_error = list_agents()
        paths = {
            os.path.expanduser(worker_worktree(a, b))
            for b in boards
            for a in agents or []
            if (a.get("labels") or {}).get("orchestrator.board") == b.slug
        } - {""}
        heads = dict(zip(paths, pool.map(git_head, paths)))
        mrs = mrs_future.result()
    home = paseo_home()
    return World(
        mrs=mrs,
        agents=agents,
        agents_error=agents_error,
        watches=load_watches(home),
        schedules=load_schedules(home),
        heads=heads,
        today=datetime.date.today(),
    )


def main(argv: Optional[list] = None) -> int:
    """CLI entry point; returns the exit status."""
    parser = argparse.ArgumentParser(
        prog="orchestrator-status",
        description="Show an orchestrator board's questions, MRs, triggers, workers and drift.",
    )
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument(
        "--board",
        metavar="SLUG",
        help="show this board (default: the one $PASEO_AGENT_ID owns)",
    )
    scope.add_argument(
        "--all", action="store_true", help="show every board, grouped by board"
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument(
        "--json", action="store_true", help="print machine-readable JSON"
    )
    output.add_argument(
        "--markdown",
        action="store_true",
        help="print Markdown tables (what an orchestrator pastes into chat)",
    )
    parser.add_argument(
        "--archived",
        action="store_true",
        help="also list archived workers (hidden by default)",
    )
    parser.add_argument(
        "--root", type=pathlib.Path, default=BOARDS_ROOT, help=argparse.SUPPRESS
    )
    args = parser.parse_args(argv)

    boards, reason = resolve_boards(args, args.root)
    if not boards:
        print(f"orchestrator-status: {reason}.", file=sys.stderr)
        for directory in list_board_dirs(args.root):
            board = load_board(directory)
            print(f"  {board.slug}  owner {board.owner[:8] or '?'}", file=sys.stderr)
        return 2

    world = gather_world(boards)
    statuses = [build_status(board, world) for board in boards]
    if args.json:
        if not args.archived:
            for s in statuses:
                s["workers"] = [w for w in s["workers"] if not w["archived"]]
        print(
            json.dumps(
                statuses if args.all or len(statuses) > 1 else statuses[0],
                indent=2,
                ensure_ascii=False,
            )
        )
    elif args.markdown:
        print("\n\n".join(render_markdown(s, args.archived) for s in statuses))
    else:
        print("\n\n".join(render_text(s, args.archived) for s in statuses))
    return 0


if __name__ == "__main__":
    sys.exit(main())
