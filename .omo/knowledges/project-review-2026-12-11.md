# Whole-project review, 2026-12-11

Two reviewers read the installer (`pull.py`, `omadotfile/`) and the notification hooks under
`config/`; the skills, CI, docs and repo history were read separately. Each finding below was
reproduced or checked against the code before it was acted on.

## Fixed

- **secret-guard**: the Discord, JWT, Telegram and assignment patterns took quadratic time on a
  long line (one line of 600,000 letters and digits took 18 s). They are now anchored and bounded;
  a 5 MB line scans in about 1.5 s. A line containing `pragma: allowlist secret` (the
  detect-secrets convention) is skipped by the content scan.
- **Codex `config.toml` on Python 3.10**: without `tomllib`, `kept_valid` could not tell that an
  edit would declare the provider or `notify` twice. `provider_conflicts` and `key_conflicts` in
  `omadotfile/agents/codex.py` now look for those shapes (inline table, dotted key, `[notify]`
  table, array of tables) and the edit is dropped with the same warning as on 3.11+.
- **Claude hook**: the payload is read as UTF-8 bytes, so CJK text no longer fails under a
  Windows code page. Notification events (permission and input prompts) carry no per-prompt ID,
  so they are deduplicated for 1 s only; a second prompt a few seconds later notifies again.
- **Redirects**: the Codex, Claude, agy and OMP notifiers no longer follow a redirect on a
  request that carries the Gotify token or the summarizer key. A 3xx is a failed delivery (or a
  failed summary, which falls back to the preview) and only the status code is logged.
- **Toggles**: all five notifiers read on/off variables the same way: `1/true/yes/on` is on,
  any other non-empty value is off, empty means the default. Before, `OPENCODE_NOTIFY_COMPLETE=0`
  silenced Codex but not OpenCode.
- **Housekeeping**: `step.either` and `toml_edit.find_toml_key_assignment_end_idx` had no caller
  and are gone; `basedpyright` reports no errors and runs in CI (`typecheck` job, pinned to
  1.38.0); `tests/test_gpu_skills.py` waits for the processes it starts; the OpenCode plugin
  tests clear `GOTIFY_NOTIFY`, so they pass inside a pane started with `GOTIFY_NOTIFY=0`.

## Left for later

Decided on 2026-12-11: the OpenCode items wait for the V2 port of the plugin, and the installer
items are rare enough to leave.

- OpenCode 1.19.6 has no `permission.ask` plugin hook, only the `permission.asked` bus event, so
  `config/opencode/plugins/gotify-notify.js` never sends a permission notification. Found by
  searching the installed binary for the hook name; OpenCode itself was not run.
- OpenCode: a turn cancelled with Esc sends `❌ MessageAbortedError` and then `✅ <partial text>`.
  The plugin tests for the name `AbortedError` and reads `error.message`, but the error is
  `{name: "MessageAbortedError", data: {message}}`. An API error shows as a bare `❌ APIError`
  for the same reason. With `OPENCODE_NOTIFY_SUBAGENT=true` a subagent finish is sent twice
  (`session.status` idle and `session.idle`).
- Codex notifier: a summarizer connection that drops mid-response raises
  `http.client.IncompleteRead`, which nothing catches, so no notification is sent. A
  `GOTIFY_URL` without a scheme fails the same way. The dedup cache
  (`.gotify-notify-cache.json` in the Codex home) uses the reply preview as its key in clear
  text; the Claude notifier stores a hash.
- Skills step: names reported by the skills CLI go into `shutil.rmtree(skill_dir / name)` in
  `remove_legacy_skill_copies` unchecked. A skill named `..` upstream would empty the agent's
  config dir. The deletion was reproduced in a temp dir; whether the CLI passes such a name
  through was read from its source, not run.
- OMP `config.yml`: when the line merger meets syntax it does not handle (a block scalar, a tab,
  an unindented list) the whole file is replaced. With `NO_BACKUP=1` nothing is kept, though the
  warning says "backup kept".
- A `commit-msg` hook already in the global hooks dir is replaced by ours and no longer runs;
  only a `.bak` copy is left.
- Smaller: `replace_toml_section` drops user keys and a trailing comment inside the managed
  provider table; the INI editor takes an indented continuation line starting with `[` as a
  section header; comments are lost when a YAML block or an OMO Native JSONC file is rewritten.

## Rewriting pushed history

`git filter-branch` drops commit signatures, so running it over the whole branch changes every
hash from the first signed commit on. This repo's root commit is signed (made on GitHub), and a
first attempt over all of `master` rewrote all 344 commits. Limiting the range to
`<first affected commit>^..master` changed only the 18 commits that needed it. Find that commit
with `git rev-list --reverse master -- <path> | head -1`, and compare the two histories
position by position before pushing with `--force-with-lease`.

After a rewrite the old commits stay reachable on GitHub by hash until it garbage-collects them,
and an Actions run keeps the old commit subject as its title until the run is deleted.

## Follow-up features (2026-12-11)

- `tests/notifier-parity.json` is one case table run against all five notifiers
  (`tests/test_notifier_parity.py` for Codex, Claude and agy, `tests/notifier-parity.test.mjs`
  for OMP and OpenCode), through each notifier's real entry point. It covers the
  `GOTIFY_NOTIFY` and completion toggles, titles, truncation, token fallback and a 302 answer.
  OpenCode's V1 differences are listed in the table under `known_differences` and skipped for
  OpenCode only. It found one bug: agy's `deliver()` ignored `GOTIFY_NOTIFY`.
- Differences the table found and how each was settled. Default HEAD/TAIL was 50/50 for
  Codex, OMP and OpenCode and 80/80 for Claude and agy; all five now use 80/80, and the case
  `truncate-preview-default-length` leaves both unset to check it. Claude and OMP fall back to
  more per-agent tokens than the README listed; the README now lists them and the code stayed.
  Codex kept its dedup entry after a failed push, so a retry inside the window was dropped; it
  now removes the entry, as the others do. Left as is: `MAX_CHARS <= 0` falls back to 280 in
  Codex and OpenCode but clamps to 1 elsewhere.
- `--dry-run` and `--check` go through `Files(dry_run=True)` and `Runner.mutate`. Installing
  commands are recorded instead of run, and the steps that depend on them are listed as not
  checked. A real `--check` on a machine runs `codex plugin list` and `claude plugin list`;
  during one, `auth.json` in the Codex home was rewritten (a token refresh, as far as can be
  told without reading it). Claude Code files changed too, but a Claude Code session was running
  at the same time, so those cannot be pinned on the check.
- `npm pack` for omo-herdr-dag is gated like an installer, though it only writes to the run's
  scratch dir and npm's cache. So `--check` always lists omo-herdr-dag as not checked where OMO
  Native and Herdr are present. Letting `npm pack` run and gating only `node ... install` would
  let the existing install-state comparison report it.
