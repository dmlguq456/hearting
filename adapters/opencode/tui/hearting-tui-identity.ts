// Hearting TUI identity provenance — target-only TUI entry, never server.
//
// Reads this TUI's actual current session selection from the native route and
// records it in a scoped runtime-state file. The server identity publisher
// verifies that record against the same process lifecycle (pid + start) and
// the exact session id before its own SDK check; this entry publishes no
// identity report, no peer write, no client calls. It only asks the shared pane
// projector for this TUI's own header when the selection moves and on idle. On V2 it also
// shows the server plugin's short notices for the selected session as toasts. Routes without
// a selected session (home, custom, unknown) and teardown remove the record,
// so a blank home never claims an identity. Teardown clears the selected
// session's Fleet wait and record, but dispose also runs for plugin
// deactivation/hot reload while this process lives on, so the steward end
// receipt is written only later, by the detached watcher
// (utilities/opencode_tui_exit.py), after this actual process exits —
// through the hook's SessionEnd path, as Codex's TUI-exit watcher does.
//
// Plain JS (no type annotations) so the regression fixture can execute it
// outside the TUI host; Bun loads it as a target-only module.

import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs"
import { createRequire } from "node:module"
import path from "node:path"
import { spawn, spawnSync } from "node:child_process"
import { fileURLToPath } from "node:url"

const PLUGIN_ID = "hearting.tui-identity"
const RECORD_SCHEMA = "hearting-tui-selection-v1"
const RECORD_SUBDIR = ["hearting", "tui-identity"]
// Verified SDK v2 event names (packages/sdk/js v2 gen types, pinned 1.18.34).
// Bus traffic is wake-assist only: native navigation itself emits no bus
// event (create waits ~50ms before route.navigate; select navigates
// directly), so handlers below only re-read the live native getter. The
// primary observation is the host-driven slot render further down, which
// runs synchronously with the mounted route.
const REFRESH_EVENTS = ["session.created", "session.deleted", "tui.session.select",
  "session.next.prompted", "message.updated", "session.status", "session.idle"]
const V2_TURN_ENDS = ["session.execution.succeeded", "session.execution.failed",
  "session.execution.interrupted"]
// Plugin RPC event of hearting-guards.js (V2): { sessionID, message, variant, duration }.
const NOTICE_EVENT = "rpc.hearting.notice"

function cleanSid(value) {
  if (typeof value !== "string" || !value || value.length > 256 || /[\x00-\x1f\x7f]/.test(value)) return null
  return value
}

function recordDir(env) {
  const home = (env && env.HOME) || ""
  const base = (env && env.XDG_STATE_HOME) || (home ? path.join(home, ".local", "state") : "")
  if (!base) return ""
  return path.join(base, ...RECORD_SUBDIR)
}

let darwinStart // macOS: one `ps` for this process; its start never changes
function ownDarwinStart() {
  // No /proc there: the session shell's own reader gives the start utilities/process_row.py reads.
  for (const root of darwinStart ? [] : heartingRoots()) {
    const reader = path.join(root, "utilities", "session-shell", "process-row.cjs")
    if (!existsSync(reader)) continue
    darwinStart = createRequire(reader)(reader).processRow(process.pid)?.start
    break
  }
  return darwinStart
}

function ownLifecycle() {
  // Same lifecycle proof the server publisher uses: the start time guards
  // PID reuse, so a record can only ever match its own process.
  try {
    const pid = typeof process !== "undefined" ? process.pid : 0
    if (!Number.isInteger(pid) || pid <= 1) return null
    if (process.platform === "darwin") {
      const start = ownDarwinStart()
      return start ? { pid, start } : null
    }
    const stat = readFileSync("/proc/self/stat", "utf8")
    const body = stat.slice(stat.lastIndexOf(") ") + 2)
    if (stat.lastIndexOf(") ") < 0) return null
    const fields = body.trim().split(/\s+/)
    const start = fields[19]
    const self = Number(stat.slice(0, stat.indexOf(" (")))
    if (self !== pid || !/^\d+$/.test(start || "")) return null
    return { pid, start }
  } catch { return null }
}

function selectedSid(api) {
  try {
    let current = api && api.route && api.route.current
    if (typeof current === "function") current = current()
    if (!current && api && api.ui && api.ui.router
        && typeof api.ui.router.current === "function") {
      current = api.ui.router.current()
    }
    if (!current) return null
    if (current.name === "session") return cleanSid(current.params && current.params.sessionID)
    if (current.type === "session") return cleanSid(current.sessionID)
    return null
  } catch { return null }
}

