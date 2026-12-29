'use strict';
const fs=require('node:fs');
// Only the visible native footer/sidebar. Never a readiness or identity claim.
function observe(harness, lines, sid) {
  const valid=n=>Number.isFinite(n)&&n>=0&&n<=100;
  if(harness==='claude') {
    // The shared row: `[e9] project (git) │ Model effort │ context ━━── N% │ …`
    // (an older release painted `📁 project · ⎇ branch · context … · Model effort`).
    const at=lines.findLastIndex(line=>/ │ context\s+[━─█░]+\s+\d/.test(line));
    if(at>=0){
      const status=lines.slice(at,at+3).map(s=>s.trim()).join(' │ ');
      const found=status.match(/(?:^|│)\s*([^│]*?)\s*│\s*context\s+[━─█░]+\s+(\d+(?:\.\d+)?)%/);
      const choice=found?.[1].match(/^(.+?)(?:\s+(low|med|medium|high|xhigh|max|ultra))?$/);
      const named=choice&&!/…|\.\.\.|^\[|\)$/.test(choice[1]);
      const effort=choice?.[2]==='med'?'medium':choice?.[2]||'';
      if(found&&valid(+found[2]))return {sid,percent:+found[2],...(named?{model:choice[1],effort}:{})};
    }
    const older=lines.findLastIndex(line=>line.includes('📁 ')&&line.includes('⎇ '));
    if(older>=0) {
      const at=older;
      // The panel paints Claude's whole status area; this row owns no field.
      // Its exact callback values are still display evidence for the header.
      const status=lines.slice(at,at+3).map(s=>s.trim()).join(' · ');
      const selected=status.match(/context\s+[━─█░]+\s+(\d+(?:\.\d+)?)%\s*·\s*([^·]+?)\s*·\s*(?:5h|7d)\b/);
      const context=status.match(/context\s+[━─█░]+\s+(\d+(?:\.\d+)?)%/);
      const choice=selected?.[2].trim().match(/^(.+?)(?:\s+(low|medium|high|xhigh|max|ultra))?$/);
      const model=selected&&!/…|\.\.\.|^(?:\d+[hd]|weekly)\b/i.test(choice[1])?{model:choice[1],effort:choice[2]||''}:{};
      if(context&&valid(+context[1]))return {sid,percent:+context[1],...model};
    }
  }
  if(harness==='codex')for(const line of lines.slice(-4)) {
    const m=line.match(/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\s*·.*?Context\s+(\d+(?:\.\d+)?)% used(?:\s*·|\s*$)/i);
    if(m&&(!sid||m[1]===sid)&&valid(Number(m[2]))){
      const chosen=line.match(/Context\s+[\d.]+% used\s*·\s*([\w./:-]+)\s+(low|medium|high|xhigh|max|ultra)(?=\s*·|\s*$)/);
      return {percent:Number(m[2]),sid:m[1],...(chosen?{model:chosen[1],effort:chosen[2]}:{})};
    }
  }
  if(harness==='codex'){
    // Before a thread exists, native omits the ID/title fields from its managed
    // footer. The selected model is still present beside the native help row.
    for(let y=Math.max(0,lines.length-4);y+1<lines.length;y++){
      if(!/(?:^|\s)\? for shortcuts(?:\s|$)/.test(lines[y+1])||!/^ {2}\S/.test(lines[y]))continue;
      const seen=lines[y].match(/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/i)?.[0];
      if(seen&&sid&&seen!==sid)continue;
      const selected=lines[y].match(/(?:^ {2}| · )([\w./:-]+)\s+(low|medium|high|xhigh|max|ultra)(?=\s*·|\s*$)/);
      if(selected){const context=lines[y].match(/Context (\d+(?:\.\d+)?)% used/);return {model:selected[1],effort:selected[2],...(seen?{sid:seen}:{}),...(context&&valid(+context[1])?{percent:+context[1]}:{})};}
    }
    for(const line of lines.slice(-4)){
      const footer=line.match(/^ {2}([\w./:-]+)\s+(low|medium|high|xhigh|max|ultra)\s+·\s+(?:\/|~)/);
      if(footer)return {model:footer[1],effort:footer[2]};
    }
    const rows=lines.slice(0,12),at=rows.findIndex(s=>/OpenAI Codex\s*\(v[\d.]+\)/.test(s));
    if(!sid&&at>=0)for(const line of rows.slice(at+1,at+5)){
      const chosen=line.match(/^\s*[│ ]\s*model:\s+([\w./:-]+)(?:\s+(low|medium|high|xhigh|max|ultra))?(?:\s+\/model|\s*│?\s*$)/);
      if(chosen)return {model:chosen[1],effort:chosen[2]||''};
    }
  }
  if(harness==='claude'&&!sid){
    const at=lines.slice(0,10).findIndex(line=>/Claude Code v\d/.test(line));
    if(at>=0)for(const line of lines.slice(at+1,at+3)){
      const choice=line.match(/\s{2}([A-Za-z0-9][^·│]{0,96}?)\s+·\s+(?:API Usage Billing|Claude (?:Max|Pro)|Team|Enterprise)/);
      if(choice){const effort=lines.slice(-8).map(s=>s.match(/● (low|medium|high|max) · \/effort/)).find(Boolean);return {model:choice[1].trim(),effort:effort?.[1]||''};}
    }
  }
  if(harness==='opencode') {
    for(const line of lines.slice(-3)){
      const percent=line.match(/\s+\d[\d,.]*[KkMm]?\s+\((\d+(?:\.\d+)?)%\)\s+ctrl\+p commands\b/);
      if(percent&&valid(Number(percent[1])))return {percent:Number(percent[1]),sid,owned:['context']};
    }
    const width=Math.max(0,...lines.map(s=>s.length));
    for(let i=0;i+2<lines.length;i++) {
      const at=lines[i].search(/Context\s*$/);
      if(at<Math.max(20,width/2))continue;
      const tokens=lines[i+1].slice(at).trim(),m=lines[i+2].slice(at).trim().match(/^(\d+(?:\.\d+)?)% used$/);
      if(/^\d[\d,]* tokens$/.test(tokens)&&m&&valid(Number(m[1])))return {percent:Number(m[1]),sid,owned:['context']};
    }
  }
  return null;
}
// Rows whose text equals the statusline output Claude's callback recorded for
// this exact session. Only Claude's statusline area counts: the rows directly
// under the lowest input box (a rule that may carry the session's name, a `❯` prompt row, a rule). A screen
// without that box, such as the Ctrl+O transcript, conceals nothing, and only a
// complete contiguous match counts; the previous record covers the paint in flight.
function claudeStatusRows(lines,sid,record,cellWidth=s=>s.length) {
  if(!sid||!record||record.session_id!==sid)return new Set();
  const rule=s=>/^─{8,}$/.test(String(s).trim());
  // A named session carries its name in the box's upper border: rule glyphs, one
  // blank-set-off piece of text, rule glyphs (the name at either end or between).
  const named=s=>{
    const m=String(s).trim().match(/^(─+) [^─]*\S[^─]* (─+)$/);
    return !!m&&m[1].length+m[2].length>=8;
  };
  // A name as long as the box is wide (one Claude took from a long first message) leaves a rule glyph or
  // two, or none before it: the row is the border by being as wide as the lower one, over the prompt row.
  const filled=(s,bottom)=>{
    const row=String(s).trimEnd();
    return /^(?:─+)? [^─]*\S[^─]* ─+$/.test(row)&&cellWidth(row)+8>cellWidth(String(bottom).trimEnd());
  };
  const upper=s=>rule(s)||named(s);
  let bottom=-1;
  for(let y=lines.length-2;y>=1&&bottom<0;y--)if(rule(lines[y])){
    let top=y-1;while(top>=0&&!upper(lines[top])&&!(/^❯/.test(String(lines[top+1]))&&filled(lines[top],lines[y])))top--;
    if(top>=0&&top<y-1&&/^❯/.test(String(lines[top+1])))bottom=y;
    else return new Set();
  }
  if(bottom<0)return new Set();
  // Cell spacing after wide glyphs and emoji presentation selectors are
  // terminal rendering, not text; every visible character must still match.
  const norm=s=>String(s).replace(/[\s\uFE0F]+/g,'');
  const same=(row,want)=>{
    const a=norm(row),b=norm(want);if(!a||!b)return false;if(a===b)return true;
    // Claude clips a line wider than its row with an ellipsis.
    return a.length>=12&&/…$/.test(a)&&b.startsWith(a.slice(0,-1).trimEnd());
  };
  const y=bottom+1;
  for(const want of [record.lines,record.previous]){
    if(!Array.isArray(want)||!want.length||want.length>6||!want.every(s=>typeof s==='string'&&norm(s)))continue;
    // A native screen too short for the whole record ends on its first rows: those
    // rows, running to the screen's last line, are the recorded ones and yield too.
    const shown=Math.min(want.length,lines.length-y);
    if(shown>0&&want.slice(0,shown).every((line,i)=>same(lines[y+i],line)))return new Set(want.slice(0,shown).map((_l,i)=>y+i));
  }
  return new Set();
}
function firstLine(value) {return [{text:'context '+value.percent+'%',dim:true}];}
// Codex's managed footer row. The shell owns its first `thread-id` field: an
// ID-only row is blanked, and otherwise only the leading `  <id> · ` cells are,
// while the value stays on the inner screen for identification. The whole row
// yields only when every other field equals what the common area painted.
function footerConcealment(harness,lines,sid,plan,painted=[],details=[]) {
  const none={rows:new Set(),cells:new Map()};
  if(harness!=='codex'||!sid||plan?.sid!==sid||!Array.isArray(plan.fields)
     ||plan.config?.items?.[0]!=='thread-id'||JSON.stringify(plan.fields[0])!==JSON.stringify([sid]))return none;
  try {
    const s=fs.lstatSync(plan.config.path,{bigint:true});
    const generation=[s.dev,s.ino,s.size,s.mtimeNs,s.ctimeNs].map(String);
    if(!s.isFile()||s.uid!==BigInt(process.getuid())||s.mode&0o022n
       ||JSON.stringify(generation)!==JSON.stringify(plan.config.stamp))return none;
  }catch{return none;}
  let shown=Array.isArray(plan.lines)&&plan.lines.length>0&&plan.common!==false;
  if(shown&&plan.presentation==='session-panel'){
    if(!Array.isArray(plan.detail_lines)||!plan.detail_lines.length
       ||JSON.stringify(plan.detail_lines)!==JSON.stringify(details)
       ||!plan.lines.every(line=>painted.some(row=>row.trim()===line.trim())))shown=false;
  }else if(shown&&!painted.some((_row,offset)=>plan.lines.every((line,i)=>line.trimEnd()===painted[offset+i]?.trimEnd())))shown=false;
  const expected=plan.fields.filter(field=>Array.isArray(field)&&field.length);
  const id=sid.replace(/[^0-9a-f-]/gi,'');
  if(id!==sid||!/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(sid))return none;
  // Codex marks a working thread with a spinner after the ID, and an untitled
  // thread's `thread-title` field repeats its ID. Both belong to the ID cells.
  // A narrow footer clipped right after them (`·…`) carries nothing else.
  const cell=id+'(?: [\\u2800-\\u28ff])?';
  const only=new RegExp('^ +'+cell+'(?: · '+cell+')?(?: ·…| …|…)?\\s*$'),leading=new RegExp('^( +'+cell+' · (?:'+cell+' · )?).+$');
  const found=[];
  for(let y=Math.max(0,lines.length-4);y+1<lines.length;y++) {
    // The help row anchors the footer; while a draft is typed Codex drops
    // `? for shortcuts`, and the composer row just above anchors it instead.
    const help=/(?:^|\s)\? for shortcuts(?:\s|$)/.test(lines[y+1]);
    if(!help&&!lines.slice(Math.max(0,y-3),y).some(row=>/^›/.test(row)))continue;
    if(only.test(lines[y])){found.push({y});continue;}
    const match=lines[y].match(leading);
    if(!match)continue;
    const fields=lines[y].trim().split(' · ').map(text=>text.replace(/\s+/g,' '));
    const whole=shown&&fields.length===expected.length&&fields.every((value,i)=>expected[i].includes(value));
    found.push(whole?{y}:{y,cells:match[1].length});
  }
  if(found.length!==1)return none;
  const [row]=found;
  return row.cells?{rows:new Set(),cells:new Map([[row.y,row.cells]])}:{rows:new Set([row.y]),cells:new Map()};
}
function hiddenFooterRows(...args){return footerConcealment(...args).rows;}
// 11-16 (spec E9 rule 60): the native rows that are a harness's own last line, which the shell writes over (the last of
// them takes its one line, the others are blanked). Found only when the screen has the harness's own footer layout; a
// row that is merely like it is left alone (review of #1662: what is not found is not covered).
// Codex: the footer rows are the ones after the composer's last `›` row (a multi-line draft's rows end at the blank row
// that closes the composer), and they are exactly two, the status row and the help row, or exactly one, the thread-id
// status row Codex draws without a help row (the layout `pane_ownership._codex_current_footer` reads). The status row
// opens with a word, a number or a path, never a sign (`↳ queued`, `⏎ to send`, `■ stream error`); a row that opens
// with a thread's id counts only as the id status row (`<id> · …`), not as a draft's line that begins with an id.
// OpenCode: its bottom bar is the row with `ctrl+p commands` among the last three, and the row right above it that
// opens with the working folder; without that row nothing is covered.
// Claude's rows are the ones its recorded status text fills (`claudeStatusRows`).
function codexSeparator(line){return !line.trim()||/^─+$/.test(line.trim());}
function footerRows(harness,lines,sid){
  const n=lines.length,from=Math.max(0,n-4);
  const help=s=>/(?:^|\s)\? for shortcuts(?:\s|$)/.test(s||'')||/(?:\^c|ctrl\+c) copy · enter copy & follow · esc clear/i.test(s||'');
  if(harness==='codex'){
    const rows=Array.from({length:n},(_,y)=>lines[y]||'');
    const uuid='[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',idStatus=new RegExp('^ +'+uuid+'(?: [\\u2800-\\u28ff])? · ','i'),idFirst=new RegExp('^ +'+uuid,'i');
    let top=-1;for(let y=n-1;y>=0&&top<0;y--)if(/^›/.test(rows[y].trim()))top=y;
    if(top<0)return [];
    const tail=[];for(let y=top+1;y<n;y++)if(!codexSeparator(rows[y]))tail.push(y);
    // The footer block: the rows after the composer's closing blank row, when there is one.
    let first=tail.length;while(first>0&&(first===tail.length||tail[first]-tail[first-1]===1))first--;
    const block=tail.slice(first);
    // A thread-id-only status line has no separator after the UUID.
    // Require the selected ID and a gap after the draft before replacing it.
    const y=block[0];
    if(y>=from&&y>top+1&&codexSeparator(rows[y-1])&&idFirst.test(rows[y])&&
       rows[y].trim().replace(/ [\u2800-\u28ff]$/u,'')===sid&&
       (block.length===1||block.length===2&&(help(rows[y+1])||/^ +← for agents(?:\s|$)/.test(rows[y+1]))))
      return [y];
    if(block.length===2&&block[0]>=from&&help(rows[block[1]])&&!help(rows[block[0]])
       &&/^ {2}[\p{L}\p{N}~.\/]/u.test(rows[block[0]])&&(!idFirst.test(rows[block[0]])||idStatus.test(rows[block[0]])))return [block[0]];
    if(block.length===1&&block[0]>=from&&idStatus.test(rows[block[0]]))return [block[0]];
    return [];
  }
  if(harness==='opencode'){
    const out=[],bar=y=>/ctrl\+p commands\b/.test(lines[y]||''),path=/^\s*(?:~|\/)[\w.\-\/~]*(?::\S+)?(?:\s{2,}|$)/;
    for(let y=Math.max(0,n-3);y<n;y++){
      const row=lines[y]||'';
      if(bar(y)||y+1<n&&bar(y+1)&&path.test(row)&&/\S/.test(row))out.push(y);
    }
    return out;
  }
  return [];
}

