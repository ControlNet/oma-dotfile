"""Herdr plugin management tests.

All runs use synthetic temporary HOMEs and stand-in `herdr`, `git`, and `bun` executables on
PATH; the real HOME, real Herdr installation, and network are never touched.
"""

import json
import os
from pathlib import Path
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from omadotfile import cli, constants
from omadotfile.agents import herdr
from omadotfile.agents.herdr import Herdr, InstalledPlugin
from omadotfile.console import use_console
from omadotfile.core.errors import Skip
from omadotfile.features.skills import install_shared_skills
from support import ROOT, WINDOWS, Recorder, TestCase, make_context, write_cli

OLD_COMMIT = "1111111111111111111111111111111111111111"
NEW_COMMIT = "2222222222222222222222222222222222222222"
OTHER_COMMIT = "3333333333333333333333333333333333333333"

HEELER_ID = "heeler"
OH_MY_AGENT_ID = "gavintomlins.herdr-oh-my-agent"

# Python 3.10 on Windows cannot start without SYSTEMROOT; cmd.exe/which need the rest.
BASE_ENV = {
    key: os.environ[key]
    for key in (("SYSTEMROOT", "COMSPEC", "PATHEXT", "TEMP", "TMP") if WINDOWS else ("SYSTEMROOT",))
    if key in os.environ
}

STUB_PRELUDE = """import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps([Path(sys.argv[0]).stem, *args]) + "\\n")
"""

# Stand-in `herdr` CLI keeping installed plugin state in $HERDR_STATE (a JSON file).
# Supports `plugin list --json`, `plugin install <repo> [--ref <ref>] --yes`, and
# `plugin update <id> --yes`. Can simulate failures or changing plugin_root on update.
HERDR_STUB = STUB_PRELUDE + textwrap.dedent("""
    state_path = Path(os.environ["HERDR_STATE"])
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    plugins = state.setdefault("plugins", {})
    roots = Path(os.environ["HERDR_PLUGINS_ROOT"])
    commits = state.get("remote_commits", {})
    fail_on = state.get("fail_on", [])

    def should_fail(key):
        return key in fail_on

    if args == ["plugin", "list", "--json"]:
        if should_fail("list"):
            sys.exit(1)
        print(json.dumps({"id": "cli:plugin", "type": "plugin_list", "result": {"plugins": list(plugins.values())}}))
    elif args[:2] == ["plugin", "install"]:
        repo = args[2]
        if should_fail(f"install:{repo}") or should_fail("install"):
            sys.exit(1)
        ref = args[args.index("--ref") + 1] if "--ref" in args else None
        plugin_id = state["repo_to_id"][repo]
        gen = state.get("next_gen", 1)
        state["next_gen"] = gen + 1
        plugin_root = str(roots / f"{plugin_id}-gen{gen}")
        source = {"kind": "github", "resolved_commit": commits.get(repo, "")}
        if ref is not None:
            source["requested_ref"] = ref
        plugins[plugin_id] = {
            "plugin_id": plugin_id,
            "plugin_root": plugin_root,
            "platforms": ["linux", "macos"],
            "source": source,
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")
        print(json.dumps({"ok": True}))
    elif args[:2] == ["plugin", "update"]:
        plugin_id = args[2]
        if should_fail(f"update:{plugin_id}") or should_fail("update"):
            sys.exit(1)
        entry = plugins[plugin_id]
        repo = state["id_to_repo"][plugin_id]
        if state.get("rotate_root_on_update", False):
            gen = state.get("next_gen", 2)
            state["next_gen"] = gen + 1
            entry["plugin_root"] = str(roots / f"{plugin_id}-gen{gen}")
        entry["source"]["resolved_commit"] = commits.get(repo, "")
        state_path.write_text(json.dumps(state), encoding="utf-8")
        print(json.dumps({"ok": True}))
    else:
        sys.exit(2)
""")