function lifecycleSource(type, event, sid) {
  const properties = (event && event.properties) || {}
  const info = properties.info || {}
  const eventSid = cleanSid(info.id) || cleanSid(properties.sessionID)
  const explicit = cleanSid(properties.session_start_source) || cleanSid(info.session_start_source)
  if (["startup", "resume", "clear", "compact", "fork"].includes(explicit)) return explicit
  if (type === "session.created" && eventSid === sid) {
    return cleanSid(info.parentID) ? "fork" : "startup"
  }
  if (type === "tui.session.select") {
    if (eventSid && eventSid !== sid) return null
    return "select"
  }
  return null
}

function recordPath(dir, own) {
  if (!dir || !own) return ""
  return path.join(dir, own.pid + "-" + own.start + ".json")
}

function heartingRoots() {
  const home = process.env.HOME || ""
  const config = process.env.XDG_CONFIG_HOME || path.join(home, ".config")
  return [process.env.AGENT_HOME,
    path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../.."),
    path.join(config, "opencode", "hearting")].filter(Boolean)
}

function clearExitWait(mem) {
  // The TUI is leaving its selected session: clear that session's Fleet wait
  // through the existing hook, which owns the record (fleet.interaction). It
  // runs to completion here because the process exits right after teardown,
  // and only when tools/fleet/interaction.py sidecar_path names a wait.
  // The steward end receipt is NOT written here: dispose also runs on
  // plugin deactivation/hot reload while the process lives on (see
  // watchTuiExit), so the receipt waits for the actual process exit.
  const sid = cleanSid(String(mem.last || "").replace(/^S:/, ""))
  if (!sid || !/^[A-Za-z0-9_.-]+$/.test(sid)) return
  const env = process.env
  const home = env.HOME || ""
  const base = env.FLEET_INTERACTION_STATE_DIR || path.join(env.XDG_STATE_HOME
    || (home ? path.join(home, ".local", "state") : ""), "agent-fleet", "interactions")
  try {
    if (!path.isAbsolute(base) || !existsSync(path.join(base, "opencode", sid + ".json"))) return
  } catch { return }
  for (const root of heartingRoots()) {
    const hook = path.join(root, "hooks", "fleet-interaction-state.py")
    if (!existsSync(hook)) continue
    try {
      spawnSync("python3", [hook, "clear", "--harness", "opencode"], {
        input: JSON.stringify({ session_id: sid, scope: "session" }),
        stdio: ["pipe", "ignore", "ignore"], timeout: 3000 })
    } catch {}
    return
  }
}

function watchTuiExit(mem) {
  // Dispose also runs for plugin deactivation/hot reload while this process
  // lives on, so it must not write the steward end receipt itself. It only
  // arms the detached watcher (utilities/opencode_tui_exit.py), which writes
  // the receipt through the hook's SessionEnd path after this exact
  // (pid, start) is gone. The watcher holds one lock per session, so
  // repeated dispose/activate cycles never accumulate watchers.
  const sid = cleanSid(String(mem.last || "").replace(/^S:/, ""))
  if (!sid || !/^[A-Za-z0-9_.-]+$/.test(sid)) return
  const own = ownLifecycle()
  if (!own) return
  for (const root of heartingRoots()) {
    const script = path.join(root, "utilities", "opencode_tui_exit.py")
    if (!existsSync(script)) continue
    try {
      const child = spawn("python3", [script, "watch", sid, String(own.pid), own.start],
        { detached: true, stdio: "ignore" })
      child.on("error", () => {})
      child.unref?.()
    } catch {}
    return
  }
}

function reportResumeOnce(mem, sid, own) {
  if (mem.resumeReported) return
  const argv = process.argv || []
  if (argv.some((arg) => arg === "--fork" || arg === "--fork=true")) return
  const requested = argv.some((arg, i) =>
    ((arg === "--session" || arg === "-s") && argv[i + 1] === sid)
      || arg === `--session=${sid}` || arg === `-s=${sid}`
      || ["--continue", "--last", "-c"].includes(arg))
  if (!requested) return
  mem.resumeReported = true
  for (const root of heartingRoots()) {
    try {
      const script = path.join(root, "utilities", "session_resume.py")
      readFileSync(script, { encoding: "utf8", flag: "r" })
      // This bounded helper records native lifecycle only. It never emits or
      // consumes card/context output, and the existing courier owns wake I/O.
      const child = spawn("python3", [script], { stdio: ["pipe", "ignore", "ignore"] })
      child.on("error", () => {})
      child.stdin.on("error", () => {})
      child.stdin.end(JSON.stringify({ harness: "opencode", sid, pid: own.pid, start: own.start }))
      child.unref?.()
      return
    } catch {}
  }
}

