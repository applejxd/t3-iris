import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import Module from "node:module";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import {
  CANDIDATE_MAX_CHARS, CANDIDATE_SOURCE_MAX_CHARS, DEFAULT_IRIS_TEMPLATE, IRIS_MAX_CHARS, MAX_CANDIDATES,
  applyMemoryOperations, attachPersonalAgentRuntime, buildFrozenSnapshot, countChars, detectUntrustedTurn,
  evaluateMemoryGate, isDue, isMorningCatchupNeeded, listCandidates, listFollowups, proposeCandidate,
  readHeartbeatState, readIrisPersona, readMemory, readPreflightStatus, recordHeartbeatRun, resolveCandidate,
  resolveWorkspaceDir, updateFollowup, updateMemory,
} from "../.pi/extensions/personal-agent/core.mjs";

const root = fs.mkdtempSync(path.join(os.tmpdir(), "personal-agent-"));
const workspace = path.join(root, "workspace");
const local = (time, date = 12) => new Date(2026, 11, date, ...time.split(":").map(Number));
const put = (file, text) => {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, text, "utf8");
};

function gateFixture() {
  const user = path.join(workspace, "memory", "USER.md");
  const iris = path.join(workspace, "IRIS.md");
  put(user, "<!-- ENTRIES -->\n");
  put(iris, "<!-- CONTENT -->\nIris\n");
  const alias = path.join(root, "user-alias.md");
  const irisAlias = path.join(root, "iris-alias.md");
  const dirAlias = path.join(root, "alternate-memory");
  fs.symlinkSync(path.dirname(user), dirAlias, "junction");
  let fileAlias = alias;
  let irisLink = irisAlias;
  try {
    fs.symlinkSync(user, alias, "file");
    fs.symlinkSync(iris, irisAlias, "file");
  } catch (error) {
    if (process.platform !== "win32" || !["EPERM", "EACCES"].includes(error.code)) throw error;
    fileAlias = path.join(dirAlias, "USER.md");
    irisLink = iris;
  }
  const paths = [
    { input: "notes/other.md", isCoreMemory: false },
    { input: "workspace/ops/heartbeat-state.json", isCoreMemory: false },
    { input: "workspace/routines/morning.md", isCoreMemory: false },
    { input: ".pi/extensions/personal-agent/core.mjs", isCoreMemory: false },
    { input: iris, isCoreMemory: true },
    { input: "@workspace/iris.md", isCoreMemory: true },
    { input: pathToFileURL(iris).href, isCoreMemory: true },
    { input: irisLink, isCoreMemory: true },
    { input: user, isCoreMemory: true },
    { input: "workspace/ops/../memory/USER.md", isCoreMemory: true },
    { input: fileAlias, isCoreMemory: true },
    { input: "workspace/memory/candidates.md", isCoreMemory: false },
    { input: "workspace/ops/followups.md", isCoreMemory: false },
    { input: "@workspace/memory/user.md", isCoreMemory: true },
    { input: pathToFileURL(user).href, isCoreMemory: true },
    { input: path.join(dirAlias, "MEMORY.md"), isCoreMemory: true },
  ];
  const actions = [
    "status", "apply", "propose", "list_candidates", "promote_candidate", "dismiss_candidate", "promote", "dismiss",
    "list", "add", "complete", "cancel", "reschedule", "record_run", "read", "respond", "edit", undefined,
  ];
  const tools = [
    "personal_memory", "personal_followup", "personal_heartbeat",
    "write", "edit", "bash", "powershell", "bg_run", "read", "grep",
    "mcp__t3-code__t3_thread_list", "mcp__t3-code__t3_thread_organize", "mcp__t3-code__t3_thread_send",
    "mcp__t3-code__t3_pending_request", "mcp__t3-code__t3_queue", "mcp__m365__send_mail",
  ];
  const shellTools = new Set(["bash", "powershell", "bg_run"]);
  return [false, true].flatMap((untrusted) => tools.flatMap((toolName) => actions.flatMap((action) => paths.map((fixture) => ({
    ...fixture,
    input: {
      untrusted,
      toolName,
      action,
      targetPath: shellTools.has(toolName) ? `inspect ${fixture.input}` : fixture.input,
      workspaceDir: workspace,
    },
  })))));
}

// Independent specification oracle: default-deny allowlist on untrusted turns; core-memory write protection on trusted turns.
function gateOracle({ input: { untrusted, toolName, action }, isCoreMemory }) {
  if (untrusted) {
    if (toolName === "personal_memory") return action === "status" || action === "propose";
    if (toolName === "personal_followup") return action === "list";
    if (toolName === "personal_heartbeat") return action === "status";
    if (toolName === "mcp__t3-code__t3_pending_request") return action === "list" || action === "read";
    if (toolName === "mcp__t3-code__t3_queue") return action === "list" || action === "read";
    return toolName === "read" || toolName === "grep" || toolName === "mcp__t3-code__t3_thread_list";
  }
  if (toolName === "write" || toolName === "edit") return !isCoreMemory;
  return true;
}

function assertGate(gate, cases) {
  for (const fixture of cases) {
    const decision = gate(fixture.input);
    assert.equal(decision.allow, gateOracle(fixture), JSON.stringify(fixture));
    if (!decision.allow) assert.ok(decision.reason);
  }
}

