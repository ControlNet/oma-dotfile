"""Tests for --dry-run and --check: zero side effects, diffs, secret hiding, and exit codes.

All runs target temporary directories with stand-in agent CLIs and never touch the real home
directory or global git config.
"""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from omadotfile import cli
from omadotfile.agents import claude, omo_native, omp
from omadotfile.context import Context
from omadotfile.core.codec import JSON
from omadotfile.core.files import Files
from omadotfile.core.proc import Runner
from omadotfile.features import skills, wakatime
from omadotfile.console import use_console
from support import ROOT, STAMP, WINDOWS, Recorder, TestCase, link_cli, make_context, write_cli

COMMIT = "0123456789abcdef0123456789abcdef01234567"

# Stand-in CLIs keep all state inside the temp dir; identical pattern to test_install_run.py.
STUB_PRELUDE = """import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps([Path(sys.argv[0]).stem, *args]) + "\\n")
"""

# The stub CLIs run Python, which on Windows (3.10) cannot start without SYSTEMROOT.
STUB_ENV = {key: os.environ[key] for key in ("SYSTEMROOT",) if key in os.environ}

CODEX_STUB = STUB_PRELUDE + textwrap.dedent("""
    home = Path(os.environ["CODEX_HOME"])
    marker = home / ".stub-wakatime"
    if args[:2] == ["plugin", "list"]:
        installed = [{"pluginId": "codex-cli-wakatime@wakatime", "installed": True, "enabled": True}]
        print(json.dumps({"installed": installed if marker.exists() else []}))
    elif args[:3] == ["plugin", "marketplace", "list"]:
        print(json.dumps({"marketplaces": []}))
    elif args[:2] == ["plugin", "add"]:
        marker.touch()
        print("{}")
    else:
        print("{}")
""")

CLAUDE_STUB = STUB_PRELUDE + textwrap.dedent("""
    home = Path(os.environ["CLAUDE_CONFIG_DIR"])
    marker = home / ".stub-wakatime"
    if args == ["plugin", "list", "--json"]:
        entry = {"id": "claude-code-wakatime@wakatime", "enabled": True}
        print(json.dumps([entry] if marker.exists() else []))
    elif args[:3] == ["plugin", "marketplace", "list"]:
        print("[]")
    elif args[:2] == ["plugin", "install"]:
        marker.touch()
        print(json.dumps({"outcome": "ok"}))
""")

NPX_STUB = STUB_PRELUDE + textwrap.dedent("""
    source = args[3]
    agents = args[args.index("-a") + 1:args.index("-s")]
    names = args[args.index("-s") + 1:args.index("-y", args.index("-s"))]
    if names == ["*"]:
        names = ["every-skill"]
    lock_path = Path(os.environ["XDG_STATE_HOME"]) / "skills" / ".skill-lock.json"
    lock = json.loads(lock_path.read_text()) if lock_path.exists() else {"skills": {}}
    for name in names:
        dirs = [Path(os.environ["HOME"]) / ".agents" / "skills"]
        if "claude-code" in agents:
            dirs.append(Path(os.environ["CLAUDE_CONFIG_DIR"]) / "skills")
        for directory in dirs:
            (directory / name).mkdir(parents=True, exist_ok=True)
            (directory / name / "SKILL.md").write_text(name)
        lock["skills"][name] = {"source": source.partition("#")[0]}
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(json.dumps(lock))
    print(json.dumps([{"name": name, "status": "installed"} for name in names]))
""")

HERDR_STUB = STUB_PRELUDE + textwrap.dedent(f"""
    state_path = Path(os.environ["HOME"]) / ".config" / "herdr" / ".stub-plugins.json"
    plugins = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {{}}
    repo_to_id = {{
        "ZingerLittleBee/Heeler": "heeler",
        "GavinTomlins/herdr-oh-my-agent": "gavintomlins.herdr-oh-my-agent",
    }}
    if args == ["plugin", "list", "--json"]:
        print(json.dumps({{"result": {{"plugins": list(plugins.values())}}}}))
    elif args[:2] == ["plugin", "install"]:
        plugin_id = repo_to_id[args[2]]
        root = str(Path(os.environ["HOME"]) / ".config" / "herdr" / "plugins" / plugin_id)
        plugins[plugin_id] = {{
            "plugin_id": plugin_id,
            "plugin_root": root,
            "platforms": ["linux", "macos"],
            "source": {{"resolved_commit": "{COMMIT}"}},
        }}
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(plugins), encoding="utf-8")
        print("{{}}")
    elif args[:2] == ["plugin", "update"]:
        plugins[args[2]]["source"]["resolved_commit"] = "{COMMIT}"
        state_path.write_text(json.dumps(plugins), encoding="utf-8")
        print("{{}}")
""")

