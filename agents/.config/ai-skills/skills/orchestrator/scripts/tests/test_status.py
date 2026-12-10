"""Tests for orchestrator-status: board.json reading, MR fetching, and drift checks.

Every test builds its board in a temporary directory and passes outside facts
(GitLab responses, Paseo agents, watches, git heads) in directly, so nothing
here reaches a network, a real board, a real `paseo` or a real git checkout.
"""

# Test names document each case, and the script ships beside its skill rather
# than as an installed package, so the import needs the path insert above it.
# pylint: disable=missing-function-docstring,wrong-import-position,redefined-outer-name

from __future__ import annotations

import datetime
import email.message
import http.client
import json
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

import status

WIDGETS = "https://gitlab.example.com/group/widgets/-/merge_requests"
VER = "https://gitlab.example.com/group/ver/-/merge_requests"
TODAY = datetime.date(2026, 12, 9)


def _board_data() -> dict:
    return {
        "owner": "orch-1",
        "goal": "Land the demo.",
        "letter": "R",
        "next_q": 12,
        "mrs": [f"{WIDGETS}/10", f"{VER}/20/diffs"],
        "done": [],
        "questions": [
            {
                "label": "R11",
                "status": "open",
                "ask": "Post the description?",
                "recommendation": "yes",
                "blocks": "!10 leaving Draft",
                "created": "2026-12-07",
            },
            {
                "label": "R9",
                "status": "open",
                "ask": "Keep the summary?",
                "created": "2026-12-09",
            },
            {"label": "R3", "status": "answered", "ask": "Old.", "answer": "no"},
        ],
        "triggers": [
            {
                "id": "ver-20-merge",
                "status": "open",
                "when": "ver !20 merges",
                "mr": f"{VER}/20",
                "then": "close it",
                "blocks": "closing the ticket",
            },
            {
                "id": "old",
                "status": "fired",
                "when": "long ago",
                "heartbeat": "0a0b0c0d",
            },
        ],
        "workers": [],
    }


def _save(board_dir: Path, data: dict) -> None:
    (board_dir / "board.json").write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def board_dir(tmp_path: Path) -> Path:
    board = tmp_path / "demo-board"
    board.mkdir()
    _save(board, _board_data())
    return board


def _edit(board_dir: Path, **changes) -> status.Board:
    data = json.loads((board_dir / "board.json").read_text(encoding="utf-8"))
    data.update(changes)
    _save(board_dir, data)
    return status.load_board(board_dir)


def _mr(state: str = "opened", draft: bool = False, **extra) -> dict:
    return {
        "url": "",
        "ref": "!0",
        "project": "group/x",
        "title": "Title",
        "draft": draft,
        "state": state,
        "pipeline": "success",
        "unresolved_threads": 0,
        "approved_by": [],
        "approvals_required": 1,
        "approvals_left": 1,
        "conflicts": False,
        "labels": [],
        **extra,
    }


def _world(
    mrs=None, agents=None, watches=None, schedules=None, heads=None
) -> status.World:
    return status.World(
        mrs=mrs or {},
        agents=agents if agents is not None else [],
        agents_error="",
        watches=watches or {},
        schedules=schedules or {},
        heads=heads or {},
        today=TODAY,
    )


def _status(board_dir: Path, **world) -> dict:
    return status.build_status(status.load_board(board_dir), _world(**world))


# Keyword flags keep each test's agent readable at the call site.
# pylint: disable-next=too-many-arguments
def _agent(agent_id, title, *, stream="", archived=False, cwd="/shared", role="worker"):
    labels = {"orchestrator.board": "demo-board", "orchestrator.role": role}
    if stream:
        labels["orchestrator.stream"] = stream
    return {
        "id": agent_id,
        "name": title,
        "status": "idle",
        "cwd": cwd,
        "archivedAt": "2026-12-09" if archived else None,
        "labels": labels,
    }


# --- board.json


def test_board_json_reads_owner_and_mrs(board_dir):
    board = status.load_board(board_dir)
    assert (board.owner, board.mrs, board.error) == (
        "orch-1",
        [f"{WIDGETS}/10", f"{VER}/20/diffs"],
        "",
    )


