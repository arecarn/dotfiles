#!/usr/bin/env python3
"""Show an orchestrator board's status at a glance: `orchestrator-status`.

Reads a board under ~/.local/share/orchestrator-board/<slug>/ (format in
../paseo.md), the GitLab API for each MR in board.md's `mrs:` list, Paseo's
agent list, and Paseo's own change-request watch file, then prints five
sections: Waiting on you, MRs, Triggers, Workers, Drift. Read-only: it never
writes to a board, to GitLab, or to Paseo.

Deterministic and fast by design: no LLM, MR requests run in parallel, and
every outside call degrades to a per-item error rather than a crash.

Exit status: 0 on success, 2 when no board resolves (the boards are listed).
"""

# One file on purpose: the ~/bin launcher runs it with runpy and a bare
# python3, with no package or import path to find sibling modules.
# pylint: disable=too-many-lines

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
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
from dataclasses import dataclass, field
from typing import Callable, Optional

# A harness may run this with a bare `python3` rather than this repo's
# environment, so it stays standard-library only and avoids syntax newer
# than 3.9 (no `match`, no PEP 604 unions at runtime, no PEP 695 generics).

BOARDS_ROOT = pathlib.Path.home() / ".local/share/orchestrator-board"

# Matches a GitLab MR web URL; group 1 is the origin, 2 the project path, 3 the iid.
MR_URL_RE = re.compile(r"(https?://[^/\s]+)/(\S+?)/-/merge_requests/(\d+)")
LABEL_RE = re.compile(r"^([A-Z]\d+):\s*")
BODY_FIELD_RE = re.compile(r"^(when|wired|then|fires-on):\s*(.*)$")
RECOMMENDATION_MARK = "➡️"

FetchJson = Callable[[str, dict], "tuple[object, dict]"]
Runner = Callable[[list], "tuple[int, str]"]


# --------------------------------------------------------------------------
# Board files


def parse_simple_yaml(text: str) -> dict:
    """Parse the flat `key: value` subset the board files use.

    A key with an empty value followed by `  - item` lines becomes a list.
    Anything else (prose, headings) is ignored, so this is safe to run over a
    whole board.md. Not a YAML parser: no nesting, quoting or multi-line values.
    """
    result: dict = {}
    current_list: Optional[list] = None
    for line in text.splitlines():
        item = re.match(r"^\s+-\s+(.*)$", line)
        if item and current_list is not None:
            current_list.append(item.group(1).strip())
            continue
        pair = re.match(r"^([A-Za-z][\w.-]*):\s*(.*)$", line)
        if not pair:
            current_list = None
            continue
        key, value = pair.group(1), pair.group(2).strip()
        if value:
            result.setdefault(key, value)
            current_list = None
        else:
            current_list = []
            result[key] = current_list
    return result


def split_front_matter(text: str) -> "tuple[dict, str]":
    """Return (front-matter fields, body) for an item file.

    A file without a leading `---` block has empty front matter and the whole
    text as its body.
    """
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for end in range(1, len(lines)):
            if lines[end].strip() == "---":
                meta = parse_simple_yaml("\n".join(lines[1:end]))
                return meta, "\n".join(lines[end + 1 :])
    return {}, text


@dataclass
class Item:
    """One q-*.md or t-*.md file, reduced to what the status needs."""

    path: pathlib.Path
    meta: dict
    body: str

    @property
    def name(self) -> str:
        """The file name without its `.md` suffix, e.g. `q-54-description`."""
        return self.path.stem

    @property
    def status(self) -> str:
        """The `status:` field, lower-cased; empty when absent."""
        return str(self.meta.get("status", "")).lower()


@dataclass
class Board:
    """A board directory: board.md fields plus its items and handoff text."""

    slug: str
    path: pathlib.Path
    fields: dict
    questions: list = field(default_factory=list)
    triggers: list = field(default_factory=list)
    handoff: str = ""

    @property
    def owner(self) -> str:
        """The owning orchestrator's agent id from board.md, or empty."""
        return str(self.fields.get("owner", ""))

    @property
    def mrs(self) -> Optional[list]:
        """board.md's `mrs:` URLs, or None when the board has no such list."""
        value = self.fields.get("mrs")
        if value is None:
            return None
        return value if isinstance(value, list) else [value]

    @property
    def done(self) -> list:
        """board.md's `done:` entries: stream labels, `!iid` refs or MR URLs.

        A trailing ` # note` on an entry is dropped. Absent means empty.
        """
        value = self.fields.get("done") or []
        entries = value if isinstance(value, list) else [value]
        return [e.split(" #", 1)[0].strip() for e in entries if e.split(" #", 1)[0].strip()]


