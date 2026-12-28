/**
 * rmm-relay - use your RMM's agent groups (IT, Coding, ...) from ANY pi.
 *
 * Works in both pi (`pi`) and OMP / oh-my-pi (`omp`).
 *
 * Model calls go to the RMM's pi relay (the bridge), which runs them with the RMM's provider
 * keys and group config and records every call in the RMM spend ledger. Your machine needs
 * no provider API keys - only an RMM username and a relay key.
 *
 * Install:   curl -fsSL https://api.blueuc.com/pi/relay/v1/client/install.sh | bash
 *            (Windows PowerShell: irm https://api.blueuc.com/pi/relay/v1/client/install.ps1 | iex)
 * Sign in:   /rmm-login            one key signs you in to every group it reaches
 *            the key + username are stored (mode 600) in ~/.pi/agent/rmm-relay.json on pi and
 *            ~/.omp/agent/rmm-relay.json on omp (omp reuses the pi file when its own does not exist)
 * Use:       /group coding         this chat now runs on the Coding group's orchestrator
 *            the group is remembered - the next pi you start here comes back on it
 *            the model can call `delegate` to hand work to the group's specialists
 *            (scout, coder, reviewer, ...), each a separate pi process on its own model.
 * Status:    /rmm-status           who you are, groups, roles, today's / this month's spend
 *
 * Models:    rmm/<group>           the group's orchestrator      e.g. rmm/coding
 *            rmm/<group>/<role>    one specialist                e.g. rmm/coding/coder
 *
 * Env overrides (CI / servers): PI_RMM_RELAY_URL, PI_RMM_RELAY_USER, PI_RMM_RELAY_KEY.
 * Server side: /opt/pi-trmm-bridge/src/relay.js, docs/PI-RELAY.md.
 */
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { createAssistantMessageEventStream } from "@earendil-works/pi-ai";
import { convertToLlm, serializeConversation } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const CLIENT_VERSION = "1.6.0";
const PROTOCOL = 2;

// ---------------------------------------------------------------- harness: pi or OMP (1.6.0)
type Harness = "pi" | "omp";
function detectHarness(): Harness {
	const forced = String(process.env.PI_RMM_HARNESS || "").trim().toLowerCase();
	if (forced === "omp" || forced === "pi") return forced;
	let self = "";
	try { self = decodeURIComponent(String((import.meta as any).url || "")); } catch { self = String((import.meta as any).url || ""); }
	if (/[\/\\]\.omp[\/\\]/.test(self)) return "omp";
	const exe = path.basename(process.execPath || "").toLowerCase().replace(/\.exe$/, "");
	const argv0 = path.basename(process.argv[0] || "").toLowerCase().replace(/\.exe$/, "");
	const argv1 = process.argv[1] || "";
	if (exe === "omp" || argv0 === "omp" || /bunfs[\/\\]root[\/\\]omp/.test(argv1)) return "omp";
	return "pi";
}
const HARNESS: Harness = detectHarness();
function harnessAgentDir(): string {
	if (process.env.PI_CODING_AGENT_DIR) return process.env.PI_CODING_AGENT_DIR;
	if (HARNESS === "omp") {
		const root = path.join(os.homedir(), process.env.PI_CONFIG_DIR || ".omp");
		const profile = process.env.OMP_PROFILE || process.env.PI_PROFILE;
		return profile ? path.join(root, "profiles", profile, "agent") : path.join(root, "agent");
	}
	return path.join(os.homedir(), ".pi", "agent");
}
function resolveConfigPath(): string {
	if (process.env.PI_RMM_RELAY_CONFIG) return process.env.PI_RMM_RELAY_CONFIG;
	const piCfg = path.join(os.homedir(), ".pi", "agent", "rmm-relay.json"); // pi always used this path
	if (HARNESS === "omp") {
		const own = path.join(AGENT_DIR, "rmm-relay.json");
		try { if (!fs.existsSync(own) && !process.env.PI_CODING_AGENT_DIR && fs.existsSync(piCfg)) return piCfg; } catch { /* ignore */ }
		return own;
	}
	return piCfg;
}

/** Is `a` a newer dotted version than `b`? Used to tell the user when the relay is serving a
 * newer extension than the one running here, so "re-run the installer" is discoverable. */
function isNewer(a: string, b: string): boolean {
	const pa = a.split(".").map((x) => parseInt(x, 10) || 0);
	const pb = b.split(".").map((x) => parseInt(x, 10) || 0);
	for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
		const d = (pa[i] || 0) - (pb[i] || 0);
		if (d) return d > 0;
	}
	return false;
}
// ---------------------------------------------------------------- self-update (1.2.2)
// OFFER THE UPDATE AT STARTUP (owner, 2026-09-30). /rmm-status used to print curl / irm
// commands to paste; now pi asks "Update now?" when it starts and does it itself. Only the
// extension file is replaced (a backup is kept next to it) and the sign-in is untouched.
// The installer is still the way to get a first copy, and to repair a broken setup.
const AGENT_DIR = harnessAgentDir();
const EXT_FILE = path.join(AGENT_DIR, "extensions", "rmm-relay", "index.ts");
const versionOf = (src: string) => (src.match(/^const CLIENT_VERSION = "([^"]+)"/m) || [])[1] || "";

async function servedClientVersion(url: string): Promise<string> {
	const r = await fetch(`${url}/health`, { signal: AbortSignal.timeout(5000) });
	const h: any = await r.json();
	return String(h?.client_version || "");
}

/** Replace this extension with the relay's copy. Returns the version now on disk. */
async function installUpdate(url: string, want: string): Promise<string> {
	// Only the file this copy was installed as - never a dev copy loaded with -e.
	let current = "";
	try { current = fs.readFileSync(EXT_FILE, "utf8"); } catch { throw new Error(`not installed at ${EXT_FILE} - use the installer`); }
	if (versionOf(current) !== CLIENT_VERSION) throw new Error(`${EXT_FILE} is not the copy running now - use the installer`);
	const r = await fetch(`${url}/client/index.ts`, { signal: AbortSignal.timeout(20000) });
	if (!r.ok) throw new Error(`download failed: HTTP ${r.status}`);
	const src = await r.text();
	const got = versionOf(src);
	// Sanity: the file is what /health announced, newer than ours, and looks like this extension.
	if (!got || got !== want || !isNewer(got, CLIENT_VERSION) || !/^export default (async )?function/m.test(src)) {
		throw new Error(`downloaded file is not rmm-relay v${want} (got "${got || "?"}")`);
	}
	fs.copyFileSync(EXT_FILE, `${EXT_FILE}.bak-${CLIENT_VERSION}`);
	const tmp = `${EXT_FILE}.tmp`;
	fs.writeFileSync(tmp, src);
	fs.renameSync(tmp, EXT_FILE);
	return got;
}

const PROVIDER = "rmm";
const API = "rmm-relay";
const DEFAULT_URL = "https://api.blueuc.com/pi/relay/v1";
const CONFIG_PATH = resolveConfigPath();
// OMP has no `find` / `ls` tools (it has `glob`), and --tools rejects unknown names.
const READ_ONLY_TOOLS = HARNESS === "omp" ? ["read", "grep", "glob"] : ["read", "grep", "find", "ls"];
const ROLE_TOOLS: Record<string, string[]> = HARNESS === "omp"
	? { coder: ["read", "grep", "glob", "bash", "edit", "write"], files: ["read"], grep: ["grep", "glob"] }
	: { coder: ["read", "grep", "find", "ls", "bash", "edit", "write"], files: ["read", "ls"], grep: ["grep", "find"] };
// WEB FOR THE RESEARCHER (1.5.0): the cheap researcher used to get read/grep/find/ls only, so a
// "look this up" job could not look anything up and the orchestrator did it itself on the dear model.
// Added only when pi-web-access is installed and has registered them (checked at spawn time).
const WEB_TOOLS = ["web_search", "fetch_content", "get_search_content"];
// A specialist is a child pi that loads this same extension. It must never delegate again
// (recursion = money), never compact with a different model, and never refresh the roster.
const IS_SPECIALIST = process.env.PI_RMM_SPECIALIST === "1";
const MAX_DELEGATE_OUTPUT = 50_000;

type Account = { username: string; key: string };
type ModelInfo = {
	provider: string;
	model_id: string;
	name: string;
	reasoning: boolean;
	input: ("text" | "image")[];
	cost: { input: number; output: number; cacheRead: number; cacheWrite: number } | null;
	contextWindow: number;
	maxTokens: number;
	thinkingLevelMap: Record<string, string | null> | null;
};
type RoleInfo = {
	role: string;
	provider: string;
	model_id: string;
	display_name: string;
	thinking_level: string;
	definition: string;
	model: ModelInfo | null;
};
type GroupInfo = { id: number; name: string; slug: string; kind: string; description: string; roles: RoleInfo[] };
type UserInfo = { username: string; email: string; display: string };
type KeyInfo = {
	key_id: string;
	label: string;
	expires_at: string | null;
	daily_budget_usd: number | null;
	monthly_budget_usd: number | null;
	spend: { today_usd: number; month_usd: number };
};
type Whoami = { protocol: number; user: UserInfo; key: KeyInfo; groups: GroupInfo[] };
type Access = { account: Account; user: UserInfo; key: KeyInfo; group: GroupInfo };
type CacheEntry = { user: UserInfo; key: KeyInfo; group: GroupInfo; fetched_at?: number; sig?: string };
type Config = { url: string; accounts: Account[]; cache?: Record<string, CacheEntry>; last_group?: string; no_auto_follow?: boolean };

