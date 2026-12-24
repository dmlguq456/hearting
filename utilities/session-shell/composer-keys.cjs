'use strict';
// What the person's keys may have left in the native's composer that an empty-looking box does not show.
// Only closing the window asks for it (a retire): a message takes such a box as empty, for it loses
// nothing there (`peer_steward_duties._draft_state`). It also says which keys the native has to have
// painted after before its screen stands for them (`brings`).
//
// The caret stands after what was typed, so a caret on the first cell of a one-row box proves the box
// empty however it was emptied (Esc, Ctrl-C, Backspace), without knowing what that key did (12-22: `?`
// and Esc left a window "maybe a draft" until its next prompt). Only blanks right of a caret that was
// moved back over them look the same. This keeps what tells the two apart, from the keys alone:
//   behind   the most characters that can stand right of the caret
//   blanks   the last change of the text put a blank in or took a part out. After a visible character
//            an empty-looking box has lost the whole text, its blanks too
//   visible  something that shows was put in, so an Enter took it (on blanks alone an Enter does nothing)
//   kept     Claude's Ctrl-S put the draft away. Another one over an empty composer gives it back, as
//            an Enter that sends a text does, the person's or a message's; a turn that nobody typed
//            (a background task's) does not
// A key whose effect is not known here may have done anything to a text that would show, or to blanks:
// the caret may stand anywhere, before blanks. It leaves nothing that outlives the next emptied box.
// It never says that a box is empty; the screen does (`peer_steward_duties._draft_state`).

const FAR = 1e9;                       // a caret that may stand anywhere
const BLANK = /^[\s\p{Cf}\u115f\u1160\u3164\uffa0\u2800]$/u;
// What a control byte does to the text in all three harnesses (measured 12-22: Claude 2.1.355, Codex
// 0.177.4, OpenCode 2.0.32). '' leaves the text and the caret; a byte not named here is `unknown`.
const CONTROL = {'\x01':'away','\x02':'left','\x03':'','\x04':'erase-right','\x05':'line-end','\x06':'right','\x08':'back',
  '\t':'fill','\x0b':'erase-right','\x0c':'','\x0e':'recall','\x0f':'','\x10':'recall','\x12':'recall','\x13':'put-away','\x14':'','\x15':'erase',
  '\x16':'fill','\x17':'erase','\x18':'','\x19':'fill','\x7f':'back'};

