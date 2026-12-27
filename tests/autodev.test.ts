// npm run test:pi
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import autodev, { ENTRY, acceptancePrompt, adoption, briefPrompt, current, outcome, parseArgs, progress, summaryPrompt, visualProblem } from "../pi/autodev.ts";

const dir = () => mkdtempSync(join(tmpdir(), "autodev-"));
const write = (d: string, name: string, data: unknown) => writeFileSync(join(d, name), JSON.stringify(data));
const ref = { runId: "ca31eb98-362b-480e-bce8-73e659904046", process: { pid: 42, boot_id: "boot", start_ticks: "123" } };
const state = { run_id: ref.runId, process: ref.process, status: "running", rounds: [{ n: 1, did: "x" }], cost: 3.456 };

test("the pipeline is the latest valid autodev entry on the branch", () => {
	const a = { phase: "brief", brief: "b", runDir: "r", tries: 0 };
	const b = { phase: "running", brief: "b", runDir: "r", ref };
	assert.deepEqual(current([
		{ type: "custom", customType: ENTRY, data: a },
		{ type: "message" },
		{ type: "custom", customType: ENTRY, data: b },
	]), b);
	assert.equal(current([{ type: "custom", customType: ENTRY, data: { ...b, ref: { ...ref, process: { ...ref.process, pid: -1 } } } }]), undefined);
	assert.equal(current([{ type: "message" }]), undefined);
	const v = { ...b, visual: true };
	assert.deepEqual(current([{ type: "custom", customType: ENTRY, data: v }]), v);
	assert.equal(current([{ type: "custom", customType: ENTRY, data: { ...b, visual: "yes" } }]), undefined);
});

test("the brief prompt asks for the goal and a runnable pass/fail check first, then background, not steps", () => {
	const prompt = briefPrompt("/b.md", "/example.md", "");
	const goal = prompt.indexOf("ultimate goal"), check = prompt.indexOf("pass/fail"), background = prompt.indexOf("Background");
	assert.ok(goal >= 0 && check > goal && background > check, prompt);
	assert.match(prompt, /run (it )?(itself|on its own)/);
	assert.match(prompt, /not .*steps|no step-by-step/i);
	assert.match(prompt, /plain language/);
	assert.match(prompt, /file paths|links/);
});

test("an unclear request gets questions for the human, never an invented brief", () => {
	const prompt = briefPrompt("/b.md", "/example.md", "fix the footer");
	assert.match(prompt, /ask the human/i);
	assert.match(prompt, /goal, the pass\/fail check or the GitHub issue/);
	assert.match(prompt, /do not write the file/);
	assert.match(prompt, /The human added: fix the footer/);
});

test("visual is an optional leading subcommand and needs herdr", () => {
	assert.deepEqual(parseArgs("  visual  fix the  footer  "), { visual: true, notes: "fix the footer" });
	assert.deepEqual(parseArgs("visual"), { visual: true, notes: "" });
	assert.deepEqual(parseArgs("  "), { visual: false, notes: "" });
	assert.deepEqual(parseArgs("fix the visual footer"), { visual: false, notes: "fix the visual footer" });
	assert.deepEqual(parseArgs("visualize the footer"), { visual: false, notes: "visualize the footer" });
	assert.deepEqual(parseArgs("visual visual footer"), { visual: true, notes: "visual footer" });
	assert.deepEqual(parseArgs("fix --visualize"), { visual: false, notes: "fix --visualize" });
	assert.equal(visualProblem({ HERDR_ENV: "1", HERDR_PANE_ID: "w1:p2" }), undefined);
	assert.match(visualProblem({ HERDR_ENV: "1" }) ?? "", /inside herdr/);
	assert.match(visualProblem({ HERDR_PANE_ID: "w1:p2" }) ?? "", /inside herdr/);
});

test("autodev offers visual argument completion without replacing notes", async () => {
	const commands = new Map<string, Parameters<ExtensionAPI["registerCommand"]>[1]>();
	autodev({
		registerCommand: (name: string, command: Parameters<ExtensionAPI["registerCommand"]>[1]) => commands.set(name, command),
		on: () => {},
	} as unknown as ExtensionAPI);
	const complete = commands.get("autodev")?.getArgumentCompletions;
	assert.ok(complete);
	for (const prefix of ["", "v", "vis", "visual"]) {
		const items = await complete(prefix);
		assert.deepEqual(items?.map(item => item.value), ["visual"]);
		assert.equal(items?.[0].label, "visual");
	}
	for (const prefix of ["visual ", "visual fix", "fix", "--"]) {
		assert.equal((await complete(prefix))?.length ?? 0, 0);
	}
});

test("foreign results and state cannot replace the live launch identity", () => {
	const d = dir();
	write(d, "result.json", { ...state, status: "done", run_id: "old-run" });
	write(d, "state.json", { ...state, process: { ...ref.process, pid: 43 } });
	assert.equal(outcome(d, ref, p => p.pid === 42), undefined);
	write(d, "result.json", { ...state, status: "done", process: { ...ref.process, start_ticks: "122" } });
	assert.equal(outcome(d, ref, () => true), undefined);
	write(d, "result.json", state);
	assert.equal(outcome(d, ref, () => true), undefined);
	assert.equal(progress(d, ref), "◌ autodev starting…");
	write(d, "result.json", { ...state, status: "done" });
	assert.equal(outcome(d, ref, () => true)?.status, "done");
});

