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

`main()` records `started` (the current time) before it reads the hook input. On a
main-agent `Stop` that would notify, `goal_continues()`:

1. Reads the last `TRANSCRIPT_TAIL_BYTES` (32 MB) of the transcript. A goal is active if
   the latest main-chain `goal_status` there has `met: false` and no `failed` (sentinel or
   "not met"). No status, or a latest status that is met or failed, notifies at once.
2. This stop's verdict is the first main-chain, non-sentinel `goal_status` whose
   `timestamp` is later than `started`. If the tail already holds it, it decides at once.
3. Otherwise it polls every `GOAL_VERDICT_POLL_SEC` (0.5 s) for up to
   `GOAL_VERDICT_TIMEOUT_SEC` (60 s), each time reading only what was appended after the
   last complete line it has seen. A "not met" verdict skips the notification and logs
   `skip goal_continuation`. Met, failed or no verdict in time notifies as before.
4. Lines without a trailing newline are still being written and wait for the next poll;
   lines that fail to parse are skipped. A status without a timestamp that parses with an
   offset (ISO 8601, `Z` or `+hh:mm`) is never a verdict. A missing or unreadable
   transcript notifies.

The check runs after the `--dry-run` output and before the dedup claim and the summarizer,
so a skipped stop makes no summarizer or Gotify call and dry runs never wait. The hook is
`async: true`, so the wait does not hold up Claude.

### Why the timestamp separates this stop's verdict from the previous one

- The previous verdict is written before Claude's continuation request. That request
  produces this stop's reply, and the hook starts after the reply. So the previous verdict
  is older than `started`.
- The new verdict needs an evaluator model call after the reply; in local transcripts it
  came 2 to 13 s after the reply (minimum seen 2.07 s). So it is newer than `started`.
- `timestamp` is the time Claude Code created the entry, not when it wrote it to the
  file, so it holds even when the file lags behind. Late-written older entries that show
  up while polling fail the time test and are ignored.

### Earlier design and the failure that replaced it

The first version anchored on the last main-chain `assistant` entry in the file and took
the first verdict after it. Claude Code writes the transcript some time after it creates
the entries, so when the hook read the file, the stop's own reply could still be missing.
Seen live (times UTC), for a goal that gave up after two stops:

- 15:16:24.220 reply 1; 15:16:26.788 verdict "not met"
- 15:16:33.980 reply 2; the hook started about 15:16:34 and logged `skip goal_continuation`
- 15:16:36.734 verdict `failed: true`

Reply 2 was not in the file yet, so the hook anchored on reply 1, took its "not met"
verdict as its own and skipped. The goal's real end was never notified. Replaying the
local transcripts (42 judged stops) with the reply held back from the first read, the
old design got both "gave up" stops wrong; the timestamp version got all 42 right, with
or without the reply in the file.

### Known costs

- If clearing a goal by hand writes no status, the last one is still "not met", so each
  later stop in that session waits the full 60 s before it notifies, until a new goal
  ends or the status falls out of the tail.
- A verdict older than `started` is ignored. If the hook process started more than about
  2 s after the reply (in the live case above it started within about 1 s), it would miss
  its verdict and take the next stop's verdict, or notify after 60 s if none comes. A
  met or failed next verdict then gives a second notification for the same end.
- Older Claude Code versions without `timestamp` on entries never produce a verdict; every
  stop under a goal then waits 60 s and notifies.
