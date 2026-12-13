"""What gets installed: agents, files, skills, pinned versions and plugin ids.

Plain data only. How each thing is installed lives with the code that installs it; this module
imports nothing from the package, so every module can import it.
"""

from dataclasses import dataclass

# The repo pull.py clones; also where the skills CLI fetches this repo's own skills from.
DEFAULT_REPO_OWNER = "ControlNet"
DEFAULT_REPO_NAME = "oma-dotfile"
DEFAULT_REPO_REV = "master"

# Reported as missing at the start; the run continues without them.
REQUIRED_ENV_VARS = ("CODEX_BASE_URL", "CODEX_API_TOKEN", "GITHUB_PERSONAL_ACCESS_TOKEN")
# Not needed with --oauth, which uses each agent's own OpenAI login.
GATEWAY_ENV_VARS = ("CODEX_BASE_URL", "CODEX_API_TOKEN")

# What gets installed lives under config/, one dir per agent laid out like that agent's
# config dir (config/omp/config.yml goes to ~/.omp/agent/config.yml); files every agent gets
# sit in config/ itself. All repo paths below are relative to the repo root.
SHARED_RULES = "config/_AGENTS.md"  # not AGENTS.md: agents working in this repo must not load it
OPENCODE_CONFIG = "config/opencode/opencode.jsonc"
OMO_CONFIG = "config/omo/omo.jsonc"

# A checkout without these is not this repo.
REQUIRED_REPO_FILES = (OPENCODE_CONFIG, OMO_CONFIG)


@dataclass(frozen=True)
class FileSpec:
    """A repo file installed under an agent's config dir."""

    src: str  # path in the repo
    dst: str  # path under the agent's config dir
    managed: bool = False  # repo-owned code: replaced without a backup
    oauth: bool = False  # the agent's code writes a rewritten copy under --oauth
    merge: bool = False  # merged into the file on disk by the agent's install_merged_file


OPENCODE_FILES = (
    FileSpec(OPENCODE_CONFIG, "opencode.jsonc", oauth=True),
    FileSpec("config/opencode/tui.json", "tui.json"),
    FileSpec(SHARED_RULES, "AGENTS.md"),
)
# Each entry replaces the same-named one in <config>/plugins.
OPENCODE_PLUGINS = ("config/opencode/plugins", "plugins")  # (repo dir, dir under the config dir)

# ~/.omo/omo.jsonc, read by both the OMO OpenCode plugin and OMO Native.
OMO_FILES = (FileSpec(OMO_CONFIG, "omo.jsonc", oauth=True),)

OMO_NATIVE_FILES = (FileSpec(SHARED_RULES, "AGENTS.md"),)

OMP_FILES = (
    FileSpec("config/omp/config.yml", "config.yml", oauth=True, merge=True),  # OMP writes to it too
    # OMP loads ~/.config/opencode/AGENTS.md only when opencode is in enabledProviders, which
    # would also pull in OpenCode's plugins and MCP.
    FileSpec(SHARED_RULES, "AGENTS.md"),
    FileSpec("config/omp/extensions/omp-gotify-notify.js", "extensions/omp-gotify-notify.js", managed=True),
    FileSpec("config/omp/extensions/omp-wakatime-sync.js", "extensions/omp-wakatime-sync.js", managed=True),
)
OMP_MODELS = "config/omp/models.yml"  # gateway catalog, CODEX_BASE_URL filled in
OMP_MODELS_OAUTH = "config/omp/models.oauth.yml"  # native model overrides under --oauth
OMP_MODELS_DST = "models.yml"

CODEX_FILES = (
    FileSpec(SHARED_RULES, "AGENTS.md"),
    FileSpec("config/codex/codex-gotify-notify.py", "codex-gotify-notify.py", managed=True),
)
# Codex bundles its own copy of these, which Codex keeps using; the shared copies in
# ~/.agents/skills are switched off in Codex only, so every other agent still gets them.
CODEX_DISABLED_SHARED_SKILLS = ("skill-creator",)
# Top-level config.toml keys: Codex runs without a sandbox and without approval prompts.
CODEX_PERMISSIONS = {"sandbox_mode": "danger-full-access", "approval_policy": "never"}

CLAUDE_FILES = (FileSpec(SHARED_RULES, "rules/oma-dotfile.md"),)
CLAUDE_PLUGINS_DIR = "config/claude/plugins"  # each plugin dir goes to <config>/skills/<name>
# Empty strings hide Claude Code's own commit and PR attribution.
CLAUDE_ATTRIBUTION = {"commit": "", "pr": ""}
# Drops Claude attribution lines from every commit; installed into the global core.hooksPath.
COMMIT_MSG_HOOK = "config/git-hooks/commit-msg.py"

# The Antigravity CLI (agy) loads each plugin under <config>/plugins: this one carries the
# shared rules (rules/AGENTS.md, added when it is installed) and the Gotify Stop hook.
AGY_PLUGIN_DIR = "config/agy/plugins/oma-dotfile"
AGY_PLUGIN_RULES = "rules/AGENTS.md"
AGY_NOTIFY_SCRIPT = "scripts/gotify-notify.py"  # relative to the plugin dir, where agy runs hooks
AGY_NOTIFY_WRAPPER = "scripts/gotify-notify.cmd"  # Windows only, written when installed
# The CLI's own settings, in ~/.gemini beside its config dir. These keys are set on every run;
# the rest of the file is the user's. A message typed while agy works steers the running turn
# instead of waiting for the turn to end (`Queued Messages` in /config; alt+m sends the other way).
AGY_CLI_SETTINGS_FILE = "antigravity-cli/settings.json"
AGY_CLI_SETTINGS = {"queuedMessages": "send-immediately"}

