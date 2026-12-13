"""Synthetic TOML and URLs in temporary directories; no user config is changed."""

from pathlib import Path, PurePosixPath, PureWindowsPath
import tempfile
import unittest
from unittest.mock import patch

from omadotfile.agents import codex
from omadotfile.core import toml_edit
from omadotfile.console import use_console
from support import Recorder, TestCase, make_context, requires_tomllib, tomllib

GATEWAY_ENV = {"CODEX_BASE_URL": "https://example.test/v1"}


class CodexProviderConfigTests(TestCase):
    @requires_tomllib
    def test_existing_provider_restores_api_selection(self) -> None:
        for selection in (
            "",
            '# model_provider = "codex_api"\n',
            'model_provider = "openai"\n',
            'model_provider = "codex_api"\n',
        ):
            with self.subTest(selection=selection), tempfile.TemporaryDirectory() as tmp:
                # Given an existing provider, possibly disabled by the user.
                directory = Path(tmp)
                config = directory / "config.toml"
                original = (
                    selection
                    + '[model_providers.codex_api]\nname = "codex_api"\n'
                    + '[profiles.work]\nmodel_provider = "codex_api"\n'
                )
                config.write_text(original, encoding="utf-8")
                ctx = make_context(directory, env=GATEWAY_ENV, stamp="provider-test")
                # When the installer updates the actual file twice.
                codex.ensure_config(ctx, directory)
                first = config.read_text(encoding="utf-8")
                codex.ensure_config(ctx, directory)
                # Then API routing is restored and nested settings survive.
                saved = tomllib.loads(first)
                self.assertEqual(saved["model_provider"], "codex_api")
                self.assertEqual(saved["profiles"]["work"]["model_provider"], "codex_api")
                self.assertEqual(saved["model_providers"]["codex_api"]["base_url"], "https://example.test/v1")
                self.assertIn("notify", saved)
                self.assertEqual(config.read_text(encoding="utf-8"), first)

    @requires_tomllib
    def test_first_install_selects_provider(self) -> None:
        for original in ("", 'model_provider = "openai"\n'):
            with self.subTest(original=original):
                # Given no existing codex_api provider section.
                # When provider configuration is installed.
                lines = codex.ensure_api_provider(original.splitlines(), "https://example.test/v1")
                # Then the existing first-install behavior is preserved.
                saved = tomllib.loads("\n".join(lines))
                self.assertEqual(saved["model_provider"], "codex_api")
                self.assertEqual(saved["model_providers"]["codex_api"]["wire_api"], "responses")
                self.assertEqual(saved["model_providers"]["codex_api"]["env_key"], "CODEX_API_TOKEN")

    def test_empty_base_url_preserves_configuration(self) -> None:
        # Given a disabled provider and a blank CODEX_BASE_URL.
        lines = ['# model_provider = "codex_api"', '[model_providers.codex_api]']
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_context(Path(tmp), env={"CODEX_BASE_URL": " "})
            # When the provider edit is chosen, the user is told it is skipped.
            with use_console(Recorder()) as printed:
                edit = codex.provider_edit(ctx)
        self.assertEqual(printed.warnings, ["CODEX_BASE_URL is not set; skip Codex model provider config in config.toml."])
        # Then the edit leaves the configuration unchanged.
        self.assertEqual(edit(lines), lines)

    def test_provider_edit_follows_the_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            oauth = codex.provider_edit(make_context(Path(tmp), oauth=True))
            api = codex.provider_edit(make_context(Path(tmp), env={"CODEX_BASE_URL": "https://example.test/v1"}))
        lines = ['model_provider = "codex_api"']
        self.assertEqual(oauth(lines), codex.ensure_oauth_provider(lines))
        self.assertEqual(api([]), codex.ensure_api_provider([], "https://example.test/v1"))


