/**
 * /autodev — from a pi discussion to an unattended Claude loop and back.
 *
 * 1. `/autodev [visual] [notes]`: pi's model writes a brief for what was discussed.
 *    visual (inside herdr) shows each round's interactive Claude in a pane to the right.
 * 2. Once it is done and the brief validates, the runner (scripts/autodev.py) starts
 *    detached, so closing pi does not stop it; the footer follows its rounds.
 * 3. When the run ends — or the runner died — pi is handed the result and writes the
 *    closing summary. A pi that was closed meanwhile does this when the session reopens.
 *
 * `/autodev-stop` signals only a verified launch. Startup death may leave no result.
 * Requires Linux /proc, Python pidfd support, and the runner's --run-id contract.
 *
 * Install: pi install npm:pi-auto-dev (or pi -e <checkout>/pi/autodev.ts to try it).
 * The entry file has no relative runtime imports.
 */

import { randomUUID } from "node:crypto";
import { spawn, spawnSync } from "node:child_process";
import { closeSync, existsSync, mkdirSync, openSync, readFileSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

export const ENTRY = "autodev";
/** A brief pi's model failed to get right this often is handed back to the human. */
export const BRIEF_TRIES = 2;

export type ProcessRef = Readonly<{ pid: number; boot_id: string; start_ticks: string }>;
export type RunRef = Readonly<{ runId: string; process: ProcessRef }>;

/** Kept in the session as a custom entry, so it follows /tree and survives a restart. */
export type Pipeline =
	| { phase: "brief"; brief: string; runDir: string; tries: number; visual?: true }
	| { phase: "running"; brief: string; runDir: string; ref?: RunRef; visual?: true }
	| { phase: "done"; brief: string; runDir: string; status: string };

type Entry = { type: string; customType?: string; data?: unknown };

/** The pipeline on this branch: its latest autodev entry, or none. */
export function current(branch: readonly Entry[]): Pipeline | undefined {
	for (let i = branch.length - 1; i >= 0; i--) {
		const entry = branch[i];
		if (entry.type !== "custom" || entry.customType !== ENTRY) continue;
		const data = entry.data;
		if (!object(data) || typeof data.brief !== "string" || typeof data.runDir !== "string"
			|| (data.visual !== undefined && data.visual !== true)) return undefined;
		const visual = data.visual ? { visual: true as const } : {};
		if (data.phase === "brief" && Number.isSafeInteger(data.tries) && Number(data.tries) >= 0)
			return { phase: "brief", brief: data.brief, runDir: data.runDir, tries: Number(data.tries), ...visual };
		if (data.phase === "done" && typeof data.status === "string")
			return { phase: "done", brief: data.brief, runDir: data.runDir, status: data.status };
		if (data.phase === "running" && (data.ref === undefined || runRef(data.ref)))
			return { phase: "running", brief: data.brief, runDir: data.runDir, ref: data.ref, ...visual };
		return undefined;
	}
	return undefined;
}

/** Only a leading visual selects the mode; later occurrences belong to the notes. */
export function parseArgs(args: string): { visual: boolean; notes: string } {
	const words = args.trim().split(/\s+/).filter(Boolean);
	const visual = words[0] === "visual";
	return { visual, notes: (visual ? words.slice(1) : words).join(" ") };
}

/** Why visual mode cannot run here, if it cannot: the runner splits the pane pi runs in. */
export function visualProblem(env: NodeJS.ProcessEnv): string | undefined {
	return env.HERDR_ENV === "1" && env.HERDR_PANE_ID ? undefined : "/autodev visual needs pi running inside herdr (HERDR_PANE_ID unset)";
}

export function briefPrompt(path: string, example: string, ask: string): string {
	return [
		"Turn what we discussed into a short brief for an unattended Claude development loop.",
		`Write it to ${path}, following the template ${example}. Say what to achieve and how to prove it, not how to work: no step-by-step plan.`,
		"1. The ultimate goal, in one or two sentences.",
		"2. How to verify it is done: at least one pass/fail check (a test or a script) the loop can run itself, so it can iterate until it passes without a human stepping in.",
		"3. Background, in plain language a person can follow: the real use and what the user experiences, with the file paths, data or links that let the loop find its reference points. No jargon dumps or parameter lists.",
		"4. Boundaries: what must not be touched.",
		"Then exactly one ```json block with every field the template has. budget.rounds is the number of rounds (one PR each); each acceptance item must be checkable.",
		ask ? `The human added: ${ask}` : "",
		"If the goal, the pass/fail check or the GitHub issue the loop should log to is not clear from our discussion, do not write the file and do not guess: ask the human the specific questions, then stop.",
		"Write the file and stop; the extension starts the loop once you are done.",
	].filter(Boolean).join("\n");
}

export function fixPrompt(path: string, error: string): string {
	return `The brief at ${path} was rejected: ${error}\nFix the file and stop.`;
}

type Round = { n: number; did?: string | null; error?: string | null; pr?: string | null };
export type RunState = {
	status?: string;
	reason?: string | null;
	rounds?: Round[];
	cost?: number;
	needs_human?: string[];
	issue?: string | null;
};

function object(value: unknown): value is Record<string, unknown> {
	return typeof value === "object" && value !== null && !Array.isArray(value);
}

function processRef(value: unknown): value is ProcessRef {
	return object(value) && Number.isSafeInteger(value.pid) && Number(value.pid) > 0
		&& typeof value.boot_id === "string" && value.boot_id.length > 0
		&& typeof value.start_ticks === "string" && /^\d+$/.test(value.start_ticks);
}

function runRef(value: unknown): value is RunRef {
	return object(value) && typeof value.runId === "string"
		&& /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value.runId)
		&& processRef(value.process);
}