function projectPaneHeader(sid) {
  // OpenCode 2 runs the server plugin in `serve`, which cannot prove this TUI nor
  // know its pane. This TUI can: the shared projector's own may_report proof finds
  // this process as its opencode ancestor and the record just written, and the
  // pane is this TUI's HERDR_PANE_ID. Fire-and-forget; no retry, no timer.
  for (const root of heartingRoots()) {
    const script = path.join(root, "tools", "fleet", "herdr_projection.py")
    if (!existsSync(script)) continue
    try {
      const child = spawn("python3", [script, "--harness", "opencode", "--session-id", sid,
        "--no-report-session"], { detached: true, stdio: "ignore" })
      child.on("error", () => {})
      child.unref?.()
    } catch {}
    return
  }
}

function projectOnIdle(type, event, sid) {
  if (type !== "session.idle" || !sid) return
  const props = (event && event.properties) || {}
  const idleSid = cleanSid(props.sessionID) || cleanSid((props.info || {}).id)
  if (!idleSid || idleSid === sid) projectPaneHeader(sid)
}

function syncRecord(api, mem, sourceHint = null) {
  const env = (typeof process !== "undefined" && process.env) || {}
  const own = ownLifecycle()
  const file = recordPath(recordDir(env), own)
  if (!file || !own) return false
  const sid = selectedSid(api)
  try {
    if (!sid) {
      rmSync(file, { force: true })
      mem.last = ""
      mem.sequence = 0
      mem.source = ""
      return true
    }
    // Change-gated: steady activity re-reads the same selection without
    // churning the record, so the server's pre-publication generation
    // comparison stays stable until the selection actually moves.
    const key = "S:" + sid
    const changed = mem.last !== key || (sourceHint && mem.source !== sourceHint)
    if (!changed) return true
    const moved = mem.last !== key
    if (moved) {
      mem.last = key
      mem.sequence = Math.max(Date.now() * 1000, (mem.sequence || 0) + 1)
      mem.source = ""
    }
    if (["startup", "resume", "clear", "compact", "fork"].includes(sourceHint)) {
      mem.source = sourceHint
    }
    mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 })
    const record = { schema: RECORD_SCHEMA, sessionID: sid, pid: own.pid, start: own.start,
      sessionSeq: mem.sequence, writtenAt: new Date().toISOString() }
    if (mem.source) record.sessionStartSource = mem.source
    const body = JSON.stringify(record)
    const tmp = file + ".tmp-" + own.pid
    writeFileSync(tmp, body, { encoding: "utf8", mode: 0o600 })
    renameSync(tmp, file)
    reportResumeOnce(mem, sid, own)
    if (moved) projectPaneHeader(sid)
    return true
  } catch { return false }
}

function deletedSid(event) {
  // A deleted session's selection is dead whatever the getter still shows:
  // the event carries the deletion truth, the getter carries this TUI's
  // own route, and only their agreement clears. Anything else is untouched.
  // Official shape (pinned 1.18.34 SDK v2 gen types) names the session at
  // properties.info.id; properties.sessionID is read only as a fallback.
  try {
    if (!event || typeof event.type !== "string") return null
    if (event.type !== "session.deleted") return null
    const props = (event && event.properties) || {}
    const info = props.info || {}
    const sid = cleanSid(info.id) || cleanSid(props.sessionID)
    if (!sid) return null
    return sid
  } catch { return null }
}

function clearRecord() {
  const env = (typeof process !== "undefined" && process.env) || {}
  const file = recordPath(recordDir(env), ownLifecycle())
  if (!file) return false
  try {
    rmSync(file, { force: true })
    return true
  } catch { return false }
}