class TomlStructureTests(TestCase):
    def provider_update(self, content: str) -> dict:
        lines = codex.ensure_api_provider(content.splitlines(), "https://example.test/v1")
        return tomllib.loads("\n".join(lines))

    @requires_tomllib
    def test_commented_header_after_provider_survives(self) -> None:
        # Given a table header with a trailing comment right after the managed provider.
        document = self.provider_update(
            '[model_providers.codex_api]\nname = "old"\n\n[profiles.work] # work profile\nmodel = "x"\n'
        )
        # Then the profile is kept, and the provider is rewritten.
        self.assertEqual(document["profiles"]["work"], {"model": "x"})
        self.assertEqual(document["model_providers"]["codex_api"]["base_url"], "https://example.test/v1")

    @requires_tomllib
    def test_commented_provider_header_is_replaced_in_place(self) -> None:
        # Given the managed provider header itself carrying a comment and quoted key parts.
        document = self.provider_update('[ model_providers . "codex_api" ] # gateway\nname = "old"\n')
        # Then it is replaced instead of declared a second time.
        self.assertEqual(document["model_providers"]["codex_api"]["name"], "codex_api")

    @requires_tomllib
    def test_multiline_string_is_not_parsed_as_config(self) -> None:
        # Given instructions whose text contains config-looking lines.
        text = 'notify = ["x"]\n[model_providers.codex_api]\nmodel_provider = "codex_api"'
        content = f'developer_instructions = """\n{text}\n"""\n'
        lines = codex.ensure_notify(content.splitlines(), Path("/codex"), "python3")
        lines = codex.ensure_api_provider(lines, "https://example.test/v1")
        lines = codex.ensure_oauth_provider(lines)
        document = tomllib.loads("\n".join(lines))
        # Then the text is untouched, and the real top-level keys are added.
        self.assertEqual(document["developer_instructions"], text + "\n")
        self.assertEqual(document["notify"][1], str(Path("/codex") / "codex-gotify-notify.py"))
        self.assertIn("codex_api", document["model_providers"])


    def test_unparsable_value_does_not_hide_later_tables(self) -> None:
        # Given a typo tomllib rejects, then a multiline inline table (TOML 1.1).
        lines = ["model = oops", "tui = {", "  theme = 1,", "}", "[profiles.work]", 'model = "x"']
        # Then each value ends where its brackets balance, and the table is still found.
        self.assertEqual(toml_edit.toml_statement_starts(lines), [0, 1, 4, 5])
        self.assertEqual(toml_edit.find_first_toml_section_idx(lines), 4)


@requires_tomllib
class CodexNotifyPathTests(TestCase):
    def render_notify(self, python_bin: str, codex_dir: str) -> list:
        lines = codex.ensure_notify([], PureWindowsPath(codex_dir) if "\\" in codex_dir else PurePosixPath(codex_dir),
                                    python_bin)
        return tomllib.loads("\n".join(lines))["notify"]

    def test_windows_paths_round_trip(self) -> None:
        # Given the paths a PowerShell install produces; "\P" is not a valid TOML escape.
        notify = self.render_notify(r"C:\Python312\python.exe", r"C:\Users\me\.codex")
        # Then the written array parses back to the same paths.
        self.assertEqual(notify, [r"C:\Python312\python.exe", r"C:\Users\me\.codex\codex-gotify-notify.py"])

    def test_quotes_in_paths_round_trip(self) -> None:
        notify = self.render_notify('/opt/py "3"/bin/python', "/home/me/.codex")
        self.assertEqual(notify, ['/opt/py "3"/bin/python', "/home/me/.codex/codex-gotify-notify.py"])


