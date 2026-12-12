"""Herdr: install and update GitHub plugins, and link herdr-oh-my-agent into OpenCode.

Each plugin in constants.HERDR_PLUGINS is tracked at the latest commit of its ref using
`herdr plugin list --json` and `git ls-remote`. For `gavintomlins.herdr-oh-my-agent`,
OpenCode loads the plugin through a managed loader file in `<opencode>/plugins/` rather
than running the plugin's `register` action (which writes the retired `opencode.json`).
"""

from collections.abc import Mapping
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Literal

from omadotfile.agents.base import Agent
from omadotfile.console import info, success, warn
from omadotfile.constants import (
    HERDR_HEELER_PLUGIN_ID,
    HERDR_OH_MY_AGENT_PLUGIN_ID,
    HERDR_PLUGINS,
    HerdrPlugin,
)
from omadotfile.context import Context
from omadotfile.core.errors import Skip, skips, warns_on
from omadotfile.core.files import Files
from omadotfile.core.proc import SKIPPED, Runner
from omadotfile.features import skills
from omadotfile.inject import inject
from omadotfile.step import requires

HERDR_SUBAGENT_PANES_LOADER = "plugins/herdr-subagent-panes.js"
HERDR_SUBAGENT_PANES_ENTRY = "packages/herdr-subagent-panes/index.ts"
HEELER_PAIR_HINT = "Pair a phone with `herdr plugin action invoke heeler.pair`"


@dataclass(frozen=True)
class InstalledPlugin:
    """One installed Herdr plugin as reported by `herdr plugin list --json`."""

    plugin_id: str
    plugin_root: str | None
    resolved_commit: str | None
    platforms: tuple[str, ...]


def plugin_source(spec: HerdrPlugin) -> str:
    """GitHub source in `owner/repo[#ref]` form, matching `skills.ls_remote_commit`."""
    return f"{spec.repo}#{spec.ref}" if spec.ref else spec.repo


def install_command(spec: HerdrPlugin) -> list[str]:
    """`herdr plugin install` argv for spec; passes `--ref` only when a ref is pinned."""
    command = ["herdr", "plugin", "install", spec.repo]
    if spec.ref:
        command.extend(["--ref", spec.ref])
    command.append("--yes")
    return command


def update_command(plugin_id: str) -> list[str]:
    """`herdr plugin update` argv for one installed plugin."""
    return ["herdr", "plugin", "update", plugin_id, "--yes"]


def parse_installed_plugins(document: object) -> dict[str, InstalledPlugin]:
    """Parse `herdr plugin list --json` into InstalledPlugin entries keyed by plugin_id."""
    if not isinstance(document, dict):
        raise Skip("Unexpected JSON output from herdr plugin list --json")
    result = document.get("result")
    if not isinstance(result, dict):
        raise Skip("Unexpected JSON output from herdr plugin list --json")
    plugins = result.get("plugins")
    if not isinstance(plugins, list):
        raise Skip("Unexpected JSON output from herdr plugin list --json")

    parsed: dict[str, InstalledPlugin] = {}
    for entry in plugins:
        if not isinstance(entry, dict):
            continue
        plugin_id = entry.get("plugin_id")
        if not isinstance(plugin_id, str) or not plugin_id.strip():
            continue
        root = entry.get("plugin_root")
        plugin_root = root if isinstance(root, str) and root.strip() else None
        source = entry.get("source")
        commit = source.get("resolved_commit") if isinstance(source, dict) else None
        resolved_commit = commit if isinstance(commit, str) and commit.strip() else None
        raw_platforms = entry.get("platforms")
        platforms = tuple(p for p in raw_platforms if isinstance(p, str)) if isinstance(raw_platforms, list) else ()
        parsed[plugin_id] = InstalledPlugin(plugin_id, plugin_root, resolved_commit, platforms)
    return parsed


def render_subagent_panes_loader(plugin_root: str) -> str:
    """OpenCode plugin loader pointing at the Herdr plugin's entry module.

    Re-exports only the default export so OpenCode does not register the plugin twice.
    """
    root = plugin_root.rstrip("/\\")
    entry = f"{root}/{HERDR_SUBAGENT_PANES_ENTRY}"
    return (
        f"// Managed by oma-dotfile; points OpenCode at the Herdr plugin {HERDR_OH_MY_AGENT_PLUGIN_ID}.\n"
        f"export {{ default }} from {json.dumps(entry, ensure_ascii=False)};\n"
    )


def missing_reason(ctx: Context, spec: HerdrPlugin) -> str | None:
    """Why a plugin is skipped in this run, or None when all prerequisites are met."""
    if ctx.platform not in spec.platforms:
        return f"unsupported platform ({ctx.platform})"
    missing = [key for key in spec.needs_agents if key not in ctx.found]
    missing.extend(name for name in spec.needs_clis if ctx.runner.which(name) is None)
    if missing:
        return f"{', '.join(missing)} not found"
    return None


@inject
def list_plugins(runner: Runner, /) -> dict[str, InstalledPlugin]:
    """Read installed Herdr plugins with `herdr plugin list --json`."""
    return parse_installed_plugins(runner.json(["herdr", "plugin", "list", "--json"]))


@skips
def safe_list_plugins(ctx: Context) -> dict[str, InstalledPlugin]:
    """Refresh installed plugins after an install or update; warns and returns None on failure."""
    return list_plugins(ctx)


