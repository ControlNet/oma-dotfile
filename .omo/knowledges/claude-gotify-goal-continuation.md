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
`goal_status` verdict, then `system` `stop_hook_summary`. The `/goal` evaluator is a
synchronous Stop hook that makes a model call, so the verdict lands a few seconds after
Stop fires; Claude's next turn starts several seconds after that. Subagent entries have
`"isSidechain": true` (newer versions keep them in separate files). No transcript seen so
far shows a `goal_status` entry for a goal cleared by hand (`/goal clear`).

Every stop, with or without a goal, ends with a main-chain
`{"type":"system","subtype":"stop_hook_summary",...,"timestamp":...}` entry, written once
all synchronous Stop hooks have finished. So a stop's verdict comes before its summary: in
local history all 42 verdicts are followed directly by their stop's summary, and no stop
has a summary between its reply and its verdict. The notifier is an `async` Stop hook, so
the stop's summary may be written before or after the hook process starts.

One goal turn can write tens of MB to the transcript, so a status can sit far back from
the stop that follows it.

## Fix in config/claude/plugins/gotify-notify/scripts/notify.py

`main()` records `started` (the current time) before it reads the hook input. On a
main-agent `Stop` that would notify, `goal_continues()`:

1. Reads the last `TRANSCRIPT_TAIL_BYTES` (32 MB) of the transcript. With no
   `"goal_status"` in it at all, it notifies at once without parsing.
2. Collects the main-chain `goal_status` and `stop_hook_summary` entries in file order.
   The first one whose `timestamp` is later than `started` belongs to this stop and
   decides:
   - a "not met" verdict (`met: false`, no `failed`, no `sentinel`): skip the
     notification and log `skip goal_continuation`;
   - a met or failed verdict: notify;
   - a `stop_hook_summary` with no verdict before it: this stop had no goal verdict, for
     example after a goal was cleared by hand; notify;
   - a sentinel: a new goal was set after this stop; notify.

   The first read is checked this way too. A hook that starts reading late, when the file
   already holds this stop's "not met" and the next stop's met verdict, still skips.
3. If nothing after `started` is there yet, a goal is active if the latest status at or
   before `started` is a sentinel or "not met". "Latest" goes by timestamp; a status
   without a usable timestamp keeps its place in file order. No active goal notifies at
   once.
4. Otherwise it polls every `GOAL_VERDICT_POLL_SEC` (0.5 s) for up to
   `GOAL_VERDICT_TIMEOUT_SEC` (60 s). Each poll reads only the bytes appended since the
   last read. A last line without its newline is still being written: its bytes are kept
   in memory and completed by later reads, so they are read from the file once. The first
   entry after `started` decides as in step 2; nothing in time notifies.
5. Lines that fail to parse are skipped, including rows nested too deeply for `json`
   (`RecursionError`). A status without a timestamp that parses with an offset (ISO 8601,
   `Z` or `+hh:mm`) never decides. A missing or unreadable transcript, or a path the OS
   rejects (such as one with a NUL byte), notifies.

The check runs after the `--dry-run` output and before the dedup claim and the summarizer,
so a skipped stop makes no summarizer or Gotify call and dry runs never wait. The hook is
`async: true`, so the wait does not hold up Claude.

### Why the timestamp separates this stop's verdict from the previous one

- The previous verdict is written before Claude's continuation request. That request
  produces this stop's reply, and the hook starts after the reply. So the previous verdict
  is older than `started`.
- The new verdict needs an evaluator model call after the reply; in local transcripts it
  came 2 to 13 s after the reply (minimum seen 2.07 s). So it is newer than `started`.
- The previous stop's summary follows the previous verdict, so it is older than
  `started` too. This stop's summary follows its verdict, so on a judged stop it is newer.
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

Skipping interim stops is best effort:

- No active status visible in the 32 MB tail (for example a sentinel pushed out by a very
  long turn, or a status line not yet finished) notifies at once, so that interim stop
  sends a message.
- When neither a verdict nor a summary newer than `started` shows up, the hook notifies
  after 60 s. This happens on a stop without a goal verdict whose summary was written
  before the hook started (the remaining sync Stop hooks finished quickly), for example
  every stop after a goal was cleared by hand while the last status is still "not met".
  Such summaries come about 30 to 80 ms after the reply, so this is the usual outcome
  there, not the exception.
- A verdict older than `started` is ignored. If the hook process started after its stop's
  verdict (in local transcripts the verdict came at least 2 s after the reply; in the live
  case above the hook started within about 1 s), it takes the next entry that decides:
  this stop's own summary when that is still newer (the interim reply then notifies at
  once), otherwise the next stop's verdict, summary or sentinel, or nothing for 60 s. A met
  or failed next verdict then gives a second notification for the same end, with the
  earlier reply's text.
- Older Claude Code versions without `timestamp` on entries never decide; every stop
  under a goal then waits 60 s and notifies.

### Replay of local transcripts

All stops in the local transcripts that hold a goal status, with the hook start simulated
at the reply's timestamp plus 100 ms and later lines appearing at their timestamps, once
with the reply already in the file and once without:

- 42 judged stops (25 "not met", 15 met, 2 gave up): all decided right, both ways, each
  within 13.5 s.
- 1382 stops after a goal had ended: all notified at once.
- 403 stops with no verdict while the last status was still "not met": all notified; 344
  waited the full 60 s because their summary was older than the simulated start.
