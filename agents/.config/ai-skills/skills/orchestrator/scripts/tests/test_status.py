"""Tests for orchestrator-status: board parsing, MR fetching, and drift checks.

Every test builds its board in a temporary directory and passes outside facts
(GitLab responses, Paseo agents, watches) in directly, so nothing here reaches
a network, a real board, or a real `paseo`.
"""

# Test names document each case, and the script ships beside its skill rather
# than as an installed package, so the import needs the path insert above it.
# pylint: disable=missing-function-docstring,wrong-import-position,redefined-outer-name

from __future__ import annotations

import datetime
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


def _write(path: Path, text: str) -> None:
    path.write_text(text.strip() + "\n", encoding="utf-8")


@pytest.fixture
def board_dir(tmp_path: Path) -> Path:
    board = tmp_path / "demo-board"
    board.mkdir()
    _write(
        board / "board.md",
        f"""
owner: orch-1
goal: Land the demo.
letter: R
next-q: 12
mrs:
  - {WIDGETS}/10
  - {VER}/20/diffs
""",
    )
    _write(
        board / "q-labelled.md",
        """
---
kind: question
status: open
label: R11
blocks: !10 leaving Draft
created: 2026-12-07
---
R11: Post the description?

➡️ yes

## Answer
""",
    )
    _write(
        board / "q-unlabelled.md",
        """
---
kind: question
status: open
blocks: nothing
created: 2026-12-09
---
R9: Keep the summary?

➡️ no
""",
    )
    _write(board / "q-done.md", "---\nkind: question\nstatus: answered\n---\nOld.\n")
    _write(
        board / "t-20-merge.md",
        f"""
---
kind: trigger
status: open
blocks: closing the ticket
---
when: ver !20 merges
wired: subscribe_change_request {VER}/20
then: close it
""",
    )
    _write(board / "t-old.md", "---\nkind: trigger\nstatus: fired\n---\nwhen: long ago\n")
    _write(board / "handoff.md", "!10 is Draft. Worker work-1-aaaa owns !20 (Draft).\n")
    return board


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


def _world(mrs: dict, agents=None, watches=None, worktrees=None) -> status.World:
    return status.World(
        mrs=mrs,
        agents=agents if agents is not None else [],
        agents_error="",
        watches=watches if watches is not None else {},
        schedules={},
        worktrees=worktrees if worktrees is not None else {},
        today=TODAY,
    )


def test_board_md_reads_scalars_and_the_mrs_list(board_dir):
    board = status.load_board(board_dir)
    assert board.owner == "orch-1"
    assert board.mrs == [f"{WIDGETS}/10", f"{VER}/20/diffs"]


def test_a_board_without_mrs_reports_none_and_warns(board_dir):
    _write(board_dir / "board.md", "owner: orch-1\ngoal: g\n")
    board = status.load_board(board_dir)
    assert board.mrs is None
    result = status.build_status(board, _world({}))
    assert "board.md has no mrs: list" in result["warnings"]
    assert result["mrs"] == []


def test_open_questions_carry_label_ask_recommendation_age_and_blocks(board_dir):
    result = status.build_status(status.load_board(board_dir), _world({}))
    assert [q["label"] for q in result["questions"]] == ["R9", "R11"]
    labelled = result["questions"][1]
    assert labelled == {
        "label": "R11",
        "file": "q-labelled.md",
        "ask": "Post the description?",
        "recommendation": "yes",
        "age_days": 2,
        "blocks": "!10 leaving Draft",
    }


def test_a_question_without_label_front_matter_is_derived_and_warned(board_dir):
    result = status.build_status(status.load_board(board_dir), _world({}))
    assert any("q-unlabelled has no label:" in w for w in result["warnings"])
    assert not any("q-labelled has no label" in w for w in result["warnings"])


def test_label_falls_back_to_the_file_slug():
    item = status.Item(Path("q-some-thing.md"), {}, "Plain question?\n")
    assert status.question_label(item) == ("some-thing", False)


def test_only_open_triggers_are_listed_with_their_mr(board_dir):
    board = status.load_board(board_dir)
    result = status.build_status(board, _world({}))
    assert [t["file"] for t in result["triggers"]] == ["t-20-merge.md"]
    assert result["triggers"][0]["mr"] == f"{VER}/20"


def test_trigger_wiring_is_live_only_with_an_unarchived_watcher(board_dir):
    board = status.load_board(board_dir)
    dead = status.build_status(board, _world({}))
    assert dead["triggers"][0]["wiring"] == "dead: no Paseo watch on the MR"

    watched = {f"{VER}/20": ["orch-1"]}
    live = status.build_status(board, _world({}, watches=watched))
    assert live["triggers"][0]["wiring"] == "live"

    archived = [{"id": "orch-1", "archivedAt": "2026-12-01", "labels": {}}]
    stale = status.build_status(board, _world({}, agents=archived, watches=watched))
    assert stale["triggers"][0]["wiring"] == "dead: every watcher is archived"


