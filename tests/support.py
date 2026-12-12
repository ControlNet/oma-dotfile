"""Shared test helpers: a Context over temporary directories, never the real home."""

from collections.abc import Iterable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
import sys
from typing import TypeVar
import unittest

from omadotfile.console import Level, use_console
from omadotfile.context import Context, Options, RepoRef

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None

ROOT = Path(__file__).resolve().parents[1]
STAMP = "20260908-120000"
T = TypeVar("T")

WINDOWS = sys.platform == "win32"


def write_cli(path: Path, script: str = "") -> Path:
    """A stand-in CLI named path.name in path.parent that PATH lookups find; returns its path.

    Running it runs `script` (Python source) with this interpreter; an empty script exits 0.
    Windows ignores shebangs and only finds names with a PATHEXT extension, so there the CLI
    is `<name>.cmd`, which runs `<name>.py` beside it.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if not WINDOWS:
        _ = path.write_text(f"#!{sys.executable}\n{script}", encoding="utf-8")
        path.chmod(0o755)
        return path
    source = path.with_name(f"{path.name}.py")
    _ = source.write_text(script, encoding="utf-8")
    return forward_cli(path, f'"{sys.executable}" "%~dp0{source.name}"')


def link_cli(path: Path, target: str) -> Path:
    """A CLI named path.name that runs the real executable `target`; returns its path."""
    if not WINDOWS:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)
        return path
    return forward_cli(path, f'"{target}"')


def forward_cli(path: Path, command: str) -> Path:
    """`<path>.cmd`, which runs command with the arguments it was given and returns its exit code."""
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = path.with_name(f"{path.name}.cmd")
    _ = cmd.write_text(f"@{command} %*\r\n", encoding="utf-8")
    return cmd


# Tests that parse the TOML the installer wrote need a real parser; Python 3.10 has none.
# The installer's own no-tomllib path is covered by test_pull_toml_fallback on every version.
requires_tomllib = unittest.skipIf(tomllib is None, "needs tomllib (Python 3.11+) to check the TOML")


@dataclass
class Recorder:
    """A Console that keeps each line with its level, for tests to read instead of stdout/stderr."""

    lines: list[tuple[Level, str]] = field(default_factory=list[tuple[Level, str]])

    def emit(self, level: Level, text: str) -> None:
        self.lines.append((level, text))

    def of(self, level: Level) -> list[str]:
        return [text for kind, text in self.lines if kind == level]

    @property
    def warnings(self) -> list[str]:
        return self.of("warn")

    @property
    def text(self) -> str:
        """Every line's text, one per line, whatever its level."""
        return "\n".join(text for _, text in self.lines)


class TestCase(unittest.TestCase):
    """unittest.TestCase with a Recorder bound as the Console for each test (self.console), so
    no test prints to the terminal; and enterContext on Python 3.10 too."""

    console: Recorder

    def run(self, result: unittest.TestResult | None = None) -> unittest.TestResult | None:
        # Around setUp, the test and its cleanups, whether or not a subclass calls super().setUp().
        with use_console(Recorder()) as self.console:
            return super().run(result)

    def assertMode(self, path: Path, mode: int) -> None:
        """path's permission bits are mode. Windows keeps only a read-only flag, so there is
        nothing to compare there."""
        if not WINDOWS:
            self.assertEqual(path.stat().st_mode & 0o777, mode)

    if sys.version_info < (3, 11):
        def enterContext(self, cm: AbstractContextManager[T]) -> T:
            result = cm.__enter__()
            self.addCleanup(cm.__exit__, None, None, None)
            return result


def make_context(home: Path, *, repo: Path = ROOT, work: Path | None = None, oauth: bool = False,
                 backup: bool = True, max_backups: int = 1, dry_run: bool = False, check: bool = False,
                 env: Mapping[str, str] | None = None,
                 found: Iterable[str] = (), dirs: Mapping[str, Path] | None = None,
                 stamp: str = STAMP, source: RepoRef = RepoRef(), platform: str = sys.platform,
                 python: str = sys.executable) -> Context:
    """A Context whose home, scratch dir and agent dirs all live under `home`.

    Agent dirs default to the ones each agent finds from `env` and `home`, as cli.main does.
    """
    from omadotfile.cli import AGENTS

    env = dict(env or {})
    if dirs is None:
        dirs = {key: agent.config_dir(env, home, platform) for key, agent in AGENTS.items()}
    return Context(
        repo=repo,
        work=work if work is not None else home / ".work",
        options=Options(oauth=oauth, backup=backup, max_backups=max_backups, dry_run=dry_run, check=check),
        env=env,
        home=home,
        python=python,
        stamp=stamp,
        source=source,
        found=frozenset(found),
        dirs=dict(dirs),
        platform=platform,
    )
