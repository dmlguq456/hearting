'use strict';
// 12-10 (sian SIAN-PANEL-BOARD-SKIM-1209 §3.6 · §4.3, part 3; the person: "그리고 편집도 여전히 좀 번거롭고 말이야"): the memo board's
// input line, the one line `a` puts in under the chosen line and `c` writes anew in its place, in the BOARD popup's list.
//
// It reads nothing and asks nothing: the host sends what it holds through the backend's `line` step, which judges it again (60 cells
// of the words as the board draws them, the characters it refuses). What it counts and what it drops are the backend's own
// (`session_board.measure`: the code point ranges `cells` counts as none and as two, the line's cells and `refused_char`'s pattern),
// so the count it shows is the backend's count of the words it holds; words written with Markdown marks may draw shorter, which
// only the backend reads (no Markdown is read here). A state is `{op, chars, caret, base, end, link, anchor, part, decoder}`:
// `chars` the words as code points, `caret` the place typed at, `base` the words it opened with (`c`: the line's words as written),
// `end` the end a change keeps (`{text, cells}`: drawn dim after the words, its cells counted), `link` whether ` ›` stands at the
// row's right end, `anchor`/`part` what the backend points the line at.

const LINE_CELLS = 60;

// The measure: `width(ch)` and `refused(ch)` by the backend's `measure` (else by `fallback`, the host's own, and C0 · C1 refused).
function measurer(m, fallback) {
  const zero = Array.isArray(m && m.zero) ? m.zero : null, wide = Array.isArray(m && m.wide) ? m.wide : null;
  let refuse = /[\x00-\x1f\x7f-\x9f]/u;
  try { if (m && typeof m.refuse === 'string') refuse = new RegExp(m.refuse, 'u'); } catch { /* the C0 · C1 one stands */ }
  const inside = (ranges, code) => {
    let lo = 0, hi = ranges.length - 1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1, r = ranges[mid];
      if (code < r[0]) hi = mid - 1; else if (code > r[1]) lo = mid + 1; else return true;
    }
    return false;
  };
  const width = ch => {
    if (!zero || !wide) return fallback ? fallback(ch) : 1;
    const code = ch.codePointAt(0);
    return inside(zero, code) ? 0 : inside(wide, code) ? 2 : 1;
  };
  const cells = text => [...String(text)].reduce((n, ch) => n + width(ch), 0);
  return { width, cells, refused: ch => refuse.test(ch), limit: Number.isInteger(m && m.cells) && m.cells > 0 ? m.cells : LINE_CELLS };
}

// A line opened: `a` empty, `c` with the line's words as written and the caret at their end.
function open(op, { words = '', end = null, link = false, anchor = null, part = null } = {}) {
  const chars = [...String(words)];
  return { op, chars, caret: chars.length, base: chars.join(''), end: end && Number.isInteger(end.cells) ? end : null, link: !!link,
    anchor, part, decoder: new TextDecoder('utf-8'), cr: false };
}
function words(s) { return s.chars.join(''); }
// The cells the line takes as the board counts them: the words' and the end's it keeps.
function count(s, m) { return m.cells(words(s)) + (s.end ? s.end.cells : 0); }

// Characters put in at the caret: a line break is one blank (`\r\n` one), a character the backend refuses (a control, ESC) is
// dropped, and the line stops at its cells: nothing more goes in once the next character would pass them (a line already longer
// takes nothing, only its characters taken out).
function put(s, text, m) {
  for (const ch of String(text)) {
    if (ch === '\n' && s.cr) { s.cr = false; continue; }
    s.cr = ch === '\r';
    const c = ch === '\r' || ch === '\n' ? ' ' : ch;
    if (m.refused(c)) continue;
    if (count(s, m) + m.width(c) > m.limit) break;
    s.chars.splice(s.caret, 0, c);
    s.caret++;
  }
  return true;
}
// Bytes typed or pasted, as the host reads them (one byte a character, `latin1`): a UTF-8 stream, so a character split across reads
// is put in whole when its rest comes.
function type(s, bytes, m) { return put(s, s.decoder.decode(Buffer.from(String(bytes), 'latin1'), { stream: true }), m); }

// ←→ Home End Backspace Delete.
function key(s, name) {
  if (name === 'left') s.caret = Math.max(0, s.caret - 1);
  else if (name === 'right') s.caret = Math.min(s.chars.length, s.caret + 1);
  else if (name === 'home') s.caret = 0;
  else if (name === 'end') s.caret = s.chars.length;
  else if (name === 'backspace') { if (s.caret > 0) { s.chars.splice(s.caret - 1, 1); s.caret--; } }
  else if (name === 'delete') { if (s.caret < s.chars.length) s.chars.splice(s.caret, 1); }
  else return false;
  return true;
}

// What Enter does: '' writes nothing and closes the line (no words; `c` with its words as they were), else the words to send.
function ready(s) {
  const now = words(s);
  return !now.trim() || s.op === 'change' && now === s.base ? '' : now;
}

// The line as painted parts at `inner` cells: `  + words▏` (`a`) or `  · words▏ end` (`c`: the slot the list marks as the chosen
// line's), the count `32/60칸` at the right end (the caution yellow past the line's cells) and ` ›` after it where the item ends in
// a link. Too long for the room, the end goes first, then the words away from the caret, a `…` where they are cut. The first part
// carries `boardLine` and the caret's `caret` (the host puts the terminal's cursor there). `measure` is the host's (the terminal's).
function row(s, { inner, measure, m, said, styles = {} }) {
  const dim = { dim: true }, text = styles.text || {}, n = count(s, m);
  const right = [{ text: said(n, m.limit), ...(n > m.limit ? styles.warn || {} : dim) }, ...(s.link ? [{ text: ' ›', ...dim }] : [])];
  const lead = [{ text: '  ', boardLine: true }, { text: s.op === 'add' ? '+ ' : '· ', ...dim }];
  const width = parts => parts.reduce((total, part) => total + measure(part.text), 0);
  const room = Math.max(3, inner - width(lead) - width(right) - 1);
  let before = s.chars.slice(0, s.caret), after = s.chars.slice(s.caret), left = false, cut = false;
  let end = s.end && s.end.text ? s.end.text : '';
  const used = () => measure(before.join('')) + 1 + measure(after.join('')) + (left ? 1 : 0) + (cut ? 1 : 0) + measure(end);
  if (used() > room) end = '';
  while (used() > room && after.length) { after = after.slice(0, -1); cut = true; }
  while (used() > room && before.length) { before = before.slice(1); left = true; }
  const parts = [...lead, ...(left ? [{ text: '…', ...dim }] : []), { text: before.join(''), ...text }, { text: '▏', caret: true, ...text },
    { text: after.join(''), ...text }, ...(cut ? [{ text: '…', ...dim }] : []), ...(end ? [{ text: end, ...dim }] : [])];
  const pad = Math.max(1, inner - width(parts) - width(right));
  return [...parts, { text: ' '.repeat(pad) }, ...right];
}

module.exports = { LINE_CELLS, measurer, open, words, count, put, type, key, ready, row };
