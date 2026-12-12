import fs from "node:fs";
import os from "node:os";
import path from "node:path";

// omp-gotify-notify.js
//
// oh-my-pi extension that sends Gotify notifications for key agent events.
//
// Install path (auto-discovered by omp):
//   ~/.omp/agent/extensions/omp-gotify-notify.js
//
// Required env:
//   GOTIFY_URL
//   GOTIFY_TOKEN_FOR_OMP (fallback: GOTIFY_TOKEN_FOR_OPENCODE, GOTIFY_TOKEN_FOR_CODEX)
//
// Optional:
//   GOTIFY_NOTIFY                     default true; 0 silences every notification from this process
//   OMP_NOTIFY_TITLE                  override default "OMP :: <project>@<hostname>"
//   OMP_NOTIFY_MAX_CHARS              default 280
//   OMP_NOTIFY_HEAD                   default 80
//   OMP_NOTIFY_TAIL                   default 80
//   OMP_NOTIFY_COMPLETE               default true
//   OMP_NOTIFY_ERROR                  default true
//   OMP_NOTIFY_QUESTION               default true
//   OMP_NOTIFY_DEDUP_WINDOW_SEC       default 15
//   GOTIFY_NOTIFY_SUMMARIZER_MODEL
//   GOTIFY_NOTIFY_SUMMARIZER_ENDPOINT
//   GOTIFY_NOTIFY_SUMMARIZER_API_KEY
//   OMP_NOTIFY_SUMMARIZER_TIMEOUT_SEC default 8, maximum 8
//   OMP_NOTIFY_SUMMARIZER_MAX_INPUT_CHARS default 5000
//   OMP_NOTIFY_GOTIFY_TIMEOUT_SEC      default 5, maximum 5
//   OMP_NOTIFY_LOG_FILE                default ~/.omp/logs/gotify-notify.log

const DEFAULT_MAX_CHARS = 280;
const DEFAULT_HEAD = 80;
const DEFAULT_TAIL = 80;
const DEFAULT_DEDUP_WINDOW_SEC = 15;
const DEFAULT_SUMMARIZER_TIMEOUT_MS = 8_000;
const DEFAULT_SUMMARIZER_MAX_INPUT_CHARS = 5000;
const DEFAULT_GOTIFY_TIMEOUT_MS = 5_000;
const MAX_SUMMARIZER_TIMEOUT_MS = 8_000;
const MAX_GOTIFY_TIMEOUT_MS = 5_000;
const MAX_LOG_BYTES = 256 * 1024;

function env(name, fallback = "") {
	return String(process.env[name] ?? fallback).trim();
}

function envBool(name, fallback) {
	const raw = env(name);
	if (!raw) return fallback;
	const normalized = raw.toLowerCase();
	return normalized === "1" || normalized === "true" || normalized === "yes" || normalized === "on";
}

function envInt(name, fallback) {
	const parsed = Number.parseInt(env(name), 10);
	return Number.isFinite(parsed) ? parsed : fallback;
}

function requestTimeoutMs(name, fallbackMs, maximumMs) {
	const seconds = Math.max(1, envInt(name, fallbackMs / 1000));
	return Math.min(seconds * 1000, maximumMs);
}

function hostname() {
	return normalizeText(os.hostname() || process.env.HOSTNAME || "unknown-host");
}

function projectNameFromPath(cwd) {
	const text = normalizeText(cwd);
	if (!text) return "unknown-project";
	const normalized = path.normalize(text);
	const base = path.basename(normalized);
	return normalizeText(base || "unknown-project");
}

function buildNotifyTitle(agentName, cwd) {
	const override = env("OMP_NOTIFY_TITLE");
	if (override) return override;
	return `${agentName} :: ${projectNameFromPath(cwd)}@${hostname()}`;
}

function normalizeBase(url) {
	const value = String(url || "").trim();
	return value.endsWith("/") ? value.slice(0, -1) : value;
}

function normalizeText(value) {
	return String(value || "").replace(/\s+/g, " ").trim();
}

function truncate(text, limit) {
	if (limit <= 0 || text.length <= limit) return text;
	if (limit <= 3) return text.slice(0, limit);
	return `${text.slice(0, limit - 3)}...`;
}

function preview(text, head, tail) {
	const normalized = normalizeText(text);
	if (!normalized) return "";
	if (head < 0) head = 0;
	if (tail < 0) tail = 0;
	if (normalized.length <= head + tail + 3) return normalized;
	if (head === 0) return normalized.slice(-tail);
	if (tail === 0) return normalized.slice(0, head);
	return `${normalized.slice(0, head)}...${normalized.slice(-tail)}`;
}