@dataclass(frozen=True)
class Done:
    """board.md's `done:` list, split into what each drift check compares against.

    `streams` holds entries that are not MR refs; `refs` holds `!iid` for
    every MR entry, whether written as `!512` or as a full MR URL.
    """

    streams: frozenset
    refs: frozenset

    @classmethod
    def from_entries(cls, entries: list) -> "Done":
        """Classify each `done:` entry as an MR ref or a stream label."""
        streams, refs = set(), set()
        for entry in entries:
            url = MR_URL_RE.search(entry)
            if url:
                refs.add(f"!{url.group(3)}")
            elif re.fullmatch(r"!\d+", entry):
                refs.add(entry)
            else:
                streams.add(entry)
        return cls(frozenset(streams), frozenset(refs))

    def covers_worker(self, row: dict) -> bool:
        """True when a worker's stream, or any MR ref in its title, is done.

        A `dev-mr-512` stream also counts as `!512`.
        """
        stream = row.get("stream", "")
        mr = re.search(r"-mr-(\d+)$", stream)
        if stream in self.streams or (mr and f"!{mr.group(1)}" in self.refs):
            return True
        return bool(self.refs & set(re.findall(r"!\d+\b", row.get("title", ""))))

    def covers_mr(self, url: str) -> bool:
        """True when the MR at `url` is listed by `!iid` or by URL."""
        match = MR_URL_RE.search(url)
        return bool(match) and f"!{match.group(3)}" in self.refs


def load_board(path: pathlib.Path) -> Board:
    """Read one board directory. Missing files read as empty; never writes."""
    board_md = path / "board.md"
    text = board_md.read_text(encoding="utf-8") if board_md.is_file() else ""
    board = Board(slug=path.name, path=path, fields=parse_simple_yaml(text))
    for item_path in sorted(path.glob("q-*.md")):
        meta, body = split_front_matter(item_path.read_text(encoding="utf-8"))
        board.questions.append(Item(item_path, meta, body))
    for item_path in sorted(path.glob("t-*.md")):
        meta, body = split_front_matter(item_path.read_text(encoding="utf-8"))
        board.triggers.append(Item(item_path, meta, body))
    handoff = path / "handoff.md"
    if handoff.is_file():
        board.handoff = handoff.read_text(encoding="utf-8")
    return board


def list_board_dirs(root: pathlib.Path) -> list:
    """Every board directory under `root` (one holding a board.md), sorted."""
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if (p / "board.md").is_file())


# --------------------------------------------------------------------------
# Questions and triggers


def question_label(item: Item) -> "tuple[str, bool]":
    """Return (label, explicit) for a question.

    `explicit` is False when the file has no `label:` front matter and the
    label was derived: from a leading `R12:` in the body, else the file slug.
    """
    label = str(item.meta.get("label", "")).strip()
    if label:
        return label, True
    first = _first_line(item.body)
    match = LABEL_RE.match(first)
    if match:
        return match.group(1), False
    return item.name[len("q-") :] if item.name.startswith("q-") else item.name, False


def _first_line(body: str) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if (
            stripped
            and not stripped.startswith(RECOMMENDATION_MARK)
            and not stripped.startswith("#")
        ):
            return stripped
    return ""


def question_ask(item: Item) -> str:
    """The question's first body line, without its leading label."""
    return LABEL_RE.sub("", _first_line(item.body), count=1)


def question_recommendation(item: Item) -> str:
    """The text after the first ➡️ line, or empty when there is none."""
    for line in item.body.splitlines():
        stripped = line.strip()
        if stripped.startswith(RECOMMENDATION_MARK):
            return stripped[len(RECOMMENDATION_MARK) :].strip()
    return ""


def age_days(created: str, today: datetime.date) -> Optional[int]:
    """Whole days since a `created: YYYY-MM-DD` value, or None if unparsable."""
    try:
        return (today - datetime.date.fromisoformat(created.strip()[:10])).days
    except ValueError:
        return None


def trigger_fields(item: Item) -> dict:
    """`when`, `wired` and `then` for a trigger, from its body or front matter.

    A trigger with `fires-on:` but no `when:` (an older shape) uses it as `when`.
    """
    found: dict = {}
    for line in item.body.splitlines():
        match = BODY_FIELD_RE.match(line.strip())
        if match and match.group(1) not in found:
            found[match.group(1)] = match.group(2).strip()
    for key in ("when", "wired", "then", "fires-on"):
        if key not in found and item.meta.get(key):
            found[key] = str(item.meta[key])
    if "when" not in found and "fires-on" in found:
        found["when"] = found["fires-on"]
    return found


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


def shorten_mr_urls(text: str) -> str:
    """Replace every MR URL in `text` with its `project!iid` short form."""
    return MR_URL_RE.sub(lambda m: mr_ref(m.group(0)), text)


