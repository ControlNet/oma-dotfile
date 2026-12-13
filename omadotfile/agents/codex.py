"""Codex: AGENTS.md, the Gotify notifier, and config.toml (notify, permissions, provider, skills)."""

from collections.abc import Callable, Mapping
from functools import partial
import json
from pathlib import Path
import re

from omadotfile.agents.base import Agent
from omadotfile.console import Note, info, success, warn
from omadotfile.constants import CODEX_DISABLED_SHARED_SKILLS, CODEX_FILES, CODEX_PERMISSIONS
from omadotfile.context import Context, Options
from omadotfile.core.codec import LINES
from omadotfile.core.errors import warns_on
from omadotfile.core import toml_edit
from omadotfile.core.files import Files
from omadotfile.core.toml_edit import (TOML_ASSIGNMENT_START, TOML_TABLE_HEADER,
                                       ensure_top_level_config_line, find_first_toml_section_idx,
                                       find_toml_key_assignment_ranges, read_toml_string_assignment,
                                       replace_toml_section, toml_basic_string, toml_key_name,
                                       toml_statement_starts)
from omadotfile.inject import env_of, inject, options_of, uses


def ensure_oauth_provider(lines: list[str]) -> list[str]:
    """Comment the managed top-level gateway selector; preserve other settings."""
    end = find_first_toml_section_idx(lines)
    top_level = lines if end is None else lines[:end]
    result: list[str] = []
    idx = 0
    for start, stop in find_toml_key_assignment_ranges(top_level, "model_provider"):
        result.extend(lines[idx:start])
        assignment = lines[start:stop]
        if read_toml_string_assignment("\n".join(assignment), "model_provider") != "codex_api":
            result.extend(assignment)
        elif len(assignment) == 1:
            result.append("# " + assignment[0])
        else:
            # Collapse a multiline value into one commented line that API mode can restore.
            result.append('# model_provider = "codex_api"')
        idx = stop
    result.extend(lines[idx:])
    return result


def ensure_api_provider(lines: list[str], codex_base_url: str) -> list[str]:
    """Select the gateway as the model provider; CODEX_BASE_URL (non-empty) is its base_url."""
    # Reuse a commented gateway selector so repeated switches do not add lines.
    first_section = find_first_toml_section_idx(lines)
    end = len(lines) if first_section is None else first_section
    lines = list(lines)
    for idx in toml_statement_starts(lines[:end]):
        match = re.match(r"^\s*#\s*(.*)$", lines[idx])
        if match is None:
            continue
        uncommented = match.group(1)
        assignment = TOML_ASSIGNMENT_START.match(uncommented)
        if assignment and toml_key_name(assignment.group(1)) == "model_provider":
            if read_toml_string_assignment(uncommented, "model_provider") == "codex_api":
                lines[idx] = uncommented
    lines = ensure_top_level_config_line(
        lines, 'model_provider = "codex_api"', "model_provider"
    )
    return replace_toml_section(
        lines,
        "model_providers.codex_api",
        [
            "[model_providers.codex_api]",
            'name = "codex_api"',
            f"base_url = {json.dumps(codex_base_url)}",
            'env_key = "CODEX_API_TOKEN"',
            'wire_api = "responses"',
        ],
    )


def ensure_notify(lines: list[str], codex_dir: Path, python_bin: str) -> list[str]:
    """Point Codex's top-level `notify` at the Gotify notifier, run by python_bin."""
    script_path = codex_dir / "codex-gotify-notify.py"
    desired_line = f"notify = [{toml_basic_string(python_bin)}, {toml_basic_string(str(script_path))}]"
    first_section_idx = find_first_toml_section_idx(lines)
    notify_ranges = find_toml_key_assignment_ranges(lines, "notify")

    if notify_ranges:
        new_lines: list[str] = []
        wrote_top_notify = False
        idx = 0
        for start_idx, end_idx in notify_ranges:
            new_lines.extend(lines[idx:start_idx])
            is_top_level = first_section_idx is None or start_idx < first_section_idx
            if is_top_level and not wrote_top_notify:
                new_lines.append(desired_line)
                wrote_top_notify = True
            idx = end_idx
        new_lines.extend(lines[idx:])

        if not wrote_top_notify:
            insert_idx = find_first_toml_section_idx(new_lines)
            if insert_idx is None:
                insert_idx = len(new_lines)
            new_lines.insert(insert_idx, desired_line)
        return new_lines

    insert_idx = first_section_idx if first_section_idx is not None else len(lines)
    return [*lines[:insert_idx], desired_line, *lines[insert_idx:]]