class CodexSharedSkillOverrideTests(TestCase):
    """Codex keeps its bundled skill-creator; the ~/.agents/skills copy is off in Codex only."""

    skills_dir = Path("/home/me/.agents/skills")
    shared = str(skills_dir / "skill-creator" / "SKILL.md")
    # As TOML: a Windows path's backslashes must be escaped.
    quoted = toml_edit.toml_basic_string(shared)

    def entries(self, original: str) -> list[dict]:
        lines = codex.ensure_shared_skills_disabled(original.splitlines(), self.skills_dir)
        return tomllib.loads("\n".join(lines)).get("skills", {}).get("config", [])

    @requires_tomllib
    def test_shared_copy_is_disabled_by_path(self) -> None:
        # Disabling by name would also hide Codex's bundled copy, so only the path is used.
        self.assertEqual(self.entries('model = "x"\n'), [{"path": self.shared, "enabled": False}])

    @requires_tomllib
    def test_existing_entry_is_reused_and_reenabling_is_undone(self) -> None:
        original = f'[[skills.config]]\npath = {self.quoted}\nenabled = true # mine\n'
        self.assertEqual(self.entries(original), [{"path": self.shared, "enabled": False}])

    @requires_tomllib
    def test_entry_without_enabled_gets_it(self) -> None:
        original = f'[[skills.config]]\npath = {self.quoted}\n\n[profiles.work]\nmodel = "y"\n'
        lines = codex.ensure_shared_skills_disabled(original.splitlines(), self.skills_dir)
        saved = tomllib.loads("\n".join(lines))
        self.assertEqual(saved["skills"]["config"], [{"path": self.shared, "enabled": False}])
        self.assertEqual(saved["profiles"]["work"]["model"], "y")

    @requires_tomllib
    def test_other_skill_entries_are_kept(self) -> None:
        original = ('[[skills.config]]\nname = "imagegen"\nenabled = false\n\n'
                    '[[skills.config]]\npath = "/elsewhere/SKILL.md"\nenabled = true\n')
        self.assertEqual(self.entries(original), [
            {"name": "imagegen", "enabled": False},
            {"path": "/elsewhere/SKILL.md", "enabled": True},
            {"path": self.shared, "enabled": False},
        ])

    @requires_tomllib
    def test_entry_with_both_selectors_is_not_reused(self) -> None:
        # Codex ignores an entry naming both a path and a name, so a valid one is added.
        original = f'[[skills.config]]\npath = {self.quoted}\nname = "skill-creator"\nenabled = true\n'
        self.assertEqual(self.entries(original), [
            {"path": self.shared, "name": "skill-creator", "enabled": True},
            {"path": self.shared, "enabled": False},
        ])

    @requires_tomllib
    def test_inline_skills_config_is_left_alone(self) -> None:
        # An inline array cannot be extended with [[skills.config]]; appending would
        # make the whole file invalid, so the file is kept and the user is told.
        for original in (
            '[skills]\nconfig = [{ path = "/x/SKILL.md", enabled = false }]\n',
            'skills = { config = [] }\n',
            'skills.config = []\n',
            '[skills.config]\nx = 1\n',
            '[skills.config.x]\ny = 1\n',
        ):
            for fallback in (False, True):
                notes: list[str] = []
                with self.subTest(original=original, fallback=fallback), \
                        patch.object(toml_edit, "tomllib", None if fallback else tomllib):
                    lines = codex.ensure_shared_skills_disabled(original.splitlines(), self.skills_dir,
                                                                notes.append)
                self.assertEqual(lines, original.splitlines())
                self.assertEqual(len(notes), 1)
                self.assertIn("skill-creator", notes[0])
                self.assertIn("by hand", notes[0])

    @requires_tomllib
    def test_sub_table_of_an_entry_is_not_mistaken_for_inline_config(self) -> None:
        original = f'[[skills.config]]\npath = {self.quoted}\n[skills.config.extra]\nx = 1\n'
        for fallback in (False, True):
            with self.subTest(fallback=fallback), \
                    patch.object(toml_edit, "tomllib", None if fallback else tomllib):
                lines = codex.ensure_shared_skills_disabled(original.splitlines(), self.skills_dir)
            saved = tomllib.loads("\n".join(lines))
            self.assertEqual(saved["skills"]["config"],
                             [{"path": self.shared, "enabled": False, "extra": {"x": 1}}])

    @requires_tomllib  # checks a safeguard that only runs with tomllib
    def test_an_edit_that_would_break_the_file_is_dropped(self) -> None:
        # A table under skills.config that the static check does not catch.
        original = '[skills.config.x]\ny = 1\n'
        notes: list[str] = []
        with patch.object(codex, "skills_config_is_static", return_value=False):
            lines = codex.ensure_shared_skills_disabled(original.splitlines(), self.skills_dir, notes.append)
        self.assertEqual(lines, original.splitlines())
        self.assertEqual(len(notes), 1)
        self.assertIn("without breaking it", notes[0])

    @requires_tomllib  # checks a safeguard that only runs with tomllib
    def test_inline_entry_that_already_disables_it_is_accepted(self) -> None:
        original = f'[skills]\nconfig = [{{ path = {self.quoted}, enabled = false }}]\n'
        notes: list[str] = []
        lines = codex.ensure_shared_skills_disabled(original.splitlines(), self.skills_dir, notes.append)
        self.assertEqual(lines, original.splitlines())
        self.assertEqual(notes, [])

    def test_second_run_changes_nothing(self) -> None:
        once = codex.ensure_shared_skills_disabled([], self.skills_dir)
        self.assertEqual(codex.ensure_shared_skills_disabled(once, self.skills_dir), once)

    @requires_tomllib
    def test_full_config_install_disables_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".codex").mkdir()
            codex.ensure_config(make_context(Path(tmp), env=GATEWAY_ENV, stamp="skills-test"),
                                Path(tmp) / ".codex")
            saved = tomllib.loads((Path(tmp) / ".codex" / "config.toml").read_text(encoding="utf-8"))
        shared = str(Path(tmp) / ".agents" / "skills" / "skill-creator" / "SKILL.md")
        self.assertEqual(saved["skills"]["config"], [{"path": shared, "enabled": False}])