async function tui(api) {
  // V2 invokes setup() with ui.router.current(); keep one producer per API surface.
  if (api && api.ui && api.ui.router && typeof api.ui.router.current === "function") return
  const mem = { last: "", sequence: 0, source: "" }
  const refresh = () => { syncRecord(api, mem) }
  refresh()
  const unsubs = []
  try {
    for (const type of REFRESH_EVENTS) {
      if (type === "session.deleted") unsubs.push(api.event.on(type, (event) => {
        // Deletion truth beats a lagging getter: when the event names the
        // session this TUI still shows, the selection is already dead.
        const gone = deletedSid(event)
        if (gone && selectedSid(api) === gone) clearRecord()
        refresh()
      }))
      else unsubs.push(api.event.on(type, (event) => {
        syncRecord(api, mem, lifecycleSource(type, event, selectedSid(api)))
        projectOnIdle(type, event, selectedSid(api))
      }))
    }
  } catch {
    // Partial subscriptions are still disposed below; a broken bus must
    // never block activation.
  }
  // Primary observation: host-driven slot renders run synchronously with
  // the mounted route (verified official in-repo smoke shape: slots record
  // of (ctx, value) render fns; session_prompt_right carries session_id).
  // No bus traffic is needed and none is inferred from: a agreeing
  // session mount writes, a agreeing home mount clears, anything
  // disagreeing is left for the next render or wake. Renders return null
  // and change nothing visible.
  // The app-level render additionally covers routes with no session/home
  // slot (custom plugin routes): it reads only the live getter, so a
  // non-session route clears whatever a previous selection left behind.
  // A render runs inside the host's reactive tree, so a getter read here
  // tracks the native route store and re-runs when the selection moves.
  const slotPlugin = { slots: {
    app_bottom() {
      try {
        const sid = selectedSid(api)
        if (!sid && mem.last !== "") {
          clearRecord()
          mem.last = ""
        } else if (sid) syncRecord(api, mem)
      } catch { /* a broken render must never break the host view */ }
      return null
    },
    session_prompt_right(ctx, value) {
      try {
        const sid = cleanSid(value && value.session_id)
        if (sid && selectedSid(api) === sid) syncRecord(api, mem)
      } catch { /* a broken render must never break the host view */ }
      return null
    },
    home_prompt_right() {
      try {
        if (!selectedSid(api) && mem.last !== "") {
          clearRecord()
          mem.last = ""
        }
      } catch { /* a broken render must never break the host view */ }
      return null
    },
  } }
  try {
    api.slots.register(slotPlugin)
  } catch {
    // Hosts without slot registration keep the bus wake-assist path.
  }
  const done = () => {
    for (const off of unsubs) {
      try { off() } catch { /* teardown is best-effort */ }
    }
    clearRecord()
    clearExitWait(mem)
    watchTuiExit(mem)
  }
  try {
    api.lifecycle.onDispose(done)
  } catch {
    // The host still owns teardown; without a disposer the record simply
    // stops being refreshed and never matches a new lifecycle.
  }
}

function setup(api) {
  if (!api || !api.ui || !api.ui.router || typeof api.ui.router.current !== "function") return
  const mem = { last: "", sequence: 0, source: "" }
  const refresh = () => { syncRecord(api, mem) }
  refresh()
  const unsubs = []
  try {
    for (const type of REFRESH_EVENTS) {
      unsubs.push(api.event.on(type, (event) => {
        const sid = selectedSid(api)
        if (type === "session.deleted" && deletedSid(event) === sid) clearRecord()
        syncRecord(api, mem, lifecycleSource(type, event, sid))
      }))
    }
  } catch {
    // A partial event bus is repaired by the route poll below.
  }
  try {
    // OpenCode 2 ends a turn on the data stream, never as a bus `session.idle`
    // (2.0.32); these three are the ones the server plugin also reads as idle.
    unsubs.push(api.data.listen((message) => {
      const event = message && message.details
      if (event && V2_TURN_ENDS.includes(event.type)) {
        projectOnIdle("session.idle", { properties: event.data }, selectedSid(api))
      } else if (event && event.type === NOTICE_EVENT) {
        // One service hosts every window: only the one on that session shows it.
        const { sessionID, message, variant, duration } = event.data
        if (sessionID === selectedSid(api)) api.ui.toast.show({ message, variant, duration })
      }
    }))
  } catch {
    // Without the data stream only a selection move projects the header, and no notice shows.
  }
  const poll = setInterval(refresh, 100)
  poll.unref?.()
  const done = () => {
    clearInterval(poll)
    for (const off of unsubs) {
      try { off() } catch { /* teardown is best-effort */ }
    }
    clearRecord()
    clearExitWait(mem)
    watchTuiExit(mem)
  }
  try {
    api.lifecycle.onDispose(done)
  } catch {
    // A missing disposer leaves only this process's bounded identity record.
  }
  return done
}

export default { id: PLUGIN_ID, setup, tui }
