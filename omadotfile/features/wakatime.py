"""WakaTime: the API settings in ~/.wakatime.cfg, and the Codex and Claude Code plugins.

OpenCode and OMP load their WakaTime integration from files installed with them, and read
only the cfg. Codex and Claude Code get the WakaTime plugin through their own plugin CLIs;
CodexPlugins and ClaudePlugins adapt those two CLIs to the one flow in ensure_plugin.
"""

from abc import ABC, abstractmethod
from collections.abc import Mapping
from functools import partial
from pathlib import Path

from omadotfile.console import info, success, warn
from omadotfile.constants import (
    CLAUDE_WAKATIME_MARKETPLACE_GIT_URL,
    CLAUDE_WAKATIME_MARKETPLACE_REPO,
    CLAUDE_WAKATIME_PLUGIN_ID,
    CODEX_WAKATIME_MARKETPLACE_GIT_URL,
    CODEX_WAKATIME_PLUGIN_ID,
    WAKATIME_MARKETPLACE,
)
from omadotfile.context import Context, expand_home
from omadotfile.core.codec import TEXT
from omadotfile.core.errors import Skip, skips, warns_on
from omadotfile.core.files import Files
from omadotfile.core.ini import set_section_keys
from omadotfile.core.proc import SKIPPED, CommandFailed, Runner
from omadotfile.inject import inject
from omadotfile.step import found_any, step

# Installer env var -> [settings] key. wakatime-cli itself reads WAKATIME_API_KEY but
# has no env var for api_url, so a self-hosted server needs it written to the cfg.
ENV_SETTINGS = {"WAKATIME_API_URL": "api_url", "WAKATIME_API_KEY": "api_key"}
# Spellings wakatime-cli accepts in [settings]; all are replaced by the canonical key.
SETTING_ALIASES = {"api_url": ("api_url",), "api_key": ("api_key", "apikey")}
# Agents whose WakaTime integration reads the cfg.
TRACKED_AGENTS = ("opencode", "omp", "codex", "claude")


def config_path(env: Mapping[str, str], home: Path) -> Path:
    """WakaTime reads ~/.wakatime.cfg unless WAKATIME_HOME redirects it."""
    wakatime_home = env.get("WAKATIME_HOME", "").strip()
    if wakatime_home:
        return expand_home(wakatime_home, home) / ".wakatime.cfg"
    return home / ".wakatime.cfg"


def render_config(content: str, settings: dict[str, str]) -> str:
    """Set keys in the INI [settings] section, keeping every other line as it is."""
    return set_section_keys(content, "settings", settings, SETTING_ALIASES)