# Stand-in `git` CLI answering `git ls-remote <url> <ref>` from $GIT_REFS (a JSON file).
GIT_STUB = STUB_PRELUDE + textwrap.dedent("""
    if args and args[0] == "ls-remote":
        refs_path = Path(os.environ["GIT_REFS"])
        refs = json.loads(refs_path.read_text(encoding="utf-8")) if refs_path.exists() else {}
        url = args[1]
        ref = args[2] if len(args) > 2 else "HEAD"
        reply = refs.get(f"{url} {ref}")
        if reply is None:
            sys.exit(128)
        sys.stdout.write(reply)
    elif args[:2] == ["config", "--global"] and "--get" in args:
        sys.exit(1)
    else:
        sys.exit(0)
""")


class PureHerdrHelpersTests(TestCase):
    def test_catalog_entries_match_expected_plugins_and_requirements(self):
        self.assertIn(HEELER_ID, constants.HERDR_PLUGINS)
        self.assertIn(OH_MY_AGENT_ID, constants.HERDR_PLUGINS)
        heeler = constants.HERDR_PLUGINS[HEELER_ID]
        oma = constants.HERDR_PLUGINS[OH_MY_AGENT_ID]
        self.assertEqual((heeler.repo, heeler.ref), ("ZingerLittleBee/Heeler", "plugin"))
        self.assertEqual((heeler.needs_agents, heeler.needs_clis), ((), ()))
        self.assertEqual((oma.repo, oma.ref), ("GavinTomlins/herdr-oh-my-agent", None))
        self.assertEqual((oma.needs_agents, oma.needs_clis), (("opencode",), ("bun",)))
        self.assertEqual(heeler.platforms, ("linux", "darwin"))
        self.assertEqual(oma.platforms, ("linux", "darwin"))

    def test_install_and_update_commands(self):
        self.assertEqual(
            herdr.install_command(constants.HERDR_PLUGINS[HEELER_ID]),
            ["herdr", "plugin", "install", "ZingerLittleBee/Heeler", "--ref", "plugin", "--yes"],
        )
        self.assertEqual(
            herdr.install_command(constants.HERDR_PLUGINS[OH_MY_AGENT_ID]),
            ["herdr", "plugin", "install", "GavinTomlins/herdr-oh-my-agent", "--yes"],
        )
        self.assertEqual(
            herdr.update_command(HEELER_ID),
            ["herdr", "plugin", "update", HEELER_ID, "--yes"],
        )

    def test_parse_installed_plugins_extracts_fields_and_rejects_bad_shapes(self):
        doc = {
            "result": {
                "plugins": [
                    {
                        "plugin_id": HEELER_ID,
                        "plugin_root": "/p/heeler",
                        "platforms": ["linux", "macos"],
                        "source": {"resolved_commit": OLD_COMMIT},
                    },
                    {
                        "plugin_id": OH_MY_AGENT_ID,
                        "plugin_root": "/p/oma",
                        "platforms": ["macos", "linux"],
                        "source": None,
                    },
                    {"plugin_id": ""},  # ignored
                    "not-a-dict",  # ignored
                ]
            }
        }
        parsed = herdr.parse_installed_plugins(doc)
        self.assertEqual(parsed, {
            HEELER_ID: InstalledPlugin(HEELER_ID, "/p/heeler", OLD_COMMIT, ("linux", "macos")),
            OH_MY_AGENT_ID: InstalledPlugin(OH_MY_AGENT_ID, "/p/oma", None, ("macos", "linux")),
        })
        for bad in (None, [], {}, {"result": None}, {"result": {}}, {"result": {"plugins": {}}}):
            with self.subTest(bad=bad), self.assertRaises(Skip):
                herdr.parse_installed_plugins(bad)

    def test_render_subagent_panes_loader_uses_json_escaped_default_export_only(self):
        rendered = herdr.render_subagent_panes_loader('/opt/herdr/dir with "quotes"/plugin/')
        lines = rendered.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("// "))
        self.assertIn("oma-dotfile", lines[0])
        self.assertEqual(
            lines[1],
            'export { default } from "/opt/herdr/dir with \\"quotes\\"/plugin/packages/herdr-subagent-panes/index.ts";',
        )
        self.assertTrue(rendered.endswith("\n"))

    def test_config_dir_follows_platform_defaults(self):
        home = Path("/h")
        self.assertEqual(Herdr.config_dir({}, home, "linux"), home / ".config" / "herdr")
        self.assertEqual(Herdr.config_dir({"XDG_CONFIG_HOME": "/xdg"}, home, "linux"), Path("/xdg/herdr"))
        self.assertEqual(Herdr.config_dir({"XDG_CONFIG_HOME": "/xdg"}, home, "darwin"), home / ".config" / "herdr")
        self.assertEqual(Herdr.config_dir({"APPDATA": "/appdata"}, home, "win32"), Path("/appdata/herdr"))

    def test_herdr_step_is_registered_immediately_before_shared_skills(self):
        self.assertIn("herdr", cli.AGENTS)
        self.assertIsInstance(cli.AGENTS["herdr"], Herdr)
        herdr_index = cli.STEPS.index(cli.AGENTS["herdr"])
        skills_index = cli.STEPS.index(install_shared_skills)
        self.assertEqual(herdr_index + 1, skills_index)