def test_wrong_typed_fields_read_as_empty(board_dir):
    board = _edit(
        board_dir, mrs="not a list", questions={"x": 1}, done=[3, "", "dev-a"]
    )
    assert (board.mrs, board.items("questions"), board.done) == ([], [], {"dev-a"})


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        (
            lambda d: (d / "board.json").write_text("{nope", encoding="utf-8"),
            "unreadable",
        ),
        (
            lambda d: (d / "board.json").write_text("[]", encoding="utf-8"),
            "not a JSON object",
        ),
        (
            lambda d: ((d / "board.json").unlink(), (d / "board.md").touch()),
            "markdown board",
        ),
    ],
)
def test_a_bad_board_is_one_drift_line_not_a_crash(board_dir, setup, message):
    setup(board_dir)
    result = _status(board_dir)
    assert len(result["warnings"]) == 1 and message in result["warnings"][0]
    assert "Drift (1)" in status.render_text(result)


# --- questions


def test_open_questions_are_sorted_naturally_with_every_field(board_dir):
    result = _status(board_dir)
    assert [q["label"] for q in result["questions"]] == ["R9", "R11"]
    assert result["questions"][1] == {
        "label": "R11",
        "ask": "Post the description?",
        "recommendation": "yes",
        "age_days": 2,
        "blocks": "!10 leaving Draft",
    }


def test_an_unlabelled_question_is_shown_and_warned(board_dir):
    _edit(board_dir, questions=[{"status": "open", "ask": "Which?"}])
    result = _status(board_dir)
    assert result["questions"][0]["label"] == "#1"
    assert "open question #1 has no label" in result["warnings"]


def test_status_matching_ignores_case(board_dir):
    _edit(board_dir, questions=[{"label": "R1", "status": "Open", "ask": "x"}])
    assert [q["label"] for q in _status(board_dir)["questions"]] == ["R1"]


# --- triggers


def test_only_open_triggers_are_listed(board_dir):
    result = _status(board_dir)
    assert [(t["id"], t["mr"]) for t in result["triggers"]] == [
        ("ver-20-merge", f"{VER}/20")
    ]


def test_mr_trigger_wiring_needs_an_unarchived_watcher(board_dir):
    watched = {f"{VER}/20": ["orch-1"]}
    archived = [{"id": "orch-1", "archivedAt": "2026-12-01", "labels": {}}]
    states = [
        _status(board_dir)["triggers"][0]["wiring"],
        _status(board_dir, watches=watched)["triggers"][0]["wiring"],
        _status(board_dir, watches=watched, agents=archived)["triggers"][0]["wiring"],
    ]
    assert states == [
        "dead: no Paseo watch on the MR",
        "live",
        "dead: every watcher is archived",
    ]


def test_heartbeat_trigger_wiring_follows_the_schedule_and_its_agent(board_dir):
    _edit(
        board_dir,
        triggers=[{"id": "nightly", "status": "open", "heartbeat": "87c8b3a7"}],
    )
    archived = [{"id": "orch-0", "archivedAt": "2026-12-01", "labels": {}}]

    def wiring(status_value, agent="orch-1"):
        schedules = {"87c8b3a7": {"status": status_value, "agent": agent}}
        result = _status(board_dir, schedules=schedules, agents=archived)
        return result["triggers"][0]["wiring"]

    assert (
        _status(board_dir)["triggers"][0]["wiring"]
        == "dead: heartbeat not in Paseo schedules"
    )
    assert wiring("active") == "live"
    assert wiring("paused") == "dead: heartbeat paused"
    assert wiring("active", agent="orch-0") == "dead: heartbeat wakes an archived agent"


def test_a_trigger_with_both_mr_and_heartbeat_warns(board_dir):
    _edit(
        board_dir,
        triggers=[
            {"id": "x", "status": "open", "mr": f"{VER}/20", "heartbeat": "87c8b3a7"}
        ],
    )
    assert (
        "trigger x sets both mr and heartbeat; only mr is checked"
        in (_status(board_dir)["warnings"])
    )