def urlopen_json(url: str, headers: dict) -> "tuple[object, dict]":
    """GET `url` and return (decoded JSON, response headers). Raises on error."""
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response), dict(response.headers)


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
    return f"{(base or origin).rstrip('/')}/api/v4/projects/{quoted}/merge_requests/{iid}"


def _all_discussions(api: str, headers: dict, fetch_json: FetchJson) -> list:
    """Every discussion on an MR, following GitLab's X-Next-Page header."""
    discussions: list = []
    page = "1"
    while page:
        batch, response_headers = fetch_json(
            f"{api}/discussions?per_page=100&page={page}", headers
        )
        discussions.extend(batch if isinstance(batch, list) else [])
        page = response_headers.get("X-Next-Page", "") or ""
    return discussions


def fetch_mr(url: str, token: str, base: Optional[str], fetch_json: FetchJson) -> dict:
    """Fetch one MR's status. Never raises: failures come back as `error`.

    Makes three calls: the MR, its approvals, and every page of its
    discussions. `base` is as for `mr_api_url`.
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
        hint = " (is GITLAB_TOKEN set?)" if error.code in (401, 403, 404) and not token else ""
        return {**result, "error": f"HTTP {error.code} {error.reason}{hint}"}
    except (urllib.error.URLError, OSError, ValueError) as error:
        return {**result, "error": f"{type(error).__name__}: {error}"}
    assert isinstance(mr, dict) and isinstance(approvals, dict)
    result.update(
        {
            "title": mr.get("title", ""),
            "draft": bool(mr.get("draft") or mr.get("work_in_progress")),
            "state": mr.get("state", ""),
            "pipeline": (mr.get("head_pipeline") or {}).get("status") or "none",
            "unresolved_threads": sum(1 for d in discussions if _is_unresolved(d)),
            "approved_by": [
                a.get("user", {}).get("username", "") for a in approvals.get("approved_by") or []
            ],
            "approvals_required": approvals.get("approvals_required"),
            "approvals_left": approvals.get("approvals_left"),
            "conflicts": bool(mr.get("has_conflicts")),
            "labels": list(mr.get("labels") or []),
            "source_branch": mr.get("source_branch", ""),
        }
    )
    return result


def _is_unresolved(discussion: dict) -> bool:
    notes = discussion.get("notes") or []
    return any(n.get("resolvable") and not n.get("resolved") for n in notes)


def fetch_mrs(urls: list, fetch_json: FetchJson = urlopen_json) -> dict:
    """Fetch every MR in parallel; returns {normalised URL: fetch_mr result}."""
    token = os.environ.get("GITLAB_TOKEN", "")
    base = os.environ.get("GITLAB_URL") or None
    unique = list(dict.fromkeys(urls))
    if not unique:
        return {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, len(unique))) as pool:
        results = pool.map(lambda u: fetch_mr(u, token, base, fetch_json), unique)
        return dict(zip(unique, results))


# --------------------------------------------------------------------------
# Paseo and git


def run_command(argv: list) -> "tuple[int, str]":
    """Run `argv`, returning (exit code, stdout). A missing binary is code 127."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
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
    if code != 0:
        return None, f"paseo ls exited {code}"
    try:
        agents = json.loads(out)
    except ValueError:
        return None, "paseo ls --json printed non-JSON"
    if not isinstance(agents, list):
        return None, "paseo ls --json did not print a list"
    return agents, ""


def parse_worktree_list(porcelain: str) -> list:
    """Parse `git worktree list --porcelain` into [{path, head, branch}].

    `head` is shortened to 9 characters; `branch` is empty when detached.
    """
    entries: list = []
    for block in porcelain.strip().split("\n\n"):
        entry: dict = {}
        for line in block.splitlines():
            key, _, value = line.partition(" ")
            if key == "worktree":
                entry["path"] = value
            elif key == "HEAD":
                entry["head"] = value[:9]
            elif key == "branch":
                entry["branch"] = value.removeprefix("refs/heads/")
        if entry.get("path"):
            entries.append({"branch": "", "head": "", **entry})
    return entries


def _repo_of(path: str, runner: Runner) -> Optional[str]:
    """The main checkout (or bare repo) that `path` belongs to, or None."""
    code, out = runner(
        ["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"]
    )
    if code != 0 or not out.strip():
        return None
    common = out.strip()
    return common[: -len("/.git")] if common.endswith("/.git") else common


def _repo_worktrees(repo: str, runner: Runner) -> list:
    """Every worktree of `repo` that still exists, each tagged with the repo's origin URL."""
    code, out = runner(["git", "-C", repo, "worktree", "list", "--porcelain"])
    if code != 0:
        return []
    _, remote = runner(["git", "-C", repo, "remote", "get-url", "origin"])
    return [
        {**entry, "path": os.path.realpath(entry["path"]), "remote": remote.strip()}
        for entry in parse_worktree_list(out)
        if os.path.isdir(entry["path"])
    ]