class HerdrPluginsStubTests(TestCase):
    """Tests driving real subprocesses against stub `herdr`, `git`, and `bun` on PATH."""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        self.log = self.tmp / "stub.log"
        self.herdr_state = self.tmp / "herdr-state.json"
        self.git_refs = self.tmp / "git-refs.json"
        self.plugins_root = self.tmp / "herdr-plugins"
        self.opencode_dir = self.home / ".config" / "opencode"

        self.write_stub("herdr", HERDR_STUB)
        self.write_stub("git", GIT_STUB)
        self.write_stub("bun")

        self.set_state(plugins={}, remote_commits={
            "ZingerLittleBee/Heeler": NEW_COMMIT,
            "GavinTomlins/herdr-oh-my-agent": OTHER_COMMIT,
        })
        self.set_git_refs({
            "https://github.com/ZingerLittleBee/Heeler.git plugin": f"{NEW_COMMIT}\trefs/heads/plugin\n",
            "https://github.com/GavinTomlins/herdr-oh-my-agent.git HEAD": f"{OTHER_COMMIT}\tHEAD\n",
        })

    def write_stub(self, name: str, script: str = "") -> Path:
        return write_cli(self.bin_dir / name, script)

    def remove_stub(self, name: str) -> None:
        for candidate in (self.bin_dir / name, self.bin_dir / f"{name}.cmd", self.bin_dir / f"{name}.py"):
            if candidate.exists():
                candidate.unlink()

    def set_state(self, **overrides: object) -> None:
        base = {
            "plugins": {},
            "repo_to_id": {
                "ZingerLittleBee/Heeler": HEELER_ID,
                "GavinTomlins/herdr-oh-my-agent": OH_MY_AGENT_ID,
            },
            "id_to_repo": {
                HEELER_ID: "ZingerLittleBee/Heeler",
                OH_MY_AGENT_ID: "GavinTomlins/herdr-oh-my-agent",
            },
            "remote_commits": {
                "ZingerLittleBee/Heeler": NEW_COMMIT,
                "GavinTomlins/herdr-oh-my-agent": OTHER_COMMIT,
            },
            "next_gen": 1,
        }
        base.update(overrides)
        self.herdr_state.write_text(json.dumps(base), encoding="utf-8")

    def read_state(self) -> dict:
        return json.loads(self.herdr_state.read_text(encoding="utf-8"))

    def set_git_refs(self, refs: dict[str, str]) -> None:
        self.git_refs.write_text(json.dumps(refs), encoding="utf-8")

    def env(self) -> dict[str, str]:
        return {
            **BASE_ENV,
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "PATH": str(self.bin_dir),
            "STUB_LOG": str(self.log),
            "HERDR_STATE": str(self.herdr_state),
            "HERDR_PLUGINS_ROOT": str(self.plugins_root),
            "GIT_REFS": str(self.git_refs),
            "CONFIG_DIR": str(self.opencode_dir),
        }

    def calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def clear_log(self) -> None:
        if self.log.exists():
            self.log.unlink()

    def make_ctx(self, *, found=("herdr", "opencode"), dry_run: bool = False,
                 check: bool = False, platform: str = "linux"):
        return make_context(
            self.home,
            env=self.env(),
            found=found,
            dry_run=dry_run,
            check=check,
            platform=platform,
        )

    def loader_path(self) -> Path:
        return self.opencode_dir / "plugins" / "herdr-subagent-panes.js"

    def test_not_installed_installs_heeler_with_ref_and_oh_my_agent_without_ref(self):
        ctx = self.make_ctx()
        with use_console(Recorder()) as printed:
            Herdr().run(ctx)

        herdr_calls = [c for c in self.calls() if c[0] == "herdr"]
        self.assertEqual(herdr_calls, [
            ["herdr", "plugin", "list", "--json"],
            ["herdr", "plugin", "install", "ZingerLittleBee/Heeler", "--ref", "plugin", "--yes"],
            ["herdr", "plugin", "list", "--json"],
            ["herdr", "plugin", "install", "GavinTomlins/herdr-oh-my-agent", "--yes"],
            ["herdr", "plugin", "list", "--json"],
        ])
        # Never invokes heeler.pair or register.
        self.assertFalse([c for c in herdr_calls if "action" in c or "pair" in c or "register" in c])
        # Prints the pairing hint once after heeler is installed.
        pair_lines = [line for line in printed.of("info") if "herdr plugin action invoke heeler.pair" in line]
        self.assertEqual(len(pair_lines), 1)
        # Writes OpenCode loader pointing at the plugin_root returned after install.
        installed_root = self.read_state()["plugins"][OH_MY_AGENT_ID]["plugin_root"]
        self.assertTrue(self.loader_path().is_file())
        self.assertEqual(
            self.loader_path().read_text(encoding="utf-8"),
            herdr.render_subagent_panes_loader(installed_root),
        )
        # Never writes opencode.json or opencode.jsonc.
        self.assertFalse((self.opencode_dir / "opencode.json").exists())
        self.assertFalse((self.opencode_dir / "opencode.jsonc").exists())

    def test_up_to_date_runs_no_install_or_update_and_is_quiet(self):
        root_oma = str(self.plugins_root / "oma-v1")
        self.set_state(plugins={
            HEELER_ID: {
                "plugin_id": HEELER_ID,
                "plugin_root": str(self.plugins_root / "heeler-v1"),
                "platforms": ["linux", "macos"],
                "source": {"resolved_commit": NEW_COMMIT},
            },
            OH_MY_AGENT_ID: {
                "plugin_id": OH_MY_AGENT_ID,
                "plugin_root": root_oma,
                "platforms": ["linux", "macos"],
                "source": {"resolved_commit": OTHER_COMMIT},
            },
        })
        self.loader_path().parent.mkdir(parents=True, exist_ok=True)
        self.loader_path().write_text(herdr.render_subagent_panes_loader(root_oma), encoding="utf-8", newline="\n")

        ctx = self.make_ctx()
        with use_console(Recorder()) as printed:
            Herdr().run(ctx)

        herdr_calls = [c for c in self.calls() if c[0] == "herdr"]
        self.assertEqual(herdr_calls, [["herdr", "plugin", "list", "--json"]])
        self.assertEqual(ctx.files.changed, [])
        self.assertEqual(printed.of("item"), [])
        self.assertEqual(printed.of("success"), [])
        self.assertEqual(printed.warnings, [])
        self.assertIn(f"Herdr plugin {HEELER_ID} already up to date; skip", printed.of("info"))
        self.assertIn(f"Herdr plugin {OH_MY_AGENT_ID} already up to date; skip", printed.of("info"))

    def test_outdated_updates_plugins_and_rewrites_loader_when_plugin_root_changes(self):
        old_root = str(self.plugins_root / "oma-gen1")
        self.set_state(
            plugins={
                HEELER_ID: {
                    "plugin_id": HEELER_ID,
                    "plugin_root": str(self.plugins_root / "heeler-gen1"),
                    "platforms": ["linux", "macos"],
                    "source": {"resolved_commit": OLD_COMMIT},
                },
                OH_MY_AGENT_ID: {
                    "plugin_id": OH_MY_AGENT_ID,
                    "plugin_root": old_root,
                    "platforms": ["linux", "macos"],
                    "source": {"resolved_commit": OLD_COMMIT},
                },
            },
            rotate_root_on_update=True,
            next_gen=2,
        )
        self.loader_path().parent.mkdir(parents=True, exist_ok=True)
        self.loader_path().write_text(herdr.render_subagent_panes_loader(old_root), encoding="utf-8", newline="\n")

        ctx = self.make_ctx()
        with use_console(Recorder()):
            Herdr().run(ctx)

        herdr_calls = [c for c in self.calls() if c[0] == "herdr"]
        self.assertEqual(herdr_calls, [
            ["herdr", "plugin", "list", "--json"],
            ["herdr", "plugin", "update", HEELER_ID, "--yes"],
            ["herdr", "plugin", "list", "--json"],
            ["herdr", "plugin", "update", OH_MY_AGENT_ID, "--yes"],
            ["herdr", "plugin", "list", "--json"],
        ])
        new_root = self.read_state()["plugins"][OH_MY_AGENT_ID]["plugin_root"]
        self.assertNotEqual(new_root, old_root)
        self.assertEqual(
            self.loader_path().read_text(encoding="utf-8"),
            herdr.render_subagent_panes_loader(new_root),
        )
        # Managed loader file leaves no backup behind.
        self.assertEqual(list(self.loader_path().parent.glob("*.bak-*")), [])

    def test_loader_is_rewritten_when_plugin_root_changed_even_if_commit_is_current(self):
        old_root = str(self.plugins_root / "oma-old")
        new_root = str(self.plugins_root / "oma-new")
        self.set_state(plugins={
            HEELER_ID: {
                "plugin_id": HEELER_ID,
                "plugin_root": str(self.plugins_root / "heeler-v1"),
                "platforms": ["linux", "macos"],
                "source": {"resolved_commit": NEW_COMMIT},
            },
            OH_MY_AGENT_ID: {
                "plugin_id": OH_MY_AGENT_ID,
                "plugin_root": new_root,
                "platforms": ["linux", "macos"],
                "source": {"resolved_commit": OTHER_COMMIT},
            },
        })
        self.loader_path().parent.mkdir(parents=True, exist_ok=True)
        self.loader_path().write_text(herdr.render_subagent_panes_loader(old_root), encoding="utf-8", newline="\n")

        ctx = self.make_ctx()
        Herdr().run(ctx)

        self.assertEqual(
            self.loader_path().read_text(encoding="utf-8"),
            herdr.render_subagent_panes_loader(new_root),
        )
        self.assertEqual(ctx.files.changed, [self.loader_path()])

    def test_ls_remote_failure_keeps_installed_plugin_and_warns(self):
        root_oma = str(self.plugins_root / "oma-v1")
        self.set_state(plugins={
            HEELER_ID: {
                "plugin_id": HEELER_ID,
                "plugin_root": str(self.plugins_root / "heeler-v1"),
                "platforms": ["linux", "macos"],
                "source": {"resolved_commit": OLD_COMMIT},
            },
            OH_MY_AGENT_ID: {
                "plugin_id": OH_MY_AGENT_ID,
                "plugin_root": root_oma,
                "platforms": ["linux", "macos"],
                "source": {"resolved_commit": OLD_COMMIT},
            },
        })
        self.set_git_refs({})  # git ls-remote exits 128 for both

        ctx = self.make_ctx()
        with use_console(Recorder()) as printed:
            Herdr().run(ctx)

        herdr_calls = [c for c in self.calls() if c[0] == "herdr"]
        self.assertEqual(herdr_calls, [["herdr", "plugin", "list", "--json"]])
        self.assertEqual(len(printed.warnings), 2)
        self.assertTrue(any(HEELER_ID in w for w in printed.warnings))
        self.assertTrue(any(OH_MY_AGENT_ID in w for w in printed.warnings))
        # Loader is still synced to the existing installed plugin_root.
        self.assertEqual(
            self.loader_path().read_text(encoding="utf-8"),
            herdr.render_subagent_panes_loader(root_oma),
        )

    def test_oh_my_agent_skipped_without_opencode(self):
        ctx = self.make_ctx(found=("herdr",))
        with use_console(Recorder()) as printed:
            Herdr().run(ctx)

        herdr_calls = [c for c in self.calls() if c[0] == "herdr"]
        self.assertEqual(herdr_calls, [
            ["herdr", "plugin", "list", "--json"],
            ["herdr", "plugin", "install", "ZingerLittleBee/Heeler", "--ref", "plugin", "--yes"],
            ["herdr", "plugin", "list", "--json"],
        ])
        self.assertFalse(self.loader_path().exists())
        skip_lines = [line for line in printed.of("info") if OH_MY_AGENT_ID in line and "opencode" in line]
        self.assertEqual(len(skip_lines), 1)
        self.assertEqual(printed.warnings, [])

    def test_oh_my_agent_skipped_without_bun(self):
        self.remove_stub("bun")
        ctx = self.make_ctx(found=("herdr", "opencode"))
        with use_console(Recorder()) as printed:
            Herdr().run(ctx)

        herdr_calls = [c for c in self.calls() if c[0] == "herdr"]
        self.assertEqual(herdr_calls, [
            ["herdr", "plugin", "list", "--json"],
            ["herdr", "plugin", "install", "ZingerLittleBee/Heeler", "--ref", "plugin", "--yes"],
            ["herdr", "plugin", "list", "--json"],
        ])
        self.assertFalse(self.loader_path().exists())
        skip_lines = [line for line in printed.of("info") if OH_MY_AGENT_ID in line and "bun" in line]
        self.assertEqual(len(skip_lines), 1)
        self.assertEqual(printed.warnings, [])

    def test_win32_skips_both_plugins_without_running_herdr(self):
        ctx = self.make_ctx(platform="win32")
        with use_console(Recorder()) as printed:
            Herdr().run(ctx)

        self.assertEqual(self.calls(), [])
        self.assertFalse(self.loader_path().exists())
        self.assertEqual(printed.warnings, [])
        self.assertEqual(len([line for line in printed.of("info") if "win32" in line]), 2)

    def test_herdr_missing_skips_step_and_runs_nothing(self):
        self.remove_stub("herdr")
        env = self.env()
        self.assertNotIn("herdr", cli.detect_agents(env, self.home, "linux"))
        step = cli.AGENTS["herdr"]
        ctx_not_found = make_context(self.home, env=env, found=(), platform="linux")
        self.assertFalse(step.enabled(ctx_not_found))
        self.assertEqual(step.skip_reason(ctx_not_found), "herdr not found")

        # Even under --all (herdr in ctx.found), @requires skips cleanly without spawning herdr.
        ctx_forced = make_context(self.home, env=env, found=("herdr", "opencode"), platform="linux")
        with use_console(Recorder()) as printed:
            step.run(ctx_forced)
        self.assertEqual(self.calls(), [])
        self.assertEqual(len(printed.warnings), 1)
        self.assertIn("herdr not found", printed.warnings[0])

    def test_failed_install_warns_and_continues_to_next_plugin(self):
        self.set_state(plugins={}, fail_on=["install:ZingerLittleBee/Heeler"])
        ctx = self.make_ctx()
        with use_console(Recorder()) as printed:
            Herdr().run(ctx)

        self.assertEqual(len(printed.warnings), 1)
        self.assertIn("Heeler", printed.warnings[0])
        self.assertNotIn("herdr plugin action invoke heeler.pair", printed.text)
        # Second plugin still installed and wrote its loader.
        self.assertIn(OH_MY_AGENT_ID, self.read_state()["plugins"])
        self.assertTrue(self.loader_path().is_file())

    def test_failed_list_warns_and_runs_no_install_or_update(self):
        self.set_state(plugins={}, fail_on=["list"])
        ctx = self.make_ctx()
        with use_console(Recorder()) as printed:
            Herdr().run(ctx)

        self.assertEqual([c for c in self.calls() if c[0] == "herdr"], [["herdr", "plugin", "list", "--json"]])
        self.assertEqual(len(printed.warnings), 1)
        self.assertFalse(self.loader_path().exists())

    def test_dry_run_runs_no_install_or_update_writes_no_loader_and_notes_unchecked(self):
        ctx = self.make_ctx(dry_run=True)
        with use_console(Recorder()) as printed:
            Herdr().run(ctx)

        herdr_calls = [c for c in self.calls() if c[0] == "herdr"]
        self.assertEqual(herdr_calls, [["herdr", "plugin", "list", "--json"]])
        self.assertFalse(self.loader_path().exists())
        self.assertIn("would run: herdr plugin install ZingerLittleBee/Heeler --ref plugin --yes", printed.text)
        self.assertIn("would run: herdr plugin install GavinTomlins/herdr-oh-my-agent --yes", printed.text)
        self.assertEqual(len(ctx.runner.changes), 2)
        self.assertEqual(len(ctx.runner.unchecked), 1)
        self.assertEqual(ctx.runner.unchecked[0][0], str(self.loader_path()))
        # Pairing hint is not printed during dry-run.
        self.assertNotIn("herdr plugin action invoke heeler.pair", printed.text)

    def test_dry_run_outdated_runs_list_and_ls_remote_but_no_update(self):
        old_root = str(self.plugins_root / "oma-v1")
        self.set_state(plugins={
            HEELER_ID: {
                "plugin_id": HEELER_ID,
                "plugin_root": str(self.plugins_root / "heeler-v1"),
                "platforms": ["linux", "macos"],
                "source": {"resolved_commit": OLD_COMMIT},
            },
            OH_MY_AGENT_ID: {
                "plugin_id": OH_MY_AGENT_ID,
                "plugin_root": old_root,
                "platforms": ["linux", "macos"],
                "source": {"resolved_commit": OLD_COMMIT},
            },
        })
        ctx = self.make_ctx(dry_run=True)
        with use_console(Recorder()) as printed:
            Herdr().run(ctx)

        herdr_calls = [c for c in self.calls() if c[0] == "herdr"]
        git_calls = [c for c in self.calls() if c[0] == "git"]
        self.assertEqual(herdr_calls, [["herdr", "plugin", "list", "--json"]])
        self.assertEqual(len(git_calls), 2)
        self.assertFalse(self.loader_path().exists())
        self.assertIn(f"would run: herdr plugin update {HEELER_ID} --yes", printed.text)
        self.assertIn(f"would run: herdr plugin update {OH_MY_AGENT_ID} --yes", printed.text)
        self.assertEqual(len(ctx.runner.changes), 2)

    def test_loader_survives_opencode_step_reinstall(self):
        # First install OpenCode, then Herdr (writing the loader), then reinstall OpenCode.
        from omadotfile.agents.opencode import OpenCode

        ctx = self.make_ctx(found=("opencode", "herdr"))
        OpenCode().run(ctx)
        Herdr().run(ctx)
        expected_loader = self.loader_path().read_text(encoding="utf-8")

        ctx2 = self.make_ctx(found=("opencode", "herdr"))
        OpenCode().run(ctx2)
        self.assertEqual(self.loader_path().read_text(encoding="utf-8"), expected_loader)