function sameProcess(a: ProcessRef, b: ProcessRef): boolean {
	return a.pid === b.pid && a.boot_id === b.boot_id && a.start_ticks === b.start_ticks;
}

export function readProcess(pid: number): ProcessRef {
	const stat = readFileSync(`/proc/${pid}/stat`, "utf8");
	const fields = stat.slice(stat.lastIndexOf(")") + 2).split(" ");
	const ref = { pid, boot_id: readFileSync("/proc/sys/kernel/random/boot_id", "utf8").trim(), start_ticks: fields[19] };
	if (!processRef(ref)) throw new Error("process start identity unavailable");
	return ref;
}

export function alive(expected: ProcessRef): boolean {
	try {
		const stat = readFileSync(`/proc/${expected.pid}/stat`, "utf8");
		return sameProcess(readProcess(expected.pid), expected)
			&& !["Z", "X"].includes(stat.slice(stat.lastIndexOf(")") + 2).split(" ")[0]);
	} catch (error) {
		return !["ENOENT", "ESRCH"].includes((error as NodeJS.ErrnoException).code ?? "");
	}
}

function readState(path: string, ref: RunRef): RunState | undefined {
	try {
		const data: unknown = JSON.parse(readFileSync(path, "utf8"));
		if (!object(data) || data.run_id !== ref.runId || !processRef(data.process)
			|| !sameProcess(data.process, ref.process) || typeof data.status !== "string") return undefined;
		if (data.cost !== undefined && (typeof data.cost !== "number" || !Number.isFinite(data.cost) || data.cost < 0)) return undefined;
		if (data.rounds !== undefined && (!Array.isArray(data.rounds) || !data.rounds.every(r =>
			object(r) && Number.isSafeInteger(r.n) && Number(r.n) > 0
			&& ["did", "error", "pr"].every(k => r[k] === undefined || r[k] === null || typeof r[k] === "string")))) return undefined;
		if (data.needs_human !== undefined && (!Array.isArray(data.needs_human) || !data.needs_human.every(x => typeof x === "string"))) return undefined;
		if (["reason", "issue"].some(k => data[k] !== undefined && data[k] !== null && typeof data[k] !== "string")) return undefined;
		return data as RunState;
	} catch {
		return undefined;
	}
}

