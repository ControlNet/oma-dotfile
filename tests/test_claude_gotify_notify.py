"""Synthetic Claude events and credentials; network calls are mocked in all tests."""

from datetime import datetime, timezone
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from support import TestCase

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "config" / "claude" / "plugins" / "gotify-notify"
SPEC = importlib.util.spec_from_file_location("claude_notify", PLUGIN / "scripts" / "notify.py")
notify = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(notify)


class NotificationTests(TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "CLAUDE_CONFIG_DIR": self.tmp,
            "GOTIFY_URL": "https://gotify.invalid",
            "GOTIFY_TOKEN_FOR_CLAUDE": "synthetic-test-only-not-a-credential",
        }, clear=True))
        self.post = self.enterContext(patch.object(notify, "post_json", return_value={}))
        self.enterContext(patch.object(
            notify, "open_url",
            side_effect=AssertionError("Real network requests are forbidden"),
        ))

    def event(self, name="Stop", **fields):
        return {
            "hook_event_name": name, "session_id": "synthetic-session",
            "prompt_id": "synthetic-prompt", "cwd": "/work/project",
            "last_assistant_message": "Implemented the requested change.",
            **fields,
        }

    def run_event(self, payload, args=None):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8")):
            return notify.main(args or [])

    def test_stop_sends_final_reply_with_project_title(self):
        self.assertEqual(self.run_event(self.event()), 0)
        body = self.post.call_args.args[1]
        self.assertTrue(body["title"].startswith("Claude Code :: project@"))
        self.assertEqual(body["message"], "Response finished: Implemented the requested change.")

    def test_waiting_events_and_failure(self):
        for name, fields, expected in [
            ("Notification", {"notification_type": "permission_prompt", "message": "Approve command"}, "Permission needed: Approve command"),
            ("Notification", {"notification_type": "elicitation_dialog", "message": "Choose account"}, "Input needed: Choose account"),
            ("Notification", {"notification_type": "elicitation_url_dialog", "message": "Open browser"}, "Input needed: Open browser"),
            ("PreToolUse", {"tool_name": "AskUserQuestion", "tool_use_id": "question-1", "tool_input": {"questions": [{"question": "Which branch?"}]}}, "Question: Which branch?"),
            ("StopFailure", {"error": "rate_limit"}, "API error: rate_limit"),
        ]:
            with self.subTest(name=name, fields=fields):
                self.post.reset_mock()
                self.run_event(self.event(name, **fields))
                self.assertEqual(self.post.call_args.args[1]["message"], expected)

    def test_unwanted_events_and_background_work_are_ignored(self):
        for payload in [
            self.event("SubagentStop", agent_id="child"),
            self.event("PostToolUseFailure"),
            self.event("Notification", notification_type="idle_prompt"),
            self.event("Notification", notification_type="auth_success"),
            self.event("PreToolUse", tool_name="Bash"),
            self.event("PreToolUse", tool_name="AskUserQuestion", agent_id="child"),
            self.event(background_tasks=[{"status": "running"}]),
            self.event(session_crons=[{"recurring": True}]),
        ]:
            self.run_event(payload)
        self.post.assert_not_called()

    def test_stop_hook_continuation_can_still_notify(self):
        self.run_event(self.event(stop_hook_active=True))
        self.post.assert_called_once()

    def test_toggles_and_subagent_opt_in(self):
        for off_value in ("0", "false", "no", "off", " FALSE "):
            with self.subTest(off_value=off_value), patch.dict(os.environ, {"CLAUDE_NOTIFY_COMPLETE": off_value}):
                self.run_event(self.event())
        self.post.assert_not_called()
        for on_value in ("1", "true", "yes", "on", " YES "):
            with self.subTest(on_value=on_value), patch.dict(os.environ, {"CLAUDE_NOTIFY_SUBAGENT": on_value}):
                self.post.reset_mock()
                self.run_event(self.event("SubagentStop", agent_id="child", prompt_id=f"p-{on_value}"))
                self.post.assert_called_once()
        with patch.dict(os.environ, {"GOTIFY_NOTIFY": "", "CLAUDE_NOTIFY_COMPLETE": "  "}):
            self.post.reset_mock()
            self.run_event(self.event(prompt_id="empty-toggle"))
            self.post.assert_called_once()

    def test_gotify_notify_off_silences_every_event(self):
        with patch.dict(os.environ, {"GOTIFY_NOTIFY": "0"}):
            self.run_event(self.event())
            self.run_event(self.event("Notification", notification_type="permission_prompt", message="Approve"))
        self.post.assert_not_called()

    def test_dedup_is_before_summary_and_separates_prompts(self):
        with patch.object(notify, "summarize", return_value="Summary") as summary:
            self.run_event(self.event())
            self.run_event(self.event())
            self.run_event(self.event(prompt_id="another-prompt"))
            self.assertEqual(self.post.call_count, 2)
            self.assertEqual(summary.call_count, 2)

    def test_separate_permission_prompts_notify_while_duplicate_delivery_is_deduplicated(self):
        now = [1000.0]
        prompt = {
            "hook_event_name": "Notification",
            "session_id": "synthetic-session",
            "cwd": "/work/project",
            "notification_type": "permission_prompt",
            "message": "Claude needs your permission to use Bash",
        }
        with patch.object(notify.time, "time", side_effect=lambda: now[0]):
            self.run_event(prompt)
            now[0] = 1000.3
            self.run_event(prompt)
            now[0] = 1003.0
            self.run_event(prompt)
        self.assertEqual(self.post.call_count, 2)
        log = (Path(self.tmp) / "logs" / "gotify-notify.log").read_text(encoding="utf-8")
        self.assertIn("skip deduplicated", log)

    def test_notification_dedup_does_not_shorten_stop_dedup_window(self):
        now = [1000.0]
        stop = self.event()
        prompt = {
            "hook_event_name": "Notification",
            "session_id": "synthetic-session",
            "cwd": "/work/project",
            "notification_type": "permission_prompt",
            "message": "Claude needs your permission to use Bash",
        }
        with patch.object(notify.time, "time", side_effect=lambda: now[0]):
            self.run_event(stop)
            now[0] = 1003.0
            self.run_event(prompt)
            now[0] = 1005.0
            self.run_event(stop)
            self.assertEqual(self.post.call_count, 2)
            now[0] = 1016.0
            self.run_event(stop)
            self.assertEqual(self.post.call_count, 3)

    def test_failed_delivery_can_retry(self):
        self.post.side_effect = [None, {}]
        self.run_event(self.event())
        self.run_event(self.event())
        self.assertEqual(self.post.call_count, 2)

    def test_claim_excludes_concurrent_handler(self):
        self.assertTrue(notify.claim("synthetic-key"))
        self.assertFalse(notify.claim("synthetic-key"))
        notify.finish("synthetic-key", False)
        self.assertTrue(notify.claim("synthetic-key"))

    def test_missing_config_does_not_use_network_or_state(self):
        with patch.dict(os.environ, {"GOTIFY_TOKEN_FOR_CLAUDE": ""}):
            self.run_event(self.event())
        self.post.assert_not_called()
        self.assertFalse((Path(self.tmp) / "gotify-notify" / "state.sqlite3").exists())

    def test_dry_run_never_uses_network_or_state(self):
        out = io.BytesIO()
        with patch.object(sys, "stdout", io.TextIOWrapper(out, encoding="utf-8")):
            self.run_event(self.event(), ["--dry-run"])
            self.assertIn("Response finished", json.loads(out.getvalue().decode("utf-8"))["message"])
        self.post.assert_not_called()
        self.assertEqual(list(Path(self.tmp).iterdir()), [])

    def test_invalid_input_exits_without_control_output(self):
        for raw in [b"not json", b"[]", b"null", b'{"hook_event_name": []}', b"\xff\xfe"]:
            out = io.BytesIO()
            with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8")), \
                    patch.object(sys, "stdout", io.TextIOWrapper(out, encoding="utf-8")):
                self.assertEqual(notify.main([]), 0)
                self.assertEqual(out.getvalue(), b"")
        self.post.assert_not_called()

    def test_utf8_stdin_and_dry_run_work_under_non_utf8_locale(self):
        payload = json.dumps(
            {"hook_event_name": "Stop", "cwd": "/x/p", "last_assistant_message": "已修复 ✅"},
            ensure_ascii=False,
        ).encode("utf-8")
        env = {"CLAUDE_CONFIG_DIR": self.tmp, "PYTHONIOENCODING": "gbk",
               "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows")}
        result = subprocess.run(
            [sys.executable, str(PLUGIN / "scripts" / "notify.py"), "--dry-run"],
            input=payload, capture_output=True, env=env, timeout=15, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))
        self.assertEqual(json.loads(result.stdout.decode("utf-8"))["message"], "Response finished: 已修复 ✅")

    def test_undecodable_stdin_exits_quietly(self):
        env = {"CLAUDE_CONFIG_DIR": self.tmp, "PYTHONIOENCODING": "gbk",
               "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows")}
        result = subprocess.run(
            [sys.executable, str(PLUGIN / "scripts" / "notify.py")],
            input=b'{"hook_event_name":"Stop","last_assistant_message":"\xff\xfe"}',
            capture_output=True, env=env, timeout=15, check=False,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))

    def test_summary_fallback_and_unicode_limit(self):
        with patch.dict(os.environ, {"CLAUDE_NOTIFY_MAX_CHARS": "40"}), patch.object(notify, "summarize", return_value=""):
            self.run_event(self.event(last_assistant_message="\u4fee\u590d" * 100))
        message = self.post.call_args.args[1]["message"]
        self.assertEqual(len(message), 40)
        self.assertTrue(message.endswith("..."))

    def test_summary_routes_and_incomplete_configuration(self):
        self.assertEqual(notify.summarize("Final response"), "")
        self.post.assert_not_called()
        with patch.dict(os.environ, {
            "GOTIFY_NOTIFY_SUMMARIZER_MODEL": "synthetic-model",
            "GOTIFY_NOTIFY_SUMMARIZER_ENDPOINT": "https://summary.invalid/v1",
            "GOTIFY_NOTIFY_SUMMARIZER_API_KEY": "synthetic-test-only-not-a-credential",
        }):
            self.post.side_effect = [None, {"output": [{"content": [{"text": "Concise result"}]}]}]
            self.assertEqual(notify.summarize("Final response"), "Concise result")
            self.assertTrue(self.post.call_args_list[0].args[0].endswith("/chat/completions"))
            self.assertTrue(self.post.call_args_list[1].args[0].endswith("/responses"))

    def test_summary_timeout_matches_codex_default_and_allows_override(self):
        summarizer_env = {
            "GOTIFY_NOTIFY_SUMMARIZER_MODEL": "synthetic-model",
            "GOTIFY_NOTIFY_SUMMARIZER_ENDPOINT": "https://summary.invalid/v1",
            "GOTIFY_NOTIFY_SUMMARIZER_API_KEY": "synthetic-test-only-not-a-credential",
        }
        self.post.return_value = {"choices": [{"message": {"content": "Concise result"}}]}
        with patch.dict(os.environ, summarizer_env):
            notify.summarize("Final response")
        self.assertEqual(self.post.call_args.args[3], 120)
        with patch.dict(os.environ, {**summarizer_env, "CLAUDE_NOTIFY_SUMMARIZER_TIMEOUT_SEC": "300"}):
            notify.summarize("Final response")
        self.assertEqual(self.post.call_args.args[3], 300)

    def test_network_errors_do_not_log_request_or_credentials(self):
        with patch.object(notify, "open_url", side_effect=OSError("sensitive request details")):
            self.assertIsNone(self.post._mock_wraps)
            # Call the real implementation, bypassing the delivery mock.
            result = ORIGINAL_POST("https://gotify.invalid/message", {}, {}, 1, "gotify")
        self.assertIsNone(result)
        log = (Path(self.tmp) / "logs" / "gotify-notify.log").read_text()
        self.assertIn("OSError", log)
        self.assertNotIn("sensitive", log)
        self.assertNotIn("synthetic-test-only", log)


