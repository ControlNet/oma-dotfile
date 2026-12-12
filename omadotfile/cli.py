"""Entry point: detect the agents, then run each install step in order."""

import argparse
from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory, gettempdir

from omadotfile.agents.agy import Antigravity
from omadotfile.agents.base import Agent
from omadotfile.agents.claude import Claude
from omadotfile.agents.codex import Codex
from omadotfile.agents.herdr import Herdr
from omadotfile.agents.omo import OmoConfig
from omadotfile.agents.omo_native import OmoNative
from omadotfile.agents.omp import Omp
from omadotfile.agents.opencode import OpenCode
from omadotfile.agents.tokscale import Tokscale
from omadotfile.console import (BANNER, Console, HomeAsTilde, WarningsOnly, current_console, error, info,
                                item, line, step, success, use_console, warn)
from omadotfile.constants import GATEWAY_ENV_VARS, REQUIRED_ENV_VARS, REQUIRED_REPO_FILES
from omadotfile.context import Context, Options, RepoRef
from omadotfile.features.skills import install_shared_skills
from omadotfile.features.wakatime import configure_wakatime
from omadotfile.step import Step

# One instance per agent, in the order agents are detected and reported.
AGENTS: dict[str, Agent] = {agent.key: agent for agent in (
    OpenCode(), OmoNative(), Omp(), Codex(), Claude(), Antigravity(), Tokscale(), Herdr(),
)}

# The install steps, run in this order and numbered from 1.
STEPS: tuple[Step, ...] = (
    AGENTS["opencode"],
    OmoConfig(),
    AGENTS["omo"],
    AGENTS["omp"],
    AGENTS["codex"],
    configure_wakatime,
    AGENTS["claude"],
    AGENTS["agy"],
    AGENTS["tokscale"],
    AGENTS["herdr"],
    install_shared_skills,
)

