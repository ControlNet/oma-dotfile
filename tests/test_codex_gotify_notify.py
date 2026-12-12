"""Synthetic notification events; all delivery and summarization are mocked."""

from contextlib import closing
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from support import TestCase


SCRIPT = Path(__file__).resolve().parents[1] / "config" / "codex" / "codex-gotify-notify.py"
SPEC = importlib.util.spec_from_file_location("codex_gotify_notify", SCRIPT)
notify = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(notify)

# Upstream rust-v0.153.4 prompt with synthetic conversation content.
RECAP_PROMPT = (
    "Write a brief catch-up for a user returning to this Codex task. "
    "In at most 40 words and one or two plain-text sentences, explain the "
    "objective, what was completed or learned, and the next step or blocker. "
    "Mention changed files, tests, approvals, or requested decisions only "
    "when relevant. Never claim changes were made or tests passed unless "
    "the conversation confirms it. If the task is complete, say so instead "
    "of inventing more work. Use the user's language; omit greetings, "
    "markdown, lists, and tool chatter.\n\nRecent conversation:\n"
    "User: Investigate recap notifications."
)


class RecapNotificationTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "GOTIFY_URL": "https://gotify.invalid",
            "GOTIFY_TOKEN_FOR_CODEX": "synthetic-test-only-not-a-credential",
            # Not the real ~/.codex; with the env cleared, Windows has no home to fall back to.
            "CODEX_HOME": self.enterContext(tempfile.TemporaryDirectory()),
        }, clear=True))
        self.log = self.enterContext(patch.object(notify, "_log_line"))
        self.process_scan = self.enterContext(
            patch.object(notify, "_is_codex_acp_process_tree", return_value=False)
        )
        self.source_scan = self.enterContext(
            patch.object(notify, "_thread_source_flags", return_value={})
        )
        self.summary = self.enterContext(
            patch.object(notify, "_summarize_with_llm", return_value="Test summary")
        )
        self.dedup = self.enterContext(
            patch.object(notify, "_should_send", return_value=True)
        )
        self.push = self.enterContext(patch.object(notify, "_push_gotify"))
        self.enterContext(patch.object(
            notify, "_open_url",
            side_effect=AssertionError("Network access is forbidden in this test"),
        ))

    def run_event(self, prompt, *, assistant='{"recap":"Investigation complete."}'):
        payload = {
            "type": "agent-turn-complete",
            "thread-id": "synthetic-notification-thread",
            "input-messages": [prompt],
            "last-assistant-message": assistant,
        }
        with patch.object(sys, "argv", [str(SCRIPT), json.dumps(payload)]):
            self.assertEqual(notify.main(), 0)

    def assert_skipped(self, reason):
        self.process_scan.assert_not_called()
        self.source_scan.assert_not_called()
        self.summary.assert_not_called()
        self.dedup.assert_not_called()
        self.push.assert_not_called()
        self.assertTrue(any(
            f"run_skip reason={reason}" in call.args[0]
            for call in self.log.call_args_list
        ))

    def test_recap_skips_before_scans_summary_and_delivery(self):
        self.run_event(RECAP_PROMPT)
        self.assert_skipped("conversation_recap")

    def test_recap_accepts_case_and_whitespace_variations(self):
        self.run_event("\n " + RECAP_PROMPT.upper().replace(" ", "\n  "))
        self.assert_skipped("conversation_recap")

    def test_nested_stdin_payload_is_filtered(self):
        payload = {"hook_event": {
            "event_type": "after_agent",
            "input_messages": [{"type": "text", "text": RECAP_PROMPT}],
            "last_assistant_message": '{"recap":"Investigation complete."}',
        }}
        with patch.object(sys, "argv", [str(SCRIPT)]), \
                patch.object(sys, "stdin", io.StringIO(json.dumps(payload))):
            self.assertEqual(notify.main(), 0)
        self.assert_skipped("conversation_recap")

    def test_gotify_notify_off_skips_before_scans_summary_and_delivery(self):
        for off_value in ("0", "false", "no", "off", " FALSE "):
            with self.subTest(value=off_value):
                self.push.reset_mock()
                self.log.reset_mock()
                with patch.dict(os.environ, {"GOTIFY_NOTIFY": off_value}):
                    self.run_event("Fix the failing test.")
                self.assert_skipped("gotify_notify_off")

    def test_empty_and_true_toggle_values_use_shared_spellings(self):
        for on_value in ("", "   ", "1", "true", "yes", "on", " YES "):
            with self.subTest(gotify_notify=on_value):
                self.push.reset_mock()
                with patch.dict(os.environ, {"GOTIFY_NOTIFY": on_value}):
                    self.run_event("Fix the failing test.")
                self.push.assert_called_once()

        completion = {
            "type": "agent-turn-complete",
            "thread-id": "synthetic-thread",
            "last-assistant-message": "Done.",
        }
        with patch.dict(os.environ, {"CODEX_NOTIFY_COMPLETE": "", "OPENCODE_NOTIFY_COMPLETE": ""}):
            self.assertEqual(notify._extract_message(completion, False)[0], "✅ Done.")
        with patch.dict(os.environ, {"CODEX_NOTIFY_COMPLETE": "", "OPENCODE_NOTIFY_COMPLETE": "0"}):
            self.assertEqual(notify._extract_message(completion, False), ("", ""))
        subagent = {"type": "subagent-complete", "thread-id": "synthetic-thread"}
        with patch.dict(os.environ, {"CODEX_NOTIFY_SUBAGENT": "", "OPENCODE_NOTIFY_SUBAGENT": "on"}):
            self.assertEqual(notify._extract_message(subagent, False), ("✅ Subagent task completed", ""))
        with patch.dict(os.environ, {"CODEX_NOTIFY_SUBAGENT": "", "OPENCODE_NOTIFY_SUBAGENT": ""}):
            self.assertEqual(notify._extract_message(subagent, False), ("", ""))

    def test_ordinary_completion_with_recap_output_still_notifies(self):
        self.run_event("Summarize our conversation.")
        self.summary.assert_called_once()
        self.push.assert_called_once()

    def test_a_duplicate_event_is_dropped_before_it_is_summarized(self):
        # Given the same event was just sent: the summarizer may word it differently each time,
        # so the check must key on the event's own text and run first.
        self.dedup.return_value = False
        self.run_event("Summarize our conversation.", assistant="Investigation complete.")
        self.assertIn("Investigation complete.", self.dedup.call_args.args[1])
        self.summary.assert_not_called()
        self.push.assert_not_called()

    def test_quoted_recap_prompt_still_notifies(self):
        self.run_event("Explain this internal prompt:\n" + RECAP_PROMPT)
        self.push.assert_called_once()

    def test_partial_signatures_still_notify(self):
        for prompt in (
            RECAP_PROMPT.split("In at most", 1)[0],
            RECAP_PROMPT.replace("Recent conversation:", "Conversation:"),
            RECAP_PROMPT.replace("In at most 40 words", "In at most 80 words"),
        ):
            with self.subTest(prompt=prompt):
                self.push.reset_mock()
                self.run_event(prompt)
                self.push.assert_called_once()

    def test_non_completion_event_is_not_classified_as_recap(self):
        self.assertFalse(notify._is_conversation_recap_event({
            "type": "permission-requested", "input-messages": [RECAP_PROMPT],
        }))

    def test_title_generation_filter_is_preserved(self):
        self.run_event(
            "Generate a concise, single-line task title. "
            "Do not answer the request. User prompt: Investigate notifications."
        )
        self.assert_skipped("thread_title_generation")


