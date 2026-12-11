// Cross-implementation parity tests for the JavaScript Gotify notifiers (OMP and OpenCode).
// Reads tests/notifier-parity.json and drives both through their real exported hooks
// against a local 127.0.0.1 HTTP stand-in.
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import OmpGotifyNotify from "../config/omp/extensions/omp-gotify-notify.js";

const TABLE = JSON.parse(
	fs.readFileSync(new URL("./notifier-parity.json", import.meta.url), "utf8"),
);

const ENV_CLEAN_PATTERN =
	/^(GOTIFY_|(CODEX|CLAUDE|AGY|OMP|OPENCODE)_NOTIFY_|CODEX_HOME$|CLAUDE_CONFIG_DIR$|PLUGIN_DATA$|OMP_AGENT_DIR$|PI_CODING_AGENT_DIR$)/i;

function startStandInServer() {
	const state = {
		delivered: [],
		redirects: [],
		leaks: [],
		reset() {
			this.delivered.length = 0;
			this.redirects.length = 0;
			this.leaks.length = 0;
		},
	};
	const server = http.createServer((req, res) => {
		let body = "";
		req.on("data", (chunk) => {
			body += chunk;
		});
		req.on("end", () => {
			if (req.url.startsWith("/leak-target")) {
				state.leaks.push({ method: req.method, url: req.url, headers: req.headers });
				res.writeHead(200);
				res.end("{}");
				return;
			}
			if (req.url === "/ok/message") {
				const parsed = body ? JSON.parse(body) : {};
				state.delivered.push({
					title: parsed.title,
					message: parsed.message,
					priority: parsed.priority,
					token: String(req.headers["x-gotify-key"] || ""),
				});
				res.writeHead(200);
				res.end("{}");
				return;
			}
			if (req.url === "/redirect/message") {
				state.redirects.push({
					method: req.method,
					url: req.url,
					token: String(req.headers["x-gotify-key"] || ""),
				});
				res.writeHead(302, {
					Location: `http://127.0.0.1:${server.address().port}/leak-target?secret=loc`,
				});
				res.end("secret-redirect-body");
				return;
			}
			res.writeHead(404);
			res.end();
		});
	});
	return new Promise((resolve) => {
		server.listen(0, "127.0.0.1", () => {
			state.server = server;
			state.baseUrl = `http://127.0.0.1:${server.address().port}`;
			state.close = () => new Promise((done) => server.close(done));
			resolve(state);
		});
	});
}

function resolveCase(agentId, caseDef) {
	const agent = TABLE.agents[agentId];
	const defaults = TABLE.defaults;
	const agentEnvMap = agent.env;
	const rawEnv = { ...defaults.env, ...(caseDef.env || {}) };
	const env = {};
	for (const [key, value] of Object.entries(rawEnv)) {
		if (!(key in agentEnvMap) && value !== null && value !== undefined) {
			env[key] = String(value);
		}
	}
	for (const [key, value] of Object.entries(rawEnv)) {
		if (key in agentEnvMap && value !== null && value !== undefined) {
			const varName = agentEnvMap[key];
			const text = String(value);
			if (text !== "" || !(varName in env)) {
				env[varName] = text;
			}
		}
	}
	const event = { ...defaults.event, ...(caseDef.event || {}) };
	const serverMode = caseDef.server || defaults.server;
	const expect = { ...defaults.expect, ...(caseDef.expect || {}) };
	return { agent, env, event, serverMode, expect };
}

function expectedTitle(agent, expect) {
	const host = os.hostname() || "unknown-host";
	return expect.title.replaceAll("{agent}", agent.name).replaceAll("{hostname}", host);
}

function expectedMessage(agent, expect) {
	if (expect.message_by_prefix) {
		return expect.message_by_prefix[agent.prefix];
	}
	return expect.message.replaceAll("{prefix}", agent.prefix);
}

async function withCleanEnv(tempDir, overrides, fn) {
	const saved = new Map();
	const track = (key) => {
		if (!saved.has(key)) saved.set(key, process.env[key]);
	};
	for (const key of Object.keys(process.env)) {
		if (ENV_CLEAN_PATTERN.test(key)) {
			track(key);
			delete process.env[key];
		}
	}
	const fullOverrides = {
		HOME: tempDir,
		USERPROFILE: tempDir,
		...overrides,
	};
	for (const [key, value] of Object.entries(fullOverrides)) {
		track(key);
		process.env[key] = value;
	}
	try {
		return await fn();
	} finally {
		for (const [key, value] of saved.entries()) {
			if (value === undefined) delete process.env[key];
			else process.env[key] = value;
		}
	}
}

async function waitFor(condition, timeoutMs = 2000) {
	const deadline = Date.now() + timeoutMs;
	while (!condition()) {
		if (Date.now() > deadline) return false;
		await new Promise((resolve) => setTimeout(resolve, 5));
	}
	return true;
}

