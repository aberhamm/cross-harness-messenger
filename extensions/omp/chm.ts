import type { ExtensionAPI, ExtensionContext } from "@oh-my-pi/pi-coding-agent";
import { chmod, mkdir, rename, unlink } from "node:fs/promises";
import { readFileSync } from "node:fs";
import { createHash, randomBytes } from "node:crypto";
import { join } from "node:path";
import { homedir } from "node:os";
import { fileURLToPath } from "node:url";

const VERSION = 1;
// Same rule as `build_id` in omp_extension.py: sha256 of this file with CRLF
// normalized to LF, first 16 hex characters. latin1 round-trips bytes exactly.
function ownBuild(): string | undefined {
	try {
		const path = import.meta.path ?? fileURLToPath(import.meta.url);
		const source = Buffer.from(readFileSync(path).toString("latin1").replace(/\r\n/g, "\n"), "latin1");
		return createHash("sha256").update(source).digest("hex").slice(0, 16);
	} catch {
		return undefined;
	}
}
const BUILD = ownBuild();
const MAX_PACKET = 1024 * 1024;
interface LocalListener {
	stop(closeActiveConnections?: boolean): void;
}

let server: LocalListener | undefined;
let endpointName: string | undefined;
let recordPath: string | undefined;
let secretPath: string | undefined;
let busy = false;
let current: ExtensionContext | undefined;
let recordWrite = Promise.resolve();
const delivered = new Set<string>();
const pending = new WeakMap<object, Buffer>();

function stateRoot(): string {
	if (process.env.CHM_STATE_DIR) return process.env.CHM_STATE_DIR;
	if (process.env.CHM_NAMESPACE === "cctrl" && process.env.CCTRL_NATIVE_BRIDGE_DIR) return process.env.CCTRL_NATIVE_BRIDGE_DIR;
	if (process.env.CHM_NAMESPACE === "cctrl") return join(homedir(), ".local", "state", "cctrl", "native-bridge");
	if (process.platform === "win32") return join(process.env.LOCALAPPDATA || join(homedir(), "AppData", "Local"), "chm");
	return join(process.env.XDG_STATE_HOME || join(homedir(), ".local", "state"), "chm");
}

async function privateWrite(path: string, value: unknown): Promise<void> {
	await mkdir(join(path, ".."), { recursive: true, mode: 0o700 });
	const temporary = `${path}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`;
	try {
		await Bun.write(temporary, JSON.stringify(value));
		if (process.platform !== "win32") await chmod(temporary, 0o600);
		// Windows refuses to replace a file another process has open (a reader
		// such as `chm sessions`), so retry briefly instead of keeping a stale record.
		for (let attempt = 0; ; attempt++) {
			try {
				await rename(temporary, path);
				return;
			} catch (error) {
				const code = (error as NodeJS.ErrnoException).code;
				if (attempt >= 20 || !(code === "EPERM" || code === "EACCES" || code === "EBUSY")) throw error;
				await Bun.sleep(25);
			}
		}
	} finally {
		await unlink(temporary).catch(() => undefined);
	}
}

function sessionFile(ctx: ExtensionContext): string | undefined {
	const manager = ctx.sessionManager as unknown as { getSessionFile?: () => string | undefined };
	return manager.getSessionFile?.();
}

function modelName(ctx: ExtensionContext): string | undefined {
	const model = ctx.models.current() as unknown as { provider?: string; id?: string } | undefined;
	return model ? [model.provider, model.id].filter(Boolean).join("/") : undefined;
}

async function writeRecordNow(pi: ExtensionAPI, ctx: ExtensionContext): Promise<void> {
	if (!recordPath || !secretPath || !server) return;
	const startedAt = new Date(Date.now() - process.uptime() * 1000).toISOString();
	await privateWrite(recordPath, {
		version: VERSION,
		pid: process.pid,
		process_started_at: startedAt,
		session_id: ctx.sessionManager.getSessionId(),
		session_file: sessionFile(ctx),
		cwd: ctx.cwd,
		title: pi.getSessionName(),
		model: modelName(ctx),
		started_at: startedAt,
		busy,
		endpoint: endpointName,
		secret_file: secretPath,
		extension_build: BUILD,
	});
}

async function writeRecord(pi: ExtensionAPI, ctx: ExtensionContext): Promise<void> {
	recordWrite = recordWrite.catch(() => undefined).then(() => writeRecordNow(pi, ctx));
	await recordWrite;
}

async function removeFiles(): Promise<void> {
	server?.stop(true);
	server = undefined;
	endpointName = undefined;
	await recordWrite.catch(() => undefined);
	for (const path of [recordPath, secretPath]) {
		if (path) await unlink(path).catch(() => undefined);
	}
	recordPath = secretPath = undefined;
}

