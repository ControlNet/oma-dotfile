#!/usr/bin/env python3
"""
Codex notify hook that forwards events to Gotify.

Configure in $CODEX_HOME/config.toml (default ~/.codex):
  notify = ["python3", "/absolute/path/to/.codex/codex-gotify-notify.py"]

Environment variables:
  CODEX_HOME (optional; default: ~/.codex, as in Codex itself)
  GOTIFY_URL (required)
  GOTIFY_TOKEN_FOR_CODEX (required; falls back to GOTIFY_TOKEN_FOR_OPENCODE)

Optional:
  GOTIFY_NOTIFY (default: true; 0 silences every notification from this process, e.g. for agents
    another agent drives)
  CODEX_NOTIFY_TITLE (override default: "Codex :: <project>@<hostname>")
  CODEX_NOTIFY_MAX_CHARS (default: 280)
  CODEX_NOTIFY_HEAD (default: 50)
  CODEX_NOTIFY_TAIL (default: 50)
  CODEX_NOTIFY_COMPLETE (default: true)
  CODEX_NOTIFY_NONINTERACTIVE (default: false)
  CODEX_NOTIFY_SUBAGENT (default: false)
  CODEX_NOTIFY_GOAL_CONTINUATION (default: false; notify turns that an active /goal auto-continues)
  CODEX_NOTIFY_GOALS_DB (optional; default: newest $CODEX_HOME/goals_*.sqlite)
  CODEX_NOTIFY_PERMISSION (default: true)
  CODEX_NOTIFY_ERROR (default: true)
  CODEX_NOTIFY_QUESTION (default: true)
  CODEX_NOTIFY_INCLUDE_PROMPT (default: false)
  CODEX_NOTIFY_DEDUP_WINDOW_SEC (default: 15)
  CODEX_NOTIFY_TUI_LOG_FILE (optional; default: $CODEX_HOME/log/codex-tui.log)
  GOTIFY_NOTIFY_SUMMARIZER_MODEL (e.g. "gpt-5-nano")
  GOTIFY_NOTIFY_SUMMARIZER_ENDPOINT (OpenAI-compatible, e.g. "https://api.openai.com/v1")
  GOTIFY_NOTIFY_SUMMARIZER_API_KEY
  CODEX_NOTIFY_SUMMARIZER_TIMEOUT_SEC (default: 120)
  CODEX_NOTIFY_SUMMARIZER_MAX_INPUT_CHARS (default: 5000)
  CODEX_NOTIFY_USER_AGENT (optional; default mimics browser UA)

Execution log:
  $CODEX_HOME/log/gotify-notify.log
"""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
import re
import shlex
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


DEFAULT_MAX_CHARS = 280
DEFAULT_HEAD = 50
DEFAULT_TAIL = 50
DEFAULT_SUMMARIZER_TIMEOUT_SEC = 120.0
DEFAULT_SUMMARIZER_MAX_INPUT_CHARS = 5000
DEFAULT_DEDUP_WINDOW_SEC = 15
DEFAULT_TUI_LOG_SCAN_BYTES = 8 * 1024 * 1024
DEFAULT_SESSION_SCAN_BYTES = 2 * 1024 * 1024
DEFAULT_AUTO_APPROVAL_SCAN_DEPTH = 20
MAX_LOG_BYTES = 256 * 1024  # then the log moves to .1, as the Claude and OMP notifiers do
def _codex_home() -> Path:
    """Mirror Codex: a non-empty CODEX_HOME wins, otherwise ~/.codex."""
    custom = os.environ.get("CODEX_HOME", "").strip()
    return Path(custom) if custom else Path.home() / ".codex"


def _log_line(message: str) -> None:
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())
    line = f"{timestamp} pid={os.getpid()} {message}\n"
    log_file = _codex_home() / "log" / "gotify-notify.log"
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        if log_file.exists() and log_file.stat().st_size >= MAX_LOG_BYTES:
            log_file.replace(log_file.with_name(log_file.name + ".1"))
        with log_file.open("a", encoding="utf-8") as fp:
            fp.write(line)
    except OSError:
        return


def _log_preview(value: object, limit: int = 300) -> str:
    return _truncate(_normalize_text(str(value or "")), limit)


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_first(*names: str, default: str = "") -> str:
    for name in names:
        value = os.environ.get(name)
        if value is not None:
            return value.strip()
    return default


def _hostname() -> str:
    try:
        host = socket.gethostname().strip()
    except OSError:
        host = ""
    return _normalize_text(host or os.environ.get("HOSTNAME", "") or "unknown-host")


def _project_name_from_cwd(cwd: str) -> str:
    text = str(cwd or "").strip()
    if not text:
        return "unknown-project"
    try:
        name = Path(text).expanduser().resolve().name
    except OSError:
        name = Path(text).expanduser().name
    return _normalize_text(name or "unknown-project")


def _payload_cwd(payload: dict[str, object]) -> str:
    cwd = _payload_get(payload, "cwd", "current_working_directory", "working_directory")
    if cwd is None:
        hook_event = _hook_event_payload(payload)
        cwd = _payload_get(hook_event, "cwd", "current_working_directory", "working_directory")
    if isinstance(cwd, str) and cwd.strip():
        return cwd.strip()
    try:
        return str(Path.cwd())
    except OSError:
        return ""


def _build_notify_title(agent_name: str, payload: dict[str, object]) -> str:
    override = _env_first("CODEX_NOTIFY_TITLE", "OPENCODE_NOTIFY_TITLE")
    if override:
        return override
    return f"{agent_name} :: {_project_name_from_cwd(_payload_cwd(payload))}@{_hostname()}"