@inject
@skips
def run_mutation(runner: Runner, /, command: list[str], change: str) -> Literal["ran", "skipped"]:
    """Run a mutating herdr plugin command; in dry-run, record `change` and return 'skipped'."""
    if runner.mutate(command) is SKIPPED:
        runner.changes.append(change)
        return "skipped"
    return "ran"


@inject
@warns_on(OSError, message="Failed to write {dst} ({error}: {reason})")
def write_loader(files: Files, /, dst: Path, plugin_root: str) -> bool:
    """Write the managed OpenCode loader file without creating a backup."""
    return files.write_text(dst, render_subagent_panes_loader(plugin_root), backup=False)


def ensure_subagent_panes_loader(ctx: Context, entry: InstalledPlugin | None) -> None:
    """Write or check `<opencode>/plugins/herdr-subagent-panes.js` for herdr-oh-my-agent."""
    dst = ctx.dirs["opencode"] / HERDR_SUBAGENT_PANES_LOADER
    if entry is None or entry.plugin_root is None:
        if ctx.files.dry_run:
            ctx.runner.note_unchecked(
                str(dst),
                f"depends on installing Herdr plugin {HERDR_OH_MY_AGENT_PLUGIN_ID}",
            )
        else:
            warn(f"Herdr plugin {HERDR_OH_MY_AGENT_PLUGIN_ID} did not report a plugin_root; skipping {dst}")
        return
    with ctx.files.reporting(f"{dst} (loads {HERDR_OH_MY_AGENT_PLUGIN_ID})"):
        _ = write_loader(ctx, dst, entry.plugin_root)


@requires("herdr", skip="         Herdr plugins skipped: herdr not found")
@skips
def ensure_plugins(ctx: Context) -> None:
    """Install or update each eligible Herdr plugin and keep the OpenCode loader in sync."""
    eligible: list[tuple[str, HerdrPlugin]] = []
    for plugin_id, spec in HERDR_PLUGINS.items():
        reason = missing_reason(ctx, spec)
        if reason is not None:
            info(f"Herdr plugin {plugin_id} skipped: {reason}")
            continue
        eligible.append((plugin_id, spec))
    if not eligible:
        return

    installed = list_plugins(ctx)
    for plugin_id, spec in eligible:
        entry = installed.get(plugin_id)
        if entry is None:
            outcome = run_mutation(
                ctx,
                install_command(spec),
                f"herdr plugin {plugin_id} (not installed; would install {spec.repo})",
            )
            if outcome == "ran":
                success(f"Installed Herdr plugin: {plugin_id}")
                if plugin_id == HERDR_HEELER_PLUGIN_ID:
                    info(HEELER_PAIR_HINT)
                if plugin_id == HERDR_OH_MY_AGENT_PLUGIN_ID:
                    refreshed = safe_list_plugins(ctx)
                    if refreshed is not None:
                        ensure_subagent_panes_loader(ctx, refreshed.get(plugin_id))
            elif outcome == "skipped" and plugin_id == HERDR_OH_MY_AGENT_PLUGIN_ID:
                ensure_subagent_panes_loader(ctx, None)
            continue

        latest = skills.ls_remote_commit(ctx, plugin_source(spec))
        if latest is None:
            warn(f"Could not check latest commit for Herdr plugin {plugin_id} ({spec.repo}); keeping installed version")
            if plugin_id == HERDR_OH_MY_AGENT_PLUGIN_ID:
                ensure_subagent_panes_loader(ctx, entry)
            continue

        if entry.resolved_commit == latest:
            info(f"Herdr plugin {plugin_id} already up to date; skip")
            if plugin_id == HERDR_OH_MY_AGENT_PLUGIN_ID:
                ensure_subagent_panes_loader(ctx, entry)
            continue

        outcome = run_mutation(
            ctx,
            update_command(plugin_id),
            f"herdr plugin {plugin_id} (out of date; would update)",
        )
        if outcome == "ran":
            success(f"Updated Herdr plugin: {plugin_id}")
            if plugin_id == HERDR_OH_MY_AGENT_PLUGIN_ID:
                refreshed = safe_list_plugins(ctx)
                if refreshed is not None:
                    ensure_subagent_panes_loader(ctx, refreshed.get(plugin_id))
        elif outcome == "skipped" and plugin_id == HERDR_OH_MY_AGENT_PLUGIN_ID:
            ensure_subagent_panes_loader(ctx, entry)


class Herdr(Agent, key="herdr", label="Herdr", executable="herdr"):
    creates_dir = False  # herdr manages its own directories

    @staticmethod
    def config_dir(env: Mapping[str, str], home: Path, platform: str) -> Path:
        """Herdr's configuration directory, following platform defaults."""
        if platform == "win32" and env.get("APPDATA"):
            return Path(env["APPDATA"]) / "herdr"
        if platform != "darwin" and env.get("XDG_CONFIG_HOME"):
            return Path(env["XDG_CONFIG_HOME"]) / "herdr"
        return home / ".config" / "herdr"

    def title(self, ctx: Context) -> str:
        return "Installing Herdr plugins"

    @staticmethod
    def configure(ctx: Context, target: Path) -> None:
        ensure_plugins(ctx)