// ---------------------------------------------------------------- config
function loadConfig(): Config {
	let cfg: Config = { url: DEFAULT_URL, accounts: [] };
	try {
		const raw = JSON.parse(fs.readFileSync(CONFIG_PATH, "utf8"));
		cfg = { url: raw.url || DEFAULT_URL, accounts: Array.isArray(raw.accounts) ? raw.accounts : [], cache: raw.cache || {}, last_group: typeof raw.last_group === "string" ? raw.last_group : undefined, no_auto_follow: raw.no_auto_follow === true };
	} catch {
		/* no config yet */
	}
	if (process.env.PI_RMM_RELAY_URL) cfg.url = process.env.PI_RMM_RELAY_URL;
	if (process.env.PI_RMM_RELAY_USER && process.env.PI_RMM_RELAY_KEY) {
		cfg.accounts = [{ username: process.env.PI_RMM_RELAY_USER, key: process.env.PI_RMM_RELAY_KEY }, ...cfg.accounts];
	}
	cfg.url = cfg.url.replace(/\/+$/, "");
	return cfg;
}

function saveConfig(cfg: Config) {
	fs.mkdirSync(path.dirname(CONFIG_PATH), { recursive: true });
	const tmp = CONFIG_PATH + ".tmp";
	fs.writeFileSync(tmp, JSON.stringify(cfg, null, 2) + "\n", { mode: 0o600 });
	fs.renameSync(tmp, CONFIG_PATH);
	try { fs.chmodSync(CONFIG_PATH, 0o600); } catch { /* windows */ }
}

// THE FILE ON DISK IS THE TRUTH FOR ACCOUNTS (1.2.1, 2026-09-30). The config used to be read
// once at startup and then written back WHOLE on every refresh - so a key fixed while pi was
// running (by /rmm-login in another window, the installer, or an admin) was silently put back
// to the old one within minutes. On rmm.blueuc.com a dead key was restored this way and the
// relay refused this computer 83 times in a day. Refreshes now adopt the accounts on disk and
// write only the cache; the accounts are changed only by /rmm-login and /rmm-logout.
const acctSig = (list: Account[]) => list.map((x) => `${x.username}:${x.key}`).join("|");
function syncAccountsFromDisk(): boolean {
	const disk = loadConfig();
	// last_group is written on every group switch, so a second pi window can be ahead of us;
	// adopt the newer value but do not make it look like the accounts changed.
	config.last_group = disk.last_group;
	if (acctSig(disk.accounts) === acctSig(config.accounts) && disk.url === config.url) return false;
	config.accounts = disk.accounts;
	config.url = disk.url;
	return true;
}
function saveCacheOnly(setLast = false) {
	let disk: any = null;
	try { disk = JSON.parse(fs.readFileSync(CONFIG_PATH, "utf8")); } catch { disk = null; }
	saveConfig({
		url: disk?.url || config.url,
		accounts: Array.isArray(disk?.accounts) ? disk.accounts : config.accounts,
		cache: config.cache,
		// last_group is ours, not the accounts'. It used to be `disk ?? config`, which meant a new
		// value could never overwrite the one on disk - the remembered group stuck on "coding" forever.
		// Write ours when we just changed it (setLast); otherwise keep what another window wrote.
		last_group: setLast ? config.last_group : (disk?.last_group ?? config.last_group),
		no_auto_follow: disk?.no_auto_follow ?? config.no_auto_follow,
	});
}

const basic = (a: Account) => "Basic " + Buffer.from(`${a.username}:${a.key}`).toString("base64");

async function fetchWhoami(url: string, a: Account, timeoutMs = 10000): Promise<Whoami> {
	const res = await fetch(`${url}/whoami`, { headers: { Authorization: basic(a) }, signal: AbortSignal.timeout(timeoutMs) });
	const text = await res.text();
	let data: any = null;
	try { data = JSON.parse(text); } catch { /* not json */ }
	if (!res.ok) throw new Error(data?.error || `HTTP ${res.status}`);
	if (data?.protocol !== PROTOCOL) {
		throw new Error(`the relay speaks protocol ${data?.protocol} but this extension speaks ${PROTOCOL} - update it: re-run the install command (see /rmm-status)`);
	}
	if (!Array.isArray(data.groups) || !data.groups.length) throw new Error("this key reaches no agent group - ask your RMM admin");
	return data as Whoami;
}

// ---------------------------------------------------------------- state
let config: Config = loadConfig();
const groups = new Map<string, Access>(); // group slug -> access
let currentSlug: string | undefined; // last group used in this session

// THE GROUP IS REMEMBERED ACROSS RESTARTS (owner, 2026-10). /group used to switch only this
// session's model - pi's `setModel` deliberately does not touch the default for new sessions -
// so every fresh `pi` came up on the pi default (e.g. anthropic/claude-opus) and the user had
// to type /group coding again. We keep the last group in rmm-relay.json and, for a NEW session
// that did not come up on an rmm/* model, switch to it. Picking a non-RMM model keeps it (pi
// always reopens on the last group/agent); resuming old sessions is left alone (pi restores
// their own model). The value is a group slug or "slug/role".
function rememberGroup(slug: string | undefined) {
	if (IS_SPECIALIST) return; // a specialist sub-process must not change what the human's pi reopens on
	config.last_group = slug; // always write: our copy may be older than the file (another window)
	try { saveCacheOnly(true); } catch (e) { if (process.env.PI_RMM_DEBUG) console.error("[rmm-relay] rememberGroup failed:", e); }
}

// ---------------------------------------------------------------- follow the newest coding-auto (2.6.14)
const AUTO_VERSIONED = /^coding-auto-v(\d+)\.(\d+)$/;
/** Highest coding-auto-vN.M among `slugs`, or undefined. Only that family: never coding, coding-plus, it, ... */
export function highestAutoSlug(slugs: Iterable<string>): string | undefined {
	let best: string | undefined, bm = -1, bn = -1;
	for (const s of slugs) {
		const m = AUTO_VERSIONED.exec(String(s));
		if (!m) continue;
		const a = Number(m[1]), b = Number(m[2]);
		if (a > bm || (a === bm && b > bn)) { best = s; bm = a; bn = b; }
	}
	return best;
}
/** The slug to move to, or undefined for "stay": `current` must be a coding-auto-vN.M and either a higher one
 * exists, or `current` itself is gone from the server list (retired) and some coding-auto-v* remains. */
export function newestAutoSlug(current: string | undefined, slugs: Iterable<string>): string | undefined {
	if (!current || !AUTO_VERSIONED.test(current)) return undefined;
	const list = [...slugs];
	const best = highestAutoSlug(list);
	if (!best || best === current) return undefined;
	if (!list.includes(current)) return best;
	return highestAutoSlug([current, best]) === best ? best : undefined;
}
/** 2.6.15: follow-newest never runs while the autopilot is mid-run (running/finishing/in a cycle). A run that is
 * only waiting for the human may still follow. Missing globals (autopilot not loaded) mean "not busy". */
export function followBlocked(g: any = globalThis): boolean {
	try { return typeof g.__autopilotBusy === "function" && g.__autopilotBusy() === true; } catch { return false; }
}
/** 2.6.15: the per-process pin after a hand pick of `picked`: pinned to it, unless it is the newest auto group
 * (then undefined = keep following). `autos` = the auto groups the server lists. */
export function pinAfterPick(picked: string | undefined, autos: Iterable<string>): string | undefined {
	if (!picked) return undefined;
	const best = highestAutoSlug([...autos]);
	return best && picked === best ? undefined : picked;
}
const autoFollowOff = () => process.env.RMM_NO_AUTO_FOLLOW === "1" || config.no_auto_follow === true;

function modelIdFor(slug: string, role: string) {
	return role === "orchestrator" ? slug : `${slug}/${role}`;
}
function parseModelId(id: string): { slug: string; role: string } {
	const [slug, role] = String(id).split("/");
	return { slug, role: role || "orchestrator" };
}
function roleOf(a: Access, role: string): RoleInfo | undefined {
	return a.group.roles.find((r) => r.role === role);
}

// ---------------------------------------------------------------- the stream (pi provider)
function errorMessageFor(model: any, message: string, aborted = false) {
	return {
		role: "assistant" as const,
		content: [],
		api: model.api,
		provider: model.provider,
		model: model.id,
		usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
		stopReason: (aborted ? "aborted" : "error") as "aborted" | "error",
		errorMessage: message,
		timestamp: Date.now(),
	};
}

/**
 * KEEP THE REQUEST SMALL: old screenshots are re-sent on every turn.
 *
 * The relay POSTs the whole conversation each turn, so an image read once is paid for on every
 * later turn - in bandwidth and in input tokens. One real session grew to 33 MB of base64
 * screenshots (33 `read` images) and the relay refused the body with HTTP 413, which looks like a
 * relay fault and is really "this chat is carrying a photo album".
 *
 * So: keep the images from the last KEEP_IMAGE_TURNS technician turns and replace older ones with
 * a one-line placeholder that says so (never silently - the model must know it is not seeing it).
 * Only applied when the images exceed the budget, so a normal chat is untouched.
 */