def skills_config_is_static(lines: list[str]) -> bool:
    """Whether skills.config is defined in a way `[[skills.config]]` cannot extend.

    An inline array (`config = [...]` under `[skills]`, `skills.config = [...]`,
    `skills = { config = ... }`) or a plain `[skills.config]` table makes an appended
    array-of-tables entry invalid TOML.
    """
    table: str | None = ""
    seen_entry = False
    for idx in toml_statement_starts(lines):
        line = lines[idx]
        header = TOML_TABLE_HEADER.match(line)
        if header:
            name = toml_key_name(header.group(1))
            if line.lstrip().startswith("[["):
                table = None  # keys below belong to an array element
                seen_entry = seen_entry or name == "skills.config"
            elif name == "skills.config" or (name.startswith("skills.config.") and not seen_entry):
                # [skills.config.x] before any entry makes skills.config a plain table.
                return True
            else:
                table = name
            continue
        assignment = TOML_ASSIGNMENT_START.match(line)
        if assignment and table is not None:
            key = toml_key_name(assignment.group(1))
            full = f"{table}.{key}" if table else key
            # Under [skills.config.x] after [[skills.config]], keys belong to an element.
            if full in ("skills", "skills.config") or (
                    table in ("", "skills") and full.startswith("skills.config.")):
                return True
    return False


def skill_path_already_disabled(lines: list[str], skill_path: str) -> bool:
    """Whether a path-only skills.config entry already disables skill_path (needs tomllib)."""
    document = toml_edit.loads(lines)
    if document is None:
        return False
    skills = document.get("skills")
    entries = skills.get("config") if isinstance(skills, dict) else None
    return isinstance(entries, list) and any(
        isinstance(entry, dict) and entry.get("path") == skill_path
        and "name" not in entry and entry.get("enabled") is False
        for entry in entries)


def ensure_skill_path_disabled(lines: list[str], skill_path: str, note: Note = warn) -> list[str]:
    """Make a `[[skills.config]]` entry for skill_path say `enabled = false`.

    Codex ignores an entry that names both a path and a name, so such entries are not
    reused. A skills.config written inline is left for the user to edit, as `note` says.
    """
    if skill_path_already_disabled(lines, skill_path):
        return lines
    if skills_config_is_static(lines):
        note(f"skills.config in Codex config.toml is not written as [[skills.config]] entries; "
             f"add one with path = {toml_basic_string(skill_path)} and enabled = false by hand")
        return lines
    headers = [(idx, header) for idx in toml_statement_starts(lines)
               if (header := TOML_TABLE_HEADER.match(lines[idx])) is not None]
    for pos, (start, header) in enumerate(headers):
        if not lines[start].lstrip().startswith("[[") or toml_key_name(header.group(1)) != "skills.config":
            continue
        end = headers[pos + 1][0] if pos + 1 < len(headers) else len(lines)
        block = lines[start + 1:end]
        paths = find_toml_key_assignment_ranges(block, "path")
        if find_toml_key_assignment_ranges(block, "name") or not any(
                read_toml_string_assignment("\n".join(block[a:b]), "path") == skill_path
                for a, b in paths):
            continue
        enabled = find_toml_key_assignment_ranges(block, "enabled")
        a, b = enabled[0] if enabled else (paths[0][1], paths[0][1])
        block = [*block[:a], "enabled = false", *block[b:]]
        return keep_valid_toml(lines, [*lines[:start + 1], *block, *lines[end:]], skill_path, note)
    entry = ["[[skills.config]]", f"path = {toml_basic_string(skill_path)}", "enabled = false"]
    return keep_valid_toml(
        lines, [*lines, "", *entry] if lines and lines[-1].strip() else [*lines, *entry], skill_path, note)


def keep_valid_toml(lines: list[str], new_lines: list[str], skill_path: str, note: Note = warn) -> list[str]:
    """Return new_lines unless they break a config.toml that parsed before (then `note` it)."""
    if toml_edit.parses(lines) is not True:
        return new_lines
    if not toml_edit.parses(new_lines):
        note(f"Could not add a skills.config entry for {skill_path} to Codex config.toml "
             f"without breaking it; add one with enabled = false by hand")
        return lines
    return new_lines


def ensure_shared_skills_disabled(lines: list[str], skills_dir: Path, note: Note = warn) -> list[str]:
    """Disable, in Codex only, the shared copies of skills Codex already bundles.

    The selector is the path: a name selector would hide Codex's bundled copy as well.
    """
    for name in CODEX_DISABLED_SHARED_SKILLS:
        lines = ensure_skill_path_disabled(lines, str(skills_dir / name / "SKILL.md"), note)
    return lines


def unchanged(lines: list[str]) -> list[str]:
    return lines


@uses(options_of, env_of)
def provider_edit(options: Options, env: Mapping[str, str], /) -> Callable[[list[str]], list[str]]:
    """How this run sets config.toml's model provider: OAuth, the gateway, or not at all."""
    if options.oauth:
        return ensure_oauth_provider
    codex_base_url = env.get("CODEX_BASE_URL", "").strip()
    if not codex_base_url:
        warn("CODEX_BASE_URL is not set; skip Codex model provider config in config.toml.")
        return unchanged
    return partial(ensure_api_provider, codex_base_url=codex_base_url)


Edit = Callable[[list[str]], list[str]]