function logFilePath() {
	return env("OMP_NOTIFY_LOG_FILE", path.join(os.homedir(), ".omp", "logs", "gotify-notify.log"));
}

function safeErrorName(error) {
	if (error && typeof error === "object" && typeof error.name === "string") {
		return normalizeText(error.name) || "Error";
	}
	return "Error";
}

function logDiagnostic(stage, detail) {
	try {
		const file = logFilePath();
		fs.mkdirSync(path.dirname(file), { recursive: true });
		if (fs.existsSync(file) && fs.statSync(file).size >= MAX_LOG_BYTES) {
			fs.renameSync(file, `${file}.1`);
		}
		const safeStage = truncate(normalizeText(stage), 40);
		const safeDetail = truncate(normalizeText(detail), 160);
		fs.appendFileSync(file, `${new Date().toISOString()} ${safeStage} ${safeDetail}\n`, "utf8");
	} catch {
		// Logging must never affect the host runtime.
	}
}

function extractAssistantText(message) {
	if (!message || message.role !== "assistant" || !Array.isArray(message.content)) return "";
	const parts = [];
	for (const block of message.content) {
		if (block && block.type === "text" && typeof block.text === "string") {
			const text = normalizeText(block.text);
			if (text) parts.push(text);
		}
	}
	return normalizeText(parts.join(" "));
}

function extractAskQuestion(input) {
	if (!input || typeof input !== "object") return "";
	const questions = Array.isArray(input.questions) ? input.questions : [];
	if (questions.length === 0) return "";
	const first = questions[0];
	if (!first || typeof first !== "object") return "";
	return normalizeText(first.question || first.header || "");
}

function stripThoughtBlocks(text) {
	const withoutPairedBlocks = String(text || "").replace(/<thought\b[^>]*>.*?<\/thought>/gis, "");
	const withoutLeadingUnclosedBlock = withoutPairedBlocks.replace(/^\s*<thought\b[^>]*>.*$/is, "");
	return normalizeText(withoutLeadingUnclosedBlock);
}

export function extractOpenAIText(payload) {
	if (!payload || typeof payload !== "object") return "";

	if (typeof payload.output_text === "string" && payload.output_text.trim()) {
		const cleaned = stripThoughtBlocks(payload.output_text);
		if (cleaned) return cleaned;
	}

	if (Array.isArray(payload.output)) {
		for (const item of payload.output) {
			if (!item || typeof item !== "object" || !Array.isArray(item.content)) continue;
			for (const part of item.content) {
				if (part && typeof part.text === "string" && part.text.trim()) {
					const cleaned = stripThoughtBlocks(part.text);
					if (cleaned) return cleaned;
				}
			}
		}
	}

	if (Array.isArray(payload.choices)) {
		for (const choice of payload.choices) {
			if (!choice || typeof choice !== "object") continue;
			const message = choice.message;
			if (message && typeof message === "object" && typeof message.content === "string" && message.content.trim()) {
				const cleaned = stripThoughtBlocks(message.content);
				if (cleaned) return cleaned;
			}
		}
	}

	return "";
}

function endpointJoin(base, suffix) {
	if (!base) return "";
	return base.endsWith(suffix) ? base : `${base}${suffix}`;
}

async function postJSON(url, body, headers, timeoutMs, stage) {
	const controller = new AbortController();
	const timeout = setTimeout(() => controller.abort(), timeoutMs);
	try {
		const res = await fetch(url, {
			method: "POST",
			headers: {
				"Content-Type": "application/json",
				...headers,
			},
			body: JSON.stringify(body),
			redirect: "manual",
			signal: controller.signal,
		});
		if (!res.ok) {
			await res.body?.cancel?.().catch?.(() => {});
			logDiagnostic(stage, `HTTP ${res.status}`);
			return null;
		}
		const json = await res.json().catch(() => null);
		return json && typeof json === "object" ? json : null;
	} catch (error) {
		logDiagnostic(stage, safeErrorName(error));
		return null;
	} finally {
		clearTimeout(timeout);
	}
}

function summarizerConfig() {
	const model = env("GOTIFY_NOTIFY_SUMMARIZER_MODEL");
	const endpoint = normalizeBase(env("GOTIFY_NOTIFY_SUMMARIZER_ENDPOINT"));
	const apiKey = env("GOTIFY_NOTIFY_SUMMARIZER_API_KEY");
	if (!model || !endpoint || !apiKey) return null;
	return { model, endpoint, apiKey };
}

function gotifyConfig() {
	const base = normalizeBase(env("GOTIFY_URL"));
	const token = env("GOTIFY_TOKEN_FOR_OMP") || env("GOTIFY_TOKEN_FOR_OPENCODE") || env("GOTIFY_TOKEN_FOR_CODEX");
	if (!base || !token) return null;
	return { base, token };
}