/** Only this launch's result can settle it. Legacy entries have no signal authority. */
export function outcome(runDir: string, ref?: RunRef, isAlive = alive): RunState | undefined {
	if (!ref) return { status: "unverifiable", reason: "legacy run has no launch identity; inspect its run directory manually" };
	const result = () => {
		const value = readState(join(runDir, "result.json"), ref);
		return value && ["done", "failed", "interrupted"].includes(value.status ?? "") ? value : undefined;
	};
	const ended = result();
	if (ended) return ended;
	if (isAlive(ref.process)) return undefined;
	const late = result();
	if (late) return late;
	return { ...readState(join(runDir, "state.json"), ref), status: "crashed", reason: `the runner exited without a matching result (see ${join(runDir, "runner.log")})` };
}

/**
 * Whether runDir's run can be followed on this branch, judged only by the launch identity its
 * state.json recorded: a run started outside this session (a manual retry) still gets summed up.
 * A run already summed up here, or a branch busy with another loop, is refused.
 */
export function adoption(runDir: string, branch: readonly Entry[], isAlive = alive): { pipeline: Pipeline; note: string } | { error: string } {
	const dir = resolve(runDir);
	const now = current(branch);
	if (now?.phase === "brief") return { error: `A loop is being briefed on this branch (${now.runDir}); finish or /autodev-stop it first` };
	if (now?.phase === "running") return { error: `A loop is already followed on this branch (${now.runDir}); /autodev-stop ends it` };
	if (branch.some(e => e.type === "custom" && e.customType === ENTRY && object(e.data) && e.data.phase === "done" && e.data.runDir === dir))
		return { error: `${dir} was already reported on this branch` };
	let state: unknown;
	try {
		state = JSON.parse(readFileSync(join(dir, "state.json"), "utf8"));
	} catch {
		return { error: `${dir} has no readable state.json, so the run cannot be verified` };
	}
	if (!object(state) || typeof state.brief !== "string") return { error: `${join(dir, "state.json")} records no brief` };
	const ref = { runId: state.run_id, process: state.process };
	if (!runRef(ref)) return { error: `${join(dir, "state.json")} has no launch identity, so the run cannot be verified` };
	const pipeline: Pipeline = { phase: "running", brief: state.brief, runDir: dir, ref, ...(object(state.visual) ? { visual: true as const } : {}) };
	if (existsSync(join(dir, "result.json"))) {
		let result: unknown;
		try {
			result = JSON.parse(readFileSync(join(dir, "result.json"), "utf8"));
		} catch {
			return { error: `${join(dir, "result.json")} is unreadable; inspect the run directory` };
		}
		if (!object(result) || result.run_id !== ref.runId || !processRef(result.process) || !sameProcess(result.process, ref.process))
			return { error: `${join(dir, "result.json")} belongs to another launch than state.json; inspect the run directory` };
		if (typeof result.status === "string" && ["done", "failed", "interrupted"].includes(result.status))
			return { pipeline, note: `${dir} has ended (${result.status}); summing it up` };
	}
	if (isAlive(ref.process)) return { pipeline, note: `${dir} is running; following it` };
	return { pipeline, note: `${dir} stopped without a result; summing up what it recorded` };
}

export function progress(runDir: string, ref?: RunRef): string {
	const state = ref ? readState(join(runDir, "state.json"), ref) : undefined;
	if (!state) return "◌ autodev starting…";
	const rounds = state.rounds ?? [];
	const cost = state.cost ? ` · $${state.cost.toFixed(2)}` : "";
	return `◌ autodev · ${rounds.length} round${rounds.length === 1 ? "" : "s"} done${cost}`;
}