def _notify_user_agent() -> str:
    custom = _env_first("CODEX_NOTIFY_USER_AGENT", "OPENCODE_NOTIFY_USER_AGENT")
    if custom:
        return custom
    # Some reverse proxies/WAFs block Python's default urllib user agent.
    return "Mozilla/5.0 (X11; Linux x86_64) CodexGotifyNotify/1.0"


def _normalize_base(url: str) -> str:
    return url[:-1] if url.endswith("/") else url


def _truncate(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3] + "..."


def _normalize_text(text: str) -> str:
    return " ".join(str(text).split())


def _command_mentions_codex_acp(command: list[str]) -> bool:
    if not command:
        return False

    executable = command[0].strip().lower().replace("\\", "/").rstrip("/")
    if Path(executable).name in {"codex-acp", "codex-acp.cmd", "codex-acp.exe"}:
        return True

    if Path(executable).name not in {"node", "node.exe", "bun", "bun.exe"} or len(command) < 2:
        return False

    script = command[1].strip().lower().replace("\\", "/").rstrip("/")
    return (
        Path(script).name in {"codex-acp", "codex-acp.cmd", "codex-acp.exe"}
        or script.endswith("/@agentclientprotocol/codex-acp")
        or "/@agentclientprotocol/codex-acp/" in script
    )


def _process_snapshot(pid: int) -> tuple[int, list[str]] | None:
    proc_path = Path("/proc") / str(pid)
    try:
        command = [
            item.decode("utf-8", errors="replace")
            for item in (proc_path / "cmdline").read_bytes().split(b"\0")
            if item
        ]
        status = (proc_path / "status").read_text(encoding="utf-8")
        parent_line = next(line for line in status.splitlines() if line.startswith("PPid:"))
        return int(parent_line.split(":", 1)[1].strip()), command
    except (OSError, StopIteration, ValueError):
        pass

    try:
        result = subprocess.run(
            ["ps", "-o", "ppid=", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            check=False,
            text=True,
            timeout=1,
        )
        parent_raw, command_raw = result.stdout.strip().split(maxsplit=1)
        return int(parent_raw), shlex.split(command_raw)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _is_codex_acp_process_tree() -> bool:
    pid = os.getppid()
    visited: set[int] = set()
    while pid > 1 and pid not in visited:
        visited.add(pid)
        snapshot = _process_snapshot(pid)
        if snapshot is None:
            return False
        pid, command = snapshot
        if _command_mentions_codex_acp(command):
            return True
    return False


def _preview(text: str, head: int, tail: int) -> str:
    normalized = _normalize_text(text)
    if not normalized:
        return ""
    if head <= 0 and tail <= 0:
        return normalized
    if head < 0:
        head = 0
    if tail < 0:
        tail = 0
    if len(normalized) <= head + tail + 3:
        return normalized
    if tail == 0:
        return normalized[:head]
    if head == 0:
        return normalized[-tail:]
    return f"{normalized[:head]}...{normalized[-tail:]}"


def _parse_int(raw: str, fallback: int) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return fallback


def _parse_float(raw: str, fallback: float) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return fallback


def _is_true(raw: str) -> bool:
    return raw.lower() in {"1", "true", "yes", "on"}


def _env_bool(*names: str, default: bool) -> bool:
    for name in names:
        value = _env(name)
        if value:
            return _is_true(value)
    return default


def _get_summarizer_config() -> tuple[str, str, str] | None:
    model = _env("GOTIFY_NOTIFY_SUMMARIZER_MODEL")
    endpoint = _normalize_base(_env("GOTIFY_NOTIFY_SUMMARIZER_ENDPOINT"))
    api_key = _env("GOTIFY_NOTIFY_SUMMARIZER_API_KEY")
    if not model or not endpoint or not api_key:
        missing: list[str] = []
        if not model:
            missing.append("GOTIFY_NOTIFY_SUMMARIZER_MODEL")
        if not endpoint:
            missing.append("GOTIFY_NOTIFY_SUMMARIZER_ENDPOINT")
        if not api_key:
            missing.append("GOTIFY_NOTIFY_SUMMARIZER_API_KEY")
        _log_line(f"summarizer_config_missing missing={','.join(missing)}")
        return None
    return model, endpoint, api_key


def _join_endpoint(base_url: str, path: str) -> str:
    if base_url.endswith(path):
        return base_url
    return f"{base_url}{path}"


def _is_google_ai_studio_endpoint(base_url: str) -> bool:
    return urllib.parse.urlsplit(base_url).netloc == "generativelanguage.googleapis.com"


def _google_generate_content_url(base_url: str, model: str) -> str:
    parsed = urllib.parse.urlsplit(base_url)
    base_path = parsed.path.rstrip("/")
    if base_path.endswith("/openai"):
        base_path = base_path[: -len("/openai")]
    model_path = model.lstrip("/")
    if not model_path.startswith("models/"):
        model_path = f"models/{model_path}"
    quoted_model_path = urllib.parse.quote(model_path, safe="/")
    direct_path = f"{base_path}/{quoted_model_path}:generateContent"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, direct_path, "", ""))


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _open_url(req: urllib.request.Request, timeout: float):
    return urllib.request.build_opener(_NoRedirectHandler).open(req, timeout=timeout)


