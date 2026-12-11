"""Cross-implementation parity tests for the Python Gotify notifiers.

Reads tests/notifier-parity.json and drives Codex, Claude Code, and Antigravity CLI
through their real entry points against a local 127.0.0.1 HTTP stand-in.
"""

from __future__ import annotations

import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
from types import ModuleType
import unittest
from unittest.mock import patch

from support import ROOT, TestCase

CASES_PATH = ROOT / "tests" / "notifier-parity.json"
CODEX_SCRIPT = ROOT / "config" / "codex" / "codex-gotify-notify.py"
CLAUDE_SCRIPT = ROOT / "config" / "claude" / "plugins" / "gotify-notify" / "scripts" / "notify.py"
AGY_SCRIPT = ROOT / "config" / "agy" / "plugins" / "oma-dotfile" / "scripts" / "gotify-notify.py"


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


codex_notify = _load_module("parity_codex_notify", CODEX_SCRIPT)
claude_notify = _load_module("parity_claude_notify", CLAUDE_SCRIPT)
agy_notify = _load_module("parity_agy_notify", AGY_SCRIPT)


class GotifyParityServer(http.server.ThreadingHTTPServer):
    """Local 127.0.0.1 Gotify stand-in supporting /ok (200) and /redirect (302)."""

    def __init__(self) -> None:
        self.delivered: list[dict[str, object]] = []
        self.redirects: list[dict[str, object]] = []
        self.leaks: list[tuple[str, str, dict[str, str]]] = []
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b""
                headers = {k.lower(): v for k, v in self.headers.items()}

                if self.path.startswith("/leak-target"):
                    server.leaks.append((self.command, self.path, headers))
                    self.send_response(200)
                    self.end_headers()
                    _ = self.wfile.write(b"{}")
                    return

                if self.path == "/ok/message":
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                    server.delivered.append({
                        "title": body.get("title"),
                        "message": body.get("message"),
                        "priority": body.get("priority"),
                        "token": headers.get("x-gotify-key", ""),
                    })
                    self.send_response(200)
                    self.end_headers()
                    _ = self.wfile.write(b"{}")
                    return

                if self.path == "/redirect/message":
                    server.redirects.append({
                        "method": self.command,
                        "path": self.path,
                        "token": headers.get("x-gotify-key", ""),
                    })
                    self.send_response(302)
                    self.send_header(
                        "Location",
                        f"http://127.0.0.1:{server.server_address[1]}/leak-target?secret=loc",
                    )
                    self.end_headers()
                    _ = self.wfile.write(b"secret-redirect-body")
                    return

                self.send_response(404)
                self.end_headers()

            do_GET = _handle
            do_POST = _handle

            def log_message(self, format: str, *args: object) -> None:
                pass

        super().__init__(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server_address[1]}"
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def reset(self) -> None:
        self.delivered.clear()
        self.redirects.clear()
        self.leaks.clear()


def _resolve_case(
    table: dict[str, object],
    agent_id: str,
    case: dict[str, object],
) -> tuple[dict[str, str], dict[str, str], str, dict[str, object]]:
    agents = table["agents"]
    defaults = table["defaults"]
    assert isinstance(agents, dict) and isinstance(defaults, dict)
    agent = agents[agent_id]
    agent_env_map = agent["env"]

    raw_env = {**defaults["env"], **case.get("env", {})}
    env: dict[str, str] = {}
    for key, value in raw_env.items():
        if key not in agent_env_map and value is not None:
            env[key] = str(value)
    for key, value in raw_env.items():
        if key in agent_env_map and value is not None:
            var_name = agent_env_map[key]
            text = str(value)
            if text != "" or var_name not in env:
                env[var_name] = text

    event = {**defaults["event"], **case.get("event", {})}
    server_mode = str(case.get("server", defaults["server"]))
    expect = {**defaults["expect"], **case.get("expect", {})}
    return env, event, server_mode, expect


def _expected_title(agent: dict[str, object], expect: dict[str, object]) -> str:
    hostname = socket.gethostname() or "unknown-host"
    template = str(expect["title"])
    return template.format(agent=agent["name"], hostname=hostname)


def _expected_message(agent: dict[str, object], expect: dict[str, object]) -> str:
    prefix = str(agent["prefix"])
    by_prefix = expect.get("message_by_prefix")
    if isinstance(by_prefix, dict):
        return str(by_prefix[prefix])
    return str(expect["message"]).replace("{prefix}", prefix)


def _write_agy_transcript(directory: Path, reply: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "transcript.jsonl"
    rows = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "content": "Run the parity check.",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "content": reply,
        },
    ]
    _ = path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    return path


