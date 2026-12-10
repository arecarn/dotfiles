# Orchestrating in Paseo

Requires Paseo's agent tools (the `paseo` MCP server: `create_agent`,
`send_agent_prompt`, `subscribe_change_request`, `create_heartbeat`, …). Works
with any provider Paseo runs. Everything in `SKILL.md` still applies; this file
adds workers, the board, and handoff on top.

## Roles

- **Orchestrator**: you. An ordinary Paseo agent the user started, scoped to one
  goal. Your agent id is `PASEO_AGENT_ID`.
- **Worker**: a Paseo agent you start with `create_agent` (`notifyOnFinish:
  true`) for work that deserves its own session: changes to a repo, anything
  long-running, anything the user may want to watch or steer. Paseo records you
  as its parent in the `paseo.parent-agent-id` label. Pass its `title` and
  `labels` per Naming, and your own `workspaceId` per Workers are tabs. A worker
  that changes a repo makes its own plain git worktree (`git worktree add`)
  under `<repo>/.claude/worktrees/<branch-slug>`, outside
  `~/.paseo/worktrees/`, works there, and removes it with `git worktree remove`
  when its branch merges.
- **Sub-agent**: your harness's in-session helper, for throwaway investigation
  and fact-finding where only the result matters. If your harness has none, use
  a short-lived worker.
- **User**: talks to orchestrators in chat. The user never runs board commands;
  you do all reading and writing of the board for them.

### Naming

Name every agent on a board so one campaign's agents filter as a set by their
`orchestrator.board` label. Every board has a `letter` (see Announce each new
question) and a slug, `<repo or program>-<goal>` in kebab-case
(`widget-api-mrs`).

- **Orchestrator title**: `Orchestrator: <goal>`, e.g.
  `Orchestrator: widget API MRs`. Give your workspace the same title.