const IMAGE_BUDGET_BYTES = 6 * 1024 * 1024;
const KEEP_IMAGE_TURNS = 2;

export function slimImages(messages: any[], { budget = IMAGE_BUDGET_BYTES, keepTurns = KEEP_IMAGE_TURNS } = {}) {
	const list = Array.isArray(messages) ? messages : [];
	const imageBytes = (m: any) => Array.isArray(m?.content)
		? m.content.reduce((n: number, c: any) => n + (c?.type === "image" && typeof c.data === "string" ? c.data.length : 0), 0)
		: 0;
	const before = list.reduce((n: number, m: any) => n + imageBytes(m), 0);
	if (before <= budget) return { messages: list, trimmed: 0, beforeBytes: before, afterBytes: before };

	const userIdx = list.map((m: any, i: number) => (m?.role === "user" ? i : -1)).filter((i: number) => i >= 0);
	const keepFrom = keepTurns <= 0 ? Infinity
		: (userIdx.length > keepTurns ? userIdx[userIdx.length - keepTurns] : 0);
	let trimmed = 0;
	let after = 0;
	const out = list.map((m: any, i: number) => {
		if (!Array.isArray(m?.content) || imageBytes(m) === 0) return m;
		let changed = false;
		const content = m.content.map((c: any) => {
			if (c?.type !== "image") return c;
			if (i < (keepFrom as number)) {
				changed = true;
				trimmed++;
				return { type: "text", text: "[an image from an earlier turn was omitted from this request to keep it small - read the file again if you need to look at it]" };
			}
			after += typeof c.data === "string" ? c.data.length : 0;
			return c;
		});
		return changed ? { ...m, content } : m;
	});
	return { messages: out, trimmed, beforeBytes: before, afterBytes: after };
}

function relayStream(model: any, context: any, options?: any) {
	const stream = createAssistantMessageEventStream();
	(async () => {
		const { slug, role } = parseModelId(model.id);
		const access = groups.get(slug);
		let started = false;
		const fail = (msg: string) => {
			const aborted = !!options?.signal?.aborted;
			stream.push({ type: "error", reason: aborted ? "aborted" : "error", error: errorMessageFor(model, msg, aborted) } as any);
			stream.end();
		};
		if (!access) return fail(`RMM relay: not signed in for group '${slug}'. Run /rmm-login.`);
		currentSlug = slug;
		try {
			// Old screenshots would otherwise ride along on every turn until the relay refuses the
			// request (HTTP 413 on a 33 MB conversation, 2026-11-23). Trim before sending.
			const baseMsgs = context.messages;
			// OMP passes the system prompt and tool schemas as separate context fields; pi folds them
			// into a leading role:"system" message (sections + toolsAdded) that the relay understands.
			// Without this an OMP chat reaches the model with no system prompt and no tools at all.
			const _hp = (context as any)?.systemPrompt;
			const _sysText = Array.isArray(_hp) ? _hp.join("\n\n") : (typeof _hp === "string" ? _hp : "");
			const _toolDefs = Array.isArray((context as any)?.tools)
				? (context as any).tools.map((t: any) => ({ name: t?.name, description: t?.description, parameters: t?.parameters }))
				: [];
			const messages = HARNESS === "omp" && (_sysText || _toolDefs.length)
				? [{ role: "system", content: "", sections: { preamble: _sysText }, toolsAdded: _toolDefs, timestamp: Date.now() }, ...baseMsgs]
				: baseMsgs;
			let slim = slimImages(messages);
			if (slim.trimmed) console.log(`rmm-relay: omitted ${slim.trimmed} older image(s) from this request ` +
				`(${(slim.beforeBytes / 1048576).toFixed(1)} MB -> ${(slim.afterBytes / 1048576).toFixed(1)} MB on the wire)`);
			const buildBody = (msgs: any[]) => JSON.stringify({
				protocol: PROTOCOL,
				group: slug,
				role,
				context: { messages: msgs },
				options: {
					reasoning: options?.reasoning,
					maxTokens: options?.maxTokens,
					temperature: options?.temperature,
					cacheRetention: options?.cacheRetention,
					toolChoice: options?.toolChoice,
					sessionId: options?.sessionId,
				},
			});
			let bodyText = buildBody(slim.messages);
			if (bodyText.length > 24 * 1024 * 1024) {
				slim = slimImages(messages, { budget: 0, keepTurns: 0 });
				console.log(`rmm-relay: request was still ${(bodyText.length / 1048576).toFixed(1)} MB - dropped every image from it`);
				bodyText = buildBody(slim.messages);
			}
			const res = await fetch(`${config.url}/stream`, {
				method: "POST",
				headers: { Authorization: basic(access.account), "Content-Type": "application/json", "X-Relay-Client": `rmm-relay/${CLIENT_VERSION}` },
				body: bodyText,
				signal: options?.signal,
			});
			if (!res.ok || !res.body) {
				let err = `HTTP ${res.status}`;
				try { err = (await res.json())?.error || err; } catch { /* keep */ }
				// Budget/permission refusals must NOT look like rate limits, or pi retries them forever.
				if (/budget/i.test(err)) return fail(`RMM relay refused: ${err}`);
				return fail(`RMM relay error (${res.status}): ${err}`);
			}
			const reader = res.body.getReader();
			const decoder = new TextDecoder();
			let buf = "";
			let partial: any = null;
			let finished = false;
			const onEvent = (ev: any) => {
				if (!ev || typeof ev !== "object") return;
				if (ev.type === "relay_start" || ev.type === "relay_ping" || ev.type === "relay_end") return;
				if (ev.type === "relay_error") { finished = true; fail(`RMM relay: ${ev.error}`); return; }
				if (ev.partial) partial = ev.partial;
				// The relay drops `partial` from text/thinking deltas; rebuild it here.
				if ((ev.type === "text_delta" || ev.type === "thinking_delta") && partial) {
					const block = partial.content?.[ev.contentIndex];
					if (block) {
						if (ev.type === "text_delta") block.text = (block.text || "") + ev.delta;
						else block.thinking = (block.thinking || "") + ev.delta;
					}
					ev.partial = partial;
				}
				if (ev.type === "start") started = true;
				stream.push(ev);
				if (ev.type === "done" || ev.type === "error") { finished = true; stream.end(); }
			};
			while (true) {
				const { value, done } = await reader.read();
				if (done) break;
				buf += decoder.decode(value, { stream: true });
				let nl: number;
				while ((nl = buf.indexOf("\n")) >= 0) {
					const line = buf.slice(0, nl).trim();
					buf = buf.slice(nl + 1);
					if (!line) continue;
					try { onEvent(JSON.parse(line)); } catch { /* skip a torn line */ }
					if (finished) return;
				}
			}
			if (buf.trim()) { try { onEvent(JSON.parse(buf)); } catch { /* ignore */ } }
			if (!finished) fail(started ? "RMM relay: stream ended before the model finished" : "RMM relay: empty response");
		} catch (e: any) {
			fail(options?.signal?.aborted ? "Request aborted" : `RMM relay unreachable: ${e?.message || e}`);
		}
	})();
	return stream;
}