# Schema copied from codex-cli 0.160.0 goals_1.sqlite; rows are synthetic.
GOALS_SCHEMA = """
CREATE TABLE thread_goals (
    thread_id TEXT PRIMARY KEY NOT NULL,
    goal_id TEXT NOT NULL,
    objective TEXT NOT NULL,
    status TEXT NOT NULL,
    token_budget INTEGER,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    time_used_seconds INTEGER NOT NULL DEFAULT 0,
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);
CREATE TABLE thread_goal_continuation_deferrals (
    thread_id TEXT PRIMARY KEY NOT NULL
);
"""
GOAL_THREAD = "synthetic-goal-thread"


class GoalContinuationTests(TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.goals_db = self.tmp / "goals_1.sqlite"
        self.enterContext(patch.dict(os.environ, {
            "GOTIFY_URL": "https://gotify.invalid",
            "GOTIFY_TOKEN_FOR_CODEX": "synthetic-test-only-not-a-credential",
            "CODEX_NOTIFY_GOALS_DB": str(self.goals_db),
        }, clear=True))
        self.log = self.enterContext(patch.object(notify, "_log_line"))
        self.enterContext(
            patch.object(notify, "_is_codex_acp_process_tree", return_value=False)
        )
        self.enterContext(patch.object(notify, "_thread_source_flags", return_value={}))
        self.summary = self.enterContext(
            patch.object(notify, "_summarize_with_llm", return_value="Test summary")
        )
        self.enterContext(patch.object(notify, "_should_send", return_value=True))
        self.push = self.enterContext(patch.object(notify, "_push_gotify"))
        self.enterContext(patch.object(
            notify, "_open_url",
            side_effect=AssertionError("Network access is forbidden in this test"),
        ))

    def write_goal(self, status, *, deferred=False):
        with closing(sqlite3.connect(self.goals_db)) as conn, conn:
            conn.executescript(GOALS_SCHEMA)
            conn.execute(
                "INSERT INTO thread_goals (thread_id, goal_id, objective, status, "
                "created_at_ms, updated_at_ms) VALUES (?, 'goal-1', 'Watch job', ?, 1, 1)",
                (GOAL_THREAD, status),
            )
            if deferred:
                conn.execute(
                    "INSERT INTO thread_goal_continuation_deferrals VALUES (?)",
                    (GOAL_THREAD,),
                )

    def run_event(self, *, event_type="agent-turn-complete"):
        payload = {
            "type": event_type,
            "thread-id": GOAL_THREAD,
            "input-messages": ["Keep watching the queue."],
            "last-assistant-message": "Queue still running; waiting for exit.",
        }
        with patch.object(sys, "argv", [str(SCRIPT), json.dumps(payload)]):
            self.assertEqual(notify.main(), 0)

    def test_active_goal_turn_is_skipped_before_summary(self):
        self.write_goal("active")
        self.run_event()
        self.summary.assert_not_called()
        self.push.assert_not_called()
        self.assertTrue(any(
            "run_skip reason=goal_continuation" in call.args[0]
            for call in self.log.call_args_list
        ))

    def test_finished_or_stopped_goal_still_notifies(self):
        for status in ("complete", "paused", "blocked", "usage_limited", "budget_limited"):
            with self.subTest(status=status):
                self.goals_db.unlink(missing_ok=True)
                self.push.reset_mock()
                self.write_goal(status)
                self.run_event()
                self.push.assert_called_once()

    def test_deferred_continuation_still_notifies(self):
        self.write_goal("active", deferred=True)
        self.run_event()
        self.push.assert_called_once()

    def test_thread_without_goal_still_notifies(self):
        self.write_goal("active")
        with closing(sqlite3.connect(self.goals_db)) as conn, conn:
            conn.execute("UPDATE thread_goals SET thread_id = 'other-thread'")
        self.run_event()
        self.push.assert_called_once()

    def test_missing_or_unreadable_goals_db_fails_open(self):
        self.run_event()
        self.push.assert_called_once()

        self.push.reset_mock()
        self.goals_db.write_text("not a sqlite database")
        self.run_event()
        self.push.assert_called_once()

    def test_opt_in_env_keeps_goal_continuation_notifications(self):
        self.write_goal("active")
        with patch.dict(os.environ, {"CODEX_NOTIFY_GOAL_CONTINUATION": "true"}):
            self.run_event()
        self.push.assert_called_once()

    def test_permission_request_during_active_goal_still_notifies(self):
        self.write_goal("active")
        self.run_event(event_type="permission-request")
        self.push.assert_called_once()

    def test_default_goals_db_uses_newest_schema_version(self):
        codex_home = self.tmp / ".codex"
        codex_home.mkdir()
        for name in ("goals_1.sqlite", "goals_2.sqlite", "goals_10.sqlite"):
            (codex_home / name).touch()
        with patch.dict(os.environ, {"CODEX_NOTIFY_GOALS_DB": "", "CODEX_HOME": ""}), \
                patch.object(notify.Path, "home", return_value=self.tmp):
            self.assertEqual(notify._goals_db_path(), codex_home / "goals_10.sqlite")


class CodexHomeTests(TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.tmp / "home"
        self.codex_home = self.tmp / "custom-codex"
        self.enterContext(patch.object(notify.Path, "home", return_value=self.home))
        self.enterContext(patch.dict(os.environ, {
            "CODEX_HOME": str(self.codex_home),
            "CODEX_NOTIFY_SESSIONS_DIR": "",
            "CODEX_NOTIFY_GOALS_DB": "",
            "CODEX_NOTIFY_TUI_LOG_FILE": "",
        }))

    def test_default_paths_follow_codex_home(self):
        self.codex_home.mkdir()
        (self.codex_home / "goals_3.sqlite").touch()
        self.assertEqual(notify._sessions_root_path(), self.codex_home / "sessions")
        self.assertEqual(notify._goals_db_path(), self.codex_home / "goals_3.sqlite")
        self.assertEqual(notify._tui_log_path(), self.codex_home / "log" / "codex-tui.log")
        self.assertEqual(notify._dedup_cache_path(), self.codex_home / ".gotify-notify-cache.json")

    def test_execution_log_is_written_under_codex_home(self):
        notify._log_line("probe")
        log = self.codex_home / "log" / "gotify-notify.log"
        self.assertIn("probe", log.read_text(encoding="utf-8"))
        self.assertFalse((self.home / ".codex").exists())

    def test_blank_codex_home_falls_back_to_home_dot_codex(self):
        with patch.dict(os.environ, {"CODEX_HOME": "  "}):
            self.assertEqual(notify._sessions_root_path(), self.home / ".codex" / "sessions")

    def test_explicit_path_env_still_wins(self):
        custom = self.tmp / "elsewhere" / "tui.log"
        with patch.dict(os.environ, {"CODEX_NOTIFY_TUI_LOG_FILE": str(custom)}):
            self.assertEqual(notify._tui_log_path(), custom)


class MessageTextTests(TestCase):
    """What a completion says; the source scans, summarizer and delivery are mocked."""

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "GOTIFY_URL": "https://gotify.invalid",
            "GOTIFY_TOKEN_FOR_CODEX": "synthetic-test-only-not-a-credential",
            # Not the real ~/.codex; with the env cleared, Windows has no home to fall back to.
            "CODEX_HOME": self.enterContext(tempfile.TemporaryDirectory()),
        }, clear=True))
        self.enterContext(patch.object(notify, "_log_line"))
        self.enterContext(patch.object(notify, "_is_codex_acp_process_tree", return_value=False))
        self.enterContext(patch.object(notify, "_thread_source_flags", return_value={}))
        self.enterContext(patch.object(notify, "_should_send", return_value=True))
        self.push = self.enterContext(patch.object(notify, "_push_gotify"))
        self.enterContext(patch.object(
            notify, "_open_url",
            side_effect=AssertionError("Network access is forbidden in this test"),
        ))

    def completion(self, assistant: str, prompt: str = "Fix the parser.") -> dict:
        return {"type": "agent-turn-complete", "thread-id": "synthetic-thread",
                "input-messages": [prompt], "last-assistant-message": assistant}

    def sent(self, payload: dict) -> str:
        with patch.object(sys, "argv", [str(SCRIPT), json.dumps(payload)]):
            self.assertEqual(notify.main(), 0)
        self.push.assert_called_once()
        return self.push.call_args.args[3]

    def test_a_preview_is_sent_as_plain_text(self):
        # Gotify shows plain text unless told otherwise, so escaping shows as backslashes.
        with patch.object(notify, "_summarize_with_llm", return_value=""):
            message = self.sent(self.completion("Fixed foo.py (see README) - 3 tests pass."))
        self.assertEqual(message, "✅ Fixed foo.py (see README) - 3 tests pass.")

    def test_a_user_prompt_about_the_approval_reviewer_still_notifies(self):
        # Plain strings in input-messages are the user's prompts, not the reviewer's.
        prompt = "Why does the approval reviewer ignore my approval request?"
        with patch.object(notify, "_summarize_with_llm", return_value=""):
            self.assertEqual(self.sent(self.completion("Found it.", prompt)), "✅ Found it.")

    def test_a_reviewer_instruction_still_marks_the_turn(self):
        payload = self.completion("Approved.", "Review this.")
        payload["input-messages"] = [{"role": "developer", "content": "You are the approval reviewer. "
                                      "Decide on the approval request below."}]
        self.assertEqual(notify._extract_message(payload, False), ("", ""))

    def test_a_summary_is_sent_as_plain_text(self):
        with patch.object(notify, "_summarize_with_llm", return_value="Fixed foo.py."):
            self.assertEqual(self.sent(self.completion("Long answer.")), "✅ Fixed foo.py.")