# Commands that read state without changing anything on disk or in global config.
def is_readonly_command(command: list[str]) -> bool:
    name = Path(command[0]).stem.lower()
    args = command[1:]
    if name == "git":
        if args[:2] == ["ls-remote"] or (args and args[0] == "ls-remote"):
            return True
        if args[:2] == ["config", "--global"] and "--get" in args:
            return True
        return False
    if name in ("codex", "claude"):
        return args[:2] == ["plugin", "list"] or args[:3] == ["plugin", "marketplace", "list"]
    if name == "herdr":
        return args[:2] == ["plugin", "list"]
    return False


def snapshot_tree(root: Path, gitconfig: Path) -> dict[str, tuple[str, bytes | None, int | None]]:
    """Every entry under root plus gitconfig: kind, file bytes (None for dirs), and mtime_ns."""
    entries: dict[str, tuple[str, bytes | None, int | None]] = {}
    if root.exists():
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root).as_posix()
            st = path.lstat()
            if path.is_symlink():
                entries[rel] = ("symlink", os.readlink(path).encode("utf-8"), st.st_mtime_ns)
            elif path.is_dir():
                entries[rel] = ("dir", None, st.st_mtime_ns)
            else:
                entries[rel] = ("file", path.read_bytes(), st.st_mtime_ns)
    if gitconfig.exists():
        st = gitconfig.lstat()
        entries["<gitconfig>"] = ("file", gitconfig.read_bytes(), st.st_mtime_ns)
    return entries


def guard_installing_commands():
    """Patch Runner.run so any installing/mutating command fails the test."""
    real_run = Runner.run

    def checked_run(self: Runner, command: list[str], *, check: bool = True,
                    timeout: float = 300) -> subprocess.CompletedProcess[str]:
        if not is_readonly_command(command):
            raise AssertionError(f"installing command ran during dry-run/check: {command!r}")
        return real_run(self, command, check=check, timeout=timeout)

    return patch.object(Runner, "run", autospec=True, side_effect=checked_run)


