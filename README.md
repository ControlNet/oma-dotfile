# oma-dotfile

My agent configs for OpenCode/OMO, OMO Native, oh-my-pi (OMP), Codex, Claude Code, the
Antigravity CLI, Tokscale and Herdr.

## Install

Requires Python 3.10+ and Git; skills also need Node.js (`npx`).

```bash
curl -fsSL https://raw.githubusercontent.com/ControlNet/oma-dotfile/master/pull.py | python3
```

```powershell
(Invoke-WebRequest -Uri 'https://raw.githubusercontent.com/ControlNet/oma-dotfile/master/pull.py' -UseBasicParsing).Content | python
```

- Only detected agents are configured; `--all` or `INSTALL_ALL=1` installs all of them.
- `pull.py` clones this repo and runs the `omadotfile` package from it. To install from a local
  checkout instead: `python3 pull.py --repo .` or `python3 -m omadotfile` (from the repo root).
- Changed config files are backed up as `*.bak-<timestamp>`, one backup per file
  (`MAX_BACKUPS=<n>` keeps more); `NO_BACKUP=1` skips this.
- `--dry-run` previews what an install would change (paths and unified diffs for text files;
  path only for files written with an explicit mode such as `~/.wakatime.cfg`; `would run:` for
  installing commands) without modifying files or global git config. Because nothing is written,
  later steps see the files already on disk (for example, `codex plugin list` reads the existing
  `~/.codex`, Claude Code merges the existing `~/.claude/settings.json` without WakaTime's
  plugin update, and shared skills see the current lock and skill dirs), so the preview can
  differ from a real run.
- `--check` runs the same comparison, prints only the paths that differ (no diffs), lists any
  steps that could not be checked because they depend on an installing command, and exits `1` if
  anything would change or `0` if not (`python3 -m omadotfile --check` or
  `curl -fsSL https://raw.githubusercontent.com/ControlNet/oma-dotfile/master/pull.py | python3 - --check`).
  Pass the same mode used to install: an install made with `--oauth` must be checked with
  `--oauth`, or every routed file shows as different. `--dry-run` and `--check` cannot be combined.
- Neither option writes a config file, but both still run the agents' read-only listings
  (`codex plugin list`, `claude plugin list`, `herdr plugin list`), and those CLIs may update
  their own state, such as a refreshed login token.

## OpenAI OAuth

Models go through a third-party gateway by default. To use OpenAI OAuth, append `- --oauth`:

```bash
curl -fsSL https://raw.githubusercontent.com/ControlNet/oma-dotfile/master/pull.py | python3 - --oauth
```

```powershell
(Invoke-WebRequest -Uri 'https://raw.githubusercontent.com/ControlNet/oma-dotfile/master/pull.py' -UseBasicParsing).Content | python - --oauth
```

Then sign in: `codex login`, `opencode auth login --provider openai` (choose ChatGPT),
`/login openai-codex` in OMP, `/login chatgpt-subscription` in OMO Native.
Rerun without `--oauth` to switch back.

## Environment variables

