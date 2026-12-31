import path from "node:path"
import { fileURLToPath } from "node:url"
import { AsyncLocalStorage } from "node:async_hooks"
import { spawnSync, spawn } from "node:child_process"
import { execFileSync } from "node:child_process" // selectPython only; the line above is what tests stub
import { appendFileSync, existsSync, mkdirSync, writeFileSync, renameSync, utimesSync, openSync, readSync, closeSync, realpathSync, readFileSync, readdirSync, constants, fstatSync, lstatSync, statSync } from "node:fs"
import { createHash } from "node:crypto"
import { createRequire } from "node:module"
import http from "node:http"

if (!process.env.PYTHONPYCACHEPREFIX && !process.env.PYTHONDONTWRITEBYTECODE) {
  const stateRoot = process.env.HARNESS_STATE_ROOT ||
    (process.env.XDG_STATE_HOME && path.join(process.env.XDG_STATE_HOME, "hearting")) ||
    (process.env.HOME && path.join(process.env.HOME, ".local", "state", "hearting"))
  if (stateRoot) process.env.PYTHONPYCACHEPREFIX = path.join(stateRoot, "pycache")
}

const pluginDir = path.dirname(fileURLToPath(import.meta.url))
const pluginRoot = path.resolve(pluginDir, "../../..")
const envRoot = process.env.AGENT_HOME ? path.resolve(process.env.AGENT_HOME) : ""
const isHarnessRoot = (candidate) =>
  candidate &&
  existsSync(path.join(candidate, "core", "CORE.md")) &&
  existsSync(path.join(candidate, "adapters", "opencode", "bin", "preflight.sh"))
const root = isHarnessRoot(envRoot) ? envRoot : pluginRoot
selectPython()
const preflight = path.join(root, "adapters", "opencode", "bin", "preflight.sh")
const summaryTrigger = path.join(root, "utilities", "session_summary_trigger.py")
const checkpointTrigger = path.join(root, "utilities", "artifact_checkpoint_trigger.py")
const turnChangeRecord = path.join(root, "utilities", "turn_change_record.py")
const sessionTidy = path.join(root, "utilities", "session_tidy.py")
const sessionTidyIdle = path.join(root, "utilities", "session_tidy_idle.py")
const fleetInteractionState = path.join(root, "hooks", "fleet-interaction-state.py")
const interactionWrites = new Map()

// The one choice of Python (3.11 or newer) for every helper below and the harness shell scripts
// they start: HEARTING_PYTHON is unset while PATH's own python3 is new enough, else a full path.
function selectPython() {
  delete process.env.HEARTING_PYTHON
  try {
    const selected = execFileSync("sh", ["-c",
      '[ -f "$1" ] || exit 0; . "$1"; printf "%s\\n%s" "$HEARTING_PYTHON" "$HEARTING_PYTHON_ERROR"',
      "sh", path.join(root, "utilities", "select-python.sh")],
    { encoding: "utf8", timeout: 5000, stdio: ["ignore", "pipe", "ignore"] })
    const [chosen, reason] = selected.split("\n")
    // Without a new enough Python the session goes on; only the helpers that need it do not run.
    if (reason) process.stderr.write(`hearting: ${reason}\n`)
    if (chosen && chosen !== "python3") process.env.HEARTING_PYTHON = chosen
  } catch { /* PATH's python3 stays the choice. */ }
}

function publishInteraction(action, sessionID, refs = {}, kind = null) {
  // Observation stays off the native event consumer. Serialize the existing
  // short-lived hook per session so a slow set cannot land after its reply.
  // `refs` may be a function, decided when this write's turn comes (after every
  // earlier set/clear of the session landed); returning null writes nothing.
  const previous = interactionWrites.get(sessionID) || Promise.resolve()
  const pending = previous.catch(() => {}).then(() => new Promise((resolve) => {
    let timer
    const done = () => { clearTimeout(timer); resolve() }
    try {
      if (typeof refs === "function") refs = refs()
      if (!refs) { done(); return }
      const args = [fleetInteractionState, action, "--harness", "opencode"]
      if (kind) args.push("--kind", kind)
      const child = spawn(process.env.HEARTING_PYTHON || "python3", args, { stdio: ["pipe", "ignore", "ignore"], detached: true })
      child.on("error", done)
      child.on("close", done)
      child.stdin?.on?.("error", () => {})
      timer = setTimeout(() => { try { child.kill("SIGKILL") } catch {} }, 5000)
      timer.unref?.()
      child.unref()
      child.stdin?.end(JSON.stringify({ session_id: sessionID, ...refs }))
    } catch { done() }
  })).finally(() => {
    if (interactionWrites.get(sessionID) === pending) interactionWrites.delete(sessionID)
  })
  interactionWrites.set(sessionID, pending)
  return pending
}

function interactionWaitPath(sessionID) {
  // fleet.interaction.sidecar_path for this session's OpenCode wait.
  if (!/^[A-Za-z0-9_.-]+$/.test(sessionID || "")) return ""
  const home = process.env.HOME || ""
  const base = process.env.FLEET_INTERACTION_STATE_DIR || path.join(process.env.XDG_STATE_HOME
    || (home ? path.join(home, ".local", "state") : ""), "agent-fleet", "interactions")
  if (!path.isAbsolute(base)) return ""
  return path.join(base, "opencode", `${sessionID}.json`)
}

function interactionWaitPresent(sessionID) {
  // A cheap check so a session with no wait spawns nothing.
  const file = interactionWaitPath(sessionID)
  try { return !!file && existsSync(file) } catch { return false }
}

// Native question/permission request ids of each session, as this process saw them:
// "open" from `*.asked` (V2 `form.created`), "closed" from `*.replied`/`*.rejected`
// (V2 `form.replied`/`form.cancelled`). An id never seen here is unknown, not closed.
const interactionRequests = new Map()

function noteInteractionRequest(sessionID, requestID, state) {
  if (!sessionID || requestID === undefined || requestID === null) return
  let ids = interactionRequests.get(sessionID)
  if (!ids) interactionRequests.set(sessionID, ids = new Map())
  ids.delete(requestID)
  ids.set(requestID, state)
  while (ids.size > 64) ids.delete(ids.keys().next().value)
}

function settledInteractionClear(sessionID) {
  // Claude's PostToolUse/PostToolUseFailure/Stop clear, narrowed to what a finished
  // tool call or turn can settle: a wait with no request id (it belongs to no native
  // question or permission), or a wait whose request id this process saw closed by
  // its own reply/rejection/cancel. A request still open or unknown here keeps its
  // wait; its own reply clears it by exact id. Session status is not consulted.
  const file = interactionWaitPath(sessionID)
  let wait
  try { wait = JSON.parse(readFileSync(file, "utf8")) } catch { return null }
  if (!wait || typeof wait !== "object") return null
  const requestID = wait.request_id
  if (requestID === undefined || requestID === null) return { scope: "session" }
  return interactionRequests.get(sessionID)?.get(requestID) === "closed"
    ? { request_id: requestID } : null
}

function clearSettledInteraction(sessionID) {
  if (!sessionID || !interactionWaitPresent(sessionID)) return null
  return publishInteraction("clear", sessionID, () => settledInteractionClear(sessionID))
}

const herdrProjection = path.join(root, "tools", "fleet", "herdr_projection.py")
const coreWriteGuard = path.join(root, "hooks", "core-write-guard.py")
const routePresenceGate = path.join(root, "utilities", "route_presence_gate.py")
const contextWindowHelper = path.join(root, "utilities", "opencode_context_window.py")
const nativeContextPolicyVersion = "1.19.0"
let resolvedRuntimeConfig = null
let contextPolicyRuntimeVersion = null
let contextPolicyRequestedWindow = null
const nativeQuestionRedirect = path.join(root, "utilities", "native_question_redirect.py")
const startReceipt = path.join(root, "utilities", "start_receipt.py")
// V2 names its shell tool `shell` (V1: `bash`); both reach the gate's one shell branch.
const routeGateTools = new Set(["write", "edit", "multiedit", "patch", "apply_patch", "bash", "shell"])
const stageDispatchReminderHook = path.join(root, "hooks", "stage-dispatch-reminder.sh")
const capabilityGrounding = path.join(root, "utilities", "capability-grounding.sh")
// SD-11 reminders decided before a `skill` call and delivered with its result:
// tool.execute.before has no context channel (it can only replace input or throw).
const stageReminderBySkillCall = new Map()
// A registered headless worker stops instead of waiting out a long provider back-off
// (a 429 with a one-hour retry-after held `opencode run` silent until the liveness scan).
const workerRetryDelayCeilingMs = 60000
const designPattern = /(designs?\/|\/design\/|spec\/design|preview\.html$|slides?\.html$|03_components|scaffolds\/)/
const promptBySession = new Map()
const turnBySession = new Map()
const sessionInfoById = new Map()
const runtimeStatusBySession = new Map()
// Prompt-lifecycle context that must stay visible for every model call of a
// session, not just its first one. OpenCode has no Claude-style
// `additionalContext` that merges into the user turn and persists in history:
// `experimental.chat.system.transform` output lives only in the system prompt of
// the single request it decorates. Measured on opencode 1.17.13 — the transform
// fires once per model call (title generation, the answering turn, and every
// tool-loop continuation), so a once-per-session injection is consumed by the
// title call and never reaches the answering model at all.
//   * memoryBySession — session memory briefing, computed once per session (again
//     after a compaction) and re-emitted on every call so it persists the way Claude's SessionStart
//     additionalContext does.
//   * turnContextBySession — { turn, blocks } for the capsule candidate probe
//     and the per-turn signals: recomputed when a new user turn arrives, then
//     re-emitted on every model call of that turn.
const memoryBySession = new Map()
const compactedSinceMemory = new Set()
const turnContextBySession = new Map()
//   * cardBySession — { turn, text } for the session card / tidy notice. The
//     card is consumed once per user turn in chat.message (independent of the
//     candidate probe) and the kept text is re-emitted on every model call of
//     that turn, so a tool-loop continuation never consumes a second card.
const cardBySession = new Map()
// Completion records the courier stopped sending on its own, carried by this user turn.
const carriedCompletionBySession = new Map()
const historyNoticeSettledBySession = new Set()
const peerGuidanceBySession = new Map()
// The message a held guidance was set for: the idle delivery's resume of the peer prompt it saved.
const peerGuidanceMessage = new Map()
// A secret answer's agent-only full text, from every carrier that takes its row (a tool boundary's
// `system`, a peer prompt's or an idle resume's `secret` guidance). Its row is already settled, so
// the text stays, whatever message comes, until a model call of the session has carried it, and goes
// when that turn ends (the next `session.idle`); one no call carried waits for the next turn.
const peerSecretBySession = new Map()   // sid -> [{ text, read }]

function holdPeerSecret(sid, text) {
  if (!sid || !text) return
  const held = peerSecretBySession.get(sid) || []
  if (!held.some((entry) => entry.text === text)) held.push({ text, read: false })
  peerSecretBySession.set(sid, held)
}

function endPeerSecretTurn(sid) {
  const unread = (peerSecretBySession.get(sid) || []).filter((entry) => !entry.read)
  if (unread.length) peerSecretBySession.set(sid, unread)
  else peerSecretBySession.delete(sid)
}
// One threshold notice per native session, retained for the triggering turn so
// an auxiliary title call cannot consume the answering model's system context.
const contextAlertBySession = new Map()
// The model and `limit.context` of each session's latest model request (V1
// `chat.params`, V2 `context` + `model.list`), read back at the next prompt.
const modelWindowBySession = new Map()
const v2SessionInfo = new Map()
const v2WorkerSessions = new Set()
const v2ContractSessions = new Set()
const v2ActiveSession = new AsyncLocalStorage()
const restartClaimsReleased = new Set()
let terminalContract = ""
let terminalContractRetryAt = 0

function workerTerminalContract() {
  if (terminalContract || Date.now() < terminalContractRetryAt) return terminalContract
  // Render the short canonical kernel section once, never the full kernel or
  // main lifecycle context on every model request. A failed render is retried
  // later instead of disabling the contract for a long-lived shared service.
  const result = spawnSync(process.env.HEARTING_PYTHON || "python3", ["-B", "-c",
    "import sys; from pathlib import Path; sys.path.insert(0, str(Path(sys.argv[1]) / 'utilities')); from worker_bootstrap import worker_terminal_contract; print(worker_terminal_contract(Path(sys.argv[1])))", root],
  { cwd: root, encoding: "utf8", timeout: 4000 })
  terminalContract = result.status === 0 ? (result.stdout || "").trim() : ""
  if (!terminalContract) terminalContractRetryAt = Date.now() + 60000
  return terminalContract
}

async function sessionWorkerContract(ctx, sid) {
  if (!sid) return ""
  if (v2ActiveSession.getStore()) {
    return v2ContractSessions.has(sid) ? workerTerminalContract() : ""
  }
  if (!isWorkerSession() || process.env.AGENT_DISPATCH_REGISTERED_WORKER !== "1") return ""
  const info = await compactSessionInfo(ctx, sid, true)
  // A native child inherits the private runtime's environment, not its
  // registered parent's terminal task contract.
  return info && !info.parentID ? workerTerminalContract() : ""
}

function compactionWorkerContract(contract) {
  return "Preserve the following worker completion contract verbatim in the summary for " +
    "the continuing worker. Produce the normal compaction summary; this contract applies " +
    "to the worker's final response, not to this summary request.\n\n" + contract
}

// The context notices (500K/700K alert, token budget) read one record: the
// latest assistant request of this exact main session, as the native message API
// reports it (V1 `session.messages`, V2 `session.context`). `undefined` means the
// turn is not one these notices observe; `null` means no usable reading.
function tokenNoticeTurn(sid, output) {
  return Boolean(sid) && !isWorkerSession() && process.env.MEM_DISTILL !== "1"
    && !["owner", "worker", "auxiliary", "reviewer"].includes((process.env.AGENT_SESSION_ROLE || "").toLowerCase())
    && !["compaction", "title", "summary"].includes(output?.message?.agent)
    && !(output?.parts?.length && output.parts.every((part) => part.synthetic || part.ignored))
}

// One ordinary assistant message of this session, with its own usage or
// `tokens: null` when that message carries none (OpenCode 2.0.32 allows it).
function assistantUsage(row, sid) {
  // V1 rows are `{ info, parts }`; V2 `session.context` rows are the message itself.
  const info = row?.info && typeof row.info === "object" ? row.info : row
  const role = info?.role || info?.type
  if (role !== "assistant" || info.summary) return null
  if (info.sessionID && info.sessionID !== sid) return null
  const model = info.model && typeof info.model === "object" ? info.model : {}
  const tokens = info.tokens && typeof info.tokens === "object" && !Array.isArray(info.tokens) ? info.tokens : null
  return { tokens, created: info.time?.created || 0, id: String(info.id || ""),
    providerID: info.providerID || model.providerID || "", modelID: info.modelID || model.id || "" }
}

async function latestAssistantUsage(ctx, sid) {
  const client = ctx.client
  if (typeof client?.session?.get !== "function") return null
  const v2 = ctx.nativeHost === "v2"
  if (v2 ? typeof ctx.session?.context !== "function" : typeof client?.session?.messages !== "function") return null
  const controller = new AbortController()
  let timer
  try {
    return await Promise.race([(async () => {
      const options = { throwOnError: true, signal: controller.signal }
      const session = sdkResponseData(await client.session.get({ path: { id: sid }, ...options }))
      if (session?.id !== sid || session.parentID) return null
      const result = v2 ? await ctx.session.context({ sessionID: sid })
        : await client.session.messages({ path: { id: sid }, query: { limit: 16 }, ...options })
      const rows = v2 ? (result?.error ? null : result?.data ?? result) : sdkResponseData(result)
      if (controller.signal.aborted || !Array.isArray(rows)) return null
      // Pick the latest assistant first, then read only its usage: an earlier
      // response's usage never stands in for a latest one that has none.
      const latest = rows.map((row) => assistantUsage(row, sid)).filter(Boolean)
        .sort((a, b) => b.created - a.created || b.id.localeCompare(a.id))[0]
      return latest?.tokens ? latest : null
    })(), new Promise((resolve) => {
      timer = setTimeout(() => { controller.abort(); resolve(null) }, 500)
    })])
  } catch { return null } finally { clearTimeout(timer) }
}

function contextAlert(sid, latest) {
  if (!latest?.tokens) return ""
  const result = spawnSync(process.env.HEARTING_PYTHON || "python3", [path.join(root, "utilities", "context_alert.py")], {
    input: JSON.stringify({ session_id: sid, tokens: latest.tokens }) + "\n",
    encoding: "utf8", timeout: 1000,
  })
  return result.status === 0 ? (result.stdout || "").trim() : ""
}

// The latest request's model and window replace the remembered ones; a request
// whose model is unknown clears them rather than leaving an older request's.
function rememberModelWindow(sid, providerID, modelID, context) {
  if (!sid) return
  if (typeof providerID !== "string" || !providerID || typeof modelID !== "string" || !modelID) {
    modelWindowBySession.delete(sid)
    return
  }
  modelWindowBySession.set(sid, { providerID, modelID,
    context: Number.isSafeInteger(context) && context > 0 ? context : null })
}

// Token self-regulation v2 (spec token-self-regulation): the shared
// `utilities/token-budget.py` judges the band, keeps the transition state and
// records the bounded accounting; this hook only supplies the latest request's
// tokens and the window of that same model. A window seen for another model is
// not borrowed. Every failure is zero bytes.
function tokenBudget(sid, latest) {
  const seen = latest && modelWindowBySession.get(sid)
  const window = seen && seen.providerID === latest.providerID && seen.modelID === latest.modelID
    ? seen.context : null
  const result = spawnSync(process.env.HEARTING_PYTHON || "python3", [path.join(root, "utilities", "token-budget.py"),
    "--adapter", "opencode", "--session-id", sid, "--format", "hook",
    "--message-stdin", "--record-accounting"], {
    cwd: root, env: { ...process.env, AGENT_HOME: root }, encoding: "utf8", timeout: 1000,
    input: JSON.stringify({ tokens: latest?.tokens || null, context_window: window }),
    killSignal: "SIGKILL",
  })
  const text = result.status === 0 ? (result.stdout || "").trim() : ""
  return text.startsWith("TOKEN_BUDGET=") && Buffer.byteLength(text) <= 240 && !text.includes("\n") ? text : ""
}

function showContextAlert(ctx, text) {
  if (!text || typeof ctx.client?.tui?.showToast !== "function") return
  // Official OpenCode UI channel (V1 SDK call, V2 plugin RPC event), not a Claude hook object
  // or a new prompt.
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), 500)
  try {
    Promise.resolve(ctx.client.tui.showToast({ body: { message: text, variant: "warning", duration: 10000 },
      signal: controller.signal })).catch(() => {}).finally(() => clearTimeout(timer))
  } catch { clearTimeout(timer) }
}

function baseDir(ctx) {
  const sessionID = v2ActiveSession.getStore()
  const location = sessionID && v2SessionInfo.get(sessionID)?.location?.directory
  return location || ctx.worktree || ctx.directory || ctx.location?.directory || process.cwd()
}

// Headless dispatch liveness probe support.
// When the OpenCode runtime starts a headless dispatch via dispatch-headless.py,
// it exports OPENCODE_DISPATCH_SLUG (and the dispatch interpreter passes the
// same env to the runtime child). Recording two artifacts at plugin init gives
// dispatch-liveness.py a secondary, cheap signal independent of the OpenCode
// SQLite session mtime:
//   * <state-root>/plugin-load.<slug>.mark — created once at plugin
//     init, proving the plugin was actually loaded by the headless runtime.
//   * <state-root>/logs/<slug>.heartbeat — touched on every
//     session.idle event (idle == turn done == still alive), so a stale or
//     crashed headless that never reaches idle will have an aging heartbeat.
// <state-root> is the directory of the registry the dispatch exported as
// AGENT_DISPATCH_JOBS, the root dispatch-liveness.py and Fleet read
// (dispatch_contract.dispatch_state_root). AGENT_HOME is the installed release:
// writing there hides both files from those readers and leaves a .dispatch tree
// in the release that keeps it from being pruned once it is superseded.
// Both are best-effort: a plugin must never block a turn because it failed to
// record a liveness side-channel.
function dispatchSlug() {
  return process.env.OPENCODE_DISPATCH_SLUG || ""
}

function dispatchStateRoot() {
  const jobs = process.env.AGENT_DISPATCH_JOBS || ""
  if (!jobs) return ""
  let registry = path.resolve(jobs)
  try {
    registry = realpathSync(registry)
  } catch {
    // not created yet; the unresolved path names the same directory
  }
  const stateRoot = path.dirname(registry)
  return existsSync(stateRoot) ? stateRoot : ""
}

function isWorkerSession() {
  const sessionID = v2ActiveSession.getStore()
  if (sessionID && v2WorkerSessions.has(sessionID)) return true
  return (
    (process.env.AGENT_SESSION_ROLE || "").toLowerCase() === "worker" ||
    process.env.AGENT_DISPATCH_CHILD === "1" ||
    Boolean(process.env.AGENT_DISPATCH_DEPTH) ||
    Boolean(process.env.OPENCODE_DISPATCH_SLUG) ||
    process.env.FLEET_TITLE_REFRESH === "1"
  )
}

function mayReconnectPeerObligations() {
  // Ordinary worker turns keep existing shared recovery available. A
  // registered worker must not start the primary lifecycle runner from a hook.
  return !isWorkerSession() || process.env.AGENT_DISPATCH_REGISTERED_WORKER !== "1"
}

function touchHeartbeat(slug) {
  const stateRoot = dispatchStateRoot()
  if (!slug || !stateRoot) return
  try {
    const logsDir = path.join(stateRoot, "logs")
    mkdirSync(logsDir, { recursive: true })
    const hb = path.join(logsDir, `${slug}.heartbeat`)
    const now = new Date()
    try {
      utimesSync(hb, now, now)
    } catch {
      writeFileSync(hb, `${now.toISOString()}\n`, { encoding: "utf8" })
    }
  } catch {
    // best-effort; liveness side-channel must never throw
  }
}

function markPluginLoaded(slug) {
  const stateRoot = dispatchStateRoot()
  if (!slug || !stateRoot) return
  try {
    const marker = path.join(stateRoot, `plugin-load.${slug}.mark`)
    writeFileSync(marker, `${new Date().toISOString()}\n`, { encoding: "utf8" })
  } catch {
    // best-effort
  }
}

function normalizeFile(ctx, file) {
  if (!file || file === "/dev/null") return ""
  if (path.isAbsolute(file)) return file
  return path.resolve(baseDir(ctx), file)
}

function patchFiles(ctx, patch) {
  if (!patch) return []
  const files = []
  const pattern = /^\*\*\* (?:Add|Update|Delete) File: (.+)$|^\*\*\* Move to: (.+)$/gm
  let match
  while ((match = pattern.exec(patch)) !== null) {
    const file = normalizeFile(ctx, match[1] || match[2])
    if (file) files.push(file)
  }
  return files
}

function targetFiles(ctx, tool, args) {
  const name = typeof tool === "string" ? tool : tool?.name || ""
  if (name === "write" || name === "edit") {
    return [normalizeFile(ctx, args.filePath || args.path || args.file)].filter(Boolean)
  }
  if (name === "apply_patch" || name === "patch") {
    return patchFiles(ctx, args.patchText || args.patch || "")
  }
  return []
}

function specSyncNudgeText(ctx, input, output, harnessRoot) {
  const args = input.args || output.args || {}
  const toolName = typeof input.tool === "string" ? input.tool : input.tool?.name || ""
  // `write` replaces a file whole and names no old text: only a main session's once-per-session
  // notes (the project's spec, a finished branch) can come from it. A failed call carries no text.
  const session = isWorkerSession() || input.completed === false ? "" : input.sessionID || ""
  if (!["edit", "apply_patch", ...(session ? ["write"] : [])].includes(toolName) || typeof output?.output !== "string") return Promise.resolve("")
  return new Promise((resolve) => {
    let settled = false
    let stdout = ""
    let child
    let timer
    const finish = (code) => {
      if (settled) return
      settled = true
      if (timer) clearTimeout(timer)
      resolve(code === 0 ? stdout.trim() : "")
    }
    const cwd = typeof args.workdir === "string" ? path.resolve(baseDir(ctx), args.workdir) : baseDir(ctx)
    try {
      child = spawn("bash", [path.join(harnessRoot, "hooks", "spec-sync-nudge.sh"), "--format", "text"], {
        cwd, env: { ...process.env, AGENT_HOME: harnessRoot }, stdio: ["pipe", "pipe", "ignore"],
      })
      child.stdout?.setEncoding("utf8")
      child.stdout?.on("data", (chunk) => { stdout += chunk })
      child.once("error", () => finish(null))
      child.once("close", (code) => finish(code))
      timer = setTimeout(() => {
        try { child.kill("SIGKILL") } catch { /* fail-open timeout */ }
        finish(null)
      }, 8000)
      child.stdin.end(JSON.stringify({ hook_event_name: "PostToolUse", session_id: session, cwd, tool_name: toolName, tool_input: args }))
    } catch {
      finish(null)
    }
  })
}

function appendSpecSyncNudge(ctx, input, output, harnessRoot) {
  return specSyncNudgeText(ctx, input, output, harnessRoot).then((text) => {
    if (text && typeof output?.output === "string") output.output += "\n" + text
  })
}

function isDesignHtml(file) {
  return /\.html?$/i.test(file) && designPattern.test(file.replaceAll(path.sep, "/"))
}

function runPreflight(command, args) {
  const result = spawnSync(preflight, [command, ...args], {
    cwd: root,
    env: { ...process.env, AGENT_HOME: root },
    encoding: "utf8",
  })

  if (result.status !== 0) {
    const detail = [result.stdout, result.stderr].filter(Boolean).join("\n").trim()
    throw new Error(detail || `agent harness preflight failed: ${command}`)
  }
}

function runWorkerState(action, payload = {}) {
  const helper = path.join(root, "utilities", "worker-state-hook.py")
  const result = spawnSync(process.env.HEARTING_PYTHON || "python3", [helper, action], {
    cwd: root,
    env: { ...process.env, AGENT_HOME: root },
    input: JSON.stringify(payload),
    encoding: "utf8",
  })
  if (result.status !== 0) {
    const detail = [result.stdout, result.stderr].filter(Boolean).join("\n").trim()
    throw new Error(detail || `worker state hook failed: ${action}`)
  }
  return (result.stdout || "").trim()
}

function spawnSummary(sid, phase) {
  if (!sid || isWorkerSession()) return
  try {
    const child = spawn(process.env.HEARTING_PYTHON || "python3", [summaryTrigger, "--harness", "opencode",
      "--sid", sid, "--phase", phase, "--wait", phase === "initial" ? "5" : "1"], {
      cwd: root,
      env: { ...process.env, AGENT_HOME: root, AGENT_SESSION_ROLE: "worker" },
      detached: true,
      stdio: "ignore",
    })
    child.unref()
  } catch {
    // best-effort; session execution never depends on observational summaries
  }
}

// Turn-end cycle observation, shared with Claude and Codex Stop: the same trigger
// launcher (utilities/artifact_checkpoint_trigger.py) takes the session id on stdin,
// applies its own interval, off switch and cutover checks, and starts the detached
// checkpoint child. Main and worker sessions both run it (a worker names its cycle in
// its environment). Fire-and-forget: a turn never waits on it.
function spawnCheckpoint(sid) {
  if (/^(off|0|false|no|disabled)$/i.test((process.env.AGENT_ARTIFACT_CHECKPOINT || "").trim())) return
  try {
    const child = spawn(process.env.HEARTING_PYTHON || "python3", [checkpointTrigger, "turn-end", "--harness", "opencode"], {
      cwd: root,
      env: { ...process.env, AGENT_HOME: root },
      detached: true,
      stdio: ["pipe", "ignore", "ignore"],
    })
    child.on("error", () => {})
    child.stdin.on("error", () => {})
    child.stdin.end(JSON.stringify({ sessionID: sid || "" }))
    child.unref()
  } catch {
    // best-effort; a turn never depends on the checkpoint observation
  }
}

// Automatic change record, shared with Claude and Codex (utilities/turn_change_record.py):
// chat.message notes this session's work tree, session.idle compares it, and a turn that
// changed source files where the session holds no route leaves a completed direct route.
// A child session (the task tool's subagent, known from its session.created info) is
// skipped: its work happens inside the parent's turn and is the parent's, as a Claude
// subagent's is. No SDK request is made for this. Fire-and-forget like the checkpoint
// above; the child step applies the shared exemptions and judges the rest.
// `--at` is the event time; a step older than this plugin (AGENT_HOME naming an older
// release) rejects that argument with exit 2, so the same step runs once more without it.
// The skill the `skill` tool loads: V2 names it `id` (https://opencode.ai/docs/skills/#loading),
// V1 `name`.
function skillToolID(toolName, args) {
  if (toolName !== "skill" || !args || typeof args !== "object") return ""
  const value = args.id ?? args.name ?? args.skill
  return typeof value === "string" ? value.trim() : ""
}