def test_an_unwired_trigger_is_dead():
    item = status.Item(Path("t-x.md"), {}, "when: something\n")
    fields = status.trigger_fields(item)
    assert status.wiring_state(fields, None, _world({}), set()) == "dead: no wired: value"


def test_an_open_trigger_on_a_merged_mr_is_drift(board_dir):
    mrs = {f"{VER}/20": _mr(state="merged")}
    result = status.build_status(status.load_board(board_dir), _world(mrs))
    assert "trigger t-20-merge is open but ver!20 is merged" in result["warnings"]


def test_an_mr_called_draft_that_is_ready_is_drift(board_dir):
    mrs = {f"{WIDGETS}/10": _mr(draft=False), f"{VER}/20": _mr(draft=True)}
    result = status.build_status(status.load_board(board_dir), _world(mrs))
    drift = [w for w in result["warnings"] if "called Draft" in w]
    assert drift == ["widgets!10 is called Draft in q-labelled, handoff.md but is not Draft"]


def _agent(agent_id, title, *, stream="", archived=False, created="2026-12-09"):
    labels = {"orchestrator.board": "demo-board", "orchestrator.role": "worker"}
    if stream:
        labels["orchestrator.stream"] = stream
    return {
        "id": agent_id,
        "name": title,
        "status": "idle",
        "cwd": "/shared",
        "createdAt": created,
        "archivedAt": "2026-12-09" if archived else None,
        "labels": labels,
    }


def _warnings_about_streams(result):
    return [w for w in result["warnings"] if "no live owner" in w]


def test_workers_are_filtered_by_board_label_and_sorted_live_first(board_dir):
    agents = [
        _agent("aaaa0001", "dev: old", archived=True),
        _agent("aaaa0002", "dev: new"),
        {"id": "other", "name": "elsewhere", "labels": {"orchestrator.board": "another"}},
    ]
    result = status.build_status(status.load_board(board_dir), _world({}, agents=agents))
    assert [w["id"] for w in result["workers"]] == ["aaaa0002", "aaaa0001"]


def test_an_archived_worker_superseded_in_its_stream_is_not_drift(board_dir):
    agents = [
        _agent(
            "aaaa0001", "R dev: !20 old", stream="dev-mr-20", archived=True, created="2026-12-01"
        ),
        _agent("aaaa0002", "dev: !20 new", stream="dev-mr-20", created="2026-12-09"),
    ]
    result = status.build_status(status.load_board(board_dir), _world({}, agents=agents))
    assert not _warnings_about_streams(result)


def test_an_archived_latest_agent_of_its_stream_is_drift(board_dir):
    agents = [
        _agent("aaaa0001", "dev: !30 old", stream="dev-mr-30", created="2026-12-01"),
        _agent(
            "aaaa0002", "dev: !30 new", stream="dev-mr-30", archived=True, created="2026-12-09"
        ),
    ]
    agents[0]["archivedAt"] = "2026-12-02"
    result = status.build_status(status.load_board(board_dir), _world({}, agents=agents))
    assert _warnings_about_streams(result) == [
        "stream dev-mr-30 has no live owner: worker aaaa0002 'dev: !30 new' is archived"
    ]


def test_a_live_worker_sharing_a_title_ref_owns_the_stream(board_dir):
    """A migration relabels successors (dev-widgets-cache -> dev-mr-512)."""
    agents = [
        _agent("aaaa0001", "R dev: !512 cache draft", stream="dev-widgets-cache", archived=True),
        _agent("aaaa0002", "dev: !512 cache", stream="dev-mr-512"),
        _agent("aaaa0003", "R dev: no ref here", archived=True),
    ]
    result = status.build_status(status.load_board(board_dir), _world({}, agents=agents))
    assert _warnings_about_streams(result) == [
        "a stream has no live owner: worker aaaa0003 'R dev: no ref here' is archived"
    ]


def _worktree(path, branch, head="abc123def"):
    return {"path": path, "branch": branch, "head": head, "remote": ""}


def test_a_tab_sharing_the_orchestrator_cwd_gets_no_branch(board_dir):
    worktrees = {"/shared": _worktree("/shared", "orchestrator-branch")}
    agents = [_agent("aaaa0001", "dev: a"), _agent("aaaa0002", "dev: b")]
    result = status.build_status(
        status.load_board(board_dir), _world({}, agents=agents, worktrees=worktrees)
    )
    assert [(w["branch"], w["worktree"]) for w in result["workers"]] == [("", ""), ("", "")]
    assert "-  -" in status.render_text(result)