async function summarizeWithLLM(text) {
	const config = summarizerConfig();
	if (!config) return "";

	const timeoutMs = requestTimeoutMs(
		"OMP_NOTIFY_SUMMARIZER_TIMEOUT_SEC",
		DEFAULT_SUMMARIZER_TIMEOUT_MS,
		MAX_SUMMARIZER_TIMEOUT_MS,
	);
	const maxInputChars = Math.max(1, envInt("OMP_NOTIFY_SUMMARIZER_MAX_INPUT_CHARS", DEFAULT_SUMMARIZER_MAX_INPUT_CHARS));
	const clipped = truncate(normalizeText(text), maxInputChars);
	if (!clipped) return "";

	const prompt =
		"You are a concise summarizer. Output plain text only.\n" +
		"Use the same language as the input text.\n" +
		"Summarize this in ONE short sentence (max 80 chars). " +
		"No markdown, no quotes, just plain text:\n\n" +
		clipped;

	const headers = {
		Authorization: `Bearer ${config.apiKey}`,
		"api-key": config.apiKey,
	};

	const chatData = await postJSON(
		endpointJoin(config.endpoint, "/chat/completions"),
		{
			model: config.model,
			messages: [{ role: "user", content: prompt }],
			max_tokens: 80,
		},
		headers,
		timeoutMs,
		"summarizer.chat",
	);
	if (chatData) {
		const out = extractOpenAIText(chatData);
		if (out) return truncate(out, 200);
	}

	const responsesData = await postJSON(
		endpointJoin(config.endpoint, "/responses"),
		{
			model: config.model,
			input: [{ role: "user", content: [{ type: "input_text", text: prompt }] }],
			reasoning: { effort: "low" },
			max_output_tokens: 80,
		},
		headers,
		timeoutMs,
		"summarizer.responses",
	);
	if (!responsesData) return "";
	const out = extractOpenAIText(responsesData);
	return out ? truncate(out, 200) : "";
}

async function pushGotify(title, message) {
	const config = gotifyConfig();
	if (!config || !message) return false;

	const controller = new AbortController();
	const timeoutMs = requestTimeoutMs(
		"OMP_NOTIFY_GOTIFY_TIMEOUT_SEC",
		DEFAULT_GOTIFY_TIMEOUT_MS,
		MAX_GOTIFY_TIMEOUT_MS,
	);
	const timeout = setTimeout(() => controller.abort(), timeoutMs);
	try {
		const response = await fetch(`${config.base}/message`, {
			method: "POST",
			headers: {
				"Content-Type": "application/json",
				"X-Gotify-Key": config.token,
			},
			body: JSON.stringify({
				title,
				message,
				priority: 5,
			}),
			redirect: "manual",
			signal: controller.signal,
		});
		if (!response.ok) {
			await response.body?.cancel?.().catch?.(() => {});
			logDiagnostic("gotify", `HTTP ${response.status}`);
			return false;
		}
		await response.body?.cancel?.().catch?.(() => {});
		return true;
	} catch (error) {
		logDiagnostic("gotify", safeErrorName(error));
		return false;
	} finally {
		clearTimeout(timeout);
	}
}