# What to run after --oauth to log in to each agent.
OAUTH_LOGINS = {
    "codex": "codex login",
    "opencode": "opencode auth login --provider openai",
    "omo": "omo /login chatgpt-subscription",
    "omp": "OMP /login openai-codex",
}


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Sync agent configurations from GitHub.")
    parser.add_argument("--oauth", action="store_true",
                        help="Use native OpenAI OAuth routing; log in separately in each agent.")
    parser.add_argument("--all", dest="install_all", action="store_true",
                        help="Install every target even if its agent is not detected.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="Show what would change without modifying any files or global config.")
    mode.add_argument("--check", action="store_true",
                      help="List paths that differ without diffs; exit 1 if anything would change.")
    return parser.parse_args(argv)


def warn_missing_required_env_vars(env: Mapping[str, str], oauth: bool = False) -> None:
    missing = [
        name for name in REQUIRED_ENV_VARS
        if not (oauth and name in GATEWAY_ENV_VARS) and not env.get(name, "").strip()
    ]
    if not missing:
        info("All required environment variables are present")
        return

    info("Missing required environment variables from README:")
    for name in missing:
        info(f"  - {name}")
    info("Script will continue, but related features may not work as expected.")


def detect_agents(env: Mapping[str, str], home: Path, platform: str, force: bool = False) -> frozenset[str]:
    """Keys of the agents whose software is present, so only their config gets installed."""
    return frozenset(key for key, agent in AGENTS.items() if force or agent.detect(env, home, platform))


def report_agents(found: frozenset[str], forced: bool = False) -> None:
    """Show which agents were detected and which are skipped as not installed."""
    if forced:
        info("Installing every target without detection (--all)")
        return
    detected = [agent.label for key, agent in AGENTS.items() if key in found]
    missing = [agent.label for key, agent in AGENTS.items() if key not in found]
    info(f"Detected: {', '.join(detected)}" if detected else "Detected: nothing")
    if missing:
        warn(f"Not installed, skipping: {', '.join(missing)}")
        info("Use --all (or INSTALL_ALL=1) to install these anyway.")


def done_notes(ctx: Context) -> list[str]:
    """What to do next and where the backups are, one line each."""
    notes = []
    if ctx.options.oauth:
        notes.append("OAuth routing installed; model IDs and reasoning levels are unchanged.")
        logins = [command for key, command in OAUTH_LOGINS.items() if key in ctx.found]
        if logins:
            notes.append(f"Log in with: {'; '.join(logins)}")
    notes.append(f"Timestamp: {ctx.stamp}")
    if ctx.options.backup:
        notes.append(f"Backups: *.bak-{ctx.stamp} (keep last {ctx.options.max_backups} per file)")
    return notes


def mode_hint(oauth: bool) -> str:
    other = "without --oauth" if oauth else "with --oauth"
    return f"Note: results depend on --oauth; if installed {other}, rerun {other}."


def report_done(ctx: Context) -> None:
    line()
    success("Installation complete!")
    for note in done_notes(ctx):
        info(note)


def report_dry_run(ctx: Context) -> None:
    line()
    diffs = len(ctx.files.changes) + len(ctx.runner.changes)
    unchecked = ctx.runner.unchecked
    if diffs:
        info(f"Dry run complete: {diffs} change{'s' * (diffs != 1)} would be made; nothing was modified.")
        info(mode_hint(ctx.options.oauth))
    elif unchecked:
        info("Dry run complete: checked files match, but some steps were not checked; nothing was modified.")
    else:
        success("Dry run complete: everything is in sync; nothing was modified.")
    if unchecked:
        info("Not checked:")
        for what, reason in unchecked:
            item(f"{what} ({reason})")


def report_check(ctx: Context) -> bool:
    """List differing paths and unchecked steps for --check; return whether anything differs."""
    diffs = list(dict.fromkeys([*(str(change.path) for change in ctx.files.changes), *ctx.runner.changes]))
    unchecked = ctx.runner.unchecked
    if diffs:
        info("Differences found:")
        for entry in diffs:
            item(entry)
        info(mode_hint(ctx.options.oauth))
    if unchecked:
        heading = "Not checked:" if diffs else "Checked files match, but some steps were not checked:"
        info(heading)
        for what, reason in unchecked:
            item(f"{what} ({reason})")
    if not diffs and not unchecked:
        success("Everything is in sync.")
    return bool(diffs)


def run_steps(ctx: Context) -> None:
    total = len(STEPS)
    for number, current in enumerate(STEPS, start=1):
        enabled = current.enabled(ctx)
        if ctx.options.check:
            if enabled:
                current.run(ctx)
        elif step(f"{number}/{total}", current.title(ctx), enabled,
                  "" if enabled else current.skip_reason(ctx)):
            current.run(ctx)


def main(argv: Sequence[str] | None = None, repo: Path | None = None,
         env: Mapping[str, str] | None = None, home: Path | None = None,
         console: Console | None = None) -> Context:
    """Install from the checkout at repo (by default, the one this package is in).

    The composition root: the only reader of the process's env, home, platform and
    interpreter. Output goes to `console` if given, else to the Console already bound
    (the Terminal unless a caller bound another), with the home directory written as `~`.
    """
    home = Path.home() if home is None else home
    with use_console(HomeAsTilde(current_console() if console is None else console, home)):
        return install(parse_args(argv), repo, env, home)


def install(args: argparse.Namespace, repo: Path | None, env: Mapping[str, str] | None,
            home: Path) -> Context:
    env = dict(os.environ if env is None else env)
    repo = Path(__file__).resolve().parent.parent if repo is None else repo
    options = Options.from_env(env, oauth=args.oauth, install_all=args.install_all,
                               dry_run=args.dry_run, check=args.check)

    if not options.check:
        line(BANNER)
        if options.dry_run:
            info("Dry run: no files or settings will be changed.")
        warn_missing_required_env_vars(env, oauth=options.oauth)
    found = detect_agents(env, home, sys.platform, force=options.install_all)
    if not options.check:
        report_agents(found, forced=options.install_all)
        if not repo.resolve().is_relative_to(Path(gettempdir()).resolve()):
            info(f"Using repository: {repo}")  # not pull.py's temporary clone, whose path says nothing
    for name in REQUIRED_REPO_FILES:
        if not (repo / name).is_file():
            error(f"Required repository file is missing: {name}")
            sys.exit(1)

    with TemporaryDirectory() as work:
        ctx = Context(
            repo=repo,
            work=Path(work),
            options=options,
            env=env,
            home=home,
            python=sys.executable or "python3",
            source=RepoRef.from_env(env),
            found=found,
            dirs={key: agent.config_dir(env, home, sys.platform) for key, agent in AGENTS.items()},
            platform=sys.platform,
        )
        if options.check:
            with use_console(WarningsOnly(current_console())):
                run_steps(ctx)
        else:
            run_steps(ctx)
    if options.check:
        if report_check(ctx):
            sys.exit(1)
    elif options.dry_run:
        report_dry_run(ctx)
    else:
        report_done(ctx)
    return ctx