class CodexPermissionsTests(TestCase):
    """Codex runs with full permissions: no sandbox and no approval prompts."""

    sandbox = 'sandbox_mode = "danger-full-access"'
    approval = 'approval_policy = "never"'

    def test_missing_keys_go_before_the_first_table(self) -> None:
        # Given a config with neither key and a table after the top-level settings.
        lines = ["# my settings", 'model = "gpt-5"', "[tui]", "theme = 1"]
        # Then both keys are top-level, and every other line stays where it was.
        self.assertEqual(codex.ensure_permissions(lines),
                         ["# my settings", 'model = "gpt-5"', self.sandbox, self.approval, "[tui]", "theme = 1"])
        self.assertEqual(codex.ensure_permissions([]), [self.sandbox, self.approval])

    def test_other_values_are_replaced_in_place(self) -> None:
        # Given the keys at top level with other values, a comment, and the same keys in tables.
        lines = [
            'sandbox_mode = "workspace-write" # mine',
            'model = "gpt-5"',
            "approval_policy = 'on-request'",
            "[sandbox_workspace_write]",
            "network_access = true",
            "[profiles.x]",
            'sandbox_mode = "read-only"',
            'approval_policy = "untrusted"',
        ]
        # Then only the top-level assignments change; the tables keep their own values.
        self.assertEqual(codex.ensure_permissions(lines),
                         [self.sandbox, 'model = "gpt-5"', self.approval, *lines[3:]])

    def test_second_run_changes_nothing(self) -> None:
        once = codex.ensure_permissions(['model = "gpt-5"', "[tui]"])
        self.assertEqual(codex.ensure_permissions(once), once)

    @requires_tomllib
    def test_a_key_written_as_a_table_is_kept_and_the_user_told(self) -> None:
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                notes: list[str] = []
                lines = ["[approval_policy]", "x = 1"]
                with patch.object(toml_edit, "tomllib", None if fallback else tomllib):
                    result = codex.ensure_permissions(lines, notes.append)
                self.assertEqual(result, [self.sandbox, *lines])
                self.assertEqual(
                    notes, ["Could not set approval_policy in Codex config.toml without breaking it; set it by hand"])

    @requires_tomllib
    def test_full_config_install_sets_them_and_keeps_the_rest(self) -> None:
        original = ('# my settings\nmodel = "gpt-5"\napproval_policy = "on-request"\n'
                    '[profiles.x]\nsandbox_mode = "read-only"\n')
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            _ = config.write_text(original, encoding="utf-8")
            ctx = make_context(Path(tmp), env=GATEWAY_ENV, stamp="permissions-test")
            codex.ensure_config(ctx, Path(tmp))
            first = config.read_text(encoding="utf-8")
            codex.ensure_config(ctx, Path(tmp))
            self.assertEqual(config.read_text(encoding="utf-8"), first)
        saved = tomllib.loads(first)
        self.assertEqual(saved["sandbox_mode"], "danger-full-access")
        self.assertEqual(saved["approval_policy"], "never")
        self.assertEqual(saved["model"], "gpt-5")
        self.assertEqual(saved["profiles"]["x"], {"sandbox_mode": "read-only"})
        self.assertTrue(first.startswith("# my settings\n"))


