"""Every write to an agent's config goes through Files.

Each method compares first and writes only when something changes. User-editable config is
backed up as `<name>.bak-<stamp>` before it is replaced; repo-owned code (plugins, extensions)
is not, since git history keeps its old versions. `changed` lists what this run wrote.
"""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
import difflib
import filecmp
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Literal, TypeVar

from omadotfile.console import info, item, line, warn
from omadotfile.core.codec import Codec

T = TypeVar("T")
Action = Literal["create", "update", "replace", "remove", "retire", "chmod"]
EXEC_BITS = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH

# Build artefacts in a local checkout; never installed.
IGNORED_NAMES = ("__pycache__",)


@dataclass(frozen=True)
class Change:
    """One filesystem change a dry run or check would make."""

    action: Action
    path: Path
    diff: tuple[str, ...] = ()


def text_diff(old: bytes | None, new: bytes, dst: Path) -> tuple[str, ...]:
    """Unified diff lines for UTF-8 text files; empty for binary or non-UTF-8 content."""
    if b"\x00" in new or (old is not None and b"\x00" in old):
        return ()
    try:
        new_text = new.decode("utf-8")
        old_text = "" if old is None else old.decode("utf-8")
    except UnicodeDecodeError:
        return ()
    old_lines = [] if old is None else old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    fromfile = "/dev/null" if old is None else str(dst)
    return tuple(
        entry.rstrip("\r\n")
        for entry in difflib.unified_diff(old_lines, new_lines, fromfile=fromfile, tofile=str(dst))
    )


def collect_tree(root: Path) -> tuple[set[Path], set[Path]]:
    """Relative paths of non-ignored files (including symlinks) and dirs under root."""
    files: set[Path] = set()
    dirs: set[Path] = set()
    if not root.is_dir() or root.is_symlink():
        return files, dirs

    def walk(current: Path, prefix: Path) -> None:
        for entry in sorted(current.iterdir()):
            if entry.name in IGNORED_NAMES:
                continue
            rel = prefix / entry.name
            if entry.is_dir() and not entry.is_symlink():
                dirs.add(rel)
                walk(entry, rel)
            else:
                files.add(rel)

    walk(root, Path())
    return files, dirs


def diff_tree(src: Path, dst: Path, *, show_diffs: bool) -> list[Change]:
    """Files under dst that replace_tree(src, dst) would create, replace or remove."""
    if dst.is_symlink() or dst.is_file():
        changes = [Change("replace", dst)]
        src_files, _ = collect_tree(src)
        for rel in sorted(src_files):
            diff = text_diff(None, (src / rel).read_bytes(), dst / rel) if show_diffs else ()
            changes.append(Change("create", dst / rel, diff))
        return changes
    src_files, src_dirs = collect_tree(src)
    dst_files, dst_dirs = collect_tree(dst)
    changes: list[Change] = []
    for rel in sorted(src_files | dst_files):
        s, d = src / rel, dst / rel
        if rel in src_files and rel not in dst_files:
            action: Action = "replace" if d.exists() else "create"
            diff = text_diff(None, s.read_bytes(), d) if show_diffs else ()
            changes.append(Change(action, d, diff))
        elif rel in dst_files and rel not in src_files:
            changes.append(Change("remove", d))
        elif d.is_symlink() or not filecmp.cmp(s, d, shallow=False):
            old_bytes = d.read_bytes() if d.is_file() and not d.is_symlink() else None
            diff = text_diff(old_bytes, s.read_bytes(), d) if show_diffs else ()
            changes.append(Change("replace", d, diff))
    if not changes:
        for rel in sorted(dst_dirs - src_dirs):
            changes.append(Change("remove", dst / rel))
        if not changes:
            changes.append(Change("replace", dst))
    return changes


def same_tree(left: Path, right: Path) -> bool:
    """Whether two directories hold the same names and file contents, ignoring IGNORED_NAMES."""
    if not right.is_dir() or right.is_symlink():
        return False
    compare = filecmp.dircmp(left, right, ignore=list(IGNORED_NAMES))
    # common_funny: a name that is a file on one side and a dir on the other.
    if compare.left_only or compare.right_only or compare.common_funny or compare.funny_files:
        return False
    _, mismatch, errors = filecmp.cmpfiles(left, right, compare.common_files, shallow=False)
    if mismatch or errors:
        return False
    return all(same_tree(left / name, right / name) for name in compare.common_dirs)