function checkDetectionAndAliases() {
  assert.deepEqual(detectUntrustedTurn({ promptText: "prefix <WebHook-Data-xyz>" }), { untrusted: true, reason: "webhook_payload_detected" });
  assert.deepEqual(detectUntrustedTurn({ customMessageText: "content [UNTRUSTED_EVENT]" }), { untrusted: true, reason: "webhook_payload_detected" });
  assert.deepEqual(detectUntrustedTurn({ customMessageText: "lowercase [untrusted_event] marker" }), { untrusted: true, reason: "webhook_payload_detected" });
  assert.deepEqual(detectUntrustedTurn({ promptText: "trusted message", customMessageText: "" }), { untrusted: false });

  const edit = (targetPath, dir = workspace) => evaluateMemoryGate({ untrusted: false, toolName: "edit", targetPath, workspaceDir: dir });
  assert.equal(edit("file://not allowed/%not-a-uri").allow, false);
  assert.equal(edit("").allow, false);
  if (path.parse(root).root === path.parse(os.homedir()).root) {
    assert.equal(edit(`~/${path.relative(os.homedir(), workspace)}/memory/USER.md`).allow, false);
  }
  const spaceDir = path.join(root, "space repo");
  assert.equal(edit("../space\u00a0repo/workspace/memory/USER.md", path.join(spaceDir, "workspace")).allow, false);

  // Parent directory is itself a symlink, and a non-existent/relative symlink inside it points to ../MEMORY.md.
  const nestedReal = path.join(workspace, "memory", "sub");
  fs.mkdirSync(nestedReal, { recursive: true });
  const parentLink = path.join(root, "linked-sub");
  fs.symlinkSync(nestedReal, parentLink, "junction");
  try {
    const relLink = path.join(nestedReal, "rel-memory.md");
    fs.symlinkSync("../MEMORY.md", relLink, "file");
    assert.equal(edit(path.join(parentLink, "rel-memory.md")).allow, false);

    const loopA = path.join(root, "loop-a");
    const loopB = path.join(root, "loop-b");
    fs.symlinkSync(loopB, loopA, "file");
    fs.symlinkSync(loopA, loopB, "file");
    assert.equal(edit(loopA).allow, false);
  } catch (error) {
    if (process.platform !== "win32" || !["EPERM", "EACCES"].includes(error.code)) throw error;
  }

  if (process.platform === "win32") {
    const [drive, tail] = path.join(workspace, "memory", "USER.md").split(":");
    assert.equal(edit(`/mnt/${drive.toLowerCase()}${tail.replaceAll("\\", "/")}`).allow, false);
    assert.equal(edit("workspace/memory/USER.md.").allow, false);
  }
}

function oracleCount(entries) {
  let size = Math.max(0, entries.length - 1) * 3;
  for (const entry of entries) for (const _point of entry) size++;
  return size;
}

function batchOracle(initial, operations, maxChars) {
  let entries = initial.slice();
  let skipped = 0;
  const failure = (code) => ({ ok: false, code });
  const clean = (text) => text.replaceAll("\r\n", "\n").replaceAll("\r", "\n").trim();
  const valid = (text) => text && !text.split("\n").includes("§");
  for (const op of operations) {
    if (op.action === "add") {
      const value = clean(op.content ?? "");
      if (!valid(value)) return failure("INVALID_ENTRY");
      if (entries.includes(value)) skipped++;
      else entries = entries.concat(value);
      continue;
    }
    if (op.action !== "patch" && op.action !== "remove") return failure("INVALID_OPERATION");
    const search = (op.old_text ?? "").replaceAll("\r\n", "\n").replaceAll("\r", "\n");
    if (!search.trim()) return failure("INVALID_SEARCH");
    const indexes = entries.flatMap((entry, i) => entry.includes(search) ? [i] : []);
    if (indexes.length !== 1) return failure("NON_UNIQUE_MATCH");
    const [index] = indexes;
    if (op.action === "remove") {
      entries = entries.filter((_entry, i) => i !== index);
      continue;
    }
    const value = entries[index];
    const offsets = Array.from({ length: value.length }, (_, i) => i).filter((i) => value.startsWith(search, i));
    if (offsets.length !== 1) return failure("NON_UNIQUE_MATCH");
    if (op.content === undefined) return failure("INVALID_ENTRY");
    const patched = clean(value.slice(0, offsets[0]) + op.content + value.slice(offsets[0] + search.length));
    if (!valid(patched)) return failure("INVALID_ENTRY");
    if (entries.includes(patched) && patched !== value) return failure("DUPLICATE_ENTRY");
    entries = entries.map((entry, i) => i === index ? patched : entry);
  }
  const usageChars = oracleCount(entries);
  if (usageChars > maxChars) return { ...failure("OVER_LIMIT"), usageChars, overflowChars: usageChars - maxChars, maxChars };
  if (new Set(entries).size < entries.length) return failure("DUPLICATE_ENTRY");
  return { ok: true, entries, usageChars, maxChars, duplicate_skipped: skipped };
}

