// Red **strong** spans for Hearting's Claude window. Splits an answer into blocks (blank lines
// outside code fences), draws only the shapes whose text it knows exactly (paragraph, flat or
// nested list, a heading before them) and hands every other block to the engine unchanged
// (`next`), so tables, quotes, code and anything unrecognised keep the engine's bold-only look.
// Any failure falls back to the engine's own drawing, without a notice.
const RED = { dark: '#F38BA8', light: '#B4233C' }
const LINK = { dark: 'blueBright', light: 'blue' }
// Limits kept far under the official ones (text 100,000 chars, 20,000 elements, Link href 2,048): above them the engine draws.
const LIMIT = { chars: 20000, marks: 800, items: 500, blocks: 500, url: 2000 }
const ITEM = /^( *)([-*+]|\d{1,9}[.)]) (\S.*)$/
const LISTISH = /^ *([-*+]|\d{1,9}[.)])( |$)/
const BLOCKISH = /^([>#]|[-*+]( |$)|\d{1,9}[.)]( |$)|(`{3,}|~{3,})|([-*_] *){3,}$)/
const FENCE = /^ {0,3}(`{3,}|~{3,})/
const isList = (l) => LISTISH.test(l)
// A list item at any indent that has the marker kind (bullet character, or ordered delimiter) of line `l`.
const sameKind = (block, l) => block.some((x) => { const m = LISTISH.exec(x); return m && m[1].slice(-1) === LISTISH.exec(l)[1].slice(-1) })

const many = (text, re) => (text.match(re) || []).length
const tooBig = (t) => t.length > LIMIT.chars || many(t, /\*\*|`|\[/g) > LIMIT.marks || many(t, /^ *([-*+]|\d{1,9}[.)]) /gm) > LIMIT.items || many(t, /\n\s*\n/g) + 1 > LIMIT.blocks
// Text whose meaning depends on its surroundings (indented code, reference definitions, HTML) is never split.
function needsContext(text) {
  // A reference definition, whose name may run over lines (never past a blank line or 999 characters).
  if (/^ {0,3}\[(?:\\.|[^\]\n\\]|\n(?!\s*\n)){0,999}\]:/m.test(text)) return true
  let fence = null; let prev = ''
  for (const l of text.split('\n')) {
    const f = FENCE.exec(l)
    if (fence) { if (f && f[1][0] === fence[0] && f[1].length >= fence.length) fence = null; continue }
    if (f) { fence = f[1]; continue }
    if ((/^( {4}|\t)/.test(l) && !(LISTISH.test(l) && /\S/.test(prev))) || /<[A-Za-z/!?]/.test(l.replace(/`[^`]*`/g, ''))) return true
    prev = l
  }
  return false
}

function blocks(text) {
  const out = []; let cur = []; let fence = null
  const flush = () => { if (cur.length) out.push(cur); cur = [] }
  for (const l of text.split('\n')) {
    const f = FENCE.exec(l)
    if (fence) { cur.push(l); if (f && f[1][0] === fence[0] && f[1].length >= fence.length && /^\s*$/.test(l.slice(f[0].length))) fence = null; continue }
    if (f) fence = f[1]
    if (!fence && /^\s*$/.test(l)) { flush(); continue }
    cur.push(l)
  }
  flush()
  // The engine spaces what follows an indented code block, and what continues a list across a
  // blank line, from the whole text: keep such blocks together and let the engine draw them.
  const merged = []
  for (const b of out) {
    const prev = merged[merged.length - 1]
    if (prev && (/^( {4}|\t)/.test(prev[prev.length - 1]) || /^\s/.test(b[0]) || (isList(b[0]) && sameKind(prev, b[0])))) merged[merged.length - 1] = [...prev, '', ...b]
    else merged.push(b)
  }
  return merged
}

// Inline text -> parts, or null for anything the mod does not draw exactly like the engine.
function inline(src, inStrong) {
  const parts = []; let plain = ''; let i = 0
  if (!inStrong && /[\ud800-\udfff]\*|\*[\ud800-\udfff]/.test(src)) return null // a symbol beside a star: the engine's flanking may differ
  const flush = () => { if (plain) { parts.push({ t: plain }); plain = '' } }
  const bad = (s) => /[*~<\\]|!\[|\[|\]|:\/\/|&#?\w+;|(^|\W)_|_(\W|$)/.test(s) || / {2}$/.test(s)
  while (i < src.length) {
    const c = src[i]
    if (c === '`') {
      const j = src.indexOf('`', i + 1); const t = src.slice(i + 1, j)
      if (j < 0 || !t || t.includes('`') || /^ | $|\n/.test(t) || src[j + 1] === '`' || src[i - 1] === '`') return null
      flush(); parts.push({ code: t }); i = j + 1; continue
    }
    if ((c === '*' || c === '[') && inStrong) return null
    if (c === '*') {
      if (src[i + 1] !== '*' || src[i + 2] === '*' || src[i - 1] === '*') return null
      const p = i > 0 ? src[i - 1] : ' '; const n = src[i + 2] || ' '
      if (/\s/.test(n) || (/[\p{P}\p{S}]/u.test(n) && !/[\s\p{P}\p{S}]/u.test(p))) return null
      let j = i + 2; let k = -1
      while (j < src.length) { if (src[j] === '`') { const e = src.indexOf('`', j + 1); if (e < 0) return null; j = e + 1; continue }
        if (src[j] === '*') { k = j; break } j += 1 }
      if (k < 0 || src[k + 1] !== '*' || src[k + 2] === '*') return null
      const pc = src[k - 1]; const nc = src[k + 2] || ' '
      if (k === i + 2 || /\s/.test(pc) || (/[\p{P}\p{S}]/u.test(pc) && !/[\s\p{P}\p{S}]/u.test(nc))) return null
      const kids = inline(src.slice(i + 2, k), true)
      if (!kids) return null
      flush(); parts.push({ strong: kids }); i = k + 2; continue
    }
    if (c === '[') {
      const m = /^\[([^\][*`_<\\]+)\]\((https?:\/\/[^\s()<>]+)\)/.exec(src.slice(i))
      if (!m || /&#?\w+;|\\/.test(m[1] + m[2]) || m[2].length > LIMIT.url) return null
      flush(); parts.push({ link: m[2], t: m[1] }); i += m[0].length; continue
    }
    let j = i; while (j < src.length && !'`*['.includes(src[j])) j += 1
    plain += src.slice(i, j); if (bad(src.slice(i, j))) return null; i = j
  }
  flush()
  return parts
}

// A block -> {head?, para?, list?} (inline parts already parsed) when the whole thing is a shape the
// mod knows exactly; else null. Order: an optional heading, then paragraph lines, then a list.
function parse(lines) {
  if (lines.some((l) => l.includes('|'))) return null // any pipe: a table may hide here
  let k = 0; const r = {}
  if (/^#{1,6} +\S/.test(lines[0])) { r.head = lines[0]; k = 1 }
  const para = []
  while (k < lines.length && !LISTISH.test(lines[k])) {
    if (/^(\s|[>#<])|^([-*_] *){3,}$|^[-=]+ *$|^\[.*\]:|\t|\\$| {2}$|^ {0,3}(`{3,}|~{3,})/.test(lines[k])) return null
    para.push(lines[k]); k += 1
  }
  if (para.length && !(r.para = inline(para.join('\n')))) return null
  if (k < lines.length) {
    const items = []; const st = []; const first = ITEM.exec(lines[k])
    // A list may interrupt a paragraph only as a bullet list or an ordered list starting at 1.
    if (!first || (para.length && !(first[2].length === 1 || /^1[.)]$/.test(first[2])))) return null
    for (; k < lines.length; k += 1) {
      const m = ITEM.exec(lines[k]); if (!m || BLOCKISH.test(m[3]) || /^\[[ xX]\]/.test(m[3])) return null
      const depth = m[1].length / 2; const bullet = m[2].length === 1; const kind = m[2].slice(-1); const parts = inline(m[3])
      // An inner item sits exactly under its bullet parent's content column (two columns in); a sibling keeps the marker.
      if (!parts || m[1].length % 2 || depth > st.length || (depth > 0 && !bullet) || (depth === st.length ? depth > 0 && !st[depth - 1].bullet : st[depth].kind !== kind)) return null
      st.length = depth; st[depth] = { bullet, kind }
      items.push({ depth, bullet, num: parseInt(m[2], 10), parts })
    }
    if (items.filter((x) => !x.bullet).length > 9) return null
    r.list = items
  }
  return r.para || r.list ? r : null
}

export function register(on) {
  on('ui.render', { component: 'AssistantMessage' }, async ($, e, next) => {
    const text = e.props && e.props.text
    try {
      // Summary rows, text without strong, and continuation messages keep the engine's drawing.
      if (e.props.isSummary || !e.props.isFirstOfReply || typeof text !== 'string' || !text.includes('**') || tooBig(text) || needsContext(text)) return next(e)
      const bs = blocks(text).map((lines) => ({ lines, p: lines.join('\n').includes('**') ? parse(lines) : null }))
      if (!bs.some((b) => b.p)) return next(e)
      const th = ((await $.config.list()).find((r) => r.key === 'theme') || {}).value
      const mode = typeof th === 'string' && th.startsWith('light') ? 'light' : 'dark'
      const { Box, Text, Link } = $.ui.resolve(e)
      const spans = (parts) => parts.map((p) => {
        if (p.strong) return Text({ color: RED[mode], bold: true, children: spans(p.strong) })
        if (p.code !== undefined) return Text({ color: 'suggestion', children: [p.code] })
        if (p.link) return Text({ color: LINK[mode], children: [Link({ href: p.link, label: p.t })] })
        return p.t
      })
      const col = (node) => Box({ paddingLeft: 2, flexDirection: 'column', children: [node] })
      const kids = []
      for (const [i, b] of bs.entries()) {
        const p = b.p; const props = { ...e.props, isFirstOfReply: i === 0 }
        if (!p || p.head) {
          // The engine draws a heading or any block the mod does not know; it keeps its own margin above.
          const node = await next({ ...e, props: { ...props, text: p ? p.head : b.lines.join('\n') } })
          kids.push(i === 0 ? node : col(node))
          if (!p) continue
        }
        const inner = []
        if (p.para) inner.push(Text({ children: spans(p.para) }))
        if (p.list) {
          let n = p.list[0].num
          inner.push(Box({ flexDirection: 'column', children: p.list.map((x) => Box({ paddingLeft: x.depth * 2, flexDirection: 'row', children: [
            Box({ flexShrink: 0, children: [Text({ children: [x.bullet ? '- ' : `${n++}. `] })] }), Box({ flexShrink: 1, children: [Text({ children: spans(x.parts) })] })] })) }))
        }
        const body = Box({ flexDirection: 'column', children: inner })
        if (p.head) kids.push(Box({ paddingLeft: 2, marginTop: 1, flexDirection: 'column', children: [body] }))
        else if (i === 0) kids.push(Box({ marginTop: 1, flexDirection: 'row', children: [Box({ width: 2, flexShrink: 0, children: [Text({ color: 'text', children: ['●'] })] }), body] }))
        else kids.push(Box({ paddingLeft: 2, marginTop: 1, flexDirection: 'column', children: [body] }))
      }
      return Box({ flexDirection: 'column', children: kids })
    } catch (err) { return next(e) }
  })
}