test("matching state survives a crash and a late matching result wins", () => {
	const d = dir();
	write(d, "state.json", state);
	const ended = outcome(d, ref, () => false);
	assert.equal(ended?.status, "crashed");
	assert.deepEqual(ended?.rounds, [{ n: 1, did: "x" }]);
	assert.equal(outcome(d, ref, () => {
		write(d, "result.json", { ...state, status: "interrupted" });
		return false;
	})?.status, "interrupted");
	assert.equal(outcome(dir(), undefined)?.status, "unverifiable");
});

test("malformed persisted data is ignored, valid progress and summaries remain readable", () => {
	const d = dir();
	write(d, "state.json", { ...state, cost: "free", rounds: [null] });
	write(d, "result.json", { ...state, status: "done", needs_human: {} });
	assert.equal(progress(d, ref), "◌ autodev starting…");
	assert.equal(outcome(d, ref, () => true), undefined);
	write(d, "state.json", state);
	assert.equal(progress(d, ref), "◌ autodev · 1 round done · $3.46");
	const text = summaryPrompt(d, {
		status: "done", reason: "claude: met.", issue: "o/r#3",
		rounds: [{ n: 1, did: "runner", pr: "https://x/pull/4" }, { n: 2, error: "timed out" }],
		needs_human: ["permissions"],
	});
	assert.match(text, /round 1: runner https:\/\/x\/pull\/4/);
	assert.match(text, /round 2: failed \(timed out\)/);
	assert.match(text, /- permissions/);
	assert.match(text, /Do not merge/);
	assert.match(summaryPrompt(d, { status: "unverifiable", reason: "legacy identity missing" }), /Do not claim it stopped/);
});

// Issue #12: a run started outside this session (a manual retry) still gets followed and summed up.
const launched = { ...state, brief: "/briefs/x.md", issue: "o/r#3" };
const entry = (data: unknown) => ({ type: "custom", customType: ENTRY, data });

test("a run is taken over only by its recorded launch identity", () => {
	const d = dir();
	write(d, "state.json", launched);
	const running = adoption(d, [], () => true);
	assert.ok("pipeline" in running, JSON.stringify(running));
	assert.deepEqual(running.pipeline, { phase: "running", brief: "/briefs/x.md", runDir: d, ref });
	assert.match(running.note, /is running/);
	write(d, "state.json", { ...launched, visual: { pane: "w1:p3" } });
	const visual = adoption(d, [], () => true);
	assert.ok("pipeline" in visual && visual.pipeline.phase === "running" && visual.pipeline.visual === true);

	const crashed = adoption(d, [], () => false);
	assert.ok("pipeline" in crashed);
	assert.match(crashed.note, /without a result/);
	write(d, "result.json", { ...launched, status: "done" });
	const ended = adoption(d, [], () => false);
	assert.ok("pipeline" in ended);
	assert.match(ended.note, /has ended \(done\)/);
});

test("runs whose identity cannot be verified are refused, not guessed", () => {
	const empty = dir();
	assert.match((adoption(empty, []) as { error: string }).error, /no readable state\.json/);
	for (const bad of [{ ...launched, process: undefined }, { ...launched, run_id: "not-a-uuid" },
		{ ...launched, process: { ...ref.process, start_ticks: "x" } }, { ...launched, brief: 7 }]) {
		const d = dir();
		write(d, "state.json", bad);
		assert.ok("error" in adoption(d, [], () => true), JSON.stringify(bad));
	}
	const foreign = dir();
	write(foreign, "state.json", launched);
	write(foreign, "result.json", { ...launched, status: "done", run_id: "11111111-2222-3333-4444-555555555555" });
	assert.match((adoption(foreign, [], () => false) as { error: string }).error, /another launch/);
	write(foreign, "result.json", { ...launched, status: "done", process: { ...ref.process, start_ticks: "9" } });
	assert.match((adoption(foreign, [], () => false) as { error: string }).error, /another launch/);
	writeFileSync(join(foreign, "result.json"), "{");
	assert.match((adoption(foreign, [], () => false) as { error: string }).error, /unreadable/);
});

test("a run is not followed twice or alongside another loop", () => {
	const d = dir();
	write(d, "state.json", launched);
	const other = { phase: "running", brief: "b", runDir: "/elsewhere", ref };
	assert.match((adoption(d, [entry(other)], () => true) as { error: string }).error, /already followed/);
	assert.match((adoption(d, [entry({ phase: "brief", brief: "b", runDir: "/r", tries: 0 })]) as { error: string }).error, /being briefed/);
	const reported = [entry({ phase: "running", brief: "b", runDir: d, ref }), entry({ phase: "done", brief: "b", runDir: d, status: "done" })];
	assert.match((adoption(d, reported, () => true) as { error: string }).error, /already reported/);
	const finishedOther = [entry({ phase: "done", brief: "b", runDir: "/elsewhere", status: "done" })];
	assert.ok("pipeline" in adoption(d, finishedOther, () => true));
});