def _json_post(
    url: str,
    body: Mapping[str, object],
    headers: Mapping[str, str],
    timeout_sec: float,
) -> dict[str, object] | None:
    request_data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request_headers = dict(headers)
    request_headers.setdefault("User-Agent", _notify_user_agent())
    req = urllib.request.Request(
        url,
        data=request_data,
        headers=request_headers,
        method="POST",
    )
    try:
        with _open_url(req, timeout=timeout_sec) as response:
            payload = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        try:
            if 300 <= exc.code < 400:
                _log_line(f"http_error status={exc.code}")
                return None
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except OSError:
                detail = ""
            _log_line(f"http_error url={url} status={exc.code} detail={_log_preview(detail)}")
            return None
        finally:
            exc.close()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        _log_line(f"request_error url={url} kind={type(exc).__name__} detail={_log_preview(exc)}")
        return None

    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        _log_line(f"json_decode_error url={url} body={_log_preview(payload)}")
        return None
    if isinstance(data, dict):
        return data
    _log_line(f"unexpected_json_type url={url} kind={type(data).__name__}")
    return None


def _strip_thought_blocks(text: str) -> str:
    cleaned = re.sub(r"<thought\b[^>]*>.*?</thought>", "", text, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"^\s*<thought\b[^>]*>.*\Z", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    return _normalize_text(cleaned)


def _extract_openai_text(response: dict[str, object]) -> str:
    output_text = response.get("output_text")
    if isinstance(output_text, str) and output_text.strip():
        cleaned = _strip_thought_blocks(output_text)
        if cleaned:
            return cleaned

    output = response.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict):
                    continue
                text = part.get("text")
                if isinstance(text, str) and text.strip():
                    cleaned = _strip_thought_blocks(text)
                    if cleaned:
                        return cleaned

    choices = response.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            message = choice.get("message")
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                cleaned = _strip_thought_blocks(content)
                if cleaned:
                    return cleaned

    return ""


def _extract_gemini_text(response: dict[str, object]) -> str:
    candidates = response.get("candidates")
    if not isinstance(candidates, list):
        return ""
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        content = candidate.get("content")
        if not isinstance(content, dict):
            continue
        parts = content.get("parts")
        if not isinstance(parts, list):
            continue
        text_parts: list[str] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                text_parts.append(text)
        cleaned = _strip_thought_blocks("".join(text_parts))
        if cleaned:
            return cleaned
    return ""


def _summarize_with_google_generate_content(
    model: str,
    base_url: str,
    api_key: str,
    prompt: str,
    timeout_sec: float,
) -> str:
    body = {
        "contents": [
            {
                "role": "user",
                "parts": [{"text": prompt}],
            },
        ],
        "generationConfig": {
            "temperature": 0,
        },
    }
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    data = _json_post(
        _google_generate_content_url(base_url, model),
        body,
        headers,
        timeout_sec,
    )
    if not data:
        _log_line("summarizer_failed reason=google_generate_content_failed")
        return ""
    summary = _extract_gemini_text(data)
    if not summary:
        _log_line("summarizer_failed reason=google_generate_content_empty_output")
        return ""
    _log_line("summarizer_success route=google_generate_content")
    return _truncate(summary, 200)


def _summarize_with_llm(text: str) -> str:
    summarizer = _get_summarizer_config()
    if not summarizer:
        _log_line("summarizer_skip reason=missing_summarizer_env")
        return ""

    model, base_url, api_key = summarizer
    _log_line(f"summarizer_start model={model} endpoint={base_url}")
    timeout_sec = _parse_float(
        _env_first(
            "CODEX_NOTIFY_SUMMARIZER_TIMEOUT_SEC",
            "OPENCODE_NOTIFY_SUMMARIZER_TIMEOUT_SEC",
            default=str(DEFAULT_SUMMARIZER_TIMEOUT_SEC),
        ),
        DEFAULT_SUMMARIZER_TIMEOUT_SEC,
    )
    if timeout_sec <= 0:
        timeout_sec = DEFAULT_SUMMARIZER_TIMEOUT_SEC

    max_input_chars = _parse_int(
        _env_first(
            "CODEX_NOTIFY_SUMMARIZER_MAX_INPUT_CHARS",
            "OPENCODE_NOTIFY_SUMMARIZER_MAX_INPUT_CHARS",
            default=str(DEFAULT_SUMMARIZER_MAX_INPUT_CHARS),
        ),
        DEFAULT_SUMMARIZER_MAX_INPUT_CHARS,
    )
    if max_input_chars <= 0:
        max_input_chars = DEFAULT_SUMMARIZER_MAX_INPUT_CHARS

    clipped = _truncate(_normalize_text(text), max_input_chars)
    if not clipped:
        _log_line("summarizer_skip reason=empty_input")
        return ""

    prompt = (
        "You are a concise summarizer. Output plain text only.\n"
        "Use the same language as the input text.\n"
        "Summarize this in ONE short sentence (max 80 chars). "
        "No markdown, no quotes, just plain text:\n\n"
        f"{clipped}"
    )

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    if not _is_google_ai_studio_endpoint(base_url):
        headers["api-key"] = api_key

    chat_body = {
        "model": model,
        "messages": [
            {"role": "user", "content": prompt},
        ],
    }
    chat_data = _json_post(
        _join_endpoint(base_url, "/chat/completions"),
        chat_body,
        headers,
        timeout_sec,
    )
    if chat_data:
        summary = _extract_openai_text(chat_data)
        if summary:
            _log_line("summarizer_success route=chat_completions")
            return _truncate(summary, 200)

    if _is_google_ai_studio_endpoint(base_url):
        _log_line(
            "summarizer_fallback route=google_generate_content "
            "reason=chat_completions_failed_or_empty"
        )
        return _summarize_with_google_generate_content(
            model,
            base_url,
            api_key,
            prompt,
            timeout_sec,
        )

    _log_line("summarizer_fallback route=responses reason=chat_completions_failed_or_empty")

    responses_body = {
        "model": model,
        "input": [
            {
                "role": "user",
                "content": [{"type": "input_text", "text": prompt}],
            },
        ],
        "reasoning": {"effort": "low"},
        "max_output_tokens": 80,
    }
    responses_data = _json_post(
        _join_endpoint(base_url, "/responses"),
        responses_body,
        headers,
        timeout_sec,
    )
    if not responses_data:
        _log_line("summarizer_failed reason=responses_failed")
        return ""
    summary = _extract_openai_text(responses_data)
    if not summary:
        _log_line("summarizer_failed reason=responses_empty_output")
        return ""
    _log_line("summarizer_success route=responses")
    return _truncate(summary, 200)


