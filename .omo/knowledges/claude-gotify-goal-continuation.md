# Claude Code Gotify: notifications from /goal continuation stops

## Symptom

With a Claude Code `/goal` active, Gotify gets a "Response finished: ..." message at every
interim stop, often several within a few minutes, although Claude keeps working.

## Cause

`/goal` is a session-scoped, prompt-based Stop hook. It runs in parallel with the
notifier's async `Stop` hook. When its model call judges the goal "not met", Claude
continues with a new turn. The Stop hook input carries nothing that says a goal is active
or that the turn will continue (`session_id`, `transcript_path`, `cwd`,
`permission_mode`, `hook_event_name`, `stop_hook_active`, `last_assistant_message`,
`background_tasks`, `session_crons`), so the notifier sent a message for each stop.

## How the transcript records goals (Claude Code 2.1.352)

Every goal event is a main-chain entry in the session transcript (`transcript_path`, JSONL):

```json
{"type":"attachment","attachment":{"type":"goal_status","met":false,"condition":"...","reason":"..."},"isSidechain":false,"timestamp":"..."}
```

| `attachment` fields | Meaning |
|---|---|
| `met: false, sentinel: true, condition` | Goal set or re-armed (after compaction or resume); not a verdict |
| `met: false, condition, reason` | Not met yet; Claude continues |
| `met: true, iterations, durationMs, tokens` | Goal met and cleared; real stop |
| `met: false, failed: true, iterations, ...` | Goal gave up (iteration cap); real stop |

Order around a "not met" stop: the last `assistant` entry (the final text), an
`attachment` of type `hook_success`, a `user` entry with the continuation prompt, the
`goal_status` verdict, then `system` `stop_hook_summary`. The verdict lands a few seconds
after Stop fires, since the evaluator is a model call; Claude's next turn starts several
seconds after that. Subagent entries have `"isSidechain": true` (newer versions keep them
in separate files). No transcript seen so far shows a `goal_status` entry for a goal
cleared by hand (`/goal clear`).

One goal turn can write tens of MB to the transcript, so a status can sit far back from
the stop that follows it.

## Fix in config/claude/plugins/gotify-notify/scripts/notify.py

On a main-agent `Stop` that would notify, `goal_continues()`:

1. Reads the last `TRANSCRIPT_TAIL_BYTES` (32 MB) of the transcript. If the tail has no
   `"goal_status"`, it notifies at once without parsing.
2. Finds the last main-chain `assistant` entry. A goal is active if the latest main-chain
   `goal_status` before it has `met: false` and no `failed` (sentinel or "not met").
3. If active, it remembers the file offset just past that entry and polls from there every
   `GOAL_VERDICT_POLL_SEC` (0.5 s) for up to `GOAL_VERDICT_TIMEOUT_SEC` (60 s) for the first
   non-sentinel `goal_status`. A "not met" verdict skips the notification and logs
   `skip goal_continuation`. Met, failed or no verdict in time notifies as before.
4. Lines without a trailing newline are still being written and wait for the next poll;
   lines that fail to parse are skipped. A missing or unreadable transcript notifies.

The check runs after the `--dry-run` output and before the dedup claim and the summarizer,
so a skipped stop makes no summarizer or Gotify call and dry runs never wait. The hook is
`async: true`, so the wait does not hold up Claude.

Known cost: if clearing a goal by hand writes no status, the last one is still "not met", so each
later stop in that session waits the full 60 s before it notifies, until a new goal ends
or the status falls out of the tail.