function skillReminderKey(sid, skill) {
  return `${sid || ""}\u0000${skill}`
}

// Claude PreToolUse(Skill) SD-11: the shared hook decides (a dispatch-depth-1 conductor about to
// run code-<stage> in-session at standard+ intensity) and only reminds, never denies.
function stageDispatchReminder(skill) {
  if (!skill) return ""
  try {
    const result = spawnSync("sh", [stageDispatchReminderHook, "--skill", skill], {
      cwd: root, env: { ...process.env, AGENT_HOME: root }, encoding: "utf8", timeout: 2000 })
    if (result.status !== 0 || !result.stdout) return ""
    return String(JSON.parse(result.stdout).hookSpecificOutput?.additionalContext || "")
  } catch {
    return ""
  }
}

// The entry capability a generated OpenCode command body starts
// (adapters/opencode/commands/<name>.md, written by sync-native-commands.py).
// A prompt that is still the typed `/autopilot-<name> args` names it directly.
// Both are matched only at the start of the prompt: the same line quoted inside an
// explanation or a code block is not a start.
function commandCapabilityID(prompt) {
  const text = typeof prompt === "string" ? prompt : ""
  const match = /^\s*Use the OpenCode adapter realization of portable capability `(autopilot-[a-z]+)`\./
    .exec(text) || /^\s*\/(autopilot-[a-z]+)(?![\w-])/.exec(text)
  return match ? match[1] : ""
}

const groundingIntensities = ["direct", "quick", "standard", "strong", "thorough", "adversarial"]