def test_an_item_with_an_unknown_status_warns_instead_of_vanishing(board_dir):
    _edit(
        board_dir,
        questions=[{"label": "R4", "ask": "x"}],
        triggers=[{"id": "t", "status": "pending"}],
    )
    warnings = _status(board_dir)["warnings"]
    assert (
        "question R4 has status '(none)', not one of open, answered, dismissed"
        in warnings
    )
    assert (
        "trigger t has status 'pending', not one of open, fired, dismissed" in warnings
    )


def test_a_merged_mr_still_in_mrs_warns(board_dir):
    result = _status(board_dir, mrs={f"{WIDGETS}/10": _mr(state="merged")})
    assert "widgets!10 is merged but still in mrs" in result["warnings"]


def test_an_unwired_trigger_is_dead(board_dir):
    _edit(board_dir, triggers=[{"id": "x", "status": "open", "when": "something"}])
    assert (
        _status(board_dir)["triggers"][0]["wiring"]
        == "dead: neither mr nor heartbeat set"
    )


def test_an_open_trigger_on_a_merged_mr_is_drift_even_when_done(board_dir):
    _edit(board_dir, done=["dev-mr-20"])
    result = _status(board_dir, mrs={f"{VER}/20": _mr(state="merged")})
    assert "trigger ver-20-merge is open but ver!20 is merged" in result["warnings"]


# --- workers


def test_workers_are_filtered_by_board_label_and_sorted_live_first(board_dir):
    agents = [
        _agent("aaaa0001", "dev: old", archived=True),
        _agent("aaaa0002", "dev: new"),
        {
            "id": "other",
            "name": "elsewhere",
            "labels": {"orchestrator.board": "another"},
        },
    ]
    assert [w["id"] for w in _status(board_dir, agents=agents)["workers"]] == [
        "aaaa0002",
        "aaaa0001",
    ]


def test_a_recorded_worktree_shows_its_branch_and_head(board_dir):
    _edit(board_dir, workers=[{"id": "aaaa0001", "worktree": "/repo/wt-x"}])
    heads = {"/repo/wt-x": {"branch": "feature/x", "head": "abc123def"}}
    result = _status(board_dir, agents=[_agent("aaaa0001", "dev: x")], heads=heads)
    worker = result["workers"][0]
    assert (worker["worktree"], worker["branch"], worker["head"]) == (
        "/repo/wt-x",
        "feature/x",
        "abc123def",
    )


def test_a_tab_without_a_record_gets_no_worktree_but_the_owner_keeps_its_cwd(board_dir):
    agents = [
        _agent("orch-1", "Orchestrator: demo", role="orchestrator"),
        _agent("aaaa0002", "dev"),
    ]
    found = {
        w["id"]: w["worktree"] for w in _status(board_dir, agents=agents)["workers"]
    }
    assert found == {"orch-1": "/shared", "aaaa0002": ""}


def test_a_detached_head_is_labelled(board_dir):
    _edit(board_dir, workers=[{"id": "aaaa0001", "worktree": "/wt"}])
    heads = {"/wt": {"branch": "", "head": "abc123def"}}
    result = _status(board_dir, agents=[_agent("aaaa0001", "dev")], heads=heads)
    assert "(detached)@abc123def" in status.render_text(result)


def _stream_warnings(result):
    return [w for w in result["warnings"] if w.startswith("stream ")]


def test_a_stream_with_a_live_worker_is_not_orphaned(board_dir):
    agents = [
        _agent("aaaa0001", "dev: old", stream="dev-mr-20", archived=True),
        _agent("aaaa0002", "dev: new", stream="dev-mr-20"),
    ]
    assert not _stream_warnings(_status(board_dir, agents=agents))


def test_a_stream_whose_workers_are_all_archived_warns_unless_done(board_dir):
    agents = [
        _agent("aaaa0001", "dev", stream="dev-mr-30", archived=True),
        _agent("aaaa0002", "dev", stream="dev-mr-99", archived=True),
    ]
    _edit(board_dir, done=["dev-mr-30"])
    assert _stream_warnings(_status(board_dir, agents=agents)) == [
        "stream dev-mr-99 has no live worker and is not in done"
    ]