| Variable | Use |
|---|---|
| `CODEX_BASE_URL` (with `/v1`), `CODEX_API_TOKEN` | Gateway, default mode |
| `OPENCODE_DISABLE_CLAUDE_CODE=1` | Recommended; OpenCode ignores Claude Code config |
| `GITHUB_PERSONAL_ACCESS_TOKEN` | gh tools |
| `NOTION_API_TOKEN` | notion-api skill |
| `GOTIFY_URL`, `GOTIFY_TOKEN_FOR_OPENCODE` | Gotify |
| `GOTIFY_TOKEN_FOR_CODEX`, `GOTIFY_TOKEN_FOR_OMP`, `GOTIFY_TOKEN_FOR_CLAUDE`, `GOTIFY_TOKEN_FOR_AGY` | Per-agent token; falls back to `GOTIFY_TOKEN_FOR_OPENCODE`. After that, Claude Code tries the Codex and then the OMP token, and OMP tries the Codex token |
| `OPENCODE_NOTIFY_TITLE`, `CODEX_NOTIFY_TITLE`, `OMP_NOTIFY_TITLE`, `CLAUDE_NOTIFY_TITLE`, `AGY_NOTIFY_TITLE` | Gotify title; default `<Agent> :: <project>@<hostname>` |
| `GOTIFY_NOTIFY=0` | No Gotify notifications from that agent process, e.g. for agents another agent starts through Herdr |
| `GOTIFY_NOTIFY_SUMMARIZER_MODEL`, `GOTIFY_NOTIFY_SUMMARIZER_ENDPOINT`, `GOTIFY_NOTIFY_SUMMARIZER_API_KEY` | Summarize notifications with an OpenAI-compatible API |
| `OMP_WAKATIME_SYNC=false`, `OMP_WAKATIME_SYNC_INTERVAL_SEC` (default 120) | OMP WakaTime sync |
| `WAKATIME_HOME` | Directory of `.wakatime.cfg` |
| `WAKATIME_API_KEY`, `WAKATIME_API_URL` | Written to `.wakatime.cfg`; wakatime-cli reads only the key itself |
| `CONFIG_DIR`, `CODEX_DIR`/`CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `OMP_AGENT_DIR`/`PI_CODING_AGENT_DIR`, `OMO_CODING_AGENT_DIR` | Override install directories |

## Installed files

The sources live under `config/`, one directory per agent laid out like the directory it is
installed into (`config/omp/config.yml` becomes `~/.omp/agent/config.yml`). `config/_AGENTS.md`
holds the rules every agent gets as its `AGENTS.md`. It is not called `AGENTS.md`, so agents
working in this repo do not load it.

| Agent | Directory | Contents |
|---|---|---|
| OpenCode/OMO | `~/.config/opencode`, `~/.omo/omo.jsonc` | Config, plugins; OMO settings under `"[opencode]"` |
| OMO Native | `~/.omo/agent` | `AGENTS.md`, `models.json`, `settings.json` (ignores `~/.claude` rules); routing under `"[native]"` in `omo.jsonc`. With `herdr`, `node` and `npm` found: [omo-herdr-dag](https://github.com/jc01rho/omo-herdr-dag) (pinned, upstream installer, reinstalled only when changed; English by default, `npx omo-herdr-dag@<version> install --lang zh-cn` once to switch) |
| OMP | `~/.omp/agent` | `AGENTS.md`, config, models, Gotify and WakaTime extensions |
| Codex | `~/.codex` | `AGENTS.md`, Gotify notifier, WakaTime plugin; `config.toml` gets `sandbox_mode = "danger-full-access"` and `approval_policy = "never"` (no sandbox, no approval prompts) and turns off the shared `skill-creator` so Codex keeps its bundled one; other `config.toml` settings are kept |
| Claude Code | `~/.claude` | Rule `rules/oma-dotfile.md`, Gotify plugin (while a `/goal` keeps the session going, its interim stops usually send nothing; the stop that ends the goal does), WakaTime plugin, links to shared skills; commit attribution off (see [Commit attribution](#commit-attribution)) |
| Tokscale | Tokscale `settings.json` | Model aliases from `config/tokscale/model-aliases.json` |
| Antigravity CLI | `~/.gemini/config` | Plugin `plugins/oma-dotfile` with the rules (`rules/AGENTS.md`) and a Gotify Stop hook (see [Antigravity CLI](#antigravity-cli)); an entry in `skills.json` that makes it read the shared skills (see [Skills](#skills)); `queuedMessages` in `~/.gemini/antigravity-cli/settings.json` |
| Herdr | Managed by `herdr` | GitHub plugins (`heeler`, `gavintomlins.herdr-oh-my-agent`); see [Herdr plugins](#herdr-plugins) |
| Skills | `~/.agents/skills` | See [Skills](#skills) |

## Skills

Installed with the [skills CLI](https://github.com/vercel-labs/skills) (`npx`, so Node.js is
needed) into `~/.agents/skills`, which OpenCode, OMO Native, OMP and Codex all read. Claude Code
does not read it, so when Claude Code is found each skill is also linked into `~/.claude/skills`
(replacing a same-named entry there), except `skill-creator` and `find-skills`, which overlap what
Claude Code already has. If you uploaded CCFA-Skills to claude.ai, the upload syncs into Claude Code
as the plugin `ccfa-skills@synced`, so every `ccf-*` skill would show twice; once the linked copies
are in place, that plugin is disabled in Claude Code (`claude plugin disable ccfa-skills@synced`,
undo with `claude plugin enable ccfa-skills@synced`). The upload stays usable on claude.ai, and
nothing happens when Claude Code does not list the plugin. The Antigravity CLI (`agy`) does not read it either: when `agy` is
installed, an entry for `~/.agents/skills` is added to `~/.gemini/config/skills.json`, so it reads
the skills in place, without copies, except `skill-creator` (its built-in `agy-customizations` skill
already covers writing skills). Your other entries and exclusions in that file are kept.

| Source | Skills |
|---|---|
| This repo's `skills/` | `auto-review-loop`, `contribute-issue-to-merge`, `detached-gpu-queue`, `github-cli`, `gpu-availability`, `notion-api`, `project-manager`, `remote-gpu-run`, `secret-guard` |
| `vercel-labs/skills` | `find-skills` |
| `anthropics/skills` | `frontend-design`, `skill-creator` |
| `slidevjs/slidev` | `slidev` |
| `mikubaka88/CCFA-Skills` | All of them (`ccf-*`), including ones added upstream later |
| `herdrdev/herdr` | `herdr` |

- Every run installs the latest version. A source whose latest commit (`git ls-remote`) is the one
  last installed is skipped if its skills are all still in place, so unchanged runs take about a
  second. The commits are kept in `~/.agents/.oma-dotfile-skill-commits.json`; delete it to force a
  reinstall. `npx skills update -g` also updates them, since they are listed in
  `~/.agents/.skill-lock.json` with any other skills you added. Skills removed upstream stay
  installed until you run `npx skills remove <name> -g`.
- An existing skill with the same name in `~/.agents/skills` is replaced.
- Copies with these names left by older versions of `pull.py` in `~/.config/opencode/skills`,
  `~/.codex/skills`, `~/.omp/agent/skills` and `~/.omo/agent/skills` are deleted once the new copy
  is installed, so no skill loads twice. The old `frontend-claude` goes too once `frontend-design`
  is in. Other skills in those folders are left alone.
- Skills are skipped with a warning when `npx` is missing or offline; old copies then stay.
- To add a third-party skill, add its source to `UPSTREAM_SKILLS` in `omadotfile/constants.py` (`ALL_SKILLS` takes
  every skill in that source). To add your own,
  put it in `skills/` and push.
- To drop a skill, take it out of `skills/` or `UPSTREAM_SKILLS` and add it to `REMOVED_SKILLS` with
  the source it came from (`None` for this repo). The next run uninstalls it with `npx skills remove`,
  but only if `~/.agents/.skill-lock.json` says it came from that source; a same-named skill from
  elsewhere is kept. Dropped so far: `frontend-codex`, `ui-ux-pro-max`, `web-design-guidelines`.

## Commit attribution

When Claude Code is found, commits and PRs carry no Claude attribution:

- `settings.json` gets `"attribution": {"commit": "", "pr": ""}`; other settings are kept.
- `config/git-hooks/commit-msg.py` goes into the global `core.hooksPath` dir, which is set to
  `~/.config/git/hooks` when unset. It drops `Co-Authored-By: Claude …@anthropic.com`,
  `Generated with [Claude Code]` and `Claude-Session:` lines, including ones an agent writes into the
  message itself. The `commit-msg` hook there is a small sh script that runs it with the Python
  that ran the installer, so a commit made with no `python3` on `PATH` (a GUI client, the Windows
  Store alias) still goes through; if that Python is gone, the hook says so and lets the commit
  through. A different `commit-msg` there is backed up first.
  - With `core.hooksPath` set, git skips each repo's own `.git/hooks`. With git-lfs, run
    `git lfs install` once so its hooks go into that dir too.
  - A relative `core.hooksPath` is left alone.
  - Repos that set their own `core.hooksPath` (such as husky) do not use this hook.

## OMP Gotify notifications

Only the main agent sends notifications; subagent completions, errors and questions are silent.
During an active goal, intermediate agent turns do not report success. A completed goal notifies
after its terminal turn settles, not when the `goal complete` tool first runs. Main-agent questions
and terminal errors still notify during goal execution.

Pausing or dropping a goal does not report success; subsequent ordinary turns notify normally.
Goal suppression is restored when loading, switching, branching or navigating sessions.
After updating the installed extension, restart OMP to load the new behavior.

## Antigravity CLI

agy loads every plugin in `~/.gemini/config/plugins`. The installer owns
`plugins/oma-dotfile` and replaces it whole on every run, so edits there do not last; agy's
own `hooks.json` and `config.json` are not touched, and `agy plugin disable oma-dotfile` stays
in effect across reinstalls.

- The rules are `config/_AGENTS.md`, as for the other agents.
- When a turn ends, the Stop hook sends the last response to Gotify (an error or an early stop
  is sent too; a cancelled turn is not, and neither is the end of one of agy's own subagents).
  agy waits for its hooks, so the hook returns at once and a background process sends the
  message. `AGY_NOTIFY_COMPLETE=false` and `AGY_NOTIFY_ERROR=false` turn either kind off.
- The hook runs the Python that ran the installer by its absolute path. On Windows the hook is
  `scripts\gotify-notify.cmd`, which holds that path in ASCII: letters outside ASCII are
  written through `%USERPROFILE%`, `%LOCALAPPDATA%` and the like. A path outside those dirs
  with such letters gets no hook, with a warning.
- A message typed while agy is working goes to the agent at once and steers the running turn,
  instead of waiting for the turn to end: the installer sets `"queuedMessages": "send-immediately"`
  in `~/.gemini/antigravity-cli/settings.json` and keeps the rest of that file. `alt+m` sends one
  message the other way, queued. Choosing `Queue` in `/config` lasts until the next install.
- Skills are not in the plugin: `skills.json` points agy at `~/.agents/skills`.
- No WakaTime: agy has no WakaTime integration.

## Herdr plugins

When `herdr` is found, the installer manages these Herdr plugins. Both support only Linux
and macOS, so they are skipped on Windows.

| Plugin | Source | Needs |
|---|---|---|
| `heeler` | `ZingerLittleBee/Heeler`, `plugin` branch | `herdr` |
| `gavintomlins.herdr-oh-my-agent` | `GavinTomlins/herdr-oh-my-agent`, default branch | `herdr`, OpenCode/OMO, `bun` |

- Like the skills, each plugin follows its latest upstream commit. A run compares the commit
  `herdr plugin list --json` reports with `git ls-remote`, installs a missing plugin, updates
  an outdated one and skips a current one. If `git ls-remote` fails, the installed copy stays.
- A plugin whose needs are missing is skipped with a line saying which.
- To pair a phone with Heeler, run `herdr plugin action invoke heeler.pair` yourself.
- herdr-oh-my-agent is loaded into OpenCode by `~/.config/opencode/plugins/herdr-subagent-panes.js`,
  a one-line file that re-exports the plugin's `packages/herdr-subagent-panes/index.ts`. The
  plugin's own `register` action is not used: it writes `opencode.json`, which this installer
  retires, and `opencode.jsonc` is rewritten from this repo on every run.

## WakaTime

Set `WAKATIME_API_KEY` (and `WAKATIME_API_URL` for a self-hosted server) before running
`pull.py`; it writes them to `api_key`/`api_url` under `[settings]` in `~/.wakatime.cfg`, replacing
those two values and keeping the rest of the file. Without them, edit the cfg by hand. OpenCode uses `opencode-wakatime`; Codex and Claude Code
use the official plugins. OMP runs `wakatime-cli --sync-ai-activity` after each agent run, which
needs an installed `wakatime-cli` v2.24.0+.

## Logs

| Agent | Log |
|---|---|
| OpenCode | `~/.local/share/opencode/gotify-notify.log` |
| OMP | `~/.omp/logs/gotify-notify.log`, `~/.omp/logs/wakatime-sync.log` |
| Codex | `~/.codex/log/gotify-notify.log` |
| Claude Code | `~/.claude/logs/gotify-notify.log` |
| Antigravity CLI | `~/.gemini/antigravity-cli/plugin_data/oma-dotfile/gotify-notify.log` |
