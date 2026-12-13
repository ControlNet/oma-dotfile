"""Tests for the project-manager skill's agent_sessions.py.

Agent session stores are synthetic stand-ins in a temporary HOME.
"""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "project-manager" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import agent_sessions as s  # noqa: E402


def write_jsonl(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


class FakeHome(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.proj = self.home / "work" / "proj.x"
        self.other = self.home / "work" / "other"
        for p in (self.proj, self.other, self.proj / "wt" / "a"):
            p.mkdir(parents=True, exist_ok=True)
        self.env = {"HOME": str(self.home), "USERPROFILE": str(self.home)}  # Windows reads USERPROFILE
        clean = {k: v for k, v in os.environ.items() if k not in s.HOME_ENV_VARS}
        patcher = mock.patch.dict(os.environ, clean, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self._make_claude()
        self._make_codex()
        self._make_agy()
        self._make_pi(".omp/agent/sessions", "omp")
        self._make_pi(".omo/agent/sessions", "omo")

    def tearDown(self):
        self.tmp.cleanup()

    # --- fixtures, one per CLI format -------------------------------------------------
    def _make_claude(self):
        base = self.home / ".claude" / "projects"
        cwd = str(self.proj)
        write_jsonl(base / s.claude_dir_name(cwd) / "c1.jsonl", [
            {"type": "user", "cwd": cwd, "timestamp": "2026-12-01T00:00:00Z",
             "message": {"role": "user", "content": "<system-reminder>injected</system-reminder>"}},
            {"type": "user", "cwd": cwd, "timestamp": "2026-12-01T00:00:01Z",
             "message": {"role": "user", "content": "claude first prompt"}},
            {"type": "assistant", "cwd": cwd, "timestamp": "2026-12-01T00:00:02Z",
             "message": {"role": "assistant", "content": [{"type": "text", "text": "claude answer one"}]}},
            {"type": "user", "cwd": cwd, "timestamp": "2026-12-01T00:00:03Z",
             "message": {"role": "user", "content": [{"type": "tool_result", "content": "tool output"}]}},
            {"type": "user", "cwd": cwd, "isCompactSummary": True, "timestamp": "2026-12-01T00:00:04Z",
             "message": {"role": "user", "content": "This session is being continued: summary text"}},
            {"type": "user", "cwd": cwd, "timestamp": "2026-12-01T00:00:05Z",
             "message": {"role": "user", "content": [{"type": "text", "text": "claude second prompt"}]}},
            {"type": "assistant", "cwd": cwd, "timestamp": "2026-12-01T00:00:06Z",
             "message": {"role": "assistant", "content": [{"type": "text", "text": "claude answer two"}]}},
        ])
        # a worktree inside the project: same prefix, still belongs to the project
        wt = str(self.proj / "wt" / "a")
        write_jsonl(base / s.claude_dir_name(wt) / "c2.jsonl", [
            {"type": "user", "cwd": wt, "timestamp": "2026-12-02T00:00:00Z",
             "message": {"role": "user", "content": "worktree prompt"}},
        ])
        # a sibling whose sanitized name shares the prefix but is a different directory
        sib = str(self.home / "work" / "proj.x-2")  # sanitizes to the project name + "-2"
        write_jsonl(base / s.claude_dir_name(sib) / "c3.jsonl", [
            {"type": "user", "cwd": sib, "timestamp": "2026-12-02T00:00:00Z",
             "message": {"role": "user", "content": "sibling prompt"}},
        ])

    def _make_codex(self):
        d = self.home / ".codex" / "sessions" / "2026" / "12" / "01"
        write_jsonl(d / "rollout-2026-12-01T00-00-00-aaaa.jsonl", [
            {"timestamp": "2026-12-01T01:00:00Z", "type": "session_meta",
             "payload": {"id": "aaaa", "cwd": str(self.proj)}},
            {"timestamp": "2026-12-01T01:00:01Z", "type": "response_item",
             "payload": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": "<environment_context>x</environment_context>"}]}},
            {"timestamp": "2026-12-01T01:00:02Z", "type": "response_item",
             "payload": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": "codex prompt"}]}},
            {"timestamp": "2026-12-01T01:00:03Z", "type": "compacted",
             "payload": {"message": "codex compact summary"}},
            {"timestamp": "2026-12-01T01:00:04Z", "type": "response_item",
             "payload": {"type": "message", "role": "assistant",
                         "content": [{"type": "output_text", "text": "codex answer"}]}},
        ])
        write_jsonl(d / "rollout-2026-12-01T00-00-00-bbbb.jsonl", [
            {"timestamp": "2026-12-01T01:00:00Z", "type": "session_meta",
             "payload": {"id": "bbbb", "cwd": str(self.other)}},
        ])

    def _make_agy(self):
        base = self.home / ".gemini" / "antigravity-cli"
        write_jsonl(base / "history.jsonl", [
            {"display": "agy prompt", "timestamp": 1796000000000, "workspace": str(self.proj),
             "conversationId": "conv1"},
            {"display": "/usage", "timestamp": 1796000000001, "workspace": str(self.proj),
             "type": "slash_command"},
            {"display": "elsewhere", "timestamp": 1796000000002, "workspace": str(self.other),
             "conversationId": "conv2"},
        ])
        write_jsonl(base / "brain" / "conv1" / ".system_generated" / "logs" / "transcript.jsonl", [
            {"type": "USER_INPUT", "created_at": "2026-12-03T00:00:00Z",
             "content": "<ctx>noise</ctx><USER_REQUEST>agy prompt</USER_REQUEST>"},
            {"type": "CHECKPOINT", "created_at": "2026-12-03T00:00:01Z", "content": "agy summary"},
            {"type": "PLANNER_RESPONSE", "created_at": "2026-12-03T00:00:02Z", "content": "agy answer"},
        ])
        write_jsonl(base / "brain" / "conv2" / ".system_generated" / "logs" / "transcript.jsonl", [
            {"type": "USER_INPUT", "created_at": "2026-12-03T00:00:00Z", "content": "elsewhere"},
        ])

    def _make_pi(self, rel, tag):
        d = self.home / rel / "-work-proj"
        write_jsonl(d / f"2026-12-04_{tag}.jsonl", [
            {"type": "session", "id": f"{tag}1", "timestamp": "2026-12-04T00:00:00Z", "cwd": str(self.proj)},
            {"type": "message", "timestamp": "2026-12-04T00:00:01Z",
             "message": {"role": "user", "content": [{"type": "text", "text": f"{tag} prompt"}]}},
            {"type": "message", "timestamp": "2026-12-04T00:00:02Z",
             "message": {"role": "toolResult", "content": [{"type": "text", "text": "tool"}]}},
            {"type": "compaction", "timestamp": "2026-12-04T00:00:03Z", "summary": f"{tag} summary"},
            {"type": "message", "timestamp": "2026-12-04T00:00:04Z",
             "message": {"role": "assistant", "content": [{"type": "text", "text": f"{tag} answer"}]}},
        ])
        write_jsonl(d / f"2026-12-04_{tag}_other.jsonl", [
            {"type": "session", "id": f"{tag}2", "timestamp": "2026-12-04T00:00:00Z", "cwd": str(self.other)},
        ])

    # --- tests --------------------------------------------------------------------------
    def find(self):
        return s.find_sessions(str(self.proj), home=self.home)

    def test_finds_every_cli_and_only_this_project(self):
        found = self.find()
        clis = sorted(x.cli for x in found)
        self.assertEqual(clis, ["agy", "claude", "claude", "codex", "omo", "omp"])
        firsts = {x.first_prompt for x in found}
        self.assertIn("worktree prompt", firsts)  # subdirectory of the project counts
        for bad in ("sibling prompt", "elsewhere", None):
            self.assertNotIn(bad, firsts)

    def test_first_prompt_skips_injected_text(self):
        by_cli = {x.cli: x for x in self.find() if x.first_prompt != "worktree prompt"}
        self.assertEqual(by_cli["claude"].first_prompt, "claude first prompt")
        self.assertEqual(by_cli["codex"].first_prompt, "codex prompt")
        self.assertEqual(by_cli["agy"].first_prompt, "agy prompt")
        self.assertEqual(by_cli["omp"].first_prompt, "omp prompt")

    def test_tail_extracts_turns_and_latest_summary(self):
        for x in self.find():
            if x.first_prompt == "worktree prompt":
                continue
            turns, summary = s.tail(x, turns=5)
            users = [t.text for t in turns if t.role == "user"]
            texts = " ".join(t.text for t in turns)
            self.assertTrue(users, x.cli)
            self.assertNotIn("tool output", texts)
            self.assertNotIn("<system-reminder>", texts)
            self.assertNotIn("<environment_context>", texts)
            if x.cli == "claude":
                self.assertEqual(users, ["claude first prompt", "claude second prompt"])
                self.assertIn("summary text", summary)
                self.assertEqual(turns[-1].text, "claude answer two")
            if x.cli == "codex":
                self.assertEqual(summary, "codex compact summary")
            if x.cli in ("omp", "omo"):
                self.assertEqual(summary, f"{x.cli} summary")
                self.assertEqual(turns[-1].text, f"{x.cli} answer")
            if x.cli == "agy":
                self.assertEqual(users, ["agy prompt"])
                self.assertEqual(summary, "agy summary")

    def test_tail_respects_turn_limit(self):
        claude = next(x for x in self.find() if x.cli == "claude" and x.first_prompt == "claude first prompt")
        turns, _ = s.tail(claude, turns=1)
        self.assertEqual([t.text for t in turns], ["claude second prompt", "claude answer two"])

    def test_cli_runs_end_to_end(self):
        script = SCRIPTS / "agent_sessions.py"
        env = {k: v for k, v in os.environ.items() if k not in s.HOME_ENV_VARS}
        env.update(self.env)
        out = subprocess.run([sys.executable, "-I", str(script), str(self.proj), "--tail", "1"],
                             capture_output=True, text=True, env=env, check=True).stdout
        for word in ("claude", "codex", "agy", "omp", "omo", "claude answer two"):
            self.assertIn(word, out)
        self.assertNotIn("elsewhere", out)

    def test_since_filters_old_sessions(self):
        old = next(x for x in self.find() if x.cli == "codex")
        os.utime(old.path, (0, 0))  # 1970
        kept = s.find_sessions(str(self.proj), home=self.home, since=s.parse_since("2000-01-01"))
        self.assertNotIn(old.path, [x.path for x in kept])
        self.assertEqual(len(kept), len(self.find()) - 1)

    def test_overview_comes_before_details(self):
        script = SCRIPTS / "agent_sessions.py"
        env = {k: v for k, v in os.environ.items() if k not in s.HOME_ENV_VARS}
        env.update(self.env)
        out = subprocess.run([sys.executable, "-I", str(script), str(self.proj), "--tail", "1", "--limit", "2"],
                             capture_output=True, text=True, env=env, check=True).stdout
        overview, _, details = out.partition("\n\n")
        self.assertEqual(len([l for l in overview.splitlines()[1:] if l.strip()]), 6)  # every session, one line
        self.assertEqual(details.count("file:"), 2)  # details only for --limit sessions

    def test_missing_cli_dirs_are_fine(self):
        empty = Path(self.tmp.name) / "emptyhome"
        empty.mkdir()
        self.assertEqual(s.find_sessions(str(self.proj), home=empty), [])


if __name__ == "__main__":
    unittest.main()