export function summaryPrompt(runDir: string, result: RunState): string {
	const rounds = (result.rounds ?? [])
		.map(r => `- round ${r.n}: ${r.error ? `failed (${r.error})` : r.did ?? ""}${r.pr ? ` ${r.pr}` : ""}`)
		.join("\n");
	const human = (result.needs_human ?? []).map(x => `- ${x}`).join("\n");
	return [
		result.status === "unverifiable"
			? `The stored Claude loop cannot be verified. Do not claim it stopped. ${result.reason}.`
			: `The unattended Claude loop has ended: ${result.status} — ${(result.reason ?? "no reason recorded").replace(/\.$/, "")}.`,
		`Run directory: ${runDir} (result.json, state.json, runner.log).`,
		result.issue ? `Its per-round log is on ${result.issue}; read it with gh issue view --comments.` : "",
		rounds ? `Rounds:\n${rounds}` : "No round finished.",
		human ? `Decisions it left for a human:\n${human}` : "",
		"",
		"Write the closing summary for me: what changed (each PR), how it was verified, risks,",
		"and a list headed 'Needs your decision'. Check PR state with gh before you report it.",
		"Do not merge PRs, close the issue, or delete branches or worktrees; list the worktrees I can remove.",
		result.status === "unverifiable" ? "" : acceptancePrompt(runDir),
	].filter(line => line !== "").join("\n");
}

/** Screenshot/video acceptance, standing in for a human's for now. */
export function acceptancePrompt(runDir: string): string {
	const dir = join(runDir, "acceptance");
	return [
		"",
		"Before the summary, do the screenshot/video acceptance; for now it stands in for my own:",
		"run the product these PRs changed, from their worktrees, in a tmux session you create (never the main pane or another session's).",
		`Show each acceptance item as its own scene and capture it into ${dir}/: a screenshot (\`tmux capture-pane -p -e\` saved as .ansi, or a .png)`,
		"or a recording (`script` .typescript, asciinema .cast, .mp4). Logs, test output and your own summary are not captures.",
		`Write ${join(dir, "scenes.md")}: each capture, the acceptance item it shows, whether its data is synthetic or real, and what you could not verify.`,
		`Record the verdict: python3 -I ${RUNNER} accept ${runDir} --source recording --verdict pass|reject|defer`,
		"--said '<what you checked>' --version '<the PR head commits>' --scope '<what the captures cover>' --evidence <each file>.",
		"Pass only when every scene shows its item working; otherwise reject or defer and say why. A recording pass is not my approval.",
		"List every evidence path in your answer, then kill only the tmux session you created.",
	].join("\n");
}

/** The package folder: AUTODEV_DIR when set, else the one this file sits in (found through symlinks). */
function modDir(): string {
	if (process.env.AUTODEV_DIR) return process.env.AUTODEV_DIR;
	try {
		return join(dirname(realpathSync(fileURLToPath(import.meta.url))), "..");
	} catch {
		return join(dirname(fileURLToPath(import.meta.url)), "..");
	}
}

const RUNNER = join(modDir(), "scripts", "autodev.py");
const EXAMPLE = join(modDir(), "brief.example.md");
const HOME = process.env.AUTODEV_HOME ?? join(homedir(), ".cache", "autodev");
const POLL_MS = 5000;

function validate(brief: string): string | undefined {
	const run = spawnSync("python3", ["-I", RUNNER, "validate", brief], { encoding: "utf8", timeout: 15_000 });
	return run.status === 0 ? undefined : (run.stderr || run.stdout || "validation failed").trim().split("\n").pop();
}

function start(brief: string, runDir: string, visual: boolean): Promise<RunRef> {
	mkdirSync(runDir, { recursive: true });
	const log = openSync(join(runDir, "runner.log"), "a");
	const runId = randomUUID();
	try {
		const args = ["-I", RUNNER, "run", brief, "--run-dir", runDir, "--run-id", runId, ...(visual ? ["--visual"] : [])];
		const child = spawn("python3", args, {
			detached: true,
			stdio: ["ignore", log, log],
		});
		return new Promise((resolve, reject) => {
			child.once("error", reject);
			child.once("spawn", () => {
				child.unref();
				try {
					if (!child.pid) throw new Error("runner has no PID");
					resolve({ runId, process: readProcess(child.pid) });
				} catch (error) {
					reject(error);
				}
			});
		});
	} finally {
		closeSync(log);
	}
}