ORIGINAL_POST = notify.post_json
ORIGINAL_READ_FROM = notify.read_from


def entry(kind, sidechain=False, **fields):
    return {"type": kind, "isSidechain": sidechain, "uuid": f"synthetic-{kind}", **fields}


# The hook starts handling the Stop at this time; transcript timestamps are set around it.
STARTED = datetime(2026, 12, 18, 15, 16, 34, tzinfo=timezone.utc).timestamp()


def at(seconds):
    """An entry timestamp `seconds` after the hook started, as Claude Code writes it."""
    moment = datetime.fromtimestamp(STARTED + seconds, timezone.utc)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def reply(text="Synthetic reply.", sidechain=False, when=-0.1):
    return entry(
        "assistant", sidechain, timestamp=at(when),
        message={"role": "assistant", "content": [{"type": "text", "text": text}]},
    )


def goal(when, sidechain=False, **status):
    return entry("attachment", sidechain, timestamp=at(when), attachment={"type": "goal_status", **status})


def not_met(when):
    return goal(when, met=False, condition="synthetic condition", reason="synthetic: not yet")


def met(when):
    return goal(when, met=True, iterations=3, durationMs=1000, tokens=10)


def gave_up(when):
    return goal(when, met=False, failed=True, iterations=20, durationMs=1000, tokens=10)