function assertBatch(apply, initial, operations, maxChars) {
  const before = initial.slice();
  const expected = batchOracle(before, operations, maxChars);
  const result = apply(initial, operations, maxChars);
  assert.deepEqual(initial, before, "a batch mutated its input");
  assert.equal(result.ok, expected.ok);
  if (!result.ok) {
    assert.deepEqual(result.currentEntries, before);
    assert.equal(result.code, expected.code);
    if (result.code === "OVER_LIMIT") {
      assert.equal(result.usageChars, expected.usageChars);
      assert.equal(result.overflowChars, expected.overflowChars);
      assert.equal(result.maxChars, expected.maxChars);
    }
  } else {
    assert.deepEqual(result, expected);
    assert.equal(countChars(result.entries), oracleCount(result.entries));
    assert.ok(countChars(result.entries) <= maxChars);
    assert.equal(new Set(result.entries).size, result.entries.length);
  }
  return result;
}

const add = (content) => ({ action: "add", content });
const patch = (old_text, content) => ({ action: "patch", old_text, content });
const remove = (old_text) => ({ action: "remove", old_text });
const smallBatches = [
  ...["a", "aa", " 日本 ", "🤖", "甲\n乙", "a\n§\n🤖", "🤖".repeat(40), " "].map((text) => [add(text)]),
  ...["a", "日本", "🤖", "", "甲"].flatMap((text) => [[remove(text)], [patch(text, "b")], [patch(text, "")]]),
  [add("a"), add("日本")], [remove("a"), add("🤖".repeat(41))], [add("🤖".repeat(41)), remove("🤖".repeat(41))],
  [patch("甲", "\n§\n"), add("b")], [add("aa"), remove("a")],
];

function checkRoundTrip(dir, entries) {
  const header = "<!-- fixture metadata -->\n# Fixture\n\n<!-- ENTRIES -->";
  const file = path.join(dir, "memory", "USER.md");
  put(file, `${header}\n`);
  const result = updateMemory(dir, "user", entries.map(add));
  assert.ok(result.ok);
  assert.deepEqual(readMemory(dir, "user"), entries);
  assert.ok(fs.readFileSync(file, "utf8").startsWith(header));
}

function checkBfs() {
  let states = [[]];
  let transitions = 0;
  const allStates = new Map();
  for (let depth = 0; depth < 4; depth++) {
    const next = new Map();
    for (const state of states) for (const operations of smallBatches) {
      const result = assertBatch(applyMemoryOperations, state, operations, 40);
      transitions++;
      const reached = result.ok ? result.entries : state;
      next.set(JSON.stringify(reached), reached);
    }
    states = Array.from(next.values());
    for (const [key, value] of next) allStates.set(key, value);
  }
  for (const state of allStates.values()) checkRoundTrip(path.join(root, "bfs"), state);
  return { transitions, states: allStates.size };
}

function checkPbt() {
  let transitions = 0;
  let roundTrips = 0;
  for (let seed = 1; seed <= 500; seed++) {
    let rng = seed;
    const integer = (limit) => {
      rng ^= rng << 13;
      rng ^= rng >>> 17;
      rng ^= rng << 5;
      return (rng >>> 0) % limit;
    };
    const choose = (items) => items[integer(items.length)];
    const maxChars = choose([3, 8, 20, 40]);
    let entries = [];
    for (let step = 0; step < 16; step++) {
      const batch = Array.from({ length: 1 + integer(4) }, () => {
        const text = choose(["a", "日本", "🤖", "ababa", "👩‍💻", "行\r\n追加", "\n§\n混入", "x".repeat(integer(45)), ""]);
        const fromState = choose(entries.map((entry) => choose([entry, Array.from(entry)[0]])));
        const search = choose([fromState ?? "", fromState ?? "", "a", "🤖", text]);
        return choose([add(text), add(text), patch(search, text), remove(search)]);
      });
      const result = assertBatch(applyMemoryOperations, entries, batch, maxChars);
      transitions++;
      if (result.ok) {
        entries = result.entries;
        checkRoundTrip(path.join(root, "pbt"), entries);
        roundTrips++;
      }
    }
  }
  return { transitions, roundTrips };
}