// Claude PostToolUse(Skill)/UserPromptSubmit grounding: inline entry-capability work leaves no
// jobs.log row, so the marker gives Fleet its `capability(mode·intensity)` label. The `skill` tool
// carries only the id; mode and intensity come from the command's own arguments line when the turn
// started from a command (structured flags, else the fixed intensity vocabulary, as the Claude
// marker reads Skill args), and only from structured flags in a free prompt.
function recordCapabilityGrounding(sid, skill, cwd, prompt = "") {
  if (!sid || !skill.startsWith("autopilot-") || isWorkerSession()) return
  const args = ["record", "--sid", sid, "--capability", skill, "--cwd", cwd || root]
  const full = typeof prompt === "string" ? prompt : ""
  const commandArgs = /^User arguments from OpenCode: `([^`\n]*)`/m.exec(full)?.[1]
    ?? /^\s*\/autopilot-[a-z]+(?![\w-])[ \t]*(.*)$/s.exec(full)?.[1]
  const text = commandArgs ?? full
  const mode = /--mode[=\s]+([a-z0-9/_,-]+)/.exec(text)?.[1]
  let intensity = /--intensity[=\s]+([a-z]+)/.exec(text)?.[1]
  if (!intensity && commandArgs !== undefined) {
    intensity = (commandArgs.toLowerCase().match(/[a-z]+/g) || [])
      .find((word) => groundingIntensities.includes(word))
  }
  if (mode) args.push("--mode", mode)
  if (intensity && groundingIntensities.includes(intensity)) args.push("--intensity", intensity)
  try {
    const child = spawn("sh", [capabilityGrounding, ...args], {
      cwd: root, env: { ...process.env, AGENT_HOME: root }, detached: true, stdio: "ignore" })
    child.on("error", () => {})
    child.unref()
  } catch {
    // Display evidence only; a skill load never depends on it.
  }
}

// One shared after-step for the `skill` tool, used by the main and worker branches alike.
function afterSkillTool(input, output, cwd, prompt) {
  const toolName = typeof input.tool === "string" ? input.tool : input.tool?.name || ""
  const skill = skillToolID(toolName, input.args || output?.args || {})
  if (!skill) return
  const key = skillReminderKey(input.sessionID, skill)
  const reminder = stageReminderBySkillCall.get(key)
  stageReminderBySkillCall.delete(key)
  if (reminder && typeof output?.output === "string") output.output += "\n" + reminder
  if (input.completed !== false) recordCapabilityGrounding(input.sessionID || "", skill, cwd, prompt)
}

function spawnTurnChangeRecord(phase, sid, cwd, at = (Date.now() / 1000).toFixed(6)) {
  if (!sid || isWorkerSession()) return
  if (sessionInfoById.get(sid)?.parentID || v2SessionInfo.get(sid)?.parentID) return
  try {
    const args = [turnChangeRecord, phase, "--harness", "opencode", "--session", sid,
      "--cwd", cwd || root, ...(at ? ["--at", at] : [])]
    const child = spawn(process.env.HEARTING_PYTHON || "python3", args, {
      cwd: root,
      env: { ...process.env, AGENT_HOME: root },
      detached: true,
      stdio: ["pipe", "ignore", "ignore"],
    })
    child.stdin.on("error", () => {})
    child.stdin.end(JSON.stringify({ hook_event_name: phase === "end" ? "session.idle" : "chat.message" }))
    child.on("error", () => {})
    if (at) child.on("exit", (code) => { if (code === 2) spawnTurnChangeRecord(phase, sid, cwd, "") })
    child.unref()
  } catch {
    // best-effort; a turn never depends on its record
  }
}

function spawnIdleObserver(sid, cwd) {
  if (!sid || isWorkerSession()) return
  try {
    const child = spawn(process.env.HEARTING_PYTHON || "python3", [sessionTidyIdle, "--harness", "opencode", "--detach"], {
      cwd: root,
      env: { ...process.env, AGENT_HOME: root },
      detached: true,
      stdio: ["pipe", "ignore", "ignore"],
    })
    child.on("error", () => {})
    child.stdin.on("error", () => {})
    child.stdin.end(JSON.stringify({ event: "session.idle", session_id: sid, cwd: cwd || root }))
    child.unref()
  } catch {
    // Optional idle observation never delays summary, checkpoint or peer delivery.
  }
}

// Pane-header identity, shared with Claude and Codex (tools/fleet/herdr_projection.py).
// OpenCode has no user-configurable status line, so the pane header is the only place
// this session can say which session it is -- and it must say it in the same shape the
// other two harnesses do. Fire-and-forget: a turn never waits on a display projection.
function sdkResponseData(result) {
  if (!result || typeof result !== "object" || result.error != null || result.response?.ok === false) return null
  return Object.hasOwn(result, "data") ? result.data : result
}

// Herdr's pane, else the tmux pane this TUI runs in. Either is only a hint: the
// projector's may_report proves the foreground runtime there before any header.
function paneHint() {
  const herdr = process.env.HERDR_PANE_ID || ""
  if (herdr) return herdr
  const tmux = process.env.TMUX_PANE || ""
  return process.env.TMUX && /^%[0-9]+$/.test(tmux) ? tmux : ""
}

function runCompactHook(action, payload = {}) {
  try {
    const result = spawnSync(process.env.HEARTING_PYTHON || "python3", [path.join(root, "utilities", "worker-state-hook.py"),
      action, "--harness", "opencode"], {
      cwd: root, env: { ...process.env, AGENT_HOME: root }, input: JSON.stringify(payload),
      encoding: "utf8", timeout: action === "runtime-status" ? 750 : 4000, killSignal: "SIGKILL",
    })
    return result.status === 0 ? (result.stdout || "").trim() : ""
  } catch { return "" }
}

function observeCompactRuntimeStatus(ctx, sid, status) {
  if (!sid || isWorkerSession() || isCompactSubSession()) return
  const normalized = String(status || "").toLowerCase()
  if (!normalized) return
  const observedAt = Date.now()
  runtimeStatusBySession.set(sid, { status: normalized, observedAt })
  recordNativeTurnStatus(ctx, sid, normalized)

}

function recordNativeTurnStatus(ctx, sid, status) {
  // The reader keys the record by the same pane hint: Herdr's pane, else this TUI's tmux pane.
  const pane = paneHint()
  const endpoint = process.env.AGENT_HERDR_SESSION || "default"
  const origin = paneNativeOrigin
  const binding = paneContexts.get(ctx)
  const generation = paneProjectionGeneration
  if (!sid || isWorkerSession() || isCompactSubSession()
      || !binding?.active || binding.generation !== generation || paneOwningContext !== ctx
      || !origin || origin.state === "invalidated" || !pendingPeerRoot(ctx, sid)
      || !sameNativePaneContext(ctx)) return
  const identity = contextPolicyProcess()
  if (!pane || !identity || !Number.isInteger(identity.pid) || identity.pid <= 1
      || !/^\d+$/.test(String(identity.start || ""))
      || identity.pid !== origin.pid || String(identity.start) !== String(origin.start)) return
  const lower = String(status || "").toLowerCase()
  const normalized = lower === "idle" ? "idle"
    : ["active", "busy", "pending", "retry", "running", "streaming", "working"].includes(lower) ? "working"
      : lower === "blocked" ? "blocked" : "unknown"
  try {
    spawnSync(process.env.HEARTING_PYTHON || "python3", [path.join(root, "utilities", "herdr_observation.py"), "record-native-turn"], {
      cwd: root, env: { ...process.env, AGENT_HOME: root },
      input: JSON.stringify({ endpoint, pane, harness: "opencode", session_id: sid,
        pid: identity.pid, pid_start: String(identity.start), status: normalized,
        observed_at: Date.now() / 1000 }),
      encoding: "utf8", timeout: 750, killSignal: "SIGKILL",
    })
  } catch {}
}


function compactInfoTime(info) {
  const value = Number(info?.time?.created || info?.time?.updated || 0)
  return value > 0 && value < 1e12 ? value * 1000 : value
}

function completedSummary(rows, sid) {
  if (!Array.isArray(rows)) return null
  return rows.map((row) => row?.info)
    .filter((info) => info?.sessionID === sid && info.role === "assistant" && info.summary === true
      && info.finish && !info.error)
    .sort((a, b) => compactInfoTime(b) - compactInfoTime(a)
      || String(b.id || "").localeCompare(String(a.id || "")))[0] || null
}

async function compactSessionInfo(ctx, sid, parentOptional = false) {
  const known = sessionInfoById.get(sid)
  if (known?.id === sid && (parentOptional || Object.hasOwn(known, "parentID"))) return known
  if (typeof ctx.client?.session?.get !== "function") return null
  const controller = new AbortController()
  let timer
  try {
    const result = await Promise.race([
      ctx.client.session.get({ path: { id: sid }, query: { directory: baseDir(ctx) }, signal: controller.signal }),
      new Promise((resolve) => { timer = setTimeout(() => { controller.abort(); resolve(null) }, 750) }),
    ])
    const info = sdkResponseData(result)
    if (!info || info.id !== sid || (!parentOptional && !Object.hasOwn(info, "parentID"))) return null
    sessionInfoById.set(sid, info)
    return info
  } catch { return null } finally { clearTimeout(timer) }
}

async function compactMessages(ctx, sid) {
  if (typeof ctx.client?.session?.messages !== "function") return null
  const controller = new AbortController()
  let timer
  try {
    return await Promise.race([
      ctx.client.session.messages({ path: { id: sid },
        query: { directory: baseDir(ctx), limit: 64 }, signal: controller.signal }),
      new Promise((resolve) => { timer = setTimeout(() => { controller.abort(); resolve(null) }, 1000) }),
    ]).then(sdkResponseData)
  } catch { return null } finally { clearTimeout(timer) }
}

// A declared sub-session keeps its fail-closed worker ledger flush/re-anchor
// (runWorkerState throws); everything below is the main-session compact tidy.
function isCompactSubSession() {
  return process.env.AGENT_DISPATCH_STAGE_AUTHORITY === "0" || Boolean(process.env.AGENT_DISPATCH_SUBSESSION_ID)
}

async function beforeCompact(ctx, input, output, worker = false) {
  if (isCompactSubSession()) { runWorkerState("compact-before", input || {}); return }
  // Native summaries receive no main-session tidy instructions; the shared hook
  // prints at most the declared reply language, for a main session only.
  const sid = input?.sessionID || ""
  if (!sid || worker || isWorkerSession()) return
  const info = await compactSessionInfo(ctx, sid)
  if (info?.parentID) return
  const line = runCompactHook("compact-before", { sessionID: sid, cwd: baseDir(ctx), worker: false })
  if (!line) return
  if (!Array.isArray(output.context)) output.context = []
  if (!output.context.includes(line)) output.context.push(line)
}

async function afterCompact(ctx, event) {
  const sid = event?.properties?.sessionID || ""
  if (isCompactSubSession()) { runWorkerState("compact-after", event || {}); return }
  if (!sid || isWorkerSession()) return
  const info = await compactSessionInfo(ctx, sid)
  if (info?.parentID) return
  const result = runCompactHook("compact-after", { sessionID: sid, cwd: baseDir(ctx), worker: false })
  // Compaction is a new observation boundary. Recheck the existing native SDK
  // instead of retaining the card turn's cached busy status until another event.
  if (pendingPeerStatus.get(sid) === "working") pendingPeerStatus.delete(sid)
  await pendingPeerDelivery(ctx, sid)
  try {
    const emitted = JSON.parse(result || "{}")
    if (emitted.systemMessage) {
      showContextAlert(ctx, emitted.systemMessage)
      commitDeferred(sessionTidy, "_apply-deferred", emitted.deferredConsumed)
    }
  } catch {}
}


// One native launch event and one publisher belong to this module/process, not
// to a directory-scoped plugin constructor. worker.reload recreates those contexts.
function nativePaneSelector(argv) {
  if (!Array.isArray(argv) || !argv.length || path.basename(argv[0]) !== "opencode") return null
  const values = new Set(["--model", "-m", "--prompt", "--agent", "--port", "--hostname",
    "--mdns-domain", "--cors", "--log-level"])
  const booleans = new Set(["--continue", "-c", "--fork", "--auto", "--yolo",
    "--dangerously-skip-permissions", "--mdns", "--print-logs"])
  const commands = new Set(["run", "serve", "attach", "web", "auth", "agent", "models",
    "stats", "export", "import", "session", "upgrade", "uninstall", "mcp", "acp", "debug", "completion"])
  let sid = null, positional = 0, ended = false
  for (let i = 1; i < argv.length; i++) {
    const arg = argv[i]
    if (typeof arg !== "string" || /[\x00-\x1f\x7f]/.test(arg)) return null
    if (arg === "--" && !ended) { ended = true; continue }
    if (ended || !arg.startsWith("-")) {
      if (++positional > 1 || (!ended && commands.has(arg))) return null
      continue
    }
    const equal = arg.indexOf("=")
    const key = equal < 0 ? arg : arg.slice(0, equal)
    let value = equal < 0 ? undefined : arg.slice(equal + 1)
    if (key === "--session" || key === "-s" || values.has(key)) {
      if (value === undefined) {
        value = argv[++i]
        // yargs leaves a following option in the option stream. Treat that
        // ambiguous separated value as unavailable; explicit = values remain literal.
        if (typeof value !== "string" || value.startsWith("-")) return null
      }
      if (typeof value !== "string" || /[\x00-\x1f\x7f]/.test(value)) return null
      if (key === "--session" || key === "-s") {
        if (sid !== null || !/^ses_[A-Za-z0-9]+$/.test(value) || value.length > 256) return null
        sid = value
      }
      continue
    }
    if (key === "--no-continue" || key === "--no-fork" || key === "--no-mdns") {
      if (value !== undefined) return null
      continue
    }
    if (!booleans.has(key)) return null // Unknown/mini/command grammar has no selector fallback.
    if (value === undefined && ["true", "false"].includes(argv[i + 1])) value = argv[++i]
    if (value !== undefined && !["true", "false"].includes(value)) return null
    if (["--continue", "-c", "--fork"].includes(key) && value !== "false") return null
  }
  return sid
}

function readPaneProc(file, limit) {
  const fd = openSync(file, "r")
  try {
    const data = Buffer.alloc(limit + 1)
    const bytes = readSync(fd, data, 0, data.length, null)
    if (bytes > limit) throw new Error("native origin unavailable")
    return data.subarray(0, bytes)
  } finally { closeSync(fd) }
}

function ownNativePaneOrigin() {
  try {
    const command = readPaneProc("/proc/self/cmdline", 32768)
    if (!command.length || command.at(-1) !== 0) return null
    const argv = command.toString("utf8").slice(0, -1).split("\0")
    const sid = nativePaneSelector(argv)
    // A fresh bare TUI launch carries no session selector at all (and is not
    // a resume/attach/mini invocation): it owns no argv identity, but its
    // lifecycle can still carry the TUI entry's own selection record below.
    const bare = !sid && argv.length > 0 && path.basename(argv[0]) === "opencode"
      && !argv.some(arg => typeof arg === "string" && (arg === "--session" || arg === "-s"
        || arg.startsWith("--session=") || arg === "--continue" || arg === "-c"
        || arg === "--fork" || arg === "--mini"))
    if (!sid && !bare) return null
    const stat = readPaneProc("/proc/self/stat", 4096).toString("utf8")
    const split = stat.lastIndexOf(") ")
    const start = stat.slice(split + 2).trim().split(/\s+/)[19]
    if (split < 0 || Number(stat.slice(0, stat.indexOf(" ("))) !== process.pid || !/^\d+$/.test(start)) return null
    return { pid: process.pid, start, sid, bare, directory: realpathSync("/proc/self/cwd"), state: "pending" }
  } catch { return null }
}

function sameNativePaneContext(ctx) {
  const origin = paneNativeOrigin
  if (!origin || origin.state !== "pending" || origin.pid !== process.pid) return false
  try {
    const stat = readPaneProc("/proc/self/stat", 4096).toString("utf8")
    const split = stat.lastIndexOf(") ")
    const start = stat.slice(split + 2).trim().split(/\s+/)[19]
    return split >= 0 && String(start) === String(origin.start)
      && realpathSync(ctx.directory) === origin.directory
  } catch { return false }
}

let paneNativeOrigin // undefined means not yet read; null is unsupported, never SDK-filled.
const paneContexts = new WeakMap()
let paneOwningContext = null
let panePublisherSlot = null

function registerPaneContext(ctx) {
  if (paneContexts.has(ctx)) return paneContexts.get(ctx)
  if (paneNativeOrigin === undefined) paneNativeOrigin = ownNativePaneOrigin()
  let ownsOrigin = false
  try { ownsOrigin = !!paneNativeOrigin && realpathSync(ctx.directory) === paneNativeOrigin.directory } catch {}
  const binding = { active: true, ownsOrigin, refreshPending: false, originObserved: false,
    generation: null, startupTimer: null, startupQueued: false, startupScheduled: false,
    startupRunning: false }
  paneContexts.set(ctx, binding)
  if (ownsOrigin) {
    if (paneOwningContext) {
      const preserveOrigin = sameNativePaneContext(paneOwningContext) && sameNativePaneContext(ctx)
      retirePaneContext(paneOwningContext, preserveOrigin)
    }
    paneOwningContext = ctx
    paneProjectionGeneration++
    binding.generation = paneProjectionGeneration
    paneProjectionRetryAt.delete(paneNativeOrigin.sid)
  }
  return binding
}

function retirePaneContext(ctx, preserveOrigin = false) {
  const binding = paneContexts.get(ctx)
  if (!binding) return
  if (binding.startupTimer !== null) {
    clearTimeout(binding.startupTimer)
    binding.startupTimer = null
    binding.startupQueued = false
  }
  binding.active = false
  if (paneOwningContext === ctx) {
    paneProjectionGeneration++
    paneOwningContext = null
    if (paneNativeOrigin?.state === "pending" && !preserveOrigin) paneNativeOrigin.state = "invalidated"
  }
  // A live publisher survives disposal. Closing its observer is not child exit.
}

function invalidatePaneOrigin(sid) {
  if (paneNativeOrigin?.sid === sid) {
    const binding = paneOwningContext && paneContexts.get(paneOwningContext)
    if (binding?.startupTimer !== null && binding?.startupTimer !== undefined) {
      clearTimeout(binding.startupTimer)
      binding.startupTimer = null
      binding.startupQueued = false
    }
    paneNativeOrigin.state = "invalidated"
    paneProjectionGeneration++
  }
}

function releasePanePublisher(slot) {
  if (panePublisherSlot === slot) panePublisherSlot = null
}

function peerIdentityLog(ctx, stage, reason, extra = {}) {
  try {
    if (typeof ctx?.client?.app?.log === "function") {
      const metadata = { ...extra }
      if (Object.hasOwn(metadata, "sessionID") && (typeof metadata.sessionID !== "string"
          || metadata.sessionID.length > 256 || /[\x00-\x1f\x7f]/.test(metadata.sessionID))) {
        delete metadata.sessionID
        metadata.sessionIDInvalid = true
      }
      Promise.resolve(ctx.client.app.log({ body: { service: "hearting-peer-identity",
        level: "info", message: "hearting-peer-identity",
        // OpenCode's host logger drops service; retain a fixed source in extra.
        extra: { module: "hearting-peer-identity", stage, reason, ...metadata },
      }})).catch(() => {})
    }
  } catch { /* Observation never gates an existing callback or publication. */ }
}

const paneCallbackObservedAt = new Map()
function observePaneCallback(ctx, callback, sid) {
  const key = callback + ":" + (typeof sid === "string" ? sid.slice(0, 256) : "invalid")
  const now = Date.now()
  if (now < (paneCallbackObservedAt.get(key) || 0)) return
  if (paneCallbackObservedAt.size >= 128) paneCallbackObservedAt.delete(paneCallbackObservedAt.keys().next().value)
  paneCallbackObservedAt.set(key, now + 10000)
  const reason = !sid ? "callback-no-session" : isWorkerSession() ? "callback-worker"
    : !paneHint() ? "callback-no-pane" : "callback-entry"
  peerIdentityLog(ctx, "callback", reason, { callback, sessionID: sid })
}

function publisherErrorFields(error) {
  const text = (value, limit) => {
    if (typeof value !== "string") return undefined
    let result = "", bytes = 0
    for (const char of value.replace(/[\x00-\x1f\x7f]/g, " ")) {
      const size = Buffer.byteLength(char, "utf8")
      if (bytes + size > limit) break
      result += char; bytes += size
    }
    return result
  }
  try {
    const fields = {}
    const code = Number.isInteger(error?.code) && error.code >= -2147483648 && error.code <= 2147483647
      ? error.code : text(error?.code, 64)
    const message = text(error?.message, 256)
    if (code !== undefined) fields.errorCode = code
    if (message !== undefined) fields.errorMessage = message
    if (Number.isInteger(error?.errno) && error.errno >= -2147483648 && error.errno <= 2147483647) {
      fields.errorErrno = error.errno
    }
    return fields
  } catch { return {} }
}

function publisherObservation(output) {
  if (typeof output !== "string" || Buffer.byteLength(output, "utf8") > 1024) throw new Error("invalid observation")
  const row = JSON.parse(output)
  const reasons = ["herdr-unavailable", "pane-unavailable", "guard-refused", "report-attempts-finished"]
  const statuses = ["not-attempted", "skipped", "exit0", "nonzero", "timeout", "spawn-error"]
  const keys = ["schema", "reason", "session_report", "metadata_report", "session_report_rc", "metadata_report_rc"]
  if (!row || row.schema !== "hearting-pane-observation-v1" || !reasons.includes(row.reason)
      || !statuses.includes(row.session_report) || !statuses.includes(row.metadata_report)
      || Object.keys(row).some(key => !keys.includes(key))) throw new Error("invalid observation")
  const extra = { sessionReport: row.session_report, metadataReport: row.metadata_report }
  for (const key of ["session_report_rc", "metadata_report_rc"]) {
    if (Object.hasOwn(row, key)) {
      if (!Number.isInteger(row[key]) || row[key] < -128 || row[key] > 255) throw new Error("invalid rc")
      extra[key] = row[key]
    }
  }
  return { reason: row.reason, extra }
}

function observePanePublisher(child, ctx, sid, generation, onSpawnError = () => {}) {
  let output = "", bytes = 0, finished = false
  const finish = (reason, extra = {}) => {
    if (finished) return
    finished = true
    clearTimeout(timer)
    child.stdout?.destroy()
    if (generation !== paneProjectionGeneration) {
      peerIdentityLog(ctx, "publisher", "publisher-stale-observation", { sessionID: sid })
    } else {
      peerIdentityLog(ctx, "publisher", reason, { sessionID: sid, ...extra })
    }
  }
  // Bound the observation, not the existing helper's execution.
  const timer = setTimeout(() => finish("publisher-observation-timeout"), 5000)
  timer.unref?.()
  child.stdout?.setEncoding("utf8")
  child.stdout?.on("error", () => finish("publisher-observation-read-error"))
  child.stdout?.on("data", chunk => {
    if (finished) return
    bytes += Buffer.byteLength(chunk, "utf8")
    if (bytes > 1024) { output = ""; finish("publisher-observation-overflow"); return }
    output += chunk
  })
  child.on("error", error => {
    const extra = publisherErrorFields(error)
    if (finished) peerIdentityLog(ctx, "publisher", "publisher-spawn-error", { sessionID: sid, ...extra })
    else finish("publisher-spawn-error", extra)
    onSpawnError()
  })
  child.on("close", code => {
    if (finished) return
    const extra = { sessionID: sid, publisherRc: Number.isInteger(code) ? code : null }
    if (code !== 0) {
      finish("publisher-exit-error", extra)
      return
    }
    try {
      const observation = publisherObservation(output)
      finish(observation.reason, { ...extra, ...observation.extra })
    } catch { finish("publisher-observation-invalid", extra) }
  })
}

// OpenCode 2's Promise plugin API is distinct from the V1 returned hook map.
// The object shape intentionally exposes both entrypoints: V1 invokes `server`,
// while V2 registers only `setup`. Plugin.define is an identity constructor in
// the pinned V2 implementation, so this default object is its portable result.
async function responsePrefix(response, cap = 64 * 1024) {
  let reader
  let timer
  try {
    reader = response.clone().body?.getReader()
    if (!reader) return new Uint8Array()
    const deadline = new Promise((resolve) => {
      timer = setTimeout(() => resolve({ done: true }), 1000)
    })
    const chunks = []
    let size = 0
    while (size < cap) {
      const { done, value } = await Promise.race([reader.read(), deadline])
      if (done) break
      const part = value.subarray(0, cap - size)
      chunks.push(part)
      size += part.byteLength
      if (part.byteLength !== value.byteLength) break
    }
    const merged = new Uint8Array(size)
    let offset = 0
    for (const part of chunks) { merged.set(part, offset); offset += part.byteLength }
    return merged
  } catch { return new Uint8Array() }
  finally {
    clearTimeout(timer)
    // Cancelling a tee branch may wait for the runtime's original consumer.
    try { void reader?.cancel().catch(() => {}) } catch {}
  }
}

function v2ContextSelection(file, sid) {
  let fd
  try {
    const match = path.basename(file).match(/^([1-9]\d*)-([1-9]\d*)\.json$/)
    if (!match || typeof sid !== "string" || !sid || sid.length > 256
        || /[\x00-\x1f\x7f]/.test(sid)) return null
    const pid = Number(match[1]), start = match[2]
    if (!Number.isSafeInteger(pid) || pid <= 1) return null
    fd = openSync(file, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK)
    const before = fstatSync(fd, { bigint: true })
    if (!before.isFile() || before.uid !== BigInt(process.getuid()) || before.size > 1024n) return null
    const bytes = Buffer.alloc(1025)
    const length = readSync(fd, bytes, 0, bytes.length, 0)
    const generation = info => [info.dev, info.ino, info.mode, info.uid, info.size,
      info.mtimeNs, info.ctimeNs].join(":")
    const stamp = generation(before)
    if (BigInt(length) !== before.size || stamp !== generation(fstatSync(fd, { bigint: true }))
        || stamp !== generation(lstatSync(file, { bigint: true }))) return null
    const row = JSON.parse(bytes.subarray(0, length).toString("utf8"))
    if (row?.schema !== "hearting-tui-selection-v1" || row.pid !== pid
        || !(typeof row.start === "string" || Number.isSafeInteger(row.start))
        || String(row.start) !== start || row.sessionID !== sid) return null
    const stat = readFileSync(`/proc/${pid}/stat`, "utf8")
    const close = stat.lastIndexOf(") ")
    if (close < 0) return null
    const fields = stat.slice(close + 2).trim().split(/\s+/)
    if (["Z", "X", "x"].includes(fields[0]) || fields[19] !== start) return null
    return { file, pid, start, generation: stamp }
  } catch { return null }
  finally { if (fd !== undefined) closeSync(fd) }
}

function v2ContextSelections(sid) {
  try {
    const env = process.env || {}
    const base = env.XDG_STATE_HOME || (env.HOME ? path.join(env.HOME, ".local", "state") : "")
    if (!base || !path.isAbsolute(base)) return []
    const directory = path.join(base, "hearting", "tui-identity")
    return readdirSync(directory).flatMap(name => {
      const selected = v2ContextSelection(path.join(directory, name), sid)
      return selected ? [selected] : []
    })
  } catch { return [] }
}

async function v2ContextModel(ctx, ref) {
  let timer
  try {
    if (typeof ref.providerID !== "string" || !ref.providerID
        || typeof ref.id !== "string" || !ref.id || typeof ctx.model?.list !== "function") return ref
    const directory = realpathSync(ctx.location.directory)
    const result = await Promise.race([ctx.model.list({ location: ctx.location }),
      new Promise(resolve => { timer = setTimeout(() => resolve(null), 1000) })])
    if (result?.error || realpathSync(result?.location?.directory) !== directory
        || !Array.isArray(result?.data)) return ref
    const matches = result.data.filter(row => row?.providerID === ref.providerID && row?.id === ref.id)
    if (matches.length !== 1) return ref
    const selected = matches[0], limit = selected.limit
    if (typeof selected.modelID !== "string" || selected.enabled !== true
        || !["active", "alpha", "beta", "deprecated"].includes(selected.status)
        || !limit || ![limit.context, limit.output].every(value => Number.isSafeInteger(value) && value >= 0)
        || limit.input != null && !(Number.isSafeInteger(limit.input) && limit.input >= 0)) return ref
    return { ...ref, limit: { context: limit.context, input: limit.input, output: limit.output } }
  } catch { return ref }
  finally { clearTimeout(timer) }
}

// Bounded diagnostics for a V2 service: one JSONL file per service process under
// the user's state root, capped so a long-lived service cannot grow it without end.
const V2_DIAGNOSTIC_LIMIT = 2 * 1024 * 1024
let v2DiagnosticBytes = 0
function v2DiagnosticLog(input) {
  try {
    if (v2DiagnosticBytes >= V2_DIAGNOSTIC_LIMIT) return
    const home = process.env.HOME || ""
    const base = process.env.XDG_STATE_HOME || (home ? path.join(home, ".local", "state") : "")
    if (!base) return
    const directory = path.join(base, "hearting", "opencode-plugin-log")
    const line = JSON.stringify({ at: new Date().toISOString(), pid: process.pid, ...(input?.body || {}) }) + "\n"
    mkdirSync(directory, { recursive: true, mode: 0o700 })
    appendFileSync(path.join(directory, `${process.pid}.jsonl`), line, { mode: 0o600 })
    v2DiagnosticBytes += Buffer.byteLength(line)
  } catch { /* Diagnostics never affect a callback. */ }
}

// Is this the registered dispatch's own `opencode run --standalone` process? The shared service
// can inherit the marker from the shell that first started it, so its own pid excludes it.
function registeredWorkerProcess() {
  return process.env.AGENT_DISPATCH_REGISTERED_WORKER === "1" && !sharedServiceProcess()
}

// Every start of the shared service resumes the sessions still marked as working, so a worker that
// died, was cancelled, or is still running here would run again outside Hearting. A child process
// clears the mark: a synchronous write here could wait on a transaction this event loop holds.
// A mark that stayed (a locked database, a slow host) is tried again at the next model request.
function releaseRestartClaim(sessionID) {
  restartClaimsReleased.add(sessionID)
  return new Promise((resolve) => {
    let output = "", timer
    const finish = (problem) => {
      clearTimeout(timer)
      if (problem) {
        restartClaimsReleased.delete(sessionID)
        v2DiagnosticLog({ body: { service: "hearting", level: "warn",
          message: "worker-restart-claim-kept", extra: { sessionID, problem } } })
      }
      resolve()
    }
    try {
      const child = spawn(process.env.HEARTING_PYTHON || "python3", [path.join(root, "utilities", "opencode_runtime.py"),
        "release-restart-claim", "--session", sessionID],
      { cwd: root, env: { ...process.env, AGENT_HOME: root }, stdio: ["ignore", "pipe", "ignore"] })
      timer = setTimeout(() => { try { child.kill("SIGKILL") } catch {} }, 5000)
      child.on("error", (error) => finish(String(error?.code || error)))
      child.stdout.on("data", (chunk) => { output += chunk })
      child.on("close", () => finish(/"state":"(released|absent)"/.test(output) ? "" : output.trim() || "no-result"))
    } catch (error) { finish(String(error?.code || error)) }
  })
}

async function setupOpenCodeV2(ctx) {
  const controller = new AbortController()
  const contextObservations = new Map()
  const publishContext = observation => {
    if (controller.signal.aborted || contextObservations.get(observation.sessionID) !== observation
        || !observation.contextRequest || !observation.resolved) return
    for (const selected of observation.selections) {
      const current = v2ContextSelection(selected.file, observation.sessionID)
      if (current?.generation !== selected.generation) continue
      writeContextPolicy(observation, {}, { pid: selected.pid, start: selected.start })
    }
  }
  const retireContext = observation => {
    if (!observation?.sessionID || observation.worker) return
    // Retire the object too: a pending model lookup must not publish after a
    // later step/gap. If selection disappeared the old file stays untouched;
    // the reader's independent native sequence check rejects that retained file.
    contextObservations.set(observation.sessionID, { eventSeq: observation.eventSeq })
    const unknown = { ...observation, contextRequest: null,
      model: { providerID: observation.model?.providerID, id: observation.model?.id } }
    for (const selected of observation.selections || []) {
      const current = v2ContextSelection(selected.file, observation.sessionID)
      if (current?.generation === selected.generation) {
        writeContextPolicy(unknown, {}, { pid: selected.pid, start: selected.start })
      }
    }
  }
  // One marker per live registration. It invalidates an in-flight peer
  // read, even if the session becomes idle or is restored in the meantime.
  const armedSessions = new Map()
  const noteArchive = entry => { if (entry) entry.lastArchive = Symbol() }
  const sessionInfo = async (sessionID) => {
    if (!sessionID || typeof ctx.session?.get !== "function") return null
    try {
      const entry = armedSessions.get(sessionID)
      const result = await ctx.session.get({ sessionID })
      const value = result?.data ?? result
      if (value && typeof value === "object") {
        if (value.id === sessionID && value.time?.archived) noteArchive(entry)
        v2SessionInfo.set(sessionID, value)
        return value
      }
    } catch {}
    return v2SessionInfo.get(sessionID) || null
  }
  const markSession = async (sessionID, agent) => {
    const info = await sessionInfo(sessionID)
    const title = String(info?.title || "")
    const selectedAgent = String(agent || info?.agent || "")
    if (title.startsWith("hearting-worker-") || selectedAgent.startsWith("hearting-")) {
      v2WorkerSessions.add(sessionID)
    }
    if (title.startsWith("hearting-worker-att-") && !info?.parentID && !info?.parent_id) {
      v2ContractSessions.add(sessionID)
    } else {
      v2ContractSessions.delete(sessionID)
    }
    return info
  }
  const withSession = (sessionID, work) => v2ActiveSession.run(sessionID || "", async () => {
    const info = await markSession(sessionID)
    return work(info)
  })
  // OpenCode 2.0.32 runs tool.execute.before before shell.create.before and
  // inserts OPENCODE_SESSION_ID only after the shell hooks return. Pair the
  // exact command with its session while both are in flight; a command string
  // two sessions are waiting on stays empty (poll-fallback) instead of guessing.
  const shellCommands = new Map()
  const rememberShellCommand = (command, sessionID) => {
    if (!command || !sessionID) return
    const sessions = shellCommands.get(command) || new Set()
    sessions.add(sessionID)
    shellCommands.set(command, sessions)
  }
  const takeShellCommandSession = (command) => {
    if (typeof command !== "string" || !command) return null
    const sessions = shellCommands.get(command)
    if (!sessions) return null
    if (sessions.size !== 1) return ""
    const [sessionID] = sessions
    shellCommands.delete(command)
    return sessionID
  }
  const forgetShellCommand = (command, sessionID) => {
    if (typeof command !== "string" || !command) return
    const sessions = shellCommands.get(command)
    if (!sessions) return
    sessions.delete(sessionID)
    if (!sessions.size) shellCommands.delete(command)
  }
  const sessionPrompt = async ({ path: target, body }) => {
    const sessionID = target?.id
    const text = (body?.parts || []).map((part) => part?.text || "").filter(Boolean).join("\n")
    if (!sessionID || !text || typeof ctx.session?.prompt !== "function") return { error: true }
    try {
      // 2.0.32 PromptInput carries the text at the top level.
      await ctx.session.prompt({ sessionID, text, delivery: "steer" })
      return { error: null, response: { ok: true } }
    } catch (error) {
      return { error, response: { ok: false } }
    }
  }
  const sessionMessages = async ({ path: target, sessionID } = {}) => {
    const sid = sessionID || target?.id
    if (!sid || typeof ctx.session?.context !== "function") return { error: true }
    try {
      const result = await ctx.session.context({ sessionID: sid })
      const rows = result?.data ?? result
      if (result?.error || !Array.isArray(rows)) return { error: true }
      return { data: rows.flatMap((row) => row?.type === "user" && typeof row.text === "string"
        ? [{ info: { id: row.id, sessionID: sid, role: "user", time: row.time },
            parts: [{ type: "text", text: row.text }] }]
        : []), response: { ok: true, status: 200 } }
    } catch { return { error: true } }
  }
  // V2 gives a server plugin no toast call. Its documented way to a window is a plugin RPC
  // event (https://opencode.ai/docs/build/plugins/rpc); the installed terminal plugin
  // (tui/hearting-tui-identity.ts) shows it in the window on that session. No window, no
  // subscriber: the event is dropped.
  let notices = null
  try {
    notices = await ctx.rpc?.register({ id: "hearting", methods: {}, events: { notice: { schema: {
      type: "object", required: ["sessionID", "message"], properties: {
        sessionID: { type: "string" }, message: { type: "string" },
        variant: { type: "string" }, duration: { type: "number" } } } } } }, {})
  } catch { /* A runtime without plugin RPC shows no notice. */ }
  const legacyContext = {
    ...ctx,
    nativeHost: "v2",
    directory: ctx.location?.directory || "",
    client: {
      session: {
        get: async ({ path: target, sessionID }) => {
          // Admission uses a fresh native read, never sessionInfo's display cache.
          const result = await ctx.session.get({ sessionID: sessionID || target?.id })
          if (result?.error) return { error: result.error }
          return { data: result?.data ?? result, response: { ok: true, status: 200 } }
        },
        // No session list here: the v2.0.32 plugin ctx has no session.list (its session
        // keys are hook/create/get/remove/switchAgent/switchModel/prompt/generate/
        // command/compact/synthetic/interrupt/update/move/wait/context), and rearm
        // enumerates owed peer recipients from the pending store itself (see
        // peerRowCandidates), so nothing in the carrier reads a native list.
        wait: async ({ sessionID: sid }) => {
          // V2 has no session.status query. Its exact session.wait resolves
          // only after native execution is idle; the common carrier bounds it.
          if (!sid || !pendingPeerRoot(legacyContext, sid)
              || typeof ctx.session?.wait !== "function") throw new Error("native-idle-unavailable")
          const controller = new AbortController()
          const timer = setTimeout(() => controller.abort(), 1000)
          try {
            const result = await ctx.session.wait({ sessionID: sid }, { signal: controller.signal })
            if (result?.error || controller.signal.aborted) throw new Error("native-idle-unavailable")
          } finally { clearTimeout(timer) }
        },
        // V2 exposes the post-compaction user messages as session.context.
        messages: sessionMessages,
        promptAsync: sessionPrompt,
      },
      // V2 hands plugins no host logger (ctx.app carries name/version/channel
      // only), so carrier diagnostics go to a bounded per-process file instead.
      app: { log: (input) => typeof ctx.app?.log === "function" ? ctx.app.log(input) : v2DiagnosticLog(input) },
      tui: { showToast: async ({ body }) => notices?.events.emit("notice",
        { ...body, sessionID: v2ActiveSession.getStore() || "" }) },
      permission: ctx.permission,
      project: ctx.project,
    },
  }
  // An arm belongs to this plugin instance and this lifetime of the session.
  legacyContext.armedSessions = armedSessions
  legacyContext.deliverySignal = controller.signal
  registerPaneContext(legacyContext)
  const hooks = await AgentHarnessGuards(legacyContext, { initialize: false })

  await ctx.tool.hook("execute.before", async (event) => {
    const command = event.tool === "shell" && typeof event.input?.command === "string"
      ? event.input.command : ""
    if (command) rememberShellCommand(command, event.sessionID)
    // A background subagent of a headless worker ends with that process, and the shared service
    // would resume it and then its parent; run it in the foreground.
    if (event.tool === "subagent" && event.input?.background && registeredWorkerProcess()) {
      event.input.background = false
    }
    try {
      await withSession(event.sessionID, async () => {
        const input = { tool: event.tool, sessionID: event.sessionID }
        const output = { args: event.input || {} }
        await hooks["tool.execute.before"]?.(input, output)
      })
    } catch (error) {
      if (command) forgetShellCommand(command, event.sessionID)
      throw error
    }
  })
  await ctx.tool.hook("execute.after", async (event) => {
    const command = event.tool === "shell" && typeof event.input?.command === "string"
      ? event.input.command : ""
    if (command) forgetShellCommand(command, event.sessionID)
    await withSession(event.sessionID, async () => {
      const content = event.status === "completed" ? event.result?.content : []
      // V2 carries the tool's own metadata on the result (the question tool's `answers`, the
      // same shape V1 hands `tool.execute.after`); keep it so the shared hook reads one shape.
      const metadata = event.status === "completed" && event.result?.metadata
        && typeof event.result.metadata === "object" ? { ...event.result.metadata } : {}
      // The V2 shell tool reports its exit status in `result.output.exit` (2.0.32: a failed
      // command is a completed result with exit 128), where V1 used `metadata.exit`.
      const shellExit = event.status === "completed" ? event.result?.output?.exit : undefined
      if (event.tool === "shell" && Number.isInteger(shellExit) && !Number.isInteger(metadata.exit)) {
        metadata.exit = shellExit
      }
      const output = { output: Array.isArray(content)
        ? content.map((part) => part?.text || "").filter(Boolean).join("\n") : "",
        metadata: event.status === "error" ? { exit: 1 } : metadata }
      const originalText = output.output
      if (v2WorkerSessions.has(event.sessionID)) {
        // A worker keeps only the shared contract's observations: the spec-read record
        // (as the general hook below does for `read`) and the spec-sync nudge.
        if (event.tool === "read" && event.status === "completed") {
          const args = event.input || {}
          const readFile = normalizeFile(ctx, args.filePath || args.path || args.file)
          if (readFile) collectPreflight("read", [readFile, event.sessionID || "opencode-plugin"])
        }
        await appendSpecSyncNudge(ctx, { tool: event.tool, sessionID: event.sessionID, args: event.input || {} }, output, root)
        afterSkillTool({ tool: event.tool, sessionID: event.sessionID, args: event.input || {},
          completed: event.status === "completed" }, output, baseDir(ctx))
      } else {
        // Only a completed result with native content carries appended text back
        // to the model (an error result keeps its own error); tell the shared hook.
        await hooks["tool.execute.after"]?.(
          { tool: event.tool, sessionID: event.sessionID, args: event.input || {},
            completed: event.status === "completed",
            peerContext: event.status === "completed" && Array.isArray(content) }, output)
      }
      if (event.status === "completed" && Array.isArray(content) &&
          output.output.startsWith(originalText) && output.output.length > originalText.length) {
        // V2 consumes the native result, not the legacy adapter's temporary string.
        const text = output.output.slice(originalText.length).replace(/^\n/, "")
        event.result = { ...event.result, content: [...content, { type: "text", text }] }
      }
    })
  })
  await ctx.shell.hook("create.before", async (event) => {
    const env = event.env || {}
    const mapped = takeShellCommandSession(event.command)
    const sessionID = mapped === null ? (env.OPENCODE_SESSION_ID || "") : mapped
    return withSession(sessionID, async () => {
      if (v2WorkerSessions.has(sessionID)) {
        for (const key of inheritedIdentityEnv) env[key] = ""
        env[CARRIER_ENV] = ""
        env[WATCH_WAKE_ENV] = ""
        env[ROOT_SESSION_ENV] = ""
        if (sessionID) env.OPENCODE_SESSION_ID = sessionID
        return
      }
      await hooks["shell.env"]?.({ sessionID }, { env })
    })
  })
  await ctx.session.hook("prompt", async (event) => withSession(event.sessionID, async () => {
    if (v2WorkerSessions.has(event.sessionID)) return
    const text = event.prompt?.text || ""
    const files = Array.isArray(event.prompt?.parts) ? event.prompt.parts.filter(isPromptAttachment) : []
    await hooks["chat.message"]?.(
      { sessionID: event.sessionID, messageID: event.messageID },
      { message: { id: event.messageID, sessionID: event.sessionID, agent: event.agent },
        parts: [...(text ? [{ type: "text", text }] : []), ...files] })
  }))
  await ctx.session.hook("context", async (event) => {
    // Snapshot selection before any SDK await. A late lookup must not attach
    // this request to a TUI that selected it only after the request began.
    const sid = event.sessionID
    // The first turn starts before this plugin loads; the event stream below covers later ones.
    const releasing = registeredWorkerProcess() && !restartClaimsReleased.has(sid)
      ? releaseRestartClaim(sid) : null
    const selections = v2ContextSelections(sid)
    const observation = { sessionID: sid,
      model: { providerID: event.model?.providerID, id: event.model?.id },
      contextObservation: "v2-context", selections, contextAt: Date.now(),
      eventSeq: contextObservations.get(sid)?.eventSeq }
    contextObservations.set(sid, observation)
    // This request's window replaces the last one once its lookup settles; until
    // then the token budget sees none rather than the previous request's.
    modelWindowBySession.delete(sid)
    // Invalidate before any await, including a missing/late SDK result. The
    // reader must never borrow the last request's window for this one.
    for (const selected of selections) {
      writeContextPolicy(observation, {}, { pid: selected.pid, start: selected.start })
    }
    try { return await withSession(sid, async () => {
      await releasing
      const worker = v2WorkerSessions.has(sid)
      observation.worker = worker
      void (async () => {
        if (typeof observation.model.providerID !== "string" || !observation.model.providerID
            || typeof observation.model.id !== "string" || !observation.model.id) return
        observation.model = await v2ContextModel(ctx, observation.model)
        if (controller.signal.aborted || contextObservations.get(sid) !== observation) return
        // The token budget reads this request's window at the next prompt (main sessions).
        if (!worker) {
          rememberModelWindow(sid, observation.model.providerID, observation.model.id,
            observation.model.limit?.context)
        }
        if (!worker && !selections.length) return
        observation.resolved = true
        if (worker) {
          writeContextPolicy(observation, {})
          return
        }
        publishContext(observation)
      })().catch(() => {})
      if (v2WorkerSessions.has(event.sessionID)) {
        const contract = await sessionWorkerContract(ctx, event.sessionID)
        if (contract && Array.isArray(event.system)
            && !event.system.some((part) => part.type === "text" && part.text === contract)) {
          event.system.push({ type: "text", text: contract })
        }
        return
      }
      const output = { system: [] }
      await hooks["experimental.chat.system.transform"]?.(
        { sessionID: event.sessionID }, output)
      if (Array.isArray(event.system)) {
        for (const text of output.system) {
          if (typeof text === "string" && text) event.system.push({ type: "text", text })
        }
      }
    }) } finally { observation.contextReturnedAt = Date.now() }
  })
  await ctx.session.hook("compaction", async (event) => withSession(event.sessionID, async () => {
    if (v2WorkerSessions.has(event.sessionID)) {
      const contract = await sessionWorkerContract(ctx, event.sessionID)
      if (contract && Array.isArray(event.system)) {
        const text = compactionWorkerContract(contract)
        if (!event.system.some((part) => part.type === "text" && part.text === text)) {
          event.system.push({ type: "text", text })
        }
      }
      return
    }
    const output = { ...event, context: [] }
    await hooks["experimental.session.compacting"]?.(
      { sessionID: event.sessionID }, output)
    if (Array.isArray(event.system)) {
      for (const text of output.context) {
        if (!event.system.some((part) => part.type === "text" && part.text === text)) {
          event.system.push({ type: "text", text })
        }
      }
    }
  }))
  // A registered headless worker has no person to wait for a provider back-off: a long proposed
  // retry (a 429 with a one-hour retry-after) is vetoed, so `opencode run` reports the provider
  // error and exits and the launch watch and terminal row see it. Short retries keep OpenCode's
  // own policy and attempt ceiling; interactive sessions are unchanged.
  // Only the registered dispatch's own process qualifies: dispatch-headless runs each V2 worker
  // as a standalone `opencode run` whose environment carries AGENT_DISPATCH_REGISTERED_WORKER.
  // A session title or agent name alone (an ordinary `run --title hearting-worker-…`) does not.
  // https://opencode.ai/docs/build/plugins/server (Retry policy).
  try {
    await ctx.session.hook("retry", async (event) => {
      const decision = event?.decision
      if (!decision?.retry || !(Number(decision.delay) > workerRetryDelayCeilingMs)) return
      if (process.env.AGENT_DISPATCH_REGISTERED_WORKER !== "1") return
      event.decision = { retry: false }
      v2DiagnosticLog({ body: { service: "hearting", level: "warn",
        message: "worker-provider-retry-vetoed", extra: { sessionID: event.sessionID,
          status: event.error?.status ?? null, type: event.error?.type || "",
          delay_ms: Number(decision.delay), attempt: event.attempt } } })
    })
  } catch { /* A runtime without the retry hook keeps the liveness scan as the bound. */ }
  await ctx.session.hook("http.response", async (event) => {
    const model = event.model
    const status = event.response?.status
    if (!model?.providerID || !model?.id || !Number.isInteger(status)) return
    // Policy belongs to primary context observation. HTTP model refs have no
    // limits and must not overwrite that observation (including title calls).
    // The runtime consumes the original body after this callback returns.
    // Reading/cancelling its clone must not hold that consumer behind telemetry.
    void (async () => {
      const body = status >= 200 && status < 300
        ? new Uint8Array() : await responsePrefix(event.response)
      try {
        const child = spawn(process.env.HEARTING_PYTHON || "python3", [path.join(root, "utilities", "opencode_runtime.py"),
          "record-provider-response", "--model", `${model.providerID}/${model.id}`,
          "--status", String(status)], {
          cwd: root, env: { ...process.env, AGENT_HOME: root },
          stdio: ["pipe", "ignore", "ignore"],
        })
        child.on("error", () => {})
        child.stdin.on("error", () => {})
        child.stdin.end(body)
      } catch { /* Eligibility telemetry remains best-effort. */ }
    })().catch(() => {})
  })

  void (async () => {
    try {
      for await (const native of ctx.event.subscribe({ signal: controller.signal })) {
        const data = native?.data || native?.properties || {}
        const info = data.info || data.session || null
        const sessionID = data.sessionID || data.form?.sessionID || info?.id || native?.sessionID || ""
        if (!sessionID) continue
        let observation = contextObservations.get(sessionID)
        const seq = native.durable?.aggregateID === sessionID
          && Number.isSafeInteger(native.durable?.seq) && native.durable.seq >= 0
          ? native.durable.seq : null
        const contiguous = seq !== null && Number.isSafeInteger(observation?.eventSeq)
          && seq === observation.eventSeq + 1
        const advancing = seq !== null && (!Number.isSafeInteger(observation?.eventSeq)
          || seq > observation.eventSeq)
        const stepStart = native.type === "session.step.started"
        const executionStart = native.type === "session.execution.started"
        if (executionStart && registeredWorkerProcess()) void releaseRestartClaim(sessionID)
        if (observation?.sessionID && !observation.worker
            && ((advancing && !contiguous)
              || ((advancing || seq === null) && (stepStart || executionStart)
                && observation.contextRequest))) {
          retireContext(observation)
          observation = contextObservations.get(sessionID)
        }
        if (seq !== null) {
          if (!observation) contextObservations.set(sessionID, { eventSeq: seq })
          else if (!Number.isSafeInteger(observation.eventSeq) || seq > observation.eventSeq) {
            // The public durable session sequence detects skipped start/end
            // events. An unconsumed old hook cannot bind the next request after
            // a stream gap. With no prior cursor, require a pre-hook anchor.
            if (!contiguous && (Number.isSafeInteger(observation.eventSeq)
                || !(Number.isFinite(native.created) && native.created <= observation.contextAt))) {
              observation.eventGap = true
            }
            observation.eventSeq = seq
          }
        }
        if (stepStart) {
          // Native primary preparation precedes SessionStep.attempt. Its
          // started timestamp becomes assistant.time.created (also on retry).
          // Consume one event only; delayed older events and ambiguous same-ms
          // ordering cannot bind a newer hook. No event means unknown.
          if (observation && contiguous && !observation.eventGap
              && !observation.worker && !observation.contextRequest
              && Number.isSafeInteger(data.started) && data.started > observation.contextReturnedAt
              && typeof data.assistantMessageID === "string" && data.assistantMessageID
              && data.model?.providerID === observation.model.providerID
              && data.model?.id === observation.model.id) {
            observation.contextRequest = { kind: "opencode-v2-primary",
              assistant_message_id: data.assistantMessageID, started_at_ms: data.started,
              event_seq: seq, observed_event_seq: seq,
              context_at_ms: observation.contextAt, context_returned_at_ms: observation.contextReturnedAt }
          }
        }
        if (["session.step.ended", "session.step.failed", "session.execution.succeeded",
             "session.execution.failed", "session.execution.interrupted"].includes(native.type)) {
          // An unmatched start must not acquire the following request's event.
          if (observation?.contextRequest && advancing) {
            // Keep completed known values for this native step, but detach
            // unresolved asynchronous callbacks at its end.
            observation = { ...observation }
            contextObservations.set(sessionID, observation)
          } else if (observation && !observation.contextRequest && Number.isSafeInteger(native.created)
              && native.created >= observation.contextReturnedAt) {
            retireContext(observation)
          }
        }
        if (advancing && observation?.contextRequest
            && contextObservations.get(sessionID) === observation) {
          // This is the upper bound of the contiguous native step interval,
          // not a proof minted by the hook. Fleet compares it with the exact
          // SID's event_sequence.seq from the native database.
          observation.contextRequest = { ...observation.contextRequest, observed_event_seq: seq }
          publishContext(observation)
        }
        if (native.type === "session.archived" || (info?.id === sessionID && info.time?.archived)) {
          noteArchive(armedSessions.get(sessionID))
        }
        if (native.type === "session.deleted") {
          contextObservations.delete(sessionID)
          // Invalidate at consumption time, before any awaited handler work below.
          legacyContext.armedSessions.delete(sessionID)
        }
        if (native.type === "session.deleted" && v2WorkerSessions.has(sessionID)) {
          v2WorkerSessions.delete(sessionID)
          v2ContractSessions.delete(sessionID)
          v2SessionInfo.delete(sessionID)
          continue
        }
        await withSession(sessionID, async (current) => {
          if (v2WorkerSessions.has(sessionID)) return
          const type = ["session.execution.succeeded", "session.execution.failed",
            "session.execution.interrupted"].includes(native.type) ? "session.idle"
            : native.type === "session.compaction.ended" ? "session.compacted" : native.type
          const event = { ...native, type, properties: { ...data,
            ...(native.type === "session.execution.started" ? { status: { type: "busy" } } : {}),
            ...(info ? { info } : {}), sessionID } }
          if (native.type === "session.execution.started") event.type = "session.status"
          if (native.type === "form.created") {
            event.type = "question.asked"
            event.properties = { sessionID, id: data.form?.id, source: "opencode-form" }
          } else if (["form.replied", "form.cancelled"].includes(native.type)) {
            event.type = native.type === "form.replied" ? "question.replied" : "question.rejected"
            event.properties = { sessionID, requestID: data.id, source: "opencode-form" }
          }
          await hooks.event?.({ event })
        })
        if (native.type === "session.deleted") v2SessionInfo.delete(sessionID)
      }
    } catch {
      // Event-stream loss is an observation gap; it does not settle a session.
    } finally {
      for (const observation of contextObservations.values()) retireContext(observation)
      contextObservations.clear()
    }
  })()

  return () => {
    controller.abort()
    contextObservations.clear()
    hooks.dispose?.({ silent: true })
    retirePaneContext(legacyContext)
    v2WorkerSessions.clear()
    v2ContractSessions.clear()
    v2SessionInfo.clear()
  }
}

export default {
  id: "hearting-guards",
  setup: setupOpenCodeV2,
  server: (...args) => AgentHarnessGuards(...args),
}

// Invocation-time root for identity and completion helpers (core/CORE.md §2,
// core/ADAPTATION.md): preserve the session and inherited registry after pruning.
// The module-time root/helper freeze the release the plugin was imported from;
// a managed release pruned afterwards leaves a deleted cwd and a missing
// helper, so both the async spawn and the sync fallback fail with ENOENT
// (Node child_process: a nonexistent cwd and a missing command both emit
// ENOENT, errno -2 — the two causes are separated here, before spawn, not
// inferred from the error). When the frozen pair is live it is used unchanged;
// otherwise the first live harness root in the documented order wins and the
// invocation (session argv, sequence, identity) stays identical. With no live
// root the frozen pair is kept and the existing bounded error logs describe
// the failure as before.
function resolveRuntimeTarget(helperRel) {
  const live = (dir, helper) => {
    try {
      return !!dir && existsSync(path.join(dir, "core", "CORE.md"))
        && existsSync(path.join(dir, "adapters", "opencode", "bin", "preflight.sh"))
        && existsSync(helper)
    } catch { return false }
  }
  const frozenHelper = path.join(root, helperRel)
  if (live(root, frozenHelper)) return { root, helper: frozenHelper }
  // Portable order only (core/CORE.md §2 minus adapter-specific compat keys,
  // which this adapter must not reference): active AGENT_HOME, managed
  // current, linked fallbacks.
  const env = (process && process.env) || {}
  const home = env.HOME || ""
  const xdg = env.XDG_DATA_HOME || (home ? path.join(home, ".local", "share") : "")
  const candidates = [env.AGENT_HOME,
    xdg ? path.join(xdg, "hearting", "current") : "",
    home ? path.join(home, "hearting") : "",
    home ? path.join(home, "agent_setting") : ""]
  for (const candidate of candidates) {
    if (!candidate) continue
    let dir = ""
    try { dir = path.resolve(candidate) } catch { continue }
    if (!dir) continue
    const helper = path.join(dir, helperRel)
    if (live(dir, helper)) return { root: dir, helper }
  }
  return { root, helper: frozenHelper }
}

function resolvePublisherTarget() {
  return resolveRuntimeTarget(path.join("tools", "fleet", "herdr_projection.py"))
}

// TUI current-selection provenance (core/ADAPTATION.md): the TUI-only entry
// records its native route selection for its own process lifecycle. Returns
// the exact record bytes when they name this session for the same pid and
// start time, else null. This is estimation of nothing: no callback/SDK-first
// root, timing, pane, or daemon value becomes an identity, and a blank home
// (no record) stays unverified. Publication itself stays single-owned: the
// existing publisher path below is the only herdr writer.
function tuiSelectionRead(sid) {
  try {
    const origin = paneNativeOrigin
    if (!origin || !origin.bare || origin.state === "invalidated") return null
    if (typeof sid !== "string" || !sid) return null
    if (!Number.isInteger(origin.pid) || origin.pid <= 1 || !/^\d+$/.test(origin.start || "")) return null
    const env = (process && process.env) || {}
    const home = env.HOME || ""
    const base = env.XDG_STATE_HOME || (home ? path.join(home, ".local", "state") : "")
    if (!base) return null
    const raw = readFileSync(path.join(base, "hearting", "tui-identity", origin.pid + "-" + origin.start + ".json"), "utf8")
    if (typeof raw !== "string" || Buffer.byteLength(raw, "utf8") > 1024) return null
    const row = JSON.parse(raw)
    if (!row || row.schema !== "hearting-tui-selection-v1" || row.sessionID !== sid
      || row.pid !== origin.pid || String(row.start) !== String(origin.start)) return null
    return raw
  } catch { return null }
}

const paneProjectionBusy = new Map()
const paneProjectionRetryAt = new Map()
let paneProjectionGeneration = 0
async function projectPane(sid, ctx, retry = false) {
  // OpenCode 2's server plugin cannot prove the TUI; its TUI entry projects the header.
  if (!sid || ctx?.nativeHost === "v2" || isWorkerSession() || !paneHint()) return
  const binding = registerPaneContext(ctx)
  if (!binding.active) return
  let ownsSession = binding.ownsOrigin && paneNativeOrigin?.sid === sid
  // A fresh-bare TUI carries no argv identity; the TUI entry's own
  // lifecycle-bound selection record is the only other provenance this
  // publisher accepts, and only before the exact SDK check below. The
  // record bytes are kept so the selection is re-verified after the SDK
  // call: a swap mid-verification must not publish the late success.
  let tuiRecord = null
  if (!ownsSession && binding.ownsOrigin) {
    tuiRecord = tuiSelectionRead(sid)
    if (tuiRecord) ownsSession = true
  }
  // Directory events may contain another parentless root. Neither SDK root
  // verification nor first arrival selects the native owner or a peer recipient.
  if (!ownsSession) {
    if (!binding.originObserved) {
      binding.originObserved = true
      peerIdentityLog(ctx, "origin", "native-origin-unavailable", { sessionID: sid })
    }
    return
  }
  // Retain only one refresh intent. After actual exit, the next normal callback
  // validates it again; no timer, autonomous SDK retry or publisher loop is armed.
  if (panePublisherSlot) { binding.refreshPending = true; return }
  const busy = paneProjectionBusy.get(sid)
  if ((busy && busy.active) || (retry && Date.now() < (paneProjectionRetryAt.get(sid) || 0))) return
  paneProjectionBusy.set(sid, binding)
  paneProjectionRetryAt.set(sid, Date.now() + 10000)
  binding.refreshPending = false
  const generation = paneProjectionGeneration
  let timer
  let verified = false
  let reason = "sdk-unavailable"
  let style = "unobserved"
  let httpStatus = null
  const started = Date.now()
  const controller = new AbortController()
  try {
    if (typeof ctx?.client?.session?.get === "function") {
      const result = await Promise.race([ctx.client.session.get({ path: { id: sid },
        throwOnError: true, signal: controller.signal }), new Promise((_, reject) => {
        timer = setTimeout(() => { controller.abort(); reject(new Error("peer-identity-timeout")) }, 500)
      })])
      style = result && Object.hasOwn(result, "data") ? "wrapped" : "data"
      if (Number.isInteger(result?.response?.status)) httpStatus = result.response.status
      const session = sdkResponseData(result)
      reason = !session || typeof session.id !== "string" ? "sdk-response-invalid"
        : session.id !== sid ? "sdk-session-mismatch"
        : session.parentID !== undefined && session.parentID !== null ? "sdk-child-session" : "verified"
      verified = reason === "verified"
    }
  } catch {
    reason = controller.signal.aborted ? "sdk-timeout" : "sdk-error"
  } finally { clearTimeout(timer) }
  if (!binding.active || generation !== paneProjectionGeneration) {
    verified = false
    reason = "sdk-stale-callback"
  }
  peerIdentityLog(ctx, "sdk", reason, { sessionID: sid, verified,
    responseStyle: style, httpStatus, elapsedMs: Date.now() - started })
  try {
    if (!binding.active || generation !== paneProjectionGeneration) return
    if (panePublisherSlot) { binding.refreshPending = true; return }
    // The SDK wait is not atomic with the selection: re-verify the exact
    // record bytes before publication so a late swap never publishes.
    if (tuiRecord && tuiSelectionRead(sid) !== tuiRecord) {
      peerIdentityLog(ctx, "publisher", "publisher-stale-selection", { sessionID: sid })
      return
    }
    // Herdr v13 owns session identity and lifecycle. Hearting validates the
    // exact native selection and refreshes display metadata only.
    const target = resolvePublisherTarget()
    const args = [target.helper, "--harness", "opencode", "--session-id", sid,
      "--no-report-session"]
    const slot = { child: null }
    panePublisherSlot = slot // Reserve before spawn, including synchronous reentrancy.
    const options = { cwd: target.root, env: { ...process.env, AGENT_HOME: target.root },
      detached: true, stdio: ["ignore", "pipe", "ignore"] }
    let fallbackTried = false, launched = false
    const fallback = () => {
      if (fallbackTried) return
      fallbackTried = true
      if (launched) {
        peerIdentityLog(ctx, "publisher", "publisher-sync-fallback-skipped-live", { sessionID: sid })
        return
      }
      if (!binding.active || generation !== paneProjectionGeneration || panePublisherSlot !== slot) {
        peerIdentityLog(ctx, "publisher", "publisher-sync-fallback-stale", { sessionID: sid })
        releasePanePublisher(slot)
        return
      }
      try {
        // Same executable, argv and environment. The synchronous child is
        // bounded and owns this slot.
        const result = spawnSync(process.env.HEARTING_PYTHON || "python3", args, { ...options, encoding: "utf8",
          timeout: 10000, killSignal: "SIGKILL", maxBuffer: 1024 })
        if (result.error) {
          peerIdentityLog(ctx, "publisher", "publisher-sync-fallback-error", {
            sessionID: sid, ...publisherErrorFields(result.error) })
        } else if (result.status !== 0) {
          peerIdentityLog(ctx, "publisher", "publisher-sync-fallback-exit-error", {
            sessionID: sid, publisherRc: Number.isInteger(result.status) ? result.status : null })
        } else {
          peerIdentityLog(ctx, "publisher", "publisher-path-success", {
            sessionID: sid, publisherPath: "sync-fallback", publisherRc: 0 })
          try {
            const observation = publisherObservation(result.stdout)
            peerIdentityLog(ctx, "publisher", observation.reason, {
              sessionID: sid, publisherPath: "sync-fallback", ...observation.extra })
          } catch {
            peerIdentityLog(ctx, "publisher", "publisher-observation-invalid", {
              sessionID: sid, publisherPath: "sync-fallback" })
          }
        }
      } catch (error) {
        peerIdentityLog(ctx, "publisher", "publisher-sync-fallback-error", {
          sessionID: sid, ...publisherErrorFields(error) })
      } finally { releasePanePublisher(slot) }
    }
    let child
    try {
      child = spawn(process.env.HEARTING_PYTHON || "python3", args, options)
    } catch (error) {
      peerIdentityLog(ctx, "publisher", "publisher-spawn-error", { sessionID: sid, ...publisherErrorFields(error) })
      fallback()
      return
    }
    slot.child = child
    const created = Number.isInteger(child.pid) && child.pid > 0
    child.on("spawn", () => {
      launched = true
      peerIdentityLog(ctx, "publisher", "publisher-path-success", { sessionID: sid, publisherPath: "async" })
    })
    child.on("exit", () => releasePanePublisher(slot))
    child.on("close", () => releasePanePublisher(slot))
    observePanePublisher(child, ctx, sid, generation, fallback)
    peerIdentityLog(ctx, "publisher", "publisher-spawned", { sessionID: sid,
      sessionLifecycle: "herdr-v13", metadataOnly: true, publisherCreated: created })
    child.unref()
  } catch (error) {
    peerIdentityLog(ctx, "publisher", "publisher-spawn-error", { sessionID: sid, ...publisherErrorFields(error) })
  } finally { if (paneProjectionBusy.get(sid) === binding) paneProjectionBusy.delete(sid) }
}

function scheduleInitialPaneProjection(ctx, binding, sid) {
  const origin = paneNativeOrigin
  if (!sid || !binding?.active || !binding.ownsOrigin || paneOwningContext !== ctx
      || !origin || origin.sid !== sid || origin.state !== "pending"
      || binding.startupScheduled || !paneHint() || isWorkerSession()) return
  binding.startupScheduled = true
  binding.startupQueued = true
  const generation = paneProjectionGeneration
  const timer = setTimeout(() => {
    if (binding.startupTimer !== timer) return
    binding.startupTimer = null
    binding.startupQueued = false
    if (!binding.active || paneOwningContext !== ctx || binding.generation !== generation
        || generation !== paneProjectionGeneration || paneNativeOrigin !== origin
        || origin.sid !== sid || origin.state !== "pending"
        || !paneHint() || isWorkerSession()) return
    binding.startupRunning = true
    Promise.resolve().then(() => projectPane(sid, ctx)).catch(() => {}).finally(() => {
      binding.startupRunning = false
    })
  }, 0)
  binding.startupTimer = timer
}

function collectPreflight(command, args, kept = "") {
  // This runs inside the shared `opencode serve` service: a stuck preflight
  // must time out into "no preflight text", never freeze every window. The
  // 3000 ms bound matches the neighbouring mem.py call below. `kept` is an
  // earlier text of the same command, returned when this run fails or times out.
  const result = spawnSync(preflight, [command, ...args], {
    cwd: root,
    env: { ...process.env, AGENT_HOME: root },
    encoding: "utf8",
    timeout: 3000,
    killSignal: "SIGKILL",
  })
  if (result.error || result.signal || (kept && result.status !== 0)) return kept

  return [result.stdout, result.stderr].filter(Boolean).join("\n").trim()
}

function collectCandidates(args) {
  const [prompt, cwd, sid, turn] = args
  const command = [path.join(root, "hooks", "mem-recall-inject.sh"),
    "--prompt", prompt, "--cwd", cwd, "--session-id", sid,
    "--runtime", "opencode", "--format", "hook-json"]
  if (turn) command.push("--turn-id", turn)
  if (knownChildSession(sid)) command.push("--subagent")
  const result = spawnSync("bash", command, {
    cwd: root,
    env: { ...process.env, AGENT_HOME: root, MEM_CANDIDATE_DEFER_COMMIT: "1" },
    encoding: "utf8",
    timeout: 3000,
    killSignal: "SIGKILL",
  })
  if (result.error || result.status !== 0) return { text: "", pending: null }
  try {
    const value = JSON.parse(result.stdout || "{}")
    const output = value.hookSpecificOutput || {}
    return {
      text: String(output.additionalContext || "").trim(),
      pending: value.deferredCandidateReceipt || null,
    }
  } catch { return { text: "", pending: null } }
}

// The plugin renders the candidate/card text into the system prompt of a model
// call; the helper only prepares its receipt. Commit it here, after the block
// was appended to this call's output, so a lost render leaves the same
// candidates and card generation due for the next prompt. Fail-open.
function commitDeferred(helper, command, pending) {
  if (!pending || isWorkerSession()) return
  try {
    spawnSync(process.env.HEARTING_PYTHON || "python3", [helper, command], {
      cwd: root,
      env: { ...process.env, AGENT_HOME: root },
      input: JSON.stringify(pending),
      encoding: "utf8",
      timeout: 3000,
      killSignal: "SIGKILL",
    })
  } catch {}
}

// Parent completion carrier (`opencode-turn`, utilities/harness_capabilities.py). A parent
// that launched a registered owner is told `parent_next=end-turn` and yields; this plugin
// process -- not the model -- finds the records owed to that session and starts its next
// turn with them through promptAsync. The shared sweep claims, renders and acks
// (utilities/dispatch_session_sweep.py); the plugin only looks, hands the text over and
// reports whether OpenCode took it. Tool commands carry CARRIER_ENV so a launch can tell
// a runtime that has this carrier from one that predates it. Fail-open: a carrier
// problem never blocks or throws into a turn.
const CARRIER_ENV = "AGENT_PARENT_COMPLETION_CARRIER"
// Said only by a plugin that can wake an idle session with its steward watch receipts: an
// older plugin puts CARRIER_ENV on its commands too, but has no such wake.
const WATCH_WAKE_ENV = "AGENT_STEWARD_WATCH_WAKE"
const CARRIER_KIND = "opencode-turn"
const CARRIER_INTERVAL_MS = 5000
const CARRIER_ROOTS_RETRY_MS = 60000
const CARRIER_RECIPIENT_CACHE_MS = 10000
const CARRIER_NEGATIVE_CACHE_MS = 1200
// OpenCode 2 service: how often the owed peer recipients are re-scanned from the
// pending store (see rearmIdleOwed; the shared candidate cache keeps that scan to
// directory-mtime changes only).
const CARRIER_REARM_MS = 30000
// A record sent this many times in a row (prompt accepted, exact text never seen in the
// native history) opens no further turn: it stays owed and rides the session's next
// natural turn instead (a user prompt or a completed tool of a running turn).
const CARRIER_UNOBSERVED_SEND_LIMIT = 2
const sweepRel = path.join("utilities", "dispatch_session_sweep.py")
const OWED_STATES = new Set(["pending", "claimed", "sent-ambiguous"])

// Sessions this plugin instance has *proved* are another directory's or a
// child (task) session: neither changes, so its carriers stop spawning
// helpers for it. A merely incomplete or transient native read proves
// nothing and must never register here — one rejected read would otherwise
// hide the session from every later tick and rearm.
const v2ForeignSessions = new WeakMap()
function v2ForeignSession(ctx, sid) { return !!v2ForeignSessions.get(ctx)?.has(sid) }
function v2ForeignDefinite(info, origin) {
  if (!info || typeof info !== "object" || Array.isArray(info)) return false
  if (info.parentID !== undefined && info.parentID !== null) return true
  const directory = typeof info.location?.directory === "string" ? info.location.directory
    : typeof info.directory === "string" ? info.directory : null
  if (!directory) return false
  try { return realpathSync(directory) !== origin.directory } catch { return false }
}
function knownChildSession(sid) {
  return !!(sid && (sessionInfoById.get(sid)?.parentID || v2SessionInfo.get(sid)?.parentID))
}

// Steward watch receipts (Codex's `codex_turn_carrier` WATCH_HEADER meaning). A session that
// armed `peer-steward watch` with `wake=opencode` ends its turn; when the watch writes its
// receipt, this plugin (not the model) finds it and starts the idle session's next turn with
// it through promptAsync, then acknowledges it with the same exact-recipient ACK once the sent
// text shows in the session's native history (an accepted prompt alone is not receipt: it
// may never be stored, and then the receipt stays and is sent again, WATCH_SEND_LIMIT times
// at most per receipt, whether or not the ACK itself succeeds). Only the
// helper's own bounded read decides what is undelivered; the file look here just keeps an idle
// tick from spawning anything when this session has no receipt waiting. Fail-open.
const WATCH_HEADER = "[peer-steward] undelivered watch receipts:"
const WATCH_SEND_LIMIT = 2
const WATCH_MAX_ROWS = 5
const WATCH_MAX_NAMES = 256

function stewardCommand(args, sid, timeoutMs = 8000) {
  return new Promise((resolve) => {
    let out = ""
    let child
    let finished = false
    const target = resolveRuntimeTarget(path.join("utilities", "peer-steward.py"))
    const finish = (value) => { if (finished) return; finished = true; clearTimeout(timer); resolve(value) }
    const timer = setTimeout(() => { try { child?.kill("SIGKILL") } catch {} finish(null) }, timeoutMs)
    if (!existsSync(target.helper)) { finish(null); return }
    try {
      child = spawn(process.env.HEARTING_PYTHON || "python3", [target.helper, ...args], {
        cwd: target.root, stdio: ["ignore", "pipe", "ignore"],
        env: { ...process.env, AGENT_HOME: target.root, OPENCODE_SESSION_ID: sid,
          AGENT_DISPATCH_CALLER_HARNESS: "opencode" },
      })
    } catch { finish(null); return }
    child.on("error", () => finish(null))
    child.stdout.on("data", (chunk) => { out += chunk })
    child.on("close", (code) => finish(code === 0 ? out : null))
  })
}

// Does this session's own steward watch hold a receipt nobody acknowledged? A bounded look at
// the watch files under the known state roots; the helper confirms before anything is sent.
function watchReceiptWaiting(roots, sid) {
  for (const base of roots || []) {
    let names = []
    try { names = readdirSync(path.join(base, "peer-watches")) } catch { continue }
    const acked = new Set(names.filter(name => name.endsWith(".ack.json")))
    let looked = 0
    for (const name of names) {
      if (!name.endsWith(".receipt.json")) continue
      const id = name.slice(0, -".receipt.json".length)
      if (acked.has(`${id}.ack.json`)) continue
      if (++looked > WATCH_MAX_NAMES) break
      try {
        const arm = JSON.parse(readFileSync(path.join(base, "peer-watches", `${id}.json`), "utf8"))
        if (arm?.steward?.session_id === sid && arm?.steward?.harness === "opencode") return true
      } catch {}
    }
  }
  return false
}

// Bound on the per-file parse caches below (peer rows), shared by every location
// instance of this process.
const REARM_SETTLED_MAX = 16384

// The session a pending peer row is bound to, by the same binding the helper applies
// (`peer-message.pending_delivery_recipient`): a valid `bound_to` replaces an unresolved or
// pane-bound original only when the pane agrees; a valid original stands otherwise. Rows the
// helper rebinds through a watch/request lineage are confirmed by the helper on the armed pass,
// never guessed here (see `peerRowLineage`). "" when the row names no OpenCode session.
const PEER_OWED_STATES = new Set(["pending", "queued", "unverified"])
const rearmPeerSeen = new Map()   // peer row path -> {mtime, recipient, state} as last read
function peerRowRecipient(row) {
  const valid = (ep) => !!ep && typeof ep === "object" && !Array.isArray(ep)
    && (ep.harness === "claude" || ep.harness === "codex" || ep.harness === "opencode")
    && typeof ep.session_id === "string" && !!ep.session_id
    && (ep.name === undefined || ep.name === null || typeof ep.name === "string")
  const bound = row?.bound_to
  const original = row?.to
  if (valid(bound)) {
    const unresolved = !!original && typeof original === "object"
      && (original.harness === null || original.harness === undefined || original.harness === "unknown")
      && original.session_id === null && typeof original.name === "string" && !!original.name
    const paneBound = !!original && typeof original === "object"
      && (original.harness === "claude" || original.harness === "codex" || original.harness === "opencode")
      && original.session_id === null && typeof original.pane_id === "string"
      && original.pane_id.length > 0 && original.pane_id.length <= 512
      && !/[\u0000-\u001f\u007f-\u009f]/.test(original.pane_id)
    const usable = unresolved || (paneBound && bound.harness === original.harness
      && bound.pane_id === original.pane_id)
    return usable && bound.harness === "opencode" ? bound.session_id : ""
  }
  return valid(original) && original.harness === "opencode" ? original.session_id : ""
}

// A row whose refs carry a watch/request lineage is delivered to whoever that lineage confirms now
// (`pending_delivery_binding`: the successor B of the session A the row names), which this file never
// guesses. The rearm look arms only the row's named recipient; the successor is armed by its own
// natural events and the helper pass filters to the exact recipient.
function peerRowLineage(row) {
  if (!Array.isArray(row?.refs)
      || !row.refs.some(ref => typeof ref === "string" && (ref.startsWith("peer-watch:") || ref.startsWith("peer-request:")))) return false
  const endpoint = row?.bound_to && typeof row.bound_to === "object" ? row.bound_to : row?.to
  return !!endpoint && typeof endpoint === "object" && endpoint.harness === "opencode"
}

// Owed recipients, enumerated from the pending store itself: every row whose
// parsed recipient is an OpenCode session and
// whose state is still owed names a candidate, whatever its recency - a peer row,
// or a courier row for a registered completion (its `to` names the sid). One candidate
// cache per pending directory lives at module level, shared by every location
// instance of this process: a pass re-reads a directory only when its mtime changed
// (a created/removed row bumps it; an in-place state rewrite does not, and a stale
// candidate is harmless because the armed pass re-reads through the helper), and
// re-parses only files whose own mtime changed (the rearmPeerSeen cache above).
// Lineage rows contribute their named recipient only: the confirmed successor is
// the helper's to name on the armed pass, never guessed here, so a successor is
// armed by its own natural events, not by this look.
// `unsentOnly` names only recipients of a pending row nobody has claimed: what may open an
// unloaded project again (rearmIdleOwed). An old queued row waits for a receipt, not a send.
const rearmPeerCandidateCache = new Map()   // pending dir -> {mtimeMs, sids:Set, unsent:Set}
function peerRowCandidates(roots, unsentOnly = false) {
  if (rearmPeerSeen.size > REARM_SETTLED_MAX) rearmPeerSeen.clear()
  const bases = [...new Set([...(roots || []),
    ...(process.env.AGENT_PEER_LEDGER_ROOT ? [process.env.AGENT_PEER_LEDGER_ROOT] : [])])]
  const candidates = new Set()
  for (const base of bases) {
    const dir = path.join(base, "peer-messages", "pending")
    let dirMtime
    try { dirMtime = statSync(dir).mtimeMs } catch { rearmPeerCandidateCache.delete(dir); continue }
    const cached = rearmPeerCandidateCache.get(dir)
    if (cached && cached.mtimeMs === dirMtime) {
      for (const sid of unsentOnly ? cached.unsent : cached.sids) candidates.add(sid)
      continue
    }
    const sids = new Set()
    const unsent = new Set()
    // A row this pass could not stat or read (mid-replace, a transient I/O error) leaves the
    // list incomplete; such a list is never cached, so the next pass reads the directory again.
    let complete = true
    let names = []
    try { names = readdirSync(dir) } catch { continue }
    for (const name of names) {
      if (!/^[0-9a-f]{32}\.json$/.test(name)) continue
      const file = path.join(dir, name)
      let mtime
      try { mtime = statSync(file).mtimeMs } catch { complete = false; continue }
      let seen = rearmPeerSeen.get(file)
      if (!seen || seen.mtime !== mtime) {
        seen = { mtime, recipient: "", lineage: false, state: "", claimed: false }
        try {
          const row = JSON.parse(readFileSync(file, "utf8"))
          // A courier row for a registered completion names its recipient sid in
          // `to`, exactly like a peer row, so it is a candidate too; every other
          // producer-bound row (a session-notice answer) stays out.
          const recipientNamed = row?.producer_binding === undefined || row?.producer_binding === null
            || row?.producer_binding?.schema === "registered-runtime-completion-v1"
          seen.recipient = recipientNamed ? peerRowRecipient(row) : ""
          seen.lineage = recipientNamed && peerRowLineage(row)
          seen.state = typeof row?.state === "string" ? row.state : ""
          seen.claimed = !!row?.rpc_claim
        } catch { complete = false; continue }
        rearmPeerSeen.set(file, seen)
      }
      if (seen.recipient && PEER_OWED_STATES.has(seen.state)) sids.add(seen.recipient)
      if (seen.recipient && seen.state === "pending" && !seen.claimed) unsent.add(seen.recipient)
    }
    if (complete) rearmPeerCandidateCache.set(dir, { mtimeMs: dirMtime, sids, unsent })
    else rearmPeerCandidateCache.delete(dir)
    for (const sid of unsentOnly ? unsent : sids) candidates.add(sid)
  }
  return candidates
}

// Ownership gate for the rearm look: only the shared service process may arm resting
// sessions. The service registers itself in <state>/opencode/service.json with its
// pid; when that pid is not this process (a standalone or headless server), this
// instance is not the owner and must not enumerate - the per-session get proof alone
// cannot tell two servers sharing one store apart. Answers this process's own registration
// (it holds the service password: never logged or returned further), or null.
function sharedServiceProcess() {
  try {
    const home = process.env.HOME || ""
    const base = process.env.XDG_STATE_HOME || (home ? path.join(home, ".local", "state") : "")
    if (!base) return null
    const registration = JSON.parse(readFileSync(path.join(base, "opencode", "service.json"), "utf8"))
    return registration?.pid === process.pid ? registration : null
  } catch { return null }
}

// Load a project again on the very server this code runs in, as a window's first request does.
// The address is this process's own registration, so this can neither start a server nor reach
// another one. node:http, not fetch: the host's fetch sends loopback requests, and with them the
// password, through HTTP_PROXY (measured 2.0.32).
function openLocation(directory) {
  return new Promise((resolve) => {
    const service = sharedServiceProcess()
    if (!service) { resolve(false); return }
    try {
      const url = new URL("/api/location", service.url)
      url.searchParams.set("location[directory]", directory)
      const headers = { accept: "application/json" }
      if (service.password) {
        headers.authorization = "Basic " + Buffer.from(`opencode:${service.password}`).toString("base64")
      }
      const request = http.request(url, { headers, timeout: 10000 }, (response) => {
        response.resume()
        resolve(response.statusCode === 200)
      })
      request.on("timeout", () => request.destroy(new Error("open-location-timeout")))
      request.on("error", () => resolve(false))
      request.end()
    } catch { resolve(false) }
  })
}

// The one rearm timer of each project in this process: location directory -> timer. Kept on the
// process, not this module, so the plugin of a newly installed release also takes over the timer
// its predecessor left behind.
const rearmTimers = (globalThis[Symbol.for("hearting.opencode.rearm-timers")] ??= new Map())

// A native session that is one of Hearting's own workers (its title or agent says so): never a
// recipient of a wake-up, however the record got addressed to it.
function workerSessionInfo(info) {
  return String(info?.title || "").startsWith("hearting-worker-")
    || String(info?.agent || "").startsWith("hearting-")
}

// Is this exact text one of the session's own user messages in its native history?
function userTextShown(messages, sid, text) {
  if (!Array.isArray(messages)) return false
  return messages.some((row) => {
    if (row?.info?.sessionID !== sid || row?.info?.role !== "user") return false
    const content = row?.message && typeof row.message === "object" ? row.message.content : row?.parts
    const body = typeof content === "string" ? content
      : Array.isArray(content) ? content.filter(item => item && (item.type === "text" || item.type === "input_text")
        && typeof item.text === "string").map(item => item.text).join("\n") : ""
    return body === text
  })
}

function watchReceiptLine(row) {
  const agent = row?.agent && typeof row.agent === "object" ? row.agent : {}
  // The first line (who did what) and what the notice adds (a panel watch's "one more" / last-notice line) come
  // made from the status row (`watch_head_line`, `watch_notice_lines`), the same text the other harnesses' notices
  // carry. The machine line stays last.
  const head = typeof row?.notice_head === "string" && row.notice_head ? [row.notice_head] : []
  const added = Array.isArray(row?.notice_lines) ? row.notice_lines.filter(line => typeof line === "string" && line) : []
  return [...head, ...added, `state=${row?.receipt_state || row?.state || "unknown"} agent=${agent.harness || "-"} `
    + `session_id=${agent.session_id || "-"} name=${agent.name || row?.target || "-"} `
    + `pane=${agent.pane || "-"} watch_id=${row?.watch_id || "-"} receipt=${row?.receipt || "-"}`].join("\n")
}

// One bounded sweep step; any failure is null. Ordinary steps are asynchronous;
// the last effect check uses the same operation synchronously before the write.
function carrierCommand(action, sid, handed, observe = () => {}, synchronous = false) {
  // deliver runs the whole sweep entry (expectations plus the budgeted claim
  // pass), measured past the old flat bound under load; only it gets 30 s and
  // every other action keeps 10 s. A longer deliver cannot stack calls for one
  // session: deliver() holds `busy` from its synchronous check until its
  // finally, so interval ticks in between log delivery-in-flight and spawn
  // nothing.
  const timeoutMs = action === "deliver" ? 30000 : 10000
  if (synchronous) {
    // At the effect boundary, a Promise response would leave another event-loop
    // turn in which the returned authority could become stale. Reuse the same
    // settle operation synchronously, then call promptAsync without an await.
    const target = resolveRuntimeTarget(sweepRel)
    try {
      const result = spawnSync(process.env.HEARTING_PYTHON || "python3", [target.helper, action, "--recipient-kind", CARRIER_KIND,
        "--session", sid || ""], { cwd: target.root,
        env: { ...process.env, AGENT_HOME: target.root }, input: JSON.stringify(handed || {}),
        encoding: "utf8", timeout: timeoutMs, killSignal: "SIGKILL", maxBuffer: Infinity })
      return !result.error && result.status === 0 ? JSON.parse(result.stdout || "null") : null
    } catch { return null }
  }
  return new Promise((resolve) => {
    let out = ""
    let child
    let finished = false
    const target = resolveRuntimeTarget(sweepRel)
    const detail = { action, root: target.root, helper: target.helper }
    const finish = (value, reason, extra = {}) => {
      if (finished) return
      finished = true
      clearTimeout(timer)
      if (reason) observe(reason, { ...detail, ...extra })
      resolve(value)
    }
    const timer = setTimeout(() => {
      try { child?.kill("SIGKILL") } catch {}
      finish(null, "helper-timeout")
    }, timeoutMs)
    if (!existsSync(target.root)) { finish(null, "directory-missing"); return }
    if (!existsSync(target.helper)) { finish(null, "helper-missing"); return }
    if (target.root !== root) observe("root-fallback", detail)
    try {
      child = spawn(process.env.HEARTING_PYTHON || "python3", [target.helper, action, "--recipient-kind", CARRIER_KIND, "--session", sid || ""], {
        cwd: target.root, env: { ...process.env, AGENT_HOME: target.root }, stdio: ["pipe", "pipe", "ignore"],
      })
    } catch (error) { finish(null, "spawn-error", { code: error?.code || "" }); return }
    child.on("error", (error) => finish(null, "spawn-error", { code: error?.code || "" }))
    child.stdout.on("data", (chunk) => { out += chunk })
    child.on("close", (code) => {
      if (code !== 0) { finish(null, "helper-exit", { code }); return }
      try { finish(JSON.parse(out || "null")) } catch { finish(null, "invalid-output") }
    })
    child.stdin.on("error", () => {})
    child.stdin.end(handed ? JSON.stringify(handed) : "")
  })
}

function createCompletionCarrier(ctx) {
  // A fresh registration for the same id never inherits the former one's work.
  const sessions = ctx.armedSessions ?? new Map()
  const status = new Map()
  const busy = new Set()
  const recipientCache = new Map()
  // delivery_id -> consecutive accepted sends whose receipt was never observed, and
  // sid -> delivery ids that reached CARRIER_UNOBSERVED_SEND_LIMIT (in-turn only).
  const unobservedSends = new Map()
  const deferred = new Map()
  // delivery_id -> {record, text} of the limited send: its claim may still be live,
  // and the next natural turn takes that claim over instead of claiming anew.
  const heldSends = new Map()
  const deferredIds = sid => deferred.get(sid) || new Set()
  const forgetDeferred = (sid, ids) => {
    const held = deferred.get(sid)
    for (const id of ids) { unobservedSends.delete(id); heldSends.delete(id); held?.delete(id) }
    if (held && !held.size) deferred.delete(sid)
  }
  let roots = null
  let rootsAt = 0
  let timer = null
  let peerSweep = null
  let rearmTimer = null
  let rearming = false
  let disposed = false
  const prompter = () => ctx.client?.session
  const promptable = () => !isWorkerSession() && typeof prompter()?.promptAsync === "function"
  const available = () => !disposed && promptable()
  // False once a newer plugin instance of this project has taken the timer over.
  const rearmArmed = () => !!rearmTimer && rearmTimers.get(ctx.directory) === rearmTimer
  const stopRearm = () => {
    if (rearmArmed()) rearmTimers.delete(ctx.directory)
    if (rearmTimer) clearInterval(rearmTimer)
    rearmTimer = null
  }
  const skips = new Map()
  const command = (action, sid, handed) => carrierCommand(action, sid, handed,
    (reason, extra) => log("command", sid, reason, extra))
  function log(stage, sid, reason, extra = {}) {
    if (stage === "skip" && skips.get(sid) === reason) return
    if (stage === "skip") skips.set(sid, reason)
    else skips.delete(sid)
    try {
      Promise.resolve(ctx.client?.app?.log({ body: { service: "hearting-completion-carrier",
        level: "info", message: "hearting-completion-carrier",
        extra: { module: "hearting-completion-carrier", stage, reason, sessionID: sid || "",
          pid: process.pid, directory: baseDir(ctx), ...extra },
      }})).catch(() => {})
    } catch {}
  }

  // A cheap look at this session's own records, so an idle tick spawns nothing.
  async function loadRoots(sid) {
    // Known roots are kept; none known yet (no state root, or the lookup failed) is asked again later.
    if (!roots?.length && Date.now() - rootsAt >= CARRIER_ROOTS_RETRY_MS) {
      rootsAt = Date.now()
      roots = (await command("roots", sid)) || []
      log("roots", sid, roots.length ? "resolved" : "unavailable", { roots })
    }
  }

  // Watch receipts waiting for this idle session: send them once as its next turn, then ACK.
  const watchSent = new Map()
  // Sessions whose completion carrier opened a turn; the timer's watch pass leaves those to it.
  const opened = new Set()
  async function watchWake(sid) {
    const registration = sessions.get(sid)
    if (!registration || busy.has(sid) || !available() || knownChildSession(sid)) return
    if (["busy", "retry", "blocked", "working"].includes(status.get(sid))) return
    await loadRoots(sid)
    if (sessions.get(sid) !== registration || !watchReceiptWaiting(roots, sid)) return
    busy.add(sid)
    let timeout
    try {
      const listed = await stewardCommand(["status", "--undelivered", "--json"], sid)
      let rows = []
      try { rows = JSON.parse(listed || "null")?.watches || [] } catch {}
      rows = rows.filter(row => row && typeof row.watch_id === "string"
        && /^[0-9a-f]{16}$/.test(row.watch_id) && (watchSent.get(row.watch_id) || 0) < WATCH_SEND_LIMIT)
        .slice(0, WATCH_MAX_ROWS)
      if (!rows.length) { log("skip", sid, "no-undelivered-watch"); return }
      // Read at the last moment: a turn the user started meanwhile carries it instead.
      // A deleted/forgotten session must not be prompted on a stale status read.
      if (sessions.get(sid) !== registration || ["busy", "retry", "blocked", "working"].includes(status.get(sid))) return
      const text = [WATCH_HEADER, ...rows.map(watchReceiptLine)].join("\n")
      for (const row of rows) watchSent.set(row.watch_id, (watchSent.get(row.watch_id) || 0) + 1)
      let taken = false
      let promptReason = "not-accepted"
      try {
        const result = await Promise.race([
          ctx.client.session.promptAsync({ path: { id: sid }, body: { parts: [{ type: "text", text }] } }),
          new Promise((_, reject) => { timeout = setTimeout(() => reject(new Error("carrier-timeout")), 5000) }),
        ])
        taken = Boolean(result) && result.error == null && result.response?.ok !== false
        promptReason = taken ? "accepted" : "not-accepted"
      } catch (error) { promptReason = error?.message === "carrier-timeout" ? "timeout" : "error" }
      log("watch-prompt", sid, promptReason, { watches: rows.map(row => row.watch_id) })
      if (!taken) return
      // OpenCode 2 accepts the prompt before its user message is stored: look again briefly,
      // as the completion carrier does, before taking it as never stored.
      let shown = false
      for (let look = 0; look < 7 && !shown; look++) {
        if (look) await new Promise((resolve) => setTimeout(resolve, 500))
        shown = userTextShown(await compactMessages(ctx, sid), sid, text)
      }
      if (!shown) { log("watch-prompt", sid, "sent-unobserved", { watches: rows.map(row => row.watch_id) }); return }
      for (const row of rows) {
        const acked = await stewardCommand(["ack", row.watch_id, "--carrier", CARRIER_KIND], sid)
        // Only a recorded ACK ends the send count's use; a refused one keeps counting, so a
        // receipt that cannot be acknowledged opens no more than WATCH_SEND_LIMIT turns.
        if (/\back=(created|already)\b/.test(acked || "")) watchSent.delete(row.watch_id)
      }
    } finally { clearTimeout(timeout); busy.delete(sid) }
  }

  async function owed(sid) {
    await loadRoots(sid)
    if (!sid) return false
    const now = Date.now()
    const current = await command("recipients", sid)
    let cached = recipientCache.get(sid)
    if (current && typeof current.generation === "string" && Array.isArray(current.delivery_ids)) {
      // The helper names the exact owed delivery ids from the derived inbox.
      // Follow only that list: no directory scan, no record re-read here.
      const deliveryIds = current.delivery_ids.filter(value =>
        typeof value === "string" && value.startsWith("delivery-") && !value.includes("/"))
      if (!cached || cached.generation !== current.generation || now >= cached.expiresAt) {
        cached = {
          generation: current.generation,
          digests: (Array.isArray(current.digests) ? current.digests : [])
            .filter(value => /^[0-9a-f]{64}$/.test(value)),
          deliveryIds,
          expiresAt: now + CARRIER_RECIPIENT_CACHE_MS,
          negativeUntil: 0,
        }
        recipientCache.set(sid, cached)
      } else {
        cached.deliveryIds = deliveryIds
      }
      // A deferred record no longer owed was settled elsewhere; one still owed
      // opens no turn of its own and waits for the session's next natural turn.
      const held = deferredIds(sid)
      forgetDeferred(sid, [...held].filter(id => !deliveryIds.includes(id)))
      if (cached.deliveryIds.some(id => !held.has(id))) {
        cached.negativeUntil = 0
        return true
      }
      cached.negativeUntil = now + CARRIER_NEGATIVE_CACHE_MS
      return false
    }
    if (current && typeof current.generation === "string" && Array.isArray(current.digests)) {
      if (!cached || cached.generation !== current.generation || now >= cached.expiresAt) {
        cached = {
          generation: current.generation,
          digests: current.digests.filter(value => /^[0-9a-f]{64}$/.test(value)),
          expiresAt: now + CARRIER_RECIPIENT_CACHE_MS,
          negativeUntil: 0,
        }
        recipientCache.set(sid, cached)
      }
    } else if (!cached || now >= cached.expiresAt) {
      log("skip", sid, "lineage-unavailable")
      return false
    }
    if (!cached || now < cached.negativeUntil) return false
    // Rolling-upgrade fallback only: an older helper predates delivery_ids and
    // still answers with digests. The installed helper always takes the branch
    // above, so this bounded scan is never the normal carrier path.
    for (const digest of cached.digests) {
      for (const base of roots) {
        let names = []
        try { names = readdirSync(path.join(base, "pending-delivery", digest)) } catch { continue }
        for (const name of names) {
          if (!name.startsWith("delivery-") || !name.endsWith(".json")) continue
          try {
            const record = JSON.parse(readFileSync(path.join(base, "pending-delivery", digest, name), "utf8"))
            if (record?.recipient_kind === CARRIER_KIND && OWED_STATES.has(record.state)) {
              cached.negativeUntil = 0
              return true
            }
          } catch {}
        }
      }
    }
    cached.negativeUntil = now + CARRIER_NEGATIVE_CACHE_MS
    return false
  }

  async function deliver(sid, look = true) {
    if (!sid) return
    if (busy.has(sid)) { log("skip", sid, "delivery-in-flight"); return }
    if (!available()) { log("skip", sid, isWorkerSession() ? "worker-session" : "promptAsync-unavailable"); return }
    const paused = () => ["busy", "retry", "blocked", "working"].includes(status.get(sid))
      || ["busy", "retry", "blocked", "working"].includes(pendingPeerStatus.get(sid))
    if (paused()) {
      log("skip", sid, `session-${status.get(sid)}`); return
    }
    const origin = carrierOrigin(ctx)
    const client = prompter()
    const registration = sessions.get(sid)
    const current = () => available() && registration && sessions.get(sid) === registration && !paused()
      && prompter() === client && carrierOrigin(ctx) === origin && pendingPeerRoot(ctx, sid)
    // Use the peer carrier's exact root and native status interpretation. An
    // empty complete status map is idle; unavailable or malformed is unknown.
    const nativeIdle = async () => {
      if (!current() || typeof client?.get !== "function"
          || (typeof client?.status !== "function" && typeof client?.wait !== "function")) return false
      let nativeTimeout
      const bounded = async call => {
        try {
          return await Promise.race([call, new Promise((_, reject) => {
            nativeTimeout = setTimeout(() => reject(new Error("carrier-context-timeout")), 1000)
          })])
        } finally { clearTimeout(nativeTimeout) }
      }
      try {
        const info = pendingPeerSdkData(await bounded(client.get({
          path: { id: sid }, query: { directory: origin.directory },
        })))
        if (!current() || !pendingPeerIsNativeRoot(info, sid, origin)) return false
        if (typeof client.wait === "function") {
          await bounded(client.wait({ sessionID: sid }))
          return current()
        }
        const result = await bounded(client.status({ query: { directory: origin.directory } }))
        return current() && pendingPeerNativeStatusType(pendingPeerSdkData(result), sid) === "idle"
      } catch { return false }
    }
    busy.add(sid)
    let timeout
    try {
      if (look && !(await owed(sid))) { log("skip", sid, "no-owed-record"); return }
      if (!(await nativeIdle()) || !current()) { log("skip", sid, "native-admission-withheld"); return }
      // The shared courier checks native user-message evidence before claim.
      // This read is scoped to the one session and its bounded recent history.
      const beforeMessages = await compactMessages(ctx, sid)
      if (!Array.isArray(beforeMessages)) { log("skip", sid, "native-history-unavailable"); return }
      const claimed = await command("deliver", sid, { messages: beforeMessages })
      if (!claimed?.text || !Array.isArray(claimed.records) || !claimed.records.length) {
        log("skip", sid, claimed === null ? "claim-unavailable" : "nothing-claimed"); return
      }
      log("claim", sid, "claimed", { deliveries: claimed.records.map(record => record.delivery_id) })
      const held = deferredIds(sid)
      if (claimed.records.every(record => held.has(record.delivery_id))) {
        // Nothing new to say: the deferred records keep waiting for a natural turn.
        await command("release", sid, { records: claimed.records })
        log("skip", sid, "resend-limit-deferred", { deliveries: [...held] })
        return
      }
      if (claimed.records.every(record => record.waits === true)) {
        // Only quiet notices to a supervising session (a short or metric-less normal end):
        // no turn of their own; they ride the next natural turn (session_notice).
        if (!deferred.has(sid)) deferred.set(sid, new Set())
        for (const record of claimed.records) deferred.get(sid).add(record.delivery_id)
        await command("release", sid, { records: claimed.records })
        log("skip", sid, "quiet-waits-for-next-turn", { deliveries: claimed.records.map(record => record.delivery_id) })
        return
      }
      const canSend = await nativeIdle()
      // A second native read is the final output/send recheck. If another
      // carrier's exact receipt appeared after our first read, settle it here
      // and never submit this copy to promptAsync. Keep this claim/receipt
      // recheck after the native admission awaits, including when admission
      // failed: historical exact receipts still settle without a new send.
      const finalMessages = await compactMessages(ctx, sid)
      let beforeSend = await command("settle", sid, {
        records: claimed.records, messages: finalMessages, text: claimed.text,
      })
      if (!beforeSend) {
        await command("release", sid, { records: claimed.records })
        log("settle", sid, "native-recheck-unavailable-released")
        return
      }
      if (!beforeSend.records?.length) {
        log("settle", sid, "native-receipt-before-send", {
          received: beforeSend?.received_ids?.length ?? null,
          acked: beforeSend?.settled_count ?? null,
        })
        return
      }
      if (beforeSend.unknown_ids?.length && beforeSend.received_ids?.length) {
        log("settle", sid, "partial-native-observation-held", {
          received: beforeSend.received_ids.length, unknown: beforeSend.unknown_ids.length,
        })
        return
      }
      if (!beforeSend.text) {
        await command("release", sid, { records: beforeSend.records })
        log("settle", sid, "empty-context-released")
        return
      }
      // Revalidate after the asynchronous helper response too. No native read
      // follows this transport-boundary check; exact receipts still settle first.
      beforeSend = carrierCommand("settle", sid, {
        records: claimed.records, messages: finalMessages, text: claimed.text,
      }, (reason, extra) => log("command", sid, reason, extra), true)
      if (!beforeSend) {
        await command("release", sid, { records: claimed.records })
        log("settle", sid, "effect-boundary-unavailable-released")
        return
      }
      if (!beforeSend?.text || !beforeSend.records?.length || beforeSend.unknown_ids?.length) {
        log("settle", sid, "effect-boundary-withheld")
        return
      }
      // No await between this last local/identity check and promptAsync.
      // Only the remaining claims validated by settle may be released here.
      if (!canSend || !Array.isArray(finalMessages) || !current()) {
        await command("release", sid, { records: beforeSend.records })
        log("skip", sid, "final-admission-withheld-released")
        return
      }
      opened.add(sid)
      let taken = false
      let promptReason = "not-accepted"
      let httpStatus
      try {
        const result = await Promise.race([
          client.promptAsync({ path: { id: sid },
            body: { parts: [{ type: "text", text: beforeSend.text }] } }),
          new Promise((_, reject) => { timeout = setTimeout(() => reject(new Error("carrier-timeout")), 5000) }),
        ])
        taken = Boolean(result) && result.error == null && result.response?.ok !== false
        httpStatus = result?.response?.status
        promptReason = taken ? "accepted" : "not-accepted"
      } catch (error) { promptReason = error?.message === "carrier-timeout" ? "timeout" : "error" }
      log("prompt", sid, promptReason, { httpStatus })
      // SDK acceptance and process completion are not receipt evidence. Settle
      // only if this exact marker now exists in this native session's user
      // history; otherwise release the claim for the existing fallback.
      let observed = await command("settle", sid, {
        records: beforeSend.records, messages: await compactMessages(ctx, sid), text: beforeSend.text,
      })
      // OpenCode 2 accepts the prompt before its user message is persisted
      // (measured 2.0.32: the history read right after acceptance can miss it).
      // Look again briefly before handing the claim back to the fallback.
      for (let retry = 0; taken && retry < 6 && !(observed?.received_ids || []).length; retry++) {
        await new Promise((resolve) => setTimeout(resolve, 500))
        observed = await command("settle", sid, {
          records: beforeSend.records, messages: await compactMessages(ctx, sid), text: beforeSend.text,
        })
      }
      const received = new Set(observed?.received_ids || [])
      const releaseRecords = (beforeSend.records || []).filter(
        record => !received.has(record.delivery_id))
      // A prompt the native API accepted (or that timed out unanswered) may still
      // persist: it is sent, not unsent. Keep the claim, as the V2 peer courier
      // keeps an unverified row: the next idle pass settles it from history, and
      // only the existing claim lease, once expired, makes it deliverable again.
      const sent = taken || promptReason === "timeout"
      const released = releaseRecords.length && !sent
        ? await command("release", sid, { records: releaseRecords }) : { count: 0 }
      forgetDeferred(sid, [...received])
      // After CARRIER_UNOBSERVED_SEND_LIMIT such sends in a row the record opens no
      // further turn; its claim lease still expires, so it stays owed, not dropped.
      const limited = []
      if (sent) {
        for (const record of releaseRecords) {
          const count = (unobservedSends.get(record.delivery_id) || 0) + 1
          unobservedSends.set(record.delivery_id, count)
          if (count >= CARRIER_UNOBSERVED_SEND_LIMIT) {
            if (!deferred.has(sid)) deferred.set(sid, new Set())
            deferred.get(sid).add(record.delivery_id)
            heldSends.set(record.delivery_id, { record, text: beforeSend.text })
            limited.push(record.delivery_id)
          }
        }
      }
      log("settle", sid, received.size ? "native-receipt"
        : sent ? "sent-unobserved-held" : "release-fallback", {
        received: received.size, acked: observed?.settled_count ?? null,
        released: released?.count ?? null, prompt_accepted: taken,
        ...(limited.length ? { resend_limit_reached: limited } : {}),
      })
    } catch (error) {
      log("skip", sid, "delivery-error", { error: String(error?.message || error).slice(0, 180) })
    } finally {
      clearTimeout(timeout)
      busy.delete(sid)
    }
  }

  return {
    async activate(sid) {
      if (!sid || !available()) return false
      const registration = sessions.get(sid)
      const result = await command("activate", sid)
      if (result === null || disposed || sessions.get(sid) !== registration) return false
      // The existing timer and idle callback deliver the retained receipt;
      // session creation by itself never acknowledges it.
      this.env(sid)
      return true
    },
    // The env a tool command of `sid` carries: only a runtime that will carry the receipt says so.
    env(sid) {
      if (!sid || !available()) return null
      // A child (task) session's turn belongs to its parent; deliver() admits root
      // sessions only, so a launch from it must not be told this carrier will wake it.
      if (knownChildSession(sid)) return null
      if (!sessions.has(sid)) sessions.set(sid, {})
      if (!timer) {
        timer = setInterval(() => {
          const v2 = ctx.nativeHost === "v2"
          const peers = []
          for (const [id, entry] of sessions) {
            if (v2 && v2ForeignSession(ctx, id)) continue
            if (!v2) {
              // V1 handles idle events directly and keeps its original timer order.
              opened.delete(id)
              deliver(id).catch(() => {}).finally(() => {
                if (status.get(id) === "idle" && !opened.has(id)) watchWake(id).catch(() => {})
              })
              if (status.get(id) === "idle") peers.push(id)
              continue
            }
            // Timers inherit the first session's async context. Even a normal
            // completion check must use its own session's directory and role.
            if (!entry.idle && !entry.chain) {
              opened.delete(id)
              entry.chain = v2ActiveSession.run(id, async () => {
                await deliver(id).catch(() => {})
                if (sessions.get(id) === entry && !entry.idle && status.get(id) === "idle" && !opened.has(id)) {
                  await watchWake(id).catch(() => {})
                }
              }).finally(() => { entry.chain = null })
            }
            if (entry.idle || status.get(id) === "idle" || !status.has(id)) peers.push([id, entry])
          }
          if (!v2) {
            for (const id of peers) pendingPeerDelivery(ctx, id).catch(() => {})
            return
          }
          if (peerSweep) return peerSweep
          // One peer pass at a time across all sessions. Re-read the idle
          // marker after earlier work: the event may still be projecting.
          peerSweep = (async () => {
            for (const [id, entry] of peers) {
              await v2ActiveSession.run(id, async () => {
                if (entry.chain) await entry.chain
                if (sessions.get(id) !== entry) return
                const idle = entry.idle
                if (!idle) {
                  if (!status.has(id) || status.get(id) === "idle") await pendingPeerDelivery(ctx, id)
                  return
                }
                if (!idle.ready) return
                // A later idle replaces this marker. Its follow-up belongs to
                // the next sweep, even if it arrived during a history read.
                const current = () => sessions.get(id) === entry && entry.idle === idle
                try {
                  await pendingPeerDelivery(ctx, id)
                  if (current()) await deliver(id, false)
                  if (current()) await watchWake(id)
                } finally {
                  if (current()) entry.idle = null
                }
              }).catch(() => {})
            }
          })().finally(() => { peerSweep = null })
          return peerSweep
        }, CARRIER_INTERVAL_MS)
        timer.unref?.()
      }
      log("env", sid, "carrier-armed")
      return `${CARRIER_KIND}:${sid}`
    },
    // OpenCode 2 runs this plugin in the shared service, where a resting session raises no event
    // and no tool command until its next turn: nothing else would arm it for a peer 글 that
    // arrives meanwhile (or after this instance was set up again). So look, now and every
    // CARRIER_REARM_MS, at the owed peer recipients in the pending store (peerRowCandidates).
    // One is armed only when the native read proves it a root, non-worker session of this
    // directory: another window, a child or a worker is never armed, so location instances
    // cannot arm (and double-send) the same session. A bare completion record names
    // no sid to enumerate and stays out, but a completion's courier row does (see
    // peerRowCandidates), so a resting session owed only a completion still rearms
    // here. Lineage successors stay out - they are confirmed only by the helper on
    // an armed pass - and are reached by natural arming alone (created/idle/tool).
    // One pass at a time; the scan itself is the shared cache.
    //
    // OpenCode unloads a project after 60 minutes without a turn, and this instance with it, while
    // its windows stay open. Only this timer outlives that (dispose), and then its look sends
    // nothing: when a row waits that nobody has claimed, it loads the project again, and the plugin
    // instance that comes up takes the timer over and delivers through its own admission checks.
    // OpenCode ends the turns still waiting on a question or a permission before it unloads
    // (measured 2.0.32), so no open question is behind the project it loads.
    async rearmIdleOwed() {
      const unloaded = disposed
      if (rearming || !rearmArmed() || !promptable()) return
      const origin = carrierOrigin(ctx)
      const client = prompter()
      if (!origin || typeof client?.get !== "function") return
      if (!sharedServiceProcess()) return
      rearming = true
      let timeout
      const bounded = async call => {
        try {
          return await Promise.race([call, new Promise((_, reject) => {
            timeout = setTimeout(() => reject(new Error("carrier-rearm-timeout")), 2000)
          })])
        } finally { clearTimeout(timeout) }
      }
      const live = () => rearmArmed() && disposed === unloaded && promptable()
        && prompter() === client && carrierOrigin(ctx) === origin
      try {
        await loadRoots("")
        if (!roots?.length || !live()) return
        for (const sid of peerRowCandidates(roots, unloaded)) {
          if (typeof sid !== "string" || !sid || sessions.has(sid) || busy.has(sid)
              || knownChildSession(sid) || v2ForeignSession(ctx, sid)
              || v2WorkerSessions.has(sid)) continue
          let info = null
          try { info = pendingPeerSdkData(await bounded(client.get({
            path: { id: sid }, query: { directory: origin.directory } }))) } catch {}
          if (!live() || !pendingPeerIsNativeRoot(info, sid, origin) || workerSessionInfo(info)
              || info?.time?.archived) continue
          if (unloaded) {
            // The delivering pass's own listing leaves out a pending row whose duty has ended; such a
            // row must not load the project every hour. An unreadable listing leaves it to that pass.
            const rows = await pendingPeerCommandAsync(sid, ["--v2-window", "", ""])
            if (!live()) return
            if (Array.isArray(rows) && !rows.some(row => row?.state === "pending" && !row.rpc_claim)) continue
            const opened = await openLocation(ctx.directory)
            log("reopen", sid, opened ? "owed-after-unload" : "open-failed")
            // Done once loaded, whether or not a plugin came up: one removed or switched off
            // meanwhile leaves no timer asking for it again. A failed open is tried at the next look.
            if (opened) stopRearm()
            return
          }
          log("rearm", sid, "idle-owed-record")
          this.env(sid)
        }
      } catch {} finally { clearTimeout(timeout); rearming = false }
    },
    startRearm() {
      if (rearmTimer || ctx.nativeHost !== "v2") return
      clearInterval(rearmTimers.get(ctx.directory))
      rearmTimer = setInterval(() => { this.rearmIdleOwed().catch(() => {}) }, CARRIER_REARM_MS)
      rearmTimer.unref?.()
      rearmTimers.set(ctx.directory, rearmTimer)
      this.rearmIdleOwed().catch(() => {})
    },
    // The natural-turn leg for deferred records: a user prompt or a completed tool of a
    // running turn carries them, as Claude's UserPromptSubmit/PostToolUse context does.
    // The text reaches this turn's next model call, so it is acked here (at-least-once).
    async inTurn(sid) {
      if (!sid || !deferredIds(sid).size || !available() || knownChildSession(sid)) return ""
      if (busy.has(sid)) return ""
      busy.add(sid)
      try {
        const messages = await compactMessages(ctx, sid)
        const history = Array.isArray(messages) ? messages : []
        // The limited send still holds its claim lease (a fresh claim is refused until
        // it expires). Take that exact claim over: settle revalidates the record, its
        // claim owner, live lease and recipient, and returns only what is still owed.
        // An expired or changed claim comes back empty and the ordinary claim follows.
        let claimed = null
        const sends = [...deferredIds(sid)].map(id => heldSends.get(id)).filter(Boolean)
        const sent = sends.find(item => item.text)
        if (sent) {
          const inherited = await command("settle", sid, {
            records: sends.map(item => item.record), messages: history, text: sent.text })
          forgetDeferred(sid, inherited?.received_ids || [])
          if (inherited?.text && inherited.records?.length && !inherited.unknown_ids?.length) claimed = inherited
        }
        if (!claimed) claimed = await command("deliver", sid, { messages: history })
        if (!claimed?.text || !Array.isArray(claimed.records) || !claimed.records.length) return ""
        const acked = await command("ack", sid, { records: claimed.records })
        const ids = claimed.records.map(record => record.delivery_id)
        forgetDeferred(sid, ids)
        log("in-turn", sid, "carried", { deliveries: ids, acked: acked?.count ?? null })
        return claimed.text
      } catch (error) {
        log("skip", sid, "in-turn-error", { error: String(error?.message || error).slice(0, 180) })
        return ""
      } finally { busy.delete(sid) }
    },
    status(sid, type) { if (sid && type) status.set(sid, type) },
    // Mark synchronously; let the existing sweep take it after projection.
    markIdle(sid) {
      const entry = sessions.get(sid)
      if (entry) entry.idle = { ready: false }
    },
    idleReady(sid) {
      const idle = sessions.get(sid)?.idle
      if (idle) idle.ready = true
    },
    // A finished turn also looks past its own records (a seat handover stores them elsewhere).
    async idle(sid) {
      if (!sid) return
      status.set(sid, "idle")
      if (!sessions.has(sid)) return
      await deliver(sid, false)
      await watchWake(sid)
    },
    forget(sid) {
      sessions.delete(sid); status.delete(sid); forgetDeferred(sid, [...deferredIds(sid)])
      recipientCache.delete(sid)
      opened.delete(sid)
      skips.delete(sid)
    },
    dispose(silent = false) {
      if (!silent) log("dispose", "", "context-disposed", { sessions: [...sessions.keys()] })
      disposed = true
      if (timer) clearInterval(timer); timer = null
      // In the shared service the rearm timer stays, to load this project again (rearmIdleOwed).
      if (rearmTimer && !sharedServiceProcess()) stopRearm()
      sessions.clear()
    },
  }
}

// Session card / tidy notice: `session_tidy.py hook` records the event and prints
// what this session is due, once. Every failure is empty (no card, no throw).
function collectCard(event, sid, cwd, prompt = "", promptMeta = null) {
  if (!sid || isWorkerSession()) return { text: "", pending: null }
  const result = spawnSync(process.env.HEARTING_PYTHON || "python3", [sessionTidy, "hook", "--harness", "opencode",
    "--event", event, "--session-id", sid, "--cwd", cwd, "--format", "json"], {
    cwd: root,
    env: { ...process.env, AGENT_HOME: root },
    input: JSON.stringify(promptMeta ? { prompt, prompt_meta: promptMeta } : { prompt }),
    encoding: "utf8",
    timeout: 4000,
    killSignal: "SIGKILL",
  })
  if (result.error || result.status !== 0) return { text: "", pending: null }
  try {
    const value = JSON.parse(result.stdout || "{}")
    return {
      text: String(value.additionalContext || "").trim(),
      pending: value.deferredConsumed || null,
    }
  } catch { return { text: "", pending: null } }
}

function collectCardPayload(event, sid, cwd, prompt = "") {
  if (!sid || isWorkerSession()) return { additionalContext: "", humanNotice: "" }
  const result = spawnSync(process.env.HEARTING_PYTHON || "python3", [sessionTidy, "hook", "--harness", "opencode",
    "--event", event, "--session-id", sid, "--cwd", cwd, "--format", "json", "--human-only"], {
    cwd: root, env: { ...process.env, AGENT_HOME: root }, input: JSON.stringify({ prompt }),
    encoding: "utf8", timeout: 4000, killSignal: "SIGKILL",
  })
  if (result.error || result.status !== 0) return { additionalContext: "", humanNotice: "" }
  try {
    const value = JSON.parse(result.stdout || "{}")
    return { additionalContext: String(value.additionalContext || ""), humanNotice: String(value.humanNotice || "") }
  } catch { return { additionalContext: "", humanNotice: "" } }
}

function showHistoryNotice(ctx, sid, notice) {
  if (!notice || !sid || historyNoticeSettledBySession.has(sid)) return
  historyNoticeSettledBySession.add(sid)
  showContextAlert(ctx, notice)
}

function collectHistoryNotice(ctx, sid, cwd, prompt = "", settleEmpty = false) {
  if (!sid || isWorkerSession() || historyNoticeSettledBySession.has(sid)) return
  const payload = collectCardPayload("start", sid, cwd, prompt)
  showHistoryNotice(ctx, sid, payload.humanNotice)
  if (settleEmpty) historyNoticeSettledBySession.add(sid)
}

function appendContext(output, text) {
  if (!text) return
  if (!Array.isArray(output.system)) output.system = []
  output.system.push(text)
}

// What only the recipient's agent reads beside a peer prompt: the one shared reader every harness
// calls (`peer-message.py receiver_guidance_once`), split as `receiver_guidance_parts` into the
// ordinary `guidance` and a secret answer's full text (`secret`, see `peerSecretBySession`).
// `null` when the reader failed, so a caller keeps what it already holds.
function peerGuidanceFor(sid, prompt, cwd) {
  const guidance = spawnSync(
    process.env.HEARTING_PYTHON || "python3",
    ["-c", "import importlib.util, json, sys; s=importlib.util.spec_from_file_location('peer', 'utilities/peer-message.py'); m=importlib.util.module_from_spec(s); s.loader.exec_module(m); d=json.load(sys.stdin); print(json.dumps(m.receiver_guidance_parts(d.get('prompt', ''), d.get('recipient'), cwd=d.get('cwd'))))"],
    { cwd: root, env: { ...process.env, AGENT_HOME: root }, encoding: "utf8", timeout: 4000,
      input: JSON.stringify({ prompt, recipient: { harness: "opencode", session_id: sid }, cwd }) })
  if (guidance.status !== 0) return null
  try {
    const parts = JSON.parse(guidance.stdout || "null")
    return { guidance: String(parts?.guidance || "").trim(), secret: String(parts?.secret || "").trim() }
  } catch { return null }
}

// A resume's or a peer prompt's guidance: the ordinary part replaces the held one, a secret answer's
// full text is added to the session's held secrets. An empty or failed read keeps what is held.
function setPeerGuidance(sid, parts) {
  if (!parts || !(parts.guidance || parts.secret)) return false
  peerGuidanceBySession.set(sid, parts.guidance)
  holdPeerSecret(sid, parts.secret)
  return true
}

// F-100c -- receive side of a herdr steer, harness-neutral: a steward appends
// `(peer-from: <harness> <sid> <name>)` to the prompt body; the receiver writes its
// own `notice` peer_message_v1 under its exact session id (same record the Claude
// hook and the Codex hook write). Detached, fail-soft, never blocks the turn.
function spawnPeerNotice(sid, prompt, cwd) {
  if (!sid || !prompt || !looksLikePeerPrompt(prompt)) return
  const tool = path.join(root, "utilities", "peer-message.py")
  const args = [tool, "receive",
    "--from-project", path.basename(cwd || ""),
    "--to-harness", "opencode",
    "--to-session-id", sid]
  try {
    const child = spawn(process.env.HEARTING_PYTHON || "python3", args, {
      cwd: root,
      env: { ...process.env, AGENT_HOME: root },
      stdio: ["pipe", "ignore", "ignore"],
      detached: true,
    })
    child.on("error", () => {})
    child.stdin.end(prompt)
    child.unref()
  } catch {}
}

// A trailer-form text, or a display-form one (`— [d4]` as the last line, `↳ ` first). The same
// gate as `peer-message.looks_like_peer_text`; a test keeps the two equal.
const PEER_DISPLAY_TAIL = /^— (?:\[(?:[0-9a-f]{2}|\?)\]|claude|codex|opencode)(?: [^\n]{1,80})?[ \t]*$/m
const PEER_DISPLAY_LINE = /^\s*(?:<pasted_content[^>]*>\s*)?↳ /
function looksLikePeerPrompt(prompt) {
  return typeof prompt === "string" && prompt !== ""
    && (prompt.includes("peer-from:") || prompt.includes("runtime-from:")
      || PEER_DISPLAY_LINE.test(prompt.slice(0, 300)) || PEER_DISPLAY_TAIL.test(prompt.slice(-400)))
}

// The `pending` and `context` commands below pass `HEARTING_PEER_DISPLAY_GATE: "2"`: this plugin's
// own gate (above) reads the display forms, and only then does the Python side leave the sign a
// sender looks for. `AGENT_HOME` may name a `current` link, so a plugin loaded before the forms
// existed (its gate cannot read them) can run beside a release whose Python would otherwise leave
// it. Receiving a text (`spawnPeerNotice`) leaves no sign.
//
// Pending transport uses the current plugin client and exact callback SID. It
// never touches the TUI draft or system-transform output. Acceptance is queued;
// only persisted exact text followed by a completed assistant turn acknowledges.
function pendingPeerCommand(sid, options = []) {
  if (!sid) return null
  const result = spawnSync(process.env.HEARTING_PYTHON || "python3", [path.join(root, "utilities", "peer-message.py"),
    "pending", "--to-harness", "opencode", "--to-session-id", sid, ...options], {
    cwd: root, env: { ...process.env, AGENT_HOME: root, HEARTING_PEER_DISPLAY_GATE: "2" }, encoding: "utf8", timeout: 1500,
  })
  if (result.status !== 0) return null
  try { return JSON.parse(result.stdout || "null") } catch { return null }
}

function pendingPeerTransition(sid, options) {
  if (!sid) return false
  const result = spawnSync(process.env.HEARTING_PYTHON || "python3", [path.join(root, "utilities", "peer-message.py"),
    "pending", "--to-harness", "opencode", "--to-session-id", sid, ...options], {
    cwd: root, env: { ...process.env, AGENT_HOME: root, HEARTING_PEER_DISPLAY_GATE: "2" }, encoding: "utf8", timeout: 1500,
  })
  return result.status === 0
}

// The same `pending` command without holding the service's event loop. OpenCode 2
// hosts every attached TUI's sessions in one service process, so a synchronous
// child there stalls every window (measured 2.0.32: nine idle sessions polled
// every 5 s put service p95 at 1.06 s). Listing and receipt transitions use this;
// the reserve/begin-write pair right before a send stays synchronous.
function pendingPeerSpawn(sid, options, timeoutMs) {
  return new Promise((resolve) => {
    let out = ""
    let child
    let finished = false
    const finish = (code) => { if (finished) return; finished = true; clearTimeout(timer); resolve({ code, out }) }
    const timer = setTimeout(() => { try { child?.kill("SIGKILL") } catch {} finish(null) }, timeoutMs)
    try {
      child = spawn(process.env.HEARTING_PYTHON || "python3", [path.join(root, "utilities", "peer-message.py"),
        "pending", "--to-harness", "opencode", "--to-session-id", sid, ...options], {
        cwd: root, env: { ...process.env, AGENT_HOME: root, HEARTING_PEER_DISPLAY_GATE: "2" }, stdio: ["ignore", "pipe", "ignore"],
      })
    } catch { finish(null); return }
    child.on("error", () => finish(null))
    child.stdout.on("data", (chunk) => { out += chunk })
    child.on("close", (code) => finish(code))
  })
}

async function pendingPeerCommandAsync(sid, options = [], timeoutMs = 1500) {
  if (!sid) return null
  const { code, out } = await pendingPeerSpawn(sid, options, timeoutMs)
  if (code !== 0) return null
  try { return JSON.parse(out || "null") } catch { return null }
}

async function pendingPeerTransitionAsync(sid, options, timeoutMs = 1500) {
  if (!sid) return false
  return (await pendingPeerSpawn(sid, options, timeoutMs)).code === 0
}

// `peer-message.py context` for one finished tool, without blocking the service.
// The helper records a receipt only after it has flushed one complete JSON line,
// so a complete line is delivered text even if the child is killed afterwards; a
// partial line means no flush, and the rows stay with their recovery owner.
// On timeout the child is killed and its stdout is still drained to `close`, so a
// line it flushed before the kill is parsed, not dropped; `drainMs` bounds that.
function peerToolContextAsync(sid, timeoutMs = 2500, drainMs = 1000) {
  return new Promise((resolve) => {
    let out = ""
    let child
    let finished = false
    let drain
    // `text` rides the tool result; `system` (a secret answer's full text) goes to the system
    // context of the tool loop's next model call, which the person's TUI does not draw.
    const parse = () => {
      const line = out.split("\n").find((value) => value.trim())
      if (!line) return { text: "", system: "" }
      try {
        const printed = JSON.parse(line)
        const text = printed?.hookSpecificOutput?.additionalContext ?? printed?.context
        return { text: typeof text === "string" ? text : "",
          system: typeof printed?.system === "string" ? printed.system : "" }
      } catch { return { text: "", system: "" } }
    }
    const finish = () => {
      if (finished) return
      finished = true; clearTimeout(timer); clearTimeout(drain); resolve(parse())
    }
    const timer = setTimeout(() => {
      try { child?.kill("SIGKILL") } catch {}
      if (!child?.stdout) { finish(); return }
      drain = setTimeout(finish, drainMs)
    }, timeoutMs)
    try {
      child = spawn(process.env.HEARTING_PYTHON || "python3", [path.join(root, "utilities", "peer-message.py"),
        "context", "--to-harness", "opencode", "--to-session-id", sid,
        "--event", "PostToolUse", "--native-delivery"], {
        cwd: root, env: { ...process.env, AGENT_HOME: root, HEARTING_PEER_DISPLAY_GATE: "2" }, stdio: ["ignore", "pipe", "ignore"],
      })
    } catch { finish(); return }
    child.on("error", () => finish())
    child.stdout.on("data", (chunk) => { out += chunk })
    child.on("close", () => finish())
  })
}

let darwinStart // macOS: one `ps` for this process; its start never changes
function pendingPeerProcessIdentity() {
  try {
    if (process.platform === "darwin") {
      // No /proc there: the session shell's own reader gives the start utilities/process_row.py reads.
      const reader = path.join(root, "utilities", "session-shell", "process-row.cjs")
      darwinStart ||= createRequire(reader)(reader).processRow(process.pid)?.start
      return darwinStart ? { pid: process.pid, start: darwinStart } : null
    }
    const stat = readFileSync("/proc/self/stat", "utf8")
    const split = stat.lastIndexOf(") ")
    const start = stat.slice(split + 2).trim().split(/\s+/)[19]
    return split >= 0 && /^\d+$/.test(start) ? { pid: process.pid, start } : null
  } catch { return null }
}

function reconnectPeerObligations() {
  let lifecycleRoot = pluginRoot
  try { lifecycleRoot = realpathSync(pluginRoot) } catch {}
  const child = spawn(process.env.HEARTING_PYTHON || "python3", [path.join(root, "utilities", "peer-steward.py"),
    "__ensure-obligations", "--lifecycle-root", lifecycleRoot], {
    cwd: root, env: { ...process.env, AGENT_HOME: root },
    stdio: "ignore", detached: true,
  })
  child.on("error", () => {})
  child.unref()
}

const pendingPeerBusy = new Set()
const pendingPeerStatus = new Map()
const pendingPeerTraceAt = new Map()

function pendingPeerTrace(ctx, sid, stage, reason, extra = {}) {
  const key = `${sid}:${stage}:${reason}`
  const now = Date.now()
  if (now < (pendingPeerTraceAt.get(key) || 0)) return
  if (pendingPeerTraceAt.size >= 256) pendingPeerTraceAt.delete(pendingPeerTraceAt.keys().next().value)
  pendingPeerTraceAt.set(key, now + 60000)
  const traceReason = `native-peer-delivery:${stage}:${reason}`
  peerIdentityLog(ctx, "native-peer-delivery", traceReason, {
    module: "hearting-native-peer-delivery", diagnostic: traceReason,
    sessionID: sid, stage, delivery_reason: reason, ...extra,
  })
}

function pendingPeerSdkMeta(result, sid) {
  const hasData = !!result && typeof result === "object" && Object.hasOwn(result, "data")
  const data = hasData ? result.data : undefined
  const info = data?.info
  return {
    response_ok: result?.response?.ok === true,
    response_status: Number.isFinite(result?.response?.status) ? result.response.status : null,
    sdk_error_name: typeof result?.error?.name === "string" ? result.error.name : null,
    data_present: hasData,
    data_type: Array.isArray(data) ? "array" : data === null ? "null" : typeof data,
    data_count: Array.isArray(data) ? data.length : undefined,
    data_key_count: data && typeof data === "object" && !Array.isArray(data)
      ? Object.keys(data).length : undefined,
    message_role: typeof info?.role === "string" ? info.role : undefined,
    message_session_match: typeof info?.sessionID === "string" ? info.sessionID === sid : undefined,
    message_id_present: typeof info?.id === "string" && !!info.id,
    part_types: Array.isArray(data?.parts)
      ? [...new Set(data.parts.filter((part) => typeof part?.type === "string").map((part) => part.type))]
      : undefined,
  }
}

function pendingPeerRoot(ctx, sid) {
  if (ctx?.nativeHost === "v2") return typeof sid === "string" && !!sid && !!carrierOrigin(ctx)
  const origin = paneNativeOrigin
  const binding = paneContexts.get(ctx)
  if (!binding?.active || !binding.ownsOrigin || paneOwningContext !== ctx
      || !origin || origin.state === "invalidated") return false
  if (origin.sid !== sid && !(origin.bare && tuiSelectionRead(sid))) return false
  try { return realpathSync(ctx.directory) === origin.directory } catch { return false }
}

function pendingPeerRootBlockReason(ctx, sid) {
  if (ctx?.nativeHost === "v2") return carrierOrigin(ctx) ? "owned" : "directory-unavailable"
  const origin = paneNativeOrigin
  const binding = paneContexts.get(ctx)
  if (!origin) return "origin-unavailable"
  if (!binding?.active) return "binding-inactive"
  if (!binding.ownsOrigin) return "binding-not-owner"
  if (paneOwningContext !== ctx) return "context-not-owner"
  if (origin.state === "invalidated") return "origin-invalidated"
  if (origin.sid !== sid) {
    if (!origin.bare) return "argv-session-mismatch"
    if (!tuiSelectionRead(sid)) return "tui-selection-mismatch"
  }
  try {
    if (realpathSync(ctx.directory) !== origin.directory) return "directory-mismatch"
  } catch { return "directory-unavailable" }
  return "owned"
}

// OpenCode 2 runs server plugins inside its shared background service
// (`opencode serve --service`), not inside the TUI process: one service hosts
// every session of every TUI attached to it, with its own argv, pid and cwd.
// The TUI-process origin proof below can never match there (measured on
// 2.0.32, 2026-11-10), so a V2 context proves the exact native session
// instead: the delivery record names the session id, and the carriers admit it
// only when the native session is a root session located in this plugin
// instance's directory (pendingPeerIsNativeRoot with carrierOrigin).
const v2CarrierOrigins = new WeakMap()
function carrierOrigin(ctx) {
  if (ctx?.nativeHost !== "v2") return paneNativeOrigin
  let origin = v2CarrierOrigins.get(ctx)
  if (!origin) {
    try { origin = { directory: realpathSync(ctx.directory), state: "v2-service", v2: true } } catch { return null }
    v2CarrierOrigins.set(ctx, origin)
  }
  return origin
}

function pendingPeerSdkData(result) {
  if (!result || typeof result !== "object" || result.error != null
      || result.response?.ok !== true || result.response.status !== 200
      || !Object.hasOwn(result, "data")) return null
  return result.data
}

function pendingPeerSdkNoContent(result) {
  return !!result && typeof result === "object" && result.error == null
    && result.response?.ok === true && result.response.status === 204
}

function pendingPeerIsNativeRoot(info, sid, origin) {
  if (!info || typeof info !== "object" || Array.isArray(info)
      || info.id !== sid || typeof info.projectID !== "string"
      || !info.time
      || !Number.isFinite(info.time.created) || !Number.isFinite(info.time.updated)
      || (info.parentID !== undefined && info.parentID !== null)) return false
  const directory = info.location?.directory
  if (typeof directory === "string") {
    // V2 Session.Info uses location, with optional title and no slug/version.
    if (info.title !== undefined && typeof info.title !== "string") return false
    try { return realpathSync(directory) === origin.directory } catch { return false }
  }
  if (typeof info.directory !== "string" || typeof info.slug !== "string"
      || typeof info.title !== "string" || typeof info.version !== "string") return false
  try { return realpathSync(info.directory) === origin.directory } catch { return false }
}

function pendingPeerNativeStatusType(statuses, sid) {
  if (!statuses || typeof statuses !== "object" || Array.isArray(statuses)) return null
  const valid = (value) => value && typeof value === "object" && !Array.isArray(value)
    && (value.type === "idle" || value.type === "busy"
      || (value.type === "retry" && Number.isFinite(value.attempt)
        && typeof value.message === "string" && Number.isFinite(value.next)))
  if (!Object.entries(statuses).every(([id, value]) => id && valid(value))) return null
  const current = statuses[sid]
  return current === undefined ? "idle" : current.type
}

function nativeMessageTime(info) {
  const value = Number(info?.time?.created)
  return Number.isFinite(value) && value > 0 ? (value < 1e12 ? value * 1000 : value) : 0
}

// The text this courier sends for a row: the delay header fixed on the row at its
// first send (by the python reserve/begin-write boundary) in front of the sealed
// text, else the sealed text itself. History matching uses this same text, so a
// late row's send and its receipt compare equal. The sealed text stays `row.text`
// for the reserve byte check and for guidance parsing.
// A row the shell window typed is listed with the text it typed (`window_text`).
function peerSendText(row) {
  if (row?.window_text) return row.window_text
  return row && typeof row.delay_header === "string" && row.delay_header
    && typeof row.text === "string" ? row.delay_header + row.text : row?.text
}

// The earliest native message (ms) that can be this row's. A one-line text can repeat in a
// conversation, so a row the window typed counts only from its hand-over.
function peerSentSince(row) {
  return Number(row.window_text ? row.handed_over_at : row.created) * 1000 - 2000
}

// A row the shell window typed is received by the prompt callback of that message. When the
// session ran without this plugin then, no callback came (12-21: an answer stayed `queued` and its
// question open): the message found in the conversation goes to the same receive now.
function receiveWindowTyped(ctx, sid, row, message) {
  spawnPeerNotice(sid, promptText(message), baseDir(ctx))
  pendingPeerTrace(ctx, sid, "receipt", "window-typed-receive", { refs: [row.ref] })
}

async function pendingPeerDelivery(ctx, sid) {
  const inFlight = !!sid && pendingPeerBusy.has(sid)
  const worker = isWorkerSession()
  if (!sid || inFlight || worker) {
    if (sid && (paneNativeOrigin?.sid === sid || paneNativeOrigin?.bare)) pendingPeerTrace(ctx, sid, "guard", "inactive-session", {
      in_flight: inFlight, worker_session: worker,
    })
    return "inactive-session"
  }
  if (ctx?.nativeHost === "v2") return pendingPeerDeliveryV2(ctx, sid)
  const client = ctx.client?.session
  if (!pendingPeerRoot(ctx, sid)) {
    const origin = paneNativeOrigin
    if (origin?.sid === sid || origin?.bare) {
      const binding = paneContexts.get(ctx)
      let directoryMatches = false
      try { directoryMatches = realpathSync(ctx.directory) === origin.directory } catch {}
      pendingPeerTrace(ctx, sid, "guard", `origin-${pendingPeerRootBlockReason(ctx, sid)}`, {
        origin_state: origin.state, origin_bare: origin.bare,
        origin_sid_match: origin.sid === sid,
        tui_selection_record_valid: origin.bare ? !!tuiSelectionRead(sid) : null,
        origin_pid_matches_process: origin.pid === process.pid,
        origin_birth_valid: /^\d+$/.test(String(origin.start || "")),
        binding_active: !!binding?.active, binding_owns_origin: !!binding?.ownsOrigin,
        owning_context_match: paneOwningContext === ctx, directory_matches: directoryMatches,
      })
    }
    return "root-or-status-blocked"
  }
  // A sent resume ("submitted") holds further passes until the next status or idle event, so the
  // carrier timer cannot open a pass beside the turn that resume starts. A cached "busy" is rechecked
  // with the native status below (a compaction is a new observation).
  if (["blocked", "working", "submitted"].includes(pendingPeerStatus.get(sid))) {
    if (paneNativeOrigin?.sid === sid) pendingPeerTrace(ctx, sid, "guard", "locally-blocked", {
      local_status: pendingPeerStatus.get(sid),
    })
    return "root-or-status-blocked"
  }
  if (typeof client?.messages !== "function" || typeof client?.prompt !== "function"
      || typeof client?.promptAsync !== "function" || typeof client?.get !== "function"
      || typeof client?.status !== "function") {
    if (paneNativeOrigin?.sid === sid) pendingPeerTrace(ctx, sid, "guard", "native-api-unavailable", {
      has_status: typeof client?.status === "function", has_get: typeof client?.get === "function",
      has_messages: typeof client?.messages === "function", has_prompt: typeof client?.prompt === "function",
      has_prompt_async: typeof client?.promptAsync === "function",
    })
    return "native-api-unavailable"
  }
  const origin = paneNativeOrigin
  const directory = origin.directory
  pendingPeerBusy.add(sid)
  let timer
  const bounded = async (call, timeoutMs = 1000) => {
    try {
      return await Promise.race([call, new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error("peer-context-timeout")), timeoutMs)
      })])
    } finally { clearTimeout(timer) }
  }
  try {
    const rows = pendingPeerCommand(sid)
    if (!Array.isArray(rows)) {
      pendingPeerTrace(ctx, sid, "pending", "pending-read-unavailable")
      return "pending-read-unavailable"
    }
    if (!rows.length) {
      pendingPeerTrace(ctx, sid, "pending", "no-pending-rows")
      return "no-pending-rows"
    }
    pendingPeerTrace(ctx, sid, "pending", "rows-found", { row_count: rows.length })
    const rootResponse = await bounded(client.get({
      path: { id: sid }, query: { directory },
    }))
    const rootInfo = pendingPeerSdkData(rootResponse)
    const rootValid = pendingPeerIsNativeRoot(rootInfo, sid, origin)
    pendingPeerTrace(ctx, sid, "native-root", rootValid ? "verified" : "rejected", {
      ...pendingPeerSdkMeta(rootResponse, sid),
      native_id_match: rootInfo?.id === sid,
      native_directory_match: typeof rootInfo?.directory === "string"
        && (() => { try { return realpathSync(rootInfo.directory) === origin.directory } catch { return false } })(),
      parent_field_present: !!rootInfo && Object.hasOwn(rootInfo, "parentID"),
      parent_type: rootInfo?.parentID === null ? "null" : typeof rootInfo?.parentID,
      required_fields_present: !!rootInfo && ["id", "projectID", "directory", "slug", "title", "version", "time"]
        .every((key) => Object.hasOwn(rootInfo, key)),
    })
    if (!rootValid) return "not-root-session"
    if (!pendingPeerRoot(ctx, sid)) return "native-origin-changed"
    const status = await bounded(client.status({ query: { directory } }))
    const statusData = pendingPeerSdkData(status)
    const currentType = pendingPeerNativeStatusType(statusData, sid)
    pendingPeerTrace(ctx, sid, "native-status", currentType || "unproven", {
      ...pendingPeerSdkMeta(status, sid),
      target_present: !!statusData && Object.hasOwn(statusData, sid),
      status_count: statusData && typeof statusData === "object" ? Object.keys(statusData).length : null,
      resolved_status: currentType,
    })
    if (!currentType) return "session-status-unavailable"
    if (currentType !== "idle") {
      pendingPeerStatus.set(sid, currentType === "blocked" ? "blocked" : "working")
      return "not-idle:" + String(currentType || "unknown")
    }
    if (!pendingPeerRoot(ctx, sid)) return "native-origin-changed"
    pendingPeerStatus.set(sid, "idle")
    const response = await bounded(client.messages({ path: { id: sid }, query: { directory } }))
    const messages = pendingPeerSdkData(response)
    pendingPeerTrace(ctx, sid, "native-history", Array.isArray(messages) ? "read" : "unavailable", {
      ...pendingPeerSdkMeta(response, sid), message_count: Array.isArray(messages) ? messages.length : null,
    })
    if (!Array.isArray(messages)) return "history-unavailable"
    if (!pendingPeerRoot(ctx, sid)) return "native-origin-changed"
    const dispatchReceiptIds = (text) => Array.from(String(text || "").matchAll(
      /HEARTING_RECEIPT_V1\s+(delivery-[A-Za-z0-9._-]{1,128})\s+[0-9a-f]{64}/g),
    match => match[1])
    const expectedDispatchMessage = (row) => {
      const binding = row?.dispatch_notice
      if (!binding || binding.carrier !== CARRIER_KIND || binding.recipient_sid !== sid
          || typeof row.text !== "string"
          || ![binding.delivery_id, binding.storage_recipient, binding.claim_owner,
            binding.duty_id, binding.jobs, binding.attempt_id].every(value => typeof value === "string" && value)
          || !dispatchReceiptIds(row.text).includes(binding.delivery_id)
          || !Array.isArray(row.refs) || !row.refs.includes(binding.duty_id)
          || !binding.duty_id.startsWith("registered-batch-")
          || binding.claim_owner !== `retained-rewake:${binding.duty_id}`
          || !path.isAbsolute(binding.jobs)) return null
      return { text: peerSendText(row), ...binding }
    }
    const expectedNativeMessages = rows.map(expectedDispatchMessage).filter(Boolean)
    const nativeReceiptCheck = async (nativeRows, expected = []) => {
      if (!Array.isArray(nativeRows)) return new Set()
      const result = await carrierCommand("settle", sid, {
        messages: nativeRows, expected_native_messages: expected,
      })
      return new Set(Array.isArray(result?.received_ids) ? result.received_ids : [])
    }
    const alreadyReceived = await nativeReceiptCheck(messages, expectedNativeMessages)
    const recheckReceipt = async (row) => {
      const expected = expectedDispatchMessage(row)
      if (!expected) return false
      let latest
      try {
        latest = pendingPeerSdkData(await bounded(client.messages({
          path: { id: sid }, query: { directory },
        })))
      } catch { return false }
      if (!Array.isArray(latest) || !pendingPeerRoot(ctx, sid)) return false
      const received = await nativeReceiptCheck(latest, [expected])
      return received.has(expected.delivery_id)
    }
    for (const row of rows.slice(0, 3)) {
      if (!row || typeof row.ref !== "string" || !row.ref || typeof row.text !== "string") continue
      const expectedDispatch = expectedDispatchMessage(row)
      if (expectedDispatch && alreadyReceived.has(expectedDispatch.delivery_id)) {
        pendingPeerTrace(ctx, sid, "dispatch-receipt", "already-received", {
          refs: [row.ref],
        })
        continue
      }
      const matches = messages.filter((m) => m?.info?.sessionID === sid && m.info.role === "user"
        && promptText(m) === peerSendText(row)
        && (!(row.no_trailer || row.window_text) || (nativeMessageTime(m.info) > 0
          && nativeMessageTime(m.info) >= peerSentSince(row))))
      if (matches.length > 1) continue // Ambiguous history is never an exact receipt.
      if (matches.length === 1) {
        if (row.window_text) { receiveWindowTyped(ctx, sid, row, matches[0]); continue }
        const mid = matches[0].info.id
        if (!mid || (row.actual_message_id && row.actual_message_id !== mid)) continue
        const consumed = messages.some((m) => m?.info?.sessionID === sid && m.info.role === "assistant"
          && m.info.parentID === mid && typeof m.info.time?.completed === "number" && !m.info.error)
        if (consumed) {
          pendingPeerCommand(sid, ["--received", row.ref, "--message-id", mid])
          continue
        }
        if (!row.actual_message_id) {
          if (!pendingPeerTransition(sid, ["--queued", row.ref, "--message-id", mid])) continue
        }
        // Continue the already persisted noReply message by its native ID. The
        // exact text is never submitted a second time after an ambiguous result.
        if (!pendingPeerRoot(ctx, sid)) return "native-origin-changed"
        if (await recheckReceipt(row)) {
          pendingPeerTrace(ctx, sid, "dispatch-receipt", "received-before-resume", {
            refs: [row.ref], message_id_present: !!mid,
          })
          continue
        }
        // The resumed model call reads this message's own guidance, whatever came between
        // (a new plugin process, a person's prompt); the saving `chat.message` is not relied on.
        // A failed read defers the resume. An empty read clears the previous row's guidance.
        const parts = peerGuidanceFor(sid, row.text, baseDir(ctx))
        if (!parts) continue
        if (!pendingPeerTransition(sid, ["--resuming", row.ref, "--message-id", mid])) continue
        peerGuidanceBySession.set(sid, parts.guidance)
        holdPeerSecret(sid, parts.secret)
        peerGuidanceMessage.set(sid, mid)
        const resumed = await bounded(client.promptAsync({ path: { id: sid }, query: { directory },
          body: { messageID: mid, parts: [] } }))
        const acceptedResume = pendingPeerSdkNoContent(resumed)
        pendingPeerTrace(ctx, sid, "promptAsync-resume", acceptedResume ? "204-accepted" : "not-accepted", {
          ...pendingPeerSdkMeta(resumed, sid), message_id_present: !!mid, empty_parts: true,
        })
        if (acceptedResume) {
          pendingPeerStatus.set(sid, "submitted")
          // One resume per idle, as the OpenCode 2 host sends one: a later save in this pass
          // would replace the ordinary guidance before this resume's model call reads it.
          return "processed"
        }
        continue
      }
      if (row.state !== "pending") continue
      const identity = pendingPeerProcessIdentity()
      if (!identity) return "claim-unavailable"
      const reserveStarted = performance.now()
      const reserved = pendingPeerCommand(sid, ["--reserve", row.ref,
        "--claim-pid", String(identity.pid), "--claim-start", identity.start])
      const reserveMs = performance.now() - reserveStarted
      pendingPeerTrace(ctx, sid, "reserve", reserved ? "reserved" : "failed", {
        elapsed_ms: reserveMs, timeout_ms: 1500,
      })
      if (!reserved) return "claim-unavailable"
      const releaseReservation = () => pendingPeerTransition(sid, ["--release-reservation", row.ref,
        "--claim-token", reserved.rpc_claim?.token || "",
        "--claim-pid", String(identity.pid), "--claim-start", identity.start])
      if (reserved.ref !== row.ref) { releaseReservation(); return "claim-ref-mismatch" }
      if (reserved.state !== "pending") { releaseReservation(); return "claim-state-mismatch" }
      if (reserved.text !== row.text) { releaseReservation(); return "claim-body-mismatch" }
      if (!pendingPeerRoot(ctx, sid)) { releaseReservation(); return "native-origin-changed" }
      if (await recheckReceipt(reserved)) {
        releaseReservation()
        pendingPeerTrace(ctx, sid, "dispatch-receipt", "received-before-write", {
          refs: [row.ref],
        })
        continue
      }
      const beginStarted = performance.now()
      const claimed = pendingPeerCommand(sid, ["--begin-write", row.ref,
        "--claim-token", reserved.rpc_claim?.token || "",
        "--claim-pid", String(identity.pid), "--claim-start", identity.start])
      const beginMs = performance.now() - beginStarted
      pendingPeerTrace(ctx, sid, "begin-write", claimed ? "authorized" : "failed", {
        elapsed_ms: beginMs, timeout_ms: 1500,
      })
      if (!claimed || claimed.ref !== row.ref || claimed.state !== "unverified"
          || claimed.rpc_claim?.token !== reserved.rpc_claim?.token) {
        releaseReservation()
        continue
      }
      let accepted
      let persistenceResponseLost = false
      try {
        accepted = await bounded(client.prompt({ path: { id: sid }, query: { directory }, body: {
          noReply: true, parts: [{ type: "text", text: peerSendText(claimed) }],
        }}), 5000)
      } catch (error) {
        accepted = null
        persistenceResponseLost = error?.response?.ok !== false
        pendingPeerTrace(ctx, sid, "noReply-save", persistenceResponseLost ? "response-lost" : "request-failed", {
          error_name: typeof error?.name === "string" ? error.name : null,
          response_status: Number.isFinite(error?.response?.status) ? error.response.status : null,
          response_ok: error?.response?.ok === true,
        })
      }
      const saved = pendingPeerSdkData(accepted)
      let savedInfo = saved?.info?.sessionID === sid && saved.info.role === "user"
        && typeof saved.info.id === "string" && saved.info.id
        && promptText(saved) === peerSendText(claimed) ? saved : null
      pendingPeerTrace(ctx, sid, "noReply-save", savedInfo ? "persisted-response-verified" : "persisted-response-unverified", {
        ...pendingPeerSdkMeta(accepted, sid),
        user_session_match: saved?.info?.sessionID === sid,
        user_role_match: saved?.info?.role === "user",
        user_id_present: typeof saved?.info?.id === "string" && !!saved.info.id,
      })
      if (!savedInfo) {
        if (!persistenceResponseLost) continue
        // A lost response is reconciled from persisted exact history before the
        // same ref can be continued. An unresolved claim is never resubmitted.
        let latest
        try { latest = pendingPeerSdkData(await bounded(client.messages({ path: { id: sid }, query: { directory } }))) } catch { latest = null }
        const reconciled = Array.isArray(latest) ? latest.filter((m) => m?.info?.sessionID === sid
          && m.info.role === "user" && promptText(m) === peerSendText(claimed)
          && (!claimed.no_trailer || (nativeMessageTime(m.info) > 0
            && nativeMessageTime(m.info) >= Number(claimed.created) * 1000 - 2000))) : []
        pendingPeerTrace(ctx, sid, "noReply-reconcile", reconciled.length === 1 ? "one-exact-history-match" : "not-exact", {
          history_response_valid: Array.isArray(latest), match_count: reconciled.length,
        })
        if (reconciled.length !== 1 || !reconciled[0]?.info?.id) continue
        savedInfo = reconciled[0].info
      }
      const mid = savedInfo.info ? savedInfo.info.id : savedInfo.id
      if (typeof mid !== "string" || !mid) continue
      if (!pendingPeerRoot(ctx, sid)) return "native-origin-changed"
      if (pendingPeerTransition(sid, ["--queued", row.ref, "--message-id", mid])) {
        if (pendingPeerTransition(sid, ["--resuming", row.ref, "--message-id", mid])) {
          if (!pendingPeerRoot(ctx, sid)) return "native-origin-changed"
          // A failed read keeps the guidance the saving `chat.message` set for this text.
          setPeerGuidance(sid, peerGuidanceFor(sid, row.text, baseDir(ctx)))
          peerGuidanceMessage.set(sid, mid)
          const resumed = await bounded(client.promptAsync({ path: { id: sid }, query: { directory },
            body: { messageID: mid, parts: [] } }))
          const acceptedResume = pendingPeerSdkNoContent(resumed)
          pendingPeerTrace(ctx, sid, "promptAsync-resume", acceptedResume ? "204-accepted" : "not-accepted", {
            ...pendingPeerSdkMeta(resumed, sid), message_id_present: !!mid, empty_parts: true,
          })
          if (acceptedResume) {
            pendingPeerStatus.set(sid, "submitted")
            return "processed"   // one resume per idle (above)
          }
        }
      }
    }
    return "processed"
  } catch (error) {
    pendingPeerTrace(ctx, sid, "delivery", "delivery-error", {
      error_name: typeof error?.name === "string" ? error.name : null,
      response_status: Number.isFinite(error?.response?.status) ? error.response.status : null,
    })
    return "delivery-error" /* Inflight/ambiguous payload remains unverified; no resend loop. */
  }
  finally { pendingPeerBusy.delete(sid) }
}

// OpenCode 2 peer delivery. V2 has no noReply save plus messageID resume pair, so
// an idle session receives the exact text once through the native prompt (the same
// call the completion carrier uses). Receipt stays exact: a row is queued only
// against the one persisted user message carrying its text, and received only at a
// later pass that still finds exactly that message after the session went idle
// again (the turn it started has ended). An unverified row without a matching
// message is ambiguous and is never sent a second time.
async function pendingPeerDeliveryV2(ctx, sid) {
  const client = ctx.client?.session
  if (typeof client?.messages !== "function" || typeof client?.promptAsync !== "function"
      || typeof client?.get !== "function" || typeof client?.wait !== "function") {
    pendingPeerTrace(ctx, sid, "guard", "native-api-unavailable", { host: "v2" })
    return "native-api-unavailable"
  }
  const locallyBlocked = () => {
    const local = pendingPeerStatus.get(sid)
    if (!["blocked", "working", "busy", "retry"].includes(local)) return false
    pendingPeerTrace(ctx, sid, "guard", "locally-blocked", { local_status: local, host: "v2" })
    return true
  }
  if (locallyBlocked()) return "root-or-status-blocked"
  const registration = ctx.armedSessions?.get(sid)
  const initialArchive = registration?.lastArchive
  const origin = carrierOrigin(ctx)
  if (!origin) return "root-or-status-blocked"
  pendingPeerBusy.add(sid)
  let timer
  const bounded = async (call, timeoutMs = 1000) => {
    try {
      return await Promise.race([call, new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error("peer-context-timeout")), timeoutMs)
      })])
    } finally { clearTimeout(timer) }
  }
  const history = async () => {
    try {
      const rows = pendingPeerSdkData(await bounded(client.messages({ path: { id: sid } })))
      return Array.isArray(rows) ? rows : null
    } catch { return null }
  }
  const exact = (messages, row) => messages.filter((m) => m?.info?.sessionID === sid
    && m.info.role === "user" && promptText(m) === peerSendText(row)
    && (!(row.no_trailer || row.window_text) || (nativeMessageTime(m.info) > 0
      && nativeMessageTime(m.info) >= peerSentSince(row))))
  try {
    // The in-process native read comes first: only this directory's root session
    // reaches the helper. A definite other-directory or child answer is kept.
    let info = null
    try { info = pendingPeerSdkData(await bounded(client.get({ path: { id: sid } }))) } catch {}
    if (!pendingPeerIsNativeRoot(info, sid, origin)) {
      if (info && typeof info === "object" && info.id === sid && v2ForeignDefinite(info, origin)) {
        if (!v2ForeignSessions.has(ctx)) v2ForeignSessions.set(ctx, new Set())
        v2ForeignSessions.get(ctx).add(sid)
      }
      pendingPeerTrace(ctx, sid, "native-root", "rejected", { host: "v2" })
      return "not-root-session"
    }
    // Each pass gets a fresh archive state. Keep history reconciliation
    // independent of new sends and leave busy/form status untouched.
    const newSendBlocked = () => {
      if (!info.time?.archived && registration?.lastArchive === initialArchive) return locallyBlocked()
      pendingPeerTrace(ctx, sid, "guard", "archived-held", { host: "v2" })
      return true
    }
    // V1 still resumes existing native prompts in its original order.
    // Only V2 rotates history checks, scoped to this registration.
    const previous = registration?.pendingAfter
    const rows = await pendingPeerCommandAsync(sid, [
      "--v2-window", registration?.receiptAfter || "", previous?.prefix || "",
    ])
    if (!Array.isArray(rows)) { pendingPeerTrace(ctx, sid, "pending", "pending-read-unavailable"); return "pending-read-unavailable" }
    if (!rows.length) {
      if (registration) delete registration.pendingAfter
      return "no-pending-rows"
    }
    pendingPeerTrace(ctx, sid, "pending", "rows-found", { row_count: rows.length, host: "v2" })
    try { await bounded(client.wait({ sessionID: sid }), 1500) } catch {
      pendingPeerTrace(ctx, sid, "native-status", "not-idle", { host: "v2" })
      return "not-idle:busy"
    }
    let messages = await history()
    if (!messages) { pendingPeerTrace(ctx, sid, "native-history", "unavailable", { host: "v2" }); return "history-unavailable" }
    let sent = false
    let permissionHeld
    // Keep only the matching text digests from the skipped prefix. A
    // different user message cannot invalidate them. If any match is gone,
    // recheck from the beginning next pass before starting a new send.
    const textKey = text => createHash("sha256").update(JSON.stringify(text)).digest("hex")
    let skipped = rows.some(row => row?.v2_continued) ? previous?.skipped : null
    let restart = false
    if (skipped) {
      const missing = new Map(skipped)
      for (const message of messages) {
        if (message?.info?.sessionID !== sid || message.info.role !== "user") continue
        const key = textKey(promptText(message))
        const since = missing.get(key)
        if (since === 0 || (since !== undefined && nativeMessageTime(message.info) >= since)) missing.delete(key)
        if (!missing.size) break
      }
      restart = missing.size > 0
    }
    if (registration) delete registration.pendingAfter
    let foundUnmatched = false
    for (const row of rows.slice(0, 5)) {
      if (!row || typeof row.ref !== "string" || !row.ref || typeof row.text !== "string") continue
      if (registration && (row.state === "queued" || row.state === "unverified")) {
        registration.receiptAfter = row.ref
      }
      const matches = exact(messages, row)
      if (row.state === "pending" && restart && !matches.length) continue
      if (registration && row.state === "pending" && !foundUnmatched && !restart) {
        foundUnmatched = matches.length === 0
        if (foundUnmatched) delete registration.pendingAfter
        else if (row.v2_prefix) {
          skipped ??= new Map()
          const key = textKey(peerSendText(row))
          const since = row.no_trailer ? Math.max(1, Number(row.created) * 1000 - 2000) : 0
          skipped.set(key, Math.max(since, skipped.get(key) || 0))
          registration.pendingAfter = { prefix: row.v2_prefix, skipped }
        }
      }
      if (matches.length > 1) continue // Ambiguous history is never an exact receipt.
      if (matches.length === 1) {
        if (row.window_text) { receiveWindowTyped(ctx, sid, row, matches[0]); continue }
        const mid = matches[0].info.id
        if (typeof mid !== "string" || !mid || (row.actual_message_id && row.actual_message_id !== mid)) continue
        if (row.state === "queued") {
          const received = await pendingPeerTransitionAsync(sid, ["--received", row.ref, "--message-id", mid])
          pendingPeerTrace(ctx, sid, "receipt", received ? "received" : "receipt-refused", { refs: [row.ref], host: "v2" })
        } else if (await pendingPeerTransitionAsync(sid, ["--queued", row.ref, "--message-id", mid])) {
          // A persisted send whose queue step was lost: queued now, received next pass.
          pendingPeerTrace(ctx, sid, "receipt", "queued-from-history", { refs: [row.ref], host: "v2" })
        }
        continue
      }
      // One send per pass: the prompt starts a native turn, so the session is busy afterwards.
      if (sent || row.state !== "pending") continue
      // The wait, history read or an earlier receipt may have yielded to a
      // status change. Hold new sends but still reconcile later history matches.
      if (newSendBlocked()) continue
      // V2 session.wait can finish with a permission still open. Query only
      // for new sends, once per pass. The native API returns an array directly.
      if (permissionHeld === undefined && typeof ctx.permission?.list === "function") {
        const controller = new AbortController()
        let requests
        try {
          requests = await bounded(ctx.permission.list({ sessionID: sid }, { signal: controller.signal }), 1500)
        } catch { controller.abort() }
        permissionHeld = !Array.isArray(requests) || requests.length > 0
        if (permissionHeld) {
          pendingPeerTrace(ctx, sid, "guard",
            Array.isArray(requests) ? "permission-pending" : "permission-unreadable", { host: "v2" })
        }
        // A same-session event may have arrived during the permission read.
        if (newSendBlocked()) continue
      }
      if (permissionHeld) continue
      if (ctx.deliverySignal?.aborted || ctx.armedSessions?.get(sid) !== registration) continue
      const identity = pendingPeerProcessIdentity()
      if (!identity) return "claim-unavailable"
      const reserved = pendingPeerCommand(sid, ["--reserve", row.ref,
        "--claim-pid", String(identity.pid), "--claim-start", identity.start])
      if (!reserved) { pendingPeerTrace(ctx, sid, "reserve", "failed", { host: "v2" }); return "claim-unavailable" }
      const releaseReservation = () => pendingPeerTransition(sid, ["--release-reservation", row.ref,
        "--claim-token", reserved.rpc_claim?.token || "",
        "--claim-pid", String(identity.pid), "--claim-start", identity.start])
      if (reserved.ref !== row.ref || reserved.state !== "pending" || reserved.text !== row.text
          || !pendingPeerRoot(ctx, sid) || carrierOrigin(ctx) !== origin) {
        releaseReservation(); return "claim-mismatch"
      }
      const claimed = pendingPeerCommand(sid, ["--begin-write", row.ref,
        "--claim-token", reserved.rpc_claim?.token || "",
        "--claim-pid", String(identity.pid), "--claim-start", identity.start])
      if (!claimed || claimed.ref !== row.ref || claimed.state !== "unverified"
          || claimed.rpc_claim?.token !== reserved.rpc_claim?.token) {
        releaseReservation(); continue
      }
      sent = true
      let accepted = false
      try {
        const result = await bounded(client.promptAsync({ path: { id: sid },
          body: { parts: [{ type: "text", text: peerSendText(claimed) }] } }), 5000)
        accepted = !!result && result.error == null && result.response?.ok !== false
      } catch {}
      messages = (await history()) || []
      let saved = exact(messages, claimed)
      for (let retry = 0; accepted && retry < 6 && saved.length === 0; retry++) {
        await new Promise((resolve) => setTimeout(resolve, 500))
        messages = (await history()) || []
        saved = exact(messages, claimed)
      }
      const mid = saved.length === 1 ? saved[0].info.id : ""
      const queued = typeof mid === "string" && !!mid
        && await pendingPeerTransitionAsync(sid, ["--queued", row.ref, "--message-id", mid])
      // The queued row records submission. Only native events own the V2
      // status: even an identical idle value may be from a newer turn.
      pendingPeerTrace(ctx, sid, "prompt", queued ? "persisted-queued" : "persisted-unverified", {
        refs: [row.ref], prompt_accepted: accepted, match_count: saved.length, host: "v2",
      })
    }
    return "processed"
  } catch (error) {
    pendingPeerTrace(ctx, sid, "delivery", "delivery-error", {
      error_name: typeof error?.name === "string" ? error.name : null, host: "v2",
    })
    return "delivery-error"
  } finally { pendingPeerBusy.delete(sid) }
}

// What the prompt hook may know of a prompt beyond its text, for its timeline row only: a task
// session's prompt is its parent agent's (no row), and the person's own lines leave out the
// synthetic parts (attached files' text) that `promptText` joins in.
function isPromptAttachment(part) {
  return !!part && ["file", "image", "image_url", "document", "attachment"].includes(part.type)
}

function promptMeta(sid, output) {
  const meta = {}
  if (knownChildSession(sid)) meta.child = true
  if (Array.isArray(output?.parts)) {
    if (output.parts.some(isPromptAttachment)) meta.attachments = true
    const own = output.parts
      .filter((part) => part && part.type === "text" && typeof part.text === "string" && !part.synthetic)
      .map((part) => part.text)
      .join("\n")
      .trim()
    if (own) meta.lines = own.split("\n").length
  }
  return meta
}

function promptText(output) {
  if (typeof output?.message?.content === "string") return output.message.content
  if (!Array.isArray(output?.parts)) return ""
  return output.parts
    .filter((part) => part && part.type === "text" && typeof part.text === "string")
    .map((part) => part.text)
    .join("\n")
}

function contextPolicyProcess() {
  try {
    const pid = process.pid
    const stat = readFileSync(`/proc/${pid}/stat`, "utf8")
    const close = stat.lastIndexOf(") ")
    if (close < 0) return null
    const start = stat.slice(close + 2).trim().split(/\s+/)[19]
    const own = Number.isInteger(pid) && pid > 1 && /^\d+$/.test(start || "") ? { pid, start } : null
    const origin = paneNativeOrigin
    if (!isWorkerSession() && origin && origin.state !== "invalidated"
        && Number.isInteger(origin.pid) && origin.pid > 1 && /^\d+$/.test(String(origin.start || ""))) {
      return { pid: origin.pid, start: String(origin.start) }
    }
    return own
  } catch { return null }
}

function detectContextPolicyRuntimeVersion() {
  if (typeof process.env.OPENCODE_VERSION === "string" && process.env.OPENCODE_VERSION) {
    return process.env.OPENCODE_VERSION
  }
  try {
    const result = spawnSync(process.execPath, ["--version"], {
      encoding: "utf8", timeout: 1000, maxBuffer: 4096,
    })
    if (result.status !== 0) return null
    return (String(result.stdout || "").match(/(?:^|\s)(\d+\.\d+\.\d+)(?:\s|$)/) || [])[1] || null
  } catch { return null }
}

function contextPolicyFromChat(input, output) {
  const model = input?.model || {}
  const limit = model.limit && typeof model.limit === "object" ? model.limit : {}
  const compaction = resolvedRuntimeConfig?.compaction
    && typeof resolvedRuntimeConfig.compaction === "object" ? resolvedRuntimeConfig.compaction : {}
  const context = Number.isSafeInteger(limit.context) && limit.context >= 0 ? limit.context : null
  const inputLimit = Number.isSafeInteger(limit.input) && limit.input >= 0 ? limit.input : null
  const configuredReserved = compaction.reserved
  const reservedValid = configuredReserved === undefined || configuredReserved === null
    || Number.isSafeInteger(configuredReserved) && configuredReserved >= 0
  const outputAllowance = Number.isSafeInteger(output?.maxOutputTokens) && output.maxOutputTokens >= 0
    ? output.maxOutputTokens
    : Number.isSafeInteger(limit.output) && limit.output >= 0 ? limit.output : null
  const requestText = typeof contextPolicyRequestedWindow === "string"
    ? contextPolicyRequestedWindow.slice(0, 128) : null
  const requestTokens = requestText !== null && /^\d+$/.test(requestText)
    ? Number(requestText) : null
  const policy = {
    state: "unknown", source: "opencode-native-chat-params",
    runtime_version: contextPolicyRuntimeVersion,
    configured_request_tokens: Number.isSafeInteger(requestTokens) ? requestTokens : null,
    configured_request: requestText,
    effective_window_tokens: context,
    applied_trigger_tokens: null,
    output_allowance_tokens: outputAllowance,
    compaction_reserve_tokens: null,
    disabled: null, enabled: null, enforced: null,
    raw_percentage: null, session_id: input?.sessionID || null,
    attempt_id: process.env.AGENT_DISPATCH_ATTEMPT_ID || null,
    reason: "native-policy-input-unavailable",
  }
  if (input?.contextObservation === "v2-context") {
    policy.source = "opencode-native-v2-context"
    policy.reason = context === null ? "native-model-window-not-observed" : "native-v2-compaction-behavior-unverified"
    return policy
  }
  if (contextPolicyRuntimeVersion !== nativeContextPolicyVersion) {
    policy.reason = "native-consumer-version-unverified"
    return policy
  }
  if (compaction.auto === false || context === 0) {
    return { ...policy, state: "disabled", disabled: true, enabled: false, enforced: false,
      reason: "native-auto-compaction-disabled" }
  }
  if (compaction.auto !== undefined && compaction.auto !== true || !reservedValid) {
    policy.reason = "native-compaction-config-invalid"
    return policy
  }
  policy.enabled = true
  const configuredReserveTokens = Number.isSafeInteger(configuredReserved)
    ? configuredReserved : null
  let effectiveReserve = null
  let trigger = null
  if (inputLimit !== null && inputLimit > 0) {
    effectiveReserve = configuredReserveTokens !== null ? configuredReserveTokens
      : outputAllowance !== null ? Math.min(20_000, outputAllowance) : null
    if (effectiveReserve !== null) trigger = Math.max(0, inputLimit - effectiveReserve)
  } else if (context !== null && outputAllowance !== null) {
    effectiveReserve = outputAllowance
    trigger = Math.max(0, context - outputAllowance)
  }
  if (trigger === null) {
    policy.reason = "native-output-or-input-limit-unavailable"
    return policy
  }
  return { ...policy, state: "applied", enabled: true, enforced: true, disabled: false,
    applied_trigger_tokens: trigger, compaction_reserve_tokens: effectiveReserve, reason: null }
}

function writeContextPolicy(input, output, observationIdentity = null) {
  try {
    const sid = input?.sessionID
    const own = observationIdentity || contextPolicyProcess()
    if (typeof sid !== "string" || !sid || !own) return
    const env = process.env || {}
    const stateRoot = env.FLEET_SESSION_REGISTRY_DIR
      ? path.dirname(path.resolve(env.FLEET_SESSION_REGISTRY_DIR))
      : path.join(env.XDG_STATE_HOME || path.join(env.HOME || "", ".local", "state"), "agent-fleet")
    if (!stateRoot || stateRoot === "." || !path.isAbsolute(stateRoot)) return
    const directory = path.join(stateRoot, "context-policy", "opencode")
    mkdirSync(directory, { recursive: true, mode: 0o700 })
    const attemptID = observationIdentity ? null : env.AGENT_DISPATCH_ATTEMPT_ID || null
    const name = attemptID ? `attempt-${attemptID}.json` : `${own.pid}-${own.start}.json`
    if (!/^[A-Za-z0-9._-]{1,180}\.json$/.test(name)) return
    const target = path.join(directory, name)
    const temporary = `${target}.tmp-${own.pid}`
    const policy = { ...contextPolicyFromChat(input, output), attempt_id: attemptID }
    const payload = { schema: "hearting-context-policy-v1", harness: "opencode",
      session_id: sid, pid: own.pid, proc_start: own.start, attempt_id: attemptID,
      model: `${input?.model?.providerID || input?.provider?.info?.id || ""}/${input?.model?.id || ""}`,
      ...(input?.contextObservation === "v2-context" ? { request: input.contextRequest || null } : {}),
      observed_at: Date.now() / 1000, policy }
    writeFileSync(temporary, JSON.stringify(payload), { encoding: "utf8", mode: 0o600 })
    renameSync(temporary, target)
  } catch { /* Display telemetry must never delay or block a native model request. */ }
}

// The inherited caller name and the other harnesses' session identity variables, blanked in
// OpenCode tool commands. The worker marker AGENT_DISPATCH_CURRENT_HARNESS is left alone.
const inheritedIdentityEnv = [
  "AGENT_DISPATCH_CALLER_HARNESS",
  "CLAUDE_CODE_SESSION_ID",
  "CLAUDE_SESSION_ID",
  "CLAUDECODE",
  "CLAUDE_CODE_CHILD_SESSION",
  "CODEX_THREAD_ID",
  "CODEX_SESSION_ID",
]

// The root session of a subagent (task tool) child, walking `parentID`; the session itself
// for a root. An unreadable link stops the walk at what is known.
const ROOT_SESSION_ENV = "OPENCODE_ROOT_SESSION_ID"
async function rootSessionId(ctx, sid) {
  let current = sid
  for (let depth = 0; depth < 16; depth++) {
    let info = null
    try { info = await compactSessionInfo(ctx, current, true) } catch { info = null }
    const parent = info && typeof info.parentID === "string" ? info.parentID : ""
    if (!parent || parent === current || parent === sid) break
    current = parent
  }
  return current
}

export const AgentHarnessGuards = async (ctx, options = {}) => {
  const initialize = options.initialize !== false
  // Record plugin-load marker once per plugin init. In a headless dispatch the
  // runtime child inherits OPENCODE_DISPATCH_SLUG, so this proves the plugin
  // was loaded by the headless runtime (dispatch-liveness.py inspects it).
  if (initialize) {
    markPluginLoaded(dispatchSlug())
    peerIdentityLog(ctx, "plugin", "plugin-registered")
  }
  const paneBinding = initialize ? registerPaneContext(ctx) : { ownsOrigin: false }
  const completionCarrier = createCompletionCarrier(ctx)
  completionCarrier.startRearm()
  // Restoring an existing -s/--session TUI does not emit session.created.
  // Reuse the process-bound selector; a directory/SDK root cannot pick a recipient.
  if (initialize && paneBinding.ownsOrigin && paneNativeOrigin?.sid) {
    let activated = false
    try { activated = await completionCarrier.activate(paneNativeOrigin.sid) } catch {}
    if (!activated && mayReconnectPeerObligations()) reconnectPeerObligations()
    scheduleInitialPaneProjection(ctx, paneBinding, paneNativeOrigin.sid)
  } else if (initialize && mayReconnectPeerObligations()) {
    reconnectPeerObligations()
  }

  return ({
  dispose: (settings = {}) => {
    completionCarrier.dispose(settings.silent === true)
    if (initialize) retirePaneContext(ctx)
  },
  async config(input) {
    const config = input && typeof input === "object" ? input : {}
    if (contextPolicyRuntimeVersion === null) {
      contextPolicyRuntimeVersion = detectContextPolicyRuntimeVersion()
    }
    resolvedRuntimeConfig = config
    const child = spawnSync(process.env.HEARTING_PYTHON || "python3", [contextWindowHelper], {
      cwd: root,
      env: { ...process.env, AGENT_HOME: root },
      input: JSON.stringify({ config }) + "\n",
      encoding: "utf8",
      timeout: 2000,
      maxBuffer: 4 * 1024 * 1024,
    })
    if (child.status !== 0) {
      process.stderr.write(`hearting: context window config hook unavailable (${child.error?.code || child.status || "unknown"})\n`)
      return config
    }
    try {
      const result = JSON.parse(child.stdout || "{}")
      contextPolicyRequestedWindow = typeof result?.context_window_request === "string"
        ? result.context_window_request : null
      const projected = result?.config?.provider
      if (!projected || typeof projected !== "object") return config
      if (!config.provider || typeof config.provider !== "object") config.provider = {}
      for (const [providerID, provider] of Object.entries(projected)) {
        if (!provider || typeof provider.models !== "object") continue
        if (!config.provider[providerID]) config.provider[providerID] = provider
        else {
          const targetProvider = config.provider[providerID]
          if (!targetProvider.models || typeof targetProvider.models !== "object") targetProvider.models = {}
          for (const [modelID, model] of Object.entries(provider.models)) {
            if (!targetProvider.models[modelID]) targetProvider.models[modelID] = model
            else if (model?.limit && typeof model.limit === "object") {
              targetProvider.models[modelID].limit = {
                ...(targetProvider.models[modelID].limit || {}), ...model.limit,
              }
            }
          }
        }
      }
      return config
    } catch {
      process.stderr.write("hearting: context window config hook returned invalid data\n")
      return config
    }
  },
  "chat.params": async (input, output) => {
    writeContextPolicy(input, output)
    if (!isWorkerSession()) {
      rememberModelWindow(input?.sessionID, input?.model?.providerID || input?.provider?.info?.id,
        input?.model?.id, input?.model?.limit?.context)
    }
  },
  event: async ({ event }) => {
    if (event && event.type === "session.created") {
      const info = event.properties?.info
      const createdID = info?.id || event.properties?.sessionID || ""
      if (createdID && info && typeof info === "object") sessionInfoById.set(createdID, info)
      if (createdID && !isWorkerSession()) {
        collectHistoryNotice(ctx, createdID, baseDir(ctx))
      }
    }
    if (event && event.type === "session.created") {
      const sid = event.properties?.info?.id || event.properties?.sessionID || ""
      let activated = false
      if (!isWorkerSession() && sid) {
        try { activated = await completionCarrier.activate(sid) } catch {}
      }
      if (!activated && mayReconnectPeerObligations()) reconnectPeerObligations()
    }
    if (event && event.type === "session.compacted") {
      const sid = event.properties?.sessionID || ""
      await afterCompact(ctx, event)
      // The compacted session no longer holds this turn's card or candidates, and its
      // summary is built again, as Claude and Codex do at a compact start. The old one
      // stays until the new one is there. The history of shown candidates stays too (D-55);
      // a new session id starts with an empty one.
      compactedSinceMemory.add(sid)
      turnContextBySession.delete(sid)
      cardBySession.delete(sid)
    }
    // session.idle fires after each turn (the session is waiting for the user).
    // It refreshes the summary and pane, starts the cycle checkpoint observation and
    // touches the heartbeat; memory has no
    // idle or session-end step (it exchanges after writes and reads, D-82/D-83).
    if (event && event.type === "session.status") {
      const statusSid = event.properties?.sessionID || ""
      const statusType = event.properties?.status?.type || ""
      if (statusSid && statusType) pendingPeerStatus.set(statusSid, String(statusType).toLowerCase())
      completionCarrier.status(statusSid, statusType)
      observeCompactRuntimeStatus(ctx, statusSid, statusType)
    }
    if (event && ["question.asked", "permission.asked"].includes(event.type)) {
      const sid = event.properties?.sessionID || ""
      if (sid) { pendingPeerStatus.set(sid, "blocked"); completionCarrier.status(sid, "blocked") }
      observeCompactRuntimeStatus(ctx, sid, "blocked")
      if (sid) noteInteractionRequest(sid, event.properties?.id, "open")
      if (sid && !isWorkerSession()) {
        publishInteraction("set", sid, { request_id: event.properties?.id, source: event.properties?.source },
          event.type === "permission.asked" ? "permission" : "decision")
      }
    }
    if (event && ["question.replied", "question.rejected", "permission.replied"].includes(event.type)) {
      const sid = event.properties?.sessionID || ""
      if (sid) { pendingPeerStatus.set(sid, "working"); completionCarrier.status(sid, "working") }
      observeCompactRuntimeStatus(ctx, sid, "working")
      if (sid) noteInteractionRequest(sid, event.properties?.requestID, "closed")
      if (sid && !isWorkerSession()) {
        publishInteraction("clear", sid, { request_id: event.properties?.requestID,
          closure_reason: event.type === "question.rejected" ? "cancelled" : "answered" })
      }
    }
    if (event && event.type === "session.idle") {
      const eventSid = (event.properties && event.properties.sessionID) || ""
      if (eventSid) pendingPeerStatus.set(eventSid, "idle")
      if (eventSid && ctx.nativeHost === "v2") completionCarrier.status(eventSid, "idle")
      // The turn ended: a secret answer's text a model call carried goes before this idle's delivery.
      if (eventSid) endPeerSecretTurn(eventSid)
      observeCompactRuntimeStatus(ctx, eventSid, "idle")
      observePaneCallback(ctx, "session.idle", eventSid)
      const exactCurrentRoot = eventSid && pendingPeerRoot(ctx, eventSid)
      if (exactCurrentRoot && (paneNativeOrigin?.bare || ctx.nativeHost === "v2")) completionCarrier.env(eventSid)
      // V2: record this sid's idle follow-up before the first async work below.
      // The timer slot runs it later, so this handler returns and the subscribe
      // loop keeps consuming the next events in order instead of waiting behind
      // the delivery (which would send before a following form/start is seen).
      if (exactCurrentRoot && ctx.nativeHost === "v2") completionCarrier.markIdle(eventSid)
      if (eventSid && (exactCurrentRoot || paneNativeOrigin?.bare)) {
        const binding = paneContexts.get(ctx)
        pendingPeerTrace(ctx, eventSid, "idle-event", exactCurrentRoot
          ? "delivery-evaluation-started" : `origin-${pendingPeerRootBlockReason(ctx, eventSid)}`, {
          origin_bare: paneNativeOrigin?.bare === true,
          origin_sid_match: paneNativeOrigin?.sid === eventSid,
          origin_pid_matches_process: paneNativeOrigin?.pid === process.pid,
          origin_birth_valid: /^\d+$/.test(String(paneNativeOrigin?.start || "")),
          tui_selection_record_valid: paneNativeOrigin?.bare ? !!tuiSelectionRead(eventSid) : null,
          binding_active: !!binding?.active, binding_owns_origin: !!binding?.ownsOrigin,
          owning_context_match: paneOwningContext === ctx,
        })
      }
      if (!isWorkerSession()) {
        // Claude's Stop clear, limited to settled waits (settledInteractionClear).
        clearSettledInteraction(eventSid)
        spawnIdleObserver(eventSid, baseDir(ctx))
        spawnTurnChangeRecord("end", eventSid, baseDir(ctx))
        spawnSummary(eventSid, "final")
        await projectPane(eventSid, ctx)
      }
      spawnCheckpoint(eventSid)
      if (ctx.nativeHost === "v2") {
        // Peer -> completion -> watch sequencing for this sid is owned by the
        // timer sweep (marked above); it becomes consumable only now that this
        // handler's own work is queued. Do not await it here.
        completionCarrier.idleReady(eventSid)
      } else {
        await pendingPeerDelivery(ctx, eventSid)
        completionCarrier.idle(eventSid).catch(() => {})
      }
      // Liveness side-channel: touch the heartbeat for the active dispatch slug
      // so dispatch-liveness.py can detect stale/crashed headless sessions even
      // when the OpenCode SQLite session mtime is inconclusive.
      touchHeartbeat(dispatchSlug())
    }
    if (event && event.type === "session.deleted") {
      const sid = event.properties?.sessionID || event.properties?.info?.id || ""
      if (sid) {
        // Forget first, before any awaited cleanup: an in-flight pass for this
        // sid must stop opening new sends from this moment on.
        completionCarrier.forget(sid)
        if (!isWorkerSession()) {
          await publishInteraction("clear", sid, { scope: "session", hook_event_name: "SessionEnd",
            reason: "session.deleted" })
        }
        spawnSummary(sid, "final")
        promptBySession.delete(sid)
        turnBySession.delete(sid)
        memoryBySession.delete(sid)
        compactedSinceMemory.delete(sid)
        turnContextBySession.delete(sid)
        cardBySession.delete(sid)
        historyNoticeSettledBySession.delete(sid)
        peerGuidanceBySession.delete(sid)
        peerGuidanceMessage.delete(sid)
        peerSecretBySession.delete(sid)
        contextAlertBySession.delete(sid)
        modelWindowBySession.delete(sid)
        paneProjectionRetryAt.delete(sid)
        runtimeStatusBySession.delete(sid)
        pendingPeerStatus.delete(sid)
        interactionRequests.delete(sid)
        invalidatePaneOrigin(sid)
      }
    }
  },
  "chat.message": async (input, output) => {
    observePaneCallback(ctx, "chat.message", input.sessionID || output?.message?.sessionID || "")
    if (isWorkerSession()) return
    const eventSid = input.sessionID || output?.message?.sessionID || ""
    const sid = eventSid || "opencode-plugin"
    spawnTurnChangeRecord("start", eventSid, baseDir(ctx))
    spawnSummary(eventSid, "initial")
    await projectPane(eventSid, ctx)
    const prompt = promptText(output)
    const turn = input.messageID || output?.message?.id || ""
    if (prompt) promptBySession.set(sid, prompt)
    // A held guidance outlives only the message it was set for (the idle delivery's resume of
    // the peer prompt it saved: no text, that message's id); any other message drops it. A secret
    // answer's held text is not dropped here (`peerSecretBySession`).
    const guidedMessage = peerGuidanceMessage.get(sid)
    if (prompt || !guidedMessage || input.messageID !== guidedMessage) {
      peerGuidanceBySession.delete(sid)
      peerGuidanceMessage.delete(sid)
    }
    // Actual peer receipt is observed after persistence, not callback rendering.
    if (prompt && eventSid && looksLikePeerPrompt(prompt)) {
      setPeerGuidance(sid, peerGuidanceFor(eventSid, prompt, baseDir(ctx)))
      // Every peer text starts its receiver's receipt, detached. A row this plugin's own pending
      // transport wrote into this session keeps its receipt at the idle observation of the
      // persisted text: the receive tells that one row by the ref its trailer names. No session
      // list decides first: on a large retained state that list outlived its bound, and a
      // window's first input was never received (12-14).
      spawnPeerNotice(eventSid, prompt, baseDir(ctx))
    }
    if (turn) turnBySession.set(sid, turn)
    // `/autopilot-*` is a native command (no `skill` tool call): its generated body names the
    // capability, so the person's start is grounded here, as Claude's UserPromptSubmit does.
    const commandCapability = commandCapabilityID(prompt)
    if (commandCapability && eventSid) {
      recordCapabilityGrounding(eventSid, commandCapability, baseDir(ctx), prompt)
    }
    const alertTurn = turn || prompt
    if (eventSid && contextAlertBySession.get(sid)?.turn !== alertTurn) {
      const observed = tokenNoticeTurn(eventSid, output)
      const latest = observed ? await latestAssistantUsage(ctx, eventSid) : null
      const text = observed ? contextAlert(eventSid, latest) : ""
      const budget = observed ? tokenBudget(eventSid, latest) : ""
      contextAlertBySession.set(sid, { turn: alertTurn, text, budget })
      showContextAlert(ctx, text)
    }
    const cardTurn = turn || prompt
    if (eventSid && carriedCompletionBySession.get(sid)?.turn !== cardTurn) {
      const text = await completionCarrier.inTurn(eventSid)
      if (text) carriedCompletionBySession.set(sid, { turn: cardTurn, text })
      else carriedCompletionBySession.delete(sid)
    }
    if (eventSid && (!cardTurn || cardBySession.get(sid)?.turn !== cardTurn)) {
      const cardResult = collectCard("prompt", eventSid, baseDir(ctx), prompt, promptMeta(eventSid, output))
      collectHistoryNotice(ctx, eventSid, baseDir(ctx), prompt, true)
      cardBySession.set(sid, { turn: cardTurn, text: cardResult.text,
                               pending: cardResult.pending })
    }
  },
  "experimental.chat.messages.transform": async (_input, output) => {
    if (!isWorkerSession() || !Array.isArray(output.messages)) return
    const index = output.messages.findLastIndex((row) => row.info?.role === "user")
    const row = output.messages[index]
    const sid = row?.info?.sessionID
    const contract = await sessionWorkerContract(ctx, sid)
    if (!contract || !Array.isArray(row?.parts)
        || row.parts.some((part) => part.type === "text" && part.text === contract)) return
    // V1's system hook also runs for title and compaction model calls and
    // carries no request kind. Decorate only the primary transcript instead.
    // Replace the row/parts rather than mutating a user message shared with an
    // auxiliary title request. Native persistence is untouched.
    output.messages[index] = { ...row, parts: [...row.parts, {
      id: "prt_heartingterminal", sessionID: sid, messageID: row.info.id,
      type: "text", text: contract, synthetic: true,
    }] }
  },
  "experimental.chat.system.transform": async (input, output) => {
    const sid = input.sessionID || "opencode-plugin"
    const cwd = baseDir(ctx)
    if (isWorkerSession()) {
      return
    }
    // Every model call re-emits the same blocks. The probe/preflight work still
    // runs once per session (memory) or once per user turn
    // (candidates, prompt-signal, briefing) — only the emission repeats, so the
    // caps in core/MEMORY.md are unchanged and no extra process is spawned per
    // tool-loop continuation.
    if (compactedSinceMemory.delete(sid) || !memoryBySession.has(sid)) {
      memoryBySession.set(sid, collectPreflight("memory", [cwd, sid], memoryBySession.get(sid)))
    }
    appendContext(output, memoryBySession.get(sid))

    appendContext(output, cardBySession.get(sid)?.text)
    appendContext(output, peerGuidanceBySession.get(sid))
    const secrets = peerSecretBySession.get(sid)
    if (secrets?.length) {
      appendContext(output, secrets.map((entry) => entry.text).join("\n\n"))
      for (const entry of secrets) entry.read = true
    }
    appendContext(output, contextAlertBySession.get(sid)?.text)
    appendContext(output, contextAlertBySession.get(sid)?.budget)

    const prompt = promptBySession.get(sid) || ""
    const turn = turnBySession.get(sid) || ""
    const carried = carriedCompletionBySession.get(sid)
    if (carried && carried.turn === (turn || prompt)) appendContext(output, carried.text)
    const cached = turnContextBySession.get(sid)
    // A turn is new when chat.message recorded a prompt this plugin has not
    // built context for yet. Sessions whose runtime supplies no message ID fall
    // back to the prompt text itself as the turn key.
    const turnKey = turn || prompt
    if (prompt && (!cached || cached.turn !== turnKey)) {
      const candidates = collectCandidates([prompt, cwd, sid, turn])
      const blocks = [
        candidates.text,
        collectPreflight("prompt-signal", [cwd, sid]),
        collectPreflight("briefing", [cwd]),
      ].filter(Boolean)
      turnContextBySession.set(sid, { turn: turnKey, blocks,
                                      pending: candidates.pending })
    }
    for (const block of turnContextBySession.get(sid)?.blocks || []) {
      appendContext(output, block)
    }
    // Commit only after this call's output exists. A later failure leaves the
    // same material due next prompt; the helper never wrote it itself.
    const turnContext = turnContextBySession.get(sid)
    if (turnContext?.pending) {
      turnContextBySession.set(sid, { ...turnContext, pending: null })
      commitDeferred(path.join(root, "tools", "memory", "mem.py"),
                     "_apply-candidate-receipt", turnContext.pending)
    }
    const cardState = cardBySession.get(sid)
    if (cardState?.pending) {
      cardBySession.set(sid, { ...cardState, pending: null })
      commitDeferred(sessionTidy, "_apply-deferred", cardState.pending)
    }
  },
  "experimental.session.compacting": async (input, output) => {
    const contract = await sessionWorkerContract(ctx, input?.sessionID)
    if (contract) {
      if (!Array.isArray(output.context)) output.context = []
      const text = compactionWorkerContract(contract)
      if (!output.context.includes(text)) output.context.push(text)
    }
    await beforeCompact(ctx, input || {}, output, Boolean(contract))
  },
  "shell.env": async (input, output) => {
    // A harness clears the inherited caller name and every other harness's session id from
    // its own tool commands (core/OPERATIONS.md); its own session id is then the only
    // identity evidence and nothing exported here names a harness. The plugin env is merged
    // over the inherited one. Sessionless compiles/binds are a real runtime state (undocumented sessionID,
    // only typed optional upstream), not a theoretical one — never throw here, and set
    // OPENCODE_SESSION_ID only when input.sessionID is present.
    if (!output) return
    if (!output.env) output.env = {}
    for (const key of inheritedIdentityEnv) output.env[key] = ""
    const sid = input && input.sessionID
    if (sid) output.env.OPENCODE_SESSION_ID = sid
    // A subagent's commands also name the root session, as a Claude subagent's do
    // (harness-capabilities.json sub_session_root; utilities/session_identity.py).
    const rootSid = sid ? await rootSessionId(ctx, sid) : ""
    output.env[ROOT_SESSION_ENV] = rootSid && rootSid !== sid ? rootSid : ""
    output.env[CARRIER_ENV] = completionCarrier.env(sid) || ""
    output.env[WATCH_WAKE_ENV] = output.env[CARRIER_ENV] ? "opencode" : ""
  },
  // The two kept write gates (hooks/core-write-guard.py): installed release copies
  // and the shared checkout seen from a linked worktree. Anything else is allowed.
  // A refusal is exit 1 with its reason; a check that died (exit 1, no reason) refuses nothing.
  "tool.execute.before": async (input, output) => {
    for (const file of targetFiles(ctx, input.tool || {}, output.args || {})) {
      const result = spawnSync(process.env.HEARTING_PYTHON || "python3", [coreWriteGuard, "--check", file, "--cwd", baseDir(ctx)], {
        encoding: "utf8",
      })
      if (result.status === 1 && result.stdout?.trim()) throw new Error(result.stdout.trim())
    }
    // The route presence gate (utilities/route_presence_gate.py): a session's first source
    // edit, commit or long run in a folder needs a route there. Anything else passes.
    const toolName = typeof input.tool === "string" ? input.tool : input.tool?.name || ""
    if (routeGateTools.has(toolName)) {
      const result = spawnSync(process.env.HEARTING_PYTHON || "python3", [routePresenceGate, "--opencode"], {
        input: JSON.stringify({ tool: toolName, args: output.args || {}, sessionID: input.sessionID || "", cwd: baseDir(ctx) }),
        encoding: "utf8",
      })
      if (result.status === 1 && result.stdout?.trim()) throw new Error(result.stdout.trim())
    }
    // A native question becomes this session's Hearting question (utilities/native_question_redirect.py),
    // with its three outcomes: exit 1 + a line refuses the call (registered, unknown); exit 0 lets it
    // open (registration failed before any write; question.asked marks its wait as before).
    // A check that died or ran out of time after it began registering may have registered it, so it
    // is refused once; one that died before then wrote nothing and lets the question open.
    // A child (task) session's question is its own: it is not the person's session, so it stays native.
    if (toolName === "question" && !knownChildSession(input.sessionID)
        && (await rootSessionId(ctx, input.sessionID || "")) === (input.sessionID || "")) {
      const result = spawnSync(process.env.HEARTING_PYTHON || "python3", [nativeQuestionRedirect, "--opencode"], {
        input: JSON.stringify({ tool: toolName, args: output.args || {}, sessionID: input.sessionID || "", cwd: baseDir(ctx) }),
        encoding: "utf8",
        timeout: 8000,
      })
      const reason = (result.stdout || "").trim()
      if (result.status === 1 && reason) throw new Error(reason)
      if (result.status !== 0 && (result.stderr || "").includes("native-question-redirect: registering")) {
        throw new Error("Hearting could not confirm whether this question was registered (its check did not "
          + "finish). Make the same call again: it then names the Hearting question or lets the native "
          + "question open (`hearting run questions ask` registers it too).")
      }
    }
    // SD-11 stage-dispatch reminder (Claude PreToolUse[Skill]); delivered with the skill's result.
    const skill = skillToolID(toolName, output.args || {})
    if (skill) {
      const key = skillReminderKey(input.sessionID, skill)
      const reminder = stageDispatchReminder(skill)
      if (reminder) stageReminderBySkillCall.set(key, reminder)
      else stageReminderBySkillCall.delete(key)
    }
  },
  "tool.execute.after": async (input, output) => {
    const workerSession = isWorkerSession()
    // Start the general-session helper before the existing synchronous post-tool work.
    // Its text is appended once at the end, after all other output additions.
    const specSyncNudge = workerSession ? null : specSyncNudgeText(ctx, input, output, root)
    if (workerSession) await appendSpecSyncNudge(ctx, input, output, root)
    observePaneCallback(ctx, "tool.execute.after", input.sessionID || "")
    const args = input.args || output.args || {}
    const toolName = typeof input.tool === "string" ? input.tool : input.tool?.name || ""
    const nativeExit = output?.metadata?.exit
    const instanceDir = typeof ctx.directory === "string" && path.isAbsolute(ctx.directory)
      ? ctx.directory : ""
    if ((toolName === "bash" || toolName === "shell") && typeof args.command === "string" && instanceDir &&
        Number.isInteger(nativeExit) && nativeExit > 0 && nativeExit <= 128 &&
        typeof output?.output === "string") {
      const cwd = typeof args.workdir === "string"
        ? path.resolve(instanceDir, args.workdir) : instanceDir
      const payload = {
        tool_name: toolName,
        tool_input: { command: args.command },
        cwd,
        tool_response: { exit: nativeExit, output: output.output },
      }
      const diagnosis = spawnSync(process.env.HEARTING_PYTHON || "python3", [path.join(root, "utilities", "git_index_lock.py"),
        "--harness", "opencode"], {
        cwd: root, env: { ...process.env, AGENT_HOME: root },
        input: JSON.stringify(payload), encoding: "utf8", timeout: 2200,
      })
      try {
        const context = JSON.parse(diagnosis.stdout || "{}").diagnosis?.message
        if (diagnosis.status === 0 && typeof context === "string" && context &&
            typeof output.output === "string") output.output += "\n" + context
      } catch { /* Preserve the completed shell result if diagnosis is unavailable. */ }
    }
    if (input.sessionID && typeof output?.output === "string") {
      const receipt = spawnSync(process.env.HEARTING_PYTHON || "python3", [startReceipt, "--harness", "opencode", "--session-id", input.sessionID],
        { encoding: "utf8", timeout: 1000 })
      if (receipt.status === 0 && receipt.stdout?.trim()) output.output += "\n" + receipt.stdout.trim()
    }
    const files = targetFiles(ctx, input.tool || {}, args)
    for (const file of files) {
      if (isDesignHtml(file)) runPreflight("design", [file])
    }
    await projectPane(input.sessionID || "", ctx, true)
    if (!isWorkerSession() && input.sessionID) {
      // Claude's PostToolUse/PostToolUseFailure clear (a failed tool call too), limited
      // to settled waits (settledInteractionClear).
      await clearSettledInteraction(input.sessionID)
    }
    if (!isWorkerSession() && input.sessionID && typeof output?.output === "string"
        && input.peerContext !== false && pendingPeerStatus.get(input.sessionID) !== "blocked") {
      // Claude's PostToolUse peer context: a report owed to this session while it
      // works is appended to the finished tool result (the shared sweep claims it
      // and records the receipt after this flush), together with the shared
      // sender notice. Between turns the idle courier keeps delivering bodies; an
      // open question or permission keeps every body pending until it is answered.
      // A tool whose result cannot carry the text (OpenCode 2 error status) says
      // so with `peerContext: false`, and the helper is not asked: nothing is
      // recorded received that the model never saw. The child runs asynchronously
      // so the shared service keeps serving every other window meanwhile.
      const { text, system } = await peerToolContextAsync(input.sessionID)
      // The row is settled now; its full text waits for a model call (`peerSecretBySession`).
      if (system) holdPeerSecret(input.sessionID, system)
      if (text && typeof output.output === "string") output.output += "\n" + text
      // A completion record the idle courier stopped re-sending rides this result too.
      const carried = await completionCarrier.inTurn(input.sessionID)
      if (carried && typeof output.output === "string") output.output += "\n" + carried
    }
    // Record actual spec reads for workflow and display evidence.
    // Non-blocking: a marker failure must never abort a successful read.
    if (toolName === "read") {
      const readFile = normalizeFile(ctx, args.filePath || args.path || args.file)
      if (readFile) collectPreflight("read", [readFile, input.sessionID || "opencode-plugin"])
    }
    afterSkillTool({ ...input, args }, output, baseDir(ctx),
      promptBySession.get(input.sessionID || "opencode-plugin") || "")
    if (specSyncNudge && typeof output?.output === "string") {
      const text = await specSyncNudge
      if (text) output.output += "\n" + text
    }
  },
  })
}