let opencodeImportSeq = 0;

async function runOmp(caseName, env, event, tempDir) {
	const logFile = path.join(tempDir, "omp-gotify.log");
	await withCleanEnv(tempDir, { ...env, OMP_NOTIFY_LOG_FILE: logFile }, async () => {
		const handlers = new Map();
		OmpGotifyNotify({
			on(name, handler) {
				handlers.set(name, handler);
			},
		});
		const agentEnd = handlers.get("agent_end");
		if (!agentEnd) return;
		const ctx = {
			cwd: event.cwd,
			agent: { kind: "main", id: "Main", name: "main", depth: 0 },
			sessionManager: {
				getSessionId: () => `parity-${caseName}`,
				getBranch: () => [],
			},
		};
		await agentEnd(
			{
				messages: [
					{
						role: "assistant",
						stopReason: "end_turn",
						errorMessage: "",
						content: [{ type: "text", text: event.reply }],
					},
				],
			},
			ctx,
		);
	});
	return fs.existsSync(logFile) ? fs.readFileSync(logFile, "utf8") : "";
}

async function runOpenCode(caseName, env, event, expect, standIn, tempDir) {
	const logFile = path.join(tempDir, ".local", "share", "opencode", "gotify-notify.log");
	await withCleanEnv(
		tempDir,
		{
			...env,
			OPENCODE_NOTIFY_IDLE_CONFIRM_MS: "0",
			OPENCODE_NOTIFY_GOTIFY_TIMEOUT_SEC: "1",
		},
		async () => {
			opencodeImportSeq += 1;
			const { GotifyNotify } = await import(
				`../config/opencode/plugins/gotify-notify.js?parity=${opencodeImportSeq}`
			);
			const client = {
				session: {
					get: async () => ({ data: { directory: event.cwd } }),
					status: async () => ({ data: {} }),
					messages: async () => ({
						data: [
							{
								info: { id: `msg-${caseName}`, role: "assistant" },
								parts: [{ type: "text", text: event.reply }],
							},
						],
					}),
				},
			};
			const hooks = await GotifyNotify({ client, directory: event.cwd });
			if (typeof hooks.event !== "function") return;
			await hooks.event({
				event: { type: "session.idle", properties: { sessionID: `ses-${caseName}` } },
			});
			if (expect.sent) {
				await waitFor(() => standIn.delivered.length > 0);
			} else if (expect.redirect_refused) {
				await waitFor(() => standIn.redirects.length > 0);
				await new Promise((resolve) => setTimeout(resolve, 40));
			} else {
				await new Promise((resolve) => setTimeout(resolve, 40));
			}
		},
	);
	return fs.existsSync(logFile) ? fs.readFileSync(logFile, "utf8") : "";
}

let standIn;

test.before(async () => {
	standIn = await startStandInServer();
});

test.after(async () => {
	await standIn?.close();
});

for (const agentId of ["omp", "opencode"]) {
	for (const caseDef of TABLE.cases) {
		const skipReason = caseDef.known_differences?.[agentId];
		test(
			`${agentId}: ${caseDef.name}`,
			skipReason ? { skip: skipReason } : {},
			async () => {
				standIn.reset();
				const { agent, env, event, serverMode, expect } = resolveCase(agentId, caseDef);
				env.GOTIFY_URL =
					serverMode === "redirect" ? `${standIn.baseUrl}/redirect` : `${standIn.baseUrl}/ok`;
				for (const key of ["head", "tail", "max_chars"]) {
					assert.ok(agent.env[key] in env, `missing ${agent.env[key]} in case ${caseDef.name}`);
				}

				const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), "notifier-parity-"));
				let logText = "";
				try {
					logText =
						agentId === "omp"
							? await runOmp(caseDef.name, env, event, tempDir)
							: await runOpenCode(caseDef.name, env, event, expect, standIn, tempDir);
				} finally {
					fs.rmSync(tempDir, { recursive: true, force: true });
				}

				assert.deepEqual(standIn.leaks, []);
				if (expect.sent) {
					assert.deepEqual(standIn.redirects, []);
					assert.equal(standIn.delivered.length, 1);
					const [delivered] = standIn.delivered;
					assert.equal(delivered.title, expectedTitle(agent, expect));
					assert.equal(delivered.message, expectedMessage(agent, expect));
					assert.equal(delivered.token, expect.token);
				} else {
					assert.deepEqual(standIn.delivered, []);
					if (expect.redirect_refused) {
						assert.equal(standIn.redirects.length, 1);
						assert.doesNotMatch(logText, /leak-target|secret-redirect-body/);
						assert.match(logText, /HTTP 302/);
					} else {
						assert.deepEqual(standIn.redirects, []);
					}
				}
			},
		);
	}
}