// The same for a whole escape key; `quiet` says the host knows it types nothing (its QUIET_KEY).
// Home and End are only `away`: OpenCode scrolls its transcript with them.
function escapeKind(key, quiet) {
  if (/^\x1b\[</.test(key)) return /^\x1b\[<[0-2];[\d;]*M$/.test(key) ? 'away' : '';   // a click, not a wheel or a move
  if (/^\x1b(?:\[|O)[CD]$/.test(key)) return key.endsWith('D') ? 'left' : 'right';
  if (/^\x1b(?:\[[\d;]*[CDFH]|O[FH]|\[[1478]~|[bf])$/.test(key)) return 'away';
  if (/^\x1b(?:\[[\d;]*|O)[AB]$/.test(key)) return 'recall';
  if (key === '\x1b[3~' || key === '\x1bd') return 'erase-right';
  if (/^\x1b(?:\r|\[13(?:;[\d:]+)?u|\[27;\d+;13~)$/.test(key)) return 'newline';   // Alt- or Shift-Enter
  return /^\x1b(?:\x7f|\[127;[35](?::1)?u)$/.test(key) ? 'erase' : quiet ? '' : 'unknown';   // Alt- or Ctrl-Backspace
}
// The keys that bring a whole text into the composer: a past prompt (Up, Ctrl-P, Ctrl-R), a yank, a
// pasted picture, an undo; and the Ctrl-S that gives back a draft put away (`byte`), the person's own
// text (12-23). With a typed character and a new line they are what the native has to have painted
// after. Any other key only changes what already shows, and on an empty box paints nothing, so a wait
// for that paint had no end (12-23: Backspace, Enter, Right or Ctrl-U in an empty Claude window).
const BRINGS = /^(?:[\x10\x12\x16\x19\x1f]|\x1b(?:\[[\d;]*|O)A)$/;
// Ctrl and a key as the CSI u protocol or modifyOtherKeys sends them: the same key as its one byte.
// Ctrl-Shift-minus is the undo there.
const CTRL = /^\x1b\[(?:(\d+)(?::\d*)*;5(?::1)?u|27;5;(\d+)~)$/, UNDO = /^\x1b\[(?:45(?::\d*)*;6(?::1)?u|27;6;(?:45|95)~)$/;

// `stashShown`: whether the native's screen says now that a draft is put away.
module.exports = function composerKeys(seed, stashShown = () => false) {
  let state = {behind:0, blanks:false, visible:false, kept:false}, wide = [];
  // (12-22's host also kept `odd`, an unknown key that nothing but the person's next prompt ended)
  if (seed && Number.isSafeInteger(seed.behind) && seed.behind >= 0)
    state = {behind:seed.odd === true ? FAR : seed.behind, blanks:seed.blanks === true || seed.odd === true,
      visible:seed.visible === true, kept:seed.kept === true};
  else if (seed) state = {behind:FAR, blanks:true, visible:true, kept:false};   // keys no host kept: anything

  // `blanks` and `visible` before each character typed since the last other key: a Backspace takes that
  // one back exactly (a letter typed to see whether the box answers, a word typed and erased), so an
  // Enter after it sends nothing and gives no draft back.
  let run = [];
  function text(char, pasted) {
    if (pasted) run = [];
    else if (!run.length || !/^[\p{M}\p{Cf}\p{Emoji_Modifier}]$/u.test(char)) run.push([state.blanks, state.visible]);
    state.blanks = BLANK.test(char); state.visible ||= !state.blanks;
  }
  function change(kind) {
    if (kind === 'newline') return text('\n');
    if (kind === 'back' && run.length) { [state.blanks, state.visible] = run.pop(); return; }
    run = [];
    const held = state.visible || state.blanks;
    if (kind === 'back' || kind === 'erase') state.blanks ||= held || !state.kept;   // behind a draft put away the box is empty
    // A completion, a yank or a pasted picture: something shows, a blank may have come with it.
    else if (kind === 'fill') state.visible = state.blanks = true;
    // A past prompt taken back: it shows, and the caret may stand before it (OpenCode).
    else if (kind === 'recall') { state.visible = true; state.behind = FAR; }
    else if (kind === 'unknown') { state.visible = state.blanks = true; state.behind = FAR; }
    else if (kind === 'put-away') {               // the caret stands after a draft given back
      state.visible = state.blanks = !held && state.kept; state.kept = held; state.behind = 0;
    }
    else if (!held) return;                       // nothing typed: no text to move the caret over
    else if (kind === 'left') state.behind++;
    // One more Right than Lefts may have crossed into the next line; Ctrl-E stops at its line's end.
    else if (kind === 'right') state.behind = (state.behind || FAR + 1) - 1;
    else if (kind === 'line-end') state.behind = 0;
    else if (kind === 'away') state.behind = FAR;
    else if (kind === 'erase-right') { state.blanks = true; state.behind = FAR; }
  }
  return {
    // Whether the native has to paint after this key (`BRINGS`), here and in `byte`.
    escape(key, quiet) {
      const ctrl = CTRL.exec(key), code = ctrl && (ctrl[1] ?? ctrl[2]);
      if (UNDO.test(key)) return this.byte(0x1f, false);
      if (code >= 0x40 && code < 0x7f) return this.byte(code & 0x1f, false);
      const kind = escapeKind(key, quiet); change(kind); return kind === 'newline' || BRINGS.test(key);
    },
    unknown() { change('unknown'); },
    // One byte read as itself, not as part of an escape key; a pasted one is always text.
    byte(byte, pasted) {
      const char = String.fromCharCode(byte);
      if (byte < 0x80) {
        wide = [];
        if (!pasted && char !== '\n' && (char < ' ' || char === '\x7f')) {
          // The screen knows of a draft put away that these keys lost (an older host's, an Enter after a
          // key of unknown effect); the keys know of one it has not painted yet.
          if (char === '\x13' && stashShown()) state.kept = true;
          const back = char === '\x13' && state.kept;
          change(CONTROL[char] ?? 'unknown');
          return back || BRINGS.test(char);
        }
        text(char, pasted);
        return true;
      }
      wide = byte >= 0xc0 ? [byte] : [...wide, byte];
      if (wide.length < (wide[0] >= 0xf0 ? 4 : wide[0] >= 0xe0 ? 3 : 2)) return true;
      text(Buffer.from(wide).toString(), pasted); wide = [];
      return true;
    },
    // Whether an Enter took what stood there (a turn, a local command, a menu's choice).
    enter() {
      if (state.blanks && !state.visible) return false;
      if (state.visible) this.sent(); else this.emptied();
      return true;
    },
    // An Enter sent a text, the person's or a message's: Claude gives back the draft it put away,
    // so one stands there again.
    sent() { const back = state.kept; state.kept = false; this.emptied(); state.visible = back; },
    emptied() { run = []; state = {...state, behind:0, blanks:false, visible:false}; },
    // Why the caret alone does not prove an empty-looking box empty: '' (it does), `moved` (over text
    // that would show), `blanks` (that may stand right of it) or `kept` (a draft put away).
    doubt() { return state.kept ? 'kept' : !state.behind ? '' : state.blanks ? 'blanks' : 'moved'; },
    seed() { return state; },
  };
};