def test_the_handoff_names_a_worker_worktree_by_its_own_segment(board_dir):
    _write(
        board_dir / "handoff.md",
        "tabs: aaaa0001 dev (.claude/worktrees/one, ok), aaaa0002 dev (.claude/worktrees/two)",
    )
    worktrees = {
        "/repo/.claude/worktrees/one": _worktree("/repo/.claude/worktrees/one", "b-one"),
        "/repo/.claude/worktrees/two": _worktree("/repo/.claude/worktrees/two", "b-two"),
    }
    agents = [_agent("aaaa0001", "dev: a"), _agent("aaaa0002", "dev: b")]
    result = status.build_status(
        status.load_board(board_dir), _world({}, agents=agents, worktrees=worktrees)
    )
    found = {w["id"]: (w["branch"], w["worktree_source"]) for w in result["workers"]}
    assert found == {"aaaa0001": ("b-one", "handoff"), "aaaa0002": ("b-two", "handoff")}


def test_a_stream_label_finds_the_mr_source_branch_worktree(board_dir):
    worktrees = {
        "/repo/wt-x": _worktree("/repo/wt-x", "feature/x"),
        "/repo/wt-y": _worktree("/repo/wt-y", "feature/y"),
    }
    mrs = {f"{WIDGETS}/10": _mr(source_branch="feature/y", project="group/widgets")}
    agents = [_agent("aaaa0001", "dev: !10", stream="dev-mr-10")]
    result = status.build_status(
        status.load_board(board_dir), _world(mrs, agents=agents, worktrees=worktrees)
    )
    worker = result["workers"][0]
    assert (worker["worktree"], worker["worktree_source"]) == ("/repo/wt-y", "stream")


def test_archived_workers_are_hidden_unless_asked_for(board_dir):
    agents = [_agent("aaaa0001", "dev: old", archived=True), _agent("aaaa0002", "dev: new")]
    result = status.build_status(status.load_board(board_dir), _world({}, agents=agents))
    hidden = status.hide_archived(result)
    assert [w["id"] for w in hidden["workers"]] == ["aaaa0002"]
    assert "Workers (1, 1 archived hidden (--archived))" in status.render_text(hidden)


def test_parse_worktree_list_reads_porcelain_output():
    porcelain = (
        "worktree /repo\nHEAD 0123456789abcdef\nbranch refs/heads/main\n\n"
        "worktree /repo/wt\nHEAD fedcba9876543210\ndetached\n"
    )
    assert status.parse_worktree_list(porcelain) == [
        {"path": "/repo", "head": "012345678", "branch": "main"},
        {"path": "/repo/wt", "head": "fedcba987", "branch": ""},
    ]


def test_an_archived_board_owner_is_its_own_warning(board_dir):
    agents = [
        {
            "id": "orch-1",
            "archivedAt": "2026-12-08",
            "labels": {"orchestrator.board": "demo-board", "orchestrator.role": "orchestrator"},
        }
    ]
    result = status.build_status(status.load_board(board_dir), _world({}, agents=agents))
    assert "the board owner orch-1 is archived" in result["warnings"]
    assert not _warnings_about_streams(result)


class _FakeGitLab:  # pylint: disable=too-few-public-methods
    """Serves canned API responses by URL suffix; records every request."""

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.requests: list = []

    def __call__(self, url: str, headers: dict):
        self.requests.append((url, headers))
        if self.fail:
            raise urllib.error.HTTPError(url, 500, "Server Error", {}, None)  # type: ignore[arg-type]
        if url.endswith("/approvals"):
            return {
                "approvals_required": 2,
                "approvals_left": 1,
                "approved_by": [{"user": {"username": "a"}}],
            }, {}
        if "/discussions" in url:
            page = url.rsplit("page=", 1)[1]
            notes = [{"resolvable": True, "resolved": page == "2"}]
            return [{"notes": notes}], {"X-Next-Page": "2" if page == "1" else ""}
        return {
            "title": "Draft: Fix",
            "draft": True,
            "state": "opened",
            "head_pipeline": {"status": "failed"},
            "has_conflicts": True,
            "labels": ["formal"],
        }, {}


def test_fetch_mr_reads_every_field_and_follows_discussion_pages(monkeypatch):
    monkeypatch.setenv("GITLAB_TOKEN", "secret")
    monkeypatch.delenv("GITLAB_URL", raising=False)
    fake = _FakeGitLab()
    result = status.fetch_mrs([f"{WIDGETS}/10"], fetch_json=fake)[f"{WIDGETS}/10"]
    assert result["draft"] and result["conflicts"]
    assert (result["pipeline"], result["unresolved_threads"], result["approved_by"]) == (
        "failed",
        1,
        ["a"],
    )
    assert (
        fake.requests[0][0]
        == "https://gitlab.example.com/api/v4/projects/group%2Fwidgets/merge_requests/10"
    )
    assert all(h == {"PRIVATE-TOKEN": "secret"} for _, h in fake.requests)