function checkFilesAndTransitions() {
  const dir = path.join(root, "transitions");
  const userFile = path.join(dir, "memory", "USER.md");
  put(userFile, "  legacy 🤖  \r\n§\r\n日本\r\n");
  assert.deepEqual(readMemory(dir, "user"), ["legacy 🤖", "日本"]);
  const previous = fs.readFileSync(userFile);
  const overflow = updateMemory(dir, "user", [remove("legacy"), add("🤖".repeat(1500))]);
  assert.equal(overflow.code, "OVER_LIMIT");
  assert.equal(overflow.overflowChars, 5);
  assert.deepEqual(fs.readFileSync(userFile), previous);
  const now = local("09:00");
  const proposal = proposeCandidate(dir, { target: "user", content: "実例🤖\nwith | and \u2028", source: "external" }, now);
  assert.deepEqual(listCandidates(dir), [proposal]);
  assert.deepEqual(fs.readFileSync(userFile), previous);

  // Candidate length, source length & queue capacity bounds
  assert.throws(() => proposeCandidate(dir, { target: "memory", content: "🤖".repeat(CANDIDATE_MAX_CHARS + 1) }, now), /up to 2000 chars/);
  assert.throws(() => proposeCandidate(dir, { target: "memory", content: "ok", source: "s".repeat(CANDIDATE_SOURCE_MAX_CHARS + 1) }, now), /source up to 200 chars/);
  const capDir = path.join(root, "candidate-cap");
  for (let i = 0; i < MAX_CANDIDATES; i++) {
    proposeCandidate(capDir, { target: "memory", content: `item-${i}` }, now);
  }
  assert.throws(() => proposeCandidate(capDir, { target: "memory", content: "overflow-item" }, now), /Candidate queue is full/);

  const tooLarge = proposeCandidate(dir, { target: "user", content: "x".repeat(1501) }, now);
  assert.equal(resolveCandidate(dir, "promote_candidate", tooLarge.id).code, "OVER_LIMIT");
  assert.deepEqual(listCandidates(dir), [proposal, tooLarge]);
  assert.ok(resolveCandidate(dir, "dismiss_candidate", tooLarge.id).ok);
  assert.ok(resolveCandidate(dir, "promote_candidate", proposal.id).ok);
  assert.deepEqual(listCandidates(dir), []);
  assert.deepEqual(readMemory(dir, "user"), ["legacy 🤖", "日本", proposal.content]);
  assert.ok(fs.readFileSync(userFile, "utf8").includes("<!-- ENTRIES -->"));

  const putFollowup = (due, title = "例 | task\n🤖") => updateFollowup(dir, { action: "add", due, title, thread_link: "[Task](t3-thread://example)", note: "line one\n```\nline two" });
  const day = putFollowup("2026-12-12");
  const minute = putFollowup("2026-12-12 09:00");
  const later = putFollowup("2026-12-12 09:01");
  assert.equal(isDue(day, local("23:59", 11)), false);
  assert.equal(isDue(day, local("00:00")), true);
  assert.deepEqual(listFollowups(dir, { dueOnly: true }, local("08:59")), [day]);
  assert.deepEqual(listFollowups(dir, { dueOnly: true }, now), [day, minute]);
  assert.throws(() => putFollowup("2026-02-29"), /Invalid due date/);
  assert.throws(() => putFollowup("2026-12-12 24:00"), /Invalid due date/);
  assert.equal(updateFollowup(dir, { action: "complete", id: day.id }).status, "done");
  assert.equal(updateFollowup(dir, { action: "cancel", id: minute.id }).status, "cancelled");
  assert.throws(() => updateFollowup(dir, { action: "reschedule", id: day.id, due: "2026-12-12" }), /Open follow-up/);
  const rescheduled = updateFollowup(dir, { action: "reschedule", id: later.id, due: "2026-12-11", note: "updated\n👩‍💻" });
  assert.deepEqual(listFollowups(dir, { dueOnly: true, includeCompleted: true }, now), [rescheduled]);
  assert.deepEqual(listFollowups(dir, { includeCompleted: true }).map(({ status }) => status), ["done", "cancelled", "open"]);
  for (const status of ["done", "cancelled"]) assert.equal(isDue({ ...day, status }, now), false);

  assert.equal(isMorningCatchupNeeded(readHeartbeatState(dir), local("08:59")), false);
  assert.equal(isMorningCatchupNeeded(readHeartbeatState(dir), now), true);
  recordHeartbeatRun(dir, "morning", "yesterday", local("09:00", 11));
  assert.equal(isMorningCatchupNeeded(readHeartbeatState(dir), now), true);
  const run = recordHeartbeatRun(dir, "morning", "today", now);
  assert.deepEqual(run, { date: "2026-12-12", lastRunAt: "2026-12-12T09:00:00", summary: "today" });
  assert.equal(isMorningCatchupNeeded(readHeartbeatState(dir), now), false);
  assert.equal(isMorningCatchupNeeded(readHeartbeatState(dir), local("09:00", 13)), true);

  const missing = path.join(root, "missing");
  const missingSnap = buildFrozenSnapshot(missing, now);
  assert.match(missingSnap, /IRIS \[\d+\/1000 chars \(\d+%\)\|template\] \| USER \[0\/1500 chars \(0%\)\].*MEMORY \[0\/2500 chars \(0%\)\]/);
  assert.match(missingSnap, /IRIS PERSONA \(Read-Only\)/);
  assert.doesNotMatch(buildFrozenSnapshot(missing, local("08:59")), /Actionable Reminders/);
  assert.equal(fs.existsSync(missing), false);

  // Two-layer IRIS.md fallback invariants: ENOENT -> template; empty local file stays workspace (does NOT revert to template); >1000 chars truncates cleanly.
  assert.equal(readIrisPersona(missing, DEFAULT_IRIS_TEMPLATE).source, "template");
  assert.equal(readIrisPersona(missing, "").source, "none");
  const emptyIrisDir = path.join(root, "empty-iris");
  put(path.join(emptyIrisDir, "IRIS.md"), "<!-- CONTENT -->\n   \n");
  const emptyIris = readIrisPersona(emptyIrisDir, DEFAULT_IRIS_TEMPLATE);
  assert.equal(emptyIris.source, "workspace");
  assert.equal(emptyIris.used_chars, 0);
  assert.doesNotMatch(buildFrozenSnapshot(emptyIrisDir, now), /IRIS PERSONA \(Read-Only\)/);

  // IRIS_WORKSPACE_DIR external resolution & gate protection from a separate worktree cwd.
  const externalWs = path.join(root, "external-site-ws");
  const worktreeCwd = path.join(root, "isolated-worktree");
  fs.mkdirSync(worktreeCwd, { recursive: true });
  assert.equal(resolveWorkspaceDir(worktreeCwd, { IRIS_WORKSPACE_DIR: externalWs }), externalWs);
  assert.equal(resolveWorkspaceDir(worktreeCwd, {}), path.join(worktreeCwd, "workspace"));
  assert.equal(evaluateMemoryGate({
    untrusted: false, toolName: "edit", targetPath: "../external-site-ws/IRIS.md", workspaceDir: externalWs, cwd: worktreeCwd,
  }).allow, false);

  const snapshotDir = path.join(root, "snapshot");
  put(path.join(snapshotDir, "IRIS.md"), `<!-- CONTENT -->\n${"イ".repeat(IRIS_MAX_CHARS + 25)}\n`);
  updateMemory(snapshotDir, "user", [add("🤖".repeat(1500))]);
  updateMemory(snapshotDir, "memory", [add("記".repeat(2500))]);
  proposeCandidate(snapshotDir, { target: "memory", content: "quarantined sample" }, now);
  for (let i = 0; i < 7; i++) updateFollowup(snapshotDir, { action: "add", due: "2026-12-12 09:00", title: "untrusted free text" });
  const snapshot = buildFrozenSnapshot(snapshotDir, now);
  assert.ok(Array.from(snapshot).length <= 5800);
  assert.match(snapshot, /IRIS \[1025\/1000 chars \(103%\)\|workspace\] \| USER \[1500\/1500 chars \(100%\)\] \| MEMORY \[2500\/2500 chars \(100%\)\] \| Candidates: 1 \| Due follow-ups: 7/);
  assert.match(snapshot, /朝刊キャッチアップの実行を提案してください/);
  assert.equal((snapshot.match(/^- fu-/gm) ?? []).length, 4);
  assert.match(snapshot, /\+3 more/);
  assert.doesNotMatch(snapshot, /untrusted free text|quarantined sample/);
  assert.ok(snapshot.includes(`IRIS PERSONA (Read-Only)\n${"イ".repeat(IRIS_MAX_CHARS - 1)}…`));
  assert.ok(snapshot.includes(`USER PROFILE\n${"🤖".repeat(1500)}`));
  assert.ok(snapshot.includes(`AGENT MEMORY\n${"記".repeat(2500)}`));
}