def settings_from_env(env: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    """The [settings] keys the env sets, and the env vars refused for holding a line break."""
    values = {name: env.get(name, "").strip() for name in ENV_SETTINGS}
    rejected = [name for name, value in values.items() if "\n" in value or "\r" in value]
    settings = {ENV_SETTINGS[name]: value for name, value in values.items() if value and name not in rejected}
    return settings, rejected


def ensure_config(ctx: Context) -> None:
    """Write WAKATIME_API_URL and WAKATIME_API_KEY into the cfg, keeping other settings."""
    path = config_path(ctx.env, ctx.home)
    settings, rejected = settings_from_env(ctx.env)
    for env_name in rejected:
        warn(f"{env_name} contains a line break; not written to {path}")

    if not settings:
        if not path.is_file() and not ctx.env.get("WAKATIME_API_KEY", "").strip():
            warn(f"WakaTime config not found: {path}; set WAKATIME_API_KEY "
                 "(and WAKATIME_API_URL for a self-hosted server) and rerun")
        return

    changed = update_config(ctx, path, settings)
    if changed is None:
        return
    if not changed:
        if not ctx.files.dry_run or path not in ctx.files.changed:
            info(f"WakaTime config already matches the environment; skip: {path}")
        return
    if not ctx.files.dry_run:
        # Name the keys only; their values may be secrets.
        success(f"Configured WakaTime {', '.join(settings)}: {path}")


@inject
@warns_on(OSError, ValueError, message="Failed to update {path} ({error}); leaving it unchanged")
def update_config(files: Files, /, path: Path, settings: dict[str, str]) -> bool:
    # A new file is owner-only. An existing one is made owner-only before the key is
    # written into it, or when an older run already put it there; without a key to
    # write, it keeps the mode the user chose.
    if not files.dry_run and "api_key" in settings and path.exists():
        _ = files.chmod(path, 0o600)
    # No backup: only env-sourced values change, and a backup would keep the old key.
    changed = files.update(path, TEXT, partial(render_config, settings=settings),
                           backup=False, mode=0o600)
    if files.dry_run and not changed and "api_key" in settings and path.exists():
        _ = files.chmod(path, 0o600)
    return changed


class PluginCli(ABC):
    """One agent's plugin CLI, run with the agent's config dir pinned to the installer's.

    A listing that fails is warned about and read as empty, so the install still tries to
    add the marketplace and the plugin; a failed add or install raises (CommandFailed or Skip)
    and ends ensure_plugin.
    """

    label: str  # the agent's name in messages
    executable: str
    dir_env: str  # the env var that points the CLI at a config dir
    plugin_id: str
    after_install: str  # what the user does next

    def __init__(self, runner: Runner, config_dir: Path):
        self.config_dir = config_dir
        self.cli = runner.pinned({self.dir_env: str(config_dir)})

    @skips
    def listing(self, command: list[str]) -> object:
        """A listing's JSON document; None (warned) when the CLI fails."""
        if self.cli.dry_run and not self.config_dir.exists():
            return None
        return self.cli.json(command)

    @abstractmethod
    def is_installed(self) -> bool: ...

    @abstractmethod
    def ensure_marketplace(self) -> None:
        """Add the WakaTime marketplace, without replacing a differently sourced one (Skip then)."""
        ...

    @abstractmethod
    def install(self) -> bool: ...


class CodexPlugins(PluginCli):
    label = "Codex"
    executable = "codex"
    dir_env = "CODEX_HOME"
    plugin_id = CODEX_WAKATIME_PLUGIN_ID
    after_install = "Approve the plugin hooks in the next Codex session to start tracking."

    def is_installed(self) -> bool:
        document = self.listing(["codex", "plugin", "list", "--marketplace", WAKATIME_MARKETPLACE, "--json"])
        if not isinstance(document, dict):
            return False
        for entry in document.get("installed", []):
            if not isinstance(entry, dict) or entry.get("pluginId") != self.plugin_id:
                continue
            if not entry.get("installed"):
                return False
            if not entry.get("enabled"):
                # Respect a deliberate opt-out instead of re-enabling it on every run.
                warn(f'{self.plugin_id} is disabled; set enabled = true in config.toml')
            return True
        return False

    def ensure_marketplace(self) -> None:
        document = self.listing(["codex", "plugin", "marketplace", "list", "--json"])
        for entry in document.get("marketplaces", []) if isinstance(document, dict) else []:
            if not isinstance(entry, dict) or entry.get("name") != WAKATIME_MARKETPLACE:
                continue
            source = (entry.get("marketplaceSource") or {}).get("source", "")
            if source == CODEX_WAKATIME_MARKETPLACE_GIT_URL:
                return
            raise Skip(f"Codex marketplace '{WAKATIME_MARKETPLACE}' uses another source; skip WakaTime plugin")
        try:
            _ = self.cli.mutate(["codex", "plugin", "marketplace", "add",
                                 CODEX_WAKATIME_MARKETPLACE_GIT_URL, "--json"])
        except CommandFailed as exc:
            # Codex also keeps marketplace state under .tmp/marketplaces, so a stale
            # root fails the add without showing up in the marketplace listing.
            warn(str(exc))
            raise Skip(f"Stale marketplace state? Try: codex plugin marketplace remove {WAKATIME_MARKETPLACE}") \
                from exc

    def install(self) -> bool:
        result = self.cli.mutate_json(["codex", "plugin", "add", self.plugin_id, "--json"])
        if result is SKIPPED:
            return False
        if not isinstance(result, dict):
            raise Skip(f"Failed to install {self.plugin_id}")
        return True


class ClaudePlugins(PluginCli):
    label = "Claude Code"
    executable = "claude"
    dir_env = "CLAUDE_CONFIG_DIR"
    plugin_id = CLAUDE_WAKATIME_PLUGIN_ID
    after_install = "Restart Claude Code to load the plugin hooks."

    def is_installed(self) -> bool:
        document = self.listing(["claude", "plugin", "list", "--json"])
        if not isinstance(document, list):
            return False
        for entry in document:
            if not isinstance(entry, dict) or entry.get("id") != self.plugin_id:
                continue
            if not entry.get("enabled"):
                # Respect a deliberate opt-out instead of re-enabling it on every run.
                warn(f"{self.plugin_id} is disabled; run: claude plugin enable {self.plugin_id}")
            return True
        return False

    def ensure_marketplace(self) -> None:
        document = self.listing(["claude", "plugin", "marketplace", "list", "--json"])
        for entry in document if isinstance(document, list) else []:
            if not isinstance(entry, dict) or entry.get("name") != WAKATIME_MARKETPLACE:
                continue
            # Claude Code reports either the clone URL or the GitHub shorthand,
            # depending on how the marketplace was originally added.
            if entry.get("url") == CLAUDE_WAKATIME_MARKETPLACE_GIT_URL or \
                    entry.get("repo") == CLAUDE_WAKATIME_MARKETPLACE_REPO:
                return
            raise Skip(f"Claude Code marketplace '{WAKATIME_MARKETPLACE}' uses another source; "
                       "skip WakaTime plugin")
        # This subcommand has no JSON output, so only its exit code is checked.
        _ = self.cli.mutate(["claude", "plugin", "marketplace", "add", CLAUDE_WAKATIME_MARKETPLACE_GIT_URL])

    def install(self) -> bool:
        # No -y: a marketplace that starts declaring an install command should stop
        # the installer instead of running that command unattended.
        document = self.cli.mutate_json(["claude", "plugin", "install", self.plugin_id, "--json"])
        if document is SKIPPED:
            return False
        if not isinstance(document, dict) or document.get("outcome") != "ok":
            raise Skip(f"Failed to install {self.plugin_id}")
        return True


@skips
def ensure_plugin(plugins: PluginCli) -> bool:
    """Install the WakaTime plugin: True once it is installed, None (warned) when it is not.

    The agent CLI owns the marketplace and plugin state.
    """
    if plugins.cli.which(plugins.executable) is None:
        raise Skip(f"{plugins.executable} not found; skip {plugins.label} WakaTime plugin")
    if plugins.is_installed():
        info(f"{plugins.label} WakaTime plugin already installed; skip")
        return True
    plugins.ensure_marketplace()
    if not plugins.install():
        plugins.cli.note_unchecked(
            f"{plugins.label} WakaTime plugin",
            f"depends on running the {plugins.executable} plugin CLI",
        )
        return False
    success(f"Installed {plugins.label} plugin: {plugins.plugin_id}")
    info(plugins.after_install)
    return True


def ensure_plugins(ctx: Context) -> None:
    """Install the WakaTime plugins; each agent CLI owns its own plugin state."""
    # Both directories are created first so neither CLI is handed a missing one.
    for key in ("codex", "claude"):
        if key in ctx.found:
            ctx.files.mkdir(ctx.dirs[key])
    # Only the agents installed for: a Codex-less machine gets no "codex not found" warning.
    plugins = {"codex": CodexPlugins, "claude": ClaudePlugins}
    installed = [ensure_plugin(make(ctx.runner, ctx.dirs[key])) for key, make in plugins.items()
                 if key in ctx.found]
    if any(installed) and ctx.runner.on_path("node") is None:
        warn("node not found on PATH; the WakaTime plugin hooks require it")


@step("Configuring WakaTime config and plugins", when=found_any(*TRACKED_AGENTS),
      skip="no WakaTime-tracked agent found")
def configure_wakatime(ctx: Context) -> None:
    ensure_config(ctx)
    if found_any("codex", "claude")(ctx):
        ensure_plugins(ctx)