async function logFailure(error: unknown): Promise<void> {
	// The endpoint is optional, so a failure must not break the session; leave
	// the reason where `chm doctor` and a person can find it. Never logs secrets.
	try {
		const directory = join(stateRoot(), "omp", "sessions");
		await mkdir(directory, { recursive: true, mode: 0o700 });
		const message = error instanceof Error ? `${error.name}: ${error.message}` : String(error);
		await Bun.write(join(directory, `${process.pid}.error.log`), `${new Date().toISOString()} ${message}\n`);
	} catch {}
}

async function startEndpoint(pi: ExtensionAPI, ctx: ExtensionContext): Promise<void> {
	try {
		current = ctx;
		process.env.CHM_OMP_SESSION_ID = ctx.sessionManager.getSessionId();
		const directory = join(stateRoot(), "omp", "sessions");
		const key = randomBytes(16).toString("hex");
		const namespace = (process.env.CHM_NAMESPACE || "chm").replace(/[^a-z0-9]/g, "");
		recordPath = join(directory, `${process.pid}.json`);
		secretPath = join(directory, `${process.pid}.secret.json`);
		const secret = randomBytes(32).toString("base64url");
		await privateWrite(secretPath, { version: VERSION, secret });
		endpointName = process.platform === "win32"
			? `\\\\.\\pipe\\${namespace}-omp-${process.pid}-${key}`
			: join(directory, `${process.pid}-${key}.sock`);
		server = Bun.listen({
			unix: endpointName,
			socket: {
				data(socket, chunk) {
					try {
						const previous = pending.get(socket) || Buffer.alloc(0);
						if (previous.byteLength + chunk.byteLength > MAX_PACKET) throw new Error("invalid packet");
						const raw = Buffer.concat([previous, Buffer.from(chunk)]);
						const newline = raw.indexOf(0x0a);
						if (newline < 0) {
							pending.set(socket, raw);
							return;
						}
						pending.delete(socket);
						const request = JSON.parse(raw.subarray(0, newline).toString("utf8")) as Record<string, unknown>;
						if (request.secret !== secret) throw new Error("authentication failed");
						if (typeof request.client_id !== "string" || typeof request.text !== "string") throw new Error("invalid request");
						// Idle: a plain prompt starts a turn. Running: followUp waits for the
						// turn to end instead of steering it (omission would steer).
						const idle = current?.isIdle() ?? false;
						const duplicate = delivered.has(request.client_id);
						if (!duplicate) {
							delivered.add(request.client_id);
							pi.sendUserMessage(request.text, idle
								? { attribution: "agent" }
								: { attribution: "agent", deliverAs: "followUp" });
						}
						socket.write(JSON.stringify({ ok: true, status: idle ? "submitted" : "queued", duplicate }) + "\n");
						socket.end();
					} catch (error) {
						pending.delete(socket);
						socket.write(JSON.stringify({ ok: false, error: error instanceof Error ? error.message : "invalid request" }) + "\n");
						socket.end();
					}
				},
			},
		});
		if (process.platform !== "win32") await chmod(endpointName, 0o600);
		await writeRecord(pi, ctx);
		await unlink(join(directory, `${process.pid}.error.log`)).catch(() => undefined);
	} catch (error) {
		await removeFiles().catch(() => undefined);
		await logFailure(error);
	}
}

export default function chm(pi: ExtensionAPI) {
	pi.on("session_start", async (_event, ctx) => {
		if (ctx.agent.kind === "sub") return;
		await startEndpoint(pi, ctx);
	});
	pi.on("agent_start", async (_event, ctx) => {
		if (ctx.agent.kind === "sub") return;
		busy = true;
		// A failed start used to leave the session unreachable for its whole
		// life; retry whenever the session does work.
		if (!server) await startEndpoint(pi, ctx);
		try { await writeRecord(pi, ctx); } catch {}
	});
	pi.on("agent_end", async (_event, ctx) => {
		if (ctx.agent.kind === "sub") return;
		try { busy = false; await writeRecord(pi, ctx); } catch {}
	});
	pi.on("session_switch", async (_event, ctx) => {
		if (ctx.agent.kind === "sub") return;
		if (!server) await startEndpoint(pi, ctx);
		try { current = ctx; process.env.CHM_OMP_SESSION_ID = ctx.sessionManager.getSessionId(); busy = !ctx.isIdle(); await writeRecord(pi, ctx); } catch {}
	});
	pi.on("session_shutdown", async (_event, ctx) => {
		if (ctx.agent.kind === "sub") return;
		await removeFiles().catch(() => undefined);
	});
}