// ---------------------------------------------------------------- provider registration
function registerModels(pi: ExtensionAPI) {
	const models: any[] = [];
	for (const [slug, a] of groups) {
		for (const r of a.group.roles) {
			if (!r.model) continue;
			const m = r.model;
			models.push({
				id: modelIdFor(slug, r.role),
				name: r.role === "orchestrator"
					? `RMM ${a.group.name} (${m.name})`
					: `RMM ${a.group.name} · ${r.role} (${m.name})`,
				reasoning: m.reasoning,
				input: m.input,
				cost: m.cost || { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
				contextWindow: m.contextWindow,
				maxTokens: m.maxTokens,
				...(m.thinkingLevelMap ? { thinkingLevelMap: m.thinkingLevelMap } : {}),
			});
		}
	}
	if (!models.length) {
		try { pi.unregisterProvider(PROVIDER); } catch { /* not registered */ }
		return;
	}
	pi.registerProvider(PROVIDER, {
		name: "RMM relay",
		baseUrl: config.url,
		apiKey: "relay", // real auth is per group, added by relayStream
		api: API as any,
		streamSimple: relayStream as any,
		models,
	});
}

/** Store every group a key reaches. Keys are shared: the same account covers all of them. */
/**
 * A group's shape, for spotting an admin's edit: which roles exist, on which models, at which
 * thinking level. The ORDER of `roles` is irrelevant (it comes from the group's member ids), so
 * it is sorted - otherwise a harmless reorder would look like a change.
 */
function rosterSig(g: GroupInfo): string {
	return JSON.stringify((g.roles || []).map((r) => [r.role, r.provider, r.model_id, r.thinking_level]).sort());
}

/** "coder: DeepSeek-V4-Pro -> DeepSeek V4.1 Flash; planner thinking medium -> high" */
function describeChange(before: GroupInfo, after: GroupInfo): string {
	const old = new Map((before.roles || []).map((r) => [r.role, r]));
	const now = new Map((after.roles || []).map((r) => [r.role, r]));
	const bits: string[] = [];
	for (const [role, r] of now) {
		const b = old.get(role);
		if (!b) { bits.push(`${role} added (${r.display_name})`); continue; }
		if (b.model_id !== r.model_id || b.provider !== r.provider) bits.push(`${role}: ${b.display_name} → ${r.display_name}`);
		else if ((b.thinking_level || "") !== (r.thinking_level || "")) bits.push(`${role} thinking ${b.thinking_level || "default"} → ${r.thinking_level || "default"}`);
	}
	for (const role of old.keys()) if (!now.has(role)) bits.push(`${role} removed`);
	return bits.join("; ");
}

// A group the server no longer lists (deleted, or access removed) must leave the cache, the in-memory
// list and the picker, or it stays for ever (coding-auto, 2026-11-27). Only this account's own groups.
function pruneAccount(account: Account, live: Set<string>) {
	config.cache = config.cache || {};
	for (const [slug, c] of Object.entries(config.cache)) {
		if (!live.has(slug) && c?.key?.key_id && account.key.includes(`_${c.key.key_id}_`)) delete config.cache[slug];
	}
	for (const [slug, e] of Array.from(groups.entries())) {
		if (!live.has(slug) && e.account === account) {
			groups.delete(slug);
			pendingNotes.push(`RMM agent group "${e.group?.name || slug}" is no longer available to your key. Pick another group.`);
		}
	}
}

function applyWhoami(account: Account, who: Whoami) {
	config.cache = config.cache || {};
	pruneAccount(account, new Set(who.groups.map((g) => g.slug)));
	for (const g of who.groups) {
		const prev = config.cache[g.slug];
		const sig = rosterSig(g);
		// The baseline is the cached roster, or - for a cache written before signatures existed
		// (any client upgraded from 1.1.0) - the roster this process is actually holding in memory.
		// Without that fallback the FIRST refresh after an upgrade had nothing to compare against
		// and an admin's edit went unnoticed (found by testing this feature, 2026-09-27).
		const prevGroup = prev?.group || groups.get(g.slug)?.group;
		const prevSig = prev?.sig || (prevGroup ? rosterSig(prevGroup) : undefined);
		// AN ADMIN EDITED THIS GROUP. Say so, once, in the chat: the roster in this conversation
		// was about to go stale silently, and the model would keep delegating to a role that had
		// moved to another model (or vanished).
		if (prevSig && prevSig !== sig && prevGroup) {
			const what = describeChange(prevGroup, g);
			if (what) pendingNotes.push(`RMM agent group "${g.name}" was changed in the RMM: ${what}. That applies from now on.`);
		}
		groups.set(g.slug, { account, user: who.user, key: who.key, group: g });
		config.cache[g.slug] = { user: who.user, key: who.key, group: g, fetched_at: Date.now(), sig };
	}
}

function loadFromCache() {
	for (const a of config.accounts) {
		for (const [slug, c] of Object.entries(config.cache || {})) {
			if (c?.key?.key_id && a.key.includes(`_${c.key.key_id}_`)) groups.set(slug, { account: a, user: c.user, key: c.key, group: c.group });
		}
	}
}

let offeredUpdate = false;

// Notes waiting to be shown once (an admin's edit to a group this chat is using).
let pendingNotes: string[] = [];

async function refreshAll(): Promise<string[]> {
	const problems: string[] = [];
	// Someone changed the key on disk since we loaded it: use theirs, and rebuild the groups.
	if (syncAccountsFromDisk()) groups.clear();
	await Promise.all(config.accounts.map(async (a) => {
		try { applyWhoami(a, await fetchWhoami(config.url, a)); }
		catch (e: any) {
			// every group of this key was removed: the picker must lose them too (fetchWhoami throws on an empty list)
			if (/reaches no agent group/.test(String(e?.message || e))) pruneAccount(a, new Set());
			problems.push(`${a.username} (${a.key.slice(0, 17)}…): ${e?.message || e}`);
		}
	}));
	try { if (!process.env.PI_RMM_RELAY_KEY) saveCacheOnly(); } catch { /* read-only home */ }
	return problems;
}

/**
 * Refresh only when the roster we hold is older than `maxAgeMs`, and hand back what changed.
 *
 * The drain happens EVEN WHEN THE CACHE IS FRESH: the extension's own startup refresh (and
 * /rmm-status) can queue a change note while nothing is running, and the next turn is the only
 * chance to say it. Returning early on a fresh cache swallowed exactly that note the first time
 * this was tested (2026-09-27).
 */
async function refreshIfStale(maxAgeMs: number): Promise<string[]> {
	if (!config.accounts.length) return [];
	const ages = Object.values(config.cache || {}).map((c) => Date.now() - Number(c?.fetched_at || 0));
	const covered = Object.keys(config.cache || {}).length;
	if (!covered || ages.some((a) => a >= maxAgeMs)) await refreshAll();
	const out = pendingNotes;
	pendingNotes = [];      // delivered once; a note arriving while nothing runs waits here
	return out;
}

// ---------------------------------------------------------------- delegate
// DELEGATE ONLY ON AN RMM MODEL (owner, 2026-10). The tool used to be active - and its prompt
// guidelines told the model to use it - in every chat, so picking e.g. anthropic/claude-opus
// still farmed work out to the RMM group (falling back to the only group). Now it is declared to
// the model only while the current model is an rmm/* group model. PI_RMM_DELEGATE_ANY_MODEL=1
// restores the old behaviour.
const DELEGATE_ANY_MODEL = process.env.PI_RMM_DELEGATE_ANY_MODEL === "1";
function delegateAllowed(model: any): boolean {
	if (IS_SPECIALIST) return false;
	return DELEGATE_ANY_MODEL || model?.provider === PROVIDER;
}
function syncDelegateActive(pi: ExtensionAPI, model: any) {
	try {
		const active = pi.getActiveTools();
		const has = active.includes("delegate");
		const want = delegateAllowed(model);
		if (want && !has) pi.setActiveTools([...active, "delegate"]);
		else if (!want && has) pi.setActiveTools(active.filter((t) => t !== "delegate"));
	} catch (e) { if (process.env.PI_RMM_DEBUG) console.error("[rmm-relay] syncDelegateActive failed:", e); }
}

function currentGroup(ctx: ExtensionContext, explicit?: string): string | undefined {
	if (explicit) return explicit;
	const m = ctx.model as any;
	if (m?.provider === PROVIDER) return parseModelId(m.id).slug;
	if (currentSlug && groups.has(currentSlug)) return currentSlug;
	return groups.size === 1 ? [...groups.keys()][0] : undefined;
}

function getPiInvocation(args: string[]) {
	const script = process.argv[1];
	if (script && !/(\$bunfs|~bun|bunfs)/i.test(script) && fs.existsSync(script)) return { command: process.execPath, args: [script, ...args] };
	const exe = path.basename(process.execPath).toLowerCase();
	if (!/^(node|bun)(\.exe)?$/.test(exe)) return { command: process.execPath, args };
	return { command: HARNESS === "omp" ? "omp" : "pi", args };
}

let knownTools: (() => string[]) | null = null;
function webToolsAvailable(): string[] {
	try { const have = new Set(knownTools?.() || []); return WEB_TOOLS.filter((t) => have.has(t)); } catch { return []; }
}

async function runSpecialist(ctx: ExtensionContext, slug: string, r: RoleInfo, task: string, signal: AbortSignal | undefined, onUpdate: any) {
	const base = ROLE_TOOLS[r.role] || READ_ONLY_TOOLS;
	const tools = r.role === "researcher" ? [...base, ...webToolsAvailable()] : base;
	const dir = fs.mkdtempSync(path.join(os.tmpdir(), "rmm-delegate-"));
	const promptFile = path.join(dir, "role.md");
	fs.writeFileSync(promptFile,
		`You are the ${r.role.toUpperCase()} specialist of the RMM agent group "${slug}". The orchestrator delegated ONE task to you. ` +
		`You cannot see its conversation - everything you need is in the task. Answer the task and stop; your final message is returned to the orchestrator verbatim.\n\n` +
		(r.definition ? `YOUR ROLE:\n${r.definition}\n` : ""), { mode: 0o600 });
	const args = ["--mode", "json", "-p", "--no-session", "--model", `${PROVIDER}/${modelIdFor(slug, r.role)}`,
		"--tools", tools.join(","), "--append-system-prompt", promptFile];
	if (r.thinking_level) args.push("--thinking", r.thinking_level);
	args.push(`Task: ${task}`);
	const usage = { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } };
	let finalText = "";
	let stderr = "";
	let turns = 0;
	let lastError = "";
	try {
		const code = await new Promise<number>((resolve) => {
			const inv = getPiInvocation(args);
			const proc = spawn(inv.command, inv.args, { cwd: ctx.cwd, shell: false, stdio: ["ignore", "pipe", "pipe"], env: { ...process.env, PI_RMM_SPECIALIST: "1" } });
			let buf = "";
			const line = (l: string) => {
				if (!l.trim()) return;
				let ev: any;
				try { ev = JSON.parse(l); } catch { return; }
				if (ev.type === "message_end" && ev.message?.role === "assistant") {
					const m = ev.message;
					turns++;
					const u = m.usage || {};
					usage.input += u.input || 0; usage.output += u.output || 0;
					usage.cacheRead += u.cacheRead || 0; usage.cacheWrite += u.cacheWrite || 0;
					usage.totalTokens += u.totalTokens || 0;
					for (const k of ["input", "output", "cacheRead", "cacheWrite", "total"] as const) (usage.cost as any)[k] += u.cost?.[k] || 0;
					const text = (m.content || []).filter((c: any) => c.type === "text").map((c: any) => c.text).join("\n").trim();
					if (text) finalText = text;
					if (m.errorMessage) lastError = m.errorMessage;
					onUpdate?.({ content: [{ type: "text", text: `${r.role} (${r.display_name}): turn ${turns}, $${usage.cost.total.toFixed(4)}` }], details: {} });
				}
			};
			proc.stdout.on("data", (d) => { buf += d.toString(); const ls = buf.split("\n"); buf = ls.pop() || ""; ls.forEach(line); });
			proc.stderr.on("data", (d) => { stderr += d.toString(); });
			proc.on("close", (c) => { if (buf.trim()) line(buf); resolve(c ?? 0); });
			proc.on("error", (e) => { stderr += String(e); resolve(1); });
			if (signal) {
				const kill = () => { proc.kill("SIGTERM"); setTimeout(() => { if (!proc.killed) proc.kill("SIGKILL"); }, 5000); };
				if (signal.aborted) kill(); else signal.addEventListener("abort", kill, { once: true });
			}
		});
		if (signal?.aborted) throw new Error("delegate aborted");
		if (!finalText) throw new Error(`${r.role} returned nothing (exit ${code}). ${lastError || stderr.slice(-800)}`);
		const out = finalText.length > MAX_DELEGATE_OUTPUT ? finalText.slice(0, MAX_DELEGATE_OUTPUT) + "\n…(truncated)" : finalText;
		return {
			content: [{ type: "text" as const, text: `[${r.role} · ${r.display_name} · ${turns} turn(s) · $${usage.cost.total.toFixed(4)}]\n${out}` }],
			details: { role: r.role, model: `${r.provider}/${r.model_id}`, turns, cost: usage.cost.total },
			usage,
		};
	} finally {
		try { fs.rmSync(dir, { recursive: true, force: true }); } catch { /* ignore */ }
	}
}