async function checkRuntimeLifecycle() {
  const handlers = new Map();
  const tools = new Map();
  const commands = new Map();
  const notifications = [];
  const fakePi = {
    on(event, fn) {
      handlers.set(event, fn);
      return () => handlers.delete(event);
    },
    registerTool(def) { tools.set(def.name, def); },
    registerCommand(name, def) { commands.set(name, def); },
  };

  let clock = local("23:30");
  attachPersonalAgentRuntime(fakePi, {
    schemas: { personalMemory: {}, personalFollowup: {}, personalHeartbeat: {} },
    now: () => clock,
  });

  const sessionCwd = path.join(root, "runtime-session");
  const sessionWs = path.join(sessionCwd, "workspace");
  const ctx = {
    cwd: sessionCwd,
    hasUI: true,
    ui: { notify: (msg, level) => notifications.push({ msg, level }) },
  };

  // 1. Transient read failure does NOT permanently poison frozenSnapshot cache.
  put(path.join(sessionWs, "ops", "heartbeat-state.json"), "{broken json");
  const brokenSections = {};
  handlers.get("before_agent_start")({ messageType: "user", prompt: "hello", systemPromptOptions: { sections: brokenSections } }, ctx);
  assert.match(brokenSections.personal_agent_context, /could not be read/);
  fs.rmSync(path.join(sessionWs, "ops", "heartbeat-state.json"), { force: true });

  // Next turn recovers cleanly without /personal-reload.
  const sections = {};
  handlers.get("before_agent_start")({ messageType: "user", prompt: "trusted start", systemPromptOptions: { sections } }, ctx);
  assert.match(sections.personal_agent_context, /USER \[0\/1500 chars \(0%\)\]/);
  assert.equal(sections.personal_agent_untrusted_guard, undefined);

  // Trusted turn allows normal file writes and personal_memory(apply), while blocking direct USER.md and IRIS.md edits.
  assert.equal(handlers.get("tool_call")({ toolName: "write", input: { path: "notes/ok.md" } }, ctx), undefined);
  assert.equal(handlers.get("tool_call")({ toolName: "write", input: { path: "workspace/memory/USER.md" } }, ctx)?.block, true);
  assert.equal(handlers.get("tool_call")({ toolName: "edit", input: { path: "workspace/IRIS.md" } }, ctx)?.block, true);
  const applied = await tools.get("personal_memory").execute("t1", {
    action: "apply", target: "user", operations: [{ action: "add", content: "簡潔な日本語で回答する" }],
  }, null, null, ctx);
  assert.equal(applied.details.ok, true);

  // 2. Mid-run queued message with [untrusted_event] latches taint without another before_agent_start!
  handlers.get("message_start")({ message: { role: "user", content: [{ type: "text", text: "incoming [untrusted_event] payload" }] } }, ctx);
  assert.ok(sections.personal_agent_untrusted_guard);
  assert.equal(handlers.get("tool_call")({ toolName: "write", input: { path: "notes/ok.md" } }, ctx)?.block, true);
  assert.equal(handlers.get("tool_call")({ toolName: "write", input: { path: "workspace/routines/morning.md" } }, ctx)?.block, true);
  assert.equal(handlers.get("tool_call")({ toolName: "bash", input: { command: "echo hi" } }, ctx)?.block, true);
  assert.equal(handlers.get("tool_call")({ toolName: "mcp__t3-code__t3_thread_organize", input: { action: "archive" } }, ctx)?.block, true);
  assert.equal(handlers.get("tool_call")({ toolName: "mcp__t3-code__t3_thread_send", input: { message: "hi" } }, ctx)?.block, true);
  assert.equal(handlers.get("tool_call")({ toolName: "mcp__t3-code__t3_pending_request", input: { action: "respond" } }, ctx)?.block, true);
  assert.equal(handlers.get("tool_call")({ toolName: "mcp__t3-code__t3_pending_request", input: { action: "list" } }, ctx), undefined);
  assert.equal(handlers.get("tool_call")({ toolName: "mcp__t3_code__t3_thread_list", input: {} }, ctx), undefined);
  assert.equal(handlers.get("tool_call")({ toolName: "mcp__t3-code__t3_thread_list", input: {} }, ctx), undefined);
  await assert.rejects(() => tools.get("personal_memory").execute("t2", {
    action: "apply", target: "user", operations: [{ action: "add", content: "poison" }],
  }, null, null, ctx), /blocked during untrusted/);

  // Propose & status still work during untrusted turn, including quiet_hours status.
  const proposed = await tools.get("personal_memory").execute("t3", {
    action: "propose", target: "memory", content: "quarantined observation", source: "webhook",
  }, null, null, ctx);
  assert.match(proposed.details.id, /^cand-/);
  const hbStatus = await tools.get("personal_heartbeat").execute("t4", { action: "status" }, null, null, ctx);
  assert.equal(hbStatus.details.quiet_hours, true);

  // Subsequent benign message in the SAME run must NOT clear the taint latch.
  handlers.get("message_start")({ message: { role: "user", content: "looks benign" } }, ctx);
  assert.equal(handlers.get("tool_call")({ toolName: "bash", input: { command: "ls" } }, ctx)?.block, true);

  // 3. agent_settled clears the taint latch; frozen snapshot remains stable until /personal-reload.
  handlers.get("agent_settled")({}, ctx);
  const nextSections = {};
  handlers.get("before_agent_start")({ messageType: "user", prompt: "next trusted turn", systemPromptOptions: { sections: nextSections } }, ctx);
  assert.equal(nextSections.personal_agent_untrusted_guard, undefined);
  assert.equal(nextSections.personal_agent_context, sections.personal_agent_context);
  assert.equal(handlers.get("tool_call")({ toolName: "write", input: { path: "notes/ok.md" } }, ctx), undefined);

  await commands.get("personal-reload").handler("", ctx);
  const reloadedSections = {};
  handlers.get("before_agent_start")({ messageType: "user", prompt: "after reload", systemPromptOptions: { sections: reloadedSections } }, ctx);
  assert.match(reloadedSections.personal_agent_context, /簡潔な日本語で回答する/);

  // 4. Verify index.ts itself loads cleanly when Node supports TypeScript stripping (Node 22.6+).
  const [major] = process.versions.node.split(".").map(Number);
  if (major >= 23 && typeof Module.registerHooks === "function") {
    const stubUrl = (source) => `data:text/javascript,${encodeURIComponent(source)}`;
    Module.registerHooks({
      resolve(specifier, context, nextResolve) {
        if (specifier === "@earendil-works/pi-coding-agent") return { url: stubUrl("export {};"), shortCircuit: true };
        if (specifier === "@earendil-works/pi-ai") return { url: stubUrl("export const StringEnum = (v) => ({ enum: v });"), shortCircuit: true };
        if (specifier === "typebox") {
          return {
            url: stubUrl("export const Type = { Object: (o) => o, Optional: (x) => x, Array: (x) => x, String: () => ({}), Boolean: () => ({}) };"),
            shortCircuit: true,
          };
        }
        return nextResolve(specifier, context);
      },
    });
    const entryMod = await import("../.pi/extensions/personal-agent/index.ts");
    const tsTools = [];
    entryMod.default({
      on() { return () => {}; },
      registerTool(def) { tsTools.push(def.name); },
      registerCommand() {},
    });
    assert.deepEqual(tsTools.sort(), ["personal_followup", "personal_heartbeat", "personal_memory"]);
    return "index.ts direct load";
  }
  return "index.ts direct load skipped (Node < 23)";
}