TOKSCALE_MODEL_ALIASES = "config/tokscale/model-aliases.json"

# Live workflow DAGs in a Herdr side pane (github.com/jc01rho/omo-herdr-dag). Bump on release.
OMO_HERDR_DAG_VERSION = "1.7.0"


@dataclass(frozen=True)
class HerdrPlugin:
    """A Herdr plugin installed from GitHub; tracked at the latest commit of its ref."""

    repo: str  # GitHub owner/repo
    ref: str | None = None  # branch or tag; None follows the default branch
    platforms: tuple[str, ...] = ("linux", "darwin")  # sys.platform values the plugin supports
    needs_agents: tuple[str, ...] = ()  # keys in ctx.found required besides herdr
    needs_clis: tuple[str, ...] = ()  # executables required besides herdr


# Herdr plugins tracked at their latest upstream commit. Both declare Linux and macOS only.
HERDR_HEELER_PLUGIN_ID = "heeler"
HERDR_OH_MY_AGENT_PLUGIN_ID = "gavintomlins.herdr-oh-my-agent"
HERDR_PLUGINS: dict[str, HerdrPlugin] = {
    HERDR_HEELER_PLUGIN_ID: HerdrPlugin("ZingerLittleBee/Heeler", "plugin"),
    HERDR_OH_MY_AGENT_PLUGIN_ID: HerdrPlugin(
        "GavinTomlins/herdr-oh-my-agent",
        needs_agents=("opencode",),
        needs_clis=("bun",),
    ),
}

# Shared skills go to ~/.agents/skills, which OpenCode, OMO Native, OMP and Codex all read
# (Claude Code does not). The skills CLI fetches the latest upstream on every run and records
# each skill in ~/.agents/.skill-lock.json, so `npx skills update -g` refreshes them too.
SKILLS_CLI_VERSION = "1.7.6"
ALL_SKILLS = "*"  # every skill the source has, including ones added upstream later
CCFA_SKILLS_SOURCE = "mikubaka88/CCFA-Skills"
UPSTREAM_SKILLS = {
    "vercel-labs/skills": ("find-skills",),
    "anthropics/skills": ("frontend-design", "skill-creator"),
    "slidevjs/slidev": ("slidev",),
    CCFA_SKILLS_SOURCE: (ALL_SKILLS,),
    "herdrdev/herdr": ("herdr",),
}
# A skills source uploaded to claude.ai syncs into Claude Code as a plugin with this id. Once
# the same skills are linked from ~/.agents/skills, which keeps them current, the plugin is
# disabled in Claude Code so each skill shows once; the upload stays on claude.ai. Only these
# ids are touched, and only when Claude Code lists them.
CLAUDE_SYNCED_DUPLICATES = {CCFA_SKILLS_SOURCE: "ccfa-skills@synced"}
OWN_SKILLS_DIR = "skills"  # this repo's own skills, one dir with a SKILL.md each
# Old name -> the skill that replaced it; the old copy goes once the new one is installed.
RETIRED_SKILLS = {"frontend-claude": "frontend-design"}
# Skills this repo no longer installs -> the source they came from (None: this repo, whichever
# fork). They are uninstalled from ~/.agents/skills while the skills CLI lock still names that
# source; a same-named skill from elsewhere stays.
REMOVED_SKILLS: dict[str, str | None] = {
    "frontend-codex": None,
    "ui-ux-pro-max": "nextlevelbuilder/ui-ux-pro-max-skill",
    "web-design-guidelines": "vercel-labs/agent-skills",
}
# Claude Code does not read ~/.agents/skills, so skills are linked into its own dir,
# except these, which overlap what Claude Code already has.
CLAUDE_CODE_EXCLUDED_SKILLS = ("skill-creator", "find-skills")
# The Antigravity CLI (agy) does not read ~/.agents/skills either; an entry in its global
# skills.json makes it read the directory in place. Its exclusions match whole skill names.
AGY_SKILLS_CONFIG = "skills.json"  # under its config dir, ~/.gemini/config
# agy's built-in agy-customizations skill already guides writing skills.
AGY_EXCLUDED_SKILLS = ("skill-creator",)

# WakaTime plugins for Codex and Claude Code. Marketplaces are added by clone URL, not by
# owner/repo shorthand: the shorthand makes the agent CLI try SSH first, which needs working
# GitHub SSH credentials.
WAKATIME_MARKETPLACE = "wakatime"
CODEX_WAKATIME_MARKETPLACE_GIT_URL = "https://github.com/wakatime/codex-cli-wakatime.git"
CODEX_WAKATIME_PLUGIN_ID = f"codex-cli-wakatime@{WAKATIME_MARKETPLACE}"
CLAUDE_WAKATIME_MARKETPLACE_GIT_URL = "https://github.com/wakatime/claude-code-wakatime.git"
CLAUDE_WAKATIME_MARKETPLACE_REPO = "wakatime/claude-code-wakatime"
CLAUDE_WAKATIME_PLUGIN_ID = f"claude-code-wakatime@{WAKATIME_MARKETPLACE}"

# Config files older versions of the agents or of this repo used. Renamed to a backup when
# found, so they no longer load (see the migrations that use them).
LEGACY_OPENCODE_JSON = "opencode.json"
LEGACY_OPENAGENT_CONFIG_NAMES = (
    "oh-my-opencode.json",
    "oh-my-opencode.jsonc",
    "oh-my-openagent.json",
    "oh-my-openagent.jsonc",
)
LEGACY_OMO_CONFIG_NAMES = ("config.json", "config.jsonc")
