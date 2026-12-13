#!/usr/bin/env python3
"""List the coding-agent sessions that ran in a project directory, and show their last turns.

Reads the local session stores of the agent CLIs it knows and skips the ones that are not
installed: Claude Code, Codex, Antigravity CLI (agy), oh-my-pi (omp) and OMO Native (omo).
Read-only, standard library only.

    agent_sessions.py [PROJECT_DIR] [--since YYYY-MM-DD] [--limit N] [--tail TURNS] [--chars N]

Prints one line per session first, then details for the newest --limit sessions.
Only this machine is read: sessions on other machines need their own run there.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

# Environment variables that move a CLI's store away from the home directory.
HOME_ENV_VARS = ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "OMP_AGENT_DIR", "PI_CODING_AGENT_DIR",
                 "OMO_CODING_AGENT_DIR")

# User-role text that the harness injected rather than the person typed.
INJECTED_PREFIXES = ("<", "# AGENTS.md", "Caveat:", "This session is being continued")


@dataclass
class Session:
    cli: str
    path: str
    session_id: str
    cwd: str
    mtime: float
    size: int
    first_prompt: Optional[str]


@dataclass
class Turn:
    role: str  # "user" or "assistant"
    text: str


def claude_dir_name(path: str) -> str:
    """Claude Code names a project directory after its path with every non-alphanumeric char as '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def is_under(path: str, root: str) -> bool:
    path = os.path.normpath(path)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def is_real_prompt(text: str) -> bool:
    text = text.strip()
    return bool(text) and not text.startswith(INJECTED_PREFIXES)


def read_json_lines(path: str, start: int = 0) -> Iterator[dict]:
    with open(path, "rb") as f:
        if start:
            f.seek(start)
            f.readline()  # drop the partial line
        for raw in f:
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if isinstance(d, dict):
                yield d


def block_text(content, types=("text", "input_text", "output_text")) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") in types and b.get("text"))
    return ""


# --- per-CLI record readers: each yields ("user" | "assistant" | "summary", text) ----------

def claude_records(rows: Iterator[dict]):
    for d in rows:
        msg = d.get("message") if isinstance(d.get("message"), dict) else {}
        if d.get("type") == "user":
            content = msg.get("content")
            if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result"
                                                 for b in content):
                continue
            text = block_text(content)
            if d.get("isCompactSummary"):
                yield "summary", text
            elif not d.get("isMeta") and is_real_prompt(text):
                yield "user", text
        elif d.get("type") == "assistant":
            text = block_text(msg.get("content"), ("text",))
            if text.strip():
                yield "assistant", text


def codex_records(rows: Iterator[dict]):
    for d in rows:
        p = d.get("payload") or {}
        if d.get("type") == "response_item" and p.get("type") == "message":
            text = block_text(p.get("content"))
            if p.get("role") == "user" and is_real_prompt(text):
                yield "user", text
            elif p.get("role") == "assistant" and text.strip():
                yield "assistant", text
        elif d.get("type") == "compacted":
            yield "summary", p.get("message") or ""


def agy_records(rows: Iterator[dict]):
    for d in rows:
        t, text = d.get("type"), d.get("content") or ""
        if t == "USER_INPUT":
            m = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", text, re.S)
            text = m.group(1) if m else text
            if is_real_prompt(text):
                yield "user", text
        elif t == "PLANNER_RESPONSE" and text.strip():
            yield "assistant", text
        elif t == "CHECKPOINT":
            yield "summary", text


def pi_records(rows: Iterator[dict]):
    """oh-my-pi and OMO Native share this format."""
    for d in rows:
        if d.get("type") == "compaction":
            yield "summary", d.get("summary") or ""
        elif d.get("type") == "message" and isinstance(d.get("message"), dict):
            m = d["message"]
            text = block_text(m.get("content"), ("text",))
            if m.get("role") == "user" and is_real_prompt(text):
                yield "user", text
            elif m.get("role") == "assistant" and text.strip():
                yield "assistant", text


READERS = {"claude": claude_records, "codex": codex_records, "agy": agy_records,
           "omp": pi_records, "omo": pi_records}


def first_prompt(cli: str, path: str, max_records: int = 2000) -> Optional[str]:
    rows = read_json_lines(path)
    for i, (kind, text) in enumerate(READERS[cli](rows)):
        if kind == "user":
            return text.strip()
        if i >= max_records:
            break
    return None


def first_value(path: str, pick, max_lines: int = 20):
    for i, d in enumerate(read_json_lines(path)):
        v = pick(d)
        if v:
            return v
        if i >= max_lines:
            return None
    return None


# --- discovery per CLI ----------------------------------------------------------------------

def _session(cli, path, sid, cwd, prompt=None) -> Session:
    st = os.stat(path)
    return Session(cli, path, sid, cwd, st.st_mtime, st.st_size,
                   prompt if prompt is not None else first_prompt(cli, path))


def find_claude(root: str, home: Path) -> list[Session]:
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude") / "projects"
    prefix = claude_dir_name(root)
    out = []
    for d in glob.glob(str(base / (glob.escape(prefix) + "*"))):
        if not os.path.isdir(d):
            continue
        for f in glob.glob(os.path.join(glob.escape(d), "*.jsonl")):  # top level only: no subagents
            cwd = first_value(f, lambda r: r.get("cwd"))
            if cwd and is_under(cwd, root):
                out.append(_session("claude", f, Path(f).stem, cwd))
    return out