def index_worktrees(paths: list, runner: Runner = run_command) -> dict:
    """{real path: worktree entry} for every worktree of every repo `paths` touch.

    Each path may be any directory inside a checkout; its repo's whole
    `git worktree list` is indexed, so a worktree is found even when no agent
    runs in it. Non-git and missing paths are skipped.
    """
    existing = sorted({os.path.realpath(os.path.expanduser(p)) for p in paths if p})
    existing = [p for p in existing if os.path.isdir(p)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        repos = sorted({r for r in pool.map(lambda p: _repo_of(p, runner), existing) if r})
        lists = pool.map(lambda r: _repo_worktrees(r, runner), repos)
        return {entry["path"]: entry for found in lists for entry in found}


def list_project_paths(runner: Runner = run_command) -> list:
    """Paths of Paseo's registered projects (`paseo project ls --json`), or []."""
    if runner is run_command and not shutil.which("paseo"):
        return []
    code, out = runner(["paseo", "project", "ls", "--json"])
    try:
        projects = json.loads(out) if code == 0 else []
    except ValueError:
        return []
    return [p.get("path", "") for p in projects if isinstance(p, dict)]


def paseo_home() -> pathlib.Path:
    """The local Paseo daemon home: $PASEO_HOME, else ~/.paseo."""
    return pathlib.Path(os.environ.get("PASEO_HOME") or pathlib.Path.home() / ".paseo")


def load_watches(home: pathlib.Path) -> dict:
    """{normalised MR URL: [watcher agent ids]} from Paseo's watch store.

    That file (change-request-watches.json) is Paseo's own record of live
    `subscribe_change_request` subscriptions; an absent or unreadable file
    reads as no watches.
    """
    try:
        entries = json.loads((home / "change-request-watches.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    watches: dict = {}
    for entry in entries if isinstance(entries, list) else []:
        url = normalise_mr_url(str(entry.get("url", "")))
        if url:
            watches[url] = [w.get("agentId", "") for w in entry.get("watchers") or []]
    return watches


def load_schedules(home: pathlib.Path) -> dict:
    """{schedule or heartbeat id: status} from Paseo's schedules directory."""
    schedules: dict = {}
    for path in sorted((home / "schedules").glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        schedules[str(data.get("id", path.stem))] = str(data.get("status", "?"))
    return schedules


# --------------------------------------------------------------------------
# Status assembly (pure: every outside fact is passed in)


@dataclass
class World:
    """Everything outside the board files that the status reads."""

    mrs: dict
    agents: Optional[list]
    agents_error: str
    watches: dict
    schedules: dict
    worktrees: dict
    today: datetime.date


def _iid_index(urls: list) -> dict:
    """{'!iid': normalised URL} for iids that are unique across `urls`."""
    seen: dict = {}
    for url in urls:
        match = MR_URL_RE.search(url)
        if match:
            seen.setdefault(f"!{match.group(3)}", []).append(url)
    return {iid: found[0] for iid, found in seen.items() if len(found) == 1}


def trigger_mr(fields: dict, by_iid: dict) -> Optional[str]:
    """The MR a trigger waits on: a URL in `wired`/`when`, else a unique `!iid`."""
    for key in ("wired", "when"):
        for match in MR_URL_RE.finditer(fields.get(key, "")):
            return normalise_mr_url(match.group(0))
    for iid in re.findall(r"!\d+", fields.get("when", "")):
        if iid in by_iid:
            return by_iid[iid]
    return None


def _subscription_state(wired: str, mr_url: Optional[str], world: World, archived: set) -> str:
    """Wiring state of a `subscribe_change_request` trigger, from Paseo's watches."""
    match = MR_URL_RE.search(wired)
    target = (normalise_mr_url(match.group(0)) if match else None) or mr_url
    if not target:
        return "unverified: no MR URL in wired:"
    watchers = world.watches.get(target)
    if not watchers:
        return "dead: no Paseo watch on the MR"
    if all(w in archived for w in watchers):
        return "dead: every watcher is archived"
    return "live"


def _heartbeat_state(wired: str, world: World) -> str:
    """Wiring state of a heartbeat trigger: the first 8-hex id Paseo knows."""
    for token in re.findall(r"[0-9a-f]{8}", wired):
        if token in world.schedules:
            state = world.schedules[token]
            return "live" if state == "active" else f"dead: heartbeat {state}"
    return "unverified: heartbeat not found in Paseo schedules"


def wiring_state(fields: dict, mr_url: Optional[str], world: World, archived: set) -> str:
    """Whether a trigger's wiring is live: `live`, `dead: <why>` or `unverified: <why>`.

    `archived` holds the ids of archived agents, whose watches no longer fire.
    """
    wired = fields.get("wired", "")
    if not wired:
        return "dead: no wired: value"
    if "subscribe_change_request" in wired or MR_URL_RE.search(wired):
        return _subscription_state(wired, mr_url, world, archived)
    if "heartbeat" in wired:
        return _heartbeat_state(wired, world)
    return "unverified: not a subscription or heartbeat"


def _draft_claims(board: Board, by_iid: dict) -> dict:
    """{normalised URL: [source]} for open items or handoff lines calling an MR Draft.

    A deliberately simple heuristic: a line naming `!iid` and the word
    `Draft` (capitalised, as GitLab spells it). Answered items are history and
    are skipped; the handoff is read whole because it is meant to be current.
    """
    claims: dict = {}
    sources = [
        (q.name, q.body + "\n" + str(q.meta.get("blocks", "")))
        for q in board.questions
        if q.status == "open"
    ]
    sources += [
        (t.name, t.body + "\n" + str(t.meta.get("blocks", "")))
        for t in board.triggers
        if t.status == "open"
    ]
    sources.append(("handoff.md", board.handoff))
    for source, text in sources:
        for line in text.splitlines():
            if not re.search(r"\bDraft\b", line):
                continue
            for iid in set(re.findall(r"!\d+\b", line)):
                if iid in by_iid:
                    claims.setdefault(by_iid[iid], [])
                    if source not in claims[by_iid[iid]]:
                        claims[by_iid[iid]].append(source)
    return claims


def _natural_key(label: str) -> list:
    """Sort key that orders R9 before R10."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", label)]


def _question_rows(board: Board, today: datetime.date) -> "tuple[list, list]":
    """(open questions sorted by label, warnings for any without a label)."""
    rows, warnings = [], []
    for item in board.questions:
        if item.status != "open":
            continue
        label, explicit = question_label(item)
        if not explicit:
            warnings.append(f"question {item.name} has no label: (shown as {label})")
        rows.append(
            {
                "label": label,
                "file": item.path.name,
                "ask": question_ask(item),
                "recommendation": question_recommendation(item),
                "age_days": age_days(str(item.meta.get("created", "")), today),
                "blocks": str(item.meta.get("blocks", "")),
            }
        )
    rows.sort(key=lambda q: _natural_key(q["label"]))
    return rows, warnings


def _trigger_rows(board: Board, world: World, by_iid: dict) -> "tuple[list, list]":
    """(open triggers with their wiring state, warnings for ones whose MR ended)."""
    archived = {a.get("id") for a in world.agents or [] if a.get("archivedAt")}
    rows, warnings = [], []
    for item in board.triggers:
        if item.status != "open":
            continue
        fields = trigger_fields(item)
        mr_url = trigger_mr(fields, by_iid)
        rows.append(
            {
                "file": item.path.name,
                "when": fields.get("when", ""),
                "wired": fields.get("wired", ""),
                "wiring": wiring_state(fields, mr_url, world, archived),
                "mr": mr_url,
                "blocks": str(item.meta.get("blocks", "")),
            }
        )
        mr_state = (world.mrs.get(mr_url) or {}).get("state") if mr_url else None
        if mr_url and mr_state in ("merged", "closed"):
            warnings.append(f"trigger {item.name} is open but {mr_ref(mr_url)} is {mr_state}")
    return rows, warnings


# A path-like token in handoff.md: `~/…`, `/…`, or `<dir>/.claude/worktrees/<name>`.
PATH_TOKEN_RE = re.compile(r"(?:~|/|\b[\w.-]+/)[\w./~-]*/[\w.-]+")
# A reference that ties an agent title to its stream: an MR `!512` or a Jira key.
TITLE_REF_RE = re.compile(r"!\d+\b|\b[A-Z][A-Z0-9]+-\d+\b")


# An agent id or its 8-hex short form, as handoff.md writes them.
AGENT_ID_RE = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?\b")


def handoff_paths(handoff: str, agent_id: str) -> list:
    """Path-like tokens handoff.md writes after `agent_id`, in order.

    One line often lists several agents with their worktrees, so only the
    text from this agent's id (full or 8-char prefix) up to the next agent id
    on the line counts.
    """
    short = agent_id[:8]
    if not short:
        return []
    found: list = []
    for line in handoff.splitlines():
        ids = list(AGENT_ID_RE.finditer(line))
        for index, match in enumerate(ids):
            if match.group(0)[:8] != short:
                continue
            end = ids[index + 1].start() if index + 1 < len(ids) else len(line)
            segment = line[match.end() : end]
            found += [t.rstrip(".,;:)") for t in PATH_TOKEN_RE.findall(segment)]
    return found


def _match_path(token: str, worktrees: dict) -> Optional[dict]:
    """The worktree a handoff path names: an exact path, else a unique suffix or basename.

    Handoffs abbreviate a repo (`VER/.claude/worktrees/x`), so a token that is
    not a real path falls back to its trailing components, then its last one.
    """
    real = os.path.realpath(os.path.expanduser(token))
    if real in worktrees:
        return worktrees[real]
    parts = token.strip("/").split("/")
    for tail in ("/" + "/".join(parts), "/" + parts[-1]):
        hits = [w for path, w in worktrees.items() if path.endswith(tail)]
        if len(hits) == 1:
            return hits[0]
    return None


def _stream_worktree(stream: str, mrs: dict, by_iid: dict, worktrees: dict) -> Optional[dict]:
    """The worktree an `orchestrator.stream` label points at, or None.

    `dev-mr-512` names MR !512: its source branch in a worktree of that MR's
    project. Any other `<kind>-<slug>` matches a worktree whose directory or
    branch is `<slug>`. Only a unique match counts.
    """
    iid = re.search(r"-mr-(\d+)$", stream)
    if iid:
        mr = mrs.get(by_iid.get(f"!{iid.group(1)}", "")) or {}
        branch, project = mr.get("source_branch"), mr.get("project", "")
        if not branch:
            return None
        hits = [w for w in worktrees.values() if w["branch"] == branch]
        in_project = [w for w in hits if project and project in w.get("remote", "")]
        hits = in_project or hits
        return hits[0] if len(hits) == 1 else None
    slug = stream.split("-", 1)[1] if "-" in stream else stream
    hits = [
        w for w in worktrees.values() if os.path.basename(w["path"]) == slug or w["branch"] == slug
    ]
    return hits[0] if len(hits) == 1 else None


def resolve_worktree(agent: dict, ctx: dict) -> "tuple[Optional[dict], str]":
    """(worktree entry, source) for an agent: `handoff`, `stream`, `cwd`, or (None, "").

    A tab worker runs in its orchestrator's directory, so its Paseo cwd says
    nothing about its own work; the cwd is used only when no other agent on
    the board shares it, or the agent is the board's owner, whose directory
    it is. `ctx` holds the board, world, `by_iid` and `shared`
    (the cwds more than one agent on the board uses).
    """
    worktrees = ctx["world"].worktrees
    # A handoff line often names the repo too (`~/dotfiles`), so the most
    # specific worktree any of its paths matches wins.
    named = [
        _match_path(t, worktrees) for t in handoff_paths(ctx["board"].handoff, agent.get("id", ""))
    ]
    named = [w for w in named if w]
    if named:
        return max(named, key=lambda w: len(w["path"])), "handoff"
    stream = (agent.get("labels") or {}).get("orchestrator.stream", "")
    if stream:
        found = _stream_worktree(stream, ctx["world"].mrs, ctx["by_iid"], worktrees)
        if found:
            return found, "stream"
    cwd = os.path.realpath(os.path.expanduser(agent.get("cwd", "")))
    is_owner = agent.get("id") == ctx["board"].owner
    if cwd and (is_owner or cwd not in ctx["shared"]) and cwd in worktrees:
        return worktrees[cwd], "cwd"
    return None, ""


def _orphaned_archived(rows: list) -> list:
    """Archived workers whose stream has no live owner.

    A stream has a live owner when its latest agent (by creation) is live, or
    when a live worker's title shares one of its refs (`!512`, `PROJ-456`):
    a migration starts successors under new stream labels.
    """
    live_refs = {
        ref for r in rows if not r["archived"] for ref in TITLE_REF_RE.findall(r["title"])
    }
    latest: dict = {}
    for row in rows:
        if row["stream"] and row["created"] >= latest.get(row["stream"], {}).get("created", ""):
            latest[row["stream"]] = row
    orphans = []
    for row in rows:
        if not row["archived"] or row["role"] == "orchestrator":
            continue
        if row["stream"] and latest[row["stream"]] is not row:
            continue
        if live_refs & set(TITLE_REF_RE.findall(row["title"])):
            continue
        orphans.append(row)
    return orphans


def _worker_rows(board: Board, world: World, by_iid: dict) -> "tuple[list, list]":
    """(agents labelled with this board, live first; warnings for orphaned streams).

    Every agent is returned, archived included; rendering decides what to hide.
    An archived worker warns only when its stream has no live owner (see
    `_orphaned_archived`) and board.md's `done:` does not list it (see
    `Done.covers_worker`); an archived board owner always warns.
    """
    agents = [
        a
        for a in world.agents or []
        if (a.get("labels") or {}).get("orchestrator.board") == board.slug
    ]
    cwds = [os.path.realpath(os.path.expanduser(a.get("cwd", ""))) for a in agents]
    ctx = {
        "board": board,
        "world": world,
        "by_iid": by_iid,
        "shared": {c for c in cwds if cwds.count(c) > 1},
    }
    rows, warnings = [], []
    for agent in agents:
        labels = agent.get("labels") or {}
        worktree, source = resolve_worktree(agent, ctx)
        rows.append(
            {
                "id": agent.get("id", ""),
                "title": agent.get("name") or agent.get("title") or "",
                "role": labels.get("orchestrator.role", ""),
                "stream": labels.get("orchestrator.stream", ""),
                "status": agent.get("status", ""),
                "archived": bool(agent.get("archivedAt")),
                "created": agent.get("createdAt", ""),
                "cwd": agent.get("cwd", ""),
                "worktree": worktree["path"] if worktree else "",
                "worktree_source": source,
                "branch": (worktree["branch"] or "(detached)") if worktree else "",
                "head": worktree["head"] if worktree else "",
            }
        )
        if rows[-1]["archived"] and rows[-1]["id"] == board.owner:
            warnings.append(f"the board owner {board.owner[:8]} is archived")
    done = Done.from_entries(board.done)
    for row in (r for r in _orphaned_archived(rows) if not done.covers_worker(r)):
        label = f"stream {row['stream']}" if row["stream"] else "a stream"
        warnings.append(
            f"{label} has no live owner: worker {row['id'][:8]} '{row['title']}' is archived"
        )
    rows.sort(key=lambda w: (w["archived"], w["role"] != "orchestrator", w["title"]))
    return rows, warnings


def build_status(board: Board, world: World) -> dict:
    """Assemble one board's five sections as plain data (what --json prints).

    Warnings are ordered: unlabelled questions, a missing `mrs:` list,
    triggers on ended MRs, archived workers, then Draft mismatches. board.md's
    `done:` silences the last two for what it lists; an open trigger on an
    ended MR still warns, since closing the trigger is work left to do.
    """
    mr_urls = [normalise_mr_url(u) or u for u in board.mrs or []]
    by_iid = _iid_index(mr_urls)
    questions, warnings = _question_rows(board, world.today)
    if board.mrs is None:
        warnings.append("board.md has no mrs: list")
    triggers, trigger_warnings = _trigger_rows(board, world, by_iid)
    workers, worker_warnings = _worker_rows(board, world, by_iid)
    warnings += trigger_warnings + worker_warnings
    done = Done.from_entries(board.done)
    for url, sources in _draft_claims(board, by_iid).items():
        mr = world.mrs.get(url) or {}
        if done.covers_mr(url):
            continue
        if "error" not in mr and mr.get("state") == "opened" and not mr.get("draft"):
            warnings.append(
                f"{mr_ref(url)} is called Draft in {', '.join(sources)} but is not Draft"
            )
    return {
        "board": board.slug,
        "owner": board.owner,
        "goal": str(board.fields.get("goal", "")),
        "letter": str(board.fields.get("letter", "")),
        "questions": questions,
        "mrs": [world.mrs.get(url) or {"url": url, "error": "not fetched"} for url in mr_urls],
        "mrs_listed": board.mrs is not None,
        "done": board.done,
        "triggers": triggers,
        "workers": workers,
        "workers_error": world.agents_error,
        "warnings": warnings,
    }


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
        (indent + "  ".join(c.ljust(w) for c, w in zip(r, widths)) + "  " + r[-1]).rstrip()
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
    return "~" + path[len(home) :] if path == home or path.startswith(home + "/") else path


def hide_archived(status: dict) -> dict:
    """A copy of `status` without archived workers, counting them in `archived_hidden`.

    Drift warnings were computed from every worker, so they are kept as they are.
    """
    live = [w for w in status["workers"] if not w["archived"]]
    return {**status, "workers": live, "archived_hidden": len(status["workers"]) - len(live)}


def render_text(status: dict) -> str:
    """One board's status as compact, aligned terminal text."""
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
    rows = []
    for mr in status["mrs"]:
        if "error" in mr:
            rows.append(
                [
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
            )
            continue
        rows.append(
            [
                f"{mr['project'].rsplit('/', 1)[-1]}{mr['ref']}",
                "Draft" if mr["draft"] else "Ready",
                mr["state"],
                f"pipeline={mr['pipeline']}",
                f"threads={mr['unresolved_threads']}",
                f"approvals={_approvals(mr)}",
                "CONFLICTS" if mr["conflicts"] else "no-conflicts",
                _trunc(re.sub(r"^(Draft:\s*)", "", mr["title"]), 50)
                + ("  [" + ", ".join(mr["labels"]) + "]" if mr["labels"] else ""),
                mr["url"],
            ]
        )
    out += _table(rows) or [
        "  (none)" if status["mrs_listed"] else "  (board.md has no mrs: list)"
    ]

    out.append(f"Triggers ({len(status['triggers'])})")
    out += _table(
        [
            [
                t["file"][:-3],
                t["wiring"],
                "when: " + _trunc(shorten_mr_urls(t["when"]), 60),
                "wired: " + _trunc(shorten_mr_urls(t["wired"]), 60),
            ]
            for t in status["triggers"]
        ]
    ) or ["  (none)"]

    hidden = status.get("archived_hidden", 0)
    shown_note = f", {hidden} archived hidden (--archived)" if hidden else ""
    out.append(f"Workers ({len(status['workers'])}{shown_note})")
    if status["workers_error"]:
        out.append(f"  unavailable: {status['workers_error']}")
    out += _table(
        [
            [
                w["id"][:8],
                "archived" if w["archived"] else w["status"],
                w["role"] or "-",
                _trunc(w["title"], 50),
                f"{w['branch']}@{w['head']}" if w["worktree"] else "-",
                _home_relative(w["worktree"]) if w["worktree"] else "-",
            ]
            for w in status["workers"]
        ]
    ) or ([] if status["workers_error"] else ["  (none)"])

    out.append(f"Drift ({len(status['warnings'])})")
    out += [f"  ! {w}" for w in status["warnings"]] or ["  (none)"]
    return "\n".join(out)


# --------------------------------------------------------------------------
# Entry point


def resolve_boards(args: argparse.Namespace, root: pathlib.Path) -> "tuple[list, str]":
    """The boards to show, or ([], reason) when none resolves."""
    dirs = list_board_dirs(root)
    if args.all:
        return [load_board(d) for d in dirs], ""
    if args.board:
        path = root / args.board
        if (path / "board.md").is_file():
            return [load_board(path)], ""
        return [], f"no board named {args.board!r}"
    agent_id = os.environ.get("PASEO_AGENT_ID", "")
    if agent_id:
        for directory in dirs:
            board = load_board(directory)
            if board.owner == agent_id:
                return [board], ""
        return [], f"no board is owned by PASEO_AGENT_ID {agent_id}"
    return [], "PASEO_AGENT_ID is not set and no --board was given"


def _mr_urls_to_fetch(boards: list) -> list:
    """Every board's `mrs:` URLs, plus the MR each open trigger waits on."""
    urls: list = []
    for board in boards:
        listed = [normalise_mr_url(u) or u for u in board.mrs or []]
        urls += listed
        by_iid = _iid_index(listed)
        for item in board.triggers:
            found = trigger_mr(trigger_fields(item), by_iid) if item.status == "open" else None
            if found:
                urls.append(found)
    return urls


def gather_world(boards: list) -> World:
    """Fetch every outside fact for `boards`: MRs in the background, then agents and worktrees.

    Worktrees are indexed for every repo that an agent's cwd, a Paseo project,
    or an absolute path in a handoff touches.
    """
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        mrs_future = pool.submit(fetch_mrs, _mr_urls_to_fetch(boards))
        agents, agents_error = list_agents()
        slugs = {b.slug for b in boards}
        paths = [
            a.get("cwd", "")
            for a in agents or []
            if (a.get("labels") or {}).get("orchestrator.board") in slugs
        ]
        paths += list_project_paths()
        paths += [
            t for b in boards for t in PATH_TOKEN_RE.findall(b.handoff) if t.startswith(("/", "~"))
        ]
        worktrees = index_worktrees(paths)
        mrs = mrs_future.result()
    home = paseo_home()
    return World(
        mrs=mrs,
        agents=agents,
        agents_error=agents_error,
        watches=load_watches(home),
        schedules=load_schedules(home),
        worktrees=worktrees,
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
        help="show this board (default: the board owned by $PASEO_AGENT_ID)",
    )
    scope.add_argument("--all", action="store_true", help="show every board, grouped by board")
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    parser.add_argument(
        "--archived", action="store_true", help="also list archived workers (hidden by default)"
    )
    parser.add_argument("--root", type=pathlib.Path, default=BOARDS_ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    boards, reason = resolve_boards(args, args.root)
    if not boards:
        print(f"orchestrator-status: {reason}. Boards:", file=sys.stderr)
        for directory in list_board_dirs(args.root):
            board = load_board(directory)
            print(f"  {board.slug}  owner {board.owner[:8] or '?'}", file=sys.stderr)
        return 2

    world = gather_world(boards)
    statuses = [build_status(board, world) for board in boards]
    if not args.archived:
        statuses = [hide_archived(s) for s in statuses]
    if args.json:
        print(json.dumps(statuses if args.all else statuses[0], indent=2, ensure_ascii=False))
    else:
        print("\n\n".join(render_text(s) for s in statuses))
    return 0


if __name__ == "__main__":
    sys.exit(main())
