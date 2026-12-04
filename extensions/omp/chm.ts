import type { ExtensionAPI, ExtensionContext } from "@oh-my-pi/pi-coding-agent";
import { chmod, mkdir, rename, unlink } from "node:fs/promises";
import { randomBytes } from "node:crypto";
import { join } from "node:path";
import { homedir } from "node:os";

const VERSION = 1;
const MAX_PACKET = 1024 * 1024;
interface LocalListener {
	stop(closeActiveConnections?: boolean): void;
}

let server: LocalListener | undefined;
let endpointName: string | undefined;
let recordPath: string | undefined;
let secretPath: string | undefined;
let busy = false;
const delivered = new Set<string>();

function stateRoot(): string {
	if (process.env.CHM_STATE_DIR) return process.env.CHM_STATE_DIR;
	if (process.platform === "win32") return join(process.env.LOCALAPPDATA || join(homedir(), "AppData", "Local"), "chm");
	return join(process.env.XDG_STATE_HOME || join(homedir(), ".local", "state"), "chm");
}

async function privateWrite(path: string, value: unknown): Promise<void> {
	await mkdir(join(path, ".."), { recursive: true, mode: 0o700 });
	const temporary = `${path}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`;
	await Bun.write(temporary, JSON.stringify(value));
	if (process.platform !== "win32") await chmod(temporary, 0o600);
	await rename(temporary, path);
}

function sessionFile(ctx: ExtensionContext): string | undefined {
	const manager = ctx.sessionManager as unknown as { getSessionFile?: () => string | undefined };
	return manager.getSessionFile?.();
}

function modelName(ctx: ExtensionContext): string | undefined {
	const model = ctx.models.current() as unknown as { provider?: string; id?: string } | undefined;
	return model ? [model.provider, model.id].filter(Boolean).join("/") : undefined;
}

async function writeRecord(ctx: ExtensionContext): Promise<void> {
	if (!recordPath || !secretPath || !server) return;
	const startedAt = new Date(Date.now() - process.uptime() * 1000).toISOString();
	await privateWrite(recordPath, {
		version: VERSION,
		pid: process.pid,
		process_started_at: startedAt,
		session_id: ctx.sessionManager.getSessionId(),
		session_file: sessionFile(ctx),
		cwd: ctx.cwd,
		title: process.title,
		model: modelName(ctx),
		started_at: startedAt,
		busy,
		endpoint: endpointName,
		secret_file: secretPath,
	});
}

async function removeFiles(): Promise<void> {
	server?.stop(true);
	server = undefined;
	endpointName = undefined;
	for (const path of [recordPath, secretPath]) {
		if (path) await unlink(path).catch(() => undefined);
	}
	recordPath = secretPath = undefined;
}

export default function chm(pi: ExtensionAPI) {
	pi.on("session_start", async (_event, ctx) => {
		if (ctx.agent.kind === "sub") return;
		try {
			process.env.CHM_OMP_SESSION_ID = ctx.sessionManager.getSessionId();
			const directory = join(stateRoot(), "omp", "sessions");
			const key = randomBytes(16).toString("hex");
			recordPath = join(directory, `${process.pid}.json`);
			secretPath = join(directory, `${process.pid}.secret.json`);
			const secret = randomBytes(32).toString("base64url");
			await privateWrite(secretPath, { version: VERSION, secret });
			endpointName = process.platform === "win32"
				? `\\\\.\\pipe\\chm-omp-${process.pid}-${key}`
				: join(directory, `${process.pid}-${key}.sock`);
			server = Bun.listen({
				unix: endpointName,
				socket: {
					data(socket, chunk) {
						try {
							const raw = chunk.toString();
							if (raw.length > MAX_PACKET || !raw.includes("\n")) throw new Error("invalid packet");
							const request = JSON.parse(raw.slice(0, raw.indexOf("\n"))) as Record<string, unknown>;
							if (request.secret !== secret) throw new Error("authentication failed");
							if (typeof request.client_id !== "string" || typeof request.text !== "string") throw new Error("invalid request");
							const duplicate = delivered.has(request.client_id);
							if (!duplicate) {
								delivered.add(request.client_id);
								pi.sendUserMessage(request.text, { attribution: "agent" });
							}
							socket.write(JSON.stringify({ ok: true, status: "submitted", duplicate }) + "\n");
						} catch (error) {
							socket.write(JSON.stringify({ ok: false, error: error instanceof Error ? error.message : "invalid request" }) + "\n");
						} finally {
							socket.end();
						}
					},
				},
			});
			if (process.platform !== "win32") await chmod(endpointName, 0o600);
			await writeRecord(ctx);
		} catch {
			await removeFiles().catch(() => undefined);
		}
	});
	pi.on("agent_start", async (_event, ctx) => {
		if (ctx.agent.kind === "sub") return;
		try { busy = true; await writeRecord(ctx); } catch {}
	});
	pi.on("agent_end", async (_event, ctx) => {
		if (ctx.agent.kind === "sub") return;
		try { busy = false; await writeRecord(ctx); } catch {}
	});
	pi.on("session_switch", async (_event, ctx) => {
		if (ctx.agent.kind === "sub") return;
		try { process.env.CHM_OMP_SESSION_ID = ctx.sessionManager.getSessionId(); busy = false; await writeRecord(ctx); } catch {}
	});
	pi.on("session_shutdown", async (_event, ctx) => {
		if (ctx.agent.kind === "sub") return;
		await removeFiles().catch(() => undefined);
	});
}