// ---------------------------------------------------------------- read_document (1.3.0)
// WHY: a technician pastes a SharePoint link and, before this, the only thing a relay chat could
// do with it was web_fetch — which returns the Microsoft SIGN-IN page. SharePoint/OneDrive/Teams
// documents need the app credentials that live on the bridge, not on this machine, so the read is
// proxied: the tool POSTs the URL to the relay and gets back text. Nothing is stored locally, and
// the same key auth / rate limiting / logging covers it (see src/relay.js readDocument()).
function registerDocument(pi: ExtensionAPI) {
	pi.registerTool({
		name: "read_document",
		loadMode: "essential", // OMP: top-level tool, not a bash sub-command (pi ignores it)
		description:
			"Read the TEXT of a document behind a Microsoft 365 link — SharePoint, OneDrive, Teams Files, " +
			"a ':w:/g/...' sharing link, doc.aspx, or 1drv.ms. Word/Excel/PowerPoint/PDF are converted to text " +
			"by the RMM relay (the credentials live there, not here). Use this instead of web_fetch for any " +
			"sharepoint.com link: web_fetch only ever gets the sign-in page. Long documents come back in " +
			"parts — pass offset from the previous result to continue.",
		promptSnippet: "Read a SharePoint/OneDrive/Teams document link as text",
		promptGuidelines: [
			"Use read_document for sharepoint.com / onedrive / teams file links instead of web_fetch.",
		],
		parameters: Type.Object({
			url: Type.String({ description: "The SharePoint/OneDrive/Teams link, exactly as given." }),
			offset: Type.Optional(Type.Number({ description: "Character offset to continue from (from the previous result)." })),
		}),
		async execute(_id, params, signal: any) {
			const slug = currentSlug && groups.has(currentSlug) ? currentSlug : groups.keys().next().value as string | undefined;
			if (!slug) throw new Error("No RMM group selected - run /rmm-login first.");
			const a = groups.get(slug)!;
			const url = String((params as any)?.url || "").trim();
			if (!url) throw new Error("read_document needs a url.");
			const res = await fetch(`${config.url}/document`, {
				method: "POST",
				headers: { Authorization: basic(a), "Content-Type": "application/json", "X-Relay-Client": `rmm-relay/${CLIENT_VERSION}` },
				body: JSON.stringify({ url, offset: Number((params as any)?.offset || 0) || 0 }),
				signal: signal || AbortSignal.timeout(120000),
			});
			const data: any = await res.json().catch(() => ({}));
			if (!res.ok || data?.ok === false) {
				return {
					content: [{ type: "text" as const, text: `read_document: ${data?.error || `relay HTTP ${res.status}`}${data?.hint ? `\nWhat to do: ${data.hint}` : ""}` }],
					details: { },
				};
			}
			return {
				content: [{ type: "text" as const, text: String(data.text || "") }],
				details: { webUrl: data.webUrl, name: data.name, truncated: data.truncated, nextOffset: data.nextOffset },
			};
		},
	});
}

// Control roles steer auto mode (autopilot extension; critic = coding-auto-best); they are registered as models but are never delegate targets.
// `diety` is the top-level reviewer (older name: `supervisor`, still accepted).
// `critic` is a control role only in an auto group (its roster has a Diety/supervisor); elsewhere it is an ordinary specialist.
const isControlRole = (role: string, roles: string[] = []) => /^(diety|supervisor|judge|judge-2|orchestrator-\d+)$/.test(role) || (role === "critic" && (roles.includes("diety") || roles.includes("supervisor")));
const roleNames = (a: { group: { roles: { role: string }[] } }) => a.group.roles.map((r) => r.role);

function registerDelegate(pi: ExtensionAPI) {
	const lines: string[] = [];
	for (const [slug, a] of groups) {
		const roles = a.group.roles.filter((r) => r.role !== "orchestrator" && !isControlRole(r.role, roleNames(a)) && r.model);
		if (roles.length) lines.push(`  ${slug}: ${roles.map((r) => `${r.role} (${r.display_name})`).join(", ")}`);
	}
	pi.registerTool({
		name: "delegate",
		label: "Delegate",
		loadMode: "essential", // OMP: top-level tool, not a bash sub-command (pi ignores it)
		description:
			"Hand ONE narrow, self-contained job to a specialist of an RMM agent group. The specialist is a separate " +
			"pi with a fresh context (it cannot see this chat) running on its own model, so this keeps this conversation small " +
			"and puts expensive models only where they are needed. scout/files/grep/planner/reviewer/summarizer/researcher/operator " +
			"are READ-ONLY (" + READ_ONLY_TOOLS.join(", ") + "); coder can also edit, write and run bash in the current directory. " +
			"Give file paths, names and the exact outcome you want. Specialists by group:\n" + (lines.join("\n") || "  (none - run /rmm-login)"),
		promptSnippet: "Delegate a narrow task to a specialist of the RMM agent group (scout, coder, reviewer, ...)",
		promptGuidelines: [
			"COST RULE: you are the most expensive model in this group and every token in this chat is re-sent each turn. Spend yourself only on decisions; push everything else down to the cheapest role that can do it.",
			"Exploring code (where is X, what calls Y, list/read several files, anything over ~150 lines): delegate scout (or grep for pure searches, files for reading named files). Never grep/find/cat around the repo yourself.",
			"Long command output, logs, diffs, test failures, big documents: delegate summarizer with the text or the path, and ask for a short answer.",
			"Anything on the web (docs, versions, errors, prices, API behaviour): delegate researcher. Do not call web tools yourself.",
			"Writing code: a change of about 15 lines in one file you may make yourself; anything multi-file or larger goes to coder with exact file paths and the outcome you want, then read only its report.",
			"Design of a multi-file or risky change: delegate planner once, up front. Skip it for small edits.",
			"After a finished change set (not after every edit): delegate reviewer once, naming the files or the git diff command. Fix what it finds, do not re-run it for the same code.",
			"Brief every specialist so its answer is small: say what you need back and a length limit (e.g. 'answer in under 200 words, file:line references only'). Do not re-ask what one already answered.",
			"Run builds and tests yourself with bash, but pipe through `tail -n 40` or hand the output to summarizer instead of pasting walls of text into this chat.",
		],
		parameters: Type.Object({
			role: Type.String({ description: "Specialist role, e.g. scout, grep, files, planner, coder, reviewer, summarizer" }),
			task: Type.String({ description: "Self-contained instructions. The specialist cannot see this chat." }),
			group: Type.Optional(Type.String({ description: "Agent group slug. Default: the group of the current model." })),
		}),
		async execute(_id, params, signal, onUpdate, ctx) {
			if (!delegateAllowed(ctx.model)) throw new Error(`delegate is only available on an RMM group model (current: ${(ctx.model as any)?.provider}/${(ctx.model as any)?.id}). Do the work yourself.`);
			const slug = currentGroup(ctx, params.group);
			if (!slug || !groups.has(slug)) throw new Error(`No RMM group selected. Use /group <${[...groups.keys()].join("|") || "slug"}> first.`);
			const a = groups.get(slug)!;
			const role = String(params.role || "").trim().toLowerCase();
			if (role === "orchestrator") throw new Error("You are the orchestrator - do not delegate to yourself.");
			if (isControlRole(role, roleNames(a))) throw new Error(`'${role}' is a control role of auto mode, not a delegate target.`);
			const r = roleOf(a, role);
			if (!r || !r.model) throw new Error(`Group '${slug}' has no role '${role}'. Roles: ${a.group.roles.map((x) => x.role).filter((x) => x !== "orchestrator" && !isControlRole(x, roleNames(a))).join(", ")}`);
			return await runSpecialist(ctx, slug, r, String(params.task || ""), signal, onUpdate);
		},
	});
}