def test_an_unlabelled_archived_or_missing_owner_warns(board_dir):
    unlabelled = [{"id": "orch-1", "archivedAt": "2026-12-08", "labels": {}}]
    assert (
        "the board owner orch-1 is archived"
        in (_status(board_dir, agents=unlabelled)["warnings"])
    )
    assert (
        "the board owner orch-1 is not a Paseo agent" in _status(board_dir)["warnings"]
    )


def test_a_recorded_worktree_that_is_not_a_checkout_warns(board_dir):
    _edit(board_dir, workers=[{"id": "aaaa0001", "worktree": "/gone"}])
    result = _status(board_dir, agents=[_agent("aaaa0001", "dev")])
    assert (
        "worker aaaa0001's worktree /gone is not a git checkout" in result["warnings"]
    )


def test_an_archived_board_owner_warns(board_dir):
    agents = [_agent("orch-1", "Orchestrator", role="orchestrator", archived=True)]
    assert (
        "the board owner orch-1 is archived"
        in _status(board_dir, agents=agents)["warnings"]
    )


def test_a_recorded_worker_paseo_does_not_know_warns(board_dir):
    _edit(board_dir, workers=[{"id": "deadbeef-gone", "worktree": "/wt"}])
    assert (
        "board.json lists worker deadbeef, which is not a Paseo agent on this board"
        in (_status(board_dir)["warnings"])
    )


def test_archived_workers_are_hidden_unless_asked_for(board_dir):
    agents = [
        _agent("aaaa0001", "dev: old", archived=True),
        _agent("aaaa0002", "dev: new"),
    ]
    result = _status(board_dir, agents=agents)
    assert "Workers (1, 1 archived hidden (--archived))" in status.render_text(result)
    assert "Workers (2)" in status.render_text(result, show_archived=True)


def test_git_head_reads_branch_and_head():
    replies = {"rev-parse": (0, "abc123def\n"), "symbolic-ref": (0, "main\n")}
    assert status.git_head("/x", lambda argv: replies[argv[3]]) == {
        "branch": "main",
        "head": "abc123def",
    }
    assert status.git_head("/x", lambda argv: (128, "")) is None


# --- GitLab


class _FakeGitLab:  # pylint: disable=too-few-public-methods
    """Serves canned API responses by URL suffix; records every request.

    Discussion pages return a real HTTPMessage with a lowercase `x-next-page`
    header, as some proxies send it.
    """

    def __init__(self, fail: object = None, mr: object = None):
        self.fail = fail
        self.mr = mr
        self.requests: list = []

    def __call__(self, url: str, headers: dict):
        self.requests.append((url, headers))
        if self.fail:
            raise self.fail
        if url.endswith("/approvals"):
            return {
                "approvals_required": 2,
                "approvals_left": 1,
                "approved_by": [{"user": {"username": "a"}}],
            }, {}
        if "/discussions" in url:
            page = url.rsplit("page=", 1)[1]
            response_headers = email.message.Message()
            response_headers["x-next-page"] = "2" if page == "1" else ""
            return [
                {"notes": [{"resolvable": True, "resolved": page == "2"}]}
            ], response_headers
        if self.mr is not None:
            return self.mr, {}
        return {
            "title": "Draft: Fix",
            "draft": True,
            "state": "opened",
            "head_pipeline": {"status": "failed"},
            "has_conflicts": True,
            "labels": ["formal"],
        }, {}