def key_conflicts(lines: list[str], key: str) -> bool:
    """Whether `lines` declares top-level `key` as a table or dotted key."""
    prefix = f"{key}."
    in_top_level = True
    for idx in toml_statement_starts(lines):
        line = lines[idx]
        if header := TOML_TABLE_HEADER.match(line):
            in_top_level = False
            name = toml_key_name(header.group(1))
            if name == key or name.startswith(prefix):
                return True
        elif in_top_level and (assignment := TOML_ASSIGNMENT_START.match(line)):
            if toml_key_name(assignment.group(1)).startswith(prefix):
                return True
    return False


def provider_conflicts(lines: list[str]) -> bool:
    """Whether `lines` declares the provider in a shape `ensure_api_provider` does not see."""
    if key_conflicts(lines, "model_provider"):
        return True
    table: str | None = ""
    for idx in toml_statement_starts(lines):
        line = lines[idx]
        if header := TOML_TABLE_HEADER.match(line):
            name = toml_key_name(header.group(1))
            if line.lstrip().startswith("[["):
                if name == "model_providers.codex_api":
                    return True
                table = None
            else:
                table = name
            continue
        if table is not None and (assignment := TOML_ASSIGNMENT_START.match(line)):
            key = toml_key_name(assignment.group(1))
            full = f"{table}.{key}" if table else key
            if full in ("model_providers", "model_providers.codex_api") or (
                    table in ("", "model_providers") and full.startswith("model_providers.codex_api.")):
                return True
    return False


def kept_valid(edit: Edit, what: str, note: Note = warn,
               conflicts: Callable[[list[str]], bool] | None = None) -> Edit:
    """`edit`, dropped (and noted) when it would break a config.toml that parsed before.

    The line editors cannot see every TOML shape, e.g. a provider written as an inline
    table, where appending its [table] would declare it twice and Codex would not start.
    Without tomllib (Python 3.10), `conflicts` checks those declaration shapes.
    """

    def apply(lines: list[str]) -> list[str]:
        new_lines = edit(lines)
        if new_lines == lines:
            return lines
        valid_before = toml_edit.parses(lines)
        broken = (
            conflicts is not None and conflicts(lines)
            if valid_before is None
            else valid_before and not toml_edit.parses(new_lines)
        )
        if broken:
            note(f"Could not set {what} in Codex config.toml without breaking it; set it by hand")
            return lines
        return new_lines

    return apply


def ensure_permissions(lines: list[str], note: Note = warn) -> list[str]:
    """Set each CODEX_PERMISSIONS key at top level; one that would break the file is noted."""
    for key, value in CODEX_PERMISSIONS.items():
        line = f"{key} = {toml_basic_string(value)}"
        set_key = partial(ensure_top_level_config_line, desired_line=line, key=key)
        lines = kept_valid(set_key, key, note, conflicts=partial(key_conflicts, key=key))(lines)
    return lines


def without_bom(lines: list[str]) -> list[str]:
    """Lines without a leading byte order mark, which hides the first line's table header."""
    if lines and lines[0].startswith("﻿"):
        return [lines[0][1:], *lines[1:]]
    return lines


def config_transform(ctx: Context, codex_dir: Path, note: Note = warn) -> Edit:
    """The edit this run makes to config.toml's lines: notify, permissions, shared skills, then provider."""
    set_notify = kept_valid(partial(ensure_notify, codex_dir=codex_dir, python_bin=ctx.python), "notify", note,
                            conflicts=partial(key_conflicts, key="notify"))
    set_provider = kept_valid(provider_edit(ctx), "the model provider", note,
                              conflicts=None if ctx.options.oauth else provider_conflicts)

    def configure(lines: list[str]) -> list[str]:
        lines = set_notify(without_bom(lines))
        lines = ensure_permissions(lines, note)
        lines = ensure_shared_skills_disabled(lines, ctx.shared_skills_dir, note)
        return set_provider(lines)

    return configure


def ensure_config(ctx: Context, codex_dir: Path) -> None:
    config_path = codex_dir / "config.toml"
    changed = update_config(ctx, config_path, config_transform(ctx, codex_dir))
    if changed is None:
        return
    if not changed:
        info("Codex config already configured; skip")
        return
    if not ctx.files.dry_run:
        success(f"Configured Codex config: {config_path}")


@inject
@warns_on(OSError, ValueError, message="Failed to read {dst}: {reason}")
def update_config(files: Files, /, dst: Path, transform: Callable[[list[str]], list[str]]) -> bool:
    return files.update(dst, LINES, transform)


class Codex(Agent, key="codex", label="Codex", executable="codex"):
    files = CODEX_FILES

    @staticmethod
    def config_dir(env: Mapping[str, str], home: Path, platform: str) -> Path:
        if env.get("CODEX_DIR", ""):
            return Path(env["CODEX_DIR"])
        codex_home = env.get("CODEX_HOME", "").strip()
        if codex_home:
            return Path(codex_home)
        return home / ".codex"

    def title(self, ctx: Context) -> str:
        return f"Installing Codex assets and config to: {self.target_dir(ctx)}"

    @staticmethod
    def configure(ctx: Context, target: Path) -> None:
        ensure_config(ctx, target)