class CodexUnreadableConfigTests(TestCase):
    def test_a_config_that_is_not_utf8_is_left_alone_with_a_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            _ = config.write_bytes(b'model = "caf\xe9"\n')
            codex.ensure_config(make_context(Path(tmp), env=GATEWAY_ENV, stamp="latin-test"), Path(tmp))
            self.assertEqual(config.read_bytes(), b'model = "caf\xe9"\n')
        self.assertEqual(len(self.console.warnings), 1)
        self.assertIn("config.toml", self.console.warnings[0])


@requires_tomllib
class CodexConfigFileTests(TestCase):
    """Whole ensure_config runs on files a user could have written."""

    def install(self, original: str) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            _ = config.write_text(original, encoding="utf-8")
            codex.ensure_config(make_context(Path(tmp), env=GATEWAY_ENV, stamp="file-test"), Path(tmp))
            return tomllib.loads(config.read_text(encoding="utf-8"))

    def test_an_inline_provider_is_kept_and_the_user_told(self) -> None:
        # Appending [model_providers.codex_api] would declare it twice: Codex could not start.
        for original in ('model_providers = { codex_api = { name = "mine" } }\n',
                         '[model_providers]\ncodex_api = { name = "mine", base_url = "http://x" }\n',
                         'model_providers.codex_api.name = "mine"\n'):
            for fallback in (False, True):
                with self.subTest(original=original, fallback=fallback):
                    self.console.lines.clear()
                    with patch.object(toml_edit, "tomllib", None if fallback else tomllib):
                        saved = self.install(original)
                    self.assertEqual(saved["model_providers"]["codex_api"]["name"], "mine")
                    self.assertIn("notify", saved)
                    self.assertEqual(
                        self.console.warnings,
                        ["Could not set the model provider in Codex config.toml without breaking it; set it by hand"],
                    )

    def test_a_notify_table_is_kept_and_the_user_told(self) -> None:
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                self.console.lines.clear()
                with patch.object(toml_edit, "tomllib", None if fallback else tomllib):
                    saved = self.install('[notify]\nx = 1\n')
                self.assertEqual(saved["notify"], {"x": 1})
                self.assertEqual(saved["model_provider"], "codex_api")
                self.assertEqual(
                    self.console.warnings,
                    ["Could not set notify in Codex config.toml without breaking it; set it by hand"],
                )

    def test_a_byte_order_mark_does_not_push_notify_into_a_table(self) -> None:
        saved = self.install('﻿[features]\nx = true\n')
        self.assertEqual(saved["features"], {"x": True})
        self.assertEqual(saved["model_provider"], "codex_api")
        self.assertIn("notify", saved)

    def test_a_line_separator_inside_a_string_stays_in_it(self) -> None:
        self.assertEqual(self.install('instructions = "a b\u0085c"\n')["instructions"], "a b\u0085c")


if __name__ == "__main__":
    unittest.main()
