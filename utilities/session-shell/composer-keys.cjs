'use strict';
// What the person's keys may have left in the native's composer that an empty-looking box does not show.
//
// The caret stands after what was typed, so a caret on the first cell of a one-row box proves the box
// empty however it was emptied (Esc, Ctrl-C, Backspace), without knowing what that key did (12-22: `?`
// and Esc left a window "maybe a draft" until its next prompt). Only blanks right of a caret that was
// moved back over them look the same. This keeps what tells the two apart, from the keys alone:
//   behind   the most characters that can stand right of the caret
//   blanks   the last change of the text put a blank in or took a part out. After a visible character
//            an empty-looking box has lost the whole text, its blanks too
//   visible  something that shows was put in, so an Enter took it (on blanks alone an Enter does nothing)
//   odd      a key whose effect is not known here, until the person's own Enter takes what they typed
//   kept     Claude's Ctrl-S put the draft away. Another one over an empty composer gives it back, as
//            that Enter does; a turn the person did not send (a background task's) does not
// It never says that a box is empty; the screen does (`peer_steward_duties._draft_state`).

const FAR = 1e9;                       // a caret that may stand anywhere
const BLANK = /^[\s\p{Cf}\u115f\u1160\u3164\uffa0\u2800]$/u;
// What a control byte does to the text in all three harnesses (measured 12-22: Claude 2.1.355, Codex
// 0.177.4, OpenCode 2.0.32). '' leaves the text and the caret; a byte not named here is `odd`.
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
  return key === '\x1b\x7f' ? 'erase' : quiet ? '' : 'odd';
}

module.exports = function composerKeys(seed) {
  let state = {behind:0, blanks:false, visible:false, odd:false, kept:false}, wide = [];
  if (seed && Number.isSafeInteger(seed.behind) && seed.behind >= 0)
    state = {behind:seed.behind, blanks:seed.blanks === true, visible:seed.visible === true, odd:seed.odd === true, kept:seed.kept === true};
  else if (seed) state = {behind:FAR, blanks:true, visible:true, odd:true, kept:false};   // keys no host kept: anything

  // `blanks` before each character typed since the last other key: a Backspace takes that one back
  // exactly (a letter typed to see whether the box answers, a word typed and erased).
  let run = [];
  function text(char, pasted) {
    if (pasted) run = [];
    else if (!run.length || !/^[\p{M}\p{Cf}\p{Emoji_Modifier}]$/u.test(char)) run.push(state.blanks);
    state.blanks = BLANK.test(char); state.visible ||= !state.blanks;
  }
  function change(kind) {
    if (kind === 'newline') return text('\n');
    if (kind === 'back' && run.length) { state.blanks = run.pop(); return; }
    run = [];
    const held = state.visible || state.blanks;
    if (kind === 'back' || kind === 'erase') state.blanks = true;
    // A completion, a yank or a pasted picture: something shows, a blank may have come with it.
    else if (kind === 'fill') state.visible = state.blanks = true;
    // A past prompt taken back: it shows, and the caret may stand before it (OpenCode).
    else if (kind === 'recall') { state.visible = true; state.behind = FAR; }
    else if (kind === 'odd') state.odd = true;
    else if (kind === 'put-away') {               // the caret stands after a draft given back
      state.behind = 0; state.kept = held || !state.kept; state.visible = state.blanks = !state.kept;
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
    escape(key, quiet) { change(escapeKind(key, quiet)); },
    odd() { state.odd = true; },
    // One byte read as itself, not as part of an escape key; a pasted one is always text.
    byte(byte, pasted) {
      const char = String.fromCharCode(byte);
      if (byte < 0x80) {
        wide = [];
        if (!pasted && char !== '\n' && (char < ' ' || char === '\x7f')) change(CONTROL[char] ?? 'odd');
        else text(char, pasted);
        return;
      }
      wide = byte >= 0xc0 ? [byte] : [...wide, byte];
      if (wide.length < (wide[0] >= 0xf0 ? 4 : wide[0] >= 0xe0 ? 3 : 2)) return;
      text(Buffer.from(wide).toString(), pasted); wide = [];
    },
    // Whether an Enter took what stood there (a turn, a local command, a menu's choice).
    enter() {
      if (state.blanks && !state.visible) return false;
      if (state.visible) state.odd = state.kept = false;
      this.emptied(); return true;
    },
    emptied() { run = []; state = {...state, behind:0, blanks:false, visible:false}; },
    // Why the caret alone does not prove an empty-looking box empty: '' (it does), `moved` (over text
    // that would show), `blanks` (that may stand right of it) or `odd` (something may be kept unseen).
    doubt() { return state.odd || state.kept ? 'odd' : !state.behind ? '' : state.blanks ? 'blanks' : 'moved'; },
    seed() { return state; },
  };
};