def test_fetch_mr_reads_every_field_and_follows_lowercase_paging(monkeypatch):
    monkeypatch.setenv("GITLAB_TOKEN", "secret")
    monkeypatch.setenv("GITLAB_HOST", "gitlab.example.com")
    monkeypatch.delenv("GITLAB_URL", raising=False)
    fake = _FakeGitLab()
    result = status.fetch_mrs([f"{WIDGETS}/10"], fetch_json=fake)[f"{WIDGETS}/10"]
    assert result["draft"] and result["conflicts"]
    assert (
        result["pipeline"],
        result["unresolved_threads"],
        result["approved_by"],
    ) == (
        "failed",
        1,
        ["a"],
    )
    assert len([u for u, _ in fake.requests if "/discussions" in u]) == 2
    assert (
        fake.requests[0][0]
        == "https://gitlab.example.com/api/v4/projects/group%2Fwidgets/merge_requests/10"
    )
    assert all(h == {"PRIVATE-TOKEN": "secret"} for _, h in fake.requests)


@pytest.mark.parametrize(
    ("gitlab_url", "gitlab_host", "url", "sent"),
    [
        (None, "gitlab.example.com", f"{WIDGETS}/10", True),
        (None, "", f"{WIDGETS}/10", False),
        (None, "other.example.com", f"{WIDGETS}/10", False),
        (
            None,
            "gitlab.example.com",
            "http://gitlab.example.com/g/p/-/merge_requests/5",
            False,
        ),
        ("https://gitlab.example.com", "", f"{WIDGETS}/10", True),
    ],
)
def test_the_token_goes_only_to_a_configured_host_over_https(
    monkeypatch, gitlab_url, gitlab_host, url, sent
):
    monkeypatch.setenv("GITLAB_TOKEN", "secret")
    monkeypatch.setenv("GITLAB_HOST", gitlab_host)
    if gitlab_url:
        monkeypatch.setenv("GITLAB_URL", gitlab_url)
    else:
        monkeypatch.delenv("GITLAB_URL", raising=False)
    fake = _FakeGitLab()
    status.fetch_mrs([url], fetch_json=fake)
    assert all(("PRIVATE-TOKEN" in h) is sent for _, h in fake.requests)


def test_gitlab_url_overrides_the_api_origin(monkeypatch):
    monkeypatch.setenv("GITLAB_URL", "https://api.example.org/")
    fake = _FakeGitLab()
    status.fetch_mrs([f"{WIDGETS}/10"], fetch_json=fake)
    assert fake.requests[0][0].startswith("https://api.example.org/api/v4/")


@pytest.mark.parametrize(
    ("fake", "error"),
    [
        (
            _FakeGitLab(
                fail=urllib.error.HTTPError("u", 500, "Server Error", {}, None)
            ),  # type: ignore[arg-type]
            "HTTP 500 Server Error",
        ),
        (_FakeGitLab(fail=http.client.IncompleteRead(b"")), "IncompleteRead"),
        (_FakeGitLab(mr=["not", "a", "dict"]), "unexpected response"),
        (
            _FakeGitLab(mr={"head_pipeline": "running", "title": None}),
            "unexpected field",
        ),
    ],
)
def test_an_api_failure_is_a_per_mr_error_not_a_crash(board_dir, fake, error):
    result = status.fetch_mr(f"{WIDGETS}/10", "", None, fake)
    assert error in result["error"]
    text = status.render_text(_status(board_dir, mrs={f"{WIDGETS}/10": result}))
    assert "ERROR" in text and f"{WIDGETS}/10" in text


# --- Paseo stores


def test_load_watches_reads_paseo_watch_store_and_skips_odd_shapes(tmp_path):
    entries = [
        {"url": f"{VER}/20/diffs", "watchers": [{"agentId": "orch-1"}, "bare-string"]},
        "not a dict",
    ]
    (tmp_path / "change-request-watches.json").write_text(
        json.dumps(entries), encoding="utf-8"
    )
    assert status.load_watches(tmp_path) == {f"{VER}/20": ["orch-1"]}
    assert not status.load_watches(tmp_path / "absent")


def test_load_schedules_reads_the_woken_agent_and_skips_non_objects(tmp_path):
    (tmp_path / "schedules").mkdir()
    heartbeat = {
        "id": "87c8b3a7",
        "status": "active",
        "target": {"type": "agent", "agentId": "o"},
    }
    (tmp_path / "schedules/a.json").write_text(json.dumps(heartbeat))
    (tmp_path / "schedules/b.json").write_text("[1, 2]")
    assert status.load_schedules(tmp_path) == {
        "87c8b3a7": {"status": "active", "agent": "o"}
    }