def find_codex(root: str, home: Path) -> list[Session]:
    base = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    out = []
    files = glob.glob(str(base / "sessions" / "**" / "rollout-*.jsonl"), recursive=True)
    files += glob.glob(str(base / "archived_sessions" / "**" / "rollout-*.jsonl"), recursive=True)
    for f in files:
        meta = first_value(f, lambda r: r.get("payload") if r.get("type") == "session_meta" else None, 3)
        if meta and meta.get("cwd") and is_under(meta["cwd"], root):
            out.append(_session("codex", f, str(meta.get("id", Path(f).stem)), meta["cwd"]))
    return out


def find_agy(root: str, home: Path) -> list[Session]:
    out = []
    for hist in glob.glob(str(home / ".gemini" / "antigravity*" / "history.jsonl")):
        base = Path(hist).parent
        convs: dict[str, tuple[str, str]] = {}
        for d in read_json_lines(hist):
            cid, ws = d.get("conversationId"), d.get("workspace") or ""
            if cid and cid not in convs and is_under(ws, root):
                convs[cid] = (ws, (d.get("display") or "").strip())
        for cid, (ws, prompt) in convs.items():
            f = base / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            if f.exists():
                out.append(_session("agy", str(f), cid, ws, prompt or None))
    return out


def find_pi(root: str, home: Path, cli: str, base: Path) -> list[Session]:
    out = []
    for f in glob.glob(str(base / "*" / "*.jsonl")):
        head = first_value(f, lambda r: r if r.get("type") == "session" else None, 5)
        if head and head.get("cwd") and is_under(head["cwd"], root):
            out.append(_session(cli, f, str(head.get("id", Path(f).stem)), head["cwd"]))
    return out


def parse_since(value: str) -> float:
    return datetime.fromisoformat(value).replace(tzinfo=None).timestamp()


def find_sessions(root: str, home: Optional[Path] = None, since: float = 0) -> list[Session]:
    root = os.path.normpath(os.path.abspath(os.path.expanduser(root)))
    home = Path(home) if home else Path.home()
    omp = Path(os.environ.get("OMP_AGENT_DIR") or os.environ.get("PI_CODING_AGENT_DIR")
               or home / ".omp" / "agent")
    omo = Path(os.environ.get("OMO_CODING_AGENT_DIR") or home / ".omo" / "agent")
    found = (find_claude(root, home) + find_codex(root, home) + find_agy(root, home)
             + find_pi(root, home, "omp", omp / "sessions") + find_pi(root, home, "omo", omo / "sessions"))
    return sorted((x for x in found if x.mtime >= since), key=lambda x: x.mtime, reverse=True)


# --- tail -------------------------------------------------------------------------------------

def tail(session: Session, turns: int = 3, window: int = 4 << 20) -> tuple[list[Turn], str]:
    """Return the last `turns` user prompts, each followed by the final assistant text before the
    next prompt, and the latest compaction summary in the file ("" if none)."""
    reader = READERS[session.cli]
    summary = ""
    for kind, text in reader(read_json_lines(session.path)):
        if kind == "summary":
            summary = text.strip()
    start = max(0, session.size - window)
    while True:
        result: list[Turn] = []
        for kind, text in reader(read_json_lines(session.path, start)):
            if kind == "user":
                result.append(Turn("user", text.strip()))
            elif kind == "assistant" and result:
                if result[-1].role == "assistant":
                    result[-1] = Turn("assistant", text.strip())
                else:
                    result.append(Turn("assistant", text.strip()))
        if sum(t.role == "user" for t in result) >= turns or start == 0:
            break
        start = max(0, start - window * 4)
    users = [i for i, t in enumerate(result) if t.role == "user"]
    return (result[users[-turns]:] if len(users) >= turns else result), summary


# --- output -----------------------------------------------------------------------------------

def short(text: Optional[str], n: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def human_size(n: int) -> str:
    for unit in ("B", "K", "M", "G"):
        if n < 1024 or unit == "G":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return str(n)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("project", nargs="?", default=".", help="project directory (default: current)")
    ap.add_argument("--since", metavar="DATE", help="only sessions active since DATE (YYYY-MM-DD)")
    ap.add_argument("--limit", type=int, default=10, help="sessions to show in detail (default 10)")
    ap.add_argument("--tail", type=int, default=0, metavar="TURNS",
                    help="also print the last TURNS turns of each listed session")
    ap.add_argument("--chars", type=int, default=600, help="truncate each text to N chars (default 600)")
    a = ap.parse_args(argv)

    root = os.path.normpath(os.path.abspath(os.path.expanduser(a.project)))
    found = find_sessions(root, since=parse_since(a.since) if a.since else 0)
    rows = []
    for x in found:
        when = datetime.fromtimestamp(x.mtime, timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
        rel = os.path.relpath(x.cwd, root)
        rows.append((x, when, "" if rel == "." else f" [{rel}]"))
    print(f"{len(found)} agent sessions under {root}, newest first")
    for x, when, where in rows:
        print(f"{x.cli:6} {when} {human_size(x.size):>6} {x.session_id[:13]}{where}  {short(x.first_prompt, 70)}")
    for x, when, where in rows[: a.limit]:
        print(f"\n{x.cli:6} {when}  {human_size(x.size):>6}  {x.session_id[:13]}{where}")
        print(f"  file:  {x.path}")
        print(f"  first: {short(x.first_prompt, 160)}")
        if a.tail:
            turns, summary = tail(x, a.tail)
            if summary:
                print(f"  latest compaction summary: {short(summary, a.chars)}")
            for t in turns:
                print(f"  {t.role:9}: {short(t.text, a.chars)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