test("/autodev-follow sums up an ended run once and refuses to report it again", async () => {
	const commands = new Map<string, Parameters<ExtensionAPI["registerCommand"]>[1]>();
	const branch: { type: string; customType?: string; data?: unknown }[] = [];
	const sent: string[] = [], notes: string[] = [];
	autodev({
		registerCommand: (name: string, command: Parameters<ExtensionAPI["registerCommand"]>[1]) => commands.set(name, command),
		on: () => {},
		appendEntry: (customType: string, data: unknown) => branch.push({ type: "custom", customType, data }),
		sendUserMessage: (text: string) => sent.push(text),
	} as unknown as ExtensionAPI);
	const ctx = {
		sessionManager: { getBranch: () => branch },
		ui: { notify: (text: string) => notes.push(text), setStatus: () => {} },
		waitForIdle: async () => {},
	};
	const follow = commands.get("autodev-follow")?.handler;
	assert.ok(follow);
	const d = dir();
	write(d, "state.json", launched);
	write(d, "result.json", { ...launched, status: "done", reason: "met" });
	await follow(`  ${d}  `, ctx as never);
	assert.equal(sent.length, 1);
	assert.match(sent[0]!, new RegExp(`ended: done — met\\.[\\s\\S]*Run directory: ${d}`));
	assert.match(sent[0]!, /o\/r#3/);
	assert.deepEqual(current(branch), { phase: "done", brief: "/briefs/x.md", runDir: d, status: "done" });
	await follow(d, ctx as never);
	assert.equal(sent.length, 1);
	assert.match(notes.at(-1)!, /already reported/);
	await follow("", ctx as never);
	assert.match(notes.at(-1)!, /Usage: \/autodev-follow/);
});

test("a followed run survives a pi restart and is summed up when it has ended", async () => {
	const d = dir();
	write(d, "state.json", launched);
	const taken = adoption(d, [], () => true);
	assert.ok("pipeline" in taken);
	const branch: { type: string; customType?: string; data?: unknown }[] = [entry(taken.pipeline)];
	write(d, "result.json", { ...launched, status: "failed", reason: "budget" });
	const handlers = new Map<string, (event: unknown, ctx: unknown) => unknown>();
	const sent: string[] = [];
	autodev({
		registerCommand: () => {},
		on: (event: string, handler: (event: unknown, ctx: unknown) => unknown) => handlers.set(event, handler),
		appendEntry: (customType: string, data: unknown) => branch.push({ type: "custom", customType, data }),
		sendUserMessage: (text: string) => sent.push(text),
	} as unknown as ExtensionAPI);
	await handlers.get("session_start")?.({}, { sessionManager: { getBranch: () => branch }, ui: { notify: () => {}, setStatus: () => {} } });
	assert.equal(sent.length, 1);
	assert.match(sent[0]!, /ended: failed — budget/);
	assert.equal(current(branch)?.phase, "done");
});

test("an ended loop is followed by screenshot/video acceptance, recorded apart from a human's", () => {
	const text = summaryPrompt("/runs/x", { status: "done", reason: "met" });
	assert.ok(text.includes(acceptancePrompt("/runs/x")));
	assert.match(text, /\/runs\/x\/acceptance\//);
	assert.match(text, /scenes\.md/);
	assert.match(text, /accept \/runs\/x --source recording --verdict pass\|reject\|defer/);
	assert.match(text, /autodev\.py accept/);
	assert.match(text, /not my approval/);
	assert.match(text, /never the main pane/);
	assert.match(text, /Logs, test output and your own summary are not captures/);
	assert.match(text, /kill only the tmux session you created/);
	assert.doesNotMatch(summaryPrompt("/runs/x", { status: "unverifiable", reason: "no identity" }), /--source recording/);
	for (const status of ["failed", "interrupted", "crashed"])
		assert.match(summaryPrompt("/runs/x", { status }), /--source recording/, status);
});

test("a real unrelated process survives stop even with its true PID and start identity", async () => {
	const { spawn } = await import("node:child_process");
	const { alive, readProcess, requestStop } = await import("../pi/autodev.ts");
	const victim = spawn("/bin/sleep", ["60"]);
	await new Promise<void>((resolve, reject) => { victim.once("spawn", resolve); victim.once("error", reject); });
	try {
		assert.equal(typeof victim.pid, "number");
		if (victim.pid === undefined) throw new Error("sleep did not start");
		const process = readProcess(victim.pid);
		assert.equal(alive(process), true);
		assert.equal(alive({ ...process, start_ticks: "0" }), false);
		const error = requestStop("unused", dir(), { ...ref, process });
		assert.match(error ?? "", /Stop refused: RuntimeError: refusing stop: runner identity or argv/);
		assert.equal(alive(process), true);
	} finally {
		victim.kill();
		await new Promise(resolve => victim.once("exit", resolve));
	}
});