def summary(when):
    """The stop_hook_summary Claude Code writes once a stop's synchronous Stop hooks finish."""
    return entry("system", timestamp=at(when), subtype="stop_hook_summary")


def lines(*entries):
    return b"".join(json.dumps(item).encode("utf-8") + b"\n" for item in entries)


SENTINEL = goal(-600, met=False, sentinel=True, condition="synthetic condition")
# The verdict on the previous stop, written before this stop's reply.
OLD_NOT_MET = not_met(-7)
# The verdict on this stop: the evaluator is a model call, so it lands after the hook starts.
NOT_MET = not_met(2.7)
# What follows a reply when /goal says "not met": the Stop hook's record, the goal's
# continuation prompt, then the verdict and the stop summary.
STOP_HOOKS = [entry("attachment", attachment={"type": "hook_success"})]
CONTINUE = entry("user", message={"role": "user", "content": "synthetic: keep working"})
OLD_SUMMARY = summary(-6.9)
SUMMARY = summary(2.8)


class GoalContinuationTests(TestCase):
    """Synthetic transcripts in the layout Claude Code writes while a /goal is active."""

    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "CLAUDE_CONFIG_DIR": self.tmp,
            "GOTIFY_URL": "https://gotify.invalid",
            "GOTIFY_TOKEN_FOR_CLAUDE": "synthetic-test-only-not-a-credential",
        }, clear=True))
        self.post = self.enterContext(patch.object(notify, "post_json", return_value={}))
        self.summary = self.enterContext(patch.object(notify, "summarize", return_value=""))
        self.enterContext(patch.object(notify.time, "time", return_value=STARTED))
        self.sleep = self.enterContext(patch.object(notify.time, "sleep"))
        self.enterContext(patch.object(notify, "GOAL_VERDICT_TIMEOUT_SEC", 3))
        self.enterContext(patch.object(notify, "GOAL_VERDICT_POLL_SEC", 1))
        self.transcript = Path(self.tmp) / "synthetic-session.jsonl"

    def write(self, *entries):
        with self.transcript.open("ab") as handle:
            handle.write(lines(*entries))

    def arrive_later(self, *chunks):
        """Append one chunk of raw bytes to the transcript at each sleep."""
        pending = list(chunks)

        def append(_seconds):
            if pending:
                with self.transcript.open("ab") as handle:
                    handle.write(pending.pop(0))
        self.sleep.side_effect = append

    def stop(self, args=None, **fields):
        payload = {
            "hook_event_name": "Stop", "session_id": "synthetic-session",
            "cwd": "/work/project", "transcript_path": str(self.transcript),
            "last_assistant_message": "Synthetic reply.", **fields,
        }
        raw = json.dumps(payload).encode("utf-8")
        with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8")):
            self.assertEqual(notify.main(args or []), 0)

    def log(self):
        path = Path(self.tmp) / "logs" / "gotify-notify.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def assert_skipped(self):
        self.post.assert_not_called()
        self.summary.assert_not_called()
        self.assertIn("skip goal_continuation", self.log())
        self.assertFalse((Path(self.tmp) / "gotify-notify" / "state.sqlite3").exists())

    def assert_sent_after_timeout(self):
        self.post.assert_called_once()
        self.assertNotIn("goal_continuation", self.log())
        self.assertEqual(self.sleep.call_count, 3)
        self.assertEqual({call.args for call in self.sleep.call_args_list}, {(1,)})

    def test_without_goal_sends_at_once(self):
        self.write(reply("Earlier."), *STOP_HOOKS, reply())
        self.stop()
        self.post.assert_called_once()
        self.sleep.assert_not_called()

    def test_after_goal_ended_sends_at_once(self):
        for ended in (met(-30), gave_up(-30)):
            with self.subTest(ended=ended["attachment"]):
                self.post.reset_mock()
                self.transcript.unlink(missing_ok=True)
                self.write(SENTINEL, reply("Goal turn.", when=-33), *STOP_HOOKS, ended, summary(-29.9), reply())
                self.stop(prompt_id=json.dumps(ended))
                self.post.assert_called_once()
        self.sleep.assert_not_called()

    def test_latest_status_is_chosen_by_timestamp(self):
        # The end of the goal is in the file before an older "not met" verdict.
        self.write(SENTINEL, reply("Goal turn.", when=-33), met(-5), not_met(-10), summary(-4.9), reply())
        self.stop()
        self.post.assert_called_once()
        self.sleep.assert_not_called()

    def test_not_met_verdict_after_the_stop_skips_notification(self):
        self.write(SENTINEL, reply(), *STOP_HOOKS)
        verdict = lines(NOT_MET)
        # The verdict line is half written at the first poll.
        self.arrive_later(lines(CONTINUE) + verdict[:20], verdict[20:])
        self.stop()
        self.assert_skipped()
        self.assertEqual(self.sleep.call_count, 2)

    def test_later_interim_stop_is_skipped_too(self):
        self.write(SENTINEL, reply("First.", when=-9), *STOP_HOOKS, CONTINUE, OLD_NOT_MET, OLD_SUMMARY, reply())
        self.arrive_later(lines(CONTINUE, NOT_MET, SUMMARY))
        self.stop()
        self.assert_skipped()

    def test_verdict_already_written_when_hook_reads(self):
        self.write(SENTINEL, reply(), *STOP_HOOKS, CONTINUE, NOT_MET, SUMMARY)
        self.stop()
        self.assert_skipped()
        self.sleep.assert_not_called()

    def test_first_verdict_after_the_stop_decides_when_a_later_one_is_written_too(self):
        # This stop is judged "not met"; the next stop ends the goal before the hook reads.
        for ended in (met(9), gave_up(9)):
            for arrival in ("first read", "one poll"):
                with self.subTest(ended=ended["attachment"], arrival=arrival):
                    self.post.reset_mock()
                    self.sleep.reset_mock()
                    self.transcript.unlink(missing_ok=True)
                    self.write(SENTINEL, reply(), *STOP_HOOKS)
                    later = (CONTINUE, NOT_MET, SUMMARY, reply("Next.", when=8), *STOP_HOOKS, ended, summary(9.1))
                    if arrival == "first read":
                        self.write(*later)
                    else:
                        self.arrive_later(lines(*later))
                    self.stop()
                    self.post.assert_not_called()
                    self.assertEqual(self.sleep.call_count, 0 if arrival == "first read" else 1)
        self.assert_skipped()

    def test_stop_without_a_verdict_ends_at_its_summary(self):
        # A goal cleared by hand leaves its last "not met" status behind. This stop has no
        # verdict; then a new goal is set and judged "not met" on a later stop.
        stale = (SENTINEL, not_met(-20), summary(-19.9), reply(), *STOP_HOOKS)
        later = (goal(12, met=False, sentinel=True, condition="another goal"), not_met(25))
        for arrival in ("first read", "one poll"):
            with self.subTest(arrival=arrival):
                self.post.reset_mock()
                self.sleep.reset_mock()
                self.transcript.unlink(missing_ok=True)
                self.write(*stale)
                if arrival == "first read":
                    self.write(summary(0.5), *later)
                else:
                    self.arrive_later(lines(summary(0.5)), lines(*later))
                self.stop(prompt_id=arrival)
                self.post.assert_called_once()
                self.assertEqual(self.sleep.call_count, 0 if arrival == "first read" else 1)
        self.assertNotIn("goal_continuation", self.log())

    def test_previous_verdict_is_not_this_stops_verdict(self):
        # Already in the file when the hook reads.
        self.write(SENTINEL, reply("First.", when=-9), *STOP_HOOKS, CONTINUE, OLD_NOT_MET, OLD_SUMMARY)
        self.stop()
        self.assert_sent_after_timeout()
        # Flushed only after the hook started reading.
        self.post.reset_mock()
        self.sleep.reset_mock()
        self.transcript.unlink()
        self.write(SENTINEL)
        self.arrive_later(lines(reply("First.", when=-9), CONTINUE, OLD_NOT_MET))
        self.stop(prompt_id="late-flush")
        self.assert_sent_after_timeout()

    def test_goal_met_or_given_up_sends(self):
        for ended in (met(2.7), gave_up(2.7)):
            with self.subTest(ended=ended["attachment"]):
                self.post.reset_mock()
                self.transcript.unlink(missing_ok=True)
                self.write(SENTINEL, reply(), *STOP_HOOKS)
                self.arrive_later(lines(ended))
                self.stop(prompt_id=json.dumps(ended))
                self.post.assert_called_once()
        self.assertNotIn("goal_continuation", self.log())

    def test_final_stop_whose_reply_is_flushed_late_sends(self):
        # A goal that gives up after two stops. When the hook for the second stop starts,
        # the file ends with the first stop's "not met" verdict; the second stop's reply
        # and its "gave up" verdict are appended while the hook waits.
        def started_at(clock):
            return (datetime.fromisoformat(f"2026-12-18T{clock}+00:00").timestamp() - STARTED)

        self.write(
            SENTINEL,
            reply("First stop.", when=started_at("15:16:24.220")), *STOP_HOOKS,
            {**CONTINUE, "timestamp": at(started_at("15:16:26.787"))},
            not_met(started_at("15:16:26.788")), summary(started_at("15:16:26.789")),
        )
        self.arrive_later(
            lines(reply("Gave up.", when=started_at("15:16:33.980")),
                  {**STOP_HOOKS[0], "timestamp": at(started_at("15:16:34.058"))}),
            lines(gave_up(started_at("15:16:36.734")), summary(started_at("15:16:36.735"))),
        )
        self.stop(last_assistant_message="Gave up.")
        self.post.assert_called_once()
        self.assertNotIn("goal_continuation", self.log())
        self.assertEqual(self.sleep.call_count, 2)

    def test_no_verdict_or_summary_before_timeout_sends(self):
        self.write(SENTINEL, reply(), *STOP_HOOKS)
        self.stop()
        self.assert_sent_after_timeout()

    def test_goal_set_after_the_stop_sends(self):
        # A sentinel is not a verdict: a goal set after this stop, with none for it.
        self.write(SENTINEL, reply(), *STOP_HOOKS, goal(1, met=False, sentinel=True))
        self.stop()
        self.post.assert_called_once()
        self.sleep.assert_not_called()

    def test_unfinished_line_is_read_from_the_file_once(self):
        self.write(SENTINEL, reply(), *STOP_HOOKS)
        verdict = lines({**NOT_MET, "padding": "x" * 8192})
        # Written in part, then nothing for two polls, then the rest of the line.
        self.arrive_later(verdict[:8000], b"", b"", verdict[8000:])
        reads = []

        def read_from(path, offset):
            data = ORIGINAL_READ_FROM(path, offset)
            reads.append(data)
            return data
        with patch.object(notify, "read_from", side_effect=read_from), \
                patch.object(notify, "GOAL_VERDICT_TIMEOUT_SEC", 6):
            self.stop()
        self.assert_skipped()
        self.assertEqual(self.sleep.call_count, 4)
        self.assertEqual(sum(map(len, reads)), self.transcript.stat().st_size)

    def test_too_deeply_nested_row_is_skipped(self):
        # json.loads raises RecursionError on this row; scanning goes on to the verdict.
        nested = b'{"attachment": ' + b"[" * 100000 + b'"goal_status"' + b"]" * 100000 + b"}\n"
        self.write(SENTINEL, reply(), *STOP_HOOKS)
        with self.transcript.open("ab") as handle:
            handle.write(nested)
        self.write(CONTINUE, NOT_MET, SUMMARY)
        self.stop()
        self.assert_skipped()

    def test_status_without_a_usable_timestamp_is_not_a_verdict(self):
        for stamp in (None, "", "yesterday", 1797606996, "2026-12-18T15:16:36.734"):
            with self.subTest(stamp=stamp):
                self.post.reset_mock()
                self.sleep.reset_mock()
                self.transcript.unlink(missing_ok=True)
                verdict = {**NOT_MET, "timestamp": stamp}
                if stamp is None:
                    del verdict["timestamp"]
                self.write(SENTINEL, reply(), *STOP_HOOKS, CONTINUE, verdict)
                self.stop(prompt_id=f"stamp-{stamp}")
                self.assert_sent_after_timeout()

    def test_timestamp_offsets_are_accepted(self):
        for stamp in ("2026-12-18T15:16:36.734Z", "2026-12-18T15:16:36.734+00:00",
                      "2026-12-18T23:16:36.734+08:00", "2026-12-18T15:16:36Z"):
            with self.subTest(stamp=stamp):
                self.post.reset_mock()
                self.transcript.unlink(missing_ok=True)
                self.write(SENTINEL, reply(), *STOP_HOOKS, CONTINUE, {**NOT_MET, "timestamp": stamp})
                self.stop(prompt_id=stamp)
                self.post.assert_not_called()

    def test_sidechain_entries_are_ignored(self):
        # A subagent's "not met" status is not the main agent's verdict.
        self.write(SENTINEL, reply(), *STOP_HOOKS, not_met(2.7) | {"isSidechain": True})
        self.stop()
        self.assert_sent_after_timeout()
        # A subagent's goal status does not start a goal for the main agent.
        self.post.reset_mock()
        self.sleep.reset_mock()
        self.transcript.unlink()
        self.write(goal(-600, sidechain=True, met=False, sentinel=True), reply())
        self.stop(prompt_id="sidechain-goal")
        self.post.assert_called_once()
        self.sleep.assert_not_called()

    def test_missing_or_unreadable_transcript_sends(self):
        for transcript in ("", str(Path(self.tmp) / "missing.jsonl"), self.tmp, self.tmp + "/nul\0byte.jsonl"):
            with self.subTest(transcript=transcript):
                self.post.reset_mock()
                self.stop(transcript_path=transcript, prompt_id=transcript)
                self.post.assert_called_once()
        self.post.reset_mock()
        self.stop(prompt_id="no-path", transcript_path=None)
        self.post.assert_called_once()
        self.sleep.assert_not_called()

    def test_goal_scan_reads_only_the_tail(self):
        self.write(SENTINEL, reply("Long turn."), entry("user", message={"content": "x" * 4096}), reply())
        with patch.object(notify, "TRANSCRIPT_TAIL_BYTES", 2048):
            self.stop()
        self.post.assert_called_once()
        self.sleep.assert_not_called()

    def test_dry_run_does_not_wait(self):
        self.write(SENTINEL, reply(), *STOP_HOOKS)
        out = io.BytesIO()
        with patch.object(sys, "stdout", io.TextIOWrapper(out, encoding="utf-8")):
            self.stop(["--dry-run"])
            self.assertIn("Response finished", json.loads(out.getvalue().decode("utf-8"))["message"])
        self.sleep.assert_not_called()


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
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.server = RedirectStandIn()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def run_stop(self, env):
        payload = json.dumps({
            "hook_event_name": "Stop",
            "session_id": "synthetic-session",
            "prompt_id": "synthetic-prompt",
            "cwd": "/work/project",
            "last_assistant_message": "Implemented the requested change.",
        }).encode("utf-8")
        # urllib builds an HTTPS handler for every opener, and on Windows its SSL context needs SYSTEMROOT.
        env = {**env, "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows")}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8")):
            self.assertEqual(notify.main([]), 0)

    def test_gotify_redirect_is_not_followed_and_logs_only_status(self):
        self.run_stop({
            "CLAUDE_CONFIG_DIR": self.tmp,
            "GOTIFY_URL": self.base,
            "GOTIFY_TOKEN_FOR_CLAUDE": "synthetic-test-only-not-a-credential",
        })
        self.assertEqual(self.server.leaks, [])
        log = (Path(self.tmp) / "logs" / "gotify-notify.log").read_text(encoding="utf-8")
        self.assertIn("gotify HTTP_302", log)
        self.assertIn("delivery_failed Stop", log)
        self.assertNotIn("leak-target", log)
        self.assertNotIn("secret-redirect-body", log)

    def test_summarizer_redirect_is_not_followed_and_falls_back_to_preview(self):
        self.run_stop({
            "CLAUDE_CONFIG_DIR": self.tmp,
            "GOTIFY_URL": f"{self.base}/ok",
            "GOTIFY_TOKEN_FOR_CLAUDE": "synthetic-test-only-not-a-credential",
            "GOTIFY_NOTIFY_SUMMARIZER_MODEL": "synthetic-model",
            "GOTIFY_NOTIFY_SUMMARIZER_ENDPOINT": f"{self.base}/v1",
            "GOTIFY_NOTIFY_SUMMARIZER_API_KEY": "synthetic-test-only-not-a-credential",
        })
        self.assertEqual(self.server.leaks, [])
        self.assertEqual(
            [m["message"] for m in self.server.messages],
            ["Response finished: Implemented the requested change."],
        )
        log = (Path(self.tmp) / "logs" / "gotify-notify.log").read_text(encoding="utf-8")
        self.assertIn("summarizer_chat HTTP_302", log)
        self.assertIn("summarizer_responses HTTP_302", log)
        self.assertNotIn("leak-target", log)
        self.assertNotIn("secret-redirect-body", log)