class Files:
    def __init__(self, stamp: str, backup: bool = True, keep: int = 1,
                 *, dry_run: bool = False, show_diffs: bool = False):
        self.stamp = stamp
        self.backup_enabled = backup
        self.keep = keep
        self.dry_run = dry_run
        self.show_diffs = show_diffs and dry_run
        self.changed: list[Path] = []
        self.changes: list[Change] = []

    def _record(self, change: Change) -> None:
        self.changed.append(change.path)
        self.changes.append(change)
        if self.show_diffs:
            item(f"would {change.action} {change.path}")
            for diff_line in change.diff:
                line(diff_line)

    @contextmanager
    def reporting(self, label: str) -> Generator[None, None, None]:
        """List `label` under the step once the block is done, if it wrote anything.

        So a rerun that leaves every file as it was lists none of them.
        """
        before = len(self.changed)
        yield
        if not self.dry_run and len(self.changed) > before:
            item(label)

    def mkdir(self, path: Path) -> None:
        """Create path and any missing parents, unless this is a dry run."""
        if not self.dry_run:
            path.mkdir(parents=True, exist_ok=True)

    def backup_path(self, path: Path) -> Path:
        return path.with_suffix(f"{path.suffix}.bak-{self.stamp}")

    def backup(self, path: Path) -> None:
        """Copy path to its backup for this run, unless backups are off or it does not exist."""
        if self.dry_run or not self.backup_enabled or not path.exists():
            return
        _ = shutil.copy2(path, self.backup_path(path))
        self.prune(path)

    def prune(self, path: Path) -> None:
        """Keep only the newest `keep` backups of path; backups named by hand are left alone."""
        if self.dry_run:
            return
        # Order by the fixed-width stamp in the name: copy2 keeps the source's mtime, so a
        # config restored with an old mtime would otherwise make the newest backup look oldest.
        # Only names this class writes count (retire adds `-<pid>` on a clash): a hand-made
        # `.bak-mine` would sort after every stamp and get the backup just taken pruned.
        ours = re.compile(rf"{re.escape(path.name)}\.bak-\d{{8}}-\d{{6}}(?:-\d+)?")
        backups = sorted((p for p in path.parent.glob(f"{path.name}.bak-*") if ours.fullmatch(p.name)),
                         key=lambda p: p.name)
        while len(backups) > self.keep:
            oldest = backups.pop(0)
            oldest.unlink()
            info(f"Removed old backup: {oldest.name}")

    def _write_text(self, dst: Path, content: str, *, backup: bool, mode: int | None,
                    action: Literal["replace", "update"]) -> bool:
        # Bytes, so a file that is not UTF-8 is replaced (and backed up) instead of raising.
        # Written with newline="\n" so the bytes match on Windows too, where text mode
        # would write \r\n and every run would rewrite (and back up) the file.
        new_bytes = content.encode("utf-8")
        if dst.exists() and not dst.is_dir() and dst.read_bytes() == new_bytes:
            return False
        if self.dry_run:
            exists = dst.exists() or dst.is_symlink()
            kind: Action = action if exists else "create"
            # Never show content or diff of a file written with an explicit mode (e.g. API keys).
            if mode is not None or not self.show_diffs:
                diff: tuple[str, ...] = ()
            else:
                old_bytes = dst.read_bytes() if dst.is_file() else None
                diff = text_diff(old_bytes, new_bytes, dst)
            self._record(Change(kind, dst, diff))
            return True
        dst.parent.mkdir(parents=True, exist_ok=True)
        if backup:
            self.backup(dst)
        if mode is None:
            _ = dst.write_text(content, encoding="utf-8", newline="\n")
        else:
            fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                _ = handle.write(content)
        self.changed.append(dst)
        return True

    def write_text(self, dst: Path, content: str, *, backup: bool = True,
                   mode: int | None = None) -> bool:
        """Write content to dst unless it is already there; `mode` applies to a new file."""
        return self._write_text(dst, content, backup=backup, mode=mode, action="replace")

    def update(self, dst: Path, codec: Codec[T], transform: Callable[[T], T], *,
               backup: bool = True, mode: int | None = None) -> bool:
        """Apply transform to dst's value (codec.empty() when dst is missing); write if it changed.

        The comparison is between values, so a file that only differs in formatting is left
        alone. Errors from reading, codec.load or transform propagate and nothing is written.
        """
        value = codec.load(dst.read_text(encoding="utf-8")) if dst.exists() else codec.empty()
        result = transform(value)
        if dst.exists() and result == value:
            return False
        return self._write_text(dst, codec.dump(result), backup=backup, mode=mode, action="update")

    def copy(self, src: Path, dst: Path, *, backup: bool = True) -> bool:
        """Copy src to dst unless dst already has the same content."""
        if dst.is_file() and filecmp.cmp(src, dst, shallow=False):
            return False
        if self.dry_run:
            exists = dst.exists() or dst.is_symlink()
            kind: Action = "replace" if exists else "create"
            old_bytes = dst.read_bytes() if dst.is_file() else None
            diff = text_diff(old_bytes, src.read_bytes(), dst) if self.show_diffs else ()
            self._record(Change(kind, dst, diff))
            return True
        dst.parent.mkdir(parents=True, exist_ok=True)
        if backup:
            self.backup(dst)
        _ = shutil.copy2(src, dst)
        self.changed.append(dst)
        return True

    def replace_tree(self, src: Path, dst: Path) -> bool:
        """Make dst a copy of the src directory, removing whatever else dst holds."""
        if not src.exists():
            warn(f"Source directory not found: {src}")
            return False
        if same_tree(src, dst):
            return False
        if self.dry_run:
            for change in diff_tree(src, dst, show_diffs=self.show_diffs):
                self._record(change)
            return True
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        elif dst.exists():
            shutil.rmtree(dst)
        _ = shutil.copytree(src, dst, ignore=shutil.ignore_patterns(*IGNORED_NAMES))
        self.changed.append(dst)
        return True

    def copy_items(self, src: Path, dst: Path) -> bool:
        """Replace each entry of the src directory in dst; other entries of dst stay."""
        if not src.exists():
            warn(f"Source directory not found: {src}")
            return False
        if not self.dry_run:
            dst.mkdir(parents=True, exist_ok=True)
        changed = False
        for entry in sorted(src.iterdir()):
            if entry.name in IGNORED_NAMES:
                continue
            target = dst / entry.name
            if entry.is_dir():
                changed = self.replace_tree(entry, target) or changed
                continue
            if target.is_file() and not target.is_symlink() and filecmp.cmp(entry, target, shallow=False):
                continue
            if self.dry_run:
                exists = target.exists() or target.is_symlink()
                kind: Action = "replace" if exists else "create"
                old_bytes = target.read_bytes() if target.is_file() and not target.is_symlink() else None
                diff = text_diff(old_bytes, entry.read_bytes(), target) if self.show_diffs else ()
                self._record(Change(kind, target, diff))
                changed = True
                continue
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            elif target.exists() or target.is_symlink():
                target.unlink()
            _ = shutil.copy2(entry, target)
            self.changed.append(target)
            changed = True
        return changed

    def retire(self, path: Path) -> None:
        """Rename a file that must no longer load to a backup name, even with backups off."""
        if not path.exists():
            return
        if self.dry_run:
            self._record(Change("retire", path))
            return
        if path.suffix:
            backup_path = path.with_suffix(f"{path.suffix}.bak-{self.stamp}")
        else:
            backup_path = path.with_name(f"{path.name}.bak-{self.stamp}")
        if backup_path.exists():
            backup_path = backup_path.with_suffix(f".bak-{self.stamp}-{os.getpid()}")
        _ = path.rename(backup_path)
        self.changed.append(path)
        self.prune(path)

    def remove(self, path: Path) -> bool:
        """Remove a file, symlink or directory if present; return whether anything was removed."""
        if not (path.is_symlink() or path.is_file() or path.is_dir()):
            return False
        if self.dry_run:
            self._record(Change("remove", path))
            return True
        if path.is_symlink() or path.is_file():
            path.unlink()
        else:
            shutil.rmtree(path)
        self.changed.append(path)
        return True

    def chmod(self, path: Path, mode: int) -> bool:
        """Set path's permission bits to mode. In dry-run, record drift on POSIX without changing it."""
        if not path.exists():
            return False
        if self.dry_run:
            if os.name != "nt" and (path.stat().st_mode & 0o777) != mode and path not in self.changed:
                self._record(Change("chmod", path))
                return True
            return False
        path.chmod(mode)
        return True

    def make_executable(self, path: Path) -> bool:
        """Add execute bits to path. In dry-run, record drift on POSIX without changing it."""
        if not path.exists():
            return False
        if self.dry_run:
            if os.name != "nt" and (path.stat().st_mode & EXEC_BITS) != EXEC_BITS and path not in self.changed:
                self._record(Change("chmod", path))
                return True
            return False
        path.chmod(path.stat().st_mode | EXEC_BITS)
        return True
