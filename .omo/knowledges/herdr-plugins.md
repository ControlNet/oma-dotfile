# Herdr plugins managed by the installer (2026-12-12)

- `omadotfile/agents/herdr.py` is a step like Tokscale: software, not a coding agent. The catalog
  is `HERDR_PLUGINS` in `constants.py`; adding a plugin is one entry (repo, ref, platforms, the
  agents and CLIs it needs besides herdr).
- Plugins follow their latest commit, like the skills: `herdr plugin list --json` gives
  `result.plugins[].source.resolved_commit` and `plugin_root`; `skills.ls_remote_commit` gives the
  upstream commit. Both are read-only, so `--check` can report a missing or outdated plugin.
  `herdr plugin install` takes `--ref`; `herdr plugin update <id>` keeps the ref given at install.
- herdr-oh-my-agent is an OpenCode plugin shipped as a Herdr plugin. Its `register` action writes
  `opencode.json`, which `retire_legacy_opencode_json` moves to a backup, and `opencode.jsonc` is
  rewritten from the repo each run, so a registration there never survives. Instead the installer
  writes `<opencode>/plugins/herdr-subagent-panes.js` re-exporting the package's default export,
  the same place Herdr's own OpenCode integration drops `herdr-agent-state.js`. OpenCode's step
  copies repo plugins with `copy_items`, which leaves this file alone.
- Not verified by tests: that OpenCode actually loads the re-exported `.ts` entry. Check by hand
  in Herdr: start OpenCode, let OMO delegate, and look for a subagent pane.