const STOP = `
import json, os, signal, sys
try:
    ref, runner, brief, directory, visual = json.loads(sys.argv[1]), *sys.argv[2:]
    process = ref["process"]
    fd = os.pidfd_open(process["pid"])
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            boot = f.read().strip()
        with open(f"/proc/{process['pid']}/stat") as f:
            stat = f.read()
        ticks = stat[stat.rfind(")") + 2:].split()[19]
        with open(f"/proc/{process['pid']}/cmdline", "rb") as f:
            argv = f.read().decode().rstrip("\\0").split("\\0")
        expected = ["-I", runner, "run", brief, "--run-dir", directory, "--run-id", ref["runId"]]
        expected += ["--visual"] if visual == "1" else []
        if boot != process["boot_id"] or ticks != process["start_ticks"] or argv[1:] != expected:
            raise RuntimeError("refusing stop: runner identity or argv does not match this launch")
        if os.path.realpath(os.readlink(f"/proc/{process['pid']}/exe")) != os.path.realpath(sys.executable):
            raise RuntimeError("refusing stop: process is not this Python runner")
        signal.pidfd_send_signal(fd, signal.SIGTERM)
    finally:
        os.close(fd)
except Exception as error:
    print(f"Stop refused: {type(error).__name__}: {error}", file=sys.stderr)
    sys.exit(1)
`;

export function requestStop(brief: string, runDir: string, ref?: RunRef, visual = false): string | undefined {
	if (!ref) return "Stop refused: legacy run has no verifiable launch identity";
	const stopped = spawnSync("python3", ["-I", "-c", STOP, JSON.stringify(ref), RUNNER, brief, runDir, visual ? "1" : "0"], {
		encoding: "utf8", timeout: 5000, maxBuffer: 8192,
	});
	return stopped.status === 0 ? undefined : (stopped.error?.message || stopped.stderr || "Stop refused: identity check failed").trim();
}