// Codex paints the shortcut with the empty composer, even during an active
// turn. Read the native rows, never the panel or the last idle observation.
// A narrow footer can drop the hint. In that case require a dim placeholder
// and a recognizable status line. A draft or a menu wins over stale help.
function codexComposer(terminal) {
  const buffer=terminal.buffer.active;
  if(buffer.viewportY!==buffer.baseY)return null;
  const row=y=>buffer.getLine(buffer.baseY+y);
  const text=y=>row(y)?.translateToString(true)||'';
  let y=terminal.rows-1;
  const bottom=Math.max(0,y-5);
  while(y>=bottom&&!text(y).trim())y--;
  if(y<=bottom)return null;
  const help=text(y),hint=/^ *← for agents(?: · |(?= +|$))/.exec(help);
  const status=s=>/^ +[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}(?: |$)/i.test(s);
  if(!hint&&!status(help)&&!/^ +\? for shortcuts(?: |$)/.test(help))return null;
  // The prompt ends in one separator, followed by an optional status
  // row and the help line. Do not treat a second draft line as status.
  const p=codexSeparator(text(y-1))?y-2:y-3;
  if(p<bottom||!codexSeparator(text(p+1))||!/^›(?: |$)/.test(text(p)))return null;
  const prompt=row(p);
  for(let col=1;col<terminal.cols;col++){
    const cell=prompt.getCell(col);
    if(cell?.getChars().trim()&&!cell.isDim())return {empty:false};
  }
  if(!hint&&!text(p).slice(1).trim())return null;
  return {empty:true,y,mask:hint?.[0].length||0};
}
// The picker replaces the composer and ends with its own keyboard hints.
function codexModelPicker(terminal, sessionOnly) {
  const buffer=terminal.buffer.active;
  if(buffer.viewportY!==buffer.baseY)return false;
  const line=i=>buffer.getLine(buffer.baseY+i)?.translateToString(true)||'';
  let last=terminal.rows-1;
  while(last>0&&!line(last).trim())last--;
  const hint=line(last).trim();
  if(!/^enter (?:select|default|session)(?: · s session)? · esc back$/.test(hint)||sessionOnly&&!hint.includes(' · s session'))return false;
  const lines=Array.from({length:last},(_,i)=>line(i));
  const option=lines.findLastIndex(row=>/^› \d+\. /.test(row.trimStart()));
  if(option<0)return false;
  const title=lines.slice(0,option).findLastIndex(line=>/^(?:Select Model(?: and Effort)?|Select Reasoning Level for .+|Advanced Reasoning)$/.test(line.trim()));
  if(title<0)return false;
  const cell=buffer.getLine(buffer.baseY+title)?.getCell(lines[title].search(/\S/));
  return !!cell?.isBold();
}
// /model also confirms the choice above the composer when the footer shows only the thread ID.
function codexModelNotice(terminal, lines, sid) {
  if(!sid)return null;
  const prompt=lines.findLastIndex(line=>/^›(?: |$)/.test(line));
  if(prompt<0)return null;
  const last=lines.slice(0,prompt).findLastIndex(line=>!codexSeparator(line));
  const pattern=/^• Model changed to ([\w./:-]{1,128})(?: (none|minimal|low|medium|high|xhigh|max|ultra|persistent|default))?(?: (?:standard|fast))?(?: for (?:this session only|this conversation))?$/;
  const text=lines[last]?.trim()||'';
  const at=text.startsWith('• ')?last:/^ {2,}\S/.test(lines[last]||'')?last-1:-1;
  if(at<0)return null;
  const match=(at===last?text:lines[at].trim()+' '+text).match(pattern);
  if(!match||!codexComposer(terminal)?.empty)return null;
  const [footer]=footerRows('codex',lines,sid);
  if(footer===undefined||lines[footer].trim().split(/\s+/)[0]!==sid)return null;
  const dot=terminal.buffer.active.getLine(terminal.buffer.active.baseY+at)?.getCell(lines[at].indexOf('•'));
  return dot?.isDim()?{model:match[1],effort:match[2]||''}:null;
}
// Spec rule 49 (d): the one narrow-width judgment. Beside the native area an open panel
// folds by itself when the native area would be left under NATIVE_MIN columns, and opens
// again when there is room. The judgment stands only while the person has not chosen: a
// panel folded by hand stays folded however wide the window grows, and one opened by hand
// stays open however the width changes (where it cannot stand beside, `layout` puts it
// under the native area and back beside once the width returns). The bottom layout never
// narrows the native area, so only a hand folds it. `pinned` (the settings editor or a
// question being answered) keeps an open panel open. A panel folded by itself opens again
// only REOPEN_MARGIN columns past the threshold, so a window dragged across it does not
// jump back and forth (#1586 review follow-up 2).
const NATIVE_MIN=60,REOPEN_MARGIN=3;
const sideWidth=configuration=>{const width=configuration?.side_width;return Number.isInteger(width)&&width>=32&&width<=80?width:0;};
function fold({cols,choice=null,configuration={},pinned=false,expanded=true}) {
  configuration=configuration&&typeof configuration==='object'?configuration:{};
  // A choice made by hand holds at every width.
  if(choice)return {folded:choice.folded===true,choice};
  const width=sideWidth(configuration);
  const roomy=!(configuration.layout==='side'&&width)||cols-width-2>=NATIVE_MIN+(expanded?0:REOPEN_MARGIN);
  return {folded:!roomy&&!pinned,choice:null};
}
// Spec rule 49 (c), as the person changed it (11-15: "전체를 한줄로만 만들자"): folded, the panel is one
// row under the native area in every placement and however it folded (by itself or by hand), whatever
// the window's height and whatever it shows, so a question coming or going never moves the native
// area. The native always keeps its whole width.
function foldRows(rows){return 1;}
// `panelRows` is the panel's row count under the native area; the native keeps at least one row.
function layout({cols,rows,expanded=true,configuration={},panelRows=1}) {
  configuration=configuration&&typeof configuration==='object'?configuration:{};
  const width=sideWidth(configuration),wanted=configuration.layout==='side'&&width>0;
  // An open panel stands beside the native area when it physically fits (the native area
  // keeps 48 columns, the window 8 rows). Short of that (only a panel opened by hand in a
  // window narrower than the fold judgment above) it opens under the native area, and it
  // stands beside again once the window is wide enough. Folded, it is the strip under it.
  const side=expanded&&wanted&&cols-width-2>=48&&rows>=8;
  // The one placement rule for every harness: a side panel sits right (the
  // default) or left of the native area, two blank cells apart. Only the
  // shell's own panel moves; the native area keeps its own column count.
  const left=side&&configuration.position==='left';
  return {side,folded:!expanded,left,gap:side?2:0,panelCols:side?width:cols,nativeCols:side?cols-width-2:cols,
    nativeRows:side?rows:Math.max(1,rows-panelRows),
    panelColumn:side&&!left?cols-width:0,nativeColumn:left?width+2:0,panelRow:side?0:null};
}
function blockHeight({harness,count,detail=0,limit,loaded=true}) {
  const summary=count||(!loaded&&harness!=='claude'?1:0);
  return Math.min(limit,Math.max(summary,detail+(detail&&summary?1:0)));
}
function publisher(directory, identity) {
  // One bounded observation in the existing private PTY directory. Neither
  // attachment identity nor its delivery/readiness record is changed by this.
  const fs=require('node:fs/promises'),path=require('node:path');
  const target=path.join(directory,'native-display.json');
  const temporary=target+'.'+process.pid+'.tmp';
  let pending,last,inflight,draining,writing=false;
  async function flush() {
    if(writing)return;
    writing=true;
    try {
      while(pending!==undefined) {
        const raw=pending;pending=undefined;inflight=raw;
        try {await fs.writeFile(temporary,raw,{mode:0o600});await fs.rename(temporary,target);last=raw;}
        catch {try{await fs.unlink(temporary);}catch{}}
        finally {inflight=undefined;}
      }
    } finally {writing=false;}
  }
  return values=>{
    const selected=identity();
    if(!selected.sid||!selected.native_pid)return;
    const fields={};
    for(const key of ['model','effort'])if(values[key]===null||typeof values[key]==='string')
      fields[key]=values[key]===null?null:values[key].slice(0,128).replace(/[\x00-\x1f\x7f]/g,'');
    if(values.upgrade_reason===null||typeof values.upgrade_reason==='string')
      fields.upgrade_reason=values.upgrade_reason===null?null:values.upgrade_reason.slice(0,48).replace(/[^a-z-]/g,'');
    if(values.context_percent===null||Number.isFinite(values.context_percent)&&values.context_percent>=0&&values.context_percent<=100)
      fields.context_percent=values.context_percent;
    const raw=JSON.stringify({schema:'hearting-native-display-v1',
      harness:selected.harness,sid:selected.sid,pid:selected.native_pid,start:selected.native_start,
      host_pid:selected.host_pid,host_start:selected.host_start,incarnation:selected.incarnation,
      values:fields});
    const newest=pending!==undefined?pending:(writing?inflight:last);
    if(raw===newest||Buffer.byteLength(raw)>4096)return draining;
    pending=raw;if(!writing)draining=flush();return draining;
  };
}
function titleSequence(title) {
  const text=[...String(title).replace(/[\x00-\x1f\x7f-\x9f]/g,'')].slice(0,1024).join('');
  return '\x1b]2;'+text+'\x07';
}
module.exports={layout,fold,foldRows,NATIVE_MIN,REOPEN_MARGIN,observe,firstLine,hiddenFooterRows,footerConcealment,footerRows,codexComposer,codexModelPicker,codexModelNotice,claudeStatusRows,blockHeight,titleSequence,publisher};