export default function OmpGotifyNotify(pi) {
	if (!envBool("GOTIFY_NOTIFY", true)) return;
	const sentCache = new Map();
	let goalStatus = null;
	let goalTurn = false;

	const maxChars = Math.max(1, envInt("OMP_NOTIFY_MAX_CHARS", DEFAULT_MAX_CHARS));
	const head = Math.max(0, envInt("OMP_NOTIFY_HEAD", DEFAULT_HEAD));
	const tail = Math.max(0, envInt("OMP_NOTIFY_TAIL", DEFAULT_TAIL));
	const dedupWindowSec = Math.max(0, envInt("OMP_NOTIFY_DEDUP_WINDOW_SEC", DEFAULT_DEDUP_WINDOW_SEC));

	const notifyComplete = envBool("OMP_NOTIFY_COMPLETE", true);
	const notifyError = envBool("OMP_NOTIFY_ERROR", true);
	const notifyQuestion = envBool("OMP_NOTIFY_QUESTION", true);

	function shouldSend(key) {
		if (dedupWindowSec <= 0) return true;
		const now = Math.floor(Date.now() / 1000);
		const last = sentCache.get(key);
		if (typeof last === "number" && now - last < dedupWindowSec) return false;

		sentCache.set(key, now);
		for (const [cacheKey, ts] of sentCache.entries()) {
			if (now - ts > dedupWindowSec) sentCache.delete(cacheKey);
		}
		return true;
	}

	async function resolveContextCwd(ctx) {
		const direct = normalizeText(ctx?.cwd || "");
		if (direct) return direct;

		const sessionManager = ctx?.sessionManager;
		const getCwd = sessionManager?.getCwd;
		if (typeof getCwd === "function") {
			try {
				const cwd = await Promise.resolve(getCwd.call(sessionManager));
				const text = normalizeText(cwd || "");
				if (text) return text;
			} catch {
				// Fall through to process cwd; notifier must never break agent flow.
			}
		}

		return process.cwd();
	}

	async function send(sessionId, eventName, message, summarizeSource = "", cwd = "") {
		if (!message) return;
		if (!gotifyConfig()) return;
		const dedupKey = `${sessionId}|${eventName}|${message}`;
		if (!shouldSend(dedupKey)) return;

		let finalMessage = message;
		if (summarizeSource) {
			const summary = await summarizeWithLLM(summarizeSource);
			if (summary) {
				finalMessage = `✅ ${summary}`;
			}
		}

		const delivered = await pushGotify(buildNotifyTitle("OMP", cwd), truncate(finalMessage, maxChars));
		// The key is reserved before the push so concurrent duplicates are dropped; release it
		// on failure, so a retry inside the window is not suppressed by an attempt that failed.
		if (!delivered) sentCache.delete(dedupKey);
	}

	function findLastAssistantMessage(messages) {
		if (!Array.isArray(messages)) return null;
		for (let i = messages.length - 1; i >= 0; i -= 1) {
			const message = messages[i];
			if (message && typeof message === "object" && message.role === "assistant") {
				return message;
			}
		}
		return null;
	}

	function restoreGoalState(_event, ctx) {
		if (ctx?.agent?.kind === "sub") return;
		goalStatus = null;
		goalTurn = false;
		try {
			const branch = ctx?.sessionManager?.getBranch?.() || [];
			for (let i = branch.length - 1; i >= 0; i -= 1) {
				const entry = branch[i];
				if (entry.type !== "mode_change") continue;
				if (entry.mode === "goal" || entry.mode === "goal_paused") {
					goalStatus = entry.data?.goal?.status || null;
				}
				break;
			}
			goalTurn = goalStatus === "active" || goalStatus === "budget-limited";
		} catch {
			// Never fail the host runtime due to notifier errors.
		}
	}

	for (const eventName of ["session_start", "session_switch", "session_branch", "session_tree", "agent_start"]) {
		pi.on(eventName, restoreGoalState);
	}

	pi.on("goal_updated", (event, ctx) => {
		if (ctx?.agent?.kind === "sub") return;
		goalStatus = event?.goal?.status || null;
		// Pausing or dropping a goal is not a successful completion of this turn.
		// The next agent_start restores ordinary notifications for non-goal work.
		goalTurn = goalTurn || goalStatus !== null;
	});

	pi.on("agent_end", async (event, ctx) => {
		try {
			if (ctx?.agent?.kind === "sub" || event?.willContinue) return;

			const message = findLastAssistantMessage(event?.messages);
			if (message?.stopReason === "aborted") return;
			const failed = message?.stopReason === "error";
			// Decide before awaiting: another turn may start while notification I/O runs.
			if (failed ? !notifyError : !notifyComplete || (goalTurn && goalStatus !== "complete")) return;

			const sessionId = String(ctx?.sessionManager?.getSessionId?.() || "-");
			const cwd = await resolveContextCwd(ctx);
			if (failed) {
				const reason = preview(message.errorMessage || "", head, tail);
				const body = reason ? `❌ Agent turn failed: ${reason}` : "❌ Agent turn failed";
				await send(sessionId, "agent_error", body, "", cwd);
				return;
			}

			const assistantText = extractAssistantText(message);
			if (assistantText) {
				await send(
					sessionId,
					"agent_complete",
					`✅ ${preview(assistantText, head, tail)}`,
					assistantText,
					cwd,
				);
			} else {
				await send(sessionId, "agent_complete", "✅ Agent turn completed", "", cwd);
			}
		} catch {
			// Never fail the host runtime due to notifier errors.
		}
	});

	pi.on("tool_execution_start", async (event, ctx) => {
		try {
			if (ctx?.agent?.kind === "sub" || !notifyQuestion) return;
			if (!event || event.toolName !== "ask") return;

			const sessionId = String(ctx?.sessionManager?.getSessionId?.() || "-");
			const cwd = await resolveContextCwd(ctx);
			const question = extractAskQuestion(event.args);
			const body = question ? `❓ ${preview(question, head, tail)}` : "❓ Waiting for input";
			const toolCallId = normalizeText(event.toolCallId || "unknown");
			await send(sessionId, `ask_waiting:${toolCallId}`, body, "", cwd);
		} catch {
			// Never fail the host runtime due to notifier errors.
		}
	});
}