def test_gitlab_url_overrides_the_api_origin(monkeypatch):
    monkeypatch.setenv("GITLAB_URL", "https://api.example.org/")
    fake = _FakeGitLab()
    status.fetch_mrs([f"{WIDGETS}/10"], fetch_json=fake)
    assert fake.requests[0][0].startswith("https://api.example.org/api/v4/")


def test_an_api_failure_is_a_per_mr_error_not_a_crash(board_dir):
    result = status.fetch_mr(f"{WIDGETS}/10", "", None, _FakeGitLab(fail=True))
    assert result["error"] == "HTTP 500 Server Error"
    world = _world({f"{WIDGETS}/10": result})
    text = status.render_text(status.build_status(status.load_board(board_dir), world))
    assert "ERROR" in text and f"{WIDGETS}/10" in text


def test_text_output_has_every_section_in_order(board_dir):
    text = status.render_text(status.build_status(status.load_board(board_dir), _world({})))
    headings = [
        line.split(" (")[0] for line in text.splitlines() if not line.startswith((" ", "=="))
    ]
    assert headings == ["Waiting on you", "MRs", "Triggers", "Workers", "Drift"]


def test_load_watches_reads_paseo_watch_store(tmp_path):
    entries = [{"url": f"{VER}/20/diffs", "watchers": [{"agentId": "orch-1"}]}]
    (tmp_path / "change-request-watches.json").write_text(json.dumps(entries), encoding="utf-8")
    assert status.load_watches(tmp_path) == {f"{VER}/20": ["orch-1"]}
    assert not status.load_watches(tmp_path / "absent")


def test_no_resolvable_board_lists_boards_and_exits_2(board_dir, monkeypatch, capsys):
    monkeypatch.setenv("PASEO_AGENT_ID", "nobody")
    assert status.main(["--root", str(board_dir.parent)]) == 2
    assert "demo-board" in capsys.readouterr().err


def test_board_resolves_from_paseo_agent_id(board_dir, monkeypatch):
    monkeypatch.setenv("PASEO_AGENT_ID", "orch-1")
    args = status.argparse.Namespace(all=False, board=None)
    boards, _ = status.resolve_boards(args, board_dir.parent)
    assert [b.slug for b in boards] == ["demo-board"]


def _with_done(board_dir: Path, *entries: str) -> None:
    text = (board_dir / "board.md").read_text(encoding="utf-8")
    items = "".join(f"  - {e}\n" for e in entries)
    (board_dir / "board.md").write_text(text + "done:\n" + items, encoding="utf-8")


def test_done_entries_parse_with_notes_dropped(board_dir):
    _with_done(board_dir, "dev-mr-314  # merged 12-04", "!77", f"{VER}/20/diffs")
    board = status.load_board(board_dir)
    assert board.done == ["dev-mr-314", "!77", f"{VER}/20/diffs"]
    done = status.Done.from_entries(board.done)
    assert done.streams == {"dev-mr-314"}
    assert done.refs == {"!77", "!20"}


def test_a_board_without_done_has_an_empty_list(board_dir):
    assert not status.load_board(board_dir).done


def test_done_silences_an_orphaned_stream_by_label_or_ref(board_dir):
    agents = [
        _agent("aaaa0001", "R dev: knowledge update", stream="dev-knowledge", archived=True),
        _agent("aaaa0002", "R dev: !314 retry fix", stream="dev-mr-314", archived=True),
        _agent("aaaa0003", "R release: !77 manifests", stream="release-ids", archived=True),
        _agent("aaaa0004", "R dev: !99 still open", stream="dev-mr-99", archived=True),
    ]
    _with_done(board_dir, "dev-knowledge", "!314", "!77")
    result = status.build_status(status.load_board(board_dir), _world({}, agents=agents))
    assert _warnings_about_streams(result) == [
        "stream dev-mr-99 has no live owner: worker aaaa0004 'R dev: !99 still open' is archived"
    ]


def test_done_silences_the_called_draft_check_for_that_mr(board_dir):
    mrs = {f"{WIDGETS}/10": _mr(draft=False), f"{VER}/20": _mr(draft=True)}
    _with_done(board_dir, f"{WIDGETS}/10")
    result = status.build_status(status.load_board(board_dir), _world(mrs))
    assert not [w for w in result["warnings"] if "called Draft" in w]


def test_done_does_not_silence_an_open_trigger_on_a_merged_mr(board_dir):
    """Closing the trigger is still work, so that warning stays."""
    _with_done(board_dir, "!20")
    mrs = {f"{VER}/20": _mr(state="merged")}
    result = status.build_status(status.load_board(board_dir), _world(mrs))
    assert "trigger t-20-merge is open but ver!20 is merged" in result["warnings"]
