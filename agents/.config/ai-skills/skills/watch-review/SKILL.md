---
name: watch-review
description: Watch a GitLab merge request or GitHub pull request in the background, both its CI results and the feedback relevant to you, without spending model tokens on polling.
disable-model-invocation: true
---

# Watch Review

One request watches everything on a review: its CI results and the human
feedback on it. How depends on the harness:

- **In a Paseo agent** (the `subscribe_change_request` tool is available), call
  `subscribe_change_request` with the review URL. One subscription reports check
  failures and passes, comments, reviews, approvals, and closure, and the
  daemon keeps it alive across monitor expiries. Nothing else needs arming;
  stop it with `unsubscribe_change_request`.
- **Anywhere else**, run two watchers for the same review: the feedback poller
  below, and the [watch-ci](../watch-ci/SKILL.md) script on the review's head
  SHA. When the feedback poller (or a push of your own) reports that the head
  moved, re-arm the CI watch on the new SHA.

`/watch-ci` on its own still suits a branch with no review.

## Feedback poller

`watch_review.py` polls a review and prints one compact batch per poll of new
human feedback relevant to the authenticated user. Each item includes its local
time as an ISO date with a readable clock time, such as `2026-08-27 at 2:32 PM
PDT`. It prints a terminal event and exits when the review is merged or closed
without merge. **The polling is plain Python: it costs no model tokens and
prints nothing while nothing changes.**

Relevance comes from API relationships and exact `@name` syntax, never from a
model. If the authenticated user authored the review, all other people's
feedback counts; otherwise only exact mentions of them and replies to their own
comments do.

`--as-reviewer` widens that to every other person's feedback, and adds a line
whenever the head commit moves. Use it when the authenticated user is the
review's principal reviewer rather than a commenter: they own threads they never
posted in, and a push obliges them to re-check what they already signed off, so
the default filter hides the work instead of surfacing it.

### Run it in the background

Take the review URL from the argument, or infer it from the current branch's MR
or PR. `--interval` is seconds, default 120.

```bash
python3 ~/.config/ai-skills/skills/watch-review/watch_review.py <review-url> [--interval 120] [--as-reviewer] [--output-format text|jsonl] [--since <ISO time>]
```

A watcher treats feedback already on the review at startup as seen. `--since`
narrows that: feedback created at or after the given time is reported in the
first batch. Use it when restarting a watcher, so the gap between the old
watcher's last poll and the new one's start loses nothing. Pass the start time
of the watcher being replaced, in UTC (`date -u +%Y-%m-%dT%H:%M:%SZ` when
arming). Anything since then that was already surfaced is reported again;
that duplicate is the price of losing nothing.

| Harness | Binding |
|---|---|
| pi | The `monitor` tool, armed with no `maxEvents` and `wake: true`. Run the command with `--output-format jsonl`, which gives the line-oriented monitor one event per logical notification. Unlimited because feedback arrives more than once; `wake: true` starts a turn as soon as a feedback batch arrives so it can be surfaced immediately. |
| Claude Code | The `Monitor` tool on the default text command, with `timeout_ms: 1800000`, the 30-minute maximum (the default is 5). Note the UTC time at each arming. A monitor always expires on an open review, so when the expiry notice arrives, re-arm at once with the same arguments plus `--since` set to the expired monitor's arming time. Do not re-arm after a terminal event or after the user asked to stop. |
| anything else | Whatever runs a command detached and reports its output later. |

Authentication comes from `glab` and `gh`, so neither a token nor a host needs
passing. Self-hosted GitLab and GitHub Enterprise work from the URL's hostname.

#### Pi JSON Lines contract

`--output-format jsonl` emits exactly one compact JSON object per physical
stdout line. A feedback object has `type: "feedback"`, `count`, and an `events`
array. Every event carries its provider `id`, original `timestamp`, `author`,
unaltered `body`, and `url`. JSON escaping keeps multiline bodies on that one
physical line without discarding their newlines.

A terminal object has `type: "terminal"`, `state` (`merged` or `closed`),
`message`, and the review `url`. The process exits immediately after writing it.
The default `text` format remains the readable direct-CLI interface.

## Assess each batch

A CI result, from the subscription or from `watch.sh`, is classified and acted on
with watch-ci's status table: green, cancelled, failed, or infrastructure. On a
failure follow its "On failure" steps. Report it alongside any feedback in the
same batch.

When a feedback batch arrives, preserve each item's timestamp, author, original text, and
link, then assess the work it creates. Present the batch in this order:

1. State the most consequential classification and whether immediate action is
   needed.
2. For every item, assign exactly one classification: `blocking`, `action
   required`, `question`, `informational`, or `new commit`.
3. Give a concise rationale based on the feedback and a concrete next action.
   Use `None` when an informational item requires no action.

A `blocking` item says the review cannot proceed until something is resolved.
`action required` asks for a change or decision without explicitly blocking the
review. `question` asks for information. `informational` supplies context
without requesting work. `new commit` reports a moved head and requires the
principal reviewer to re-check affected conclusions.

Do not draft or post a reply unless the user asks. The watchers only read; they
never reply, resolve, approve, or merge.

A terminal event is one of:

```text
Review merged
<review-url>
```

```text
Review closed without merge
<review-url>
```

Surface a terminal event as printed; it needs no feedback assessment. A Paseo
subscription reports merge or closure the same way and then needs no further
updates, so unsubscribe. The
process exits after either event, which completes the harness monitor and
removes it from the active monitor count. For an open review, stop it manually
with pi's `monitor disarm <id>`, Claude Code's Monitor controls, or by killing
the process. There is no stop subcommand and no state on disk, so nothing needs
cleaning up and a new watcher re-baselines against whatever is already on the
review.