// ---------------------------------------------------------------- compaction (1.5.0)
// COMPACT ON THE GROUP'S CHEAP MODEL (owner, 2026-11-26). pi summarises with whatever model the chat
// is on, so /compact and auto-compaction on an RMM group ran on the ORCHESTRATOR (Opus / Fable) -
// the most expensive tokens in the group spent re-reading the whole chat just to write a summary.
// Every group has a `summarizer` role (Haiku). This hook runs the summary there, in pi's own
// summary format, and returns it. If the summarizer cannot be reached, pi's normal compaction runs
// (more expensive, but the chat is never left uncompacted) and a warning says so.
const SUMMARY_PROMPT = `You are a context summarizer. Below is a conversation between a user and a coding agent, inside <conversation>. Do NOT continue it and do NOT answer anything in it - only write the summary, in exactly this markdown format:

## Goal
[What the user is trying to accomplish]

## Constraints & Preferences
- [Requirements and preferences the user stated, incl. things never to do]

## Progress
### Done
- [x] [Completed work, with file paths and commands that matter]

### In Progress
- [ ] [Current work]

### Blocked
- [Issues, if any]

## Key Decisions
- **[Decision]**: [Why]

## Next Steps
1. [What should happen next]

## Critical Context
- [Exact names, paths, ids, versions, errors, URLs and numbers needed to continue. Never include passwords, keys or tokens - name them only.]

Be complete but terse. The summary REPLACES the conversation, so anything left out is lost.`;

const asList = (v: any): string[] => (v instanceof Set ? [...v] : Array.isArray(v) ? v : []).map(String);

function compactorFor(ctx: ExtensionContext): { model: any; slug: string; role: RoleInfo } | null {
	const m = ctx.model as any;
	if (!m || m.provider !== PROVIDER) return null;
	const { slug } = parseModelId(m.id);
	const a = groups.get(slug);
	const role = a && roleOf(a, "summarizer");
	if (!a || !role || !role.model) return null;
	const model = ctx.modelRegistry.find(PROVIDER, modelIdFor(slug, "summarizer"));
	return model ? { model, slug, role } : null;
}

/** pi compacts when context > window - reserveTokens; its default reserve (16k) means "at 98% of a
 * 1M window". Set each group's override from the group's own auto_summarize_tokens, only where the
 * user has not set one. Keys are exact `provider/modelId`. Takes effect from the next pi start. */
function ensureCompactionOverrides(): string[] {
	if (HARNESS === "omp") return []; // pi settings.json overrides do not apply to OMP (config.yml)
	const SETTINGS = path.join(AGENT_DIR, "settings.json");
	let conf: any;
	try { conf = JSON.parse(fs.readFileSync(SETTINGS, "utf8")); } catch { return []; }
	const added: string[] = [];
	conf.compaction = conf.compaction && typeof conf.compaction === "object" ? conf.compaction : {};
	const mo = conf.compaction.modelOverrides && typeof conf.compaction.modelOverrides === "object" ? conf.compaction.modelOverrides : {};
	for (const [slug, a] of groups) {
		const orch = roleOf(a, "orchestrator");
		const win = orch?.model?.contextWindow;
		const at = Number((a.group as any).auto_summarize_tokens) || 100_000;
		const key = `${PROVIDER}/${slug}`;
		if (!win || mo[key]) continue;
		mo[key] = { reserveTokens: Math.max(16_384, win - at) };
		added.push(`${key} (compact above ~${Math.round(at / 1000)}k)`);
	}
	if (!added.length) return [];
	conf.compaction.modelOverrides = mo;
	try {
		const tmp = SETTINGS + ".rmm.tmp";
		fs.writeFileSync(tmp, JSON.stringify(conf, null, 2) + "\n");
		fs.renameSync(tmp, SETTINGS);
	} catch { return []; }
	return added;
}

/** pi has modelRegistry.complete; OMP does not, so there we stream through our own relay provider. */
async function completeWithModel(ctx: ExtensionContext, model: any, promptText: string, signal: any, maxTokens: number): Promise<any> {
	const mr: any = (ctx as any).modelRegistry;
	const messages = [{ role: "user" as const, timestamp: Date.now(), content: [{ type: "text" as const, text: promptText }] }];
	if (mr && typeof mr.complete === "function") {
		return await mr.complete(model, { messages }, { maxTokens, signal, cacheRetention: "none" });
	}
	const stream: any = relayStream(model, { messages }, { maxTokens, signal, cacheRetention: "none" });
	let text = "", usage: any = null, err = "";
	for await (const ev of stream) {
		if (!ev) continue;
		if (ev.type === "text_delta") text += ev.delta || "";
		else if (ev.type === "error") err = ev.error?.errorMessage || "relay stream error";
		else if (ev.type === "done") {
			usage = ev.message?.usage || ev.usage || usage;
			const t = (ev.message?.content || []).filter((c: any) => c.type === "text").map((c: any) => c.text).join("\n").trim();
			if (t) text = t;
		}
	}
	if (err) throw new Error(err);
	return { content: [{ type: "text", text }], usage, stopReason: "stop" };
}

function registerCompaction(pi: ExtensionAPI) {
	if (IS_SPECIALIST || process.env.PI_RMM_COMPACT_ON_GROUP === "0") return;
	pi.on("session_before_compact", async (event: any, ctx: ExtensionContext) => {
		const c = compactorFor(ctx);
		if (!c) return; // not on an RMM group: pi's default
		const { preparation, customInstructions, signal } = event;
		try {
			const all = [...(preparation.messagesToSummarize || []), ...(preparation.turnPrefixMessages || [])];
			const text = serializeConversation(convertToLlm(all));
			const prev = preparation.previousSummary
				? `<previous-summary>\n${preparation.previousSummary}\n</previous-summary>\nUpdate it with what happened since; keep what is still true.\n\n` : "";
			const focus = customInstructions ? `\nExtra focus from the user: ${customInstructions}\n` : "";
			const res: any = await completeWithModel(ctx, c.model, `${SUMMARY_PROMPT}${focus}\n\n${prev}<conversation>\n${text}\n</conversation>`, signal, 16_000);
			if (res?.stopReason === "error" || res?.stopReason === "aborted") throw new Error(res.errorMessage || res.stopReason);
			let summary = (res.content || []).filter((x: any) => x.type === "text").map((x: any) => x.text).join("\n").trim();
			if (!summary) throw new Error("the summarizer returned nothing");
			const fo = preparation.fileOps || {};
			const read = asList(fo.read), modified = [...new Set([...asList(fo.written), ...asList(fo.edited)])];
			if (read.length) summary += `\n\n<read-files>\n${read.join("\n")}\n</read-files>`;
			if (modified.length) summary += `\n\n<modified-files>\n${modified.join("\n")}\n</modified-files>`;
			if (ctx.hasUI) ctx.ui.notify(`Compacted by ${c.role.display_name} (${c.slug} summarizer), not ${(ctx.model as any)?.name || "the orchestrator"}.`, "info");
			return { compaction: { summary, firstKeptEntryId: preparation.firstKeptEntryId, tokensBefore: preparation.tokensBefore, usage: res.usage,
				details: { readFiles: read, modifiedFiles: modified, compactor: `${c.role.provider}/${c.role.model_id}` } } };
		} catch (e: any) {
			if (signal?.aborted) return;
			if (ctx.hasUI) ctx.ui.notify(`Summarizer (${c.role.display_name}) failed: ${e?.message || e}. Falling back to ${HARNESS}'s own compaction on the orchestrator - more expensive.`, "warning");
			return;
		}
	});
}