def _extract_text_candidate(value: object) -> str:
    if isinstance(value, str):
        return _normalize_text(value)
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            text = _extract_text_candidate(item)
            if text:
                parts.append(text)
        return _normalize_text(" ".join(parts))
    if isinstance(value, dict):
        for key in (
            "last-assistant-message",
            "last_assistant_message",
            "input-messages",
            "input_messages",
            "message",
            "content",
            "text",
            "assistant_message",
            "assistant_response",
            "output_text",
            "output",
            "response",
            "result",
            "reason",
            "summary",
            "prompt",
            "error",
            "hook_event",
        ):
            if key in value:
                text = _extract_text_candidate(value[key])
                if text:
                    return text
    return ""


def _payload_get(container: object, *keys: str) -> object:
    if not isinstance(container, dict):
        return None
    for key in keys:
        variants = (key, key.replace("_", "-"), key.replace("-", "_"))
        for variant in variants:
            if variant in container:
                return container[variant]
    return None


def _hook_event_payload(payload: dict[str, object]) -> dict[str, object] | None:
    hook_event = _payload_get(payload, "hook_event")
    if isinstance(hook_event, dict):
        return hook_event
    return None


def _payload_thread_id(payload: dict[str, object]) -> str:
    thread_id = _payload_get(payload, "thread_id", "thread-id")
    if thread_id is None:
        hook_event = _hook_event_payload(payload)
        thread_id = _payload_get(hook_event, "thread_id", "thread-id")
    text = str(thread_id or "").strip()
    return text


def _payload_session_id(payload: dict[str, object]) -> str:
    session_id = _payload_get(
        payload,
        "session_id",
        "conversation_id",
        "thread_id",
        "thread-id",
    )
    if session_id is None:
        hook_event = _hook_event_payload(payload)
        session_id = _payload_get(hook_event, "thread_id", "thread-id")
    text = str(session_id or "").strip()
    return text


def _payload_last_assistant_message(payload: dict[str, object]) -> str:
    value = _payload_get(payload, "last_assistant_message", "last-assistant-message")
    if value is None:
        hook_event = _hook_event_payload(payload)
        value = _payload_get(hook_event, "last_assistant_message", "last-assistant-message")
    return _normalize_text(str(value or ""))


def _payload_input_messages(payload: dict[str, object]) -> list[object]:
    value = _payload_get(payload, "input_messages", "input-messages")
    if value is None:
        hook_event = _hook_event_payload(payload)
        value = _payload_get(hook_event, "input_messages", "input-messages")
    if isinstance(value, list):
        return value
    if value is None:
        return []
    return [value]


def _event_type(payload: dict[str, object]) -> str:
    raw = _payload_get(payload, "type", "event", "hook_event_name")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()

    hook_event = _hook_event_payload(payload)
    event_type = _payload_get(hook_event, "event_type", "type")
    normalized = str(event_type or "").strip().lower().replace("_", "-")
    if normalized == "after-agent":
        return "agent-turn-complete"
    if normalized:
        return normalized
    return ""


def _looks_like_thread_title_generation_prompt(value: object) -> bool:
    prompt = _extract_text_candidate(value).casefold()
    return (
        prompt.startswith("generate a concise, single-line task title")
        and "do not answer the request." in prompt
        and "user prompt:" in prompt
    )


def _is_thread_title_generation_event(payload: dict[str, object]) -> bool:
    event_type = _event_type(payload).strip().lower().replace("_", "-")
    if event_type != "agent-turn-complete":
        return False
    return any(
        _looks_like_thread_title_generation_prompt(message)
        for message in _payload_input_messages(payload)
    )


def _looks_like_conversation_recap_prompt(value: object) -> bool:
    prompt = _extract_text_candidate(value).casefold()
    # Codex's hidden recap turn inherits legacy notify (rust-v0.153.4).
    return (
        prompt.startswith("write a brief catch-up for a user returning to this codex task.")
        and "in at most 40 words and one or two plain-text sentences" in prompt
        and "recent conversation:" in prompt
    )


def _is_conversation_recap_event(payload: dict[str, object]) -> bool:
    event_type = _event_type(payload).strip().lower().replace("_", "-")
    if event_type != "agent-turn-complete":
        return False
    return any(
        _looks_like_conversation_recap_prompt(message)
        for message in _payload_input_messages(payload)
    )


def _sessions_root_path() -> Path:
    custom = _env("CODEX_NOTIFY_SESSIONS_DIR")
    if custom:
        return Path(custom).expanduser()
    return _codex_home() / "sessions"


def _goals_db_path() -> Path | None:
    custom = _env("CODEX_NOTIFY_GOALS_DB")
    if custom:
        return Path(custom).expanduser()
    candidates: list[tuple[int, Path]] = []
    for path in _codex_home().glob("goals_*.sqlite"):
        version = path.stem.removeprefix("goals_")
        if version.isdigit():
            candidates.append((int(version), path))
    if not candidates:
        return None
    return max(candidates)[1]