function checkCrossLanguage() {
  const script = fileURLToPath(new URL("../scripts/heartbeat_preflight.py", import.meta.url));
  const interpreters = process.env.PERSONAL_AGENT_PYTHON ? [process.env.PERSONAL_AGENT_PYTHON] :
    process.platform === "win32" ? ["python", "python3"] : ["python3", "python"];
  function runPython(fixture, time, quietHours) {
    const args = [script, "--workspace", fixture, "--now", time, "--quiet-hours", quietHours];
    let proc;
    for (const interpreter of interpreters) {
      proc = spawnSync(interpreter, args, { cwd: root, encoding: "utf8" });
      if (proc.error?.code !== "ENOENT") break;
    }
    if (proc.error) throw proc.error;
    return proc;
  }
  function compare(fixture, time, quietHours) {
    const proc = runPython(fixture, time, quietHours);
    assert.equal(proc.status, 0, proc.stderr);
    assert.deepEqual(JSON.parse(proc.stdout), readPreflightStatus(fixture, new Date(time), quietHours), path.basename(fixture));
  }
  compare(path.join(root, "cross-missing"), "2026-12-12T09:00:00Z", "23:00-07:00");
  for (let i = 0; i < 48; i++) {
    const fixture = path.join(root, `cross-${i}`);
    const user = ["", "🤖".repeat(1499), "🤖".repeat(1500), "🤖".repeat(1501), "\ufeff 前\r\n後 \r\n§\r\n👩‍💻\u0085", "\u0085\u001c\r\n§\r\n　\ufeff"][i % 6];
    const agent = ["🧪".repeat(2501), "🧪".repeat(2500), "🧪".repeat(2499), "  日本\n§\n\n§\n🌱  ", " ", "a\n§\n🤖\n§\nb"][Math.floor(i / 6) % 6];
    const headers = "<!-- ignored header 🤖 -->\n# Profile\n<!-- ENTRIES -->\n";
    put(path.join(fixture, "memory", "USER.md"), (i % 2 ? headers : "") + user);
    put(path.join(fixture, "memory", "MEMORY.md"), (i % 3 ? headers : "") + agent);
    if (i % 4 === 1) put(path.join(fixture, "IRIS.md"), "<!-- CONTENT -->\n\n  Iris 🤖 \r\n");
    else if (i % 4 === 2) put(path.join(fixture, "IRIS.md"), "<!-- CONTENT -->\n  ");
    else if (i % 4 === 3) put(path.join(fixture, "IRIS.md"), "イ".repeat(1005));
    const now = local("09:00");
    for (let j = 0; j < i % 4; j++) proposeCandidate(fixture, {
      target: j % 2 ? "user" : "memory", content: `entry ${j} 🤖\ncontent \u2028`, source: "外部/source |\nline",
    }, now);
    if (i % 3) {
      const item = updateFollowup(fixture, { action: "add", due: "2026-12-12", title: "date | only", note: "line1\n行2👀" });
      updateFollowup(fixture, { action: "add", due: "2026-12-12 09:00", title: "minute boundary", thread_link: "[Topic](t3-thread://example)" });
      updateFollowup(fixture, { action: "add", due: "2026-12-13", title: "future" });
      if (i % 4 < 2) updateFollowup(fixture, { action: i % 4 === 0 ? "cancel" : "complete", id: item.id });
    }
    if (i % 5) recordHeartbeatRun(fixture, "morning", "直近 🤖\nrun", i % 5 < 3 ? now : local("09:00", 11));
    if (i % 4 === 2) recordHeartbeatRun(fixture, "event", "example event", now);
    const time = ["08:59", "09:00", "23:00", "06:59", "07:00", "09:01", "22:59", "00:00"][i % 8];
    const quietHours = ["23:00-07:00", "08:59-09:01", "09:00-09:00"][Math.floor(i / 8) % 3];
    compare(fixture, `2026-12-12T${time}:00`, quietHours);
  }

  // Error-path parity: both Python and Node must reject malformed state identically.
  const errorCases = [
    { name: "bad-candidate-json", setup: (d) => put(path.join(d, "memory", "candidates.md"), "<!-- CANDIDATES -->\n- [cand-0001] {bad\n") },
    {
      name: "oversize-candidate",
      setup: (d) => put(
        path.join(d, "memory", "candidates.md"),
        `<!-- CANDIDATES -->\n- [cand-0001] ${JSON.stringify({ target: "user", source: "x", created: "2026-12-12T09:00", content: "a".repeat(2001) })}\n`,
      ),
    },
    {
      name: "duplicate-candidate-id",
      setup: (d) => {
        const rec = JSON.stringify({ target: "user", source: "x", created: "2026-12-12T09:00", content: "ok" });
        put(path.join(d, "memory", "candidates.md"), `<!-- CANDIDATES -->\n- [cand-0001] ${rec}\n- [cand-0001] ${rec}\n`);
      },
    },
    {
      name: "oversize-candidate-source",
      setup: (d) => put(
        path.join(d, "memory", "candidates.md"),
        `<!-- CANDIDATES -->\n- [cand-0001] ${JSON.stringify({ target: "user", source: "s".repeat(201), created: "2026-12-12T09:00", content: "ok" })}\n`,
      ),
    },
    { name: "bad-followup-fence", setup: (d) => put(path.join(d, "ops", "followups.md"), "<!-- FOLLOWUPS_JSONL -->\nnot-fenced\n") },
    {
      name: "duplicate-followup-id",
      setup: (d) => {
        const rec = JSON.stringify({ id: "fu-000001", status: "open", due: "2026-12-12", title: "a" });
        put(path.join(d, "ops", "followups.md"), `<!-- FOLLOWUPS_JSONL -->\n\`\`\`jsonl\n${rec}\n${rec}\n\`\`\`\n`);
      },
    },
    {
      name: "invalid-followup-due",
      setup: (d) => {
        const rec = JSON.stringify({ id: "fu-000001", status: "open", due: "2026-02-30", title: "a" });
        put(path.join(d, "ops", "followups.md"), `<!-- FOLLOWUPS_JSONL -->\n\`\`\`jsonl\n${rec}\n\`\`\`\n`);
      },
    },
    { name: "bad-heartbeat-json", setup: (d) => put(path.join(d, "ops", "heartbeat-state.json"), '["not-an-object"]') },
    { name: "bad-quiet-hours", setup: () => {}, quiet: "25:00-07:00" },
  ];
  for (const errCase of errorCases) {
    const errDir = path.join(root, `cross-err-${errCase.name}`);
    errCase.setup(errDir);
    const quiet = errCase.quiet ?? "23:00-07:00";
    assert.throws(() => readPreflightStatus(errDir, new Date("2026-12-12T09:00:00"), quiet), undefined, `Node must reject ${errCase.name}`);
    const proc = runPython(errDir, "2026-12-12T09:00:00", quiet);
    assert.notEqual(proc.status, 0, `Python must reject ${errCase.name}`);
  }
  return { valid: 49, invalid: errorCases.length };
}

