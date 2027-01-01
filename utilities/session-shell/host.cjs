'use strict';
// Optional VT/PTY attachment. Messages and their receipts remain in peer-message.
const fs = require('node:fs');
const net = require('node:net');
const crypto = require('node:crypto');
const cp = require('node:child_process');
const path = require('node:path');
const readline = require('node:readline');
// The release this host runs from stays visible to the installer's /proc scan for as long as the
// window lives, as dispatch_contract._CODE_ROOT_FD does; Node opens it close-on-exec, so the
// native child never sees it. An update moves the link this host was started through.
try { fs.openSync(path.resolve(__dirname, '..', '..'), 'r'); } catch {}
// 12-11: process.cwd() throws where the folder's path cannot be read (a macOS network mount answers EPERM, a removed
// folder ENOENT), and this host reads it for its panel, its status reads and an opened view. There the inherited PWD
// stands for the folder when it is this same folder, else '' (those reads answer that they have none). A readable folder
// is read as before; this host never changes its folder.
{
  const read = process.cwd.bind(process);
  let unreadable;
  process.cwd = () => {
    if (unreadable === undefined) {
      try { return read(); } catch {}
      unreadable = '';
      try {
        const named = process.env.PWD || '', here = fs.statSync('.'), there = path.isAbsolute(named) && fs.statSync(named);
        if (there && there.dev === here.dev && there.ino === here.ino) unreadable = named;
      } catch {}
    }
    return unreadable;
  };
}
const args = process.argv.slice(2), harness = args.shift(), command = args;
let activated = false, child, inputOwner, mouseInput, backend, server, projectionTimer, frameTimer, ended = false;
function startupResult(value) {
  const fd = Number(process.env.HEARTING_SHELL_START_FD);
  fs.writeSync(fd, value + '\n'); fs.closeSync(fd);
}
function bypass() { try{startupResult('BYPASS');}catch{} process.exit(0); }
let pty, Terminal, Unicode11Addon;
try {
  if (!['claude','codex','opencode'].includes(harness) || !command.length || !process.stdin.isTTY || !process.stdout.isTTY) throw Error();
  // The running host already knows its ABI; no auxiliary Node probe is needed.
  const key=crypto.createHash('sha256').update(fs.readFileSync(path.join(__dirname,'package-lock.json')))
    .update('\0').update(process.versions.modules).digest('hex').slice(0,24);
  const cache=process.env.XDG_CACHE_HOME||path.join(require('node:os').homedir(),'.cache');
  const assets=path.resolve(cache,'hearting','session-shell',key);
  const ready=JSON.parse(fs.readFileSync(path.join(assets,'ready.json'),'utf8'));
  if(!ready||ready.key!==key||Object.keys(ready).length!==1||
     !fs.statSync(path.join(assets,'node_modules','node-pty')).isDirectory())throw Error('assets unavailable');
  const assetRequire=require('node:module').createRequire(path.join(assets,'package.json'));
  pty=assetRequire('node-pty');({Terminal}=assetRequire('@xterm/headless'));
  ({Unicode11Addon}=assetRequire('@xterm/addon-unicode11'));
} catch { bypass(); }
const dir = process.env.HEARTING_SHELL_DIRECTORY;
try {
  const st = fs.lstatSync(dir);
  if (!st.isDirectory() || st.uid !== process.getuid() || st.mode & 0o077) throw Error();
} catch { bypass(); }
const socketPath = path.join(dir, 'control.sock');
let cols = process.stdout.columns, rows = process.stdout.rows;
if (cols < 20 || rows < 8) bypass();
const nativeDisplay=require('./native-display.cjs');
const succession=require('./succession.cjs');
const picking=require('./selection.cjs');
const {cellAttr,serialize}=succession;
// A broker that offers hand-over names its channel; without it this host never asks for or takes one.
const SUCCESSION=process.env.HEARTING_SHELL_SUCCESSION==='1'&&Number(process.env.HEARTING_SHELL_SUCCESSION_FD)>=3;
const SUCCESSOR=SUCCESSION&&process.env.HEARTING_SHELL_SUCCESSOR==='1';
const GENERATION=Number(process.env.HEARTING_SHELL_GENERATION)||0;
const panelView=require('./panel-view.cjs');
const settingsPopup=require('./settings-popup.cjs');
const statusList=require('./status-list.cjs');
const backlogBoard=require('./backlog-board.cjs');
const boardLine=require('./board-line.cjs');
const composerKeys=require('./composer-keys.cjs');
let displayConfiguration={...panelView.defaults};
try{displayConfiguration=JSON.parse(process.env.HEARTING_SHELL_LAYOUT||'{}');}catch{}
// Spec rule 49 (d): a window too narrow for the open panel starts with it folded.
const initialFold=nativeDisplay.fold({cols,configuration:displayConfiguration});
const initialGeometry=nativeDisplay.layout({cols,rows,expanded:!initialFold.folded,configuration:displayConfiguration});
const terminal = new Terminal({cols:initialGeometry.nativeCols, rows:initialGeometry.nativeRows, allowProposedApi:true, scrollback:1000, logLevel:'off'});
terminal.loadAddon(new Unicode11Addon()); terminal.unicode.activeVersion = '11';
let widthProvider;
new Unicode11Addon().activate({unicode:{register:provider=>{widthProvider=provider;}}});
const cellWidth=text=>[...text].reduce((width,char)=>width+widthProvider.wcwidth(char.codePointAt(0)),0);
const incarnation = crypto.randomBytes(24).toString('hex'), token = process.env.HEARTING_SHELL_TOKEN;
// Linux /proc, macOS `ps` and `lsof`: the same start token utilities/process_row.py reads. A request's
// process questions share the reading `serve` holds for it (macOS: one `ps`); anything outside a
// request, or after it (a timer it started), reads afresh: a pid read once may be another process later.
const processRows=require('./process-row.cjs');
const requestRows=new (require('node:async_hooks').AsyncLocalStorage)();
// Events read their processes one after another, so they still reach `request` in the order they came.
let eventsRead=Promise.resolve();
function processReading() { const held=requestRows.getStore(); return held&&held.open?held.reading:processRows.reading(); }
function processRow(pid) { return processReading().row(pid); }
function descends(pid, ancestor) {
  const seen = new Set();
  for (let i=0; i<32; i++) {
    if (pid === ancestor) return true;
    if (seen.has(pid)) return false;
    seen.add(pid); const row = processRow(pid); if (!row) return false; pid = row.parent;
  }
  return false;
}
const host = processRow(process.pid);
if (!host) bypass();
// fd 0 is the same character device for both, on macOS as on Linux (macOS: one `lsof` for the two).
function sameTerminal(pid, root) { return processReading().sameTerminal(pid, root); }
let native, rootNative, sid = '', sequence = 0, selection = 0, state = 'unknown', epoch = 0, empty = false;
// What the panel shows as this session's state is the host's own observation (spec
// rules 25-26, 11-12 rule 6); hook events confirm and correct it. Display only: `state`
// (the lifecycle the hooks report), readiness and every input gate keep their meaning.
// - Claude's REPL writes its own UI state into its session record as it paints it
//   (`busy` while it shows progress, `waiting` with a dialog or question open, `idle`);
//   the host reads that record the moment its watched file changes, so the panel turns
//   with the native screen instead of after a hook's process start.
// - Codex appends each turn's start and end to its rollout (read with the projection);
//   a newer reading than the last hook event wins. After an approval the question
//   screen leaving (the readiness judgment's own form test) means the turn goes on.
// - OpenCode's in-process plugin reports its native events directly.
// Nothing here polls: readings come from file events and native output the host
// already receives.
let nativeTurn = '', turnMark = 0, eventMark = 0, seenTurn = null, clock = 0, turnRecord = '';
const TURN={busy:'working',idle:'idle'};
// A record's `waiting` is an answer wait only for these reasons (Claude's own `waitingFor`).
// A menu, settings or side dialog (`dialog open`, also `/btw` beside a running turn) is not
// one, as Fleet's row reads it, and says nothing about the turn: the previous reading
// stands (after an answer wait, or with none, the hooks say). An unlisted reason is the hooks'.
const ANSWER_WAITS=new Set(['permission prompt','input needed','worker request','sandbox request','goal proposal']);
const recordTurn=value=>value.status!=='waiting'?TURN[value.status]||'':ANSWER_WAITS.has(value.waitingFor)?'blocked'
  :value.waitingFor==='dialog open'&&nativeTurn!=='blocked'?nativeTurn:'';
function shownState(){
  if(state==='submitting')return state;
  if(harness==='claude'&&nativeTurn)return nativeTurn;
  if(seenTurn&&seenTurn.mark>eventMark)return seenTurn.value;
  // Before any hook (a start or resume) a rollout's last turn start may be a turn cut off
  // mid-way: only its idle is taken; a turn seen starting after that reads as `seenTurn`.
  return state==='unknown'&&nativeTurn&&nativeTurn!=='working'?nativeTurn:state;
}
// One reading of the native's own turn record, ordered by when it was asked for.
function noteTurn(turn,mark){
  if(mark<turnMark)return;
  const before=shownState();
  if(turn!==nativeTurn&&turn&&turnMark&&mark>eventMark)seenTurn={value:turn,mark};
  nativeTurn=turn;turnMark=mark;
  if(shownState()!==before)queueDisplay();
}
function readTurnRecord(){
  if(harness!=='claude'||!turnRecord||!native||!sid||relay||ended)return;
  const mark=++clock;let value;
  try{
    const st=fs.lstatSync(turnRecord);if(!st.isFile()||st.uid!==process.getuid()||st.size>65536)return;
    value=JSON.parse(fs.readFileSync(turnRecord,'utf8'));
  }catch{return;}
  // The same identity the pane reader requires: this exact process and session.
  // (macOS: Claude Code writes `procStart` as `ps -o lstart=` text in UTC, the same second as `native.start`.)
  if(!value||value.pid!==native.pid||!processRows.sameStart(String(value.procStart??''),String(native.start))||value.sessionId!==sid)return;
  noteTurn(recordTurn(value),mark);
}
// Codex after an approval: the question screen shown, then gone, while no newer event came.
// It is asked for as long as the hooks say the turn waits (a screen the judgment missed
// once is asked about again), and a question seen again turns the panel back to waiting.
let formSeen=false,formRevision=-1,formAsking=false;
function observeForm(){
  if(harness!=='codex'||!sid||relay||ended||formAsking||formRevision===screenRevision||state!=='blocked')return;
  formAsking=true;formRevision=screenRevision;const mark=++clock,events=eventMark,selected=selection;
  source('readiness',{screen:screenSnapshot(),state}).then(result=>{
    if(selected!==selection||events!==eventMark||!result?.ok)return;
    if(result.reason==='form-open'){formSeen=true;if(seenTurn){seenTurn=null;queueDisplay();}return;}
    if(formSeen&&shownState()==='blocked'){formSeen=false;seenTurn={value:'working',mark};queueDisplay();}
  }).finally(()=>{formAsking=false;if(formRevision!==screenRevision)schedule();});
}
// `unselected`: the input frontier of the session the native just deselected. OpenCode reloads its
// plugins when an install rewrites its config, which reports deselect then select of the same session;
// that is no new input, so the frontier and an open read page survive it (keys typed in between end it).
let nativeEpoch = 0, lastEnter = -1, submitted = -1, unselected = null, currentDelivery, releasing, heldBytes = 0;
// When the native's last turn ended (its stop callback, wall-clock ms), 0 once anything may have begun
// another: a prompt or other event, the person's Enter, a delivery, another selection. Claude keeps its
// session record at `busy` past a turn's end while dynamic workflows it started still run (12-15); the
// readiness reading weighs that record against this time (`session_shell._input_readiness`).
let stoppedAt = 0;
let expanded = !initialFold.folded, relay = false, paste = false, keyTail = '', cursorVisible = true;
let screenRevision = 0;
const latencyBounds=[0.125,0.25,0.5,1,2,4,8,16,32,64,128,256,512,1024,2000];
const latencyBins=Object.fromEntries(['write_call_ms','write_callback_ms','first_output_lower_ms','output_to_frame_ms','input_to_frame_ms']
  .map(key=>[key,new Uint16Array(latencyBounds.length+1)]));