class PythonNotifierParityTests(TestCase):
    server: GotifyParityServer
    table: dict[str, object]

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.table = json.loads(CASES_PATH.read_text(encoding="utf-8"))
        cls.server = GotifyParityServer()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        super().tearDownClass()

    def _run_agent(
        self,
        agent_id: str,
        case_name: str,
        env: dict[str, str],
        event: dict[str, str],
        tmp: Path,
    ) -> Path:
        base_env = {
            "HOME": str(tmp),
            "USERPROFILE": str(tmp),
            # Windows needs SYSTEMROOT for urllib's SSL context and random bytes.
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
        }
        if agent_id == "codex":
            codex_home = tmp / "codex"
            payload = {
                "type": "agent-turn-complete",
                "thread-id": f"parity-{case_name}",
                "cwd": event["cwd"],
                "input-messages": ["Run the parity check."],
                "last-assistant-message": event["reply"],
            }
            full_env = {**base_env, "CODEX_HOME": str(codex_home), **env}
            with (
                patch.dict(os.environ, full_env, clear=True),
                patch.object(codex_notify, "_is_codex_acp_process_tree", return_value=False),
                patch.object(codex_notify, "_thread_source_flags", return_value={}),
                patch.object(codex_notify, "_goal_will_auto_continue", return_value=False),
                patch.object(sys, "argv", [str(CODEX_SCRIPT), json.dumps(payload, ensure_ascii=False)]),
            ):
                self.assertEqual(codex_notify.main(), 0)
            return codex_home / "log" / "gotify-notify.log"

        if agent_id == "claude":
            claude_dir = tmp / "claude"
            payload = {
                "hook_event_name": "Stop",
                "session_id": f"parity-session-{case_name}",
                "prompt_id": f"parity-prompt-{case_name}",
                "cwd": event["cwd"],
                "last_assistant_message": event["reply"],
            }
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            full_env = {**base_env, "CLAUDE_CONFIG_DIR": str(claude_dir), **env}
            with (
                patch.dict(os.environ, full_env, clear=True),
                patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8")),
            ):
                self.assertEqual(claude_notify.main([]), 0)
            return claude_dir / "logs" / "gotify-notify.log"

        if agent_id == "agy":
            plugin_data = tmp / "agy-data"
            transcript = _write_agy_transcript(tmp / "agy-transcript", event["reply"])
            payload = {
                "hookEventName": "Stop",
                "conversationId": f"parity-{case_name}",
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
                "error": "",
                "cwd": event["cwd"],
                "workspacePaths": [event["cwd"]],
                "transcriptPath": str(transcript),
            }
            full_env = {**base_env, "PLUGIN_DATA": str(plugin_data), **env}
            with patch.dict(os.environ, full_env, clear=True):
                agy_notify.deliver(payload)
            return plugin_data / "gotify-notify.log"

        raise AssertionError(f"Unknown Python agent: {agent_id}")

    def _run_cases_for(self, agent_id: str) -> None:
        agents = self.table["agents"]
        cases = self.table["cases"]
        assert isinstance(agents, dict) and isinstance(cases, list)
        agent = agents[agent_id]

        for case in cases:
            name = str(case["name"])
            known_diffs = case.get("known_differences", {})
            with self.subTest(agent=agent_id, case=name):
                if isinstance(known_diffs, dict) and agent_id in known_diffs:
                    self.skipTest(str(known_diffs[agent_id]))

                self.server.reset()
                env, event, server_mode, expect = _resolve_case(self.table, agent_id, case)
                env["GOTIFY_URL"] = (
                    f"{self.server.base_url}/redirect"
                    if server_mode == "redirect"
                    else f"{self.server.base_url}/ok"
                )
                for key in ("head", "tail", "max_chars"):
                    self.assertIn(agent["env"][key], env)

                with tempfile.TemporaryDirectory() as tmp_raw:
                    log_file = self._run_agent(agent_id, name, env, event, Path(tmp_raw))
                    log_text = log_file.read_text(encoding="utf-8") if log_file.is_file() else ""

                self.assertEqual(self.server.leaks, [])
                if expect["sent"]:
                    self.assertEqual(self.server.redirects, [])
                    self.assertEqual(len(self.server.delivered), 1)
                    delivered = self.server.delivered[0]
                    self.assertEqual(delivered["title"], _expected_title(agent, expect))
                    self.assertEqual(delivered["message"], _expected_message(agent, expect))
                    self.assertEqual(delivered["token"], expect["token"])
                else:
                    self.assertEqual(self.server.delivered, [])
                    if expect.get("redirect_refused"):
                        self.assertEqual(len(self.server.redirects), 1)
                        self.assertNotIn("leak-target", log_text)
                        self.assertNotIn("secret-redirect-body", log_text)
                        if agent_id == "codex":
                            self.assertIn("gotify_push_failed status=302", log_text)
                            self.assertNotIn("run_success", log_text)
                        elif agent_id == "claude":
                            self.assertIn("gotify HTTP_302", log_text)
                            self.assertIn("delivery_failed Stop", log_text)
                            self.assertNotIn("sent Stop", log_text)
                        elif agent_id == "agy":
                            self.assertIn("gotify HTTP_302", log_text)
                            self.assertIn("delivery_failed NO_TOOL_CALL", log_text)
                            self.assertNotIn("sent NO_TOOL_CALL", log_text)
                    else:
                        self.assertEqual(self.server.redirects, [])

    def test_parity_table_structure(self) -> None:
        agents = self.table["agents"]
        cases = self.table["cases"]
        assert isinstance(agents, dict) and isinstance(cases, list)
        self.assertEqual(set(agents), {"codex", "claude", "agy", "omp", "opencode"})
        names = [case["name"] for case in cases]
        self.assertEqual(len(names), len(set(names)))
        for case in cases:
            known_diffs = case.get("known_differences", {})
            self.assertIsInstance(known_diffs, dict)
            for diff_agent, reason in known_diffs.items():
                self.assertIn(diff_agent, agents)
                self.assertTrue(isinstance(reason, str) and reason.strip())

    def test_codex_parity(self) -> None:
        self._run_cases_for("codex")

    def test_claude_parity(self) -> None:
        self._run_cases_for("claude")

    def test_agy_parity(self) -> None:
        self._run_cases_for("agy")


if __name__ == "__main__":
    unittest.main()