class ParseArgsTests(TestCase):
    def test_dry_run_and_check_flags(self):
        self.assertFalse(cli.parse_args([]).dry_run)
        self.assertFalse(cli.parse_args([]).check)
        self.assertTrue(cli.parse_args(["--dry-run"]).dry_run)
        self.assertFalse(cli.parse_args(["--dry-run"]).check)
        self.assertTrue(cli.parse_args(["--check"]).check)
        self.assertFalse(cli.parse_args(["--check"]).dry_run)

    def test_dry_run_and_check_cannot_be_combined(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            cli.parse_args(["--dry-run", "--check"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("not allowed with", err.getvalue())


class FilesDryRunTests(TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_write_and_update_record_actions_and_diffs_without_writing(self):
        files = Files(STAMP, backup=True, keep=1, dry_run=True, show_diffs=True)
        created = self.tmp / "new" / "a.txt"
        self.assertTrue(files.write_text(created, "hello\n"))
        self.assertFalse(created.exists())
        self.assertFalse(created.parent.exists())

        updated = self.tmp / "settings.json"
        updated.write_text('{"a": 1}\n', encoding="utf-8")
        before_mtime = updated.stat().st_mtime_ns
        self.assertTrue(files.update(updated, JSON, lambda d: {**d, "b": 2}))
        self.assertEqual(updated.read_text(encoding="utf-8"), '{"a": 1}\n')
        self.assertEqual(updated.stat().st_mtime_ns, before_mtime)
        self.assertEqual(list(self.tmp.glob("settings.json.bak-*")), [])

        replaced = self.tmp / "rules.md"
        replaced.write_text("old\n", encoding="utf-8")
        self.assertTrue(files.write_text(replaced, "new\n"))
        self.assertEqual(replaced.read_text(encoding="utf-8"), "old\n")

        self.assertEqual([(c.action, c.path) for c in files.changes], [
            ("create", created),
            ("update", updated),
            ("replace", replaced),
        ])
        self.assertIn("+hello", self.console.text)
        self.assertIn('+"b": 2', self.console.text.replace("  ", ""))
        self.assertIn("-old", self.console.text)
        self.assertIn("+new", self.console.text)

    def test_explicit_mode_file_never_prints_content_or_diff(self):
        key_value = "test-only-wakatime-value"  # pragma: allowlist secret
        files = Files(STAMP, backup=False, dry_run=True, show_diffs=True)
        cfg = self.tmp / ".wakatime.cfg"
        self.assertTrue(files.write_text(cfg, f"[settings]\napi_key = {key_value}\n", backup=False, mode=0o600))
        self.assertFalse(cfg.exists())
        self.assertNotIn(key_value, self.console.text)
        self.assertNotIn("@@", self.console.text)
        self.assertIn(str(cfg), self.console.text)

    def test_replace_tree_lists_only_differing_files_without_modifying(self):
        src = self.tmp / "src"
        dst = self.tmp / "dst"
        (src / "rules").mkdir(parents=True)
        (src / "rules" / "AGENTS.md").write_text("line1\nline2\n", encoding="utf-8")
        (src / "same.txt").write_text("same\n", encoding="utf-8")
        (src / "added.txt").write_text("fresh\n", encoding="utf-8")

        (dst / "rules").mkdir(parents=True)
        (dst / "rules" / "AGENTS.md").write_text("line1\nline2\nhand edit\n", encoding="utf-8")
        (dst / "same.txt").write_text("same\n", encoding="utf-8")
        (dst / "stale.txt").write_text("extra\n", encoding="utf-8")

        files = Files(STAMP, dry_run=True, show_diffs=True)
        self.assertTrue(files.replace_tree(src, dst))
        self.assertEqual([(c.action, c.path) for c in files.changes], [
            ("create", dst / "added.txt"),
            ("replace", dst / "rules" / "AGENTS.md"),
            ("remove", dst / "stale.txt"),
        ])
        # Nothing on disk changed.
        self.assertEqual((dst / "rules" / "AGENTS.md").read_text(encoding="utf-8"), "line1\nline2\nhand edit\n")
        self.assertTrue((dst / "stale.txt").exists())
        self.assertFalse((dst / "added.txt").exists())
        self.assertIn("-hand edit", self.console.text)

    def test_retire_and_remove_and_prune_do_nothing_in_dry_run(self):
        legacy = self.tmp / "opencode.json"
        legacy.write_text("{}\n", encoding="utf-8")
        old_bak = self.tmp / "opencode.json.bak-20260101-000000"
        old_bak.write_text("old\n", encoding="utf-8")
        old_dir = self.tmp / "old-skill"
        old_dir.mkdir()
        (old_dir / "SKILL.md").write_text("x\n", encoding="utf-8")

        files = Files(STAMP, backup=True, keep=1, dry_run=True, show_diffs=True)
        files.retire(legacy)
        self.assertTrue(files.remove(old_dir))
        files.prune(legacy)

        self.assertTrue(legacy.exists())
        self.assertTrue(old_bak.exists())
        self.assertTrue((old_dir / "SKILL.md").exists())
        self.assertEqual([(c.action, c.path) for c in files.changes], [
            ("retire", legacy),
            ("remove", old_dir),
        ])

    def test_binary_and_non_utf8_files_omit_diff_without_failing(self):
        files = Files(STAMP, dry_run=True, show_diffs=True)
        src = self.tmp / "bin.dat"
        dst = self.tmp / "out.dat"
        src.write_bytes(b"\x00\x01\x02binary")
        dst.write_bytes(b"caf\xe9\n")
        self.assertTrue(files.copy(src, dst))
        self.assertEqual(files.changes[0].diff, ())
        self.assertNotIn("@@", self.console.text)
        self.assertIn(f"would replace {dst}", self.console.text)

    @unittest.skipIf(WINDOWS, "POSIX mode bits are not tracked on Windows")
    def test_chmod_and_make_executable_detect_drift_without_changing_mode(self):
        cfg = self.tmp / ".wakatime.cfg"
        cfg.write_text("x\n", encoding="utf-8")
        cfg.chmod(0o644)
        hook = self.tmp / "commit-msg"
        hook.write_text("#!/bin/sh\n", encoding="utf-8")
        hook.chmod(0o644)

        files = Files(STAMP, dry_run=True, show_diffs=True)
        self.assertTrue(files.chmod(cfg, 0o600))
        self.assertTrue(files.make_executable(hook))
        self.assertMode(cfg, 0o644)
        self.assertMode(hook, 0o644)
        self.assertEqual([(c.action, c.path) for c in files.changes], [
            ("chmod", cfg),
            ("chmod", hook),
        ])


class StepGatingUnitTests(TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.tmp / "home"
        self.home.mkdir()

    def test_wakatime_dry_run_hides_key_and_does_not_chmod(self):
        key_value = "test-only-wakatime-value"  # pragma: allowlist secret
        cfg = self.home / ".wakatime.cfg"
        cfg.write_text("[settings]\napi_key = old-key\n", encoding="utf-8")
        if not WINDOWS:
            cfg.chmod(0o644)
        ctx = make_context(
            self.home,
            dry_run=True,
            env={"WAKATIME_HOME": str(self.home), "WAKATIME_API_KEY": key_value},
        )
        with use_console(Recorder()) as printed:
            wakatime.ensure_config(ctx)
        self.assertEqual(cfg.read_text(encoding="utf-8"), "[settings]\napi_key = old-key\n")
        self.assertMode(cfg, 0o644)
        self.assertNotIn(key_value, printed.text)
        self.assertNotIn("old-key", printed.text)
        self.assertIn(str(cfg), printed.text)

    def test_omo_herdr_dag_dry_run_skips_npm_pack_and_marks_unchecked(self):
        bin_dir = self.tmp / "bin"
        for tool in ("herdr", "node", "npm"):
            write_cli(bin_dir / tool)
        ctx = make_context(self.home, dry_run=True, env={"PATH": str(bin_dir), **STUB_ENV})
        with guard_installing_commands(), use_console(Recorder()) as printed:
            omo_native.ensure_herdr_dag(ctx, self.home / ".omo" / "agent", ctx.work / "omo-herdr-dag")
        self.assertIn("would run: npm pack", printed.text)
        self.assertEqual([what for what, _ in ctx.runner.unchecked], ["omo-herdr-dag"])

    def test_unmergeable_omp_config_shows_replace_diff_without_writing_or_backing_up(self):
        omp_dir = self.home / ".omp" / "agent"
        omp_dir.mkdir(parents=True)
        cfg = omp_dir / "config.yml"
        cfg.write_text("{theme: {dark: custom}}\n", encoding="utf-8")
        ctx = make_context(self.home, dry_run=True, dirs={"omp": omp_dir})
        spec = next(spec for spec in omp.Omp.files if spec.dst == "config.yml")
        with use_console(Recorder()) as printed:
            omp.Omp().install_file(ctx, spec, omp_dir)
        self.assertEqual(cfg.read_text(encoding="utf-8"), "{theme: {dark: custom}}\n")
        self.assertEqual(list(omp_dir.glob("*.bak-*")), [])
        self.assertIn("would replace", printed.text)
        self.assertIn("-{theme: {dark: custom}}", printed.text)

    def test_skills_dry_run_gates_npx_and_legacy_deletions_and_commit_writes(self):
        bin_dir = self.tmp / "bin"
        _ = write_cli(bin_dir / "npx")
        legacy_dir = self.home / ".codex" / "skills"
        stale_file = legacy_dir / "frontend-codex" / "SKILL.md"
        stale_file.parent.mkdir(parents=True)
        stale_file.write_text("old\n", encoding="utf-8")
        state_dir = self.tmp / "state"
        lock = state_dir / "skills" / ".skill-lock.json"
        lock.parent.mkdir(parents=True)
        lock.write_text(json.dumps({"skills": {"frontend-codex": {"source": "ControlNet/oma-dotfile"}}}),
                        encoding="utf-8")
        ctx = make_context(
            self.home,
            dry_run=True,
            env={"PATH": str(bin_dir), "XDG_STATE_HOME": str(state_dir), **STUB_ENV},
        )
        with guard_installing_commands(), \
                patch.object(skills, "ls_remote_commit", lambda c, source: COMMIT), \
                use_console(Recorder()) as printed:
            skills.ensure_skills(ctx, [legacy_dir])
        self.assertTrue(stale_file.is_file())
        self.assertFalse((state_dir / "skills" / skills.SKILL_COMMITS_FILE).exists())
        self.assertIn("would run: npx", printed.text)
        self.assertIn(f"would remove {stale_file.parent}", printed.text)
        self.assertEqual([what for what, _ in ctx.runner.unchecked], ["shared skills"])

    def test_claude_commit_hook_dry_run_leaves_gitconfig_unset_and_previews_files(self):
        gitconfig = self.tmp / "gitconfig"
        env = {
            "HOME": str(self.home),
            "GIT_CONFIG_GLOBAL": str(gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
            "PATH": os.environ.get("PATH", os.defpath),
        }
        ctx = make_context(self.home, dry_run=True, env=env)
        with guard_installing_commands(), use_console(Recorder()) as printed:
            claude.ensure_commit_msg_hook(ctx)
        self.assertFalse(gitconfig.exists())
        self.assertFalse((self.home / ".config" / "git" / "hooks").exists())
        self.assertIn("would run: git config --global core.hooksPath", printed.text)
        self.assertEqual(len(ctx.runner.changes), 1)
        self.assertEqual(
            [c.path.name for c in ctx.files.changes],
            ["commit-msg.py", "commit-msg"],
        )

    def test_wakatime_plugins_dry_run_skips_mkdir_and_marks_unchecked_only_when_missing(self):
        bin_dir = self.tmp / "bin"
        log = self.tmp / "stub.log"
        _ = write_cli(bin_dir / "codex", CODEX_STUB)
        env = {"PATH": str(bin_dir), "STUB_LOG": str(log), **STUB_ENV}
        codex_dir = self.home / ".codex"
        ctx = make_context(self.home, dry_run=True, env=env, found=("codex",), dirs={"codex": codex_dir})
        with guard_installing_commands(), use_console(Recorder()) as printed:
            wakatime.ensure_plugins(ctx)
        self.assertFalse(codex_dir.exists())
        self.assertIn("would run: codex plugin add", printed.text)
        self.assertEqual([what for what, _ in ctx.runner.unchecked], ["Codex WakaTime plugin"])

        # Once installed, read-only listing confirms it and nothing is unchecked.
        codex_dir.mkdir(parents=True)
        (codex_dir / ".stub-wakatime").touch()
        ctx_installed = make_context(self.home, dry_run=True, env=env, found=("codex",), dirs={"codex": codex_dir})
        with guard_installing_commands(), use_console(Recorder()) as printed2:
            wakatime.ensure_plugins(ctx_installed)
        self.assertEqual(ctx_installed.runner.unchecked, [])
        self.assertIn("already installed; skip", printed2.text)


class FullInstallDryRunAndCheckTests(TestCase):
    """End-to-end --dry-run and --check against temp HOME and temp global git config."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        for name, script in (("codex", CODEX_STUB), ("claude", CLAUDE_STUB), ("npx", NPX_STUB)):
            _ = write_cli(self.bin_dir / name, script)
        for name in ("opencode", "omo", "omp", "agy"):
            _ = write_cli(self.bin_dir / name)
        _ = link_cli(self.bin_dir / "git", shutil.which("git") or "git")
        _ = link_cli(self.bin_dir / "python3", sys.executable)
        self.log = self.root / "stub.log"
        self.gitconfig = self.root / "gitconfig"
        # All agent dir variables and HOME/USERPROFILE point inside self.home.
        self.env = {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "PATH": str(self.bin_dir),
            "GIT_CONFIG_GLOBAL": str(self.gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_STATE_HOME": str(self.home / ".local" / "state"),
            "CONFIG_DIR": str(self.home / ".config" / "opencode"),
            "CODEX_DIR": str(self.home / ".codex"),
            "CODEX_HOME": str(self.home / ".codex"),
            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
            "OMP_AGENT_DIR": str(self.home / ".omp" / "agent"),
            "OMO_CODING_AGENT_DIR": str(self.home / ".omo" / "agent"),
            "TOKSCALE_CONFIG_DIR": str(self.home / ".config" / "tokscale"),
            "WAKATIME_HOME": str(self.home),
            "STUB_LOG": str(self.log),
            "CODEX_BASE_URL": "https://gateway.example.invalid/v1",
            "CODEX_API_TOKEN": "test-token",  # pragma: allowlist secret
            "GITHUB_PERSONAL_ACCESS_TOKEN": "test-pat",  # pragma: allowlist secret
            "WAKATIME_API_KEY": "test-wakatime-value",  # pragma: allowlist secret
        }
        if WINDOWS:
            self.env |= {key: os.environ[key] for key in ("SYSTEMROOT", "COMSPEC", "PATHEXT", "TEMP", "TMP")
                         if key in os.environ}
        elif "SYSTEMROOT" in os.environ:
            self.env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        # Clear GOTIFY_NOTIFY and every *_NOTIFY_* variable from the pane's environment.
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        self.enterContext(patch.object(skills, "ls_remote_commit", lambda ctx, source: COMMIT))

    def run_cli(self, *argv: str) -> tuple[int, Context | None, Recorder]:
        printed = Recorder()
        try:
            ctx = cli.main(list(argv), repo=ROOT, env=self.env, home=self.home, console=printed)
            return 0, ctx, printed
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
            return code, None, printed

    def test_empty_home_dry_run_and_check_change_nothing_and_run_no_installers(self):
        # Also make herdr/node/npm visible so omo-herdr-dag and Herdr plugins are exercised too.
        _ = write_cli(self.bin_dir / "herdr", HERDR_STUB)
        for tool in ("node", "npm"):
            _ = write_cli(self.bin_dir / tool)
        before = snapshot_tree(self.home, self.gitconfig)

        with guard_installing_commands():
            code, _, dry_out = self.run_cli("--all", "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(snapshot_tree(self.home, self.gitconfig), before)
        self.assertIn("would run:", dry_out.text)
        self.assertNotIn("test-wakatime-value", dry_out.text)
        self.assertNotIn(str(self.home), dry_out.text)
        self.assertIn("omo-herdr-dag", dry_out.text)
        self.assertIn("shared skills", dry_out.text)
        self.assertIn("WakaTime plugin", dry_out.text)

        with guard_installing_commands():
            code, _, check_out = self.run_cli("--all", "--check")
        self.assertEqual(code, 1)
        self.assertEqual(snapshot_tree(self.home, self.gitconfig), before)
        self.assertNotIn("@@", check_out.text)
        self.assertNotIn("test-wakatime-value", check_out.text)
        self.assertIn("--oauth", check_out.text)
        self.assertIn("Not checked", check_out.text)

    def test_installed_home_dry_run_and_check_change_nothing(self):
        # Real install into the temp HOME first.
        code, _, _ = self.run_cli("--all")
        self.assertEqual(code, 0)
        before = snapshot_tree(self.home, self.gitconfig)

        with guard_installing_commands():
            code, _, _ = self.run_cli("--all", "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(snapshot_tree(self.home, self.gitconfig), before)

        with guard_installing_commands():
            code, _, check_out = self.run_cli("--all", "--check")
        self.assertEqual(code, 0)
        self.assertEqual(snapshot_tree(self.home, self.gitconfig), before)
        self.assertIn("in sync", check_out.text.lower())

        # Mode mismatch (--oauth on a gateway install) previews diffs and fails --check without writing.
        with guard_installing_commands():
            code, _, _ = self.run_cli("--all", "--oauth", "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(snapshot_tree(self.home, self.gitconfig), before)

        with guard_installing_commands():
            code, _, oauth_check = self.run_cli("--all", "--oauth", "--check")
        self.assertEqual(code, 1)
        self.assertEqual(snapshot_tree(self.home, self.gitconfig), before)
        self.assertIn("--oauth", oauth_check.text)

    def test_check_reports_unchecked_steps_instead_of_plain_in_sync(self):
        # Install with herdr present so its plugins are in sync, then expose node/npm so
        # omo-herdr-dag hits npm pack and cannot be checked.
        _ = write_cli(self.bin_dir / "herdr", HERDR_STUB)
        code, _, _ = self.run_cli("--all")
        self.assertEqual(code, 0)
        for tool in ("node", "npm"):
            _ = write_cli(self.bin_dir / tool)
        before = snapshot_tree(self.home, self.gitconfig)

        with guard_installing_commands():
            code, _, check_out = self.run_cli("--all", "--check")
        self.assertEqual(code, 0)
        self.assertEqual(snapshot_tree(self.home, self.gitconfig), before)
        self.assertIn("omo-herdr-dag", check_out.text)
        self.assertNotIn("Everything is in sync", check_out.text)

    def test_hand_edit_to_agy_rules_fails_check_and_appears_in_dry_run_diff(self):
        code, _, _ = self.run_cli("--all")
        self.assertEqual(code, 0)

        with guard_installing_commands():
            code, _, _ = self.run_cli("--all", "--check")
        self.assertEqual(code, 0)

        agy_rules = self.home / ".gemini" / "config" / "plugins" / "oma-dotfile" / "rules" / "AGENTS.md"
        added_line = "# accidental hand edit in agy rules"
        agy_rules.write_text(agy_rules.read_text(encoding="utf-8") + f"\n{added_line}\n", encoding="utf-8")
        edited = snapshot_tree(self.home, self.gitconfig)

        with guard_installing_commands():
            code, _, check_out = self.run_cli("--all", "--check")
        self.assertEqual(code, 1)
        self.assertIn("plugins/oma-dotfile/rules/AGENTS.md", check_out.text.replace("\\", "/"))
        self.assertNotIn(added_line, check_out.text)
        self.assertNotIn("@@", check_out.text)
        self.assertEqual(snapshot_tree(self.home, self.gitconfig), edited)

        with guard_installing_commands():
            code, _, dry_out = self.run_cli("--all", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn(f"-{added_line}", dry_out.text)
        self.assertEqual(snapshot_tree(self.home, self.gitconfig), edited)

    def test_exit_status_through_module_and_pull_py(self):
        # Install first without npx/codex/claude on PATH so subprocesses need no network.
        sub_bin = self.root / "sub_bin"
        sub_bin.mkdir()
        _ = link_cli(sub_bin / "git", shutil.which("git") or "git")
        _ = link_cli(sub_bin / "python3", sys.executable)
        sub_env = {**self.env, "PATH": str(sub_bin)}

        install = subprocess.run(
            [sys.executable, "-m", "omadotfile", "--all"],
            cwd=ROOT, env=sub_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(install.returncode, 0, install.stderr)

        def run_both(*extra: str) -> tuple[subprocess.CompletedProcess[str], subprocess.CompletedProcess[str]]:
            mod = subprocess.run(
                [sys.executable, "-m", "omadotfile", "--all", *extra],
                cwd=ROOT, env=sub_env, capture_output=True, text=True, check=False,
            )
            piped = subprocess.run(
                [sys.executable, "-", "--repo", str(ROOT), "--all", *extra],
                input=(ROOT / "pull.py").read_text(encoding="utf-8"),
                env=sub_env, capture_output=True, text=True, check=False,
            )
            return mod, piped

        mod, piped = run_both("--check")
        self.assertEqual(mod.returncode, 0, mod.stdout + mod.stderr)
        self.assertEqual(piped.returncode, 0, piped.stdout + piped.stderr)

        agy_rules = self.home / ".gemini" / "config" / "plugins" / "oma-dotfile" / "rules" / "AGENTS.md"
        agy_rules.write_text(agy_rules.read_text(encoding="utf-8") + "\n# drift\n", encoding="utf-8")

        mod, piped = run_both("--check")
        self.assertEqual(mod.returncode, 1)
        self.assertEqual(piped.returncode, 1)
        self.assertIn("rules/AGENTS.md", (mod.stdout + mod.stderr).replace("\\", "/"))
        self.assertIn("rules/AGENTS.md", (piped.stdout + piped.stderr).replace("\\", "/"))


if __name__ == "__main__":
    unittest.main()
