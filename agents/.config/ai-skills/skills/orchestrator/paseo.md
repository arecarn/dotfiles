# Orchestrating in Paseo

Requires Paseo's agent tools (the `paseo` MCP server: `create_agent`,
`send_agent_prompt`, `subscribe_change_request`, `create_heartbeat`, …). Works
with any provider Paseo runs. Everything in `SKILL.md` still applies; this file
adds workers, the board, and handoff on top.

## Roles

- **Orchestrator**: you. An ordinary Paseo agent the user started, scoped to one
  goal. Your agent id is `PASEO_AGENT_ID`.
- **Worker**: a Paseo agent you start with `create_agent` (`notifyOnFinish:
  true`) in its own worktree, for work that deserves its own session: changes
  to a repo, anything long-running, anything the user may want to watch or
  steer. Paseo records you as its parent in the `paseo.parent-agent-id` label.
- **Sub-agent**: your harness's in-session helper, for throwaway investigation
  and fact-finding where only the result matters. If your harness has none, use
  a short-lived worker.
- **User**: talks to orchestrators in chat. The user never runs board commands;
  you do all reading and writing of the board for them.

## The board

The board is the durable record of everything waiting on someone. It lives at
`~/.local/share/orchestrator-board/<goal-slug>/`, keyed by goal so it outlives
any one session:

| File | Holds |
| --- | --- |
| `board.md` | `owner: <agent id>`, the goal in one line, `letter:` (the board's question letter) and `next-q:` (the next question number). |
| `q-<slug>.md` | A **question**: a decision only the user can make. |
| `t-<slug>.md` | A **trigger**: an outside event (an MR merging, a pipeline finishing) and the work it releases. |
| `standing-orders.md` | Answers that apply again, one line each. |
| `handoff.md` | The living handoff (see below). |

An item file:

```markdown
---
kind: question            # question | trigger
status: open              # open | answered | fired | dismissed
orchestrator: <agent id>
blocks: <the work this parks>
created: YYYY-MM-DD
---
<question, with numbered options>

➡️ <your recommended answer>

## Answer
```

A trigger replaces the question body with `when: <condition>`,
`wired: <subscription or heartbeat id>`, and `then: <what you do when it fires>`.

### Rules

- **Single writer.** Only the owner in `board.md` writes to its board. Workers
  never touch it.
- **Workers ask by ending their turn** with a ❓ question and ➡️
  recommendation. Answer it yourself from what is settled (the opening
  grilling, earlier answers, `standing-orders.md`, a sub-agent lookup). Post it
  to the board only when the decision is genuinely the user's.
- **Park, don't stop.** An open item parks only the work in its `blocks:`. Keep
  working every other branch; go idle only when every remaining branch is
  parked.
- **Wire every trigger** at the moment you post it: `subscribe_change_request`
  for a merge request, `create_heartbeat` for anything else. A trigger with no
  `wired:` value is a stall waiting to happen.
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
  board's life and never restart for a new topic (`next-q:` in `board.md`
  survives compaction); a question asked again keeps its label. End every
  reply that has open questions with one line, `Open: R1, R2`. Accept any
  answer that names the question: `R2 yes`, `2 yes`, or "agree with all".
  When questions are open at the end of a turn, ask them with the harness's
  question tool (e.g. `AskUserQuestion`), recommended option first, so the
  user can answer by picking one rather than typing. Triggers stay silent
  until they fire.
- **Record answers.** When the user answers (in your chat, or relayed by
  another orchestrator), write it under `## Answer`, set `status: answered`,
  and resume the parked work. If the answer will apply again, add it to
  `standing-orders.md`, and suggest moving it into the user's skills or
  instructions when it looks permanent.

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

1. Re-read `board.md`, `handoff.md`, `standing-orders.md`, and every open item.
2. Reconcile against Paseo: each worker in `handoff.md` against its live status,
   each trigger against its subscription or heartbeat.
   Check each live worker's `paseo.parent-agent-id` label names you, and set it
   with `update_agent` where it does not; archiving the orchestrator clears it.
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
2. Start the successor with `create_agent`, prompting it to use this skill and
   read `handoff.md`.
3. The successor rewrites `owner:` in `board.md` to its own id, then sends each
   live worker a short "your orchestrator is now `<id>`" prompt with
   `notifyOnFinish: true` so their reports route to it, and re-creates every
   trigger's subscription or heartbeat.
4. The old orchestrator stops writing to the board once the successor confirms
   ownership.