def test_a_paseo_timeout_is_reported_as_one():
    agents, error = status.list_agents(lambda argv: (124, "timed out after 15s"))
    assert (agents, error) == (None, "paseo ls: timed out after 15s")


# --- output and entry point


def test_text_output_has_every_section_in_order(board_dir):
    text = status.render_text(_status(board_dir))
    headings = [
        line.split(" (")[0]
        for line in text.splitlines()
        if not line.startswith((" ", "=="))
    ]
    assert headings == ["Waiting on you", "MRs", "Triggers", "Workers", "Drift"]


def test_no_resolvable_board_lists_boards_and_exits_2(board_dir, monkeypatch, capsys):
    monkeypatch.setenv("PASEO_AGENT_ID", "nobody")
    assert status.main(["--root", str(board_dir.parent)]) == 2
    assert "demo-board" in capsys.readouterr().err


def test_all_with_no_boards_says_so(tmp_path, capsys):
    assert status.main(["--all", "--root", str(tmp_path)]) == 2
    assert f"no boards under {tmp_path}" in capsys.readouterr().err


def test_a_legacy_board_resolves_for_its_owner(tmp_path, monkeypatch):
    legacy = tmp_path / "old-board"
    legacy.mkdir()
    (legacy / "board.md").write_text("owner: orch-9\ngoal: g\n", encoding="utf-8")
    monkeypatch.setenv("PASEO_AGENT_ID", "orch-9")
    boards, _ = status.resolve_boards(
        status.argparse.Namespace(all=False, board=None), tmp_path
    )
    assert [(b.slug, b.owner) for b in boards] == [("old-board", "orch-9")]
    assert "markdown board" in boards[0].error


def test_every_board_the_agent_owns_is_shown(board_dir, monkeypatch):
    second = board_dir.parent / "second-board"
    second.mkdir()
    _save(second, {"owner": "orch-1"})
    monkeypatch.setenv("PASEO_AGENT_ID", "orch-1")
    boards, _ = status.resolve_boards(
        status.argparse.Namespace(all=False, board=None), board_dir.parent
    )
    assert [b.slug for b in boards] == ["demo-board", "second-board"]


def test_board_resolves_from_paseo_agent_id(board_dir, monkeypatch):
    monkeypatch.setenv("PASEO_AGENT_ID", "orch-1")
    args = status.argparse.Namespace(all=False, board=None)
    boards, _ = status.resolve_boards(args, board_dir.parent)
    assert [b.slug for b in boards] == ["demo-board"]


# --- Markdown output


def test_markdown_cells_escape_pipes_and_stars_and_flatten_newlines():
    assert status.md_cell("a | b *c*\nnext\tline") == "a \\| b \\*c\\* next line"
    assert status.md_cell("") == "-"
    assert status.md_cell(None) == "-"
    assert status.md_cell(3) == "3"


def test_markdown_has_a_heading_and_every_section_in_order(board_dir):
    md = status.render_markdown(_status(board_dir))
    lines = md.splitlines()
    assert lines[0] == "## demo-board (owner orch-1): Land the demo."
    headings = [line for line in lines if line.startswith("### ")]
    assert headings == [
        "### Waiting on you",
        "### Merge requests",
        "### Triggers",
        "### Workers",
        "### Drift",
    ]
    assert "| Label | Age | Question | Recommendation | Blocks |" in lines
    assert "| R9 | 0d | Keep the summary? | - | - |" in lines
    assert "| R11 | 2d | Post the description? | yes | !10 leaving Draft |" in lines
    assert "| Id | When | Wiring |" in lines


def test_markdown_tables_keep_full_text_and_escape_it(board_dir):
    long_ask = "Pick one | the other *now*\n" + "word " * 40
    data = _board_data()
    data["questions"][0]["ask"] = long_ask
    _save(board_dir, data)
    md = status.render_markdown(_status(board_dir))
    row = next(line for line in md.splitlines() if line.startswith("| R11 |"))
    assert "Pick one \\| the other \\*now\\* " + " ".join(["word"] * 40) in row
    assert "…" not in md
    # Every table row keeps its column count: only escaped pipes are inside cells.
    assert row.replace("\\|", "").count("|") == 6