# The CLI reads sys.platform, and neither plugin supports Windows, so nothing is checked there.
@unittest.skipIf(WINDOWS, "the Herdr plugins are Linux and macOS only")
class HerdrCheckModeCliTests(TestCase):
    """End-to-end `cli.main(["--check"])` with only Herdr detected (stubbed CLIs, temp HOME)."""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        self.log = self.tmp / "stub.log"
        self.herdr_state = self.tmp / "herdr-state.json"
        self.git_refs = self.tmp / "git-refs.json"
        self.plugins_root = self.tmp / "herdr-plugins"
        self.opencode_dir = self.home / ".config" / "opencode"

        _ = write_cli(self.bin_dir / "herdr", HERDR_STUB)
        _ = write_cli(self.bin_dir / "git", GIT_STUB)
        _ = write_cli(self.bin_dir / "bun")

        self.env = {
            **BASE_ENV,
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "PATH": str(self.bin_dir),
            "STUB_LOG": str(self.log),
            "HERDR_STATE": str(self.herdr_state),
            "HERDR_PLUGINS_ROOT": str(self.plugins_root),
            "GIT_REFS": str(self.git_refs),
            "CONFIG_DIR": str(self.opencode_dir),
        }
        self.git_refs.write_text(json.dumps({
            "https://github.com/ZingerLittleBee/Heeler.git plugin": f"{NEW_COMMIT}\trefs/heads/plugin\n",
            "https://github.com/GavinTomlins/herdr-oh-my-agent.git HEAD": f"{OTHER_COMMIT}\tHEAD\n",
        }), encoding="utf-8")
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        # Ensure tests exercise Linux/macOS plugin behavior even when the suite runs on Windows.
        self.enterContext(patch.object(cli.sys, "platform", "linux"))

    def write_state(self, plugins: dict) -> None:
        self.herdr_state.write_text(json.dumps({
            "plugins": plugins,
            "repo_to_id": {
                "ZingerLittleBee/Heeler": HEELER_ID,
                "GavinTomlins/herdr-oh-my-agent": OH_MY_AGENT_ID,
            },
            "id_to_repo": {
                HEELER_ID: "ZingerLittleBee/Heeler",
                OH_MY_AGENT_ID: "GavinTomlins/herdr-oh-my-agent",
            },
            "remote_commits": {
                "ZingerLittleBee/Heeler": NEW_COMMIT,
                "GavinTomlins/herdr-oh-my-agent": OTHER_COMMIT,
            },
            "next_gen": 1,
        }), encoding="utf-8")

    def run_check(self) -> tuple[int, Recorder]:
        printed = Recorder()
        try:
            cli.main(["--check"], repo=ROOT, env=self.env, home=self.home, console=printed)
            return 0, printed
        except SystemExit as exc:
            return (exc.code if isinstance(exc.code, int) else 1), printed

    def test_check_exits_1_when_plugin_missing(self):
        self.write_state({})
        code, printed = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn(HEELER_ID, printed.text)
        self.assertEqual(json.loads(self.herdr_state.read_text(encoding="utf-8"))["plugins"], {})

    def test_check_exits_1_when_plugin_outdated(self):
        self.write_state({
            HEELER_ID: {
                "plugin_id": HEELER_ID,
                "plugin_root": str(self.plugins_root / "heeler-v1"),
                "platforms": ["linux", "macos"],
                "source": {"resolved_commit": OLD_COMMIT},
            },
        })
        code, printed = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn(HEELER_ID, printed.text)

    def test_check_exits_0_when_all_plugins_are_current(self):
        self.write_state({
            HEELER_ID: {
                "plugin_id": HEELER_ID,
                "plugin_root": str(self.plugins_root / "heeler-v1"),
                "platforms": ["linux", "macos"],
                "source": {"resolved_commit": NEW_COMMIT},
            },
        })
        code, printed = self.run_check()
        self.assertEqual(code, 0)
        self.assertIn("Everything is in sync.", printed.text)

    def test_check_exits_1_when_loader_file_differs_and_0_when_loader_matches(self):
        # Detect opencode too (via a stub) and install it first so OpenCode files match.
        _ = write_cli(self.bin_dir / "opencode")
        self.env["CODEX_BASE_URL"] = "https://gateway.example.invalid/v1"
        self.env["CODEX_API_TOKEN"] = "test-token"  # pragma: allowlist secret
        self.env["WAKATIME_API_KEY"] = "test-wakatime-value"  # pragma: allowlist secret
        self.env["WAKATIME_HOME"] = str(self.home)
        self.env["XDG_STATE_HOME"] = str(self.tmp / "state")
        root_oma = str(self.plugins_root / "oma-v1")
        self.write_state({
            HEELER_ID: {
                "plugin_id": HEELER_ID,
                "plugin_root": str(self.plugins_root / "heeler-v1"),
                "platforms": ["linux", "macos"],
                "source": {"resolved_commit": NEW_COMMIT},
            },
            OH_MY_AGENT_ID: {
                "plugin_id": OH_MY_AGENT_ID,
                "plugin_root": root_oma,
                "platforms": ["linux", "macos"],
                "source": {"resolved_commit": OTHER_COMMIT},
            },
        })
        # Run a real install first (no npx so skills step skips cleanly without network).
        cli.main([], repo=ROOT, env=self.env, home=self.home, console=Recorder())

        # Now everything matches -> --check exits 0.
        code, printed = self.run_check()
        self.assertEqual(code, 0, printed.text)
        self.assertIn("Everything is in sync.", printed.text)

        # Corrupt loader file -> --check exits 1 and names the loader.
        loader = self.opencode_dir / "plugins" / "herdr-subagent-panes.js"
        loader.write_text("// stale\n", encoding="utf-8")
        code, printed = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("herdr-subagent-panes.js", printed.text)


if __name__ == "__main__":
    unittest.main()