- **Worker title**: `<kind>: <MR or ticket> <short subject>`, kind one of
  `dev`, `review`, `triage`, `release`, at most 60 characters (Paseo's limit),
  e.g. `dev: !42 PROJ-123 Retry backoff`. Put the ref first: titles
  truncate.
- **Labels**: `orchestrator.board=<slug>` and
  `orchestrator.role=orchestrator|worker` on every agent;
  `orchestrator.stream=<kind>-<ref>` on workers (`dev-mr-159`). Keep Paseo's
  `paseo.parent-agent-id`.

The letter lives only in the board's question labels (`I5`, `I24`), never in
an agent or workspace title; the `orchestrator.board` label ties agents to
their board. Set names at `create_agent` (`title`, `labels`); for a session
you adopt, set them with `update_agent` (`name`, `labels`).

**Workers are tabs.** Paseo's sidebar lists workspaces by their own title, and
every workspace is a top-level entry, so a workspace per worker is sidebar
noise. Start every worker with `create_agent` passing your own `workspaceId`,
so it shows only as a tab inside your sidebar entry; workers never get a
workspace of their own (`create_workspace`). Retitle your own workspace, and
any you adopt, with `rename_workspace`. The `orchestrator.*` agent labels are
for filtering with `paseo ls --json` and never appear in the UI; the coloured
labels the sidebar shows are a separate workspace-label feature, which the
user curates and the agent tools cannot set.

## The board

The board is the durable record of everything waiting on someone. It lives at
`~/.local/share/orchestrator-board/<slug>/` (the board slug, see Naming), keyed
by goal so it outlives any one session:

| File | Holds |
| --- | --- |
| `board.json` | The board's state: owner, questions, triggers, workers, MRs (schema below). `orchestrator-status` reads it. |
| `standing-orders.md` | Answers that apply again, one line each. |
| `handoff.md` | The living handoff (see below). Prose for the next session; nothing parses it. |

`board.json` is one JSON object. Write it whole (read, change, write back),
keep it valid JSON, and record facts in its fields rather than in prose:

```json
{
  "owner": "<agent id>",
  "goal": "<the goal in one line>",
  "letter": "R",
  "next_q": 3,
  "mrs": ["https://gitlab.example.com/group/widgets/-/merge_requests/42"],
  "done": ["dev-mr-41"],
  "questions": [
    {
      "label": "R2",
      "status": "open",
      "ask": "<the question, one line>",
      "options": ["<option 1>", "<option 2>"],
      "recommendation": "<your recommended answer>",
      "blocks": "<the work this parks>",
      "created": "YYYY-MM-DD",
      "answer": null
    }
  ],
  "triggers": [
    {
      "id": "widgets-42-merge",
      "status": "open",
      "when": "<the condition>",
      "mr": "<MR URL, for a subscribe_change_request trigger>",
      "heartbeat": "<heartbeat id, for any other trigger>",
      "then": "<what you do when it fires>",
      "blocks": "<the work this parks>"
    }
  ],
  "workers": [
    {"id": "<agent id>", "worktree": "~/repo/.claude/worktrees/<branch-slug>"}
  ]
}
```

- `status` is `open`, `answered` or `dismissed` for a question, and `open`,
  `fired` or `dismissed` for a trigger. Keep closed items as history.
- A trigger sets exactly one of `mr` and `heartbeat`.
- `mrs` lists every open MR the campaign owns, as full URLs. Add an MR when
  the campaign opens it; drop it when it merges or closes.
- `workers` records each worker's worktree when you dispatch it, so the
  status can show its branch; a tab worker's Paseo cwd is yours, not its own.
- `done` lists `orchestrator.stream` labels that are finished, so their
  archived workers are not reported as orphaned.

### Rules

- **Single writer.** Only the `owner` in `board.json` writes to its board. Workers
  never touch it.
- **Workers ask by ending their turn** with a ❓ question and ➡️
  recommendation. Answer it yourself from what is settled (the opening
  grilling, earlier answers, `standing-orders.md`, a sub-agent lookup). Post it
  to the board only when the decision is genuinely the user's.
- **Park, don't stop.** An open item parks only the work in its `blocks`. Keep
  working every other branch; go idle only when every remaining branch is
  parked.
- **Wire every trigger** at the moment you post it: `subscribe_change_request`
  for a merge request, `create_heartbeat` for anything else. A trigger with neither
  `mr` nor `heartbeat` is a stall waiting to happen.
- **Watch every MR the campaign opens.** Whoever opens a merge request
  subscribes to it at once with `subscribe_change_request` (the
  `watch-review` skill's Paseo path); put that instruction in every worker's
  dispatch prompt. A worker watches its own MR while it owns the work: CI,
  review threads, pushes. The orchestrator also watches any MR whose merge,
  approval or closure releases a trigger, and takes over the watch when a
  worker finishes or parks while the MR is still open. Keep the list of
  watched MRs in `handoff.md`, and re-subscribe to each after a restore (see
  After compaction).
- **Announce each new question** to the user in your reply, in the ❓/➡️
  format, labelled with the board's letter and a number: `R1`, `R2`. Take the
  letter from the goal (R for "release notes"), or the next letter no other board
  under `~/.local/share/orchestrator-board/` uses. Numbers count up for the
  board's life and never restart for a new topic (`next_q` in `board.json`
  survives compaction); a question asked again keeps its label. End every
  reply that has open questions with one line, `Open: R1, R2`. Accept any
  answer that names the question: `R2 yes`, `2 yes`, or "agree with all".
  When questions are open at the end of a turn, ask them with the harness's
  question tool (e.g. `AskUserQuestion`), recommended option first, so the
  user can answer by picking one rather than typing. Triggers stay silent
  until they fire.
- **Record answers.** When the user answers (in your chat, or relayed by
  another orchestrator), set the question's `answer` and `status: "answered"`,
  and resume the parked work. If the answer will apply again, add it to
  `standing-orders.md`, and suggest moving it into the user's skills or
  instructions when it looks permanent.

### `/orchestrator status`

Run `orchestrator-status --markdown` (add `--all` for every board,
`--archived` to list archived workers) and paste its output verbatim: the
Markdown tables render in chat, so do not reformat, trim or summarise them.
Then add one line naming what needs the user first. Plain `orchestrator-status`
prints the same status as compact terminal text, and `--json` as machine
output. The command reads the board, GitLab and Paseo; it never writes. It sends `GITLAB_TOKEN` only over
https and only to the host in `GITLAB_URL` or `GITLAB_HOST`. An MR on any
other host is fetched without the token.

A board from before `board.json` (a `board.md` with `q-*.md` and `t-*.md`
files) shows as one drift line. Its owner migrates it on next start: write
`board.json` from those files, then delete them.

### "What's open?"

When the user asks what is open, read every board under
`~/.local/share/orchestrator-board/` and list each open item, grouped by
board, with its owner and what it blocks. When the user answers an item on
another orchestrator's board, relay the answer to its owner with
`send_agent_prompt`; never write it yourself.

## Living handoff

`handoff.md` is kept current, not written at the end. Update it after every
dispatch, report, and answer. It holds:

- The state table from `SKILL.md`.
- Every worker: agent id, worktree, what it is doing or waiting on.
- Every running sub-agent and where its report will land.
- Every trigger and how it is wired.
- Every approval the user gave, quoted verbatim.
- Traps hit so far.

Board files are referenced by name, not copied.

## After compaction, and on start

Your context is summarized when it grows long, and a summary drops detail. On
start, every time you find your context compacted or summarized, and after
you were archived and restored:

1. Re-read `board.json`, `handoff.md` and `standing-orders.md`, or run
   `orchestrator-status` for the board with Paseo's live state beside it.
2. Reconcile against Paseo: each worker in `handoff.md` against its live status,
   each trigger against its subscription or heartbeat.
   Check each live worker's `paseo.parent-agent-id` label names you, and set it
   with `update_agent` where it does not; archiving the orchestrator clears it.
   Name yourself and any adopted session per Naming where they are not,
   and check each live worker's title and `orchestrator.*` labels against
   Naming, fixing any that drifted, and retitle any agent or orchestrator
   workspace that still carries a letter prefix (`I orch: …`, `I dev: …`).
   Check with `list_workspaces` that no worker has a workspace of its own,
   and migrate any that does (see Migrating a worker out of its own
   workspace).
   Re-create any subscription or heartbeat you cannot confirm is still live.
3. Sweep stale boards: delete any board whose owner is archived (`paseo ls -a
   --json`) and that has no open items and no live workers. Report any other
   archived owner to the user rather than deleting its board: an orchestrator
   archived by mistake can be restored with its id intact, and its
   `handoff.md` is the only record of its approvals.

## Handing off to a new session

Compaction keeps your agent id, so workers, subscriptions, and the board stay
attached. A handoff to a new session does not; the new orchestrator rebuilds
those links. When the user asks you to hand off:

1. Bring `handoff.md` fully up to date.
2. Start the successor with `create_agent`, named per Naming, prompting it to
   use this skill and read `handoff.md`.
3. The successor rewrites `owner` in `board.json` to its own id, then sends each
   live worker a short "your orchestrator is now `<id>`" prompt with
   `notifyOnFinish: true` so their reports route to it, relabels each worker
   with `update_agent` (`paseo.parent-agent-id` to its own id, Naming labels
   intact), and re-creates every trigger's subscription or heartbeat.
4. The old orchestrator stops writing to the board once the successor confirms
   ownership.

## Migrating a worker out of its own workspace

A worker started under the old rule has a workspace of its own. Move it into
yours:

1. Save everything not in git: the old worker, or you, saves uncommitted
   changes as a patch on the board (never commit to a branch the worker does
   not own, such as one it is only reviewing) and copies untracked status or
   draft files (`.orchestrator-status.md`, `.orchestrator-drafts/`) to the
   board. Record the branch and head SHA in `handoff.md`.
2. Archive the old worker agent.
3. `archive_workspace` on its workspace. This deletes the workspace directory;
   branch refs survive in the main repo. Check afterwards that the branch
   still exists at the recorded head SHA.
4. Start the successor as a tab in your workspace, with the same labels and
   a title per Naming, prompting it to recreate a plain git worktree on that
   branch (see Roles), restore the saved files, and read `handoff.md`.
5. Re-point every subscription the old worker owned to the successor.

Archive only a workspace that belongs to a worker and whose directory holds
no unsaved work; a workspace the user created, or an orchestrator's, stays.