let latency,latencyCounts,latencyEnd=0,latencyNext=0,latencyEntry,latencyParses=0;
function resetLatency(windowEnd=0){
  latency=undefined;child?.forgetTiming();latencyEnd=windowEnd;
  if(!windowEnd)latencyNext=0;
  latencyCounts={events:0,candidates:0,rate_limited:0,overlap:0,transition:0,expired:0,write_failed:0,frame_missing:0,multiple_output:0,output_before_callback:0};
  for(const bins of Object.values(latencyBins))bins.fill(0);
}
resetLatency();
function discardLatency(reason){
  latencyCounts[reason]++;
  if(latency.c!==undefined&&latency.o!==undefined&&latency.f===undefined)latencyCounts.frame_missing++;
  latency=undefined;child.forgetTiming();
}
function liveLatency(at){
  if(at>=latencyEnd)resetLatency(at+60000);
  if(latency&&at-latency.k>=2000)discardLatency('expired');
  return latency;
}
function interruptLatency(reason){if(latency&&liveLatency(performance.now()))discardLatency(reason);}
function recordLatency(metric,ms){
  const bin=latencyBounds.findIndex(bound=>ms<=bound);
  latencyBins[metric][bin<0?latencyBounds.length:bin]++;
}
function recordLatencyOutput({o,c}){
  recordLatency('first_output_lower_ms',Math.max(0,o-c));
  if(o<c)latencyCounts.output_before_callback++;
}
function recordLatencyFrame({k,o,f}){
  recordLatency('output_to_frame_ms',f-o);recordLatency('input_to_frame_ms',f-k);latency=undefined;
}
function timedWrite(at,written){
  const sample=liveLatency(at);if(!sample)return;
  if(written===undefined){sample.s=at;return;}
  if(written===0){sample.s=sample.o=sample.f=sample.revision=undefined;sample.outputs=0;return;}
  if(written!==1){discardLatency('write_failed');return;}
  sample.c=at;
  recordLatency('write_call_ms',sample.s-sample.k);recordLatency('write_callback_ms',at-sample.k);
  if(sample.o!==undefined)recordLatencyOutput(sample);
  if(sample.outputs===2)latencyCounts.multiple_output++;
  if(sample.f!==undefined)recordLatencyFrame(sample);
}
function latencyWrite(){
  const k=latencyEntry;if(k===undefined||!sid||!running||succeeding||currentDelivery||table||block.focused)return;
  if(k<latencyNext){latencyCounts.rate_limited++;return;}
  latencyNext=k+62.5;latency={k,outputs:0};latencyCounts.candidates++;
  return timedWrite;
}
// The WriteBuffer may signal a revision with older writes still pending. Only
// the FIFO callback for O lets a later revision qualify; stale callbacks carry no sample.
function latencyParsed(){
  if(--latencyParses===0&&latency?.o!==undefined)latency.revision=screenRevision+1;
}
function observeLatencyOutput(){
  if(latency?.s===undefined||latency.f!==undefined||latency.outputs===2)return;
  const at=performance.now(),sample=liveLatency(at);if(!sample)return;
  if(++sample.outputs===2){if(sample.c!==undefined)latencyCounts.multiple_output++;return;}
  sample.o=at;
  if(sample.c!==undefined)recordLatencyOutput(sample);
  latencyParses++;return latencyParsed;
}
function readLatency(){
  liveLatency(performance.now());
  const metrics=Object.fromEntries(Object.entries(latencyBins).map(([key,bins])=>{
    const n=bins.reduce((total,count)=>total+count,0),percentile=q=>{
      let rank=Math.ceil(n*q);
      return n ? latencyBounds[bins.findIndex(count=>(rank-=count)<=0)]??null : null;
    };
    return [key,{n,p50:percentile(0.5),p95:percentile(0.95),overflow:bins[latencyBounds.length]}];
  }));
  const {events,candidates,rate_limited}=latencyCounts;
  return {window_ms:60000,counts:{...latencyCounts,excluded_input:events-candidates-rate_limited},metrics};
}
// The mouse selection in the native area (see `nativePick`) and the last press that began one.
let pick = null, pressed = null;
// The screen revision the native had painted when its last native-bound byte arrived, and when
// (monotonic ms) it arrived. A successor counts from its own start: it knows no earlier key's time.
let keyRevision = -1, keyAt = performance.now();
// The same revision for the last key that moved `typed`: a key that types nothing (an Esc pressed
// again over a box the first one emptied) owes no paint of its own.
let typedRevision = -1;
// The input frontier after the last byte that put a text into the composer: a character, a paste, a
// key that brings a past prompt or a yank back (`composer-keys.cjs`, BRINGS). The native must paint
// once after it, since a slow one repaints its old, empty screen first. Every other key (Backspace,
// Enter, Right, an unknown one) paints nothing over an empty composer: once such keys are quiet, the
// screen as it stands is read.
let typed = 0;
// The frontier after the last key that is neither caret-only (CURSOR_KEY, Ctrl-A/E/B/F) nor quiet
// (QUIET_KEY): the keys may have opened something over the composer or left a draft in it that does
// not show (`composerTouched`).
let edited = 0;
// What those keys may have left there that an empty-looking box does not show (`composer-keys.cjs`).
let composer = composerKeys(undefined,stashShown);
function stashShown(){
  const buffer=terminal.buffer.active;
  return harness==='claude'&&Array.from({length:terminal.rows},(_,y)=>buffer.getLine(buffer.viewportY+y)?.translateToString(true)||'').some(line=>line.trimEnd().endsWith('draft stashed'));
}
// Why the last reading, which takes a message, does not let the window be closed: `draft` or
// `draft-unknown`, for a text that may stand there unseen ('' when it does). Read beside `empty` only.
let unseen = '';
// The native's caret, for the screen reading that proves such a box empty, and what makes it doubtful.
// Codex and OpenCode show their caret only where the keys go (an OpenCode dialog takes it or hides
// it); Claude parks a hidden one in its composer, focused or not.
function composerCaret() {
  if(harness!=='claude'&&!cursorVisible)return {};
  const buffer=terminal.buffer.active;
  return {caret:[buffer.cursorX,buffer.baseY+buffer.cursorY-buffer.viewportY],caretDoubt:composer.doubt()};
}
// True while every key since the last printable one is a delete key (Backspace,
// Delete, Ctrl-U): the person erased the draft, so a layout read of the painted
// screen may be believed again (designer A, 2026-12-14). A boolean over key
// kinds, not a count: navigation keys leave it unchanged.
let eraseStreak = false;
// The frontier of the last mouse report the native read (a click's press or release: QUIET_KEY,
// so `typed` does not move for it). A click can move OpenCode's focus to a dialog or its terminal
// pane while the composer still reads empty, so after one only its caret in the composer proves
// that box empty (`composerTouched`).
let moused = 0;
// Why the last reading kept the window from taking a message (`status().hold`): what this host
// knows, for the sender's record (`peer-message` pending row `held`). Empty while it takes one.
let lastHold = 'unsettled';
// What that reading saw beside the text (`status().saw`, `session_shell._input_readiness`): whether keys
// came since the last submitted turn, their doubt and where the caret stood; never a typed character.
let lastSaw = '';
// The lifecycle event the native was last read at rest after. Claude calls no stop back after a
// `/compact` (its start hook leaves the state unknown) or a turn a usage limit or an error ended (it
// stays `working`): what keeps such a window is its input box, not a turn (12-23: it read `busy`).
let restedAt = -1;
function resting(){return state==='idle'||state==='unknown'||state==='working'&&restedAt===sequence;}
const HOLD_OF={'form-open':'form','native-trust-wait':'form','draft':'draft','draft-unknown':'input-unknown','screen-large':'screen-large'};
const QUIET_KEY=/^(?:\x1b|\x1b\[[\d;]*[DEGHPQRSZ]|\x1b\[(?:[1-3567]|1\d|2[0-689]|3[0-4])(?:;\d+)*~|\x1bO[DHP-S]|\x1b\[<[\d;]*[Mm]|\x1b\[[?>=][\d;:$ ]*[@-~]|\x1b\[[\d;]*[nt]|\x1b[\]P_][^\x07\x1b]*(?:\x07|\x1b\\))$/;
// Cursor-only keys (2026-12-14 R2): Left/Right/Home/End in CSI, SS3 and
// xterm ~ forms, plus Ctrl-A/E/B/F bytes below. They move the caret without
// leaving a draft, so they do not move `edited`.
const CURSOR_KEY=/^(?:\x1b\[[\d;]*[CDFH]|\x1bO[CDFH]|\x1b\[[1478]~)$/;
const MOUSE_KEY=/^\x1b\[<[\d;]*[Mm]$/;
// How long the keys must have been quiet before a screen read after them may stand for them: right
// after a person's Enter the composer is empty before that turn's prompt callback comes, and a slow
// native repaints its old screen before the keys' own. Only compared at a reading that comes anyway
// (a courier pass's status, an idle transition); nothing waits for it.
const KEY_QUIET_MS = 2000;
// 12-31: one letter left in the box kept a window on its old release for a day. The native holds that text through a
// hand-over, so it waits only while the person may still be writing: until no key has come for this long.
// HEARTING_SHELL_DRAFT_REST_MS can only lower it (a test hook).
const DRAFT_REST_MS = Math.min(600000,Number(process.env.HEARTING_SHELL_DRAFT_REST_MS)||600000);
// A terminal sends an Alt or cursor key's bytes together; an Esc followed later than this is one key.
const LONE_ESC_MS = 100;
let last = [], nativeLast = [], nativeGap = [], footer = '', footerSegments = [], footerLast = '\0', panelRows = [], panelLines = [], projectionKey = '';
let sourceError, fleetView,blockCursor;
const deliveries = new Map(), calls = new Map(), watchers = new Map(), displayVTs = new Set(), retireKeys = new Set();
let callID = 0, projecting = false, projectionPending = false;
let actionWorker;
let nativeContext;
let displayValues={};
let nativeSelected={};
let modelReadKey='',modelReading=false;
let codexChoiceAt=0,codexFooterKey='',codexNoticeKey='',codexPickerInput=0;
let nativeFooter=null,paintedCommon=[],panelSections;
let panelModel={},panelHits=[],settings,dragging=false;
// The route box's place in its routes (spec rule 23: rows short, it scrolls in place under the wheel)
// and the rows it takes on the panel, as the last paint drew them.
let routeScroll=0,routeArea=null;
// 11-27: the RESOURCES section opened by a press on its head (folded by another); this window's own while it is up, folded in a new one.
let resourcesOpen=false;
// 12-01: the panel's tab beside the native area (`work`, `requests`, `records`): this window's own while it is up, never saved, `work` in a new
// one. Only a press changes it (a tab's name, or the work tab's `+N`).
let panelTab='work';
// Spec rule 49 (d), (f): the person's last fold choice while this window is up (`{folded:true}`
// folded or `{folded:false}` opened by hand, at every width); without one `expanded` follows the width.
let foldChoice=null;
let displaySequence=0,nativeMcp;
// Hand-over between host generations (plan §3.0): `succeeding` is the frozen window of the old
// display, `upgrade` a newer installed release waiting for a safe moment.
let succeeding=false,switched=!SUCCESSOR,running=!SUCCESSOR,upgrade=null,upgradeNote='',checkingRelease=false,checkedKey='',recheckRelease=false,releaseWake,draftWake;
let successionChannel,socketIno=-1,seedFile='',layoutDeferred=false;
const bound=[],releaseWatchers=[],staleServers=[],nextPath=socketPath+'.next';
let releaseWatchRetry,releaseWatchStable,releaseWatchDelay=1000,releaseWatchGeneration=0,upgradeReason='';
const myRelease=(()=>{try{return fs.realpathSync(__filename);}catch{return null;}})();
function binding() {
  // An unselected seat (OpenCode home after /new) keeps its pane as '-': no
  // session lookup can match it, so nothing is ever delivered to an old session.
  // Its `round` (this host's selection count) tells one home round of the native from the next:
  // a first input sealed in one round never enters another. It is no part of the seat's identity.
  return {schema:'hearting-session-shell-v1',harness,sid:sid||'-',incarnation,host_pid:host.pid,host_start:host.start,
    native_pid:native?.pid,native_start:native?.start,socket:socketPath,
    broker_pid:Number(process.env.HEARTING_SHELL_BROKER_PID),broker_start:process.env.HEARTING_SHELL_BROKER_START,
    ...(sid?{}:{round:selection})};
}
function identity() {
  const b = binding(); delete b.schema; delete b.socket; delete b.round; return b;
}
const publishDisplay=nativeDisplay.publisher(dir,identity);
function publishNativeDisplay() {
  publishDisplay({...displayValues,upgrade_reason:upgrade?upgradeReason||'checking':null,...(typeof nativeContext?.percent==='number'
    ?{context_percent:nativeContext.percent}:{})});
}
function live() { const row = native && processRow(native.pid); return !!row && row.start === native.start; }
function status() {
  const ready=empty && !keyTail && !paste && (!block.focused||block.waitingForReceipt) && !table && !settings && !fleetView;
  // `busy` a turn runs, `form` a native or shell menu/question is open, `draft` text stands in the
  // composer, `input-unknown` no whole input box shows or the keys go elsewhere (a view or dialog over
  // it), `paste` one is under way, `unsettled` keys are not settled yet, `screen-large` the screen is
  // too large for its input box to be read, `unobserved` the native's rest is not confirmed.
  const hold=ready&&state==='idle'?'':paste?'paste':state==='blocked'?'form':!resting()?'busy'
    :table||settings||fleetView||block.focused&&!block.waitingForReceipt?'form':keyTail?'unsettled':lastHold||'unsettled';
  return {...identity(),epoch,state,empty:ready,hold,...(ready&&unseen?{unseen}:{}),...(hold==='draft'||hold==='input-unknown'?{saw:lastSaw}:{}),alive:live(),expanded,focused:block.focused||!!table||!!settings||!!fleetView,held_bytes:heldBytes,projection_state:relay||sourceError?"unavailable":"current"};
}
// A courier this window turned away (its `status` asked for a delivery and read a hold, or its
// `inject` was refused) is owed one wake once the window is free again: a closed popup, Fleet or
// settings, an erased draft, a turn's end. Nothing else retries in between (12-11: an answer chosen
// while a popup stood waited minutes for the courier's next pass). One reading after the window's
// keys have been quiet for KEY_QUIET_MS decides; it is armed by those events, never polled.
let owed=false,owedTimer;
function owe(){owed=true;armOwed();}
function armOwed(){
  if(!owed||relay||ended)return;
  clearTimeout(owedTimer);
  owedTimer=setTimeout(async()=>{
    owedTimer=undefined;
    if(!owed||relay||ended||succeeding||!running||!sid||currentDelivery)return;
    await refreshReadiness();
    // Still held (a draft, a form, a turn), or still refused the way `inject` refuses it (its
    // `safe()`: bracketed paste off, a delivery or hand-over under way): the next event arms the
    // reading again. A wake now would only meet the same refusal and owe the same wake.
    if(!owed||status().hold!==''||!terminal.modes.bracketedPasteMode||succeeding||currentDelivery)return;
    owed=false;
    // The backend wakes the existing runner only when this session still has a message waiting.
    source('courier-wake');
  },KEY_QUIET_MS);
}
// Why an `inject` is refused, in the order `safe()` reads it: the first condition that held the
// window ('' when none did). Recorded with the waiting message so a refusal is told apart later.
function injectRefusal(req){
  return relay?'relay':ended?'ended':succeeding?'succeeding':!running?'not-running':!exact(req)?'attachment':req.epoch!==epoch?'epoch'
    :state!=='idle'?'state':!empty?'not-empty':paste?'paste':keyTail?'keys':block.focused&&!block.waitingForReceipt?'form'
    :settings?'settings':fleetView?'fleet':currentDelivery?'delivery':!terminal.modes.bracketedPasteMode?'paste-mode':'';
}
function refused(req,word){
  const now=status();
  // A window only a close has to wait for (`unseen`) takes a message now: its refusal owes no wake.
  if(!(now.unseen&&req.op==='retire-keys'))owe();
  return {ok:false,reason:'not-idle-empty',not_started:true,refused:word||injectRefusal(req)||'input-changed',
    hold:now.hold||'unobserved',state:now.state,empty:now.empty};
}
// A projection reply past the 1.5 s limit is still awaited and painted: one
// projection is in flight at a time, so no older reply can follow a newer one.
// Values left unanswered or failed for STALE_MS stop claiming a route state
// (spec rule 12); the next good reply repaints them.
const STALE_MS=10000;let staleTimer,stale=false;
function projectionMissed(){
  sourceError={ok:false,reason:'source-unavailable'};
  if(!staleTimer&&!stale)staleTimer=setTimeout(()=>{staleTimer=undefined;stale=true;queueDisplay();},STALE_MS);
}
function projectionAnswered(data){
  if(!data.ok){projectionMissed();return;}
  clearTimeout(staleTimer);staleTimer=undefined;if(stale){stale=false;projectionKey='';}
}
// One line to the backend or one answer on the control socket stays within 64 KiB, so neither side
// buffers an unbounded line from its peer. A line that carries the native screen (these requests and
// the `screen` answer) gets SCREEN_BYTES instead, the whole frame counted once (session_shell
// MAX_SCREEN_BYTES is the same number): a 300 × 800 window filled to the width is about 440 KB.
// Past it the screen is `screen-large`, its input box not read; a cut screen is never judged.
const SCREEN_BYTES=1024*1024;
// `home`: a courier can read the unselected composer's readiness for first input.
// The backend admits only a claim sealed to that seat's own native process.
function source(op, extra={}, home=false) {
  const SCREEN_OPS=new Set(['readiness','payload']),limit=SCREEN_OPS.has(op)?1024*1024:65536;
  if(op==='action'||op==='answer')return readAction(extra,op);
  if (!backend || backend.exitCode !== null || !sid&&!(home&&SCREEN_OPS.has(op))&&!['display-settings','fleet-settings','allocation-policy','display-bootstrap','display-model','register','unregister'].includes(op)) return Promise.resolve({ok:false,reason:'source-unavailable'});
  return new Promise(resolve => {
    const id=++callID;
    // Startup display replies are finite, asynchronous reads. A busy backend
    // must not discard its eventual language/model result before first input.
    // They never delay native start or keys; backend exit settles all callers.
    const timer=['display-bootstrap','display-model'].includes(op)?null:
      setTimeout(()=>{if(op==='projection'){projectionMissed();return;}calls.delete(id);resolve({ok:false,reason:'source-unavailable'});},1500);
    calls.set(id,{resolve:op==='projection'?data=>{projectionAnswered(data);resolve(data);}:resolve,timer});
    const frame=JSON.stringify({id,op,binding:binding(),...extra})+'\n';
    if(Buffer.byteLength(frame)>limit){calls.delete(id);clearTimeout(timer);
      resolve({ok:false,reason:SCREEN_OPS.has(op)?'screen-large':'source-request-too-large'});return;}
    backend.stdin.write(frame);
  });
}
function nativeSelectionFrame() {
  // Original native VT only: neither concealed paint nor the Hearting panel.
  const lines=Array.from({length:terminal.rows},(_,i)=>
    terminal.buffer.active.getLine(terminal.buffer.active.viewportY+i)?.translateToString(true)||'');
  while(lines.length&&!lines[lines.length-1].trim())lines.pop();
  const blank=terminal.rows-lines.length;
  const prompt=lines.findLastIndex(line=>line.trimStart().startsWith('›'));
  const frame={revision:screenRevision,epoch,lines:[]};
  if(prompt<0)return frame;
  // `invalid` is a standing location menu alone; a screen that is no footer this reader knows goes
  // back with no lines (nothing read, so nothing refused). Its rows are never returned. The menu's own
  // cursor is the composer's mark: on its last option only that row names the menu.
  const option=/^›\s*\d+\.\s/.test(lines[prompt].trimStart());
  const flat=lines.slice(option?prompt:prompt+1).join('').replace(/\s/g,'').toLowerCase();
  const menu=['whereshouldthenewconversationrun','whereshouldtheforkedconversationrun',
    'usecurrentgitworktree','keepusingthecurrentworkingdirectory','createnewgitworktree'];
  if(menu.some(word=>flat.includes(word)))return {...frame,invalid:true};
  const shown=codexFooterRows(lines.slice(prompt+1),blank);
  if(!shown||flat.length>16384)return frame;
  // Codex 0.163 draws a configured status line with no help row under an idle
  // composer. Accept exactly the row pane_ownership._codex_status_only accepts
  // (whole thread-id first, then Context or the repeated unnamed-thread title;
  // a warning or key hint may follow).
  const uuid='[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}';
  const statusOnly=row=>{
    const fields=row.split('·').map(value=>value.trim());
    if(fields.length<2||!new RegExp('^'+uuid+'$').test(fields[0]))return false;
    if(new RegExp('^'+uuid+' · (?:[^·]* · )*Context \\p{Nd}{1,3}% used(?: ·|$)','u').test(row))return true;
    const repeated=fields[1].split(/\s+/).filter(Boolean)[0]||'';
    return repeated===fields[0]||repeated.endsWith('…')&&repeated.length>8
      &&fields[0].startsWith(repeated.slice(0,-1));
  };
  // Pass on the accepted row's layout with every identity-shaped word (whole or
  // clipped thread-id) in place and nothing dropped; any other word becomes "?".
  // Whether ids repeat or conflict is decided once, by the Python reader.
  const evidence=row=>row.replace(/(Context[ \u00a0]\p{Nd}{1,3}%[ \u00a0]used)|[^\s·]+/gu,(word,context)=>
    context||/^(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f][0-9a-f-]{0,35}…)$/.test(word)?word:'?')
    .replace(/\?(?:[^\S·]+\?)+/g,'?');
  if(!shown.help)return statusOnly(shown.status)?{...frame,lines:['›',evidence(shown.status)]}:frame;
  // Only identity-shaped words leave the native viewport. Titles, telemetry
  // and even footer-shaped draft text never travel in this read-only response.
  return {...frame,lines:['›',evidence(shown.status),shown.help]};
}
// The rows under the composer, judged as pane_ownership._codex_footer_rows judges them: Codex 0.177
// wraps a status line wider than its window, at a blank or after a hyphen, over up to three rows with
// one more for the help (while a draft stands: its queue key or notices, nothing, or a fourth status row).
function codexFooterRows(below,blank){
  const line=below.findLastIndex(row=>/^─+$/.test(row.trimEnd()));
  if(below.slice(0,Math.max(line,0)).some(row=>row.trim()))return null;
  const under=below.slice(line+1).map(row=>row.trim()),tail=under.filter(Boolean);
  // A break after a hyphen dropped no blank.
  const joined=rows=>rows.reduce((whole,row)=>whole+(whole.endsWith('-')?'':' ')+row);
  if(!tail.length)return null;
  if(tail.length===1)return {status:tail[0],help:''};
  const key='(?:(?:ctrl|shift|alt)\\+|[⌃⇧⌥⌘^])*(?:[←→↑↓]|f\\d{1,2}|enter|space|tab|esc|pgup|pgdn|home|end|[a-z0-9])';
  const last=tail[tail.length-1];
  const help=last.toLowerCase().replace(/\s/g,'').includes('?forshortcuts')?'? for shortcuts'
    :new RegExp('^'+key+'(?: '+key+')? for agents(?![0-9A-Za-z])').exec(last)?.[0]||'';
  if(help&&tail.length===2)return {status:tail[0],help};
  const first=under.indexOf(tail[0]);
  if(tail.some((row,i)=>under[first+i]!==row)||line<0&&!first)return null;
  if(help||new RegExp('^(?:'+key+' to queue message)?\\s*(?:⚠ \\d+(?: warnings?)? · '+key+'(?: to view)?)?$').test(last))tail.pop();
  else if(!blank&&tail.length===4){
    // The fourth row can also be a hint this reader does not know, under a whole line.
    const fields=joined(tail.slice(0,3)).split('·').map(value=>value.trim()),end=fields[fields.length-1];
    if(tail[2].endsWith('…')||/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(end)&&end!==fields[0])return null;
    return {status:joined(tail),help};
  }else if(blank!==1)return null;
  return tail.length>3?null:{status:joined(tail),help};
}
let checkingNativeSelection=false,nativeSelectionRevision=-1;
function observeNativeSelection() {
  if(harness!=='codex'||!sid||ended||relay||checkingNativeSelection||nativeSelectionRevision===screenRevision)return;
  const frame=nativeSelectionFrame();
  // This is only an observation hint. Python owns the strict footer judgment,
  // native root ownership and repeated, birth-bound snapshot verification.
  const fields=(frame.lines.slice(1).find(line=>line.trim())||'').split('·');
  const ids=[fields[0],fields[fields.length-1]].map(value=>value.trim())
    .filter(value=>/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(value));
  if(!ids.some(id=>id!==sid))return;
  checkingNativeSelection=true;nativeSelectionRevision=frame.revision;
  const selected=selection;
  source('selection').then(data=>{
    if(!data.ok||relay||ended||selected!==selection||frame.revision!==screenRevision||frame.epoch!==epoch
       ||data.native_revision!==screenRevision||data.native_epoch!==epoch||data.selected_sid===sid)return;
    return lifecycle({token,harness,pid:native.pid,start:native.start,
      sid:data.selected_sid,seq:sequence+1,event:'select'});
  }).finally(()=>{
    checkingNativeSelection=false;
    // A screen painted while this check ran was skipped; look at it once now.
    if(nativeSelectionRevision!==screenRevision)observeNativeSelection();
  });
}
function readAction(extra,operation='action',own=false) {
  // A person-requested read or answer may be slow. It must not queue ahead
  // of event-driven values or readiness on the ordinary projection worker.
  // An `own` display read (the route page's raw output) never takes the one
  // action slot, so it cannot hold an answer back.
  if(actionWorker&&!own)return Promise.resolve({ok:false,reason:'action-pending'});
  return new Promise(resolve=>{
    let raw='',settled=false;
    const worker=cp.spawn(process.env.HEARTING_SHELL_PYTHON,
      [path.join(__dirname,'..','session_shell.py'),'backend'],{stdio:['pipe','pipe','ignore']});
    if(!own){actionWorker=worker;queueProjection();}
    const finish=value=>{if(!settled){settled=true;clearTimeout(timer);resolve(value);}};
    // A read that outlives its 12 seconds ends then (a person's answer is left to finish: it holds the one slot). 12-07: the steward
    // popup's work is waited for however long it takes, so its rows are the relation as the work left it (the popup closes meanwhile).
    // (12-08: so is the memo board's save, which tells the stewards after the board is written: no failure is drawn over a done save;
    // 12-10: and its line step, the same)
    // (12-22: so is the settings window's one look at the agent CLIs: each CLI's own check ends by itself, and the window never waits on it)
    const writing=extra.action==='write'&&operation.endsWith('-settings')||operation==='harness-settings'||operation==='steward'||
      operation==='board'&&(extra.step==='save'||extra.step==='line');
    const timer=writing?undefined:setTimeout(()=>{finish({ok:false,reason:'action-unavailable'});if(operation!=='answer')try{worker.kill('SIGKILL');}catch{}},12000);
    worker.on('error',()=>finish({ok:false,reason:'action-unavailable'}));
    worker.stdin.on('error',()=>finish({ok:false,reason:'action-unavailable'}));
    worker.on('close',()=>{if(actionWorker===worker){actionWorker=undefined;queueProjection();checkRelease();}finish({ok:false,reason:'action-unavailable'});});
    worker.stdout.setEncoding('utf8');
    worker.stdout.on('data',bytes=>{
      if(settled)return;
      raw+=bytes;if(Buffer.byteLength(raw)>262144){finish({ok:false,reason:'action-unavailable'});return;}   // (256 KiB: the backlog's list of titles and the memo board's list are up to 200 KiB, a heavier board answering its document, and what the board's line keys add rides on top of that within 240 KiB; every other answer is kept to 60 KiB by the backend)
      if(raw.includes('\n'))try{finish(JSON.parse(raw.split('\n')[0]));}catch{finish({ok:false,reason:'action-unavailable'});}
    });
    worker.stdin.end(JSON.stringify({op:operation,binding:binding(),...extra})+'\n');
  });
}
// The popup's own reader (NOW's list, and the routes popup's route and page). A key in NOW's folded list asks for
// the list again with the row stood on open, and a backend started for each key costs 0.2 s (its modules load
// again); a routes popup's key would otherwise collect Fleet again (4-9 s). So one backend is held while that
// popup stands and asked a line at a time (the backend already answers a line at a time). It ends with the popup
// (closed, another section, the window ended) and when it fails; a read it cannot answer in time, or at all,
// is made the one-shot way as before, and the popup then reads that way for as long as it stands.
// 12-10: the memo board's popup holds one too, for its line edits (`board` operations, waited for however long they take, `Infinity`):
// that backend keeps the last edit's undo while the popup stands, and one ended while it writes is let finish, never killed.
let heldWorker=null,heldNext=0;
// keep: the kind of popup being opened; a backend held for that kind stays.
function heldStop(keep){
  if(keep&&heldWorker&&heldWorker.kind===keep)return;
  const worker=heldWorker;heldWorker=null;if(!worker)return;
  if(worker.pending?.write){worker.pending.resolve(null);worker.pending=null;try{worker.stdin.end();}catch{}return;}
  // A routes read cut at its time says so: the one-shot read would collect the same again and wait as long once more.
  // NOW's (a list in milliseconds) goes the one-shot way.
  if(worker.pending){clearTimeout(worker.pending.timer);worker.pending.resolve(worker.cut&&worker.kind!=='NOW'?{ok:false,reason:'timeout'}:null);worker.pending=null;}
  try{worker.stdin.end();}catch{}
  try{worker.kill('SIGKILL');}catch{}
}
function heldRead(kind,extra,wait){
  return new Promise(resolve=>{
    if(heldWorker&&heldWorker.kind!==kind)heldStop();
    let worker=heldWorker;
    if(!worker){
      try{worker=cp.spawn(process.env.HEARTING_SHELL_PYTHON,[path.join(__dirname,'..','session_shell.py'),'backend'],{stdio:['pipe','pipe','ignore']});}
      catch{resolve(null);return;}
      worker.pending=null;worker.raw='';worker.warm=false;worker.kind=kind;heldWorker=worker;
      const fail=()=>{if(heldWorker===worker)heldStop();else if(worker.pending){clearTimeout(worker.pending.timer);worker.pending.resolve(null);worker.pending=null;}};
      worker.on('error',fail);worker.stdin.on('error',fail);worker.on('close',fail);
      worker.stdout.setEncoding('utf8');
      worker.stdout.on('data',bytes=>{
        worker.raw+=bytes;
        for(let at=worker.raw.indexOf('\n');at>=0;at=worker.raw.indexOf('\n')){
          const line=worker.raw.slice(0,at);worker.raw=worker.raw.slice(at+1);
          const pending=worker.pending;if(!pending)continue;
          let value;try{value=JSON.parse(line);}catch{fail();return;}
          if(value?.id!==pending.id)continue;
          worker.pending=null;worker.warm=true;clearTimeout(pending.timer);pending.resolve(value);
        }
        if(Buffer.byteLength(worker.raw)>65536)fail();
      });
    }
    const id=++heldNext;
    // The first answer waits for the backend to start; the ones after it come in milliseconds.
    const timer=wait===Infinity?undefined:setTimeout(()=>{if(heldWorker===worker){worker.cut=true;heldStop();}},!worker.warm?12000:(wait||4000));
    worker.pending={id,timer,resolve,write:extra.op==='board'};
    try{worker.stdin.write(JSON.stringify({id,op:'popup',binding:binding(),...extra})+'\n');}catch{if(heldWorker===worker)heldStop();}
  });
}
process.on('exit',heldStop);
function emit(value) { process.stdout.write(value); }
function geometry(){return nativeDisplay.layout({cols,rows,expanded,configuration:displayConfiguration});}
// Spec rule 49: the panel opened or folded through the same layout path a window resize takes
// (the native is told its new width by the PTY resize in applyLayout). An open settings editor or
// the panel's edge being dragged keeps an open panel open. A question is answered in the popup
// (11-15), which stands over the window whether the panel is open or folded.
function pinned(){return expanded&&(!!settings||dragging);}
function refold(){
  const next=nativeDisplay.fold({cols,choice:foldChoice,configuration:displayConfiguration,pinned:pinned(),expanded});
  foldChoice=next.choice;
  if(expanded===!next.folded)return;
  expanded=!next.folded;
}
// #1586 review follow-up 3: when what kept the panel open ends, the judgment is the same for all
// three: a width the person set (a drag, or the settings editor applying a new width) counts as
// opening it by hand; otherwise (a question answered, the editor closed) the width is judged once
// again, now.
let wasPinned=false;
function pinLapsed(){const now=pinned(),lapsed=wasPinned&&!now;wasPinned=now;return lapsed;}
// #1586 review follow-up 6: folding by hand closes an open settings editor first (it never
// stands squeezed into the strip with the keys going to it).
function foldByHand(folded){
  if(folded&&settings&&!settings.saving){displayConfiguration=settings.before;settings=undefined;settingsPaste=false;}
  foldChoice={folded};
}
function panelColumns(){return geometry().panelCols;}
// The open panel's width: the projection is laid out for it while the panel is folded, so
// opening paints current values at once.
function openColumns(){return nativeDisplay.layout({cols,rows,expanded:true,configuration:displayConfiguration}).panelCols;}
function nativeColumns(){return geometry().nativeCols;}
function nativeRows(){return nativeDisplay.layout({cols,rows,expanded,configuration:displayConfiguration,panelRows:height()}).nativeRows;}
function panelRow(){return geometry().side?0:rows-height();}
// Spec rule 49 (c): folded, the strip's rows follow the window's rows alone (native-display's foldRows).
function maxHeight(){if(!expanded)return nativeDisplay.foldRows(rows);return geometry().side?rows:Math.min(displayConfiguration.narrow==='compact'?8:displayConfiguration.bottom_rows||14,Math.max(4,rows-6));}
// What is being delivered: it takes the panel's last row, open or folded.
function deliveryNote(){return currentDelivery?` · 전달 중${heldBytes?' · 입력 보존 '+heldBytes+'B':''}`:'';}
// Correction 8 (11-13): the frame the shown state's frame motion began (running sends the arc
// round, a wait breathes), so the motion starts with the state on the same paint.
let motionKind='',motionBegan=0;
function motionSince(shown){
  const kind=shown==='blocked'?'breathe':shown==='working'||shown==='submitting'?'orbit':'';
  if(kind!==motionKind){motionKind=kind;motionBegan=spinFrame();}
  return motionBegan;
}
function panelViewNow(){
  const shown=shownState();
  const model=stale?{...panelModel,stale}:panelModel;
  return panelView.render({width:panelColumns(),height:maxHeight(),side:geometry().side,
    model,native:displayValues,state:shown,sid,harness,frame:spinFrame(),since:motionSince(shown),sections:panelSections,configuration:displayConfiguration,
    routeScroll,focused:block.focused,cwd:process.cwd(),cellWidth,background:panelBackground(),ground:panelGroundColor(),folded:!expanded,resourcesOpen,tab:panelTab,
    brief:()=>block.summary(),sent:()=>block.sent()});
}
// One beat for everything that runs (Fleet's 100 ms spinner frame and its
// one-second blink, render_cells `_blink_phase`): the session's own spinner,
// working route marks, the running stage and the open route count. The beat
// runs only while the painted panel shows one of them; an idle panel paints
// nothing between native frames. A spinner turn swaps only its own cells in
// the cached rows; the blink, a color change, repaints the panel once a second.
// One paint reads the clock once (`paintFrame`, the frame it began at): when a second turned between two of its
// rows, some blinked a frame after the others, or a whole beat later. The beat is armed from that same frame,
// so what turned meanwhile is painted next, all of it together.
let paintFrame=null;
function spinFrame(){return paintFrame??Math.floor(Date.now()/100);}
let viewGroups=[],paintedGroups=new Set(),viewSpins=[],paintedSpins=new Set(),viewAnimated=false,panelAnimated=false;
// Spec rule 47 (d): the moving frame turns on the same beat as the spinner, beside the native area
// and under it alike. Its line cells (the view's: row, column and glyph) are written as the
// scratch VT would write them (`serialize`'s per-cell attributes; each is one cell wide): a whole
// row written for any other reason carries them at the current spinner frame, and the beat sends
// only the cells that changed, a run at a time. The panel rows are kept with those cells at one
// fixed look (`panelKey`), so a rebuild whose rows only differ there rewrites nothing.
let viewMotion=null,paintedMotion=null,viewBlinks=false,panelBlinks=false,panelKey=[],written=[];
// What the terminal shows at each moving cell (`row,column` on the screen).
const motionShown=new Map();
const TOKENS=/\x1b\[[0-9;]*m|[\s\S]/gu;
// The glyph at each cell of a serialized row.
function rowGlyphs(row){
  const out=[];let col=0;
  for(const token of String(row).match(TOKENS)||[]){if(token.startsWith('\x1b['))continue;const w=cellWidth(token);if(w>0){out[col]=token;col+=w;}}
  return out;
}
// The view's moving cells that stand painted where it says (a row the host replaced, such as the
// delivery note's, keeps none), by row in column order, with that motion's paint and next change.
function motionPlan(motion,painted,drop){
  if(!motion||!Array.isArray(motion.cells))return null;
  const rows=new Map(),glyphs=new Map();
  motion.cells.forEach((c,i)=>{
    if(c.row===drop||typeof painted[c.row]!=='string')return;
    if(!glyphs.has(c.row))glyphs.set(c.row,rowGlyphs(painted[c.row]));
    if(glyphs.get(c.row)[c.col]!==c.ch)return;
    if(!rows.has(c.row))rows.set(c.row,[]);rows.get(c.row).push({row:c.row,col:c.col,ch:c.ch,i});
  });
  for(const list of rows.values())list.sort((a,b)=>a.col-b.col);
  return rows.size?{rows,at:motion.at,next:motion.next,frame:null,now:[],spliced:new Map()}:null;
}
// The moving cells' looks at the current spinner frame (once a frame).
function motionNow(){
  const m=paintedMotion,frame=spinFrame();
  if(m.frame!==frame){m.frame=frame;m.now=m.at(frame).map(cellAttr);m.spliced=new Map();}
  return m.now;
}
// A serialized row with its moving cells in the given looks; every other cell keeps its own.
function motionSplice(row,list,look){
  const at=new Map(list.map(c=>[c.col,c]));
  let out='',own='',pending=false,current=null,col=0;
  for(const token of row.match(TOKENS)||[]){
    if(token.startsWith('\x1b[')){own=token;pending=true;continue;}
    const c=at.get(col);
    if(c&&token===c.ch){const attr=look(c);if(current!==attr){out+=`\x1b[${attr}m`;current=attr;}pending=false;}
    else if(pending||current!==null){out+=own||'\x1b[0m';pending=false;current=null;}
    out+=token;col+=cellWidth(token);
  }
  return pending||current!==null?out+(pending?own:'\x1b[0m'):out;
}
function motionRow(y,row){
  const m=paintedMotion,list=m.rows.get(y),now=motionNow(),kept=m.spliced.get(y);
  if(kept&&kept[0]===row)return kept[1];
  const out=motionSplice(row,list,c=>now[c.i]);m.spliced.set(y,[row,out]);return out;
}
// A whole row just written: its moving cells show their current looks.
function motionWrote(y,screen,column){
  const list=paintedMotion?.rows.get(y);if(!list)return;
  const now=motionNow();for(const c of list)motionShown.set(screen+','+(column+c.col),now[c.i]);
}
// The moving cells of a panel row that differ from what the terminal shows, a run at a time.
function motionSpan(y,screen,column){
  const list=paintedMotion?.rows.get(y);if(!list)return '';
  const now=motionNow(),stale=c=>motionShown.get(screen+','+(column+c.col))!==now[c.i];
  let out='';
  for(let k=0;k<list.length;){
    if(!stale(list[k])||covered(screen,column+list[k].col-1)){k++;continue;}
    let run=`\x1b[${screen+1};${column+list[k].col}H`,current=null;
    for(let x=list[k].col;k<list.length&&list[k].col===x&&stale(list[k])&&!covered(screen,column+x-1);k++){
      const c=list[k];x+=Math.max(1,cellWidth(c.ch));if(current!==now[c.i]){run+=`\x1b[${now[c.i]}m`;current=now[c.i];}run+=c.ch;
      motionShown.set(screen+','+(column+c.col),now[c.i]);
    }
    out+=run+'\x1b[0m';
  }
  return out;
}
// A row whose other cells stand as last written: its spinner glyphs and its changed moving cells.
function cellSpan(y,screen,column){return (paintedSpins.has(y)?spinSpan(screen,panelRows[y],column):'')+motionSpan(y,screen,column);}
// The gap beside the panel: the terminal's own background, or the native's own at its edge cell.
// Two cells beside the open panel (the folded strip stands under the native area).
function gapText(){return '\x1b[0m'+' '.repeat(geometry().gap);}
// An inverse edge cell shows its foreground as its background (#1583 review follow-up (다)): the
// gap takes that color, the terminal's own where that foreground is the default.
function gapOf(line,x){
  const cell=line?.getCell(x);if(!cell)return gapText();
  const inverse=!!cell.isInverse();
  if(inverse?cell.isFgDefault():cell.isBgDefault())return gapText();
  const sgr=inverse?succession.color(cell,false).replace(/^38;/,'48;'):succession.color(cell,true);
  return `\x1b[0;${sgr}m${' '.repeat(geometry().gap)}\x1b[0m`;
}
function spun(y,row){
  if(typeof row!=='string')return row;
  let out=row;
  if(paintedSpins.has(y)){const spin=panelView.SPIN;out=out.replace(new RegExp('['+spin+']','g'),spin[spinFrame()%spin.length]);}
  return paintedMotion?.rows.has(y)?motionRow(y,out):out;
}
let beatTimer,beatPhase=-1;
function beating(){return panelAnimated&&activated&&!ended&&!relay&&!succeeding&&!fleetView&&!settings&&panelRows.length>0&&veilTone()===null;}
// The beat wakes at the next moment something painted changes: a spinner's next frame, the
// moving frame's next change (the scanners' next step; a breath's next shade), a blink's phase
// change once a second (spec rule 47 (d)). A blink repaints the panel; the rest swap their own
// cells. Nothing changing, nothing wakes.
function armBeat(){
  if(beatTimer||!beating())return;
  const frame=spinFrame();let next=Infinity;
  if(panelBlinks)next=(Math.floor(frame/10)+1)*10;
  if(paintedSpins.size)next=Math.min(next,frame+1);
  if(paintedMotion)next=Math.min(next,paintedMotion.next(frame));
  if(next!==Infinity)beatTimer=setTimeout(beatTick,Math.max(1,next*100-Date.now()));
}
function beatTick(){
  beatTimer=undefined;if(!beating())return;
  paintFrame=spinFrame();
  try{
    const phase=Math.floor(paintFrame/10)%2;
    if(phase!==beatPhase){beatPhase=phase;if(panelBlinks){rebuildDisplay();armBeat();return;}}
    spinPaint();
    armBeat();
  }finally{paintFrame=null;}
}
// Only the spinner glyphs of a row whose other cells stand as last painted: each written at its
// own cell with the attributes it stands in (the row as the scratch VT wrote it; Unicode 11 widths).
function spinSpan(y,row,column){
  const spin=panelView.SPIN,glyph=spin[spinFrame()%spin.length];
  let out='',sgr='',col=0;
  for(const token of String(row).match(/\x1b\[[0-9;]*m|[\s\S]/gu)||[]){
    if(token.startsWith('\x1b[')){sgr=token;continue;}
    if(spin.includes(token)&&!covered(y,column+col-1))out+=`\x1b[${y+1};${column+col}H${sgr}${glyph}`;
    col+=cellWidth(token);
  }
  return out&&out+'\x1b[0m';
}
// Only the changed cells of the panel rows (the spinner glyphs, the moving frame's cells), with
// the cursor kept where the native left it. A native frame already on its way paints them itself.
// A row whose other cells were not written as they stand now goes whole (the panel part).
function spinPaint(){
  if(frameTimer||!paintedSpins.size&&!paintedMotion||succeeding||veiledFrame!==null||veilTone()!==null)return;
  let text='';const side=geometry().side,wrote=new Set();
  for(const y of paintedMotion?new Set([...paintedSpins,...paintedMotion.rows.keys()]):paintedSpins){
    if(y>=panelRows.length)continue;
    const panel=spun(y,panelRows[y]);
    if(side){
      if(nativeLast[y]===undefined)continue;
      const gap=nativeGap[y]||gapText();
      const line=geometry().left?panel+`\x1b[${panelColumns()+1}G`+gap+nativeLast[y]:nativeLast[y]+`\x1b[${terminal.cols+1}G`+gap+panel;
      if(last[y]===line)continue;
      const column=geometry().left?1:terminal.cols+1+geometry().gap,quiet=last[y]!==undefined&&written[y]===panelKey[y];
      text+=quiet?cellSpan(y,y,column):`\x1b[${y+1};${column}H\x1b[0m`+panel;
      if(!quiet){motionWrote(y,y,column);wrote.add(y);}
      last[y]=line;written[y]=panelKey[y];
    }else{
      const row=rows-height()+y;if(expanded&&y===0&&!panelLines.length&&typeof nativeContext?.percent==='number'&&harness!=='claude')continue;
      if(last[row]===panel)continue;
      const quiet=last[row]!==undefined&&written[row]===panelKey[y];
      text+=quiet?cellSpan(y,row,1):`\x1b[${row+1};1H`+panel;
      if(!quiet){motionWrote(y,row,1);wrote.add(row);}
      last[row]=panel;written[row]=panelKey[y];
    }
  }
  text+=popupOver(wrote,false);
  if(text)emit('\x1b[?2026h\x1b7'+text+'\x1b8\x1b[?2026l');
}
// ---- the popup (11-15): one layer over the scene ----
// The question popup stands while the question editor has the keys (`block.focused`): Ctrl+], a
// press on the panel's QUESTIONS rows or on the folded strip's row of what to do opens it; a new
// question never does. It is laid over the rows the scene writes (the native's own copy and the
// panel) in the same synchronized frame: a row written whole again takes the popup's cells again
// after it, and the cells that turn on their own under it (a spinner, the moving frame) are left
// alone. Closed or moved, the rows it covered are written again from the native's copy as it is
// now. The PTY keeps its size; the frame and its rows are panel-view's `popup`.
let popupLayer=null,popupRect=null,overlayLast=[],overlayBase=null;
// 11-15 (popup design B, E): the other popups: Fleet's own route table, drawn by the backend at the
// popup's width (`popup`, read in its own worker as a person's
// read: it never takes the answer's one action slot), and the messages read whole. `table` is the
// one standing; the question popup stands while the editor has the keys. Both share the frame, the
// keys (←→ the sections, ↑↓ Tab the rows, Enter, PgUp/PgDn, Esc · Ctrl+] · ✕ · a press outside)
// and the rule that nothing opens by itself.
// (11-15: the panel's LAB and SESSIONS sections are gone, the person's word "실험 현황은 다소 섣부른
// 추가같은데. 지금은 일단 빼" and the answer that "세션 현황" meant this session's own progress.)
let table=null,tableAsking=false,tableAgain=false;
// 11-18: the routes popup's first screen. The last table it read for this session (the one: at its width, with its
// route unfolded, as the panel's route values stood), shown at once when the popup is opened again; else the panel's
// own route box laid at the popup's width (`panelView.routesBody`); a reading follows either way and replaces it.
let routePopup=null;
// 11-15 (design 2): the status popup first, as its button stands at the panel's head (the REPO row).
// 11-20 (the person: "메모리 ... 메시지 처럼 팝업이 가능하게"): MEM opens a popup of the same frame and keys as MESSAGES'; 12-22: the same list, its
// newest records read when it opens (`askTable`), the panel's own five standing until they come (`panelView.memoryEntries`).
// 12-08: SHELL opens the same way, its rows the panel's own (`panelView.shellBody`).
// 12-08 (the person: "아냐 패널에 전부 동등한 위치로 뜨게해"): the memo board (BOARD, `<artifact root>/board.md`) is a part as STATUS is.
// 12-27: SAID, what the person said in this window, is the same list as MEM's: its newest read when it opens (`panelView.saidEntries`).
const SECTIONS=['STATUS','BOARD','BACKLOG','NOW','SAID','QUESTIONS','ROUTE','SHELL','SCHEDULED','MESSAGES','MEM'];
// 12-22: DISCUSSION, the record of the discussion with the person, is no section of the ←→ cycle, as RESULTS is none: a press on its box
// opens it. It is read when it opens and again when the record changed (`refreshPopups`).
// 12-24: GOAL is no section of the cycle either: a press on a heading of the work tab opens that goal's document with the work that finished for it.
const POPUP_KIND={ROUTE:'routes',STATUS:'status',BOARD:'board',BACKLOG:'backlog',NOW:'now',SAID:'said',MEM:'memory',DISCUSSION:'discussion',GOAL:'goal'};
// 11-21: the status popup and the backlog popup are one list screen (`status-list.cjs`): the same state, keys and drawing; the backlog has no Fleet lines.
// (12-08: the board's popup is the status popup's frame, its summary lines where STATUS has Fleet's.)
// (12-22: the messages popup too, its entries the panel's own values (`panelView.messagesEntries`), nothing read for it.)
const listed=kind=>kind==='STATUS'||kind==='BACKLOG'||kind==='BOARD'||kind==='MESSAGES'||kind==='MEM'||kind==='SAID';
const headed=kind=>kind==='STATUS'||kind==='BOARD';
// 11-18: the width kind of a table popup: the routes popup stands wider (`panelView.popupWidth`), the others as a table; the question popup is `question`.
const tableKind=name=>name==='ROUTE'?'route':'table';
// 11-15 (design 2): the panel's status button value (Fleet's `session_status.read`: the status document of
// this session's campaign, else the one Fleet's project line picks; null where the project has no
// artifact root, and no button then), read in its own worker so a slow first read holds neither the panel
// nor a key: at the first projection, when this session's route list changes, and at an event of the file
// watch on the paths it names (no timer, no poller); between them the value read last stands. The popup's
// rows are kept the same way (`statusPopup`: read again only at such an event, or at another width).
let statusValue=null,statusAsking=false,statusAgain=false,statusAgainDirty=false,statusKey='',statusDirty=false,statusGeneration=0,
  statusTargets=new Set(),statusPopup=null,lastWatch=[];
// 11-21: the two short lists the panel shows under REPO (the first items and the count of the status document's and of `backlog.md`), read with the
// button's value in that same worker and only when the document changed (`sign`: sent back with the next ask, so an unchanged document is
// neither read nor parsed again). The panel draws from these; the drawing reads no file.
let panelLists={status:null,backlog:null,board:null};
const STATUS_ROUTE=/^[A-Za-z0-9_.-]{1,80}$/;
function statusRoutes(panel=panelModel){return [...new Set((Array.isArray(panel.routes)?panel.routes:[]).map(r=>r&&r.id).filter(id=>typeof id==='string'&&STATUS_ROUTE.test(id)))].slice(0,8);}
// The button's value as the popup's read takes it (so the popup does not read again what the button read).
function statusHeld(){const v=statusValue;
  return v&&typeof v==='object'?{word:String(v.word||''),title:String(v.title||''),has_doc:v.has_doc===true,path:String(v.path||''),slot:String(v.slot||'')}:null;}
// 11-20: the panel draws the button alone (the word, and whether a document stands: dim when none); the document's lists are the popup's.
// The name of the folder this window's status document is in (the backlog's read is asked for it; 12-03: its order is the person's priority, then the newest, whichever folder).
function ownFolder(){const p=statusValue&&typeof statusValue.path==='string'?statusValue.path:'';return p?path.basename(path.dirname(p)):'';}
const BACKLOG_KINDS=['fix','task','note','tbd'];
// 11-26 (scheme A): a backlog item carries its kind, state, area and date as the backend read them (`session_status.panel_backlog_items`), so the
// panel's drawing can take them as they are; a value that is not one the backend sends is left out.
const BACKLOG_STATES=['discuss','ready','waiting'],BACKLOG_DAY=/^\d{4}-\d{2}-\d{2}$/;
function listItems(v,most=3){return (Array.isArray(v?.items)?v.items:[]).filter(i=>i&&typeof i.text==='string').slice(0,most).map(i=>({mark:i.mark==='!'?'!':'',text:i.text,key:typeof i.key==='string'?i.key:'',
  ...(BACKLOG_KINDS.includes(i.kind)?{kind:i.kind}:{}),...(BACKLOG_STATES.includes(i.state)?{state:i.state}:{}),
  ...(typeof i.area==='string'&&i.area.trim()?{area:i.area.trim().slice(0,80)}:{}),...(BACKLOG_DAY.test(String(i.date||''))?{date:i.date}:{})}));}
// 11-22: the backlog's count of each kind (`fix`, `task`, `note`, `tbd`; 11-26 and of each state; 12-02 its topics and all its jobs, `items`), as the document was read; a backend that does not send them has none and the part is drawn as it was.
function listCounts(v){const c=v?.counts;if(!c||typeof c!=='object')return null;const out={};
  for(const name of BACKLOG_KINDS){if(!Number.isInteger(c[name])||c[name]<0)return null;out[name]=c[name];}
  for(const name of BACKLOG_STATES)if(Number.isInteger(c[name])&&c[name]>=0)out[name]=c[name];
  for(const name of ['topics','items','installed'])if(Number.isInteger(c[name])&&c[name]>=0)out[name]=c[name];   // (12-23 `installed`: not in the others)
  return out;}
function listTotal(v,items){return Math.max(items.length,Number.isInteger(v?.total)&&v.total>=0?v.total:0);}
function statusDoc(){
  if(!(statusValue&&typeof statusValue.word==='string'))return null;
  const items=listItems(panelLists.status);
  return {word:statusValue.word,has_doc:statusValue.has_doc===true,items,total:listTotal(panelLists.status,items)};}
// The backlog part stands wherever the status one does (an artifact root): its word dim when the document is not there or cannot be read.
function backlogDoc(){
  if(!(statusValue&&typeof statusValue.word==='string'))return null;
  const source=panelLists.backlog;
  const items=listItems(Array.isArray(source?.topic_rows)?{items:source.topic_rows}:source,5);   // (12-02: the records tab's five)
  return {word:'BACKLOG',has_doc:panelLists.backlog?.has_doc===true,items,total:listTotal(panelLists.backlog,items),more:panelLists.backlog?.more===true,...(listCounts(panelLists.backlog)?{counts:listCounts(panelLists.backlog)}:{})};}
// 12-08: the memo board's part (whether `board.md` stands, its items), wherever the status one stands. 12-09 (sian 1209 §3.7): with its first
// five items (`link`: the item ends in a link) and whether it runs over (`over`), as the backend read them.
function boardDoc(){
  if(!(statusValue&&typeof statusValue.word==='string'))return null;
  const b=panelLists.board,items=(Array.isArray(b?.items)?b.items:[]).filter(i=>i&&typeof i.text==='string').slice(0,5)
    .map(i=>({text:i.text,key:typeof i.key==='string'?i.key:'',...(i.link===true?{link:true}:{})}));
  return {word:'BOARD',has_doc:b?.has_doc===true,items,total:Number.isInteger(b?.total)&&b.total>=0?b.total:0,...(b?.over===true?{over:true}:{})};}
function askStatus(dirty=false,routes=statusRoutes()){
  if(statusAsking){statusAgain=true;statusAgainDirty=statusAgainDirty||dirty;return;}
  statusAsking=true;statusAgain=false;statusAgainDirty=false;
  const selected=selection;
  const have={};for(const name of ['status','backlog','board'])if(typeof panelLists[name]?.sign==='string')have[name]=panelLists[name].sign;
  readAction({cwd:process.cwd(),routes,have},'status',true).then(result=>{
    if(selected!==selection)return;
    // A read that failed or ran out its time is asked again at the next projection event (the key it stood for is
    // forgotten), never by a timer; one asks at a time, so a failure that goes on stacks no worker.
    if(!result?.ok){statusKey='';return;}
    const value=result.status&&typeof result.status==='object'?result.status:null;
    const changed=JSON.stringify(value)!==JSON.stringify(statusValue);
    statusValue=value;
    // (a list the answer says is the same document stays as it is; no artifact root: no lists)
    if(!value)panelLists={status:null,backlog:null,board:null};
    else for(const name of ['status','backlog','board']){const got=result.lists&&typeof result.lists==='object'?result.lists[name]:null;if(got&&typeof got==='object'&&got.same!==true)panelLists[name]=got;}
    statusTargets=new Set((Array.isArray(value?.watch)?value.watch:[]).filter(t=>typeof t==='string'&&path.isAbsolute(t)).slice(0,11));
    if(changed||dirty)statusGeneration++;
    if(observeFiles([...lastWatch,...statusTargets]))queueProjection();
    panelModel={...panelModel,status_doc:statusDoc(),backlog_doc:backlogDoc(),board_doc:boardDoc()};
    if(listed(table?.kind)&&table.kind!=='MEM'&&table.kind!=='SAID'&&(changed||dirty))askTable();
    queueDisplay();
  }).finally(()=>{statusAsking=false;if(statusAgain)askStatus(statusAgainDirty);});
}
// At a projection: the value is read again when this session's route list changed or a watch event came on its paths.
function observeStatus(panel){
  const key=JSON.stringify([process.cwd(),statusRoutes(panel)]);
  if(key!==statusKey||statusDirty){const dirty=statusDirty;statusKey=key;statusDirty=false;askStatus(dirty,statusRoutes(panel));}
}
function popupShown(){return (block.focused||!!table||!!settings)&&activated&&!relay&&!ended&&!fleetView&&!succeeding;}
// The sections with something in them, in the panel's order (the one standing always).
function sections(){
  const m=panelModel,list=v=>Array.isArray(v)&&v.length>0;
  const has={STATUS:!!statusDoc(),BOARD:!!boardDoc(),BACKLOG:!!backlogDoc(),NOW:!!m.now,SAID:!!m.said,QUESTIONS:!!block.summary()||!!m.wait||!!m.wait_guide,ROUTE:list(m.routes)||!!m.route_label,
    SHELL:list(m.shells),SCHEDULED:list(m.scheduled),MESSAGES:list(m.messages)||list((m.requests||[]).filter(q=>q?.topic!==true))||list(m.discussions)||!!m.requests_past,MEM:list(m.memory_items)};
  const current=table?table.kind:'QUESTIONS';
  return SECTIONS.filter(name=>has[name]||name===current);
}
function label(name,fallback){return panelModel.labels?.[name]||fallback;}
// 12-18: the finished results the panel holds (past the counted current routes), newest first --
// the rows the ROUTE box folds into its `+N` button and the RESULTS popup lists whole.
function finishedResults(panel=panelModel){
  const routes=Array.isArray(panel.routes)?panel.routes:[];
  const counted=routes.slice(0,Math.max(0,panel.route_count??routes.length));
  return routes.slice(counted.length)
    .filter(r=>r&&typeof r==='object'&&r.state==='done'&&r.outcome&&typeof r.id==='string'&&r.id)
    .sort((a,b)=>((b.result_at||0)-(a.result_at||0)));
}
// 12-18: close finished results by id (the panel row's ✕, a popup row's ✕, `x`/`a` there): they
// leave the panel at once and are written to the closed-results record through the backend; the
// next projection reads the record, and the reload after the write settles it for good.
function resultsDismiss(ids){
  const wanted=new Set((Array.isArray(ids)?ids:[ids]).filter(id=>typeof id==='string'&&id));
  if(!wanted.size)return;
  const closing=finishedResults().filter(r=>wanted.has(r.id));
  if(!closing.length)return;
  panelModel={...panelModel,routes:(panelModel.routes||[]).filter(r=>!(r&&wanted.has(r.id)))};
  if(table&&table.kind==='RESULTS'){
    const left=finishedResults().length;
    if(Number.isInteger(table.sel))table.sel=Math.max(0,Math.min(table.sel,Math.max(0,left-1)));
  }
  queueDisplay();
  source('dismiss-results',{results:closing.map(r=>({id:r.id,result_at:Number.isFinite(r.result_at)?r.result_at:null,passed:r.passed===true||r.outcome_key==='lvl_g'}))})
    .then(()=>queueProjection());
}
function resultsCloseSel(t){
  const ids=t.resultIds||finishedResults().map(r=>r.id),id=ids[Math.max(0,Math.min(t.sel||0,ids.length-1))];
  if(id)resultsDismiss([id]);
}
function resultsCloseAll(t){resultsDismiss(finishedResults().map(r=>r.id));}
function resultsMove(t,delta){
  const ids=t.resultIds||finishedResults().map(r=>r.id);
  if(!ids.length)return;
  t.sel=Math.max(0,Math.min(ids.length-1,(Number.isInteger(t.sel)?t.sel:0)+delta));
  const space=Math.max(1,t.space||8);
  if(t.sel<t.scroll)t.scroll=t.sel;
  else if(t.sel>=t.scroll+space)t.scroll=t.sel-space+1;
  queueDisplay();
}
// The RESULTS popup's rows: `resultsBody`'s, the row stood on tinted, each row's ✕ its press.
function resultsRows(t,inner){
  const rows=panelView.resultsBody({model:panelModel,columns:inner,cellWidth,configuration:displayConfiguration});
  t.resultIds=Array.isArray(rows.ids)?rows.ids:[];
  if(!Number.isInteger(t.sel)||t.sel<0||t.sel>=t.resultIds.length)t.sel=0;
  t.hits=[];
  rows.forEach((row,i)=>{
    if(i===t.sel)row.forEach(p=>{p.tint=true;});
    let at=0;
    for(const p of row){const w=cellWidth(String(p.text));
      if((p.role==='button'||String(p.text).trim()==='[✕]')&&String(p.text).includes('✕')&&t.resultIds[i])
        t.hits.push({row:i,left:at,right:at+w-1,action:['dismiss-result',t.resultIds[i]]});
      at+=w;}
  });
  return rows;
}
// The popup's own words: its keys, for this kind (the panel fold key says which way it goes).
function tableGuide(kind){
  const own=kind==='ROUTE'?label(table?.page?table.basis?'popup_basis':'popup_route_page':'popup_route','↑↓ route · Enter open')
    :kind==='NOW'?label(table?.page?'popup_now_page':'popup_now',table?.page?'Enter back to the list':'↑↓ · Enter read that part')
    // 11-21: the status popup with a list screen names its keys; one without (a hand-written page, none) keeps the keys it had.
    // (the document read whole has the keys every popup has: its Esc goes back to the list, and Enter does too)
    // 11-26: the backlog's board names its own keys too (`k/a/d` group, `t` state, `/` find, Home/End); 11-29 adds `o` (topic).
    :kind==='BACKLOG'&&table?.board&&table.screen!=='full'?label('popup_backlog','↑↓ · Enter open · k/a/d/o group · t state · / find · Home/End')
    :listed(kind)&&table?.listing&&table.screen!=='full'?label('popup_status','↑↓ · Enter open')
    // (12-22: a topic with rounds has folds; a record without any keeps the keys every popup has)
    :kind==='DISCUSSION'&&(table?.hits||[]).length?label('popup_discussion','Enter open or close every ▸'):'';
  if(kind==='RESULTS')return [label('popup_results_keys','↑↓ move · Enter/x close · a close all')];
  if(kind==='STEWARD')return [label('popup_steward','↑↓ · Space/Enter check or press · Esc close')];
  // (12-09: on its list screen the board names ↑↓ and Enter as the status list does; a file an item links to has the keys every popup has.
  // 12-10: its line keys `a` `c` `x` with `e` and `q`, and while its input line stands that line's keys alone)
  if(kind==='BOARD'&&table?.line)return [label('popup_board_line','Enter put in · Esc stop · ←→ between letters · up to 60 cells')];
  if(kind==='BOARD')return [...(table?.screen==='link'?[]:[...(statusListing(table)?[label('popup_status','↑↓ · Enter open')]:[]),label('popup_board','a add · c change · x done · e whole board · q questions')]),
    label('popup_keys','←→ section · PgUp/PgDn').replace('{panel}',label(expanded?'popup_fold':'popup_unfold',expanded?'p fold panel':'p open panel'))];
  const fold=label(expanded?'popup_fold':'popup_unfold',expanded?'p fold panel':'p open panel');
  return [own,basisOffered(table)?basisWords():'',label('popup_keys','←→ section · PgUp/PgDn').replace('{panel}',fold)].filter(Boolean);
}
// A route's page offers its work basis on the key line (`e`, or a press on those words), so the page itself stays as the
// backend sends it, and nothing of the basis is read until then.
function basisOffered(t){return !!t&&t.kind==='ROUTE'&&!!t.page&&!t.basis&&!!t.open;}
function basisWords(){return label('popup_basis_open','e work basis');}
// Where those words stand among the key rows, as one press target.
function basisHit(t,guide,top,left){
  if(!basisOffered(t))return [];
  const words=basisWords();
  for(let i=0;i<guide.length;i++){
    const text=guide[i].map(part=>part.text).join(''),at=text.indexOf(words);
    if(at<0)continue;
    const from=left+cellWidth(text.slice(0,at));
    return [{row:top+i,left:from,right:from+cellWidth(words)-1,action:['basis',t.open]}];
  }
  return [];
}
// Key words packed into rows of `inner` cells, broken only between their ` · ` pieces (the one
// rule of every popup's key line, `panelView.keyRows`); short of `rows` the closing key stays.
// (12-10: the memo board's `a` `c` `x` are the last to go, `keep`)
function wrapGuide(lines,inner,rows,keep=null){
  return panelView.keyRows(lines.flatMap(line=>String(line).split(' · ')),inner,{rows,cellWidth,keep});
}
// A table popup's title: the section's own head (`4 ROUTE ⠏2 ✕1`).
function tableTitle(kind){
  const dim=v=>({text:v,dim:true}),m=panelModel;
  if(kind==='ROUTE'){const r=/^route (\d+)(.*)$/.exec(String(m.route_label||'').trim()),head=r?[{text:r[1]},dim(' ROUTE'+r[2])]:[dim('ROUTE')];
    // A first screen that is not this reading's says so at the end of the title, which stands whatever the scroll.
    return table?.kind==='ROUTE'&&table.loaded&&table.stale?[...head,dim(' · '+staleWords(table.stale))]:head;}
  // `STATUS <campaign> · <age>` (the word as the button's, dim; `STATUS` alone without a document).
  if(listed(kind)){const word=kind,whole=String(table?.title||(kind==='STATUS'?statusValue?.title:'')||word);
    return whole.startsWith(word)&&whole.length>word.length?[dim(word),{text:whole.slice(word.length)}]:[dim(whole)];}
  // `NOW · <counts>` for the list; `NOW · <time> <kind>` for the part being read.
  if(kind==='NOW'){const v=table?.page?table.read:table?.list,more=String(v?.title||'');return more?[dim('NOW · '),{text:more}]:[dim('NOW')];}
  if(kind==='RESULTS')return [dim(label('popup_results','Finished results'))];
  if(kind==='SHELL'||kind==='SCHEDULED'||kind==='DISCUSSION')return [dim(kind)];
  if(kind==='GOAL'&&table?.open==='still')return [dim('GOAL '),{text:label('goal_folded','Stalled goals {n}').replace('{n}',String(panelView.goalsBody({model:panelModel}).length))}];
  if(kind==='GOAL'){const goal=goalNamed(table?.open);return [dim('GOAL '),{text:String(goal?.end||'')}];}
  if(kind==='STEWARD')return [dim(label('steward_title','Supervision')+' '),{text:String(m.tag||'')}];
  return [dim('MESSAGES')];
}
// The goal a heading's press names, as the panel holds it.
function goalNamed(id){const g=panelModel.goals||{};return [g.mine,g.still].flatMap(list=>Array.isArray(list)?list:[]).find(x=>x&&x.id===id);}
// `as read at 14:05 · reading again` (the words are the panel's; no time known: what follows the ` · `).
function staleWords(stale){
  const failed=stale.failed===true,words=label(failed?'popup_shown_failed':'popup_shown_at',failed?'as read at {time} · could not read again':'as read at {time} · reading again');
  const at=Number(stale.at);
  if(!(at>0)){const cut=words.indexOf(' · ');return cut>=0?words.slice(cut+3):words.replace('{time}','').trim();}
  const d=new Date(at*1000),two=n=>String(n).padStart(2,'0'),today=new Date();
  // A reading of another day says the day (`11-17 18:30`); today's is the time alone.
  const day=d.toDateString()===today.toDateString()?'':two(d.getMonth()+1)+'-'+two(d.getDate())+' ';
  return words.replace('{time}',day+two(d.getHours())+':'+two(d.getMinutes()));
}
function tableRows(inner){
  const t=table;
  if(t.kind==='RESULTS')return resultsRows(t,inner);
  if(t.kind==='MESSAGES'){t.listing=messagesListing(t,inner);return [...listRows(t,t.listing,inner),...actionLines];}
  if(t.kind==='MEM'){t.listing=memoryListing(t,inner);return listRows(t,t.listing,inner);}
  if(t.kind==='SAID'){t.listing=saidListing(t,inner);return listRows(t,t.listing,inner);}
  if(t.kind==='SHELL')return panelView.shellBody({model:panelModel,columns:inner,cellWidth});
  if(t.kind==='SCHEDULED')return panelView.scheduledBody({model:panelModel,columns:inner,cellWidth});
  if(t.kind==='NOW')return nowRows(t);
  if(t.kind==='STEWARD')return stewardRows(t,inner);
  // 12-29: the still goals the panel had one row for, from the values it holds; a press on one opens it.
  if(t.kind==='GOAL'&&t.open==='still'){
    const goals=panelView.goalsBody({model:panelModel,columns:inner,cellWidth});
    t.hits=goals.map((goal,row)=>({row,left:0,right:inner-1,action:['goal',goal.id]}));
    return goals.map(goal=>goal.parts);
  }
  if(!t.loaded)return [[{text:t.error?label('popup_unread','could not read'):'⠏',dim:true}]];
  // 12-30: who else worked on this goal, from the panel's own values, over what was read of it.
  if(t.kind==='GOAL'){const worked=panelView.goalWorked({goal:goalNamed(t.open),model:panelModel,columns:inner,cellWidth});return worked?[worked,...t.rows]:t.rows;}
  if(listed(t.kind))t.hits=[];
  // 12-09: the file a board item links to (`boardLink`), until it comes a spinner; not opened, the words why and the link.
  if(t.kind==='BOARD'&&t.screen==='link')return t.linkRows||[[{text:t.linkError||'⠏',dim:true}]];
  // 11-26: the backlog's board makes its entries from its rows by its own state (grouping, state shown, what is found) at this width.
  if(t.board&&t.screen==='list')t.listing=boardEntries(t,inner);
  if(statusListing(t)){
    // 11-21: the list screen, laid out by the popup's own state. A line chosen that the document no longer has (read again,
    // or its group closed) falls to the first one, at the top.
    // (12-09: the memo board's list stands under its summary lines, not a line to choose; 12-10: its input line in its place while one
    // stands, `boardLined`, and what its last edit came to on the popup's top row, `popupNow`)
    const entries=t.kind==='BOARD'?[...(Array.isArray(t.head)&&t.head.length?[{rows:t.head}]:[]),...(t.line?boardLined(t,inner):t.listing)]:t.listing;
    const shown=listRows(t,entries,inner);
    if(t.line)t.lineAt=shown.findIndex(row=>row.some(part=>part.boardLine));
    return shown;
  }
  // The document read whole of a page that has a list screen: its own answer (`part: 'doc'`), Fleet's lines above it.
  // (12-10: with no board, `a`'s input line under the board's rows)
  if(t.kind==='BOARD'&&t.line){t.lineAt=t.rows.length;return [...t.rows,boardLineRow(t,inner)];}
  if(listed(t.kind)&&t.listing){
    if(!Array.isArray(t.doc))return [[{text:t.docError?label('popup_unread','could not read'):'⠏',dim:true}]];
    return [...(t.head||[]),...t.doc];
  }
  return t.rows;
}
// A list screen's rows for the popup's own state, its view and presses kept beside them.
function listRows(t,entries,inner){
  const view=statusList.layout(entries,t,{width:inner,measure:cellWidth});
  if(view.fellBack&&t.sel!==view.sel){t.sel=view.sel;t.scroll=0;}
  t.listView=view;t.hits=statusList.hits(view);
  return view.rows;
}
// 12-22: the messages popup's list as the panel's values are now, the opened ones with their rows.
function messagesListing(t,inner=Math.max(1,t.width-4)){return panelView.messagesEntries({model:panelModel,columns:inner,cellWidth,open:t.items,configuration:displayConfiguration,past:pastList(t)});}
// 12-22: the messages popup's past ones: what closed in the last seven days and does not stand in its list above any more. Read only as the
// person gets there, a small answer each, one at a time, by the popup's own held backend: how many there are when the popup opens (and once more
// when the panel says that changed, `requests_past`), the lines once unfolded (`PAST_ROWS` at a time), one's content once it is opened. A
// drawing and a projection read nothing. `t.past`: `items` as read (null before), the lines and contents by id (null: could not be read),
// `most` lines shown, `next` the first one `+N more` brings; `unread`: the last read did not come, and the next press asks again.
const PAST_ROWS=30;
function pastList(t){
  const p=t.past,of=v=>Array.isArray(v)?v:[];if(!p||!panelModel.requests_past)return null;
  const above=new Set([...of(panelModel.requests),...of(panelModel.discussions)].flatMap(r=>r?[r.id,r.discussion]:[]));
  const items=p.items&&p.items.filter(i=>!above.has(i.id)&&p.rows[i.id]!==null);
  return items&&!items.length?null:{...p,items,open:t.fold.has('past')};
}
function askPast(t){
  const sign=panelModel.requests_past||'',p=t.past=t.past||{items:null,rows:{},whole:{},most:PAST_ROWS,next:0,sign:'',asking:false,unread:false};
  if(!sign||p.asking||p.unread)return;
  const columns=Math.max(20,Math.min(200,panelView.popupWidth(cols,'table')-4)),selected=selection,list=pastList(t),shown=list?.open?(list.items||[]).slice(0,p.most):[];
  const lines=shown.filter(i=>p.rows[i.id]===undefined).slice(0,PAST_ROWS);
  // (a body's drawn tables are of one width: at another it is read again)
  const opened=shown.find(i=>t.items.has('i:past:'+i.id)&&(p.whole[i.id]===undefined||p.whole[i.id]?.body_parts&&p.whole[i.id].columns!==columns));
  const [part,asked]=p.sign!==sign?['count',[]]:lines.length?['rows',lines]:opened?['detail',[opened]]:['',[]];
  if(!part)return;
  p.asking=true;
  heldRead('MESSAGES',{kind:'past',part,columns,...(asked.length?{ids:asked.map(i=>i.of||i.id)}:{})},12000).then(result=>{
    p.asking=false;
    if(table!==t)return;
    // (another session, or this one selected again: what was read is not carried over)
    if(selected!==selection){t.past=null;askPast(t);queueDisplay();return;}
    if(part==='count'){
      p.sign=sign;
      if(result?.ok&&Array.isArray(result.items)){
        const was=new Map((p.items||[]).map(i=>[i.id,i.at]));p.items=result.items;
        for(const i of p.items)if(was.get(i.id)!==i.at){delete p.rows[i.id];delete p.whole[i.id];}
      }else if(!p.items){p.sign='';p.unread=true;}
    }else if(part==='rows'){
      if(result?.ok&&Array.isArray(result.rows))for(const i of asked)p.rows[i.id]=result.rows.find(r=>r.id===i.id)||null;
      else p.unread=true;
    }else p.whole[opened.id]=result?.ok&&result.item?{...result.item,columns}:null;
    pastSettle(t);askPast(t);queueDisplay();
  });
}
// Where the choice stands once lines came: the first one `+N more` brought; under the head just unfolded, as many lines as the popup has room for.
function pastSettle(t){
  const p=t.past,next=p.next&&pastList(t)?.items?.[p.next];
  if(next&&p.rows[next.id]&&t.sel==='a:past'){t.sel='i:past:'+next.id;p.next=0;t.reveal=true;}
  if(t.sel==='h:past'&&t.fold.has('past')){t.listing=messagesListing(t);t.scroll=statusList.layout(t.listing,t).at;t.reveal=true;}
}
// After a press on one of its lines: the head unfolded or folded, `+N more`, one opened or closed.
function pastPress(t,key){
  const p=t.past;if(!p||!/^[hia]:past(:|$)/.test(key))return;
  p.unread=false;
  if(key==='a:past'&&!p.next){p.next=p.most;p.most+=PAST_ROWS;}
  const id=key.slice(7);if(p.whole[id]===null&&!t.items.has(key))delete p.whole[id];
  pastSettle(t);askPast(t);
}
// 12-22: the MEM popup's list: the records read for it, or the panel's five while there are none. (Made again only when what it is made of
// changed, as the board's entries: a drawing does not lay ninety records out again.)
function memoryListing(t,inner=Math.max(1,t.width-4)){
  const key=JSON.stringify([inner,t.error===true,[...t.items],new Date().toDateString()]),made=t.memoryMade;
  if(made&&made.model===panelModel&&made.records===t.records&&made.key===key)return made.entries;
  const entries=panelView.memoryEntries({model:panelModel,records:t.records||null,failed:t.error===true,columns:inner,cellWidth,open:t.items});
  t.memoryMade={model:panelModel,records:t.records,key,entries};return entries;
}
// 12-27: the SAID popup's list, and its answer: it opens on the newest words, whole.
function saidListing(t,inner=Math.max(1,t.width-4)){
  return panelView.saidEntries({model:panelModel,records:t.records||null,failed:t.error===true,columns:inner,cellWidth,open:t.items});
}
function saidAnswer(t,result){
  const first=!t.records;t.records=Array.isArray(result.records)?result.records:[];
  t.title='SAID · '+label('said_title','what you said here {count}').replace('{count}',t.records.length+(result.more===true?'+':''));
  if(first&&t.records.length){t.sel='i:said:'+t.records[0].id;t.items.add(t.sel);}
  t.listing=saidListing(t);
}
// Its answer: the first one brings the record it was opened on into view, a later one leaves the row being read where it stands.
function memoryAnswer(t,result){
  const at=()=>statusList.layout(memoryListing(t),t).at,first=!t.records,before=at();
  t.records=Array.isArray(result.records)?result.records:[];t.listing=memoryListing(t);
  if(first&&t.items.size)t.reveal=true;else if(t.scroll)t.scroll=Math.max(0,t.scroll+at()-before);
}
// Where the messages popup opens: a request pressed (`request:<id>`) stands chosen and open, a discussion (12-16, `discussion:<id>`) chosen at the
// top; else the first request, its group's name on the first row, the discussions' long texts above it (none: the top).
function messagesOpen(t,open){
  t.screen='list';t.listing=messagesListing(t);
  const has=key=>t.listing.some(e=>e.key===key),asked=open.startsWith('request:')?'i:'+open.slice(8):open?'h:'+open:'';
  if(has(asked)){
    t.sel=asked;
    if(asked.startsWith('i:'))t.items.add(asked);else t.scroll=statusList.layout(t.listing,t).at;
    return;
  }
  const first=t.listing.find(e=>/^i:(?!m:)/.test(e.key||''));
  t.sel=(first||t.listing.find(e=>e.key)||{}).key||'';
  if(first)t.scroll=Math.max(0,statusList.layout(t.listing,t).at-1);
}
// The status popup is on its list screen (a generated campaign page; the document read whole is `full document`).
function statusListing(t){return !!t&&listed(t.kind)&&!!t.listing&&t.screen==='list';}
// The backlog board's entries (`backlog-board.cjs`) at `inner` cells (the popup's inside; before the first drawing, its width's). The same board,
// grouping, state shown, what is found and width give the entries made last (a drawing does not lay a long backlog out again).
function boardEntries(t,inner){
  const width=Number.isInteger(inner)?inner:Math.max(0,t.width-4),bs=t.boardState,key=JSON.stringify([bs.axis,bs.filter,bs.find,width]);
  if(t.boardMade&&t.boardMade.board===t.board&&t.boardMade.key===key)return t.boardMade.entries;
  const entries=backlogBoard.entries(t.board,bs,{width,measure:cellWidth});t.boardMade={board:t.board,key,entries};return entries;}
// The board is open on its list and takes its own keys.
function boardOn(t){return !!t&&t.kind==='BACKLOG'&&!!t.board&&t.screen==='list';}
// After a key changed the board's state: its entries again at once (a key that follows in the same read moves over the new view), then a drawing.
function boardChanged(t){t.listing=boardEntries(t);queueDisplay();}
// 12-10 (sian SIAN-PANEL-BOARD-SKIM-1209 §3.6 · §4.3, part 3; the person: "그리고 편집도 여전히 좀 번거롭고 말이야"): the memo board's line keys.
// On its list `a` stands an input line right under the chosen item (a part's head or `+N more`: at that part's end; nothing chosen, no
// board: at the first part's end), `c` turns the chosen item's row into one filled with its words as written (the end it keeps drawn
// dim after them), `x` takes the item out and `u` undoes the last of the three while the popup stands. Enter (and `x`, `u`) is one
// write of the backend's `line` step, the command's own line edits: the list is read again after it, the line it wrote chosen, and
// what came of it said on the popup's top row (`boardNote`, fixed there: `popupNow`); a line changed meanwhile is written nothing over
// and the input line keeps its words (a `c` then goes in as a new line). While the input line stands every key is its own
// (`board-line.cjs`), only Esc and `✕` leave it, and the terminal's cursor stands at its caret (`popupNow`).
function boardMeasurer(){return boardLine.measurer(boardMeasure,ch=>cellWidth(ch));}
// While the board's input line stands the popup takes a paste whole, as the question popup does: the paste mode is on whatever the native set
// (`render`), and the native's own comes back when the line closes.
function boardTyping(){return !!table&&table.kind==='BOARD'&&!!table.line;}
function boardLineRow(t,inner){
  const S=panelModel.styles||{};
  return boardLine.row(t.line,{inner,measure:text=>cellWidth(String(text)),m:boardMeasurer(),styles:{text:S.loc_repo||{},warn:S.lvl_y||{}},
    said:(n,limit)=>label('board_cells','{n}/{limit} cells').replace('{n}',String(n)).replace('{limit}',String(limit))});}
// The list with the input line in its place: `c` in place of its item's row, `a` right under its item, else at its part's end (after
// `+N more ▸`), else at the first part's end. An item read away meanwhile leaves the line at its part's end, its words kept.
function boardLined(t,inner){
  const line=t.line,list=t.listing.slice(),row=boardLineRow(t,inner),group=key=>/^[iha]:/.test(String(key||''))?String(key).split(':')[1]:null;
  const at=line.anchor?list.findIndex(e=>e.key===line.anchor.key):-1;
  if(at>=0&&line.op==='change'){list[at]={rows:[row],key:list[at].key};return list;}
  if(at>=0){list.splice(at+1,0,{rows:[row]});return list;}
  const part=line.part?line.part.id:(list.map(e=>group(e.key)).find(Boolean)||'');
  let end=-1;list.forEach((e,i)=>{if(group(e.key)===part)end=i;});
  list.splice(end>=0?end+1:list.length,0,{rows:[row]});
  return list;}
// The chosen line of the board's list `{key, entry, group}`, else null (nothing can be chosen, or the list is not on screen).
function boardChosen(t){
  if(!statusListing(t))return null;
  const key=statusList.layout(t.listing,t).sel,entry=t.listing.find(e=>e.key===key);
  return entry&&/^[iha]:/.test(key)?{key,entry,group:key.split(':')[1]}:null;}
// What points the backend at an item: its key and its detail lines' digest (the list carries no line itself: the backend checks both on the
// board it reads right before it writes).
function boardAnchor(entry){return {key:entry.key,check:typeof entry.check==='string'?entry.check:''};}
// One `line` step through the popup's own held backend (it keeps the last edit's undo), waited for however long it takes; `done` takes
// its answer. A write's answer says what came of it over the list, which is read again.
function boardAsk(t,line,done){
  t.lineBusy=true;queueDisplay();
  const selected=selection;
  heldRead('BOARD',{op:'board',cwd:process.cwd(),step:'line',line},Infinity).then(answer=>{
    t.lineBusy=false;
    if(selected!==selection||table!==t)return;
    if(line.op!=='open'||!answer?.ok)boardNote=typeof answer?.note==='string'&&answer.note?answer.note:label('board_failed','not saved').replace(/ · .*$/,'');
    done(answer||{});
    if(line.op!=='open'||answer?.reason==='changed')askTable();
    queueDisplay();
  });}
function boardOpen(t,op){
  if(t.line||t.lineBusy||!t.loaded||t.screen==='link'||t.screen==='full')return;
  const chosen=boardChosen(t),item=!!chosen&&chosen.key.startsWith('i:');
  if(op!=='change'){t.line=boardLine.open('add',{anchor:item?boardAnchor(chosen.entry):null,part:chosen?{id:chosen.group}:null});t.lineReveal=true;queueDisplay();return;}
  if(!item)return;      // (`c` only on an item: a part's head, `+N more`, the summary and the line over the board write nothing)
  // (its words as written are asked for when it opens; a line changed since, or one holding bytes that are not UTF-8, says so instead)
  // (what is typed before it comes goes into the line once it opens: `opening`)
  const anchor=boardAnchor(chosen.entry);
  t.opening='';
  boardAsk(t,{op:'open',anchor},answer=>{
    const typed=t.opening;t.opening=null;
    if(!answer.ok||t.line||typed===null)return;
    t.line=boardLine.open('change',{words:String(answer.words||''),end:answer.end||null,link:answer.link===true,anchor,part:{id:chosen.group}});
    if(typed)boardLine.type(t.line,typed,boardMeasurer());
    t.lineReveal=true;});}
function boardEnter(t){
  const line=t.line,words=boardLine.ready(line);
  if(t.lineBusy)return;
  if(!words){t.line=null;queueDisplay();return;}      // (no words, or `c`'s words as they were filled: nothing written, the line closes)
  boardAsk(t,line.op==='change'?{op:'change',anchor:line.anchor,text:words}:{op:'add',anchor:line.anchor,part:line.part,text:words},answer=>{
    if(answer.ok){if(t.line===line)t.line=null;if(answer.key)t.wantSel=answer.key;}
    // (a line changed meanwhile: its words stay and go in as a new line at its part's end on the next Enter; nothing is written over)
    else if(answer.reason==='changed'&&line.op==='change'&&t.line===line)Object.assign(line,{op:'add',anchor:null,end:null,link:false});});}
function boardDrop(t){
  const chosen=boardChosen(t);
  if(t.line||t.lineBusy||!chosen||!chosen.key.startsWith('i:'))return;
  // (the item after it is chosen once it is gone, else the one before it)
  const marks=(t.listView?.marks||[]).filter(m=>m.key.startsWith('i:')),at=marks.findIndex(m=>m.key===chosen.key);
  const near=(marks[at+1]||marks[at-1]||{}).key||'';
  boardAsk(t,{op:'drop',anchor:boardAnchor(chosen.entry)},answer=>{if(answer.ok&&near)t.wantSel=near;});}
// `u`: the backend holds what undoes the last edit (nothing is sent but the step); one that has none says so.
function boardUndo(t){
  if(t.line||t.lineBusy)return;
  boardAsk(t,{op:'undo'},answer=>{if(answer.ok&&answer.key)t.wantSel=answer.key;});}
// A key while the input line stands: a printable run (one byte a character), Enter, Backspace, or a CSI key (←→ Home End Delete; any
// other does nothing).
function boardKey(t,name,bytes=''){
  if(typeof t.opening==='string'){if(name==='bytes')t.opening+=bytes;return;}
  if(t.lineBusy)return;
  if(name==='enter')boardEnter(t);
  else if(name==='bytes')boardLine.type(t.line,bytes,boardMeasurer());
  else boardLine.key(t.line,name);
  t.lineReveal=true;queueDisplay();}
// The NOW popup's rows: the list with the row stood on shown as a chosen row (the frame's `tint`, reversed
// where there is no color), or the part being read. Until the first answer, the NOW the panel already holds
// stands on its own row, so the popup is never empty.
function nowRows(t){
  const v=t.page?t.read:t.list;
  if(!v){
    const now=String(panelModel.now||'').trim();
    if(t.error)return [[{text:label('popup_unread','could not read'),dim:true}]];
    return now&&!t.page?[[{text:'    '+now,...(panelModel.styles?.loc_repo||{})}]]:[[{text:'⠏',dim:true}]];
  }
  if(t.page)return v.rows;
  const at=v.meta.findIndex(m=>m.key===t.sel);
  return at<0?v.rows:v.rows.map((row,i)=>i===at?row.map(part=>({...part,tint:true})):row);
}
function popupNow(){
  if(!popupShown())return null;
  const band=expanded?0:height(),kind=table?tableKind(table.kind):'question',width=panelView.popupWidth(cols,kind),inner=Math.max(0,width-4),room=panelView.popupRoom(rows,band);
  const names=table&&(table.kind==='RESULTS'||table.kind==='DISCUSSION'||table.kind==='GOAL')?[...sections(),table.kind]:sections(),current=Math.max(0,names.indexOf(table?table.kind:'QUESTIONS'));
  let title,body,view;
  if(!table&&settings){
    view=panelView.render({width:cols,height:rows,settings,model:panelModel,
      configuration:displayConfiguration,cellWidth,background:panelBackground(),ground:panelGroundColor()});
    view.editor=settings;
  }else if(table){
    // The keys, broken between their ` · ` pieces where the popup is narrow (never cut), and where the
    // table is longer than its rows, the reading's place first (`3/20 · …`).
    const all=tableRows(inner);
    let place,guide,space;
    // (11-26: while a title or an area is being found on the backlog's board, its row stands above the keys)
    const input=boardOn(table)?backlogBoard.inputRow(table.board,table.boardState,inner,cellWidth):null;
    // (12-08: what the memo board's last edit came to stands until the popup is opened again; 12-10: on the popup's top row, over the
    // rows that scroll, so it is read wherever the line written stands. The place counts it as the rows it was.)
    const note=table.kind==='BOARD'&&boardNote&&table.screen!=='link'?[[{text:boardNote,bold:true}],[]]:[];
    const lay=()=>{
      const total=all.length+note.length;
      place=total>Math.max(1,room-tableGuide(table.kind).length)?`${Math.min(total,table.scroll+1)}/${total}`:'';
      guide=wrapGuide([place,...tableGuide(table.kind)].filter(Boolean),inner,Math.max(1,room-1),table.kind==='BOARD'?piece=>/^[acx] /.test(piece):null).map(text=>[{text,dim:true}]);
      if(input)guide=[input,...guide];
      space=Math.max(1,room-guide.length-note.length);
    };
    const clamp=()=>{table.scroll=Math.max(0,Math.min(table.scroll,Math.max(0,all.length-space)));};
    lay();
    // The row stood on comes into view (the popup opens on the bottom one; a list moves with the keys) before the
    // place is said, so the place is the one the popup stands at (a second pass where the place's width moved a line).
    if(table.kind==='NOW'&&!table.page&&table.reveal&&table.list){
      const at=table.list.meta.findIndex(m=>m.key===table.sel);
      if(at>=0){for(let pass=0;pass<2;pass++){if(at<table.scroll)table.scroll=at;else if(at>=table.scroll+space)table.scroll=at-space+1;clamp();lay();}table.reveal=false;}
    }
    // The list screen's chosen row comes into view (the head above it too while it is within the first screen).
    if(statusListing(table)&&table.reveal&&table.listView){
      // (an item opened in place has several rows: all of them come into view when they fit, else its first stands at the top)
      const at=table.listView.at,span=table.listView.span||1;
      for(let pass=0;pass<2;pass++){if(at<table.scroll)table.scroll=at<space?0:at;else if(at+span>table.scroll+space)table.scroll=Math.min(at,at+span-space);clamp();lay();}
      table.reveal=false;
    }
    // (12-10: the memo board's input line comes into view when it opens and as it is typed in)
    if(table.line&&table.lineReveal&&table.lineAt>=0){
      for(let pass=0;pass<2;pass++){const at=table.lineAt;if(at<table.scroll)table.scroll=at;else if(at>=table.scroll+space)table.scroll=at-space+1;clamp();lay();}
      table.lineReveal=false;
    }
    clamp();lay();clamp();
    table.space=space;
    title=tableTitle(table.kind);
    body=[...note,...all.slice(table.scroll,table.scroll+space),...guide];
    view=panelView.popup({cols,rows,band,kind,title,body,sections:table.kind==='STEWARD'?[]:names,current,model:panelModel,configuration:displayConfiguration,cellWidth,background:panelBackground(),ground:panelGroundColor(),
      fixedTop:table.kind==='ROUTE'&&table.page});
    // The table's own press targets, moved to where its rows stand on the screen.
    const first=view.frame.top+1+note.length,left=view.frame.left+2;
    view.tableHits=(table.hits||[]).filter(h=>h.row>=table.scroll&&h.row<table.scroll+space)
      .map(h=>({row:first+h.row-table.scroll,left:left+h.left,right:left+Math.min(h.right,inner-1),action:h.action}));
    view.tableHits.push(...basisHit(table,guide,first+body.length-note.length-guide.length,left));
    // 12-10 (sian 1209 §3.6): while the memo board's input line stands on screen the terminal's cursor stands at its caret and shows, so
    // what an input method composes is drawn there (with no input line a table popup keeps the cursor hidden, as before).
    const at=table.line?table.lineAt-table.scroll:-1;
    if(at>=0&&at<space){
      const row=body[note.length+at],upto=row.findIndex(part=>part.caret===true);
      if(upto>=0)view.cursor={row:view.frame.top+note.length+at+2,col:view.frame.left+3+Math.min(inner-1,row.slice(0,upto).reduce((n,part)=>n+(Number.isInteger(part.cells)?part.cells:cellWidth(String(part.text))),0))};
    }
  }else{
    const label=[{text:block.summary()?.label||'QUESTIONS',dim:true}];
    title=label;
    // A peer or work reading asked for from the popup (w) stands in it until the next key.
    if(actionLines.length)body=actionLines.slice(0,room);
    else if(block.question){const all=block.detail({budget:room+1,columns:inner});title=all[0]||label;body=all.slice(1);}
    else body=block.detail({budget:room,columns:inner});
    view=panelView.popup({cols,rows,band,kind,title,body,sections:names,current,model:panelModel,
      configuration:displayConfiguration,cellWidth,background:panelBackground(),ground:panelGroundColor()});
  }
  // OpenCode paints its own background: every popup row starts from the terminal's own look. The cell
  // each side of the frame on its own ground (`margin`) is first written plain and then painted: a wide
  // character it cuts in half leaves its other half blank in the terminal's own look, not the popup's.
  // (11-15: no control character reaches the terminal from a popup row: C0, DEL and C1 alike.)
  popupPicked(view);
  view.strings=view.rows.map(row=>'\x1b[0m'+row.map(part=>(part.margin?'\x1b[0m \x1b[D':'')+`\x1b[${cellAttr(part)}m${String(part.text).replace(/[\x00-\x1f\x7f-\x9f]/g,' ')}`).join('')+'\x1b[0m');
  if(table||view.editor)return view;
  // The editor identifies the live draft, including its empty first cell.
  // Question text can also start with `› `; it is not an editor. (11-27: the question this popup is on and a picked
  // answer lead with `▶ `, the place's mark, so only the answer row's own `› ` lead is read here.)
  const edit=part=>block.editPart(part);
  const at=body.slice(0,view.body).findIndex(row=>Array.isArray(row)&&row.some(edit));
  if(at>=0){const parts=body[at],upto=parts.slice(0,parts.findIndex(edit)+1).map(part=>part.text).join('');
    view.cursor={row:view.frame.top+at+2,col:view.frame.left+3+Math.min(inner-1,cellWidth(upto))};}
  return view;
}
// 12-26 (the person: "팝업에서는 드래그 및 복사가 안되서 불편하네"): what the mouse selected in the popup, over the rows as they were
// drawn, and the word that it was copied, beside the `✕`. `view.text` keeps the rows without either: what is copied is read from them.
const partText=part=>String(part.text).replace(/[\x00-\x1f\x7f-\x9f]/g,' ');
function popupPicked(view){
  view.at=table||settings||'question:'+block.at;view.text=view.rows;
  const first=view.frame.top+1-view.top,left=view.frame.left+2-view.left;
  // The cells `from`..`to` of a row, made over by `change` (a wide character cut by the first of them leaves a blank before it).
  const over=(row,from,to,change)=>row.flatMap(part=>{
    const out=[];
    for(const ch of partText(part)){
      const on=at>=from&&at<=to,cut=at<from&&at+cellWidth(ch)>from;at+=cellWidth(ch);
      if(out.length&&out.at(-1).on===on)out.at(-1).text+=cut?' ':ch;else out.push({on,text:cut?' ':ch});
    }
    return out.map(piece=>piece.on?change({...part,text:piece.text}):{...part,text:piece.text});
  });
  let at=0;
  if(popPick&&(popPick.at!==view.at||!popPick.live&&picking.joinedText(popupGrid(view),popPick)!==popPick.text))popPick=null;
  if(popPick&&popupDragged(popPick)){
    const grid=popupGrid(view);
    view.rows=view.rows.map((row,i)=>{
      const span=i>=first&&i-first<view.body?picking.rowSpan(grid,popPick,i-first):null;at=0;
      return span?over(row,left+span[0],left+span[1],part=>view.picked?{...part,...view.picked}:{...part,reverse:part.reverse!==true}):row;
    });
  }
  const close=view.hits.find(hit=>hit.action==='popup-close'),word=' '+label('popup_copied','copied')+' ',size=cellWidth(word);
  if(copiedUntil>Date.now()&&close&&view.frame.width>=size+12){
    const row=view.frame.top-view.top,to=close.left-view.left-2;let said=false;at=0;
    view.rows=view.rows.map((parts,i)=>i!==row?parts:over(parts,to-size+1,to,part=>{
      const from=said;said=true;return {...part,...(panelModel.styles?.lvl_g||{}),dim:false,text:from?'':word};}).filter(part=>part.text!==''));
  }
}
// The popup's inside as the cells `selection.cjs` reads: its content rows, between the side lines.
function popupGrid(l){
  if(l.grid)return l.grid;
  const first=l.frame.top+1-l.top,left=l.frame.left+2-l.left;
  return l.grid=picking.grid(l.text.slice(first,first+l.body).map(row=>{
    let at=0,out='';for(const ch of row.map(partText).join('')){if(at>=left&&at<left+l.inner)out+=ch;at+=cellWidth(ch);}
    return /^─+\s*$/.test(out)?'':out;      // (the thin line that parts a question's words from its choices is no word)
  }),l.inner,cellWidth,l.at===table||l.editor?[]:block.words);
}
// The table's rows as painted parts: the backend sends runs `[text, style index]` and the styles; a run
// may carry its cells as Fleet measured them (`[text, style, cells]`, the status popup), which the popup
// lays the row out by.
function tableParts(result){return statusList.rowsOf(result);}
// 11-21: the status popup's list screen as entries of painted parts (`status-list.cjs` lays them out), or null.
function statusEntries(result){return statusList.entriesOf(result);}
// One reading at a time for the table standing; a reason to read again while one is under way is
// taken up when it ends (the content as it is then). The status popup's Fleet part is a reading of its
// own: the document lets the table's place go when it ends, so a popup opened again while Fleet is out
// stands at once; Fleet's lines are read one at a time and fill the popup standing when they arrive
// (its width and generation as asked), and are not kept when either changed.
let fleetAsking=false,fleetAgain=false,fleetWidth=0,fleetGeneration=0,fleetKind='';
// 12-10: what the memo board's input line counts and drops by (`session_board.measure`), asked with the board's first list and kept.
let boardMeasure=null;
// A collection the held backend made is drawn again by a key for as long as it is fresher than this many seconds; an older
// one is drawn at once with the words that it is not this reading's, and read again behind them.
const HELD_READ_AGE=60;
function askTable(){
  const t=table;if(!t||!POPUP_KIND[t.kind]||t.kind==='GOAL'&&t.open==='still')return;
  if(tableAsking){tableAgain=true;return;}
  tableAsking=true;tableAgain=false;
  const selected=selection,width=t.width,columns=Math.max(20,Math.min(200,width-4));
  const now=t.kind==='NOW';
  // The NOW list folds to the lines the popup has: its rows less the key line and the place (3).
  const room=now?Math.max(3,Math.min(200,panelView.popupRoom(rows,expanded?0:height())-3)):Math.max(6,Math.min(200,panelView.popupRoom(rows,expanded?0:height())-2));
  const status=listed(t.kind);
  // (`framedAsked`: the first screen this route's page showed was its frame (`routeFirst` noted it), so the reading stands that frame first where it fits)
  const routeTable=t.kind==='ROUTE',pageAsked=!!t.page,basisAsked=routeTable&&!!t.page&&!!t.basis,framedAsked=routeTable&&!!t.page&&!!t.framed&&!basisAsked;
  // The routes popup's held backend draws a route unfolded or its page from the collection it already made while the
  // panel's route rows are the ones that collection was read for (`reuse`); else it collects (a first read, a changed key).
  const collect=!!t.collect;t.collect=false;
  const reuse=routeTable&&!collect&&t.readKey!==undefined&&t.readKey===(popupKeys.ROUTE??null);
  const ask=extra=>{
    const asked={kind:POPUP_KIND[t.kind],columns,open:now?t.sel||'':t.open||'',page:!!t.page,rows:room,...(t.kind==='GOAL'?{goal:String(goalNamed(t.open)?.path||'')}:{}),...(framedAsked?{framed:true}:{}),...(basisAsked?{basis:true,cwd:process.cwd(),basis_columns:width-4}:{}),
      ...(status?{cwd:process.cwd(),routes:statusRoutes(),status:statusHeld(),own:ownFolder(),...extra}:{}),...(reuse?{reuse:true}:{})};
    if(!(now||routeTable)||t.noWorker)return readAction(asked,'popup',true);
    // The popup's own backend answers. A read it did not answer is made the one-shot way (and the popup reads
    // that way from then on); a popup that is gone by then starts nothing.
    return heldRead(t.kind,asked,now?undefined:(reuse&&!basisAsked?4000:12000)).then(result=>{
      if(result)return result;
      t.noWorker=true;
      return table===t?readAction(asked,'popup',true):{ok:false,reason:'action-unavailable'};
    });
  };
  const stale=()=>table!==t||selected!==selection;
  const generation=statusGeneration;
  let loaded=false;
  const openAsked=t.open||'',keyAsked=popupKeys.ROUTE,atAsked=Date.now()/1000;
  // A first screen that said `could not read again` is being read again now.
  if(t.kind==='ROUTE'&&t.stale?.failed)t.stale={...t.stale,failed:false};
  ask(status?{part:'list',...(t.kind==='BOARD'&&!boardMeasure?{measure:true}:{})}:{}).then(result=>{
    if(t.kind==='BOARD'&&result?.measure&&typeof result.measure==='object')boardMeasure=result.measure;
    if(stale())return;
    // Read at a width the popup no longer has: its rows are not this popup's; the read made for the new width stands.
    if(t.width!==width){tableAgain=true;return;}
    if(routeTable){
      // A collected view is reusable on either screen, even if its rows are for the screen just left.
      if(result?.ok){t.readKey=keyAsked??null;t.readAt=Number(result.read_at)||atAsked;}
      // (and one asked for a first screen this popup no longer shows: a page opened again since on another first screen)
      if(pageAsked!==t.page||basisAsked!==(!!t.page&&!!t.basis)||framedAsked!==(!!t.page&&!!t.framed&&!t.basis)){tableAgain=true;return;}
    }
    if(now){
      // A part that could not be asked for goes back to the list; a list that could not be read says so.
      if(!result?.ok){t.queued=[];if(t.page){t.page=false;t.scroll=t.listScroll||0;t.reveal=true;}else t.error=!t.list;queueDisplay();return;}
      nowAnswer(t,result);queueDisplay();
      // The keys that waited for this list: the first moves over it (and reads again if the list is folded).
      setImmediate(()=>nowDrain(t));
      return;
    }
    // The routes popup's table (not a route's page): what the person was reading stays in place when the rows are replaced.
    const route=t.kind==='ROUTE'&&result?.ok&&result.page!==true;
    if(!result?.ok){
      t.error=!t.loaded;
      // A first screen that stands because the reading did not come (or was cut at 12 s) says so; its rows stay.
      if(t.kind==='ROUTE'&&t.stale)t.stale={...t.stale,failed:true};
      // A table read before that could not be read again says so, as a first screen does (#1730 review).
      else if(t.kind==='ROUTE'&&t.loaded&&t.readAt)t.stale={at:t.readAt,failed:true};
      queueDisplay();return;
    }
    const anchor=route?routeAnchor(t):null;
    t.hits=Array.isArray(result.hits)?result.hits:[];t.loaded=true;t.error=false;loaded=true;
    if(t.kind==='ROUTE'){
      t.stale=null;
      // A held collection (`reuse`) that this answer says was made over a minute ago is drawn with the words (its time is when it was
      // collected) and collected again behind them. Judged by the answer's own `read_at`: a read made afresh (no held backend, the
      // 12 s cut, a backend that died) is new, and is not read a second time.
      // Basis rows are always read on demand. readAt dates the route collection behind them.
      if(reuse&&!basisAsked&&Date.now()/1000-t.readAt>=HELD_READ_AGE){t.stale={at:t.readAt,failed:false};t.collect=true;tableAgain=true;}
    }
    if(t.kind==='MEM'){memoryAnswer(t,result);queueDisplay();return;}
    if(t.kind==='SAID'){saidAnswer(t,result);queueDisplay();return;}
    if(status){
      // The first screen is `part: 'list'`: for a generated campaign page the page's list screen (what was chosen and opened is kept by
      // the lines' own ids; a line the page no longer has falls to the top) and none of its rows, the document read whole being the
      // other answer (`askDoc`); for any other document the rows as they always came, with Fleet's lines after.
      t.title=typeof result.title==='string'?result.title:'';
      // 11-26: the backlog's answer is its board (one short row per item); the board's state is kept while the popup stands.
      // (11-29: `newState(board)` opens a document with a topic on Topic; a board already open keeps the grouping the person chose.)
      const board=t.kind==='BACKLOG'?backlogBoard.fromAnswer(result):null;
      t.board=board;
      if(board){t.boardState=t.boardState||backlogBoard.newState(board);backlogBoard.prepare(board,t.boardState,t);t.listing=boardEntries(t);}
      else t.listing=statusEntries(result);
      // 12-10: the line a write of the board's left is chosen once the board is read again (its part opened where it stands past
      // five); a board read first stands on its first item (a part's head can be chosen too, for `a`).
      if(t.kind==='BOARD'&&t.listing){const want=t.wantSel&&t.listing.find(e=>e.key===t.wantSel);
        if(want){t.sel=want.key;t.wantSel='';t.reveal=true;if(want.when==='open'&&want.group)t.fold.add(want.group);}
        else if(!t.sel){const first=t.listing.find(e=>e.key&&e.key.startsWith('i:')&&e.when!=='open');if(first)t.sel=first.key;}}
      if(t.listing){
        t.rows=[];
        if(!t.screen)t.screen='list';
        // What the document read whole had was of an older page or width: it goes while the list is on screen (nothing draws it), and
        // while the whole document is on screen it stays until the new one comes (`askDoc`, below).
        if(t.screen==='list'&&(t.docGeneration!==generation||t.docWidth!==width))t.doc=null;
        t.docError=false;
        // (what was asked of the list's items belongs to the list that was read: an item still open asks again)
        t.more={};t.moreAsking=new Set();for(const key of t.items||[])askDetail(t,key);
        keepStatus(t,generation);
      }else{
        t.screen='';t.doc=tableParts(result);t.rows=[...(t.head||[]),...t.doc];
      }
    }else{
      t.rows=tableParts(result);
      // The pressed or tabbed route comes into view (when no scroll of the person's came after); else the route at the
      // top of what was read stays at the top.
      if(route&&!t.follow&&anchor){
        const rows=t.hits.filter(h=>h.action[0]==='route'&&h.action[1]===anchor.id).map(h=>h.row);
        if(rows.length)t.scroll=Math.max(0,Math.min(...rows)+anchor.offset);
      }else followOpen(t);
    }
    if(Array.isArray(result.routes))t.routes=result.routes;
    if(t.kind==='ROUTE'&&t.page&&pageAsked&&result.page!==true){t.page=false;t.basis=false;}
    // A page asked for while the table was being read opens at its top, not where the table's own scroll followed the row to.
    if(t.kind==='ROUTE'&&result.page===true&&t.pageTop){t.scroll=0;t.pageTop=false;}
    // Kept for the next opening: a table, or a route's page (the key says which; one place, the last read).
    if(route||t.kind==='ROUTE'&&pageAsked&&!basisAsked&&result.page===true)routePopup={sid,width,open:openAsked,key:keyAsked,page:result.page===true,rows:t.rows,hits:t.hits,routes:t.routes,at:t.readAt};
    queueDisplay();
  }).finally(()=>{
    tableAsking=false;
    if(tableAgain)askTable();
    // Fleet's lines stand above the document read whole: on a list screen neither are asked for until `full document` is opened
    // (and a page read again while that is on screen asks for its document and Fleet's lines again, as the popup always did).
    // (12-09: the memo board's summary lines stand over its list screen too)
    else if(headed(t.kind)&&loaded&&(!t.listing||t.kind==='BOARD'))askFleet();
    else if(status&&loaded&&t.screen==='full')askDoc();
  });
}
// What the status popup has read, kept for the next opening (the same width and page): its first screen at once, and what the document
// read whole and Fleet's lines already brought.
function keepStatus(t,generation){
  if(t.kind!=='STATUS')return;
  statusPopup={rows:t.rows,head:t.head,doc:t.doc,title:t.title,listing:t.listing,docGeneration:t.docGeneration,docWidth:t.docWidth,
    fleetGeneration:t.fleetGeneration,fleetWidth:t.fleetWidth,width:t.width,generation};
}
// The document read whole of a page with a list screen: the document's own answer (`part: 'doc'`, the rows and budget it always had),
// asked for when `full document` is opened and again when the page is read again while that is on screen; Fleet's lines follow it.
// One at a time like Fleet's; an answer for another width or page, a gone popup or another session is not kept.
let docAsking=false,docAgain=false,docWidth=0,docGeneration=0;
function askDoc(){
  const t=table;if(!t||!listed(t.kind)||!t.loaded||!t.listing)return;
  const width=t.width,generation=statusGeneration,selected=selection,kind=t.kind;
  if(docAsking){
    if(docWidth!==width||docGeneration!==generation)docAgain=true;
    return;
  }
  docAsking=true;docAgain=false;docWidth=width;docGeneration=generation;t.docError=false;
  const columns=Math.max(20,Math.min(200,width-4));
  const room=Math.max(6,Math.min(200,panelView.popupRoom(rows,expanded?0:height())-2));
  readAction({kind:POPUP_KIND[kind],columns,open:'',page:false,rows:room,cwd:process.cwd(),
    routes:statusRoutes(),status:statusHeld(),own:ownFolder(),part:'doc'},'popup',true).then(result=>{
    const cur=table;
    if(selected!==selection||!cur||cur.kind!==kind||!cur.listing)return;
    if(cur.width!==width||statusGeneration!==generation)return;
    if(!result?.ok){cur.docError=true;queueDisplay();return;}
    cur.doc=tableParts(result);cur.docGeneration=generation;cur.docWidth=width;cur.docError=false;
    keepStatus(cur,generation);
    queueDisplay();
  }).finally(()=>{
    docAsking=false;
    if(docAgain){docAgain=false;askDoc();return;}
    const cur=table;
    if(cur&&listed(cur.kind)&&cur.listing&&cur.screen==='full'&&docFresh(cur)&&!headFresh(cur))askFleet();
  });
}
function docFresh(t){return Array.isArray(t.doc)&&t.docGeneration===statusGeneration&&t.docWidth===t.width;}
function headFresh(t){return !headed(t.kind)||t.head!==undefined&&t.fleetGeneration===statusGeneration&&t.fleetWidth===t.width;}
function askFleet(){
  const t=table;if(!t||!headed(t.kind)||!t.loaded||!(t.listing||Array.isArray(t.doc)))return;   // (the backlog has no Fleet lines)
  const width=t.width,generation=statusGeneration,kind=t.kind;
  if(fleetAsking){
    // The one under way answers this popup too when it was asked for its kind (12-08: STATUS's Fleet lines or BOARD's summary), width
    // and generation; else once more after it.
    if(fleetWidth!==width||fleetGeneration!==generation||fleetKind!==kind)fleetAgain=true;
    return;
  }
  fleetAsking=true;fleetAgain=false;fleetWidth=width;fleetGeneration=generation;fleetKind=kind;
  const columns=Math.max(20,Math.min(200,width-4));
  const room=Math.max(6,Math.min(200,panelView.popupRoom(rows,expanded?0:height())-2));
  readAction({kind:POPUP_KIND[kind],columns,open:t.open||'',page:false,rows:room,cwd:process.cwd(),
    routes:statusRoutes(),status:statusHeld(),part:'fleet'},'popup',true).then(more=>{
    const cur=table;
    // A failed or late Fleet part leaves the document as it stands; it is not kept, so the next opening reads again.
    if(!more?.ok||!cur||cur.kind!==kind||!cur.loaded||!(cur.listing||Array.isArray(cur.doc)))return;
    // Rows laid out at another width, or read before the value changed, are not this popup's.
    if(cur.width!==width||statusGeneration!==generation)return;
    const head=tableParts(more),before=(cur.head||[]).length;
    cur.head=head;cur.fleetGeneration=generation;cur.fleetWidth=width;
    if(!cur.listing)cur.rows=[...head,...cur.doc];
    // What the person was reading stays where it is when lines come in above it.
    if(cur.scroll>0&&!statusListing(cur))cur.scroll=Math.max(0,cur.scroll+head.length-before);
    keepStatus(cur,generation);
    queueDisplay();
  }).finally(()=>{fleetAsking=false;if(fleetAgain){fleetAgain=false;askFleet();}});
}
// The NOW popup's answer: the list (with its note per row) or the part being read. The row stood on stays
// where it is while another reading is still owed (the key was moved meanwhile); a first one starts on the
// bottom row (`start`, the current NOW).
function nowAnswer(t,result){
  const rowsOf=tableParts(result),title=typeof result.title==='string'?result.title:'';
  t.error=false;t.loaded=true;
  if(result.page===true){t.read={rows:rowsOf,title,width:t.width};return;}
  const meta=Array.isArray(result.meta)?result.meta.map(m=>({key:String(m?.key??''),kind:String(m?.kind??''),select:m?.select===true,
    read:m?.read===true,go:typeof m?.go==='string'?m.go:''})):[];
  t.list={rows:rowsOf,meta,title,folded:result.folded===true,width:t.width};
  if(!t.sel||(!meta.some(m=>m.key===t.sel)&&!tableAgain))t.sel=String(result.start||t.sel||'');
  t.reveal=true;
}
// ↑↓ (a row at a time) and PgUp/PgDn (a page of rows): the row stood on moves to the next one that has a press
// to give; a list folded to its room is read again with the new row open (its prompt unfolds).
function nowDrain(t){
  while(table===t&&!tableAsking&&!tableAgain&&t.queued?.length){t.queued.shift()();}
}
function moveSel(delta,byRow=false){
  const t=table;if(!t||t.page||!t.list)return;
  // A folded list that is being read again is not the one this key moves over (its row stood on is open there, the
  // list in hand has it folded): the key waits for the answer and moves over that, so a held key never steps over
  // the middle of a folded prompt. (`t.queued` is taken up, in order, as the answers arrive.)
  if(t.list.folded&&(tableAsking||tableAgain)){if((t.queued=t.queued||[]).length<200)t.queued.push(()=>moveSel(delta,byRow));return;}
  const meta=t.list.meta,at=meta.findIndex(m=>m.key===t.sel),dir=delta<0?-1:1;
  const find=(from,way)=>{for(let i=from;i>=0&&i<meta.length;i+=way)if(meta[i].select)return i;return -1;};
  let to;
  if(byRow){
    const target=Math.max(0,Math.min(meta.length-1,(at<0?(dir>0?-1:meta.length):at)+delta));
    to=find(target,dir);if(to<0)to=find(target,-dir);
  }else to=find(at<0?(dir>0?0:meta.length-1):at+dir,dir);
  if(to<0||to===at)return;
  t.sel=meta[to].key;t.reveal=true;
  if(t.list.folded)askTable();else queueDisplay();
}
// The route the top of the table's window stands in (the last route whose first row is at or above the scroll) and how
// many rows below that route's first row the window starts; read before the rows are replaced.
function routeAnchor(t){
  const first=new Map();
  for(const h of t.hits||[]){
    if(!Array.isArray(h.action)||h.action[0]!=='route')continue;
    if(!first.has(h.action[1])||h.row<first.get(h.action[1]))first.set(h.action[1],h.row);
  }
  let best=null;
  for(const [id,row] of first)if(row<=t.scroll&&(!best||row>best.row))best={id,row};
  return best?{id:best.id,offset:t.scroll-best.row}:null;
}
// ↑↓ Tab move the unfolded row; the reading's place follows it (the row at the top when it is out of view),
// once the table is read again with the row unfolded.
function followOpen(t){
  if(!t.follow||!t.open||!t.space)return;t.follow=false;
  const mine=h=>h.action[0]==='route'&&h.action[1]===t.open;
  const rows=(t.hits||[]).filter(mine).map(h=>h.row);if(!rows.length)return;
  const row=Math.min(...rows),space=t.space;
  if(row<t.scroll||row>=t.scroll+space)t.scroll=row;
}
// 12-07 (panel supervision, piece D): the steward popup, opened by the flag beside the number. Its list is the backend's
// (`op: steward`): this repository's open sessions but this window, and every target this session holds, held ones checked;
// a number is for the eye, a row is its harness and session id. SAVE sends only the rows whose check differs from the list
// as read, TURN OFF lets the role go; the answer is the relation read again, with a ✓ or ✕ for each row sent. Its keys are its
// own (↑↓ Tab move, Space or Enter checks a row or presses a button, Esc closes): nothing reaches the native's input.
function stewardTable(){return {kind:'STEWARD',rows:[],hits:[],scroll:0,width:panelView.popupWidth(cols,'table'),list:null,checked:new Set(),opened:new Set(),sel:0,busy:'',done:null,error:''};}
const stewardKey=x=>x.harness+':'+x.sid;
// Why a row or the work failed, in the panel's words (`steward_<reason>`; a reason without its own words is `steward_failed`).
const stewardWhy=code=>label('steward_'+String(code).replace(/-/g,'_'),label('steward_failed','not applied'));
function stewardAsk(t,step,extra={}){
  t.busy=step;t.error='';queueDisplay();const selected=selection;
  return readAction({step,...extra},'steward').then(r=>{
    // The flag follows the relation read again at once, the popup standing or not.
    if(step!=='read'&&selected===selection&&r&&r.ok&&typeof r.steward==='boolean'){panelModel={...panelModel,steward:r.steward};queueProjection();}
    if(table!==t)return;t.busy='';
    // 12-09: a SAVE or TURN OFF that failed as a whole leaves none of the last answer's lines (its ✓ would read as this one's), and
    // one whose answer never came says so: what it did is read when the popup opens again.
    if(!r||!r.ok||!Array.isArray(r.rows)){const why=String(r&&r.reason||'unread');t.done=null;t.answer=null;
      t.error=step!=='read'&&/^(action-unavailable|source-unavailable|unread)$/.test(why)?'result-unread':why;queueDisplay();return;}
    t.list=r.rows;t.steward=r.steward===true;t.done=Array.isArray(r.results)?r.results:null;t.answer=r;t.error='';
    t.unchanged=step==='save'&&!(extra.changes||[]).length;
    t.opened=new Set(r.rows.filter(x=>x.held).map(stewardKey));t.checked=new Set(t.opened);t.sel=Math.min(t.sel,r.rows.length+1);
    queueDisplay();
  });
}
function stewardPress(t,at){
  if(t.busy||!t.list)return;
  const n=t.list.length;t.sel=at;
  if(at<n){const k=stewardKey(t.list[at]);if(t.checked.has(k))t.checked.delete(k);else t.checked.add(k);t.done=null;t.unchanged=false;}
  else if(at===n)stewardAsk(t,'save',{changes:t.list.filter(x=>t.checked.has(stewardKey(x))!==t.opened.has(stewardKey(x))).map(x=>({harness:x.harness,sid:x.sid,want:t.checked.has(stewardKey(x))}))});
  else if(at===n+1&&t.steward)stewardAsk(t,'off');
  queueDisplay();
}
function stewardInput(t,key){
  const last=(t.list?t.list.length:0)+(t.steward?1:0);
  if(key==='\x1b[A'||key==='\x1b[Z')t.sel=Math.max(0,t.sel-1);
  else if(key==='\x1b[B'||key==='\t')t.sel=Math.min(last,t.sel+1);
  else if(key===' '||key==='\r'||key==='\n'){stewardPress(t,t.sel);return;}
  const n=t.list?t.list.length:0,row=t.sel<n?t.sel:Math.max(n,1);
  if(t.space)t.scroll=row<t.scroll?row:row>=t.scroll+t.space?row-t.space+1:t.scroll;
  queueDisplay();
}
function stewardRows(t,inner){
  const S=panelModel.styles||{},dim=v=>({text:v,dim:true}),mark=d=>({text:d.ok?'✓':'✕',...(S[d.ok?'lvl_g':'lvl_r']||{})});
  if(!t.list)return [[dim(t.error?'✕ '+stewardWhy(t.error):'⠏')]];
  const done=t.done||[],n=t.list.length,lead=i=>({text:t.sel===i?'▶ ':'  ',...(t.sel===i&&i<n?{tint:true}:{})});
  const number=x=>({text:'['+(x.tag||String(x.sid).slice(0,8))+']',...(S['hb_'+x.harness]||{}),...(x.own?{bold:true}:{})}),sent=x=>done.find(d=>stewardKey(d)===stewardKey(x));
  const rows=n?t.list.map((x,i)=>[lead(i),{text:t.checked.has(stewardKey(x))?'[x] ':'[ ] '},number(x),dim(' '+x.harness),...(sent(x)?[{text:'  '},mark(sent(x))]:[])])
    :[[dim('  '+label('steward_none','no other open session here'))]];
  t.hits=t.list.map((x,i)=>({row:i,left:0,right:inner-1,action:['steward',i]}));
  const at=rows.length,off='[TURN OFF]';
  rows.push([lead(n),{text:'[SAVE]',bold:true},{text:'  '},lead(n+1),t.steward?{text:off}:dim(off)]);
  t.hits.push({row:at,left:0,right:9,action:['steward',n]},{row:at,left:10,right:21,action:['steward',n+1]});
  // 12-09 (sian SIAN-STEWARD-PANEL-RESULT-1209): words where a row's check and ✓ do not say it, its number then ` · ` and the words,
  // with a number in them painted as one (three and more: the first and `+N`, as PEERS folds them).
  const a=t.answer||{},said=String(a.note||''),numbers=list=>list.length>2?[number(list[0]),dim(' +'+(list.length-1))]:list.flatMap((x,i)=>i?[dim(' '),number(x)]:[number(x)]);
  const fill=(words,values)=>String(words).split(/(\{\w+\})/).filter(Boolean).flatMap(part=>{const m=/^\{(\w+)\}$/.exec(part),v=m?values[m[1]]:undefined;
    return v===undefined?[dim(part)]:Array.isArray(v)?numbers(v):[dim(String(v))];});
  const named=d=>Array.isArray(d.from)&&d.from.length;
  // Under the buttons: a target taken over (from whom) or kept by the steward who chose it later, a row the list no longer has, and
  // why a row failed; a reason the last line says once (the role's) stands there alone, the row's ✕ in the list.
  for(const d of done){
    const why=String(d.why||d.reason||''),listed=t.list.some(x=>stewardKey(x)===stewardKey(d));
    const words=d.ok?why==='took-over'&&named(d)?fill(label('steward_taken_from','taken over from {from}'),{from:d.from})
      :listed?null:[dim(d.want?label('steward_took','now supervised'):label('steward_let_go','let go'))]
      :why===said?null:why==='newer'&&named(d)?fill(label('steward_kept_by','kept by {from} (chose later)'),{from:d.from}):[dim(stewardWhy(why))];
    if(words)rows.push([mark(d),{text:' '},number(d),dim(' · '),...words]);
  }
  // Piece E: a row whose notice of the change its session has not taken yet (a person typing there), as of this list's reading.
  for(const x of t.list)if(x.notice)rows.push([dim('✉ '),number(x),dim(' · '+label('steward_notice_waiting','notice waiting'))]);
  // The last line: the work under way, or what the answer said once (the role's reason, or its change with the flag's own icon), or
  // nothing changed; else the hint while this session is no steward.
  const gone=done.filter(d=>d.ok&&!d.want).length,holders=a.limit&&Array.isArray(a.limit.holders)?a.limit.holders:[];
  const last=t.busy==='read'?[dim('⠏')]:t.busy?[dim('⠏ '+(t.busy==='off'?label('steward_turning_off','turning off'):label('steward_saving','saving')))]
    :t.error?[dim('✕ '+stewardWhy(t.error))]
    :said==='limited'&&holders.length?[dim('✕ '),...fill(label('steward_limited_by','already {n} stewards · {holders}'),{n:a.limit.count||holders.length,holders})]
    :said==='handed-over'&&a.holder?[dim('↪ '),...fill(label('steward_handed_over_to','now with new session {holder} · reopen'),{holder:[{...a.holder,own:true}]})]
    :said?[dim('✕ '+stewardWhy(said))]
    :a.role==='on'?[dim('⚑ '+label('steward_on','supervision on'))]
    :a.role==='off'?[dim('⚐ '),...fill(gone?label('steward_off_count','supervision off · let go of {n}'):label('steward_off','supervision off'),{n:gone})]
    :t.unchanged?[dim(label('steward_unchanged','nothing changed'))]
    :t.steward?null:[dim(label('steward_turn_on','SAVE turns supervision on'))];
  if(last)rows.push(last);
  // A notice not registered: a line of its own, whatever the last line says.
  if(!t.busy&&a.lost===true)rows.push([dim('✕ '+label('steward_notice_failed','notice not sent · saved'))]);
  return rows;
}
// Opening a popup (a press on its section, Ctrl+], ←→ inside one). The keys are its own from now on.
// A route pressed on the panel (or entered from NOW) opens its page (`page`); a section name, Ctrl+] and ←→ open the table.
// `how` says which way a question popup came up (kept with the answer sent from it).
function openPopup(name,open='',page=false,how='popup'){
  epoch++;empty=false;actionLines=[];resetTableInput();
  heldStop(name);
  // (11-28: a press on one row of the panel's question box opens on that row's question, `open`.)
  if(name==='QUESTIONS'){table=null;block.enter(open,how);queueDisplay();return;}
  if(name==='STEWARD'){if(block.focused)block.leave();table=stewardTable();stewardAsk(table,'read');return;}
  const was=table,pageFirst=name==='ROUTE'&&page===true&&!!open;
  if(name==='GOAL'&&!open)open=was?.kind===name?was.open:'';      // (its own name on the popup's bottom line)
  // The routes popup opens with the pressed route unfolded, else the most pressing one.
  if(name==='ROUTE'&&!open)open=String((rankedRoutes()[0]||{}).id||'');
  // A routes first screen (`stale`) is not carried over: the reopened popup picks its first screen again, so the
  // rows that are not a reading's own keep saying so. A route's page is not carried either (its rows are not a table's).
  const carry=was?.kind===name&&!(name==='GOAL'&&was.open!==open)&&!(name==='ROUTE'&&(was.stale||was.page||pageFirst))&&!(listed(name)&&was.listing);
  table={kind:name,rows:carry?was.rows:[],hits:[],scroll:0,open,follow:!!open&&!pageFirst,page:pageFirst,pageTop:pageFirst,routes:[],loaded:carry&&was.loaded,width:panelView.popupWidth(cols,tableKind(name)),
    ...(name==='NOW'?{sel:'',list:null,read:null,reveal:true,listScroll:0,loaded:false}:{}),
    // 11-21: the status popup's list screen state: the line chosen, the groups and items opened (by their own words).
    // (a press on one of the panel's items opens it standing on that item: `open` is the item's key, taken if the list has it)
    ...(listed(name)?{listing:null,screen:'',sel:open,fold:new Set(),items:new Set(),more:{},moreAsking:new Set(),reveal:true,listScroll:0}:{}),
    // 11-26: the backlog's board and its state (grouping, state shown, what is found): the popup's alone, gone when it closes. An item pressed on the
    // panel stands the board on it, its group open (`backlogBoard.prepare`).
    ...(name==='BACKLOG'?{board:null,boardState:null}:{})};
  // The status popup's rows as read last, while no watch event came and the width is the same.
  const kept=name==='STATUS'&&statusPopup&&statusPopup.width===table.width&&statusPopup.generation===statusGeneration;
  if(kept)Object.assign(table,{rows:statusPopup.rows,head:statusPopup.head,doc:statusPopup.doc,title:statusPopup.title,loaded:true,
    listing:statusPopup.listing||null,screen:statusPopup.listing?'list':'',docGeneration:statusPopup.docGeneration,docWidth:statusPopup.docWidth,
    fleetGeneration:statusPopup.fleetGeneration,fleetWidth:statusPopup.fleetWidth});
  if(name==='ROUTE'&&!table.loaded)Object.assign(table,routeFirst(table)||{});
  if(block.focused)block.leave();
  if(name==='MESSAGES'){
    // (12-22: the deliveries' own records, `peer-message ref=…`, are read under the list by `r` alone: each message says its delivery already)
    askPast(table);
    messagesOpen(table,open);
  }
  else if(name==='SHELL'||name==='SCHEDULED'){}
  else if(name==='MEM'){
    // The record pressed (`popup:MEM:<n>`, the panel's nth) stands chosen and open; the head's press opens at the top.
    const id=open?panelModel.memory_items?.[Number(open)]?.id:'';
    table.screen='list';table.sel=id?'i:mem:'+id:'';if(id)table.items.add(table.sel);
    table.listing=memoryListing(table);askTable();
  }
  else if(name==='SAID'){table.screen='list';table.listing=saidListing(table);askTable();}
  else if(!kept)askTable();
  queueDisplay();
}
// What a routes popup shows before its own reading comes: what was read last for this session (same width, same
// route, table or page as it opens, the panel's route values unchanged since), else for a route's page the page's frame
// the panel's values draw (`panelView.routePageFirst`), else the panel's route box at the popup's width; nothing
// where there is neither (the popup's spinner). Its rows are not this reading's, so it carries `stale`; `framed` notes whether it is a page
// whose frame stands first (the reading asked for it follows that, not the panel's values when it is asked).
function routeFirst(t){
  const r=routePopup;
  if(r&&r.sid===sid&&r.width===t.width&&r.open===t.open&&r.key===popupKeys.ROUTE&&!!r.page===!!t.page)
    return {rows:r.rows,hits:r.hits,routes:r.routes,loaded:true,stale:{at:r.at,failed:false},framed:!!r.page&&/^╔═/.test((r.rows[0]||[]).map(p=>p.text).join(''))};
  const args={model:panelModel,columns:Math.max(20,Math.min(200,t.width-4)),cellWidth,configuration:displayConfiguration,background:panelBackground()};
  // (11-27: every form's page, unit, solo and team, draws its frame from the panel's values; a route the panel holds no leg band for, or a
  // drawing that throws, stays the panel's box: the first screen is a picture the popup can do without, never the reason the panel is lost.)
  let page=null;
  if(t.page)try{page=panelView.routePageFirst({...args,id:t.open});}catch{page=null;}
  const b=page||panelView.routesBody(args);
  return b?{rows:b.rows,hits:b.hits,routes:b.routes,loaded:true,stale:{at:Number(panelModel.route_read_at)||0,failed:false},framed:!!page&&panelView.routeFramed({model:panelModel,id:t.open})}:null;
}
// The panel's route order for its popup (failed, running, waiting, finished): the first unfolded route.
function rankedRoutes(){
  const routes=Array.isArray(panelModel.routes)?panelModel.routes.filter(r=>r&&r.id):[];
  const rank=r=>r.kind==='dead'||r.kind==='done'&&r.outcome_key==='g_dead'?0:({working:1,blocked:2,idle:2,stale:3,done:4})[r.kind]??2;
  return routes.map((r,i)=>[r,i]).sort((a,b)=>rank(a[0])-rank(b[0])||a[1]-b[1]).map(([r])=>r);
}
function closePopup(){
  resetTableInput();
  table=null;heldStop();boardNote='';
  if(block.focused)block.leave();
  actionLines=[];queueDisplay();
}
// ←→: the next or previous section with something in it.
function moveSection(delta){
  const names=sections(),at=Math.max(0,names.indexOf(table?table.kind:'QUESTIONS'));
  openPopup(names[(at+delta+names.length)%names.length],'',false,'arrows');
}
// ↑↓ Tab: the routes popup unfolds the next route (Fleet's `▶`); the others read on a row at a time.
function moveRow(delta){
  const t=table;if(!t)return;
  // 11-21: on the status popup's list screen the keys move the chosen line (the document read whole scrolls as before).
  if(statusListing(t)){
    const to=statusList.neighbour(statusList.layout(t.listing,t),delta);
    // (12-22: at an end of the list the key reads on over the rows past the last line to choose, as the delivery reading under the messages)
    if(to&&to!==t.sel){t.sel=to;t.reveal=true;}else t.scroll=Math.max(0,t.scroll+delta);
    queueDisplay();return;
  }
  if(t.kind==='NOW'&&!t.page){moveSel(delta);return;}
  if(t.kind==='RESULTS'){resultsMove(t,delta);return;}
  if(t.kind==='ROUTE'&&!t.page&&t.routes.length){
    const at=t.routes.indexOf(t.open),next=at<0?(delta>0?0:t.routes.length-1):Math.max(0,Math.min(t.routes.length-1,at+delta));
    if(t.routes[next]!==t.open){t.open=t.routes[next];t.follow=true;askTable();}return;
  }
  t.scroll=Math.max(0,t.scroll+delta);queueDisplay();
}
// Enter: the unfolded route's page (Fleet's route page) and back to the table.
function enterRow(){
  const t=table;if(!t)return;
  if(t.kind==='RESULTS'){resultsCloseSel(t);return;}
  if(t.kind==='DISCUSSION'){if((t.hits||[]).length)discussionFold(t,t.open==='all'?'':'all');return;}
  if(t.kind==='NOW'){enterNow(t);return;}
  if(listed(t.kind)&&t.listing){if(t.screen==='full'||t.screen==='link')statusBack(t);else statusActivate(t,statusList.layout(t.listing,t).sel);return;}
  // (A popup opened on a route's page has not followed the unfolded row yet: back at the table it does.)
  if(t.kind==='ROUTE'&&t.page&&t.basis){leaveBasis(t);return;}
  if(t.kind==='ROUTE'&&t.open){
    t.page=!t.page;t.scroll=0;t.pageTop=t.page;t.follow=!t.page;
    if(t.page){
      Object.assign(t,{rows:[],hits:[],routes:[],loaded:false,stale:null,error:false,framed:false},routeFirst(t));
      queueDisplay();
    }
    askTable();
  }
}
// 12-22: what is unfolded in the discussion's popup (`1,doc`; Enter: `all`, then none), drawn by the backend with it open or shut.
function discussionFold(t,open){t.open=open;askTable();}
function discussionPress(t,key){
  const shown=t.open==='all'?(t.hits||[]).map(h=>h.action[1]):String(t.open||'').split(',').filter(Boolean);
  discussionFold(t,(shown.includes(key)?shown.filter(k=>k!==key):[...shown,key]).join(','));
}
// A route page's work basis (`e`, or a press on its line) and back: what each worker's kept input held, beside what memory
// says now. Read only when opened (never kept for the next opening); the page comes back as it stood.
function enterBasis(t){
  if(t.kind!=='ROUTE'||!t.page||t.basis)return;
  t.kept={rows:t.rows,hits:t.hits,routes:t.routes,loaded:t.loaded,stale:t.stale,framed:t.framed,scroll:t.scroll};
  Object.assign(t,{basis:true,rows:[],hits:[],loaded:false,stale:null,error:false,scroll:0});
  queueDisplay();askTable();
}
function leaveBasis(t){
  const kept=t.kept||{};t.kept=null;t.basis=false;
  Object.assign(t,{rows:kept.rows||[],hits:kept.hits||[],routes:kept.routes||t.routes,loaded:kept.loaded===true,stale:kept.stale||null,framed:kept.framed===true,error:false,scroll:kept.scroll||0});
  queueDisplay();askTable();
}
// 11-21: Enter or a press on a line of the status popup's list screen. A heading or `all N ▸` opens or closes its group, an item
// its whole text, and `full document` the document read whole (Fleet's lines are asked for then, not before); Esc or Enter there
// goes back to the list, on the line it left.
function statusActivate(t,key){
  const did=statusList.press(t,statusList.layout(t.listing,t),key);
  if(did==='full')statusFull(t);
  else if(did==='link')boardLink(t,key);
  else if(did){t.reveal=true;if(did==='item')askDetail(t,key);if(t.kind==='MESSAGES')pastPress(t,key);queueDisplay();}
}
// 11-21: an item of the backlog whose indented lines are not in the list answer (`lazy`, the titles being all the answer carries) has them asked for
// when it is opened (`part: 'detail'`, one small read), and kept in `t.more` for the as long as the list stands. One ask per item at a time; an answer
// that cannot be read leaves the item as it was (nothing under it).
function askDetail(t,key){
  if(t.kind!=='BACKLOG'||!t.listing||!t.items.has(key))return;
  const entry=t.listing.find(e=>e.key===key);
  if(!entry||!entry.lazy||(t.more&&t.more[key])||(t.moreAsking&&t.moreAsking.has(key)))return;
  t.more=t.more||{};t.moreAsking=t.moreAsking||new Set();t.moreAsking.add(key);
  // (an answer for a list read again is dropped: the board's entries are made again at every drawing, so for it the read is its board's)
  const columns=Math.max(20,Math.min(200,t.width-4)),selected=selection,listing=t.board||t.listing;
  readAction({kind:POPUP_KIND.BACKLOG,columns,open:key,page:false,rows:6,cwd:process.cwd(),routes:statusRoutes(),status:statusHeld(),own:ownFolder(),part:'detail',
    ...(t.board?{indent:backlogBoard.DETAIL_INDENT}:{})},'popup',true).then(result=>{
    if(t.moreAsking)t.moreAsking.delete(key);
    if(selected!==selection||table!==t||(t.board||t.listing)!==listing)return;
    t.more[key]=result?.ok?tableParts(result):[];
    queueDisplay();
  });
}
// PgUp/PgDn on the list screen move the chosen line a screen on (the window follows it), so the line Enter opens is the one in view.
// (12-22: a chosen line longer than the screen, a long request opened, is read to its end first; at an end of the list the window goes on alone)
function moveLines(t,delta){
  const v=t.listView,rest=v&&v.sel===t.sel&&v.span>t.space?delta>0?v.at+v.span-t.scroll-t.space:t.scroll-v.at:0;
  const to=rest>0?'':statusList.jump(statusList.layout(t.listing,t),delta);
  if(to&&to!==t.sel){t.sel=to;t.reveal=true;}
  else t.scroll=Math.max(0,t.scroll+(rest>0?Math.sign(delta)*Math.min(rest,Math.abs(delta)):delta));
  queueDisplay();
}
// The document read whole: its own answer, unless the one the popup has is of this page and width (asked for when the popup was here
// before, and kept), then Fleet's lines, unless those are the page's and width's too.
function statusFull(t){
  t.listScroll=t.scroll;t.screen='full';t.scroll=0;
  if(!docFresh(t))askDoc();
  else if(!headFresh(t))askFleet();
  queueDisplay();
}
function statusBack(t){t.screen='list';t.scroll=t.listScroll||0;t.reveal=true;queueDisplay();}
// Esc on the document read whole goes back to the list; true when that is all it did (else the popup closes).
function popupBack(){
  const t=table;
  // 12-10: on the memo board Esc first closes its input line (only that: the popup stands, its words go), or one still opening.
  if(t&&t.kind==='BOARD'&&(t.line||typeof t.opening==='string')){t.line=null;t.opening=null;queueDisplay();return true;}
  // 11-26: on the backlog's board Esc first undoes the board's own state (what is being typed, the opened items, what was found, the state shown).
  if(boardOn(t)&&backlogBoard.back(t.board,t.boardState,t)){boardChanged(t);return true;}
  // Esc on a route's work basis is the way back to that route's page; the next one closes.
  if(t&&t.kind==='ROUTE'&&t.page&&t.basis){leaveBasis(t);return true;}
  if(!t||!listed(t.kind)||!t.listing||t.screen!=='full'&&t.screen!=='link')return false;
  statusBack(t);return true;
}
// 12-09 (sian 1209 §3.3): Enter on a board item that ends in a link opens that file in the popup, the item's whole words and detail lines
// over it; Esc or Enter goes back to the list, on that item. The backend reads it only under the artifact root or the repository and
// through no symbolic link; one it does not open is the same screen, the words why in place of the file. No answer: the popup's own word.
function boardLink(t,key){
  t.listScroll=t.scroll;t.screen='link';t.scroll=0;t.linkRows=null;t.linkError='';
  const columns=Math.max(20,Math.min(200,t.width-4)),selected=selection;
  readAction({kind:POPUP_KIND.BOARD,columns,open:key,page:false,rows:6,cwd:process.cwd(),routes:statusRoutes(),status:statusHeld(),part:'link'},'popup',true).then(result=>{
    if(selected!==selection||table!==t||t.screen!=='link')return;
    if(result?.ok)t.linkRows=tableParts(result);
    else t.linkError=label('popup_unread','could not read');
    queueDisplay();
  });
  queueDisplay();
}
// Enter in the NOW popup: a prompt or NOW row reads its part of the conversation here (Enter again is back at
// the list, on that row); a route, question or message row opens that section's popup. No key goes to the window.
function enterNow(t,queued=false){
  // Keys that wait for a list read again come first.
  if(!queued&&t.queued?.length){if(t.queued.length<200)t.queued.push(()=>enterNow(t,true));return;}
  if(t.page){
    t.page=false;t.scroll=t.listScroll||0;t.reveal=true;
    if(!t.list||t.list.width!==t.width)askTable();
    queueDisplay();return;
  }
  const at=t.list?t.list.meta.findIndex(m=>m.key===t.sel):-1,m=at>=0?t.list.meta[at]:null;
  if(!m)return;
  if(m.go){
    const [where,...rest]=m.go.split(':');
    if(where==='routes')openPopup('ROUTE',rest.join(':'),true);else if(where==='questions')openPopup('QUESTIONS','',false,'now');else if(where==='messages')openPopup('MESSAGES');
    return;
  }
  if(m.read){t.listScroll=t.scroll;t.page=true;t.read=null;t.scroll=0;askTable();queueDisplay();}
}
function covered(y,x){const r=popupRect;return !!r&&y>=r.top&&y<r.top+r.height&&x>=r.left&&x<r.left+r.width;}
// 11-15 (panel polish 3): while a popup stands, everything outside it (the native's rows, the panel,
// the strip) reads in one gray, no other color and no background, so the popup stands out; nothing
// in the panel turns meanwhile (the moving frame is a still gray line). The rows are the ones the
// scene writes anyway, each SGR in them replaced by the gray, so output under it keeps coming veiled
// at the frames it would have come at. Lifting or laying the veil writes every row whole once. Mono,
// eight colors and NO_COLOR veil nothing (the popup's frame is bright there instead).
let veiledFrame=null;
function veilTone(){return popupLayer&&!fleetView&&!relay?panelView.veil(displayConfiguration,{colors:panelModel.colors??256,noColor:panelModel.no_color===true,background:panelBackground(),ground:panelGroundColor()}):null;}
// A serialized row in the veil: every SGR is the gray (a concealed cell stays concealed).
function veilRow(row,tone){
  return String(row).replace(/\x1b\[([0-9;:]*)m/g,(_,list)=>{
    const p=list.split(';');let hidden=false;
    for(let i=0;i<p.length;i++){if(p[i]==='38'||p[i]==='48')i+=p[i+1]==='2'?4:2;else if(p[i]==='8')hidden=true;}
    return `\x1b[0;38;5;${tone}${hidden?';8':''}m`;
  });
}
// Before a frame: a popup that closed or moved gives its rows back to the scene (written whole again).
function popupBefore(){
  if(overlayBase!==last){overlayBase=last;overlayLast=[];}
  const l=popupLayer,rect=l?{top:l.top,left:l.left,width:l.width,height:l.height}:null;
  if(popupRect&&JSON.stringify(popupRect)!==JSON.stringify(rect))
    for(let y=popupRect.top;y<popupRect.top+popupRect.height;y++){last[y]=undefined;overlayLast[y]=undefined;}
  popupRect=rect;
}
// After the rows: the popup's rows that changed, and those over a row just written whole.
function popupOver(wrote,changed=true){
  const l=popupLayer;if(!l||!popupRect||l.top!==popupRect.top||l.left!==popupRect.left||l.height!==popupRect.height)return '';
  if(overlayBase!==last){overlayBase=last;overlayLast=[];}
  let out='';
  for(let i=0;i<l.strings.length;i++){
    const y=l.top+i;if(y>=rows)break;
    if(wrote.has(y)||changed&&overlayLast[y]!==l.strings[i]){out+=`\x1b[${y+1};${l.left+1}H`+l.strings[i];overlayLast[y]=l.strings[i];}
  }
  return out;
}
// The terminal background, only where it is already known (COLORFGBG). Nothing
// is asked: the host answers a native's own OSC 10/11 query itself, so an
// unknown background keeps the terminal's own and paints no shade.
const terminalBackground=(()=>{const value=String(process.env.COLORFGBG||''),bg=Number(value.split(';').pop());
  return value.includes(';')&&Number.isInteger(bg)?([7,15].includes(bg)?'light':bg>=0&&bg<16?'dark':''):'';})();
// OpenCode paints its own theme background over the whole screen, so the
// terminal's COLORFGBG names the wrong ground under its panel ("opencode는
// 터미널이랑 색이 다르거든"). For opencode the face comes from the native
// screen's own painted cells instead (sampled once per screen revision);
// Claude/Codex keep the terminal's word, and an unsampled screen falls back
// to it exactly as before.
let sampledColor='',sampledRevision=-1;
function sampleGroundColor(){
  if(harness!=='opencode')return '';
  if(screenRevision===sampledRevision)return sampledColor;
  sampledRevision=screenRevision;
  const samples=[];
  try{
    const buf=terminal.buffer.active,cols=terminal.cols,rows=terminal.rows;
    const at=(x,y)=>{if(x<0||y<0||x>=cols||y>=rows)return;const cell=buf.getLine(buf.viewportY+y)?.getCell(x);
      if(cell&&!cell.isInverse())samples.push(succession.color(cell,true));};
    for(const y of [0,Math.max(0,rows-1),Math.floor(rows/2)])
      for(const x of [0,Math.max(0,cols-1),Math.floor(cols/2)])at(x,y);
  }catch{}
  sampledColor=succession.majorityBgColor(samples);
  return sampledColor;
}
function panelBackground(){
  if(harness!=='opencode')return terminalBackground;
  const hex=sampleGroundColor();
  if(!hex)return terminalBackground;
  const [r,g,b]=[1,3,5].map(i=>parseInt(hex.slice(i,i+2),16));
  return succession.bgFace(`48;2;${r};${g};${b}`)||terminalBackground;
}
// The sampled color itself, for the places that stood on the terminal's own
// background (the panel, the folded strip, shade and veil steps) and for the
// popup's ground, taken from it.
function panelGroundColor(){return sampleGroundColor();}
// #1586 review follow-up 5: the press targets carry the placement they were drawn for; a press
// while the panel is being drawn for another placement (folding or opening) is dropped.
let panelHitsPlacement='';
let preparedPanelTargets=null;
function placement(){const g=geometry();return [expanded,g.side,g.folded,g.left,g.panelCols,cols,rows,!!settings].join(':');}
function panelContent(){const view=panelViewNow();routeArea=view.routeArea||null;if(routeArea)routeScroll=routeArea.offset;viewGroups=view.groups||[];viewSpins=view.spins||[];viewMotion=view.motion||null;viewBlinks=!!view.blinks;viewAnimated=!!view.animated;return view;}
function height(){
  if(fleetView)return 0;
  if(geometry().side)return rows;
  if(!expanded)return maxHeight();
  const content=panelContent();
  return Math.min(maxHeight(),Math.max(content.rows.length,currentDelivery?1:0));

}
function schedule() { if(!frameTimer&&!succeeding)frameTimer=setTimeout(render,8); }
function displayModelKey(lines){return lines.slice(-4).join('\n');}
function observeSelectedModel(lines){
  if(harness!=='codex'||modelReading||!native||displayValues.model)return;
  const key=displayModelKey(lines);
  if(key===modelReadKey||!/\? for shortcuts/.test(key)||!/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/.test(key))return;
  modelReadKey=key;modelReading=true;const selected=selection,start=native.start;
  // The same short evidence the native selection carries (nativeSelectionFrame: the composer mark, the
  // identity fields of the footer row and its key hint); none, or an invalid one, asks nothing.
  const frame=nativeSelectionFrame();
  if(frame.invalid||!frame.lines.length){modelReading=false;return;}
  source('display-model',{lines:frame.lines}).then(data=>{
    const now=Array.from({length:terminal.rows},(_,i)=>terminal.buffer.active.getLine(terminal.buffer.active.viewportY+i)?.translateToString(true)||'');
    if(data.ok&&!displayValues.model&&!relay&&live()&&native.start===start&&selection===selected&&displayModelKey(now)===key){
      nativeSelected={...data.display};displayValues={...displayValues,...nativeSelected};publishNativeDisplay();queueDisplay();
    }
  }).finally(()=>{modelReading=false;});
}
function observeCodexModel(lines, observed){
  // A context repaint or a carried screen repeats old model evidence. A new
  // model line or Codex's confirmation can follow a local choice without a turn.
  const key=value=>value?.model?JSON.stringify([value.model,value.effort||'']):'';
  const footerKey=key(observed),footerChanged=footerKey&&codexFooterKey&&footerKey!==codexFooterKey;
  const localInput=keyRevision>=0&&Math.max(lastEnter,moused)>Math.max(0,submitted);
  const notice=nativeDisplay.codexModelNotice(terminal,lines,sid);
  const noticeKey=key(notice);
  const pickerConfirmed=codexPickerInput>0&&codexPickerInput===nativeEpoch&&noticeKey&&noticeKey!==codexNoticeKey;
  const chosen=pickerConfirmed?notice:localInput&&footerChanged?observed:null;
  if(pickerConfirmed)codexPickerInput=0;
  if(footerKey)codexFooterKey=footerKey;
  if(noticeKey||!localInput)codexNoticeKey=noticeKey;
  const next=chosen||(!displayValues.model&&footerKey?observed:null);
  if(!next)return false;
  nativeSelected={model:next.model,effort:next.effort||''};
  if(chosen)codexChoiceAt=Date.now()/1000;
  const changed=key(displayValues)!==key(nativeSelected);
  displayValues={...displayValues,...nativeSelected};
  return changed;
}
let paintedCursor='',paintedModes=new Map();
// A whole repaint also repairs terminal state lost outside the host.
function repaintWhole(){interruptLatency('transition');last=[];paintedModes.clear();paintedCursor='';}
function render() {
  frameTimer=undefined;if(ended||!activated||relay||succeeding)return;
  paintFrame=spinFrame();
  try {
    observeNativeSelection();observeForm();
    const nativeLines=Array.from({length:terminal.rows},(_,i)=>
      terminal.buffer.active.getLine(terminal.buffer.active.viewportY+i)?.translateToString(true)||'');
    const observed=nativeDisplay.observe(harness,nativeLines,sid);
    observeSelectedModel(nativeLines);
    const selectedChanged=harness==='codex'?observeCodexModel(nativeLines,observed):
      !!observed?.model&&(observed.model!==displayValues.model||(observed.effort||'')!==(displayValues.effort||''));
    const footerMask=fleetView?{rows:new Set(),cells:new Map()}:nativeDisplay.footerConcealment(harness,nativeLines,sid,nativeFooter,paintedCommon,(panelModel.status||[]).map(row=>row.map(p=>p.text).join('')));
    const concealed=footerMask.rows;
    if(!fleetView&&harness==='codex'){
      const left=nativeDisplay.codexComposer(terminal);
      if(left?.mask)footerMask.cells.set(left.y,left.mask);
    }
    let notice=-1,ownLine=-1;
    // Codex's footer row and OpenCode's bottom bar (rule 60): the row itself becomes the shell's line.
    if(!fleetView&&activated&&!relay&&harness!=='claude'){const own=nativeDisplay.footerRows(harness,nativeLines,sid);for(const y of own)concealed.add(y);ownLine=own.at(-1)??-1;}
    if(harness==='claude'){
      // The first concealed row (the top of the status area) carries the notice;
      // any further concealed row stays blank.
      if(claudePanelPainted())for(const y of nativeDisplay.claudeStatusRows(nativeLines,sid,claudeStatusRecord(),cellWidth)){concealed.add(y);if(notice<0||y<notice)notice=y;}
    }
    const contextChanged=(observed||harness==='claude')&&JSON.stringify(observed)!==JSON.stringify(nativeContext);
    if(contextChanged){
      nativeContext=observed;
      if(harness!=='codex'&&observed?.model){nativeSelected={model:observed.model,effort:observed.effort||''};displayValues={...displayValues,...nativeSelected};}
      if(typeof observed?.percent==='number')displayValues.context_percent=observed.percent;
    }
    if(contextChanged||harness==='codex'&&selectedChanged){
      publishNativeDisplay();queueDisplay();if(harness!=='codex')queueProjection();}
    // Paint the observed selected model with the same native frame, rather
    // than first emitting a known model beside an obsolete Checking row.
    if(selectedChanged)return;
    // Laying or lifting the veil writes every row whole (the cells the beat would swap included).
    const tone=veilTone();
    if(tone!==veiledFrame){veiledFrame=tone;repaintWhole();written=[];motionShown.clear();}
    popupBefore();const wrote=new Set();
    let text='',nativeChanged=false;
    const measuring=latency?.revision!==undefined&&screenRevision>=latency.revision&&latency.f===undefined;
    const view=fleetView?.terminal||terminal;
    for(let y=0;y<view.rows;y++) {
      // The rest of a Codex footer row whose ID cells are concealed keeps the
      // row's own indent instead of starting after a blank gap.
      const masked=fleetView?0:footerMask.cells.get(y)||0,indent=masked?Math.min(masked,nativeLines[y].match(/^ */)[0].length):0;
      let line=y===notice||y===ownLine?footerLine(view.cols):concealed.has(y)?'\x1b[0m'+' '.repeat(view.cols):masked?
        '\x1b[0m'+' '.repeat(indent)+serialize(view.buffer.active.getLine(view.buffer.active.viewportY+y),view.cols,masked)+' '.repeat(masked-indent):
        serialize(view.buffer.active.getLine(view.buffer.active.viewportY+y),view.cols,0,pickMark(y));
      let motion=false,sameNative=false;
      if(!fleetView&&geometry().side){
        // The two cells between the native and the panel take the native's own background at
        // that edge (OpenCode paints its whole area): the native's area then reaches the panel's
        // frame and the panel stands with the same space on both sides; a native on the
        // terminal's own background keeps the bytes it had.
        const plain=y!==notice&&!concealed.has(y)&&!masked;
        const gap=plain?gapOf(view.buffer.active.getLine(view.buffer.active.viewportY+y),geometry().left?0:view.cols-1):gapText();
        const same=nativeLast[y]===line&&nativeGap[y]===gap;sameNative=same;nativeLast[y]=line;nativeGap[y]=gap;
        const shown=y<panelRows.length,panel=shown?spun(y,panelRows[y]):' '.repeat(panelColumns());
        line=geometry().left?panel+`\x1b[${panelColumns()+1}G`+gap+line:line+`\x1b[${view.cols+1}G`+gap+panel;
        // A row of the moving frame whose native part and other panel cells are unchanged: only
        // its changed cells (and its spinner glyphs).
        const column=geometry().left?1:view.cols+1+geometry().gap;
        motion=shown&&!tone&&!!paintedMotion?.rows.has(y);
        if(motion&&same&&last[y]!==undefined&&last[y]!==line&&written[y]===panelKey[y]){text+=cellSpan(y,y,column);last[y]=line;}
        else if(motion&&last[y]!==line)motionWrote(y,y,column);
        written[y]=shown&&!tone?panelKey[y]:undefined;
      }
      if(tone)line=veilRow(line,tone);
      if(last[y]!==line){
        if(measuring&&!fleetView&&!sameNative&&!concealed.has(y)&&y!==ownLine&&y!==notice)nativeChanged=true;
        text+=`\x1b[${y+1};1H${line}`;last[y]=line;wrote.add(y);
      }
    }
    if(!fleetView&&!geometry().side&&(expanded||height()>0))for(let y=0;y<panelRows.length;y++){
      const row=rows-height()+y,first=expanded&&y===0&&!panelLines.length&&typeof nativeContext?.percent==='number'&&harness!=='claude';
      const own=first?'\x1b[0m\x1b[2K'+nativeDisplay.firstLine(nativeContext)[0].text:spun(y,panelRows[y]),cached=tone?veilRow(own,tone):own;
      if(last[row]!==cached){
        // A row of the moving frame whose other cells are unchanged: only its changed cells.
        const quiet=!first&&!tone&&!!paintedMotion?.rows.has(y)&&last[row]!==undefined&&written[row]===panelKey[y];
        text+=quiet?cellSpan(y,row,1):`\x1b[${row+1};1H${cached}`;
        if(!quiet&&!first&&!tone)motionWrote(y,row,1);
        if(!quiet)wrote.add(row);
        last[row]=cached;
      }
      written[row]=first||tone?undefined:panelKey[y];
    }
    else if(!fleetView&&!geometry().side&&height()>0&&footerLast!==displayFooter){text+=`\x1b[${rows};1H\x1b[0m\x1b[2K${displayFooter}`;footerLast=displayFooter;wrote.add(rows-1);}
    if(!fleetView)text+=popupOver(wrote);
    const b=view.buffer.active,m=view.modes;
    const owning=!!popupLayer&&!fleetView,cursor=owning?blockCursor:null;
    const target=`\x1b[${cursor?.row||Math.min(b.cursorY+1,view.rows)};${cursor?.col||Math.min(b.cursorX+1,view.cols)+(fleetView?0:geometry().nativeColumn)}H`;
    // A paint moves the cursor temporarily; an unchanged frame need not move it at all.
    if(text)text='\x1b[?7l'+text+target+'\x1b[?7h';
    else if(target!==paintedCursor)text=target;
    paintedCursor=target;
    const mouse=!fleetView&&height()>0?1002:({x10:9,vt200:1000,drag:1002,any:1003})[m.mouseTrackingMode];
    // 11-26: while the question popup takes the keys a paste comes marked even if the native has not asked
    // for it, so a pasted line break is a line break of the answer and never its Enter (12-10: and while the memo board's input line
    // stands, a blank in that line).
    const modes=new Map([[2004,m.bracketedPasteMode||owning&&(block.focused||boardTyping()||!!settings)],[1,m.applicationCursorKeysMode],
      ...[9,1000,1002,1003].map(n=>[n,n===mouse]),[1006,!!mouse],
      [1004,m.sendFocusMode],[25,owning?!!blockCursor:cursorVisible]]);
    // Disable an old mouse mode before enabling its replacement. Reasserting focus/paste
    // or toggling visibility on every native keystroke can disturb terminal IME composition.
    for(const enabled of [false,true])for(const [mode,value] of modes){
      if(!!value===enabled&&paintedModes.get(mode)!==enabled){
        if(mode!==25)interruptLatency('transition');
        text+=`\x1b[?${mode}${enabled?'h':'l'}`;paintedModes.set(mode,enabled);
      }
    }
    if(text){
      const frame='\x1b[?2026h'+text+'\x1b[?2026l',at=nativeChanged&&latency?performance.now():undefined;
      emit(frame);
      if(at!==undefined){const sample=liveLatency(at);if(sample){sample.f=at;if(sample.c!==undefined)recordLatencyFrame(sample);}}
    }
    // Hit-test the panel that was actually painted, not a newer asynchronous layout.
    if(preparedPanelTargets){panelHits=preparedPanelTargets.hits;panelHitsPlacement=preparedPanelTargets.placement;}
    armBeat();checkRelease();
  } catch { rawRelay(); } finally { paintFrame=null; }
}
function lineLength(line){
  if(!line)return 0;
  for(let x=panelColumns()-1;x>=0;x--){const cell=line.getCell(x);if(cell?.getChars())return x+cell.getWidth();}
  return 0;
}
function displayLines(lines,height,done) {
  if(displayVTs.size>=4){rawRelay();return;}
  const width=panelColumns();
  const vt=new Terminal({cols:width,rows:height,scrollback:0,allowProposedApi:true,logLevel:'off'});displayVTs.add(vt);
  vt.loadAddon(new Unicode11Addon());vt.unicode.activeVersion='11';
  const safe=s=>String(s).replace(/[\x00-\x1f\x7f]/g,' ');
  const paint=line=>Array.isArray(line)?line.map(part=>`\x1b[${cellAttr(part)}m${safe(part.text)}`).join(''):safe(line);
  try{vt.write('\x1b[?7l'+lines.slice(0,height).map((s,i)=>`\x1b[${i+1};1H${paint(s)}`).join(''),()=>{
    try{if(!relay&&!ended)done(Array.from({length:height},(_,y)=>serialize(vt.buffer.active.getLine(y),width)),Array.from({length:height},(_,y)=>block.focused?lineLength(vt.buffer.active.getLine(y)):0),Array.from({length:height},(_,y)=>vt.buffer.active.getLine(y)?.translateToString(true)||''));}
    catch{rawRelay();}
    finally{displayVTs.delete(vt);vt.dispose();}
    schedule();
  });}catch{displayVTs.delete(vt);vt.dispose();rawRelay();}
}
let rebuilding=false,rebuildPending=false,displayQueued=false,layoutQueued=false;
function queueDisplay(){
  if(displayQueued)return;displayQueued=true;
  setImmediate(()=>{displayQueued=false;try{if(pinLapsed())refold();if(!fleetView&&(terminal.rows!==nativeRows()||terminal.cols!==nativeColumns()))applyLayout();else rebuildDisplay();}catch{rawRelay();}});
}
function queueLayout(){
  if(layoutQueued)return;layoutQueued=true;
  setImmediate(()=>{layoutQueued=false;try{applyLayout();}catch{rawRelay();}});
}
const block=require('./block-input.cjs')({
  // A question popup that outlived its session (`deselect`, and no selection since) lets its question go as it closes.
  changed:()=>{if(!sid&&!block.focused&&block.references().length)block.update([]);else queueDisplay();},cellWidth,hold:()=>empty||!resting()?'':lastHold,
  answer:async fields=>{const result=await source('answer',fields);queueProjection();return result;},
  action:key=>blockAction(key)});
let actionLines=[];
function rebuildDisplay() {
  // The popup layer first: Fleet's screen or the plain relay closes it with the rest.
  popupLayer=relay||ended?null:popupNow();blockCursor=popupLayer?.cursor||null;
  if(relay||ended||fleetView)return;
  schedule();
  if(!height()){panelRows=[];panelKey=[];paintedCommon=[];paintedGroups=new Set();paintedSpins=new Set();paintedMotion=null;motionShown.clear();panelBlinks=false;panelAnimated=false;displayFooter='';schedule();return;}
  if(rebuilding){rebuildPending=true;return;}rebuilding=true;rebuildPending=false;
  const extra=deliveryNote();
  let lines,view,groups=[],spins=[],animated=false,motion=null,blinks=false;
  if(expanded){
    view=panelContent();lines=view.rows;groups=viewGroups;spins=viewSpins;motion=viewMotion;blinks=viewBlinks;animated=viewAnimated;
    if(extra)lines=[...lines.slice(0,height()-1),[{text:extra,dim:true}]];
  }else{
    // Spec rule 49 (c): folded, the strip under the native area.
    // (11-15: the answer wait's blink is the strip's moving cells.)
    view=panelContent();lines=view.rows;groups=viewGroups;spins=viewSpins;motion=viewMotion;animated=viewAnimated;
    if(extra)lines=[...lines.slice(0,height()-1),[{text:extra,dim:true}]];
  }
  const targets={hits:view.hits,placement:placement()};
  displayLines(lines,height(),(painted,lengths,plain)=>{
    panelRows=painted;paintedGroups=new Set(groups);paintedSpins=new Set(spins);panelAnimated=animated;
    preparedPanelTargets=targets;
    // The moving frame's cells as painted (the delivery note's row, which replaces the last one,
    // keeps none); what the terminal shows at them stays known (`motionShown`).
    paintedMotion=motionPlan(motion,painted,extra?lines.length-1:-1);
    if(!paintedMotion)motionShown.clear();
    panelKey=painted.map((row,y)=>paintedMotion?.rows.has(y)?motionSplice(row,paintedMotion.rows.get(y),()=>'0'):row);
    panelBlinks=blinks;
    paintedCommon=plain.map(row=>row.startsWith('│ ')&&row.endsWith(' │')?'  '+row.slice(2,-2).trimEnd():row);
    displayFooter=painted[0];footerLast='\0';rebuilding=false;
    if(rebuildPending)rebuildDisplay();
  });
}
async function blockAction(key) {
  actionLines=[];
  if(key==='f'){openFleet();return;}
  // `p` folds or opens the panel (11-15: the keyboard's way, named in every popup's keys); the popup
  // closes so the panel is seen.
  if(key==='p'){closePopup();foldByHand(expanded);applyLayout();return;}
  // `r` is the messages' popup.
  if(key==='r'&&table?.kind!=='MESSAGES'){openPopup('MESSAGES');return;}
  actionLines=[[{text:'⠏',dim:true}]];queueDisplay();
  const selected=selection,standing=table;
  const result=await source('action',{action:key});
  if(selected!==selection||!block.focused&&!(standing&&table===standing))return;
  actionLines=(result.lines||['?']).slice(0,panelView.popupRoom(rows,expanded?0:height())).map(text=>[{text,dim:true}]);
  rebuildDisplay();
}
function openFleet(){openFull(process.env.HEARTING_SHELL_PYTHON,[path.join(__dirname,'..','..','tools','fleet','fleet.py'),'--explorer']);}
// A program over the whole window (Fleet's explorer; 12-08 the person's editor on the memo board, `editor`: every key is its own, Ctrl+]
// too, and it ends by its own quit). `done` follows its exit (with its exit code), once the window is the native's again.
function openFull(command,args,editor=false,done=()=>{}){
  if(fleetView||relay||currentDelivery)return false;
  try{
    const vt=new Terminal({cols,rows,allowProposedApi:true,scrollback:1000,logLevel:'off'});
    vt.loadAddon(new Unicode11Addon());vt.unicode.activeVersion='11';
    const session=pty.spawn(command,args,{cols,rows,cwd:process.cwd()||'.',env:{...process.env}});
    const view={terminal:vt,child:session,closing:false,inputTail:'',paste:false,editor};
    fleetView=view;table=null;heldStop();block.leave();repaintWhole();emit('\x1b[2J');
    vt.onData(data=>session.write(data));vt.onWriteParsed(schedule);
    session.onData(data=>{try{vt.write(data);}catch{if(editor)session.kill();else session.write('q');rawRelay();}});
    session.onExit(event=>{
      vt.dispose();if(fleetView!==view)return;
      fleetView=undefined;block.leave();applyLayout();done(event?.exitCode);armOwed();
    });
    schedule();return true;
  }catch{actionLines=[[{text:editor?'editor unavailable':'Fleet unavailable',dim:true}]];rebuildDisplay();return false;}
}
// 12-08 (the memo board): `e` in its popup opens the board in the person's own editor ($VISUAL, else $EDITOR, else vi) on a private copy,
// over the whole window as Fleet's explorer is: an editor the person already knows, and no editor written into the panel. When it ends the
// copy is saved through the backend, which writes it only over the board it read; the popup opens again saying what came of it (told N
// stewards, none to tell, or not saved because the board changed meanwhile: the person's text stays in the copy, its path said).
let boardEditing=false,boardNote='';
function boardEdit(){
  if(boardEditing||fleetView||relay||currentDelivery)return;
  boardEditing=true;boardNote='';
  const say=(name,fallback,fields={})=>{boardEditing=false;boardNote=Object.entries(fields).reduce((s,[k,v])=>s.replace('{'+k+'}',v),label(name,fallback));
    if(!fleetView)openPopup('BOARD');queueDisplay();};
  // (the copy is the backend's, beside the board under its root: what the person wrote is found again however the edit ends)
  readAction({cwd:process.cwd(),step:'open'},'board',true).then(opened=>{
    if(!opened?.ok||typeof opened.copy!=='string'){say('board_unread','could not open the board');return;}
    const copy=opened.copy,editor=process.env.VISUAL||process.env.EDITOR||'vi',began=Date.now(),drop=()=>{try{fs.rmSync(copy,{force:true});}catch{}};
    const opens=openFull('/bin/sh',['-c',editor+' "$1"','editor',copy],true,code=>{
      let text=null;try{text=fs.readFileSync(copy,'utf8');}catch{}
      // An editor that failed (`:cq`; 127, none found) saves nothing; its copy stays where it holds a change (the popup names it).
      if(code!==0){if(text===opened.text)drop();say('board_editor_failed','the editor ended with {code} · nothing saved',{code:String(code)});return;}
      if(text===opened.text){
        // An editor that does not wait (a GUI one) ends at once: its copy stays, so what it writes there is not lost.
        if(Date.now()-began<2000)say('board_quick','the editor ended at once · your copy stays: {path}',{path:copy});
        else{drop();say('board_same','nothing changed');}
        return;}
      readAction({cwd:process.cwd(),step:'save',sign:opened.sign,copy},'board',true).then(saved=>{
        // (12-09: another write holding the board, and a board that could not be written, are said as such; the text stays in its copy)
        if(!saved?.ok){const [name,words]={changed:['board_changed','not saved: the board changed meanwhile · your text: {path}'],
          busy:['board_busy','not saved: another write holds the board · your text: {path}'],
          'board-unwritten':['board_unwritten','not saved: the board could not be written · your text: {path}']}[saved?.reason]
          ||['board_failed','not saved · your text: {path}'];say(name,words,{path:copy});return;}
        if(saved.changed===0)say('board_blank','saved · only blank lines changed, no one told');
        else if(!(saved.stewards>0))say('board_no_steward','saved · no steward to tell');
        else say(saved.lost?'board_notice_failed':'board_told',saved.lost?'saved · a notice was not queued':'saved · told {n} steward(s)',{n:String(saved.stewards)});
      });
    });
    if(!opens){drop();boardEditing=false;}
  });
}
// Footer is serialized once by the scratch VT; child parser state stays untouched.
let displayFooter='';
function applyLayout() {
  if(relay)return;
  if(succeeding){layoutDeferred=true;return;}
  if(fleetView){fleetView.child.resize(cols,rows);fleetView.terminal.resize(cols,rows);repaintWhole();schedule();return;}
  refold();wasPinned=pinned();
  pick=null;child.resize(nativeColumns(),nativeRows());terminal.resize(nativeColumns(),nativeRows());repaintWhole();footerLast='\0';
  // A table popup is Fleet's table at the popup's width: read again at the new one. Rows laid out at the
  // old width (Fleet's lines above the status document) are not drawn at the new one: the document stands
  // alone until the new read.
  if(table&&POPUP_KIND[table.kind]&&table.width!==panelView.popupWidth(cols,tableKind(table.kind))){table.width=panelView.popupWidth(cols,tableKind(table.kind));
    if(listed(table.kind)&&table.loaded&&Array.isArray(table.doc)){table.head=[];if(!table.listing)table.rows=[...table.doc];}
    askTable();}
  emit('\x1b[0m\x1b[2J');rebuildDisplay();schedule();queueProjection();
}
// A redraw waits 25 ms to gather the events that come with it. A change seen only in a folder
// watched whole (a folder of records may change many times a second) redraws at most once a second:
// it waits for the second since the last redraw began, and the last change always lands. Any other
// request keeps the 25 ms wait, and that redraw carries the folder's changes as well.
// `pause` is that folder's (true), or its own number of milliseconds (`TIMES_PAUSE`), counted the same way.
function queueProjection(pause=false) {
  if(ended||relay||succeeding)return;
  const now=Date.now(),wait=pause===true?FOLDER_PAUSE:pause,delay=wait?Math.min(wait,Math.max(25,projectionStarted+wait-now)):25;
  if(projectionTimer){if(projectionDue<=now+delay)return;clearTimeout(projectionTimer);}
  nativeSelectionRevision=-1; // Existing lifecycle/file events may settle a prior observation.
  projectionDue=now+delay;
  projectionTimer=setTimeout(()=>{projectionTimer=undefined;projectionStarted=Date.now();projection();},delay);
}
const FOLDER_PAUSE=1000;let projectionDue=0,projectionStarted=0;
// The usage records and the Git display are shared by every window and written again at every look at them, by any
// window or launch, nearly always with nothing new but the time of the look. That says nothing the panel shows, so it
// redraws at most once in this long (what the panel words from an age still follows); a new value redraws as before.
const TIMES_PAUSE=15000,SHARED_LOOK=/[\\/](?:usage|git-display)[\\/][^\\/]+\.json$/;
const LOOK_TIMES=/"(?:observed|completed|fetched|attempted)_at":\s*[\d.eE+-]+/g,lookWords=new Map();
function onlyTimes(file) {
  if(!SHARED_LOOK.test(file))return false;
  let words='';
  try{if(fs.statSync(file).size<=65536)words=fs.readFileSync(file,'utf8').replace(LOOK_TIMES,'');}catch{}
  const same=!!words&&lookWords.get(file)===words;
  if(lookWords.size>=64)lookWords.clear();
  lookWords.set(file,words);
  return same;
}
// The memory store is one file for every project: an exchange between hosts writes it for ten seconds and more on end,
// and every window redrew all the while. A new record may take its place on the panel within the same pause.
const MEMORY_STORE=/[\\/]memory\.db(?:-wal)?$/;
const unhurried=file=>MEMORY_STORE.test(file)||onlyTimes(file);
// A folder is its device, inode and birth time: one made again at the same path is another
// folder even when it is given the old inode number again.
function folderIdentity(directory){try{const s=fs.statSync(directory);return [s.dev,s.ino,s.birthtimeMs].join(':');}catch{return '';}}
// A target that ends in the path separator is a folder watched whole: any entry written,
// replaced, added or removed in it redraws, however many files it holds.
// A watched folder removed, renamed away or made again leaves its watch on the old folder: the
// watch is dropped at that event, or at the next projection's observation, and made again.
// A folder's watch that fails stays as failed until the next projection's observation makes it
// again. Made again for its failure alone (the same folder, the same targets), it asks no 25 ms
// redraw: its re-read takes a folder's once-a-second pace, so a watch failing again and again is
// made again, and redrawn for, at most once a second, the last change still drawn. A watch on a
// file target keeps its own way: dropped at the failure, made again as a new watch at the next
// projection.
// Every path named is watched, in at most WATCH_FOLDERS folders: a watch costs a folder, not a file. (A limit on
// the paths left out the last ones: a session with many messages names a pending row for each, and its questions and
// route states stood after them.)
const WATCH_FOLDERS=64;
function observeFiles(paths) {
  const wanted=new Map(),standing=new Map();let changed=false;
  for(const target of Array.isArray(paths)?paths:[]){
    if(typeof target!=='string'||!path.isAbsolute(target)||target.length>4096)continue;
    const named=target.endsWith(path.sep)?target.slice(0,-1)||path.sep:path.dirname(target);
    let directory=standing.get(named);
    if(!directory){
      for(directory=named;!fs.existsSync(directory)&&path.dirname(directory)!==directory;)directory=path.dirname(directory);
      standing.set(named,directory);
    }
    if(!wanted.has(directory)){if(wanted.size>=WATCH_FOLDERS)continue;wanted.set(directory,new Set());}
    wanted.get(directory).add(target);
  }
  for(const [directory,row] of watchers)if(!wanted.has(directory)){row.watch.close();watchers.delete(directory);changed=true;}
  for(const [directory,paths] of wanted){
    // A different order or a repeated path leaves the same read-before-watch gap.
    const targets=[...paths].sort();
    const existing=watchers.get(directory),identity=folderIdentity(directory);
    const retried=!!existing?.failed&&existing.identity===identity&&JSON.stringify(existing.targets)===JSON.stringify(targets);
    if(existing&&(existing.failed||existing.identity!==identity)){existing.watch.close();watchers.delete(directory);}
    else if(existing){if(JSON.stringify(existing.targets)!==JSON.stringify(targets))changed=true;existing.targets=targets;continue;}
    try{
      const row={targets,identity};
      // Only folders watched whole among the targets: their changes take the once-a-second pace.
      const folder=hits=>hits.length>0&&hits.every(target=>target.endsWith(path.sep));
      row.watch=fs.watch(directory,(event,name)=>{
        if(watchers.get(directory)!==row)return;
        const changed=name?path.join(directory,String(name)):directory;
        // The watched folder's own removal or move comes under its own name.
        if(event==='rename'&&(name===path.basename(directory)||folderIdentity(directory)!==row.identity)){
          if(row.targets.some(target=>statusTargets.has(target)))statusDirty=true;
          row.watch.close();watchers.delete(directory);queueProjection(folder(row.targets));return;
        }
        const hits=name?row.targets.filter(target=>target===changed||target.startsWith(changed+path.sep)
          ||target.endsWith(path.sep)&&changed.startsWith(target)):row.targets;
        // A change on a path the status value names: the value (and a standing status popup) is read again.
        if(hits.some(target=>statusTargets.has(target)))statusDirty=true;
        if(hits.length){
          // The native's own turn record is read at once; the rest waits for the projection.
          if(turnRecord&&(changed===turnRecord||!name))readTurnRecord();
          queueProjection(!!name&&(folder(hits)||unhurried(changed)&&TIMES_PAUSE));
        }
      });
      // Only a folder watched whole stays as failed (its slow, once-a-second remake). A file target's
      // watch is dropped and made again at the projection as before this PR.
      row.watch.on('error',()=>{row.watch.close();
        if(row.targets.some(target=>target.endsWith(path.sep)))row.failed=true;
        else if(watchers.get(directory)===row)watchers.delete(directory);
        sourceError={reason:'file-observation-unavailable'};queueProjection(true);});
      watchers.set(directory,row);
      if(retried)queueProjection(true);else changed=true;
    }catch{sourceError={reason:'file-observation-unavailable'};}
  }
  return changed;
}
// 11-15 (popup design, "while it stands"): a standing routes popup is read again when this session's
// route rows change, never on a timer.
let popupKeys={};
function refreshPopups(panel){
  const keys={NOW:JSON.stringify(panel.now||''),ROUTE:JSON.stringify([(Array.isArray(panel.routes)?panel.routes:[]).map(r=>[r.id,r.title,r.state,r.kind,r.stage,r.outcome,r.elapsed]),panel.route_label]),
    MEM:JSON.stringify((Array.isArray(panel.memory_items)?panel.memory_items:[]).map(m=>m&&m.id)),SAID:JSON.stringify(panel.said||'')};
  keys.DISCUSSION=JSON.stringify((Array.isArray(panel.directions)?panel.directions:[]).filter(d=>d?.kind==='talk').map(d=>[d.path,d.stamp,d.rows]));
  const changed=name=>popupKeys[name]!==undefined&&popupKeys[name]!==keys[name];
  const route=table&&table.kind==='ROUTE'&&changed('ROUTE');
  // A standing NOW list reads again when this session's NOW changed (the read it holds is still the one shown).
  const now=table&&table.kind==='NOW'&&!table.page&&table.list&&changed('NOW');
  // (12-22: the MEM popup's list when the panel's own newest records changed)
  const mem=table&&table.kind==='MEM'&&changed('MEM'),said=table&&table.kind==='SAID'&&changed('SAID');
  const talk=table&&table.kind==='DISCUSSION'&&changed('DISCUSSION');
  // The key is in place before the reading it starts, so what it reads is kept under the key it stands for.
  popupKeys=keys;
  if(route||now||mem||said||talk)askTable();
}
async function projection() {
  if(!sid||ended||relay||succeeding)return;if(projecting){projectionPending=true;return;}
  projecting=true;projectionPending=false;const selected=selection;
  try{
    const asked=++clock;
    const data=await source('projection',{side:geometry().side,columns:openColumns(),popup_columns:panelView.popupWidth(cols,'question'),table_columns:panelView.popupWidth(cols,'table')-4,rows,state,expanded,native_context:nativeContext?.percent,native_badges:nativeMcp?{...(nativeContext||{}),mcp:nativeMcp}:nativeContext,retained_questions:block.references(),upgrade_note:upgradeNoteNow(),upgrade_reason:upgradeReason,
      ...(typeof displayValues.model==='string'&&displayValues.model?{native_model:displayValues.model}:{})});
    if(relay||selected!==selection)return;if(!data.ok){sourceError=data;return;}sourceError=undefined;
    turnRecord=harness==='claude'&&typeof data.turn_record==='string'&&path.isAbsolute(data.turn_record)?data.turn_record:'';
    // Claude's record is read here as well, by the host itself: one reading rule (a dialog
    // keeps the previous reading), and the file as it is now.
    if(turnRecord)readTurnRecord();
    else noteTurn(['idle','working','blocked'].includes(data.native_turn)?data.native_turn:'',asked);
    // Close the read-before-watch gap once when the input set changes.
    lastWatch=Array.isArray(data.watch)?data.watch:[];
    if(observeFiles([...lastWatch,...statusTargets]))projectionPending=true;
    refreshPopups(data.panel||{});
    observeStatus(data.panel||{});
    const freshDisplay=Object.fromEntries(Object.entries(data.native_display||{}).filter(([,value])=>value!=null));
    if(harness==='codex'){
      const {model,effort,codex_turn_model_at:turnAt,...other}=freshDisplay;
      // Codex rollout timestamp example: 2026-09-30T01:00:00.000Z.
      // An untimed turn can replace a startup or legacy seed value. A confirmed
      // local selection yields only when the turn's own time reaches the choice.
      if(model&&(!displayValues.model||Number.isFinite(turnAt)&&(!codexChoiceAt||turnAt>=codexChoiceAt))){
        codexChoiceAt=0;
        displayValues={...displayValues,model,effort:effort??''};
      }
      displayValues={...displayValues,...other};
    }else displayValues={...displayValues,...freshDisplay,...nativeSelected};
    publishNativeDisplay();
    const key=JSON.stringify([harness==='claude'?null:[data.footer,data.segments],data.lines,data.block,data.questions,data.help,data.native_footer,data.panel,
      harness==='codex'?[displayValues.model,displayValues.effort]:null,cols,expanded,currentDelivery,heldBytes,state,shownState(),upgradeNoteNow()]);
    if(key===projectionKey)return;const oldHeight=height();projectionKey=key;nativeFooter=data.native_footer||null;footer=data.footer;footerSegments=data.segments||[];panelLines=data.lines;panelSections=data.block;panelModel={...data.panel,status_doc:statusDoc(),backlog_doc:backlogDoc(),board_doc:boardDoc(),answerable:data.questions?.some(item=>item.answerable===true&&(item.request_state||'open')==='open')};block.update(data.questions,data.help,data.block);if(height()!==oldHeight)applyLayout();else rebuildDisplay();
    // (the messages popup's past ones: asked only when what is past changed, or a line or a content of them is still to read)
    if(table?.kind==='MESSAGES')askPast(table);
  }finally{projecting=false;if(projectionPending)queueProjection();}
}
// Claude's statusline row may be blanked only while this visible panel paints
// the same session's groups that row carries: number and project, Git, context,
// the answer wait, the route count, 5h/7d and running jobs. A group the panel
// paints counts even when its row is cut to the panel's width; only a group
// the panel does not paint at all (short of rows, a read page, settings) keeps
// the native rows, so no value leaves the screen. Spec rule 49 (c): the folded
// strip takes that row's place while it paints its session row (the strip carries
// no Git or job row), so a value never shows twice; the row keeps the notice.
// 11-16 (the person: "맨 아래줄이 비면이 아니고 항상 비우라고 그냥"): the window's last line is always the shell's one line
// (below), in every harness; what a harness drew there is not shown. The line is found on the native screen
// (Claude: the rows its recorded status text fills; Codex: its footer row; OpenCode: its bottom bar) and
// written over in the painted copy only; the native screen keeps what it drew, and the shell reads from it.
function claudePanelPainted(){
  return harness==='claude'&&!relay&&!ended&&!fleetView&&activated&&!!sid&&!settings&&height()>0;
}
// The release this window runs, as the installed folder's name says (`v4.40.0`); none for a source checkout.
const releaseVersion=(()=>{const m=/[\\/]releases[\\/](v\d+(?:\.\d+)*[^\\/]*)[\\/]/.exec(myRelease||'');return m?m[1]:'';})();
// The line: two cells in, the working folder (home as `~`, cut from the front with `…` when it is wider than what
// the right text leaves), `hearting v<version>` at the right end, both dim; a newer installed release waiting (this
// window an old one) puts its words in the right text's place.
function footerLine(width){
  const room=Math.max(0,width-3),note=String(panelModel.footer_notice||'').replace(/[\x00-\x1f\x7f]/g,' ');
  const right=note||('hearting'+(releaseVersion?' '+releaseVersion:''));
  let rightText='',used=0;for(const c of right){const w=cellWidth(c);if(used+w>room)break;rightText+=c;used+=w;}
  let path='';
  const left=room-used-(used?2:0);
  if(left>=2){
    const chars=[...String(panelModel.footer_path||'').replace(/[\x00-\x1f\x7f]/g,' ')];
    let w=chars.reduce((n,c)=>n+cellWidth(c),0);
    if(w>left){let cut=[];w=1;for(let i=chars.length-1;i>=0;i--){const cw=cellWidth(chars[i]);if(w+cw>left)break;cut.unshift(chars[i]);w+=cw;}path='…'+cut.join('');}
    else path=chars.join('');
  }
  const pathWidth=[...path].reduce((n,c)=>n+cellWidth(c),0);
  return '\x1b[0m  \x1b[2m'+path+' '.repeat(Math.max(0,room-pathWidth-used))+rightText+'\x1b[0m'+' '.repeat(Math.max(0,width-2-Math.max(room,pathWidth+used)));
}
let claudeStatus={key:'',value:null};
function claudeStatusRecord(){
  try{
    const s=fs.lstatSync(path.join(dir,'claude-status.json'));
    if(!s.isFile()||s.uid!==process.getuid()||s.size>65536)return null;
    const key=[s.ino,s.size,s.mtimeMs].join(':');
    if(key!==claudeStatus.key)claudeStatus={key,value:JSON.parse(fs.readFileSync(path.join(dir,'claude-status.json'),'utf8'))};
    return claudeStatus.value;
  }catch{return null;}
}
function rawRelay() {
  if(relay||ended)return;
  if(!activated){bypass();return;}interruptLatency('transition');relay=true;state='unknown';empty=false;
  // A display lost while frozen for hand-over reads again: the relay needs the PTY and the keyboard.
  // Ending this side of the hand-over channel first tells the owner (`eof`), so it drops the successor
  // before that one is told to read; a `retire` already sent still arrives and ends this host.
  if(succeeding){succeeding=false;try{successionChannel?.end();}catch{}try{child.resume();process.stdin.resume();}catch{}}
  if(fleetView){try{if(fleetView.editor)fleetView.child.kill();else fleetView.child.write('q');}catch{}fleetView=undefined;}
  table=null;heldStop();
  clearTimeout(frameTimer);clearTimeout(projectionTimer);clearTimeout(beatTimer);frameTimer=projectionTimer=beatTimer=undefined;
  mouseInput?.flush();
  // 11-26: the outer terminal goes back to the native's own modes. What the host turned on for itself (bracketed
  // paste while the question popup had the keys, the panel's mouse) goes off; what the native asked for stays.
  let own='';
  try{
    const m=terminal.modes,mouse=({x10:9,vt200:1000,drag:1002,any:1003})[m.mouseTrackingMode];
    const modes=new Map([[2004,m.bracketedPasteMode],[1,m.applicationCursorKeysMode],
      ...[9,1000,1002,1003].map(n=>[n,n===mouse]),[1006,!!mouse],[1004,m.sendFocusMode]]);
    for(const enabled of [false,true])for(const [mode,value] of modes)
      if(!!value===enabled&&paintedModes.has(mode)&&paintedModes.get(mode)!==enabled){own+=`\x1b[?${mode}${enabled?'h':'l'}`;paintedModes.set(mode,enabled);}
  }catch{}
  try{terminal.dispose();}catch{}
  for(const vt of displayVTs)try{vt.dispose();}catch{}
  displayVTs.clear();
  for(const row of watchers.values())row.watch.close();watchers.clear();
  try{emit('\x1b[0m'+own+'\x1b[?25h\x1b[2J\x1b[H');}catch{}
  try{child?.resize(cols,rows);}catch{}
}
// A display exception never owns the lifetime of the native terminal.
function displayFailure(){if(relay)process.exit(1);rawRelay();}
process.on('uncaughtException',displayFailure);
process.on('unhandledRejection',displayFailure);
process.stdout.on('error',()=>process.exit(1));
process.stdin.on('error',()=>process.exit(1));

async function releaseHeld(ref,cancel=false) {
  if(currentDelivery!==ref||releasing===ref)return;releasing=ref;
  // No new direct writes may overtake keys the owner is still draining.
  process.stdin.pause();
  await inputOwner.release(ref,cancel);
  if(currentDelivery===ref){currentDelivery=undefined;heldBytes=0;if(state==='submitting'){state='unknown';eventMark=++clock;}queueProjection();}
  releasing=undefined;process.stdin.resume();rebuildDisplay();
}
// The native cells the form and draft judgments read (session_shell.screen_lines), as [text, dim]
// runs per row, the whole viewport; a run in reverse video (a TUI's cursor block, the evidence
// that a bright first cell is the cursor on a faint suggestion) is [text, dim, true]. A row ends
// at its last cell that is not a blank: no judgment reads a blank at a row's end (each strips it
// and reads no brightness of a space), and carrying them made every request grow with the
// window's width (11-27: a 121 × 537 window's empty screen alone was 65 KB). A screen too large
// for one request is never cut: it is not read (`screen-large`).
function screenSnapshot() {
  const lines=[],buffer=terminal.buffer.active;
  for(let y=0;y<terminal.rows;y++){
    const line=buffer.getLine(buffer.viewportY+y),runs=[];
    for(let x=0;x<terminal.cols;x++){
      const cell=line?.getCell(x);if(!cell||!cell.getWidth())continue;
      const dim=!!cell.isDim(),inverse=!!cell.isInverse(),text=cell.getChars()||' ',previous=runs[runs.length-1];
      if(previous&&previous[1]===dim&&(previous[2]===true)===inverse)previous[0]+=text;
      else runs.push(inverse?[text,dim,true]:[text,dim]);
    }
    while(runs.length){const run=runs[runs.length-1];run[0]=run[0].replace(/ +$/,'');if(run[0])break;runs.pop();}
    lines.push(runs);
  }
  return lines;
}
// Returns why the reading gave no answer for the screen it was asked about ('moved': the screen,
// input or lifecycle changed meanwhile; 'unavailable': the backend did not answer), or '' when it did.
async function refreshReadiness() {
  // `arguments[0]` true: a courier's reading of OpenCode's home route before its first input (`source`).
  const home=arguments[0]===true;
  // A previous empty frame cannot acknowledge bytes still waiting inside the
  // native input loop. Untouched startup or an exact submitted frontier can be
  // corroborated by the screen/native-idle observation; so can keys the native
  // took without a turn (a local command's menu, an Esc, an erased draft: no
  // prompt callback follows them) once the keys have been quiet for
  // KEY_QUIET_MS and it has painted after the last text they put in (`typed`).
  // A reading of that screen as idle with an empty composer settles them; a
  // draft or form it shows keeps them unsettled, and a typed text the native has
  // not painted yet, or a reading within the quiet time (an Enter whose turn has
  // not called back yet, a slow native's old screen), proves nothing (11-16: a
  // window stayed undeliverable for hours after `/model`). Any other key (a lone
  // Esc, a Backspace, an unknown one, a click, the terminal's own replies) owes no
  // repaint: over an empty composer it paints nothing, so waiting for one waited
  // for the next prompt (11-16 after an Esc, 12-23 after any key that did
  // nothing). OpenCode's focus can leave the composer while the composer still
  // reads empty (a dialog over the transcript, its terminal pane): after a key or
  // a click its reading needs the caret in the composer (`composerCaret`).
  // NOTE: OpenCode peer rows no longer enter by this screen inject (`deliver_pending` leaves them to
  // the plugin path), so this settle reading is not used by the OpenCode peer path.
  const inputSettled=nativeEpoch===0||(submitted>=0&&submitted===nativeEpoch);
  const untyped=typed<=Math.max(submitted,0);
  const painted=!inputSettled&&(screenRevision>typedRevision||untyped)&&performance.now()-keyAt>=KEY_QUIET_MS;
  const loneEscape=keyTail==='\x1b'&&!paste;
  // A preselect pane (no SID yet) reads its composer through this same path: the
  // reading's own refusal keeps it not empty, so a draft typed just before a
  // select is seen here instead of through a stale same-epoch screen verdict.
  if(relay||paste||(keyTail&&!(loneEscape&&painted))||currentDelivery||(!inputSettled&&!painted)){
    empty=false;lastHold=currentDelivery?'busy':relay?'unobserved':'unsettled';return '';}
  // A lifecycle event that arrives meanwhile is newer than this observation.
  const before=epoch,selected=selection,revision=screenRevision,observed=sequence,frontier=nativeEpoch;
  const heldBefore=lastHold;
  const result=await source('readiness',{screen:screenSnapshot(),state,
    // Keys typed after the last submitted turn or the person's own Enter may go
    // elsewhere than the box on the screen: then the caret has to stand in it
    // (`_draft_state`). An Enter that ran a local command (`/model`) starts no
    // turn, yet it emptied the box all the same. OpenCode's can also have opened
    // a dialog over it, as a click can: only a turn ends its doubt.
    composerTouched:harness==='opencode'?Math.max(edited,moused)>Math.max(submitted,0):edited>Math.max(submitted,lastEnter,0),
    ...composerCaret(),
    ...(state==='idle'&&stoppedAt>0?{stoppedAt}:{})},home);
  if(before!==epoch||selected!==selection||revision!==screenRevision||observed!==sequence||currentDelivery){empty=false;return 'moved';}
  empty=result.ok===true&&result.ready===true&&retireKeys.size===0;
  restedAt=result.ok===true&&result.idle===true?sequence:-1;
  unseen=empty&&typeof result.unseen==='string'?result.unseen:'';
  lastSaw=typeof result.saw==='string'?result.saw:'';
  lastHold=empty?'':HOLD_OF[result.reason]||'unobserved';
  if(lastHold!==heldBefore)queueDisplay();   // a sent answer's line says why it waits (`block.sent`)
  if(empty&&loneEscape)keyTail='';
  // What a close still has to wait for is not settled by a reading that only a message may trust.
  if(empty&&!unseen&&!inputSettled){submitted=frontier;lastEnter=Math.max(lastEnter,frontier);composer.emptied();}
  if(empty&&state!=='idle'){state='idle';queueDisplay();queueProjection();}
  return result.ok===true||result.reason==='screen-large'?'':'unavailable';
}
function observeInput(data, pickerKeys=false) {
  // All keys invalidate an in-flight observation, but only native-bound bytes
  // can leave an unsubmitted native draft. Block/Fleet keys have no such bytes.
  epoch+=data.length;empty=false;const before=nativeEpoch,typedBefore=typed;
  // An Esc that stood alone was its own key: what the person types later is text, not its Alt key.
  if(keyTail==='\x1b'&&!paste&&performance.now()-keyAt>=LONE_ESC_MS)keyTail='';
  for(let offset=0;offset<data.length;offset++) {
    nativeEpoch++;
    const c=String.fromCharCode(data[offset]);
    if(pickerKeys&&!paste&&!keyTail&&(c==='\r'||c==='\n'||c==='s')
        &&harness==='codex'&&sid&&nativeDisplay.codexModelPicker(terminal,c==='s'))codexPickerInput=nativeEpoch;
    // A string the terminal sends (an OSC or DCS reply) ends at BEL or ST. An
    // Escape that starts no ST, or another control byte, ends it unfinished (as
    // typed) and is read as the key it is: a paste's start, an Enter.
    if(/^\x1b[\]P_]/.test(keyTail)){
      if(keyTail.endsWith('\x1b')&&c!=='\\'){typed=edited=nativeEpoch;composer.unknown();keyTail='\x1b';}
      else if(c<' '&&c!=='\x07'&&c!=='\x1b'){typed=edited=nativeEpoch;composer.unknown();keyTail='';}
    }
    if(keyTail){
      // An Escape after a lone Escape: that one was its own key.
      if(keyTail==='\x1b'&&c==='\x1b'&&!paste)continue;
      keyTail+=c;
      const string=/^\x1b[\]P_]/.test(keyTail);
      // FocusIn/FocusOut report terminal focus, not a composer edit. Keep the
      // observation epoch above, including split reports; pasted bytes count.
      if(!paste&&(keyTail==='\x1b[I'||keyTail==='\x1b[O')){nativeEpoch-=keyTail.length;keyTail='';}
      else if(keyTail==='\x1b[200~'){paste=true;keyTail='';}else if(keyTail==='\x1b[201~'){paste=false;keyTail='';typed=edited=nativeEpoch;eraseStreak=false;}
      else if(keyTail==='\x1b[3~'){eraseStreak=true;composer.escape(keyTail);keyTail='';}
      // Escape then one letter that opens no CSI, SS3 or string (`[`, `O`, `]`, `P`, `_`) is a whole key (Alt+letter).
      else if(string?c==='\x07'||keyTail.endsWith('\x1b\\'):keyTail.length>2&&/[\x40-\x7e]/.test(c)||keyTail.length===2&&!/[\x1b\[O\]P_]/.test(c)){
        const quiet=QUIET_KEY.test(keyTail);
        if(MOUSE_KEY.test(keyTail))moused=nativeEpoch;
        else if(!quiet&&!CURSOR_KEY.test(keyTail)){edited=nativeEpoch;eraseStreak=keyTail==='\x1b\x7f';}
        if(composer.escape(keyTail,quiet))typed=nativeEpoch;
        keyTail='';
      }
      else if(keyTail.length>(string?512:64)){typed=edited=nativeEpoch;eraseStreak=false;composer.unknown();keyTail='';}
    }
    else if(c==='\x1b')keyTail=c;
    else if(!paste&&(c==='\x01'||c==='\x05'||c==='\x02'||c==='\x06'))composer.byte(data[offset]); // Ctrl-A/E/B/F: caret only, never a draft edit
    else {
      edited=nativeEpoch;eraseStreak=c==='\x7f'||c==='\x08'||c==='\x15'||c==='\x17';
      if(!paste&&(c==='\r'||c==='\n'))stoppedAt=0;
      // An Enter took what shows (a turn, a local command, a menu's choice). On blanks alone it does
      // nothing, and Ctrl-J starts a new line in all three: neither empties the composer.
      if(paste||c!=='\r'){if(composer.byte(data[offset],paste))typed=nativeEpoch;}else if(composer.enter())lastEnter=nativeEpoch;
    }
    if(paste){typed=edited=nativeEpoch;eraseStreak=false;}
  }
  // A focus report alone is no key: it neither restarts the quiet time nor owes a repaint.
  if(nativeEpoch!==before||keyTail){keyRevision=screenRevision;keyAt=performance.now();}
  if(typed!==typedBefore)typedRevision=screenRevision;
}
function observeReport(data){epoch+=data.length;empty=false;}
function openSettings(){
  block.leave();epoch++;
  settingsTail='';settingsPaste=false;
  const opened=settings=settingsPopup.create(displayConfiguration);
  queueDisplay();
  // Catalog reads can run harness CLIs. Keep them off the projection and input worker.
  function show(kind,result){
    if(settings!==opened)return;
    settingsPopup.loaded(opened,kind,result);queueDisplay();
  }
  source('fleet-settings',{action:'read'}).then(result=>show('fleet',result));
  readAction({action:'read'},'model-settings',true).then(result=>show('models',result),()=>show('models',null));
  // Install and sign-in are asked of the agent CLIs once per opening.
  readAction({action:'read'},'harness-settings',true).then(result=>show('harnesses',result),()=>show('harnesses',null));
}
async function applySettings(){
  const current=settings;if(!current||current.saving)return;
  const width=current.before.side_width;
  const saved=settingsPopup.save(current,(op,values)=>
    readAction({action:'write',settings:values},op,true).catch(()=>({ok:false})));
  queueDisplay();
  const ok=await saved;
  if(settings!==current)return;
  if(width!==current.before.side_width)foldByHand(false);
  displayConfiguration=ok?current.before:settingsPopup.panelValues(current);
  if(ok){settings=undefined;settingsPaste=false;}
  queueLayout();
}
function cancelSettings(){if(settings&&!settings.saving){displayConfiguration=settings.before;settings=undefined;queueLayout();}}
let policyPollTimer,policyPolling=false;
function schedulePolicyPoll(){
  // The translation runs elsewhere and the panel never waits for it: while the
  // editor stands open, re-read its lines until they settle (bounded tries).
  if(policyPolling||!settings?.policyOpen||settings.policyData?.state!=='translating')return;
  policyPolling=true;
  const current=settings;let tries=0;
  const poll=()=>{
    if(settings!==current||!current.policyOpen||current.policyData?.state!=='translating'||tries++>=40){
      policyPolling=false;return;
    }
    policyPollTimer=setTimeout(async()=>{
      if(settings!==current||!current.policyOpen){policyPolling=false;return;}
      const result=await source('allocation-policy',{action:'read'}).catch(()=>({ok:false}));
      settingsPopup.loaded(current,'policy',result);queueDisplay();
      poll();
    },1500);
  };
  poll();
}
async function applyPolicySave(){
  const current=settings;if(!current||current.policySaving||!current.policyOpen)return;
  const saved=settingsPopup.savePolicy(current,(op,values)=>
    readAction({action:'write',settings:values},op,true).catch(()=>({ok:false})));
  queueDisplay();
  await saved;
  if(settings!==current)return;
  queueDisplay();
  schedulePolicyPoll();
}
function settingsEffect(effect){
  if(effect==='save')applySettings();
  else if(effect==='policy-save')applyPolicySave();
  else if(effect==='cancel')cancelSettings();
  else if(effect==='preview'){displayConfiguration=settingsPopup.panelValues(settings);queueLayout();}
  else queueDisplay();
  schedulePolicyPoll();
}
function panelAction(action){
  epoch++;empty=false;
  if(settings?.saving)return;
  if(action==='settings'){openSettings();return;}
  // Spec rule 49 (b), (c): the fold button folds the panel; a press on the folded strip opens it.
  if(action==='fold'||action==='unfold'){foldByHand(action==='fold');applyLayout();return;}
  // 11-15 (popup design E): a press on a section (its head or a row, beside or in the folded strip)
  // opens its popup over the window; nothing opens in place.
  if(action==='question'||action.startsWith('question:')){openPopup('QUESTIONS',action.slice(9),false,'row');return;}
  if(action==='steward'&&!settings){openPopup('STEWARD');return;}
  // 11-27: a press on the RESOURCES head opens its rows, or folds them again.
  if(action==='resources'&&!settings){resourcesOpen=!resourcesOpen;queueDisplay();return;}
  // 12-01: a press on a tab's name shows that tab; the box it shows starts at its top.
  if(action.startsWith('tab:')&&!settings){const next=action.slice(4);if(next!==panelTab&&panelView.tabs.includes(next)){panelTab=next;routeScroll=0;}queueDisplay();return;}
  // 12-18: a finished result row's ✕ button closes that result (the rest of its row still opens it).
  if(action.startsWith('dismiss-result:')&&!settings){resultsDismiss([action.slice('dismiss-result:'.length)]);return;}
  if(action.startsWith('popup:')&&!settings){
    const [,name,...rest]=action.split(':');
    // 12-18: RESULTS is no section of the ←→ cycle (the +N button opens it); it stands in the
    // sections line only while its own popup stands (popupNow).
    if(SECTIONS.includes(name)||name==='RESULTS'||name==='DISCUSSION'||name==='GOAL'){openPopup(name,rest.join(':'),name==='ROUTE');return;}
  }
  queueDisplay();
}
// Scroll the route box by `delta` routes; a box that shows every route keeps still.
function scrollRoutes(delta){
  if(!routeArea||!routeArea.max)return false;
  const next=Math.max(0,Math.min(routeArea.max,routeScroll+delta));
  if(next!==routeScroll){routeScroll=next;queueDisplay();}
  return true;
}
let settingsTail='',settingsEscapeTimer,settingsPaste=false;
function settingsInput(data){
  clearTimeout(settingsEscapeTimer);
  const s=settings;
  let input=settingsTail+s.decoder.write(data);settingsTail='';
  while(input&&settings===s){
    if(settingsPaste){
      const end=input.indexOf('\x1b[201~');
      let n=0;if(end<0)for(let i=5;i>0;i--)if(input.endsWith('\x1b[201~'.slice(0,i))){n=i;break;}
      if(s.policyOpen)settingsEffect(settingsPopup.key(s,input.slice(0,end<0?input.length-n:end)));
      else if(s.query!=null)settingsPopup.key(s,input.slice(0,end<0?input.length-n:end).replace(/[\x00-\x1f\x7f-\x9f]/g,' '));
      if(end<0){settingsTail=n?input.slice(-n):'';break;}
      settingsPaste=false;input=input.slice(end+6);continue;
    }
    if(input.startsWith('\x1b[200~')){settingsPaste=true;input=input.slice(6);continue;}
    if(/^\x1b(?:\[[0-9;]*|O)?$/.test(input)){
      settingsTail=input;
      if(input==='\x1b')settingsEscapeTimer=setTimeout(()=>{
        if(settings===s&&settingsTail==='\x1b'){settingsTail='';settingsEffect(settingsPopup.key(s,'\x1b'));}
      },25);
      break;
    }
    const k=/^\x1b(?:\[[0-?]*[ -/]*[@-~]|O.|[^\x1b])/.exec(input)?.[0]||String.fromCodePoint(input.codePointAt(0));
    input=input.slice(k.length);
    settingsEffect(settingsPopup.key(s,k.replace('\x1bO','\x1b[')));
  }
  queueDisplay();
}
function panelMouse(code,x,y,release){
  if(fleetView||paste||relay)return false;
  if(settings)return true;
  const g=geometry(),local=x-1-g.panelColumn,row=y-1-panelRow();
  if(dragging){
    if(!release){displayConfiguration={...displayConfiguration,side_width:Math.max(32,Math.min(80,g.left?x:cols-x+1))};
      queueLayout();}
    // A width set by hand is the person's choice to keep the panel open.
    else{
      dragging=false;foldByHand(false);schedule();
      source('display-settings',{settings:{side_width:displayConfiguration.side_width}}).then(r=>{
        if(!r.ok&&!settings)openSettings();
      });
    }
    return true;
  }
  // The boundary beside the native area resizes: the left edge of a right
  // panel, the right edge of a left one.
  if(g.side&&!g.folded&&local===(g.left?panelColumns()-1:0)&&(code&3)===0&&!release){dragging=true;return true;}
  if(row<0||row>=height()||local<0||local>=panelColumns())return terminal.modes.mouseTrackingMode==='none';
  // The wheel over the route box scrolls it in place (spec rule 23); elsewhere in the panel it does
  // nothing (the other sections read whole in their popups).
  if((code&0xc3)===64||(code&0xc3)===65){if(!release&&!settings&&routeArea&&row>=routeArea.top&&row<=routeArea.bottom)scrollRoutes((code&1)?1:-1);return true;}
  if(release||code>=32||(code&3)!==0)return true;
  // The targets drawn for this very placement are what the person pressed, a queued layout or not.
  if(panelHitsPlacement!==placement())return true;
  const hit=panelHits.find(h=>h.row===row&&local>=h.left&&local<=h.right);
  if(hit){
    panelAction(hit.action);
  }
  return true;
}
function displayReporter(req){
  const row=processRow(req.pid),root=rootNative&&processRow(rootNative.pid);
  return harness==='opencode'&&req.token===token&&row&&row.start===req.start&&root&&root.start===rootNative.start
    &&row.pid===native?.pid&&row.start===native?.start&&descends(req.pid,root.pid)&&sameTerminal(req.pid,root.pid);
}
mouseInput=require('./panel-mouse.cjs')({
  suppressed:()=>relay||!!fleetView,
  pasting:()=>paste||block.pasting||settingsPaste,
  frameLeft:()=>harness==='codex'&&!settings&&!table&&!block.focused&&!currentDelivery
    &&!keyTail&&nativeDisplay.codexComposer(terminal)?.empty,
  bytes:inputBytes,
  mouse:(code,x,y,release,raw)=>{
    if(popupMouse(code,x,y,release))return;
    if(nativePick(code,x,y,release))return;
    if(panelMouse(code,x,y,release))return;
    if(terminal.modes.mouseTrackingMode==='none')return;
    // A left panel moves the native area right; native sees its own columns.
    const offset=geometry().nativeColumn;
    if(offset){if(x<=offset)return;raw=Buffer.from(`\x1b[<${code};${x-offset};${y}${release?'m':'M'}`,'latin1');}
    nativePointer(code,release,raw);
  }
});
// 11-15: while the popup stands it owns the pointer: a press outside it (on the native or the
// panel) closes it and goes nowhere else, `✕` closes it, the wheel over it reads its question on;
// nothing reaches a native that reads the mouse (Codex, OpenCode).
// The release of the press that closed it is its own too.
let popupPressed=false;
// 12-26: the selection in the popup standing (see `popupPress`), the press that began it, and until when its top line says `copied`.
let popPick=null,popPressed=null,copiedUntil=0,copiedTimer=null;
function popupMouse(code,x,y,release){
  if(release&&popupPressed){popupPressed=false;return true;}
  // The drag that follows the press which closed it is its own too, up to the release.
  if(popupPressed&&code>=32&&(code&0xc0)!==64)return true;
  if(!release&&code<32)popupPressed=false;
  const l=popupLayer;
  // (the popup went away under a press: what is left of it is nobody's)
  if(popPick?.live&&(!l||!popupShown())){popPick=null;if(release||code>=32&&(code&0xc0)!==64){popupPressed=!release;return true;}}
  if(!l||!popupShown()||relay||fleetView)return false;
  if(popPick?.live&&popupDrag(l,code,x,y,release))return true;
  const col=x-1,row=y-1,f=l.frame,inside=row>=f.top&&row<f.top+f.height&&col>=f.left&&col<f.left+f.width;
  const cell=popupCell(l,x,y,false);
  if(l.editor){
    if(l.editor!==settings||release||settings.saving)return true;
    if((code&0xc3)===64||(code&0xc3)===65){
      if(inside)settingsEffect(settingsPopup.key(settings,(code&1)?'\x1b[B':'\x1b[A'));
    }else if(code<32&&(code&3)===0){
      const hit=l.hits.find(h=>h.row===row&&col>=h.left&&col<=h.right),s=settings;
      const act=hit&&(()=>{if(settings===s&&!s.saving)settingsEffect(settingsPopup.press(s,hit.action));});
      if(cell)popupPress(l,cell,act,col,row,true);else{popupPressed=true;act?.();}
    }
    return true;
  }
  if((code&0xc3)===64||(code&0xc3)===65){if(!release&&inside){const d=(code&1)?1:-1;if(table){table.scroll=Math.max(0,table.scroll+d);if(table.kind==='ROUTE')table.follow=false;queueDisplay();}else block.wheel(d);}return true;}
  if(release||code>=32||(code&3)!==0)return true;
  const hit=inside&&l.hits.find(h=>h.row===row&&col>=h.left&&col<=h.right);
  // (12-10: while the memo board's input line stands only `✕` leaves it: a press elsewhere, on a row or a section, does nothing)
  const held=table&&table.kind==='BOARD'&&table.line&&!(hit&&hit.action==='popup-close');
  // 12-26: a press on the popup's words waits for its release: a drag from there selects them, and presses nothing.
  if(cell){popupPress(l,cell,held?null:popupTarget(l,hit,row,col),col,row,table?.kind==='STEWARD');return true;}
  popupPressed=true;
  if(held)return true;
  if(!inside||hit&&hit.action==='popup-close'){epoch++;closePopup();return true;}
  // A section's name on the bottom line opens its popup.
  if(hit&&hit.action.startsWith('popup:'))openPopup(hit.action.slice(6));
  return true;
}
// What a press on the popup's words does when it is let go, or null where they have nothing to press.
function popupTarget(l,hit,row,col){
  if(hit&&hit.action==='answer-write')return ()=>block.write();
  if(hit&&hit.action.startsWith('answer-choice:'))return ()=>block.choose(Number(hit.action.slice(14)));
  // A table's row: a route unfolds (pressed again, its page).
  const target=table&&(l.tableHits||[]).find(h=>h.row===row&&col>=h.left&&col<=h.right);
  if(!target)return null;
  return ()=>{
    const [verb,second]=target.action;
    if(table.kind==='ROUTE'&&verb==='route'&&second){if(table.open===second)enterRow();else{table.open=second;table.page=false;table.follow=true;askTable();}}
    else if(verb==='basis'&&second===table.open)enterBasis(table);
    else if(table.kind==='DISCUSSION'&&verb==='fold'&&second)discussionPress(table,second);
    else if(verb==='status'&&second&&statusListing(table))statusActivate(table,second);
    else if(verb==='steward')stewardPress(table,second);
    else if(table.kind==='GOAL'&&verb==='goal'&&second)openPopup('GOAL',second);
    else if(verb==='dismiss-result'&&second)resultsDismiss([second]);
  };
}
// 12-26: dragging over a popup's words selects them (drawn over every row in one look, the frame left out), and the release copies
// them to the outer terminal's clipboard as the native area's does (`nativePick`). Two presses select the link or path under them whole,
// over the rows it was folded onto, else the word; three the line. Where the words are themselves pressed (a choice, a route's row) two
// presses stay two presses unless a link stands there, and a hand that slips one cell still presses. Whether the pointer moved is told on
// the screen, not by the words under it: the popup grows and moves as it is drawn. A target known by its row's number alone (`counted`:
// the settings, the steward's list) is let go where that row says something else by then.
function popupCell(l,x,y,clamp){
  const cx=x-1-l.frame.left-2,cy=y-1-l.frame.top-1;
  if(clamp)return {x:Math.max(0,Math.min(l.inner-1,cx)),y:Math.max(0,Math.min(l.body-1,cy))};
  return cx>=0&&cx<l.inner&&cy>=0&&cy<l.body?{x:cx,y:cy}:null;
}
function popupDragged(p){
  return p.mode!=='cell'||p.from.y!==p.to.y||Math.abs(p.from.x-p.to.x)>(p.act?1:0);
}
const popupRow=(l,y)=>popupGrid(l).buffer.active.getLine(y)?.translateToString(true);
function popupPress(l,cell,act,x,y,counted=false){
  const now=Date.now(),count=popPressed?.at===l.at?picking.clicks(popPressed,cell.x,cell.y,now):1,grid=popupGrid(l);
  popPressed={...cell,time:now,count,at:l.at};
  const link=count>1?picking.linkAt(grid,cell.x,cell.y):null;
  const span=count===1||act&&!link?null:count===3?picking.lineAt(grid,cell.y):link||picking.wordAt(grid,cell.x,cell.y);
  popPick={a:span?span.a:cell,b:span?span.b:cell,mode:span?'span':'cell',live:true,act:span?null:act,at:l.at,from:{x,y},to:{x,y},
    row:counted?popupRow(l,cell.y):undefined};
  if(span)queueDisplay();
}
// The rest of a press on the popup's words. False: the report is no part of it (the wheel, a new press) and goes on as any other.
function popupDrag(l,code,x,y,release){
  const p=popPick;
  if(!release&&code<32){popPick=null;return false;}
  if(p.at!==l.at){popPick=null;popupPressed=!release;return true;}
  if((code&0xc0)===64){popPick=null;popupPressed=true;return false;}
  p.to={x:x-1,y:y-1};
  if(p.mode==='cell')p.b=popupDragged(p)?popupCell(l,x,y,true):p.a;
  if(!release){queueDisplay();return true;}
  p.live=false;
  if(!popupDragged(p)){popPick=null;if(p.row===undefined||popupRow(l,p.a.y)===p.row)p.act?.();queueDisplay();return true;}
  p.text=picking.joinedText(popupGrid(l),p);
  const sequence=picking.copySequence(p.text);
  if(sequence){
    emit(sequence);copiedUntil=Date.now()+COPIED_MS;clearTimeout(copiedTimer);
    copiedTimer=setTimeout(()=>{copiedTimer=null;queueDisplay();},COPIED_MS+20);copiedTimer.unref?.();
  }else popPick=null;
  queueDisplay();return true;
}
const COPIED_MS=1500;
// 11-20: a native that does not read the mouse (`none`) leaves a drag over its area to the shell, which
// is what keeps the panel's presses reported to it: the drag selects text, drawn flipped while it goes,
// and the release copies it to the outer terminal's clipboard (OSC 52) from the shell's own copy of the
// native screen. Two presses on a cell select its word, three its line. A press that does not drag
// does what it did before (nothing). A native that reads the mouse gets every report, as before.
function nativeCell(x,y,clamp){
  const cx=x-1-geometry().nativeColumn,cy=y-1;
  if(clamp)return {x:Math.max(0,Math.min(terminal.cols-1,cx)),y:Math.max(0,Math.min(terminal.rows-1,cy))};
  return cx>=0&&cx<terminal.cols&&cy>=0&&cy<terminal.rows?{x:cx,y:cy}:null;
}
function clearPick(){if(pick){pick=null;queueDisplay();}}
function pickMark(y){return pick?.dragged&&!fleetView?picking.rowSpan(terminal,pick,y):null;}
function finishPick(cell){
  if(cell)pick.b=cell;
  pick.live=false;
  const single=pick.mode==='cell'&&pick.a.x===pick.b.x&&pick.a.y===pick.b.y;
  const sequence=pick.dragged&&!single?picking.copySequence(picking.textOf(terminal,pick)):'';
  if(!sequence)pick=null;else emit(sequence);
  queueDisplay();
}
function nativePick(code,x,y,release){
  if(fleetView||paste||relay||settings)return false;
  if(terminal.modes.mouseTrackingMode!=='none'){clearPick();return false;}
  if((code&0xc0)===64)return false;
  if(pick?.live){
    const cell=nativeCell(x,y,true);
    // A word or a line chosen by presses stays as chosen: the release copies it, motion changes nothing.
    if(pick.mode!=='cell'&&(release||code>=32)){if(release)finishPick(null);return true;}
    if(release){finishPick(cell);return true;}
    if(code>=32){if(cell.x!==pick.b.x||cell.y!==pick.b.y){pick.b=cell;pick.dragged=true;queueDisplay();}return true;}
    // A press while one is held: its release was lost, so that selection ends here and this one begins.
    finishPick(null);
  }
  if(release||code>=32||(code&3)!==0)return false;
  const cell=nativeCell(x,y,false);
  if(!cell)return false;
  const now=Date.now(),count=picking.clicks(pressed,cell.x,cell.y,now);
  pressed={...cell,time:now,count};
  const span=count===2?picking.wordAt(terminal,cell.x,cell.y):count===3?picking.lineAt(terminal,cell.y):null;
  pick={a:span?span.a:cell,b:span?span.b:cell,mode:span?(count===2?'word':'line'):'cell',live:true,dragged:!!span};
  if(span)queueDisplay();
  return true;
}
function nativePointer(code,release,raw){
  // A wheel report scrolls; it neither edits the composer nor clicks away
  // the question block. Like a focus report it invalidates the in-flight
  // observation but leaves no native draft, so a scroll (or the scroll nudge
  // Herdr sends a Claude pane on a recent read) keeps the input settled.
  const wheel=(code&0xc0)===64;
  if(!release&&!wheel&&(code&3)===0){block.leave();queueDisplay();}
  const observe=wheel&&!keyTail&&!paste?observeReport:observeInput;
  if(currentDelivery){inputOwner.hold(raw);observe(raw);heldBytes+=raw.length;return;}
  observe(raw);child.write(raw);
}
// The next input of any kind takes the selection's flipped cells back (a press that starts another
// makes its own); a key typed while one is being dragged ends it.
// 11-26 (review 1861): while the bulk of a paste a pressed key ended in the question popup is dropped (the popup may be
// closed by now), each read is asked first, as it came: the paste's bulk is dropped, never the native's (a read of the
// person's holding several keys is the bulk too); a read holding one key (a mouse or focus report too) and a new paste
// go on their own way.
function enterLatency(data){
  if(!data.length)return;
  const at=performance.now(),overlap=!!liveLatency(at);
  if(overlap){discardLatency('overlap');latencyNext=at+62.5;}
  latencyCounts.events++;
  if(!overlap&&data.length===1&&data[0]>=0x20&&data[0]<=0x7e&&!paste&&!keyTail&&!block.discarding&&!mouseInput.pending())return at;
}
function userInput(data){
  latencyEntry=enterLatency(data);
  try{
    if(block.discarding){data=block.swallow(data);if(!data.length){queueDisplay();return;}}
    if(data.length){epoch+=data.length;empty=false;if(pick&&(!pick.live||data[0]!==27||data[1]!==91||data[2]!==60))clearPick();if(popPick&&!popPick.live){popPick=null;queueDisplay();}mouseInput.feed(data);}
  }finally{latencyEntry=undefined;}
}
function inputBytes(data) {
  if(!data.length)return;
  while(data.length){
    // Mouse-opened shell editors own their visible keys even while a peer's
    // paste is admitted. Only native-directed bytes enter the retained queue.
    if(settings&&!relay){settingsInput(data);epoch+=data.length;return;}
    // 11-15: while a popup stands it takes every key; nothing typed there reaches the native. A lone Esc
    // closes it; Ctrl+] closes it and the rest goes on. A popup not drawn (the host being handed over) owns none.
    if(table&&popupShown()){
      const rest=tableInput(data);epoch+=data.length-rest.length;
      data=rest;queueDisplay();continue;
    }
    if(block.focused&&popupShown()){
      actionLines=[];const rest=block.input(data);epoch+=data.length-rest.length;
      data=rest;queueDisplay();continue;
    }
    // Rule 5 (11-14): a sent answer returns focus to the native input. The lone Esc a person
    // presses right after it, to leave the popup as before, is not the native's interrupt; nor is
    // a lone Enter (11-15), which would submit what stands in the native input.
    if(!block.focused&&!relay&&block.answeredEscape?.(data)){data=data.subarray(1);queueDisplay();continue;}
    if(currentDelivery&&(!block.focused||relay)){
      inputOwner.hold(data);observeInput(data);heldBytes+=data.length;
      if(heldBytes>=65536)process.stdin.pause();if(!relay)rebuildDisplay();return;
    }
    if(relay){child.write(data);return;}
    if(fleetView){
      const view=fleetView;
      if(view.closing){observeInput(data);child.write(data);return;}
      let exit=-1;
      for(let i=0;i<data.length;i++){
        view.inputTail=(view.inputTail+String.fromCharCode(data[i])).slice(-6);
        if(view.inputTail.endsWith('\x1b[200~'))view.paste=true;
        else if(view.inputTail.endsWith('\x1b[201~'))view.paste=false;
        else if(data[i]===0x1d&&!view.paste&&!view.editor){exit=i;break;}
      }
      if(exit<0){view.child.write(data);epoch+=data.length;return;}
      if(exit)view.child.write(data.subarray(0,exit));epoch+=exit+1;
      view.closing=true;
      // Escape belongs to Fleet's own menus/CSI parser. Only our explicit
      // focus key exits the modal. Subsequent bytes immediately use the original
      // native PTY, so a display-host failure cannot lose another held draft.
      view.child.write('\x1b\x1bq');
      const rest=data.subarray(exit+1);if(rest.length){observeInput(rest);child.write(rest);}return;
    }
    // An empty frame can predate typed bytes, or a deletion can still be
    // awaiting paint. Codex handles Left repeat as a cursor move but only
    // a press opens Agents (chat_composer/agents_navigation.rs). Account
    // for the physical cursor key, not a synthetic edit.
    if(data[0]===27&&!paste&&!keyTail&&/^\x1b(?:\[(?:1(?:;1)?)?D|OD)$/.test(data.toString('latin1'))
        &&harness==='codex'&&!block.focused){
      const composer=nativeDisplay.codexComposer(terminal);
      if(composer?.empty&&typed<=Math.max(0,submitted))return;
      if(composer&&(composer.empty||eraseStreak)){
        observeInput(data);child.write(Buffer.from('\x1b[1;1:2D'),latencyWrite());return;
      }
    }
    const offset=data.indexOf(0x1d);
    if(offset<0){
      // Record a picker key at its input frontier; later bytes expire it.
      observeInput(data,true);
      child.write(data,latencyWrite());return;
    }
    const prefix=data.subarray(0,offset);
    if(prefix.length){observeInput(prefix);child.write(prefix);}
    // Escape has already reached native. Ctrl+] cannot continue an Escape/CSI
    // prefix; keeping that lone byte pending would disable focus after a modal.
    if(keyTail==='\x1b'&&!paste)keyTail='';
    // 11-15: Ctrl+] always opens a popup over the window as it stands (open or folded panel, the
    // native at its width): the question popup while a question waits to be answered here, else the
    // first section with something in it. Every popup names its keys: ←→ the sections, `p` the
    // panel's fold (the keyboard's way to open a folded one), `f` Fleet. Ctrl+] closes it again.
    if(!paste&&!keyTail){
      const names=sections().filter(name=>name!=='QUESTIONS'&&name!=='NOW');
      if(block.question)openPopup('QUESTIONS',panelViewNow().answerTarget,false,'key');
      else openPopup(names[0]||'QUESTIONS',undefined,undefined,'key');
    }
    else{const literal=data.subarray(offset,offset+1);observeInput(literal);child.write(literal);}
    data=data.subarray(offset+1);
  }
}
// The table popups' keys (11-15): a lone Esc or Ctrl+] closes; ←→ the sections; ↑↓ Tab Shift+Tab
// the rows; Enter; PgUp/PgDn a page; `p` the panel's fold; `r` the messages; `w` the open work; `f`
// Fleet. Every other
// key, a paste and an Alt+letter are the popup's and do nothing. Returns what follows a closing key.
let tableTail='',tableEscape,tablePaste=false;
const PASTE_ESCAPE_MS=250;
// The popup's input state (a paste under way, a key's front, the Esc being waited on) is the popup's: it
// ends with it, closed or opened again, as the question editor's `leave()` ends its parser.
function resetTableInput(){clearTimeout(tableEscape);tableEscape=undefined;tableTail='';tablePaste=false;}
function tableInput(data){
  clearTimeout(tableEscape);
  let text=tableTail+data.toString('latin1');tableTail='';
  while(text.length){
    if(!table)return Buffer.from(text,'latin1');
    if(tablePaste){
      // A paste is the popup's and does nothing; its end mark may arrive split anywhere (`ESC` | `[201~` …
      // `ESC[20` | `1~`), so the front of it is kept for the next read. A Ctrl+] inside it still closes (a
      // paste that never ends must not hold the popup); the rest of that read is the paste's, dropped.
      const end=text.indexOf('\x1b[201~'),stop=text.indexOf('\x1d');
      // (12-10: in the memo board's input line it is a pasted control as any other, dropped: only Esc and `✕` leave that line)
      if(stop>=0&&(end<0||stop<end)&&!(table.kind==='BOARD'&&table.line)){closePopup();return Buffer.alloc(0);}
      let keep=0;if(end<0)for(let k=5;k>0&&!keep;k--)if(text.endsWith('\x1b[201~'.slice(0,k)))keep=k;
      // 12-10: a paste into the memo board's input line goes into it (a line break one blank, a control and ESC dropped, up to its cells).
      if(table.kind==='BOARD'&&(table.line||typeof table.opening==='string'))boardKey(table,'bytes',end>=0?text.slice(0,end):text.slice(0,text.length-keep));
      if(end>=0){text=text.slice(end+6);tablePaste=false;continue;}
      if(keep){tableTail=text.slice(-keep);
        // A lone Esc left at the end of a paste is the person's Esc if no rest of the end mark follows it.
        if(keep===1)tableEscape=setTimeout(()=>{if(tableTail==='\x1b'){tableTail='';if(!popupBack()){closePopup();block.escaped();}}},PASTE_ESCAPE_MS);}
      text='';break;
    }
    if(text.startsWith('\x1b[200~')){tablePaste=true;text=text.slice(6);continue;}
    // (12-10: while the memo board's input line stands only Esc and `✕` leave it: Ctrl+] does nothing)
    if(text[0]==='\x1d'&&table.kind==='BOARD'&&table.line){text=text.slice(1);continue;}
    if(text[0]==='\x1d'){closePopup();return Buffer.from(text.slice(1),'latin1');}
    if(text[0]==='\x1b'){
      if(text.length===1){tableTail=text;tableEscape=setTimeout(()=>{if(tableTail==='\x1b'){tableTail='';if(!popupBack()){closePopup();block.escaped();}}},25);return Buffer.alloc(0);}
      // A key is `ESC [ … final` or `ESC O x` (an application-cursor arrow or keypad key: any byte after
      // the `O`, as the question popup reads it); a key split across reads waits for its rest.
      const csi=/^\x1b(?:\[[0-9;]*[\x40-\x7e]|O[\s\S])/.exec(text);
      if(!csi){
        if(/^\x1b(?:\[[0-9;]*|O)$/.test(text)){tableTail=text;return Buffer.alloc(0);}
        // ESC then anything but `[` or `O` (an arrow or function key) is no key of the popup's, as in the
        // question popup: Alt+letter, Shift/Alt+Enter, Esc then a control byte are dropped and it stands
        // (an Enter reaching the native would submit its text, a ^C interrupt its turn). Only a second Esc
        // closes it, and is dropped too. (A UTF-8 letter's further bytes are no key either.) (12-23: one that begins a
        // sequence of its own is no second Esc: the sequence goes on whole, as in the question popup.)
        // (11-21: a first Esc on the status popup's document read whole is the way back to its list; the second closes.)
        if(text[1]==='\x1b'){if(popupBack()){text=text.slice(1);continue;}closePopup();block.escaped();return Buffer.from(text.slice(/^\x1b\x1b(?:\[|O[\s\S])/.test(text)?1:2),'latin1');}
        text=text.slice(2);continue;
      }
      const key=csi[0].replace('\x1bO','\x1b[');text=text.slice(csi[0].length);
      if(table.kind==='STEWARD'){stewardInput(table,key);continue;}
      // 12-10: the memo board's input line: ←→ between letters, Home End, Delete; ↑↓, PgUp/PgDn and the rest do nothing.
      if(table.kind==='BOARD'&&(table.line||typeof table.opening==='string')){
        const name=/^\x1b\[[0-9;]*C$/.test(key)?'right':/^\x1b\[[0-9;]*D$/.test(key)?'left':/^\x1b\[(?:H|1~|7~)$/.test(key)?'home'
          :/^\x1b\[(?:F|4~|8~)$/.test(key)?'end':key==='\x1b[3~'?'delete':'';
        if(name)boardKey(table,name);
        continue;
      }
      // 11-26: Home and End on the backlog's board: its first and its last item (the group opens with it).
      if(/^\x1b\[(?:H|F|[1478]~)$/.test(key)&&boardOn(table)){if(backlogBoard.ends(table.board,table.boardState,table,/F|4~|8~/.test(key)))boardChanged(table);continue;}
      if(key==='\x1b[A')moveRow(-1);else if(key==='\x1b[B')moveRow(1);
      else if(key==='\x1b[C')moveSection(1);else if(key==='\x1b[D')moveSection(-1);
      else if(key==='\x1b[Z')moveRow(-1);
      else if((key==='\x1b[5~'||key==='\x1b[6~')&&table.kind==='NOW'&&!table.page&&table.list)moveSel((key==='\x1b[5~'?-1:1)*Math.max(1,(table.space||2)-1),true);
      else if((key==='\x1b[5~'||key==='\x1b[6~')&&statusListing(table))moveLines(table,(key==='\x1b[5~'?-1:1)*Math.max(1,(table.space||2)-1));
      else if(key==='\x1b[5~'||key==='\x1b[6~'){table.scroll=Math.max(0,table.scroll+(key==='\x1b[5~'?-1:1)*Math.max(1,(table.space||2)-1));if(table.kind==='ROUTE')table.follow=false;}
      continue;
    }
    // 12-10: the memo board's input line takes every other key: a run of printable bytes are its letters (a UTF-8 character whole
    // when its bytes have all come), Enter puts the line in, Backspace takes one out; any other control does nothing.
    if(table.kind==='BOARD'&&(table.line||typeof table.opening==='string')){
      const run=/^[^\x00-\x1f\x7f]+/.exec(text);
      if(run){text=text.slice(run[0].length);boardKey(table,'bytes',run[0]);continue;}
      const c=text[0];text=text.slice(1);
      if(c==='\r'||c==='\n')boardKey(table,'enter');else if(c==='\x7f'||c==='\x08')boardKey(table,'backspace');
      continue;
    }
    const c=text[0];text=text.slice(1);
    if(table.kind==='STEWARD'){stewardInput(table,c);continue;}
    // 12-18: the finished-results popup's own keys (`a` closes every result, `x` the one stood on;
    // Enter does the same through `enterRow`, Esc leaves as everywhere).
    if(table.kind==='RESULTS'&&(c==='a'||c==='x')){if(c==='a')resultsCloseAll(table);else resultsCloseSel(table);continue;}
    // 11-26: the backlog's board: while a title or an area is being found every key is the finder's; else `k`/`a`/`d` group, `t` the state, `/` finds.
    if(boardOn(table)&&backlogBoard.typing(table.boardState)){
      const named=c==='\t'?'tab':c==='\r'||c==='\n'?'enter':c==='\x7f'||c==='\x08'?'backspace':'';
      if(named||c>=' ')backlogBoard.type(table.board,table.boardState,table,named,named?'':c);
      boardChanged(table);continue;
    }
    if(boardOn(table)&&(backlogBoard.AXIS_KEYS[c]||c==='t'||c==='/')){
      const bs=table.boardState;
      if(c==='t')backlogBoard.cycleFilter(table.board,bs,table);else if(c==='/')backlogBoard.startFind(bs);else backlogBoard.setAxis(table.board,bs,table,backlogBoard.AXIS_KEYS[c]);
      boardChanged(table);continue;
    }
    if(c==='\t')moveRow(1);
    else if(c==='\r'||c==='\n')enterRow();
    else if(c==='p'||c==='f'||c==='r')blockAction(c);
    else if(table.kind==='ROUTE'&&table.page&&c==='e'){if(table.basis)leaveBasis(table);else enterBasis(table);}
    // `w` (this repository's open work) reads in the question popup, as it always did.
    else if(c==='w'){openPopup('QUESTIONS');blockAction('w');}
    // 12-08: the memo board's `e` (edit it) and `q` (the questions board, the summary's shortcut).
    else if(table.kind==='BOARD'&&c==='e')boardEdit();
    else if(table.kind==='BOARD'&&c==='q')openPopup('QUESTIONS');
    // 12-10: its line keys, on its list (a file an item links to has none).
    else if(table.kind==='BOARD'&&c==='a')boardOpen(table,'add');
    else if(table.kind==='BOARD'&&c==='c')boardOpen(table,'change');
    else if(table.kind==='BOARD'&&c==='x'&&table.screen!=='link')boardDrop(table);
    else if(table.kind==='BOARD'&&c==='u'&&table.screen!=='link')boardUndo(table);
  }
  return Buffer.alloc(0);
}
function exact(req) { const me=identity();return Object.keys(me).every(k=>req[k]===me[k])&&live(); }
async function lifecycle(req) {
  const reporter=processRow(req.pid);
  const root=rootNative&&processRow(rootNative.pid);
  if(req.token!==token||req.harness!==harness||!reporter||reporter.start!==req.start
     ||!root||root.start!==rootNative.start||!descends(req.pid,root.pid)||!sameTerminal(req.pid,root.pid)
     ||typeof req.sid!=='string'||!/^[A-Za-z0-9._-]{1,256}$/.test(req.sid))return {ok:false,reason:'event-identity'};
  if(!Number.isSafeInteger(req.seq)||req.seq<=sequence)return {ok:false,reason:'stale-event'};
  if(req.event==='start'||req.event==='select') {
    resetLatency();
    // Spec E9 rule 34 (f): `/clear` keeps the process and its model, so the model and
    // effort row stays as last observed (its context starts empty); a start or a
    // switch (`/resume`) reads them anew.
    const cleared=req.event==='start'&&req.source==='clear'&&!!sid;
    nativeFooter=null;paintedCommon=[];
    if(nativeContext?.sid!==req.sid)nativeContext=undefined;
    // Preserve a current TUI-selected model across its first SID binding only.
    // Context and session data are never carried from the previous selection.
    if(sid&&harness!=='opencode'&&!cleared)nativeSelected={};
    if(harness==='codex'){
      codexChoiceAt=0;codexFooterKey='';codexNoticeKey='';codexPickerInput=0;modelReadKey='';
    }
    if(harness==='codex'&&cleared&&displayValues.model){
      nativeSelected={model:displayValues.model,effort:displayValues.effort};
    }else if(typeof req.native_model==='string'&&req.native_model.length>0&&req.native_model.length<=128&&!/[\x00-\x1f\x7f]/.test(req.native_model)){
      nativeSelected={model:req.native_model,...(nativeSelected.model===req.native_model?{effort:nativeSelected.effort}:{})};
    }
    displayValues={...nativeSelected};
    // A same-session reset keeps its retained context reading; another session's was cleared above.
    if(nativeContext?.sid===req.sid&&typeof nativeContext.percent==='number')displayValues.context_percent=nativeContext.percent;
    // Spec E9 rule 33 (c): this seat's own values (its folder, Git, the account usage)
    // stay drawn across a start, resume, /clear or switch; session values clear.
    panelModel={labels:panelModel.labels,styles:panelModel.styles,repo:panelModel.repo,git:panelModel.git,quota:panelModel.quota,usage:panelModel.usage,
      head:Array.isArray(panelModel.head)?panelModel.head.filter(part=>!/^\[/.test(String(part?.text))):undefined,
      ...(cleared?{selected:panelModel.selected,model_value:panelModel.model_value,effort_value:panelModel.effort_value}:{})};panelSections=undefined;panelLines=[];
    projectionKey='';footer='';footerSegments=[];
    // A popup reads one session's values: another selection closes it; the same session selected again
    // with no key between (an OpenCode plugin reload) keeps it, read again for the session as it is now (the question
    // popup with its place and the text being typed). The popup's held backend ends with it either way (its collection is not this session's).
    // (The new plugin's selection can come before the old one's leave, which is then a stale event.)
    const again=unselected?unselected.sid===req.sid&&unselected.nativeEpoch===nativeEpoch&&unselected:req.event==='select'&&sid===req.sid&&{table,routeScroll};
    heldStop();table=again?again.table:null;routeScroll=again?again.routeScroll:0;unselected=null;if(table)setImmediate(askTable);
    if(routePopup&&routePopup.sid!==req.sid)routePopup=null;
    sequence=req.seq;selection++;native=reporter;sid=req.sid;state='unknown';stoppedAt=0;nativeTurn='';turnMark=0;seenTurn=null;turnRecord='';formSeen=false;eventMark=++clock;empty=false;if(!again){block.leave();block.update([]);}
    publishNativeDisplay();queueDisplay();
    // The screen reading that fills the context row runs now, not at the next unrelated redraw.
    schedule();
    if(currentDelivery)releaseHeld(currentDelivery,true);
    // A start or selection follows the keys that chose it (a resume picker's Enter, /clear):
    // bytes up to that Enter were submitted, so the screen reading can settle this frontier.
    // Without this, a seat reopened through a picker refused every delivery until a prompt.
    submitted=lastEnter;
    const selected=selection;
    // Display collection must never delay the native start hook or input.
    setImmediate(()=>{if(selected===selection)source('register').then(()=>projection());});
    return {ok:true};
  }
  if(req.sid!==sid)return {ok:false,reason:'selection-changed'};
  sequence=req.seq;const was=state;
  if(req.event==='deselect'){
    resetLatency();
    unselected={sid:req.sid,nativeEpoch,table,routeScroll};
    // OpenCode's `/new` leaves its session for the home route: as with a selection, the bytes up to
    // the Enter that chose it were taken, so the reading of the home composer can settle that
    // frontier. Keys or clicks after it still wait for the next submitted turn.
    submitted=Math.max(submitted,lastEnter);
    selection++;sid='';state=harness==='opencode'?'idle':'unknown';stoppedAt=0;nativeTurn='';turnMark=0;seenTurn=null;turnRecord='';formSeen=false;eventMark=++clock;empty=false;footer='';footerSegments=[];panelLines=[];panelSections=undefined;panelModel={};displayValues={};nativeContext=undefined;table=null;heldStop();
    // The question popup has the keys: it keeps its question and what is being typed until it is known who comes next.
    if(!block.focused)block.update([]);
    for(const row of watchers.values())row.watch.close();watchers.clear();
    source('register');rebuildDisplay();return {ok:true};
  }
  // Only a stop (or idle) callback dates a turn's end; any other event may have begun the next one.
  stoppedAt=req.event==='stop'||req.event==='idle'?Date.now():0;
  if(req.event==='prompt'||req.event==='submit') {
    if(harness==='codex')codexPickerInput=0;
    submitted=lastEnter;state='working';empty=false;
    if(upgradeNote==='scrollback'){upgradeNote='';queueProjection();}
    if(currentDelivery){deliveries.set(currentDelivery,'submitted');releaseHeld(currentDelivery,true);rebuildDisplay();}
  } else if(req.event==='stop'||req.event==='idle') { state='idle';empty=false;setImmediate(()=>{detectRelease();checkRelease();}); }
  else if(req.event==='working') { state='working';empty=false; }
  else {state='blocked';empty=false;}
  // A hook event is newer than every reading asked for before it.
  eventMark=++clock;if(state==='blocked'&&was!=='blocked')formSeen=false;
  // The border's state is the host's own: paint it now, not after the projection.
  if(state!==was)queueDisplay();
  projection();return {ok:true,...status()};
}
async function request(req) {
  if(req.op==='display-observation'){
    if(!displayReporter(req))return {ok:false};
    if(!Number.isSafeInteger(req.seq)||req.seq<=displaySequence)return {ok:false};
    displaySequence=req.seq;
    // Native selected model is display-only and may precede a session ID.
    if(typeof req.model==='string'&&req.model.length<=128&&!/[\x00-\x1f\x7f]/.test(req.model))nativeSelected.model=req.model;
    if(typeof req.effort==='string'&&req.effort.length<=64&&!/[\x00-\x1f\x7f]/.test(req.effort))nativeSelected.effort=req.effort;
    // OpenCode's MCP server counts, shown only because its native sidebar is hidden here.
    const counts=req.mcp;
    if(counts&&typeof counts==='object'&&['total','connected','failed'].every(key=>Number.isInteger(counts[key])&&counts[key]>=0&&counts[key]<=999)
       &&JSON.stringify(nativeMcp)!==JSON.stringify(counts)){nativeMcp={total:counts.total,connected:counts.connected,failed:counts.failed};queueProjection();}
    displayValues={...displayValues,...nativeSelected};
    publishNativeDisplay();queueDisplay();return {ok:true};
  }
  if(req.op==='event')return lifecycle(req);
  if(!exact(req))return {ok:false,reason:'attachment-changed',not_started:true};
  const firstInput=()=>!sid&&(harness==='opencode'||harness==='codex'&&nativeEpoch===0);
  if(req.op==='input-latency')return {ok:true,input_latency:readLatency()};
  if(req.op==='native-selection')return {ok:!relay,native_frame:nativeSelectionFrame()};
  if(req.op==='status'){
    await refreshReadiness(req.courier===true&&firstInput());if(empty)checkRelease();
    const now=status();
    // A courier's own reading (`courier`): a hold now owes it a wake when the window frees.
    if(req.courier===true&&now.hold)owe();
    return {ok:true,...now,retire_deadline:true};
  }
  // The native cells under the panel and frame: the seat's own screen for draft/form judgments.
  if(req.op==='screen'){
    if(relay)return {ok:false,reason:'display-unavailable'};
    const answer={ok:true,screen:screenSnapshot(),...status()};
    return Buffer.byteLength(JSON.stringify({...answer,...identity()}))+1>SCREEN_BYTES?{ok:false,reason:'screen-large'}:answer;
  }
  if(req.op==='panel'&&relay)return {ok:false,reason:'display-unavailable'};
  if(req.op==='panel'){foldByHand(req.expanded!==true);applyLayout();return {ok:true,...status()};}
  // Retire's first exit key, checked and sent in this one turn: the readiness
  // reading settles first (as `status` does), then the check and the writes
  // run with no await between them, so input typed meanwhile cannot slip in
  // as it can between a separate status read and a pane key-send.
  if(req.op==='retire-keys'){
    if(!running||succeeding)return refused(req,succeeding?'succeeding':'not-running');
    if(typeof req.ref!=='string'||req.ref.length>128)return {ok:false,reason:'peer-ref-unavailable',not_started:true};
    if(retireKeys.has(req.ref))return {ok:true,duplicate:true,sent:0};
    // A Codex window before its first input has a composer to read too (as `status` for a courier).
    await refreshReadiness(harness==='codex'&&firstInput());
    if(retireKeys.has(req.ref))return {ok:true,duplicate:true,sent:0};
    if(Number.isSafeInteger(req.deadline_ms)&&process.hrtime.bigint()/1000000n>=BigInt(req.deadline_ms))
      return refused(req,'retire-deadline');
    const safe=()=>!relay&&!ended&&!succeeding&&exact(req)&&req.epoch===epoch&&state==='idle'&&empty&&!paste&&!keyTail&&(!block.focused||block.waitingForReceipt)&&!settings&&!fleetView&&!currentDelivery;
    if(!safe())return refused(req);
    // Closing the window loses what stands there unseen (a draft Ctrl-S put away); a message does not.
    if(unseen)return refused(req,'not-empty');
    const keys=Array.isArray(req.keys)?req.keys:[];
    const bytes=[];let valid=keys.length>0;
    for(const k of keys){
      if(k?.op==='send-text'&&typeof k.value==='string'&&k.value.length<=1024)bytes.push(k.value);
      else if(k?.op==='send-keys'&&k.value==='ctrl+d')bytes.push('\x04');
      else if(k?.op==='send-keys'&&k.value==='enter')bytes.push('\r');
      else valid=false;
    }
    if(!valid)return {ok:false,reason:'invalid-key',not_started:true};
    for(const b of bytes)child.write(b);
    // The exit keys are gone: from this moment the window is ending, so it
    // must not read idle-and-empty (or accept a delivery or a succession)
    // while the native is still on its way out.
    state='submitting';empty=false;epoch++;eventMark=++clock;queueDisplay();queueProjection();
    retireKeys.add(req.ref);
    if(retireKeys.size>=128)retireKeys.delete(retireKeys.keys().next().value);
    return {ok:true,sent:bytes.length};
  }
  const codexFirst=()=>firstInput()&&req.claim?.first_input===true;
  // A booked tidy (`session_tidy_shell`) types a command every harness takes, Codex's too.
  const tidy=req.claim?.tidy;
  if(req.op!=='inject'||harness==='codex'&&!codexFirst()&&!tidy)return {ok:false,reason:'unsupported-operation',not_started:true};
  if(!running||succeeding)return refused(req,succeeding?'succeeding':'not-running');
  if(typeof req.ref!=='string'||req.ref.length>128)return {ok:false,reason:'peer-ref-unavailable',not_started:true};
  if(deliveries.has(req.ref))return {ok:true,duplicate:true,state:deliveries.get(req.ref)};
  const safe=()=>!relay&&!ended&&!succeeding&&exact(req)&&req.epoch===epoch&&state==='idle'&&empty&&!paste&&!keyTail&&(!block.focused||block.waitingForReceipt)&&!settings&&!fleetView&&!currentDelivery&&terminal.modes.bracketedPasteMode&&(harness!=='codex'||codexFirst()||!!tidy);
  if(!safe())return refused(req);
  const selected=selection,revision=screenRevision;
  const data=await source('payload',{ref:req.ref,claim:req.claim,screen:screenSnapshot(),state,...(state==='idle'&&stoppedAt>0?{stoppedAt}:{})},firstInput());
  // The window moved while the backend read the payload: owed a wake like any refusal. A payload the
  // backend refused (its authority, not the window) keeps its own reason.
  if(data.ok&&(selected!==selection||revision!==screenRevision||!safe()))return {...refused(req,injectRefusal(req)||'input-changed'),reason:'input-changed'};
  if(!data.ok||selected!==selection||revision!==screenRevision||!safe())return {ok:false,reason:data.reason||'input-changed',not_started:true};
  interruptLatency('overlap');
  // A booked /compact is a local command: it starts no turn and sends no turn event, so the window
  // is not `submitting` for it (as with the person's own Enter).
  currentDelivery=req.ref;if(tidy!=='compact')state='submitting';stoppedAt=0;eventMark=++clock;empty=false;epoch++;nativeEpoch++;lastEnter=typed=edited=nativeEpoch;composer.sent();queueDisplay();queueProjection();
  if(deliveries.size>=128)deliveries.delete(deliveries.keys().next().value);
  deliveries.set(req.ref,'transport-accepted');
  // The retained owner is the sole writer for this admitted paste/50ms Enter
  // and shared held-byte buffer. A dead display cannot lose or replay them.
  await inputOwner.begin(req.ref,data.text);
  rebuildDisplay();return {ok:true,state:'transport-accepted'};
}
function nativeReply(data){interruptLatency('overlap');child.write(data);}
terminal.parser.registerCsiHandler({prefix:'?',final:'h'},p=>{if(p.includes(25))cursorVisible=true;return false;});
terminal.parser.registerCsiHandler({prefix:'?',final:'l'},p=>{if(p.includes(25))cursorVisible=false;return false;});
for(const [code,rgb] of [[10,'dddd/dddd/dddd'],[11,'1111/1111/1111']])terminal.parser.registerOscHandler(code,text=>{
  if(text==='?'){nativeReply(`\x1b]${code};rgb:${rgb}\x1b\\`);return true;}return false;
});
// A connection's one request line, answered by this host's own state.
function serve(conn,line) {
  setImmediate(async()=>{
    let result;try{
      const req=JSON.parse(line.toString());
      // This request's one reading, read before it runs without holding the event loop (macOS: one
      // `ps`; an event also one `lsof` for its reporter's and the session root's input), so a tool
      // that does not answer stops neither typed input nor other requests. An event names its
      // reporter, the session's root and the native, read once the events before it have read theirs.
      const held={reading:processRows.reading(),open:true};
      if(req?.op==='event'||req?.op==='display-observation'){
        await (eventsRead=eventsRead.then(()=>held.reading.ready([req.pid,rootNative?.pid,native?.pid],[req.pid,rootNative?.pid])).catch(()=>{}));
      }else await held.reading.ready([native?.pid]);
      try{result=await requestRows.run(held,()=>request(req));}finally{held.open=false;}
      // A turn's end (or any event that leaves the window resting) may free a window that turned a courier away.
      if(req?.op==='event'&&state==='idle')armOwed();}
    catch{result={ok:false,reason:'control-unavailable',not_started:false};}
    conn.end(JSON.stringify({...result,...identity()})+'\n');
  });
}
function onConnection(conn) {
  let raw=Buffer.alloc(0),consumed=false;conn.setTimeout(2000,()=>conn.destroy());
  conn.on('error',()=>{});
  conn.on('data',chunk=>{
    if(consumed)return;raw=Buffer.concat([raw,chunk]);if(raw.length>65536)return conn.destroy();
    const newline=raw.indexOf(10);if(newline<0)return;consumed=true;conn.pause();
    // While the display is frozen for hand-over no request is answered: it waits here for the
    // successor (retire) or for this host again (resume).
    if(succeeding){bound.push({conn,line:raw.subarray(0,newline+1)});return;}
    serve(conn,raw.subarray(0,newline));
  });
}
function serverFailure() {if(!activated)bypass();else{state='unknown';empty=false;}}
function listenControl(target,done) {
  const listener=net.createServer(onConnection);
  listener.on('error',serverFailure);
  listener.listen(target,()=>{fs.chmodSync(target,0o600);done(listener);});
  return listener;
}
terminal.parser.registerCsiHandler({prefix:'?',final:'h'},p=>{if(p.includes(25))cursorVisible=true;return false;});
terminal.parser.registerCsiHandler({prefix:'?',final:'l'},p=>{if(p.includes(25))cursorVisible=false;return false;});
for(const [code,rgb] of [[10,'dddd/dddd/dddd'],[11,'1111/1111/1111']])terminal.parser.registerOscHandler(code,text=>{
  if(text==='?'){nativeReply(`\x1b]${code};rgb:${rgb}\x1b\\`);return true;}return false;
});
// 11-20: a clipboard write the native asks for goes on to the outer terminal (the shell holds the
// native's output, which would otherwise end it here); a read of the clipboard is never passed on.
terminal.parser.registerOscHandler(52,data=>{
  const sequence=picking.nativeCopy(data);
  if(sequence&&!relay&&!ended)emit(sequence);
  return true;
});

// ---- the native, the input owner and the backend: the same for a first host and a successor ----
function adoptNative(paused) {
  const reading=processRows.reading();
  reading.prefetch([Number(process.env.HEARTING_SHELL_BROKER_PID),Number(process.env.HEARTING_SHELL_NATIVE_PID)]);
  const broker=reading.row(Number(process.env.HEARTING_SHELL_BROKER_PID));
  if(!broker||broker.pid!==host.parent||broker.start!==process.env.HEARTING_SHELL_BROKER_START)throw Error('PTY owner changed');
  child=require('./adopted-pty.cjs')(pty,Number(process.env.HEARTING_SHELL_PTY_FD),
    Number(process.env.HEARTING_SHELL_NATIVE_PID),Number(process.env.HEARTING_SHELL_PTY_EXIT_FD),paused);
  native=reading.row(child.pid);rootNative=native;
}
function createInputOwner() {
  inputOwner=require('./input-owner.cjs')(Number(process.env.HEARTING_SHELL_INPUT_FD),
    Number(process.env.HEARTING_SHELL_HELD_FD),ref=>{
      if(deliveries.get(ref)!=='submitted')deliveries.set(ref,'transport-submitted');
      releaseHeld(ref);
    });
}
function startBackend() {
  backend=cp.spawn(process.env.HEARTING_SHELL_PYTHON,[path.join(__dirname,'..','session_shell.py'),'backend'],{stdio:['pipe','pipe','ignore']});
  backend.on('error',rawRelay);backend.on('exit',rawRelay);backend.stdin.on('error',()=>{});
  readline.createInterface({input:backend.stdout}).on('line',line=>{
    try {const data=JSON.parse(line),call=calls.get(data.id);if(call){calls.delete(data.id);clearTimeout(call.timer);call.resolve(data);}}catch{}
  });
}
function wireDisplay() {
  terminal.onData(nativeReply);terminal.onWriteParsed(()=>{screenRevision++;if(pick&&!pick.live)pick=null;schedule();});
  terminal.buffer.onBufferChange(()=>interruptLatency('transition'));
  terminal.onTitleChange(title=>{
    try{if(!ended&&!relay)emit(nativeDisplay.titleSequence(title));}catch{rawRelay();}
  });
  child.onData(data=>{if(relay)emit(data);else try{terminal.write(data,observeLatencyOutput());}catch{rawRelay();emit(data);}});
  // Every key, click or report may free a window that turned a courier away (a popup closed, a draft erased).
  process.stdin.on('data',data=>{userInput(data);armOwed();});
  process.on('SIGCONT',()=>{
    if(ended||relay||!switched)return;
    repaintWhole();schedule();
  });
  process.stdout.on('resize',()=>{
    cols=process.stdout.columns;rows=process.stdout.rows;
    try{if(relay)child.resize(cols,rows);else applyLayout();}catch{rawRelay();}
  });
  child.onExit(async event=>{
    // A successor that has not taken over owns nothing outside itself.
    if(!switched)process.exit(0);
    ended=true;heldStop();clearTimeout(frameTimer);clearTimeout(projectionTimer);clearTimeout(beatTimer);clearTimeout(releaseWatchRetry);clearTimeout(releaseWatchStable);
    for(const row of watchers.values())row.watch.close();watchers.clear();
    for(const watch of releaseWatchers)try{watch.close();}catch{}
    server.close();await source('unregister');backend?.stdin.end();
    const remaining=[1,9].filter(mode=>paintedModes.get(mode)).map(mode=>`\x1b[?${mode}l`).join('');
    emit('\x1b[0m'+remaining+'\x1b[?2004l\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?1004l\x1b[?25h\x1b[?1049l');
    fs.rmSync(socketPath,{force:true});fs.rmSync(nextPath,{force:true});if(seedFile)fs.rmSync(seedFile,{force:true});process.exit(event.exitCode);
  });
}

// ---- release detection (H1) and the safe moment (H2) ----
function installedRelease() {try{return fs.realpathSync(process.env.HEARTING_SHELL_HOST_PATH);}catch{return null;}}
function upgradeNoteNow() {return upgradeNote||(upgrade?'pending':'');}
function setUpgradeReason(reason) {
  reason=reason||'';
  if(upgradeReason===reason)return;
  upgradeReason=reason;
  publishNativeDisplay();queueProjection();
}
// A newer installed release is noticed when its link moves (an event, not a poll) and when
// the session goes idle. A link that cannot be watched leaves only the idle check.
function detectRelease() {
  if(!SUCCESSION||!activated||ended||relay||succeeding||!running)return;
  const target=installedRelease();
  if(!target||target===myRelease){
    if(upgrade&&!upgrade.requested){upgrade=null;setUpgradeReason('');publishNativeDisplay();queueProjection();}
    return;
  }
  if(upgrade&&upgrade.target===target)return;
  upgrade={target,requested:false,blocked:''};setUpgradeReason('checking');publishNativeDisplay();queueProjection();checkRelease();
}
function retryReleaseWatch(delay) {
  if(ended||relay||!SUCCESSION||releaseWatchRetry)return;
  releaseWatchRetry=setTimeout(()=>{releaseWatchRetry=undefined;watchRelease();},delay);
  releaseWatchRetry.unref?.();
}
function watchRelease() {
  const hostPath=process.env.HEARTING_SHELL_HOST_PATH;
  if(ended||relay||!SUCCESSION||!hostPath||!path.isAbsolute(hostPath))return;
  const generation=++releaseWatchGeneration;
  clearTimeout(releaseWatchStable);releaseWatchStable=undefined;
  for(const old of releaseWatchers.splice(0))try{old.close();}catch{}
  let probe=path.sep,failed=false;
  for(const part of hostPath.split(path.sep).filter(Boolean)){
    const directory=probe;
    const next=path.join(probe,part);
    // Watching each parent also observes a replaced parent directory: its
    // own watch stays on the old inode after a rename or removal.
    try{
      const identity=fs.statSync(directory);
      const watch=fs.watch(directory,(_event,changed)=>{
        if(generation!==releaseWatchGeneration)return;
        let replaced=false;
        try{const now=fs.statSync(directory);replaced=now.dev!==identity.dev||now.ino!==identity.ino;}
        catch{replaced=true;}
        if(!replaced&&changed&&String(changed)!==part)return;
        releaseWatchDelay=1000;detectRelease();retryReleaseWatch(1000);
      });
      watch.on('error',()=>{
        if(generation!==releaseWatchGeneration)return;
        clearTimeout(releaseWatchStable);releaseWatchStable=undefined;
        try{watch.close();}catch{}
        retryReleaseWatch(releaseWatchDelay);
        releaseWatchDelay=Math.min(60000,releaseWatchDelay*2);
      });
      releaseWatchers.push(watch);
    }catch{failed=true;}
    try{fs.lstatSync(next);}catch{failed=true;break;}
    probe=next;
  }
  if(failed){retryReleaseWatch(releaseWatchDelay);releaseWatchDelay=Math.min(60000,releaseWatchDelay*2);}
  else {
    // An asynchronously broken watch must not reset the backoff every time it
    // opens; a full second without an error establishes a healthy attachment.
    releaseWatchStable=setTimeout(()=>{
      releaseWatchStable=undefined;
      if(generation===releaseWatchGeneration)releaseWatchDelay=1000;
    },1000);
    releaseWatchStable.unref?.();
  }
  // Cover a link move between the last event and installing the new watch.
  detectRelease();
}
// The old host's conditions for starting the hand-over. `empty` is not assumed: it is proven
// by one readiness read of this exact screen. Anything a person or a delivery is in the middle of keeps this false.
// A question waiting on the panel is not such a moment: the new host draws it again and it is answered the same way.
function successionSafe(skipEmpty=false) {
  return !successionRefusal(skipEmpty);
}
function draftRest() {return DRAFT_REST_MS-(performance.now()-keyAt);}
// The empty reason is the existing safety decision; a nonempty code also
// explains it to display readers without granting any additional authority.
function successionRefusal(skipEmpty=false) {
  if(relay||!activated||ended||!running||succeeding)return 'host-transition';
  // A session its own compaction started again (or a resume) has no stop to come: the same reading settles its
  // state with its composer, unless the native's record says a turn goes on, which would be read at every paint.
  if(state!=='idle'&&!(skipEmpty&&state==='unknown'&&sid&&nativeTurn!=='working'))return state==='working'||state==='submitting'?'native-busy':'state-unconfirmed';
  if(paste||keyTail)return 'input-unsettled';
  if(block.focused||settings||fleetView)return 'popup-open';
  if(currentDelivery||releasing||heldBytes!==0)return 'delivery-in-flight';
  if(table)return 'popup-open';
  if(actionWorker||dragging)return 'host-busy';
  if(settingsPaste)return 'input-unsettled';
  if(displayVTs.size!==0||rebuilding||checkingNativeSelection||modelReading)return 'host-busy';
  if(mouseInput.pending())return 'input-unsettled';
  if(!terminal.modes.bracketedPasteMode)return 'paste-mode';
  if(!skipEmpty&&!empty&&lastHold!=='draft')return 'composer-unconfirmed';
  if(!skipEmpty&&!empty&&draftRest()>0)return 'draft-standing';
  // A seat with no session (OpenCode's home route) hands over only once one is selected: a courier's
  // reading of its composer is for its first input, not for this.
  if(!skipEmpty&&!sid)return 'state-unconfirmed';
  return '';
}
// Every reason to look again is kept until a look has seen it: one that comes while a look is under
// way is taken up when that look ends (it may have read a screen that changed since), and the second's
// pause after an attempt that ended unsafe (or a reading the backend could not give) ends in one look of
// its own, since an idle window has no other event to look again on. Neither polls the link.
function checkRelease() {
  if(checkingRelease){recheckRelease=true;return;}
  if(!upgrade)return;
  if(upgrade.blocked){setUpgradeReason('previous-refusal');return;}
  if(upgrade.requested||succeeding){setUpgradeReason('handover');return;}
  if(!successionChannel){setUpgradeReason('channel-unavailable');return;}
  const pause=(upgrade.retryAfter||0)-Date.now();
  if(pause>0){if(!releaseWake)releaseWake=setTimeout(()=>{releaseWake=undefined;checkRelease();},pause);return;}
  if(!successionSafe(true)){setUpgradeReason(successionRefusal(true)||'checking');return;}
  checkingRelease=true;
  (async()=>{
    const key=[screenRevision,epoch,selection,state].join(':');
    if(!successionSafe()&&checkedKey!==key){
      checkedKey=key;
      // A reading with no answer for this screen proves nothing either way: a screen that moved is read
      // on the change that moved it, a backend that did not answer is asked again after the pause.
      const unread=await refreshReadiness();
      if(unread){checkedKey='';if(unread==='unavailable'&&upgrade)upgrade.retryAfter=Date.now()+1000;}
    }
    if(upgrade&&!upgrade.requested&&successionSafe()){upgrade.requested=true;setUpgradeReason('handover');succSend({op:'request',release:myRelease});}
    else if(upgrade){
      const reason=successionRefusal();setUpgradeReason(reason||'checking');
      // Text left standing brings no event: one look when it will have rested long enough, read afresh.
      if(!draftWake&&draftRest()>0&&(reason==='draft-standing'||reason==='composer-unconfirmed'))
        draftWake=setTimeout(()=>{draftWake=undefined;checkedKey='';checkRelease();},draftRest()+1);
    }
  })().catch(()=>{}).finally(()=>{
    checkingRelease=false;
    if(recheckRelease||upgrade&&!upgrade.requested&&Date.now()<(upgrade.retryAfter||0)){recheckRelease=false;checkRelease();}
  });
}

// ---- the succession channel: the old host answers freeze/resume/retire, the new one commit/switch/run ----
function succSend(value) {try{successionChannel.write(JSON.stringify(value)+'\n');}catch{}}
function startSuccessionChannel() {
  if(!SUCCESSION||successionChannel)return;
  successionChannel=new net.Socket({fd:Number(process.env.HEARTING_SHELL_SUCCESSION_FD),readable:true,writable:true});
  successionChannel.on('error',()=>{});
  let queue=Promise.resolve();
  readline.createInterface({input:successionChannel}).on('line',line=>{
    let message;try{message=JSON.parse(line);}catch{return;}
    // One message at a time: a resume that arrives during a freeze waits for it to finish.
    queue=queue.then(()=>onSuccession(message)).catch(()=>{});
  });
}
async function onSuccession(message) {
  if(message.op==='declined'){
    if(upgrade){
      upgrade.requested=false;
      // `busy`: the owner is still ending an earlier attempt, so this one is asked again after the pause.
      if(message.reason==='busy')upgrade.retryAfter=Date.now()+1000;
      else if(message.reason!=='not-running')upgrade.blocked=String(message.reason||'declined');
      checkRelease();
    }
    return;
  }
  if(message.op==='freeze')return succSend(await freeze());
  if(message.op==='resume')return resumeHost(message.failed===true);
  if(message.op==='retire')return retireHost();
  if(!SUCCESSOR)return;
  if(message.op==='commit')return succSend(await commitSuccessor(message.seed));
  if(message.op==='switch')return succSend(await switchSuccessor());
  if(message.op==='run')return runSuccessor();
}

// H3/H4: stop reading both sides, let the VT parse what it already has, give up the binding and write the screen out.
function buildSeed() {
  // The seed is capped at 8 MiB; HEARTING_SHELL_SEED_LIMIT can only lower it (a test hook).
  const limit=Math.min(8*1024*1024,Number(process.env.HEARTING_SHELL_SEED_LIMIT)||8*1024*1024);
  const captured=succession.capture(terminal,{scrollback:true});
  const seed={schema:succession.SCHEMA,harness,sid,native:{pid:native.pid,start:native.start},rootNative:{pid:rootNative.pid,start:rootNative.start},
    sequence,selection,state,stoppedAt,epoch,nativeEpoch,submitted,lastEnter,typed,edited,moused,composer:composer.seed(),cursorVisible,expanded,foldChoice,displayConfiguration,displaySequence,
    deliveries:[...deliveries].filter(([,value])=>value==='submitted'||value==='transport-submitted').slice(-128),
    displayValues,nativeSelected,nativeContext:nativeContext??null,nativeMcp:nativeMcp??null,
    ...(harness==='codex'?{codexChoiceAt,codexFooterKey,codexNoticeKey}:{}),
    // The host's own turn observation (what the panel shows as the state), so the successor shows the same
    // state at its first paint and goes on reading the native's turn record; its marks keep their order.
    turn:{nativeTurn,turnMark,eventMark,clock,seenTurn,turnRecord,formSeen},
    panel:{model:{...panelModel,...(panelModel.tidy_upgrade?{tidy_notice:''}:{})},lines:panelLines,sections:panelSections??null,footer,segments:footerSegments,nativeFooter},
    terminal:captured.terminal,scrollback:captured.scrollback,
    outer:{cols,rows,last:Array.from(last,value=>value??null),nativeLast:Array.from(nativeLast,value=>value??null),footerLast}};
  let json=JSON.stringify(seed);
  if(Buffer.byteLength(json)>limit&&seed.scrollback.carried){
    // Too large: carry the viewport only and say so, never cut the scrollback silently.
    seed.terminal=succession.capture(terminal,{scrollback:false}).terminal;seed.scrollback={carried:false,reason:'seed-too-large',lines:0};
    json=JSON.stringify(seed);
  }
  return json;
}
// The host's own display work (a panel rebuild, a scratch VT, a model or selection read) ends by
// itself within milliseconds: a freeze that meets it waits for it (inside the owner's freeze limit)
// instead of ending the attempt as unsafe, which would spend a successor on no person's activity.
function displayBusy(){return rebuilding||displayVTs.size>0||checkingNativeSelection||modelReading;}
async function freeze() {
  for(let waited=0;displayBusy()&&waited<200;waited++)await new Promise(resolve=>setTimeout(resolve,5));
  if(!successionSafe())return {ok:false,reason:'unsafe'};
  interruptLatency('transition');
  succeeding=true;
  try{
    process.stdin.pause();child.pause();
    clearTimeout(frameTimer);clearTimeout(projectionTimer);clearTimeout(beatTimer);frameTimer=projectionTimer=beatTimer=undefined;
    await new Promise(resolve=>terminal.write('',resolve));
    await new Promise(resolve=>process.stdout.write('',resolve));
    if(currentDelivery||releasing||heldBytes||paste||keyTail||settings||fleetView||mouseInput.pending()){await resumeHost(false);return {ok:false,reason:'unsafe'};}
    await source('unregister');
    const json=buildSeed();
    seedFile=path.join(dir,`succession-${GENERATION+1}.json`);
    fs.writeFileSync(seedFile+'.tmp',json,{mode:0o600});fs.renameSync(seedFile+'.tmp',seedFile);
    return {ok:true,seed:seedFile};
  }catch(error){
    await resumeHost();
    if(upgrade){upgrade.blocked='capture';setUpgradeReason('previous-refusal');}
    return {ok:false,reason:'capture'};
  }
}
// H7: the successor did not take over. Take the socket path back if it is no longer this host's,
// publish the binding again and paint the whole screen.
async function resumeHost(failed=true) {
  // A host that only asked (nothing frozen) learns the attempt is over. A counted failure may retry at once,
  // another end (not safe after all) waits a second so a persistent condition cannot spin.
  if(upgrade)upgrade.retryAfter=failed?0:Date.now()+1000;
  // A host that only asked also paints the whole screen once: whatever a dying successor wrote is overwritten.
  if(!succeeding){if(upgrade)upgrade.requested=false;repaintWhole();footerLast='\0';if(!relay&&!ended)schedule();checkRelease();return;}
  let listenFailed=false;
  try{
    let ino=-1;try{ino=fs.statSync(socketPath).ino;}catch{}
    if(ino!==socketIno){
      fs.rmSync(nextPath,{force:true});
      staleServers.push(server);
      // A listen that fails settles too: a rollback never leaves the host frozen with the queue blocked.
      await new Promise(resolve=>{
        server=listenControl(nextPath,()=>{try{fs.renameSync(nextPath,socketPath);socketIno=fs.statSync(socketPath).ino;}catch{listenFailed=true;}resolve();});
        server.once('error',()=>{listenFailed=true;resolve();});
      });
    }
    if(seedFile){fs.rmSync(seedFile,{force:true});fs.rmSync(seedFile+'.tmp',{force:true});}
  }catch{}
  // No control socket to serve: the display keeps nothing frozen and falls back to the plain relay.
  if(listenFailed){for(const entry of bound.splice(0))entry.conn.destroy();rawRelay();return;}
  succeeding=false;
  if(upgrade)upgrade.requested=false;
  await source('register');
  child.resume();process.stdin.resume();
  repaintWhole();footerLast='\0';
  if(layoutDeferred){layoutDeferred=false;applyLayout();}
  schedule();queueProjection();
  for(const entry of bound.splice(0))if(!entry.conn.destroyed)serve(entry.conn,entry.line.subarray(0,entry.line.length-1));
}
// H9: hand each waiting connection to the successor's socket (same path) and leave without
// closing this host's listener: closing it would unlink the path the successor now owns.
function forward(entry) {
  return new Promise(resolve=>{
    if(entry.conn.destroyed)return resolve();
    const up=net.connect(socketPath);let finished=false;
    const finish=()=>{if(!finished){finished=true;resolve();}};
    up.setTimeout(1500,()=>{up.destroy();entry.conn.destroy();finish();});
    up.on('connect',()=>up.write(entry.line));
    up.on('data',data=>entry.conn.write(data));
    up.on('end',()=>{entry.conn.end();finish();});
    up.on('error',()=>{entry.conn.destroy();finish();});
  });
}
async function retireHost() {
  // The owner retires only a host it froze; one that fell to the relay meanwhile leaves as well.
  if(!succeeding&&!relay)return;
  await new Promise(resolve=>setImmediate(resolve));
  await Promise.all(bound.splice(0).map(forward));
  try{backend?.stdin.end();}catch{}
  if(seedFile){try{fs.rmSync(seedFile,{force:true});}catch{}}
  process.exit(0);
}

// H8: the successor. It prepares (assets, Terminal), commits (reads the seed, rebuilds the screen
// and state, listens on a side path, warms its backend), switches (takes the control path) and
// runs (reads the PTY and the keyboard) only on the owner's word.
async function commitSuccessor(file) {
  try{
    const info=fs.lstatSync(file);
    if(typeof file!=='string'||path.dirname(file)!==dir||!info.isFile()||info.uid!==process.getuid()||info.mode&0o077||info.size>9*1024*1024)throw Error('seed file');
    const seed=JSON.parse(fs.readFileSync(file,'utf8'));
    const bad=succession.validate(seed);if(bad)throw Error('seed '+bad);
    if(seed.harness!==harness)throw Error('seed harness');
    seedFile=file;
    adoptNative(true);
    const reading=processRows.reading();reading.prefetch([seed.rootNative.pid,seed.native.pid]);
    const root=reading.row(seed.rootNative.pid),row=reading.row(seed.native.pid);
    if(!root||root.start!==seed.rootNative.start||child.pid!==root.pid||!row||row.start!==seed.native.start)throw Error('native changed');
    rootNative=root;native=row;
    sid=seed.sid;sequence=seed.sequence;selection=seed.selection;state=seed.state;epoch=seed.epoch;nativeEpoch=seed.nativeEpoch;
    // An older host's seed has no `typed`/`moused`: every byte it took may have typed, and a mouse
    // report may stand past the submitted frontier.
    submitted=seed.submitted;lastEnter=seed.lastEnter;stoppedAt=Number.isSafeInteger(seed.stoppedAt)?seed.stoppedAt:0;typed=Number.isSafeInteger(seed.typed)?seed.typed:nativeEpoch;edited=Number.isSafeInteger(seed.edited)?seed.edited:typed;moused=Number.isSafeInteger(seed.moused)?seed.moused:nativeEpoch;composer=composerKeys(seed.composer??(edited>Math.max(submitted,lastEnter,0)?{}:undefined),stashShown);cursorVisible=seed.cursorVisible;expanded=seed.expanded;empty=false;
    // An earlier release's open-by-hand choice also carried its width (`{folded:false,cols}`).
    const choice=seed.foldChoice;foldChoice=choice&&typeof choice==='object'&&typeof choice.folded==='boolean'?{folded:choice.folded}:null;
    displayConfiguration=seed.displayConfiguration;displaySequence=Number.isSafeInteger(seed.displaySequence)?seed.displaySequence:0;
    for(const [ref,value] of seed.deliveries)deliveries.set(ref,value);
    const object=value=>value&&typeof value==='object'&&!Array.isArray(value)?value:{};
    displayValues=object(seed.displayValues);nativeSelected=object(seed.nativeSelected);
    codexChoiceAt=Number.isFinite(seed.codexChoiceAt)?seed.codexChoiceAt:0;
    codexFooterKey=typeof seed.codexFooterKey==='string'?seed.codexFooterKey:'';
    codexNoticeKey=typeof seed.codexNoticeKey==='string'?seed.codexNoticeKey:'';
    nativeContext=seed.nativeContext&&typeof seed.nativeContext==='object'?seed.nativeContext:undefined;
    nativeMcp=seed.nativeMcp&&typeof seed.nativeMcp==='object'?seed.nativeMcp:undefined;
    {
      // Absent or malformed (an older seed): the first projection reads the native's record again.
      const turn=object(seed.turn),count=value=>Number.isSafeInteger(value)&&value>=0?value:0,word=value=>['idle','working','blocked'].includes(value)?value:'';
      nativeTurn=word(turn.nativeTurn);clock=count(turn.clock);turnMark=Math.min(count(turn.turnMark),clock);eventMark=Math.min(count(turn.eventMark),clock);
      seenTurn=word(turn.seenTurn?.value)?{value:turn.seenTurn.value,mark:Math.min(count(turn.seenTurn.mark),clock)}:null;
      turnRecord=typeof turn.turnRecord==='string'&&path.isAbsolute(turn.turnRecord)?turn.turnRecord:'';formSeen=turn.formSeen===true;
    }
    const panel=object(seed.panel);
    panelModel=object(panel.model);panelLines=Array.isArray(panel.lines)?panel.lines:[];panelSections=panel.sections??undefined;
    footer=typeof panel.footer==='string'?panel.footer:'';footerSegments=Array.isArray(panel.segments)?panel.segments:[];
    nativeFooter=panel.nativeFooter&&typeof panel.nativeFooter==='object'?panel.nativeFooter:null;
    await succession.restore(terminal,seed.terminal);
    last=seed.outer.last.map(value=>value===null?undefined:value);nativeLast=seed.outer.nativeLast.map(value=>value===null?undefined:value);
    footerLast=seed.outer.footerLast;seedOuter={cols:seed.outer.cols,rows:seed.outer.rows};
    if(seed.scrollback.carried===false)upgradeNote='scrollback';
    fs.rmSync(nextPath,{force:true});
    await new Promise(resolve=>{server=listenControl(nextPath,()=>resolve());});
    startBackend();
    // The panel rows are rebuilt from the seeded values before the first paint, so that paint is a difference.
    rebuildDisplay();
    for(let waited=0;(rebuilding||rebuildPending)&&waited<400;waited++)await new Promise(resolve=>setTimeout(resolve,5));
    return {ok:true};
  }catch(error){return {ok:false,reason:String(error&&error.message||error).slice(0,80)};}
}
let seedOuter={cols:0,rows:0};
async function switchSuccessor() {
  try{
    fs.renameSync(nextPath,socketPath);socketIno=fs.statSync(socketPath).ino;
    switched=true;activated=true;
    try{fs.rmSync(seedFile,{force:true});}catch{}
    // Stay paused (no PTY, no keys) until the owner says run: a successor lost now loses nothing.
    process.stdin.pause();
    wireDisplay();
    // Normally nothing differs and nothing is cleared: the old host left the screen painted.
    cols=process.stdout.columns;rows=process.stdout.rows;
    if(cols!==seedOuter.cols||rows!==seedOuter.rows||terminal.cols!==nativeColumns()||terminal.rows!==nativeRows())applyLayout();
    await source('register');
    clearTimeout(frameTimer);frameTimer=undefined;render();
    queueProjection();
    return {ok:true,settled:true};
  }catch(error){return {ok:false,reason:String(error&&error.message||error).slice(0,80)};}
}
function runSuccessor() {
  if(running||!switched)return;
  running=true;
  child.resume();createInputOwner();process.stdin.resume();
  // From now on this host is the window's display, so it notices the next install as the first
  // host does: by the watch on the link's directory. The check below sees one made before the watch.
  watchRelease();
  refreshReadiness().finally(()=>{detectRelease();checkRelease();});
}

// ---- start ----
server=net.createServer(onConnection);
server.on('error',serverFailure);
if(SUCCESSOR){
  // Nothing is read, listened or spawned until the owner commits: a failure here is a quiet exit.
  startupResult('PREPARED');
  startSuccessionChannel();
}else server.listen(socketPath,()=>{
  fs.chmodSync(socketPath,0o600);
  try {
    socketIno=fs.statSync(socketPath).ino;
    adoptNative(false);createInputOwner();
  } catch {server.close();fs.rmSync(socketPath,{force:true});bypass();return;}
  // The parent may only fall back before this boundary. A failed display keeps
  // this same native child; no second CLI is ever started.
  startupResult('STARTED');activated=true;process.stdin.resume();
  startBackend();
  // A native that starts with no session publishes its seat now as '-' (any harness): OpenCode on
  // its home route, a new Codex before its first message (it selects no thread until then), Claude
  // until its start hook selects one. Without it a wrapped pane has no seat to join before the
  // first message, so the first input could never be proved for it. The start hook's register
  // replaces it.
  if(!sid){if(harness==='opencode')state='idle';source('register');}
  source('display-bootstrap').then(data=>{if(data.ok&&!projectionKey){panelModel=data.panel;queueDisplay();}});
  emit('\x1b[?1049h\x1b[2J');
  wireDisplay();
  applyLayout();
  startSuccessionChannel();watchRelease();detectRelease();
});