export default function autodev(pi: ExtensionAPI) {
	let timer: ReturnType<typeof setInterval> | undefined;
	const stopPolling = () => {
		if (timer) clearInterval(timer);
		timer = undefined;
	};

	const record = (next: Pipeline) => pi.appendEntry(ENTRY, next);
	const pipeline = (ctx: ExtensionContext) => current(ctx.sessionManager.getBranch());

	const follow = (ctx: ExtensionContext) => {
		stopPolling();
		const check = () => {
			const now = pipeline(ctx);
			if (now?.phase !== "running") {
				stopPolling();
				ctx.ui.setStatus(ENTRY, undefined);
				return;
			}
			const ended = outcome(now.runDir, now.ref);
			if (!ended) {
				ctx.ui.setStatus(ENTRY, progress(now.runDir, now.ref));
				return;
			}
			stopPolling();
			ctx.ui.setStatus(ENTRY, undefined);
			record({ phase: "done", brief: now.brief, runDir: now.runDir, status: ended.status ?? "unknown" });
			pi.sendUserMessage(summaryPrompt(now.runDir, ended), { deliverAs: "followUp" });
		};
		check();
		if (pipeline(ctx)?.phase === "running") timer = setInterval(check, POLL_MS);
	};

	pi.registerCommand("autodev", {
		description: "Write a brief for this discussion and hand it to an unattended Claude loop (visual: watch it in a herdr pane); pi sums up when it ends",
		getArgumentCompletions: (prefix) =>
			[{ value: "visual", label: "visual", description: "Watch each Claude round in a herdr pane" }]
				.filter(item => item.value.startsWith(prefix)),
		handler: async (args, ctx) => {
			const now = pipeline(ctx);
			if (now?.phase === "running") {
				ctx.ui.notify(`A loop is already running (${now.runDir}); /autodev-stop ends it`, "warning");
				return;
			}
			const { visual, notes } = parseArgs(args);
			const unfit = visual ? visualProblem(process.env) : undefined;
			if (unfit) {
				ctx.ui.notify(unfit, "error");
				return;
			}
			const id = randomUUID();
			const brief = join(HOME, "briefs", `${id}.md`);
			mkdirSync(dirname(brief), { recursive: true });
			// After idle: a turn still streaming would end, see no brief and cancel this one.
			await ctx.waitForIdle();
			record({ phase: "brief", brief, runDir: join(HOME, "runs", id), tries: 0, ...(visual ? { visual: true } : {}) });
			pi.sendUserMessage(briefPrompt(brief, EXAMPLE, notes));
		},
	});

	pi.registerCommand("autodev-follow", {
		description: "Follow an existing autodev run by its run directory, verified by its recorded launch identity; pi sums up when it ends",
		handler: async (args, ctx) => {
			const runDir = args.trim().replace(/^~(?=\/|$)/, homedir());
			if (!runDir) {
				ctx.ui.notify("Usage: /autodev-follow <run directory>", "warning");
				return;
			}
			await ctx.waitForIdle();
			const taken = adoption(runDir, ctx.sessionManager.getBranch());
			if ("error" in taken) {
				ctx.ui.notify(taken.error, "error");
				return;
			}
			record(taken.pipeline);
			ctx.ui.notify(taken.note, "info");
			follow(ctx);
		},
	});

	pi.registerCommand("autodev-stop", {
		description: "End the running autodev loop; pi still gets its result",
		handler: async (_args, ctx) => {
			const now = pipeline(ctx);
			if (now?.phase === "brief") {
				record({ phase: "done", brief: now.brief, runDir: now.runDir, status: "cancelled" });
				ctx.ui.notify("Cancelled before the loop started", "info");
				return;
			}
			if (now?.phase !== "running") {
				ctx.ui.notify("No autodev loop is running on this branch", "info");
				return;
			}
			const error = requestStop(now.brief, now.runDir, now.ref, now.visual);
			ctx.ui.notify(error ?? "Stopping the loop after it cleans up; the summary follows", error ? "error" : "info");
		},
	});

	// Not agent_end: that fires for every attempt, and a failed one is followed by pi's auto-retry.
	pi.on("agent_settled", async (event, ctx) => {
		const now = pipeline(ctx);
		if (now?.phase !== "brief") return;
		if (event.aborted) {
			record({ phase: "done", brief: now.brief, runDir: now.runDir, status: "cancelled" });
			ctx.ui.notify("Brief interrupted, so no loop started; /autodev again when ready", "info");
			return;
		}
		if (!existsSync(now.brief)) {
			record({ phase: "done", brief: now.brief, runDir: now.runDir, status: "no brief" });
			ctx.ui.notify("No brief was written, so no loop started; /autodev again once it is clear", "warning");
			return;
		}
		const error = validate(now.brief);
		if (error && now.tries + 1 < BRIEF_TRIES) {
			record({ ...now, tries: now.tries + 1 });
			pi.sendUserMessage(fixPrompt(now.brief, error), { deliverAs: "followUp" });
			return;
		}
		if (error) {
			record({ phase: "done", brief: now.brief, runDir: now.runDir, status: "bad brief" });
			ctx.ui.notify(`The brief is still invalid (${error}); fix ${now.brief} and /autodev again`, "error");
			return;
		}
		let ref: RunRef;
		try {
			ref = await start(now.brief, now.runDir, now.visual === true);
		} catch (error) {
			record({ phase: "done", brief: now.brief, runDir: now.runDir, status: "launch failed" });
			ctx.ui.notify(`Runner launch identity unavailable; inspect ${now.runDir}: ${error}`, "error");
			return;
		}
		record({ phase: "running", brief: now.brief, runDir: now.runDir, ref, ...(now.visual ? { visual: true } : {}) });
		ctx.ui.notify(`Claude loop started; it logs to ${join(now.runDir, "runner.log")}`, "info");
		follow(ctx);
	});

	pi.on("session_start", (_event, ctx) => follow(ctx));
	// /tree onto a branch with a running pipeline (or back to it) restarts the polling.
	pi.on("session_tree", (_event, ctx) => follow(ctx));
	pi.on("session_shutdown", () => stopPolling());
}