// ---------------------------------------------------------------- extension entry
export default async function (pi: ExtensionAPI) {
	config = loadConfig();
	loadFromCache();
	// Ask the relay at startup when the cache is missing or stale, so a group added in the RMM
	// shows up here (and `pi --list-models` is right) without starting a chat first. A failure
	// is not fatal: the cached groups are still registered below.
	const STALE_MS = 5 * 60_000;
	const stale = Object.values(config.cache || {}).some((c) => !c?.fetched_at || Date.now() - c.fetched_at > STALE_MS);
	if (config.accounts.length && (groups.size === 0 || stale)) await refreshAll();
	registerModels(pi);
	registerDocument(pi);
	registerDelegate(pi);
	knownTools = () => pi.getAllTools().map((t: any) => t.name);
	registerCompaction(pi);

	// AN ADMIN EDITS A GROUP, AN OPEN CHAT FINDS OUT (owner, 2026-09-27). The roster used to be
	// fetched only at session start / /rmm-login / /rmm-status, so a running chat kept delegating
	// to a role that had moved to another model (or had been removed) until the next session. This
	// re-reads it before a turn when what we hold is older than a minute - one HTTP call per
	// minute at most - and, when something actually changed, says so in the chat so the model
	// stops using the old roster. Failures are ignored: the relay being unreachable must not stop
	// someone working, and the cached roster still works.
	// 2.6.15: a group the human picked by hand (/group, model picker) stops follow-newest until the process restarts.
	let pinnedGroup: string | undefined;
	let followSwitching = false;
	const autoSlugs = () => [...groups.entries()].filter(([, a]) => !!(roleOf(a, "diety") || roleOf(a, "supervisor"))).map(([s]) => s);
	pi.on("model_select", async (e) => {
		syncDelegateActive(pi, e.model);
		const m = e.model as any;
		// our own switch (follow-newest, restoring the last group, the autopilot) is not a hand pick
		const byAutopilot = (globalThis as any).__autopilotSelfModel?.(m?.provider, m?.id) === true;
		const own = followSwitching || byAutopilot;
		if (m?.provider === PROVIDER) {
			const { slug } = parseModelId(m.id);
			// remember the full model id (group, or group/role) so a specialist is remembered too
			if (groups.has(slug)) {
				currentSlug = slug;
				if (!byAutopilot) rememberGroup(String(m.id)); // autopilot escalations are temporary: do not reopen on them
				if (!own) pinnedGroup = pinAfterPick(slug, autoSlugs());
			}
		} else if (m && !own) {
			pinnedGroup = undefined; // left the groups by hand: nothing to follow from anyway
		}
		// picking a non-RMM model no longer forgets the group: pi always comes back on the last group/agent used
	});

	pi.on("before_agent_start", async (_e, ctx) => {
		syncDelegateActive(pi, ctx.model);
		if (!config.accounts.length) return;
		let notes: string[] = [];
		try { notes = await refreshIfStale(60_000); } catch (e) { if (process.env.PI_RMM_DEBUG) console.error("[rmm-relay] refresh failed:", e); }
		if (process.env.PI_RMM_DEBUG) console.error("[rmm-relay] roster notes:", JSON.stringify(notes));
		if (!notes.length) return;
		registerModels(pi);
		registerDelegate(pi);
		syncDelegateActive(pi, ctx.model);
		return { message: { customType: "rmm-relay", content: notes.join("\n"), display: true } };
	});

	// FOLLOW THE NEWEST CODING-AUTO (2.6.14). A chat on coding-auto-v1.4 moves itself to v1.5 when the
	// server lists it (or when v1.4 is retired). Only while idle, never mid-turn; a failure here never
	// reaches pi. A switch is followed once by a runtime reload (so new kit code loads) unless the
	// autopilot is mid-cycle. An active autopilot run follows through its model_select handler.
	let following = false;
	const autoFollow = async (ctx: ExtensionContext, fromSettled: boolean) => {
		if (following) return;
		following = true;
		try {
			if (IS_SPECIALIST || autoFollowOff() || !config.accounts.length) return;
			const m = ctx.model as any;
			const cur = m?.provider === PROVIDER ? parseModelId(m.id).slug : undefined;
			if (!cur || !AUTO_VERSIONED.test(cur) || !ctx.isIdle()) return;
			if (pinnedGroup !== undefined || followBlocked()) return; // a hand pick stays; never switch mid-run
			const before = [...groups.keys()].sort().join(",");
			const ages = Object.values(config.cache || {}).map((c) => Date.now() - Number(c?.fetched_at || 0));
			if (!ages.length || ages.some((a) => a >= 60_000)) await refreshAll();
			if (before !== [...groups.keys()].sort().join(",")) { registerModels(pi); registerDelegate(pi); syncDelegateActive(pi, ctx.model); }
			if (!ctx.isIdle() || pinnedGroup !== undefined || followBlocked()) return; // something started while we asked the server
			// only auto groups (a diety / supervisor role): the autopilot would stop a run that moved to anything else
			const autos = autoSlugs();
			const target = newestAutoSlug(cur, autos);
			if (!target) return;
			const curRole = parseModelId(String(m?.id)).role;
			const targetId = curRole !== "orchestrator" && roleOf(groups.get(target)!, curRole) ? modelIdFor(target, curRole) : target;
			const model = ctx.modelRegistry.find(PROVIDER, targetId) || ctx.modelRegistry.find(PROVIDER, target);
			if (!model) return;
			followSwitching = true;
			let switched = false;
			try { switched = await pi.setModel(model); } finally { followSwitching = false; }
			if (!switched) return;
			currentSlug = target;
			rememberGroup(String(model.id));
			if (ctx.hasUI) ctx.ui.notify(`switched to ${target} (newer version of the coding bot)`, "info");
			const busy = (globalThis as any).__autopilotBusy;
			if (fromSettled && ctx.hasUI && typeof busy === "function" && busy() === false && ctx.isIdle()) {
				pi.sendUserMessage("/rmm-reload-runtime", { expandPromptTemplates: true });
			}
		} catch (e) {
			if (process.env.PI_RMM_DEBUG) console.error("[rmm-relay] auto-follow failed:", e);
		} finally { following = false; }
	};
	pi.registerCommand("rmm-reload-runtime", {
		description: "Reload extensions (used after following a newer coding-auto version)",
		handler: async (_args, ctx) => { if (followBlocked()) return; try {
			const rl = (ctx as any).reload; // OMP has no ctx.reload
			if (typeof rl === "function") { await rl.call(ctx); } else { ctx.ui.notify("Restart " + HARNESS + " to start using it.", "info"); }
		} catch (e) { if (process.env.PI_RMM_DEBUG) console.error("[rmm-relay] reload failed:", e); } return; },
	});
	// OMP never fires agent_settled (pi only).
	if (HARNESS === "omp") pi.on("agent_end", async (_e, ctx) => { await autoFollow(ctx, true); });
	else pi.on("agent_settled", async (_e, ctx) => { await autoFollow(ctx, true); });

	pi.on("session_start", async (e, ctx) => {
		if (!config.accounts.length || IS_SPECIALIST) return;
		const problems = await refreshAll();
		registerModels(pi);
		registerDelegate(pi);
		syncDelegateActive(pi, ctx.model);
		const added = ensureCompactionOverrides();
		if (added.length && ctx.hasUI) ctx.ui.notify(`RMM: set compaction thresholds in settings.json - ${added.join(", ")}. Applies from the next ${HARNESS} start.`, "info");
		// Come back on the group used last time. Only for a session that starts fresh
		// (pi startup, /new) - a resumed or forked session restores its own model, and
		// switching a chat that came up on a non-RMM model would override the user's choice.
		// Also when pi came up on *another* group's model (pi picks the first registered rmm/* model,
		// i.e. "coding", when it has no saved default) - that is what kept landing on coding.
		// An explicit --model/--provider on the command line wins.
		const explicitModel = process.argv.some((a) => a === "--model" || a === "-m" || a === "--provider" || a.startsWith("--model=") || a.startsWith("--provider="));
		const curId = (ctx.model as any)?.provider === PROVIDER ? String((ctx.model as any).id) : undefined;
		let lastId = config.last_group;
		if (lastId && !groups.has(parseModelId(lastId).slug)) {
			// the saved group was retired: move to the newest coding-auto, if that is what it was
			const nxt = newestAutoSlug(parseModelId(lastId).slug, autoSlugs());
			lastId = nxt;
		}
		if ((e.reason === "startup" || e.reason === "new") && !explicitModel && lastId && curId !== lastId && groups.has(parseModelId(lastId).slug)) {
			// a removed agent falls back to its group lead
			const model = ctx.modelRegistry.find(PROVIDER, lastId) || ctx.modelRegistry.find(PROVIDER, parseModelId(lastId).slug);
			if (model) {
				followSwitching = true; // restoring the last group is not a hand pick
				let ok = false;
				try { ok = await pi.setModel(model); } finally { followSwitching = false; }
				if (ok) currentSlug = parseModelId(lastId).slug;
				if (ok && ctx.hasUI) ctx.ui.notify(`RMM: back on ${lastId} (your last group/agent). Use /rmm-status or /group to change.`, "info");
			}
		}
		await autoFollow(ctx, false);
		if (pendingNotes.length && ctx.hasUI) {
			ctx.ui.notify(pendingNotes.join("\n"), "info");
			pendingNotes = [];
		}
		if (problems.length && ctx.hasUI) ctx.ui.notify(`RMM relay: ${problems.join("; ")}`, "warning");
		// Offer an update - once per start, never in print/non-interactive mode, and after the
		// startup settles (not awaited, so a slow relay or an unanswered prompt blocks nothing).
		if (ctx.hasUI && !offeredUpdate && process.env.PI_RMM_RELAY_NO_AUTOUPDATE !== "1") {
			offeredUpdate = true;
			setTimeout(async () => {
				try {
					const served = await servedClientVersion(config.url);
					if (!served || !isNewer(served, CLIENT_VERSION)) return;
					const yes = await ctx.ui.confirm(
						`RMM relay update: v${CLIENT_VERSION} -> v${served}`,
						`Install it now? Your sign-in is kept. Type /reload afterwards (or restart ${HARNESS}) to use it.`,
					);
					if (!yes) { ctx.ui.notify("Skipped. Run /rmm-update whenever you like.", "info"); return; }
					const v = await installUpdate(config.url, served);
					ctx.ui.notify(`rmm-relay v${v} installed. Type /reload (or restart ${HARNESS}) to start using it.`, "info");
				} catch (e: any) {
					try { ctx.ui.notify(`RMM relay update failed: ${e?.message || e}. /rmm-status shows the manual command.`, "warning"); } catch { /* ui gone */ }
				}
			}, 1500);
		}
	});

	pi.registerCommand("rmm-update", {
		description: "Update the RMM relay extension to the version the relay serves, then reload",
		handler: async (_args, ctx) => {
			let served = "";
			try { served = await servedClientVersion(config.url); }
			catch (e: any) { return ctx.ui.notify(`Could not reach the relay: ${e?.message || e}`, "error"); }
			if (!served || !isNewer(served, CLIENT_VERSION)) return ctx.ui.notify(`rmm-relay v${CLIENT_VERSION} is up to date.`, "info");
			try {
				const v = await installUpdate(config.url, served);
				const rl = (ctx as any).reload; // OMP has no ctx.reload
				ctx.ui.notify(`rmm-relay v${v} installed${typeof rl === "function" ? " - reloading" : ""}.`, "info");
				if (typeof rl === "function") { await rl.call(ctx); } else { ctx.ui.notify("Restart " + HARNESS + " to start using it.", "info"); }
			} catch (e: any) {
				ctx.ui.notify(`Update failed: ${e?.message || e}`, "error");
			}
		},
	});

	pi.registerCommand("rmm-login", {
		description: "Sign in to the RMM pi relay: your RMM username + a relay key (Settings > AI > pi Relay Keys). /rmm-login <url> to use another relay.",
		handler: async (args, ctx) => {
			// The relay URL is only asked for when given as an argument; otherwise the saved one
			// (or the BlueCloud default) is used - it is the same for everyone.
			syncAccountsFromDisk();   // start from the accounts on disk, not the startup copy
			const url = String(args || "").trim() || config.url || DEFAULT_URL;
			// input()'s second argument is only a placeholder: Enter on an empty box keeps the saved name.
			const saved = config.accounts[0]?.username || "";
			const username = ((await ctx.ui.input("RMM username or email (your RMM login)", saved)) ?? "").trim() || saved;
			const key = (await ctx.ui.input("Relay key (pirk_…) from Settings > AI > pi Relay Keys", ""))?.trim();
			if (!username || !key) return ctx.ui.notify("Cancelled.", "info");
			const a = { username, key };
			let who: Whoami;
			try { who = await fetchWhoami(url.replace(/\/+$/, ""), a); }
			catch (e: any) { return ctx.ui.notify(`Sign-in failed: ${e?.message || e}`, "error"); }
			config.url = url.replace(/\/+$/, "");
			// One account per key: a new key replaces an older one that reached the same groups.
			const newSlugs = new Set(who.groups.map((g) => g.slug));
			config.accounts = config.accounts.filter((x) => {
				if (x.key === key) return false;
				const owned = Object.entries(config.cache || {}).filter(([, c]) => x.key.includes(`_${c.key?.key_id}_`)).map(([s]) => s);
				return !owned.some((s) => newSlugs.has(s));
			});
			for (const s of newSlugs) delete config.cache?.[s];
			config.accounts = [...config.accounts, a];
			applyWhoami(a, who);
			saveConfig(config);
			registerModels(pi);
			registerDelegate(pi);
			const list = who.groups.map((g) => g.slug).join(", ");
			ctx.ui.notify(`Signed in as ${who.user.username} - ${who.groups.length} group(s): ${list}. Use /group <slug>.`, "info");
		},
	});

	pi.registerCommand("rmm-logout", {
		description: "Forget the relay key for a group (or all): /rmm-logout [group]",
		handler: async (args, ctx) => {
			syncAccountsFromDisk();
			const slug = String(args || "").trim();
			if (slug) {
				const a = groups.get(slug);
				groups.delete(slug);
				delete config.cache?.[slug];
				// drop the account only if no other group of ours shares it
				const stillUsed = [...groups.values()].some((x) => x.account === a?.account);
				if (a && !stillUsed) config.accounts = config.accounts.filter((x) => x !== a.account);
			} else {
				groups.clear();
				config.cache = {};
				config.accounts = [];
			}
			saveConfig(config);
			registerModels(pi);
			registerDelegate(pi);
			ctx.ui.notify(slug ? `Signed out of ${slug}.` : "Signed out of all RMM groups.", "info");
		},
	});

	pi.registerCommand("group", {
		description: "Run this chat on an RMM agent group's orchestrator: /group <slug>",
		getArgumentCompletions: (prefix: string) => {
			const items = [...groups.keys()].filter((s) => s.startsWith(prefix)).map((s) => ({ value: s, label: s }));
			return items.length ? items : null;
		},
		handler: async (args, ctx) => {
			const slug = String(args || "").trim() || (groups.size === 1 ? [...groups.keys()][0] : "");
			if (!slug || !groups.has(slug)) {
				const cur = (ctx.model as any)?.provider === PROVIDER ? parseModelId((ctx.model as any).id).slug : "";
				const rows = [...groups].map(([s, a]) => `${s === cur ? "*" : " "} ${s.padEnd(18)} lead ${roleOf(a, "orchestrator")?.display_name || "?"}; compacts on ${roleOf(a, "summarizer")?.display_name || `(no summarizer: ${HARNESS} default)`}`);
				return ctx.ui.notify(rows.length ? `Usage: /group <slug>\n${rows.join("\n")}` : "Run /rmm-login first.", "warning");
			}
			const model = ctx.modelRegistry.find(PROVIDER, slug);
			if (!model) return ctx.ui.notify(`Model rmm/${slug} is not registered - try /rmm-status.`, "error");
			const ok = await pi.setModel(model);
			if (ok) pinnedGroup = pinAfterPick(slug, autoSlugs()); // a hand pick: stop following until restart (no notice)
			const a = groups.get(slug)!;
			const orch = roleOf(a, "orchestrator");
			currentSlug = slug;
			if (ok) rememberGroup(slug); // also carried by model_select, but be explicit
			const sum = roleOf(a, "summarizer");
			const added = ok ? ensureCompactionOverrides() : [];
			ctx.ui.notify(ok
				? `Now on RMM ${a.group.name}: ${orch?.display_name || "orchestrator"}. Specialists via delegate; /compact and auto-compaction run on ${sum?.display_name || `${HARNESS}'s default (this group has no summarizer)`}.` +
				  (added.length ? `\nCompaction threshold saved for ${added.join(", ")} - applies from the next ${HARNESS} start.` : "")
				: "Could not switch model.", ok ? "info" : "error");
		},
	});

	pi.registerCommand("rmm-status", {
		description: "Show RMM relay sign-in, groups, specialists and spend",
		handler: async (_args, ctx) => {
			const problems = config.accounts.length ? await refreshAll() : [];
			registerModels(pi);
			registerDelegate(pi);
			const lines = [`relay: ${config.url}   client ${CLIENT_VERSION} / protocol ${PROTOCOL}   config: ${CONFIG_PATH}   harness: ${HARNESS}`];
			const cap = (v: number | null) => (v == null ? "no cap" : `$${v}`);
			for (const [slug, a] of groups) {
				const k = a.key;
				lines.push(`${a.group.name} (${slug}) as ${a.user.username}  key ${k.key_id}${k.label ? ` "${k.label}"` : ""}`);
				lines.push(`   spend: $${k.spend.today_usd.toFixed(2)} today / ${cap(k.daily_budget_usd)}, $${k.spend.month_usd.toFixed(2)} this month / ${cap(k.monthly_budget_usd)}${k.expires_at ? `, expires ${k.expires_at.slice(0, 10)}` : ""}`);
				for (const r of a.group.roles) lines.push(`   ${r.role.padEnd(12)} ${r.display_name} (${r.provider}/${r.model_id}, ${r.thinking_level})${r.model ? "" : "  [not runnable on server]"}`);
			}
			if (!groups.size) lines.push("Not signed in. Run /rmm-login.");
			for (const p of problems) lines.push(`problem: ${p}`);
			// A newer extension on the relay? Say so here - this is the one place a user looks when
			// something is wrong, and it turns "ask an admin" into a copy-paste command.
			try {
				const r = await fetch(`${config.url}/health`, { signal: AbortSignal.timeout(5000) });
				const h: any = await r.json();
				const served = String(h?.client_version || "");
				if (served && isNewer(served, CLIENT_VERSION)) {
					lines.push(`UPDATE AVAILABLE: the relay serves rmm-relay v${served}; this computer has v${CLIENT_VERSION}.`);
					lines.push("   Easiest: type /rmm-update (it installs and reloads). Or by hand:");
					lines.push(`   Mac / Linux:  curl -fsSL ${config.url}/client/install.sh | bash`);
					lines.push(`   Windows:      irm ${config.url}/client/install.ps1 | iex`);
					lines.push(`   Then restart ${HARNESS} - your sign-in is kept.`);
				}
			} catch { /* health is a nicety; never block status */ }
			ctx.ui.notify(lines.join("\n"), problems.length ? "warning" : "info");
		},
	});
}