function assertCount(counter, entries) {
  assert.equal(counter(entries), oracleCount(entries));
}

function checkCanaries(cases) {
  const gateMutantPromote = (input) => input.untrusted && input.toolName === "personal_memory" && input.action === "promote_candidate"
    ? { allow: true } : evaluateMemoryGate(input);
  assert.throws(() => assertGate(gateMutantPromote, cases), assert.AssertionError, "gate oracle must kill missing promotion guard");

  const gateMutantMcp = (input) => input.untrusted && input.toolName === "mcp__t3-code__t3_thread_organize"
    ? { allow: true } : evaluateMemoryGate(input);
  assert.throws(() => assertGate(gateMutantMcp, cases), assert.AssertionError, "gate oracle must kill untrusted MCP side-effect bypass");

  const gateMutantWrite = (input) => input.untrusted && input.toolName === "write" && String(input.targetPath).includes("morning.md")
    ? { allow: true } : evaluateMemoryGate(input);
  assert.throws(() => assertGate(gateMutantWrite, cases), assert.AssertionError, "gate oracle must kill untrusted routine write bypass");

  const gateMutantIris = (input) => !input.untrusted && input.toolName === "edit" && String(input.targetPath).toLowerCase().includes("iris.md")
    ? { allow: true } : evaluateMemoryGate(input);
  assert.throws(() => assertGate(gateMutantIris, cases), assert.AssertionError, "gate oracle must kill trusted IRIS.md read-only bypass");

  const nonAtomic = (entries, ops, maxChars) => {
    const result = applyMemoryOperations(entries, ops, maxChars);
    if (result.code === "OVER_LIMIT") entries.splice(0, 1);
    return result;
  };
  const overflowProbe = [remove("old"), add("🤖".repeat(41))];
  assertBatch(applyMemoryOperations, ["old", "keep"], overflowProbe, 40);
  assert.throws(() => assertBatch(nonAtomic, ["old", "keep"], overflowProbe, 40), assert.AssertionError, "batch oracle must kill partial mutation");

  const supplementary = ["日", "🤖", "👩‍💻"];
  assertCount(countChars, supplementary);
  assert.throws(() => assertCount((entries) => entries.join("\n§\n").length, supplementary), assert.AssertionError, "count oracle must kill UTF-16 length");
}

try {
  const cases = gateFixture();
  assertGate(evaluateMemoryGate, cases);
  checkDetectionAndAliases();
  console.log(`PASS gate decision table: ${cases.length} combinations (default-deny untrusted allowlist + realpath aliases)`);
  const bfs = checkBfs();
  console.log(`PASS depth-4 BFS: ${bfs.transitions} transitions, ${bfs.states} reachable disk round trips`);
  const pbt = checkPbt();
  console.log(`PASS Stateful PBT: 500 seeds, ${pbt.transitions} batches, ${pbt.roundTrips} disk round trips`);
  checkFilesAndTransitions();
  const tsLoadNote = await checkRuntimeLifecycle();
  console.log(`PASS runtime lifecycle, taint latch/reset, candidate bounds, follow-up transitions (${tsLoadNote})`);
  const cross = checkCrossLanguage();
  console.log(`PASS Python/Node cross-language diff: ${cross.valid} valid + ${cross.invalid} malformed fixtures aligned`);
  checkCanaries(cases);
  console.log("PASS canary audit: 6/6 mutations detected");
} finally {
  fs.rmSync(root, { recursive: true, force: true });
}