def _goal_will_auto_continue(thread_id: str) -> bool:
    """Return True when Codex will start another goal turn by itself.

    Codex keeps one goal row per thread. Only an `active` goal without a
    continuation deferral is resumed automatically; every other state (no goal,
    complete, paused, blocked, usage/budget limited, deferred) waits for the
    user. Any read failure returns False so the notification is still sent.
    """
    db_path = _goals_db_path()
    if db_path is None or not db_path.is_file():
        return False
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        try:
            row = conn.execute(
                "SELECT status FROM thread_goals WHERE thread_id = ?", (thread_id,)
            ).fetchone()
            if not row or row[0] != "active":
                return False
            deferred = conn.execute(
                "SELECT 1 FROM thread_goal_continuation_deferrals WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            return deferred is None
        finally:
            conn.close()
    except sqlite3.Error as exc:
        _log_line(f"goal_state_unreadable path={db_path} detail={_log_preview(exc)}")
        return False


def _tui_log_path() -> Path:
    custom = _env("CODEX_NOTIFY_TUI_LOG_FILE")
    if custom:
        return Path(custom).expanduser()
    return _codex_home() / "log" / "codex-tui.log"


def _read_recent_text(path: Path, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    try:
        with path.open("rb") as fp:
            fp.seek(0, os.SEEK_END)
            size = fp.tell()
            fp.seek(max(0, size - max_bytes))
            return fp.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _source_is_subagent(source: object) -> bool:
    if isinstance(source, dict):
        for key in ("subagent", "sub_agent", "thread_spawn", "threadSpawn"):
            if key in source:
                return True
        for value in source.values():
            if _source_is_subagent(value):
                return True
        return False
    if isinstance(source, list):
        return any(_source_is_subagent(item) for item in source)
    if isinstance(source, str):
        normalized = source.lower().replace("_", "-")
        return "subagent" in normalized or "sub-agent" in normalized or "thread-spawn" in normalized
    return False


def _source_is_root_codex_session(source: object) -> bool:
    if not isinstance(source, str):
        return False
    normalized = source.strip().lower().replace("_", "-")
    return normalized == "exec"


def _looks_like_auto_approval_text(value: object) -> bool:
    if not isinstance(value, str):
        return False
    normalized = value.strip().lower().replace("_", "-").replace(" ", "-")
    return any(
        marker in normalized
        for marker in (
            "auto-approval",
            "auto-approve",
            "approval-reviewer",
            "approvals-reviewer",
            "permission-reviewer",
            "permission-review",
        )
    )


def _source_is_auto_approval(source: object, depth: int = DEFAULT_AUTO_APPROVAL_SCAN_DEPTH) -> bool:
    if depth <= 0:
        return False
    if isinstance(source, dict):
        for key, value in source.items():
            if _looks_like_auto_approval_text(key) or _source_is_auto_approval(value, depth - 1):
                return True
        return False
    if isinstance(source, list):
        return any(_source_is_auto_approval(item, depth - 1) for item in source)
    return _looks_like_auto_approval_text(source)


def _model_is_auto_approval(value: object) -> bool:
    if not isinstance(value, str):
        return False
    return value.strip().lower().replace("_", "-") == "codex-auto-review"


def _object_mentions_auto_approval(value: object, depth: int = DEFAULT_AUTO_APPROVAL_SCAN_DEPTH) -> bool:
    if depth <= 0:
        return False
    if isinstance(value, dict):
        for key, item in value.items():
            normalized_key = str(key).strip().lower().replace("_", "-")
            if normalized_key == "model" and _model_is_auto_approval(item):
                return True
            if _source_is_auto_approval(key) and (
                not isinstance(item, (bool, int, float, str)) or _is_true_like(item) or _source_is_auto_approval(item)
            ):
                return True
            if normalized_key in {
                "session-type",
                "agent-type",
                "kind",
                "source",
                "thread-source",
                "purpose",
                "role",
                "agent-role",
            } and _source_is_auto_approval(item):
                return True
            if isinstance(item, (dict, list)) and _object_mentions_auto_approval(item, depth - 1):
                return True
        return False
    if isinstance(value, list):
        return any(_object_mentions_auto_approval(item, depth - 1) for item in value)
    return False


def _payload_mentions_auto_approval(payload: dict[str, object]) -> bool:
    return _object_mentions_auto_approval(payload) or _approval_reviewer_prompt_seen(payload)


def _detect_thread_source_flags_from_sessions(thread_id: str) -> dict[str, bool] | None:
    sessions_root = _sessions_root_path()
    if not sessions_root.exists():
        return None

    candidates = list(sessions_root.glob(f"**/rollout-*-{thread_id}.jsonl"))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item.stat().st_mtime, reverse=True)

    for file_path in candidates[:3]:
        try:
            session_meta_payload: dict[str, object] | None = None
            approval_policy = ""
            is_auto_approval = False
            scanned_bytes = 0
            with file_path.open("r", encoding="utf-8") as fp:
                for raw_line in fp:
                    scanned_bytes += len(raw_line.encode("utf-8", errors="replace"))
                    if scanned_bytes > DEFAULT_SESSION_SCAN_BYTES:
                        break
                    line = raw_line.strip()
                    if not line:
                        continue
                    parsed = json.loads(line)
                    if not isinstance(parsed, dict):
                        continue
                    payload = parsed.get("payload")
                    if not isinstance(payload, dict):
                        continue
                    if not is_auto_approval and _payload_mentions_auto_approval(payload):
                        is_auto_approval = True
                    if parsed.get("type") == "session_meta" and session_meta_payload is None:
                        session_meta_payload = payload
                    if not approval_policy and isinstance(payload.get("approval_policy"), str):
                        approval_policy = payload["approval_policy"].strip().lower()
                    if session_meta_payload is not None and approval_policy and is_auto_approval:
                        break
            if session_meta_payload is None:
                if is_auto_approval:
                    return {
                        "is_subagent": False,
                        "is_auto_approval": True,
                        "is_noninteractive_root": False,
                    }
                continue
            source = _payload_get(session_meta_payload, "source")
            thread_source = _payload_get(session_meta_payload, "thread_source", "threadSource")
            is_subagent = _source_is_subagent(source)
            is_root_cli = _source_is_root_codex_session(source)
            return {
                "is_subagent": is_subagent,
                "is_auto_approval": is_auto_approval
                or _source_is_auto_approval(source)
                or _source_is_auto_approval(thread_source),
                "is_noninteractive_root": bool(
                    not is_subagent and is_root_cli and approval_policy == "never"
                ),
            }
        except (OSError, json.JSONDecodeError):
            continue
    return None


def _detect_thread_source_flags_from_tui_log(thread_id: str) -> dict[str, bool] | None:
    log_text = _read_recent_text(_tui_log_path(), DEFAULT_TUI_LOG_SCAN_BYTES)
    if not log_text or thread_id not in log_text:
        return None

    matching_lines = [line for line in log_text.splitlines() if thread_id in line]
    if not matching_lines:
        return None

    is_auto_approval = any(
        "model=codex-auto-review" in line
        or "codex-auto-review" in line
        or "approval reviewer" in line.lower()
        or "approvals reviewer" in line.lower()
        for line in matching_lines
    )
    if not is_auto_approval:
        return None

    return {
        "is_subagent": False,
        "is_auto_approval": True,
        "is_noninteractive_root": False,
    }


def _thread_source_flags(thread_id: str) -> dict[str, bool]:
    thread_id = thread_id.strip()
    if not thread_id:
        return {}

    detected = _detect_thread_source_flags_from_sessions(thread_id)
    source_name = "sessions"
    if detected is None:
        detected = _detect_thread_source_flags_from_tui_log(thread_id)
        source_name = "tui_log"
    if detected is None:
        return {}

    if detected.get("is_subagent"):
        _log_line(f"subagent_detected source={source_name} thread_id={thread_id}")
    if detected.get("is_auto_approval"):
        _log_line(f"auto_approval_detected source={source_name} thread_id={thread_id}")
    if detected.get("is_noninteractive_root"):
        _log_line(f"noninteractive_root_detected source={source_name} thread_id={thread_id}")
    return detected


def _is_subagent_thread(thread_id: str) -> bool:
    return _thread_source_flags(thread_id).get("is_subagent", False)


def _is_noninteractive_root_thread(thread_id: str) -> bool:
    return _thread_source_flags(thread_id).get("is_noninteractive_root", False)


def _is_auto_approval_thread(thread_id: str) -> bool:
    return _thread_source_flags(thread_id).get("is_auto_approval", False)


def _is_true_like(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return _is_true(value.strip())
    return False


def _looks_like_subagent_text(value: object) -> bool:
    if not isinstance(value, str):
        return False
    normalized = value.strip().lower().replace("_", "-")
    return "subagent" in normalized or "sub-agent" in normalized or "child" in normalized


def _has_parent_reference(container: dict[str, object]) -> bool:
    for key in (
        "parent_id",
        "parentID",
        "parentId",
        "parent_session_id",
        "parentSessionID",
        "parentSessionId",
        "parent_session",
        "parentSession",
        "parent",
    ):
        if key not in container:
            continue
        value = container.get(key)
        if isinstance(value, str) and value.strip():
            return True
        if isinstance(value, (int, float)) and value != 0:
            return True
        if isinstance(value, dict) and value:
            return True
    return False


def _is_subagent_event(payload: dict[str, object], event_lower: str) -> bool:
    if _looks_like_subagent_text(event_lower):
        return True

    thread_id = _payload_thread_id(payload)
    if thread_id and _is_subagent_thread(thread_id):
        return True

    session_id = _payload_session_id(payload)
    if thread_id and session_id and thread_id != session_id:
        return True

    containers: list[dict[str, object]] = [payload]
    hook_event = _hook_event_payload(payload)
    if hook_event is not None:
        containers.append(hook_event)
    for key in ("properties", "session", "metadata", "data", "source"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            containers.append(nested)

    for container in containers:
        if _has_parent_reference(container):
            return True

        for key in (
            "is_subagent",
            "isSubagent",
            "is_sub_agent",
            "subagent",
            "sub_agent",
            "is_child",
            "isChild",
            "is_child_session",
            "isChildSession",
            "child_session",
            "childSession",
        ):
            if key in container and _is_true_like(container.get(key)):
                return True

        for key in (
            "session_type",
            "sessionType",
            "agent_type",
            "agentType",
            "kind",
            "source",
        ):
            if key in container and _looks_like_subagent_text(container.get(key)):
                return True

    return False


def _container_indicates_auto_approval(container: dict[str, object]) -> bool:
    for key, value in container.items():
        if _looks_like_auto_approval_text(key):
            if not isinstance(value, (bool, int, float, str)) or _is_true_like(value):
                return True
            if _looks_like_auto_approval_text(value):
                return True
        if key in (
            "session_type",
            "sessionType",
            "agent_type",
            "agentType",
            "kind",
            "source",
            "thread_source",
            "threadSource",
            "purpose",
            "role",
            "agent_role",
            "agentRole",
        ) and _looks_like_auto_approval_text(value):
            return True
    return False


def _approval_reviewer_prompt_seen(payload: dict[str, object]) -> bool:
    prompt_texts: list[str] = []
    for message in _payload_input_messages(payload):
        # Only instructions count. Plain strings are the user's own prompts (legacy notify's
        # input-messages), so a prompt that talks about the reviewer is not a reviewer turn.
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "").strip().lower()
        if role not in {"developer", "system"}:
            continue
        text = _extract_text_candidate(message)
        if text:
            prompt_texts.append(text)
    prompt = " ".join(prompt_texts).lower()
    if not prompt:
        return False
    return (
        ("approval reviewer" in prompt or "approvals reviewer" in prompt)
        and ("approval request" in prompt or "escalation request" in prompt)
    ) or ("permission reviewer" in prompt and "permission request" in prompt)


def _is_auto_approval_event(payload: dict[str, object]) -> bool:
    thread_id = _payload_thread_id(payload)
    if thread_id and _is_auto_approval_thread(thread_id):
        return True
    if _payload_mentions_auto_approval(payload):
        return True

    containers: list[dict[str, object]] = [payload]
    hook_event = _hook_event_payload(payload)
    if hook_event is not None:
        containers.append(hook_event)
    for key in ("properties", "session", "metadata", "data", "source"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            containers.append(nested)

    if any(_container_indicates_auto_approval(container) for container in containers):
        return True

    return _approval_reviewer_prompt_seen(payload)


def _extract_message(payload: dict[str, object], include_prompt: bool) -> tuple[str, str]:
    event_type = _event_type(payload)
    event_lower = event_type.lower()

    head = _parse_int(_env_first("CODEX_NOTIFY_HEAD", "OPENCODE_NOTIFY_HEAD", default=str(DEFAULT_HEAD)), DEFAULT_HEAD)
    tail = _parse_int(_env_first("CODEX_NOTIFY_TAIL", "OPENCODE_NOTIFY_TAIL", default=str(DEFAULT_TAIL)), DEFAULT_TAIL)
    notify_complete = _env_bool("CODEX_NOTIFY_COMPLETE", "OPENCODE_NOTIFY_COMPLETE", default=True)
    notify_subagent = _env_bool("CODEX_NOTIFY_SUBAGENT", "OPENCODE_NOTIFY_SUBAGENT", default=False)
    notify_permission = _env_bool("CODEX_NOTIFY_PERMISSION", "OPENCODE_NOTIFY_PERMISSION", default=True)
    notify_error = _env_bool("CODEX_NOTIFY_ERROR", "OPENCODE_NOTIFY_ERROR", default=True)
    notify_question = _env_bool("CODEX_NOTIFY_QUESTION", "OPENCODE_NOTIFY_QUESTION", default=True)
    is_subagent = _is_subagent_event(payload, event_lower)

    if _is_auto_approval_event(payload):
        return "", ""

    if "permission" in event_lower and ("ask" in event_lower or "request" in event_lower):
        if notify_permission:
            return "🔐 Permission request", ""
        return "", ""

    if "error" in event_lower:
        if notify_error:
            error_text = _extract_text_candidate(payload.get("error") or payload)
            if "aborted" in error_text.lower():
                return "", ""
            return "❌ Session encountered an error", ""
        return "", ""

    if is_subagent and ("stop" in event_lower or "complete" in event_lower):
        if notify_subagent:
            return "✅ Subagent task completed", ""
        return "", ""

    if event_lower == "agent-turn-complete" or ("turn" in event_lower and "complete" in event_lower):
        if is_subagent:
            if notify_subagent:
                return "✅ Subagent task completed", ""
            return "", ""
        if notify_complete:
            assistant = _payload_last_assistant_message(payload)
            if assistant:
                preview = _preview(assistant, head, tail)
                return "✅ " + preview, assistant
            if include_prompt:
                prompts = _payload_input_messages(payload)
                if prompts:
                    last_prompt = _extract_text_candidate(prompts[-1])
                    if last_prompt:
                        preview = _preview(last_prompt, head, tail)
                        return "✅ " + preview, last_prompt
            return "✅ Agent turn completed", ""
        return "", ""

    tool_name = str(_payload_get(payload, "tool_name", "tool") or "").lower()
    if not tool_name:
        hook_event = _hook_event_payload(payload)
        tool_name = str(_payload_get(hook_event, "tool_name", "tool") or "").lower()
    if notify_question and tool_name == "question":
        question_text = _extract_text_candidate(_payload_get(payload, "tool_input", "args") or payload)
        if question_text:
            body = _preview(question_text, head, tail)
            return "❓ " + body, ""
        return "❓ Question", ""

    if include_prompt:
        prompt = _extract_text_candidate(_payload_get(payload, "prompt") or _payload_input_messages(payload))
        if prompt:
            preview = _preview(prompt, head, tail)
            return "✅ " + preview, ""

    return "", ""


def _dedup_cache_path() -> Path:
    return _codex_home() / ".gotify-notify-cache.json"


def _dedup_key(payload: dict[str, object], message: str) -> str:
    return f"{_payload_session_id(payload)}|{_event_type(payload)}|{message}"


def _read_dedup_cache(cache_path: Path) -> dict[str, object]:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        if not cache_path.exists():
            return {}
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_dedup_cache(cache_path: Path, data: dict[str, object]) -> None:
    try:
        cache_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _should_send(payload: dict[str, object], message: str) -> bool:
    dedup_window_sec = _parse_int(
        _env_first(
            "CODEX_NOTIFY_DEDUP_WINDOW_SEC",
            "OPENCODE_NOTIFY_DEDUP_WINDOW_SEC",
            default=str(DEFAULT_DEDUP_WINDOW_SEC),
        ),
        DEFAULT_DEDUP_WINDOW_SEC,
    )
    if dedup_window_sec <= 0:
        return True

    dedup_key = _dedup_key(payload, message)
    now = int(time.time())
    cache_path = _dedup_cache_path()
    data = _read_dedup_cache(cache_path)

    last = data.get(dedup_key)
    if isinstance(last, int) and now - last < dedup_window_sec:
        _log_line(f"dedup_skip key={_log_preview(dedup_key, 180)} age_sec={now - last}")
        return False

    compacted: dict[str, int] = {}
    for key, value in data.items():
        if isinstance(key, str) and isinstance(value, int) and now - value < dedup_window_sec:
            compacted[key] = value
    compacted[dedup_key] = now
    _write_dedup_cache(cache_path, compacted)
    return True


def _forget_sent(payload: dict[str, object], message: str) -> None:
    """Drop a claim whose push failed, so a retry inside the window is not deduplicated."""
    cache_path = _dedup_cache_path()
    data = _read_dedup_cache(cache_path)
    if data.pop(_dedup_key(payload, message), None) is not None:
        _write_dedup_cache(cache_path, data)


def _push_gotify(base_url: str, token: str, title: str, message: str) -> None:
    body = json.dumps(
        {"title": title, "message": message, "priority": 5},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/message",
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-Gotify-Key": token,
            "User-Agent": _notify_user_agent(),
        },
        method="POST",
    )
    with _open_url(req, timeout=10):
        return


def main() -> int:
    _log_line("run_start")
    if not _env_bool("GOTIFY_NOTIFY", default=True):
        _log_line("run_skip reason=gotify_notify_off")
        return 0
    payload: dict[str, object] | None = None
    if len(sys.argv) >= 2:
        payload_raw = sys.argv[-1]
        try:
            parsed = json.loads(payload_raw)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            payload = parsed

    if payload is None:
        try:
            raw = sys.stdin.read().strip()
        except OSError:
            raw = ""
        if raw:
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                payload = parsed

    if not isinstance(payload, dict):
        _log_line("run_skip reason=invalid_payload")
        return 0

    event_type = _event_type(payload) or "unknown"
    thread_id = _payload_thread_id(payload) or _payload_session_id(payload) or "-"
    _log_line(f"payload_loaded event={event_type} thread_id={thread_id}")

    if _is_thread_title_generation_event(payload):
        _log_line(
            f"run_skip reason=thread_title_generation event={event_type} thread_id={thread_id}"
        )
        return 0

    if _is_conversation_recap_event(payload):
        _log_line(
            f"run_skip reason=conversation_recap event={event_type} thread_id={thread_id}"
        )
        return 0

    if _is_codex_acp_process_tree():
        _log_line(f"run_skip reason=codex_acp event={event_type} thread_id={thread_id}")
        return 0

    notify_noninteractive = _env_bool(
        "CODEX_NOTIFY_NONINTERACTIVE", "OPENCODE_NOTIFY_NONINTERACTIVE", default=False
    )
    if not notify_noninteractive and thread_id != "-" and _is_noninteractive_root_thread(thread_id):
        _log_line(f"run_skip reason=noninteractive_root_session event={event_type} thread_id={thread_id}")
        return 0

    notify_goal_continuation = _env_bool("CODEX_NOTIFY_GOAL_CONTINUATION", default=False)
    if (
        not notify_goal_continuation
        and event_type == "agent-turn-complete"
        and thread_id != "-"
        and _goal_will_auto_continue(thread_id)
    ):
        _log_line(f"run_skip reason=goal_continuation event={event_type} thread_id={thread_id}")
        return 0

    gotify_url = _normalize_base(_env("GOTIFY_URL"))
    gotify_token = _env("GOTIFY_TOKEN_FOR_CODEX") or _env("GOTIFY_TOKEN_FOR_OPENCODE")
    if not gotify_url or not gotify_token:
        _log_line("run_skip reason=missing_gotify_config")
        return 0

    include_prompt = _env_bool(
        "CODEX_NOTIFY_INCLUDE_PROMPT", "OPENCODE_NOTIFY_INCLUDE_PROMPT", default=False
    )
    message, summarize_source = _extract_message(payload, include_prompt)
    if not message:
        _log_line(f"run_skip reason=no_message event={event_type}")
        return 0

    # Before summarizing: a repeat of this event is dropped without an LLM call, and the key is
    # the event's own text, which (unlike a summary) is the same each time.
    if not _should_send(payload, message):
        _log_line("run_skip reason=dedup")
        return 0
    dedup_message = message

    if summarize_source:
        _log_line(f"summarizer_attempt input_chars={len(summarize_source)}")
        summary = _summarize_with_llm(summarize_source)
        if summary:
            message = "✅ " + summary
            _log_line("summarizer_applied")
        else:
            _log_line("summarizer_failed fallback=preview")
    else:
        _log_line("summarizer_skip reason=empty_source")

    max_chars = _parse_int(
        _env_first("CODEX_NOTIFY_MAX_CHARS", "OPENCODE_NOTIFY_MAX_CHARS", default=str(DEFAULT_MAX_CHARS)),
        DEFAULT_MAX_CHARS,
    )
    if max_chars <= 0:
        max_chars = DEFAULT_MAX_CHARS
    title = _build_notify_title("Codex", payload)
    message = _truncate(message, max_chars)

    try:
        _push_gotify(gotify_url, gotify_token, title, message)
        _log_line(f"run_success event={event_type} message_chars={len(message)}")
    except urllib.error.HTTPError as exc:
        exc.close()
        _log_line(f"gotify_push_failed status={exc.code}")
        _forget_sent(payload, dedup_message)
        return 0
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        _log_line(f"gotify_push_failed kind={type(exc).__name__} detail={_log_preview(exc)}")
        _forget_sent(payload, dedup_message)
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