class LogRotationTests(TestCase):
    def test_a_full_log_is_rotated_before_the_next_line(self):
        # Given a log at the 256 KiB cap.
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(home)}))
        log = home / "log" / "gotify-notify.log"
        log.parent.mkdir(parents=True)
        log.write_text("x" * notify.MAX_LOG_BYTES, encoding="utf-8")
        # When a line is logged.
        notify._log_line("request_error")
        # Then the old log moved aside and the new one holds only that line.
        self.assertEqual((home / "log" / "gotify-notify.log.1").stat().st_size, 256 * 1024)
        self.assertRegex(log.read_text(encoding="utf-8"), r"^\S+ pid=\d+ request_error\n$")


class RedirectStandIn(http.server.ThreadingHTTPServer):
    def __init__(self):
        self.leaks: list[tuple[str, str, dict[str, str]]] = []
        self.messages: list[dict[str, object]] = []
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _handle(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b""
                if self.path.startswith("/leak-target"):
                    server.leaks.append((self.command, self.path, {k.lower(): v for k, v in self.headers.items()}))
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"{}")
                    return
                if self.path == "/ok/message":
                    server.messages.append(json.loads(raw))
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"{}")
                    return
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{server.server_address[1]}/leak-target?secret=loc")
                self.end_headers()
                self.wfile.write(b"secret-redirect-body")

            do_GET = _handle
            do_POST = _handle

            def log_message(self, format, *args):
                pass

        super().__init__(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()


class RedirectTests(TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.server = RedirectStandIn()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.enterContext(patch.object(notify, "_is_codex_acp_process_tree", return_value=False))
        self.enterContext(patch.object(notify, "_thread_source_flags", return_value={}))
        self.enterContext(patch.object(notify, "_goal_will_auto_continue", return_value=False))
        self.enterContext(patch.object(notify, "_should_send", return_value=True))

    def run_completion(self, env):
        payload = {
            "type": "agent-turn-complete",
            "thread-id": "synthetic-thread",
            "input-messages": ["Fix the parser."],
            "last-assistant-message": "Fixed the parser.",
        }
        # urllib builds an HTTPS handler for every opener, and on Windows its SSL context needs SYSTEMROOT.
        env = {**env, "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows")}
        with patch.dict(os.environ, {"CODEX_HOME": str(self.home), **env}, clear=True), \
                patch.object(sys, "argv", [str(SCRIPT), json.dumps(payload)]):
            self.assertEqual(notify.main(), 0)

    def test_gotify_redirect_is_not_followed_and_logs_only_status(self):
        self.run_completion({
            "GOTIFY_URL": self.base,
            "GOTIFY_TOKEN_FOR_CODEX": "synthetic-test-only-not-a-credential",
        })
        self.assertEqual(self.server.leaks, [])
        log = (self.home / "log" / "gotify-notify.log").read_text(encoding="utf-8")
        self.assertIn("gotify_push_failed status=302", log)
        self.assertNotIn("run_success", log)
        self.assertNotIn("leak-target", log)
        self.assertNotIn("secret-redirect-body", log)

    def test_summarizer_redirect_is_not_followed_and_falls_back_to_preview(self):
        self.run_completion({
            "GOTIFY_URL": f"{self.base}/ok",
            "GOTIFY_TOKEN_FOR_CODEX": "synthetic-test-only-not-a-credential",
            "GOTIFY_NOTIFY_SUMMARIZER_MODEL": "synthetic-model",
            "GOTIFY_NOTIFY_SUMMARIZER_ENDPOINT": f"{self.base}/v1",
            "GOTIFY_NOTIFY_SUMMARIZER_API_KEY": "synthetic-test-only-not-a-credential",
        })
        self.assertEqual(self.server.leaks, [])
        self.assertEqual([m["message"] for m in self.server.messages], ["✅ Fixed the parser."])
        log = (self.home / "log" / "gotify-notify.log").read_text(encoding="utf-8")
        self.assertIn("http_error status=302", log)
        self.assertIn("summarizer_failed fallback=preview", log)
        self.assertNotIn("leak-target", log)
        self.assertNotIn("secret-redirect-body", log)


class DedupAfterFailedPushTests(TestCase):
    """The dedup cache is real; only delivery is mocked."""

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "GOTIFY_URL": "https://gotify.invalid",
            "GOTIFY_TOKEN_FOR_CODEX": "synthetic-test-only-not-a-credential",
            "CODEX_HOME": self.enterContext(tempfile.TemporaryDirectory()),
        }, clear=True))
        self.enterContext(patch.object(notify, "_log_line"))
        self.enterContext(patch.object(notify, "_is_codex_acp_process_tree", return_value=False))
        self.enterContext(patch.object(notify, "_thread_source_flags", return_value={}))
        self.enterContext(patch.object(notify, "_summarize_with_llm", return_value=""))
        self.push = self.enterContext(patch.object(notify, "_push_gotify"))

    def run_event(self):
        payload = {
            "type": "agent-turn-complete",
            "thread-id": "synthetic-dedup-thread",
            "input-messages": ["Fix the parser."],
            "last-assistant-message": "Implemented the parser fix.",
        }
        with patch.object(sys, "argv", [str(SCRIPT), json.dumps(payload)]):
            self.assertEqual(notify.main(), 0)

    def test_retry_after_failed_push_is_sent(self):
        self.push.side_effect = notify.urllib.error.URLError("synthetic outage")
        self.run_event()
        self.push.side_effect = None
        self.run_event()
        self.assertEqual(self.push.call_count, 2)

    def test_repeat_after_successful_push_is_deduplicated(self):
        self.run_event()
        self.run_event()
        self.assertEqual(self.push.call_count, 1)


if __name__ == "__main__":
    unittest.main()