class PluginInstallTests(TestCase):
    def test_manifest_hooks_and_repeat_install_preserve_local_config(self):
        from omadotfile.agents import claude
        from omadotfile.console import use_console
        from support import Recorder, make_context

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "claude"
            settings = target / "settings.json"
            settings.parent.mkdir()
            settings.write_text('{"hooks":{}}', encoding="utf-8")
            unrelated = target / "skills" / "personal-skill" / "SKILL.md"
            unrelated.parent.mkdir(parents=True)
            unrelated.write_text("Synthetic user skill", encoding="utf-8")
            ctx = make_context(Path(directory) / "home", repo=ROOT, work=Path(directory) / "work")
            with use_console(Recorder()) as recorder:
                claude.install_plugins(ctx, target)
                claude.install_plugins(ctx, target)
            plugin = target / "skills" / "gotify-notify"
            self.assertEqual(settings.read_text(), '{"hooks":{}}')
            self.assertEqual(unrelated.read_text(), "Synthetic user skill")
            manifest = json.loads((plugin / ".claude-plugin" / "plugin.json").read_text())
            self.assertEqual(manifest["name"], "gotify-notify")
            hooks = json.loads((plugin / "hooks" / "hooks.json").read_text())["hooks"]
            self.assertEqual(set(hooks), {"Stop", "StopFailure", "Notification", "PreToolUse", "SubagentStop"})
            for entries in hooks.values():
                for entry in entries:
                    self.assertEqual(len(entry["hooks"]), 1)
                    handler = entry["hooks"][0]
                    self.assertTrue(handler["async"])
                    self.assertEqual(handler["command"], sys.executable)
                    self.assertEqual(handler["args"], ["${CLAUDE_PLUGIN_ROOT}/scripts/notify.py"])
            self.assertTrue((plugin / "scripts" / "notify.py").is_file())
            # The second install found the plugin unchanged, wrote nothing and said nothing.
            self.assertEqual(ctx.files.changed, [plugin])
            self.assertEqual(recorder.of("success"), [f"Installed Claude Code plugin: {plugin}"])
            self.assertFalse(list(plugin.rglob("__pycache__")))

if __name__ == "__main__":
    unittest.main()