def test_markdown_mr_rows_link_the_mr_and_show_errors(board_dir):
    url = f"{WIDGETS}/10"
    mrs = {
        url: _mr(
            url=url,
            title="Draft: Fix *it*",
            draft=True,
            labels=["a::b", "formal"],
            approved_by=["x"],
            conflicts=True,
        ),
        f"{VER}/20": {"url": f"{VER}/20", "error": "HTTP 500 Server Error"},
    }
    lines = status.render_markdown(_status(board_dir, mrs=mrs)).splitlines()
    assert "| MR | Title | Draft | Pipeline | Threads | Approvals | Labels |" in lines
    assert (
        f"| [widgets!10]({url}) | Fix \\*it\\* (conflicts) | Draft | success | 0 | 1/1 "
        "| a::b, formal |"
    ) in lines
    assert (
        f"| [ver!20]({VER}/20) | ERROR: HTTP 500 Server Error | - | - | - | - | - |"
        in lines
    )


def test_markdown_workers_hide_archived_and_drift_is_a_bullet_list(board_dir):
    agents = [
        _agent("aaaa0001-x", "dev: live"),
        _agent("aaaa0002-x", "dev: gone", archived=True, stream="dev-gone"),
    ]
    md = status.render_markdown(_status(board_dir, agents=agents))
    lines = md.splitlines()
    assert "| Id | Status | Role | Title | Branch |" in lines
    assert "| aaaa0001 | idle | worker | dev: live | - |" in lines
    assert not any(line.startswith("| aaaa0002") for line in lines)
    assert "1 archived worker(s) hidden (`--archived` to list them)." in lines
    drift = lines[lines.index("### Drift") + 2 :]
    assert drift and all(line.startswith("- ") for line in drift)
    shown = status.render_markdown(
        _status(board_dir, agents=agents), show_archived=True
    )
    assert "| aaaa0002 | archived | worker | dev: gone | - |" in shown.splitlines()


def test_markdown_empty_sections_print_none(board_dir):
    _save(board_dir, {"owner": "orch-1", "goal": "g", "mrs": []})
    md = status.render_markdown(_status(board_dir))
    assert md.splitlines()[0] == "## demo-board (owner orch-1): g"
    _save(board_dir, {"owner": "orch-1", "mrs": []})
    md = status.render_markdown(_status(board_dir))
    assert md.splitlines()[0] == "## demo-board (owner orch-1)"
    sections = md.split("### ")[1:]
    assert [s.split("\n", 1)[0] for s in sections[:-1]] == [
        "Waiting on you",
        "Merge requests",
        "Triggers",
        "Workers",
    ]
    for section in sections[:-1]:
        assert section.strip().splitlines()[-1] == "(none)", section


@pytest.fixture
def offline(monkeypatch):
    """Stub gather_world so main() reaches no GitLab, paseo or git."""
    monkeypatch.setattr(status, "gather_world", lambda boards: _world())


@pytest.mark.usefixtures("offline")
def test_main_markdown_flag_prints_markdown_and_excludes_json(board_dir, capsys):
    root = ["--root", str(board_dir.parent), "--board", "demo-board"]
    assert status.main(root + ["--markdown"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("## demo-board (owner orch-1)")
    with pytest.raises(SystemExit):
        status.main(root + ["--markdown", "--json"])


@pytest.mark.usefixtures("offline")
def test_default_text_and_json_output_are_unchanged_by_markdown(board_dir, capsys):
    root = ["--root", str(board_dir.parent), "--board", "demo-board"]
    status.main(root)
    text = capsys.readouterr().out
    assert text.startswith("== demo-board  owner orch-1") and "|" not in text
    status.main(root + ["--json"])
    assert json.loads(capsys.readouterr().out)["board"] == "demo-board"
