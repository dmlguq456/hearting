'use strict';
// Local presentation and drafts only. The canonical questions API owns every effect.
const {StringDecoder}=require('node:string_decoder');
const {keyRows}=require('./panel-view.cjs');
const {START,END,WORD_LEFT,WORD_RIGHT,WORD_DELETE,TEXT_START,TEXT_END,after,before,lineStart,lineEnd,wordLeft,wordRight,moved,rowOf,...edit}=require('./text-edit.cjs');
const SENT_KEEP_MS=10*60*1000;
const ANSWER_FULL=Symbol('answer full');
// 11-26 (the person: "질문 답변에서 줄바꿈이 안되네.. 내가 자유도 높이라고 했지 않나?"): a written answer takes lines.
// Enter alone still sends it. A line break goes in with every key the native input below takes for one in
// this shell (the outer terminal's own bytes reach it unchanged): Ctrl+J (LF, apart from Enter's CR in the
// raw terminal), Alt/Option+Enter (`ESC CR`, also what a terminal set up for Shift+Enter often sends), `\`
// then Enter, and a modified Enter where the terminal reports one (kitty `CSI 13;<mods>u`, xterm
// modifyOtherKeys `CSI 27;<mods>;13~`, kitty's Ctrl+J `CSI 106;5u`).
const NEWLINE_CSI=/^\x1b\[(?:13;(?:[2-9]|1\d)u|27;(?:[2-9]|1\d);13~|106;5u)$/;
// 11-26: a paste whose bytes stop this long has stalled (Fleet's `_PASTE_IDLE`); review 1861: it is not over then.
const PASTE_IDLE=1000;
// Review 1861: while a paste is open the person's key is a read holding one key with nothing after it for this long
// (Fleet's `_PASTE_KEY_WAIT`); a paste resumed after a stall can bring its next byte, a CR, alone, its rest after a gap not measured on a real link.
const PASTE_KEY_WAIT=150;
// A second Enter sooner than this after the first is the same press held down, not the person saying it again.
const HELD_ENTER=120;
// A read holding one key as a person types it: one byte, one character, or one whole escape sequence (an arrow, a
// modified key, a mouse or focus report, a terminal's reply). A paste's bulk holds more. Fleet's reader tells keys from
// a paste by the same rule (`render_input._one_key`): to end a paste and to pass a dropping.
const ONE_SEQUENCE=/^\x1b(?:\[[0-?]*[ -\/]*[@-~]|O[\x20-\x7e]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[\x20-\x7f])$/;
function oneKey(data){
  if(data.length===1||ONE_SEQUENCE.test(data.toString('latin1')))return true;
  let text=data.toString('utf8');if(text[0]==='\x1b')text=text.slice(1);
  const chars=[...text];return chars.length===1&&chars[0]!=='\ufffd'&&chars[0]>=' ';
}
module.exports=function({changed,answer,action,cellWidth,hold=()=>'',pasteIdle=PASTE_IDLE,keyWait=PASTE_KEY_WAIT,heldEnter=HELD_ENTER}) {
  let focused=false,items=[],index=0,frozen,stale=false,busy=false,scroll=0,follow=true,moves=0,seat=null,answeredAt=0,escapedAt=0;
  // 11-28 (the person: "답 보냄의 내용을 누르면 그것과 관련된게 여전히 뜨게끔"): a sent answer's line pressed on the panel opens its
  // question and answer as they were when pressed, until another press or the popup closes.
  let viewing=null;
  // How the popup was last opened (the host's word for it) and when: kept with the answer sent from it.
  let opened={how:'',at:0};
  // 12-31 (the person: "난 답변 한적이 없는데?"): the popup opens with nothing chosen, and an Enter the person gives before
  // choosing or writing anything on a question since it opened never sends. The first one only stands on what it would
  // send (what was picked or written before, else the recommended choice, else the first) and says so (`again`); the
  // next sends it. `own`: the questions chosen or written on since the popup opened, whose Enter sends at once.
  let own=new Set(),again=null;
  let decoder=new StringDecoder('utf8'),escape='',pasting=false,escapeTimer,skipTail=false,changeArmed=false,pasteCR=false,gapSeat=null,gapArmed=false;
  // 11-26 (review 1861): a paste whose bytes stop for a second has stalled. It is not over: what comes after is still
  // its text (a line break, a tab, an Esc of its own). Only a key pressed then (`oneKey` with nothing after it for
  // `keyWait`: Enter, Esc; Ctrl+] at any time in a paste) ends it and is that key (`held` waits for it). The rest of
  // that paste is then dropped (`discarding`) but only its bulk: a read holding one key, or a new paste, goes on. The
  // line breaks a paste ends a secret with are held until more of it comes; `pasteLines`: this paste put a line break
  // inside the secret.
  let pasteTimer,heldBreaks=0,pasteLines=false,stalled=false,discarding=false,discardTail='',discardTimer,held=-1,heldTimer;
  // 11-26: the answer's rows are laid out at the popup's width when painted; ↑↓ move between those rows (the
  // cell column held while they repeat), and the rows shown follow the place when the answer is taller than its room.
  let answerColumns=60,goal=null,answerTop=0,answerSeat=null;
  let labels={},styles={},help='';
  const entries=new Map();
  const key=item=>item.id+'@'+item.revision;
  const state=item=>{
    if(!entries.has(key(item)))entries.set(key(item),{answers:{},drafts:{},typing:{},cursor:{},caret:{},carried:{},default:{},notice:'',state:null,sentAt:0});
    return entries.get(key(item));
  };
  // Rule 5 (11-14): the moment the person's answer is sent it has left their hands. While it
  // travels (`submitted`) the question is one dim line, never one to choose again; once its
  // session has it (`received`, `applied`) the line stays until SENT_KEEP_MS after it was sent
  // (11-16), then goes. A failed delivery leaves these states and the question comes back with
  // its existing word.
  const phase=item=>{
    const entry=state(item),local=entry.state,remote=item.request_state;
    if(['received','applied'].includes(remote)||['received','applied'].includes(local)){
      // Its age decides: a clock behind the send (a negative age) leaves no age, so the line goes.
      const age=Date.now()-entry.sentAt;
      return entry.sentAt&&age>=0&&age<SENT_KEEP_MS?'sent':'done';
    }
    return remote==='submitted'||local==='submitted'?'sent':null;
  };
  const flat=()=>items.filter(item=>!phase(item)).flatMap(item=>(item.questions||[]).map(question=>({item,question})));
  // (Fix 1: the sent answer pressed comes before a changed question kept with its draft, which stays under it.)
  const under=()=>frozen||flat()[index],current=()=>viewing||under();
  const text=(name,fallback)=>labels[name]||fallback;
  const span=(value,style='dim')=>({text:String(value),...(styles[style]||{dim:style==='dim'})});
  const choices=row=>row.item.answer_kind==='decision'?['approve','reject','defer']:row.question.choices||[];
  const writable=row=>!!row&&row.item.answer_kind!=='decision'&&(row.question.free_text===true||(row.question.free_text===undefined&&!choices(row).length));
  // 12-11 (the person: "복수선택 옵션도 가능하게", design 가): a question where several may be chosen. Each choice is
  // turned on and off (`[x]`/`[ ]`), Space the one the cursor stands on and a number its own; Enter sends those on,
  // and with none on the cursor's one as a question of one does. Only here Space turns one on and off; a note
  // starts with any other character (and while it is written Space is a blank).
  const several=row=>!!row&&row.item.answer_kind!=='decision'&&row.question.multi===true&&choices(row).length>0;
  const measure=cellWidth|| (s=>[...s].reduce((n,c)=>n+(/\p{Mark}/u.test(c)?0:c.codePointAt(0)>=0x2e80?2:1),0));
  const value=choice=>typeof choice==='object'?choice.value??choice.label:choice;
  // 11-22: the place inside the typed text is a screen value only (`local.caret[id]`, a count of characters
  // before it; absent = the end). One step is one character as the person sees it: a character with the
  // marks that join it (the unit Backspace removes and the arrows cross). The draft, the sent answer and
  // the questions API never see it.
  function caretAt(local,id){const n=[...(local.drafts[id]||'')].length,c=local.caret[id];return Number.isInteger(c)?Math.max(0,Math.min(n,c)):n;}
  // The characters as the answer row shows them: a line break stays one, a secret is bullets, any other
  // control character one blank cell. One shown character stands for each typed one, so places agree.
  const shownOf=(draft,secret)=>[...draft].map(c=>c==='\n'?'\n':secret?'•':/[\x00-\x1f\x7f-\x9f]/.test(c)?' ':c);
  // The answer's rows at a width: each `{start,end}` of characters, broken at a line break (which no row
  // shows) and where the next character no longer fits after the two-cell lead (`› ` or blank).
  function answerRows(chars,columns){
    const rows=[],limit=Math.max(3,columns-1);let start=0,width=2;
    for(let i=0;i<chars.length;i++){
      if(chars[i]==='\n'){rows.push({start,end:i});start=i+1;width=2;continue;}
      const w=measure(chars[i]);
      if(width+w>limit&&i>start){rows.push({start,end:i});start=i;width=2;}
      width+=w;
    }
    rows.push({start,end:chars.length});
    return rows;
  }
  const cells=list=>measure(list.join(''));
  // Spec rule 18: the highlighted choice, moved by ↑↓ and sent by Enter as
  // Claude's own question does. Nothing is highlighted until ↑↓, a number, a press
  // or the first Enter picks one (-1).
  function cursorOf(row){
    const local=state(row.item),id=row.question.id,count=choices(row).length;
    if(Number.isInteger(local.cursor[id]))return Math.max(-1,Math.min(count-1,local.cursor[id]));
    const picked=local.answers[id]?.[0],at=choices(row).findIndex(c=>value(c)===picked);
    return at;
  }
  // The choice a first Enter picks and ↑↓ start from: the recommended one, else the first. A decision (approve/reject/defer) has none.
  function offered(row){
    const count=choices(row).length,given=row.question.recommended,recommended=Array.isArray(given)?given[0]:given;
    if(row.item.answer_kind==='decision'||!count)return -1;
    return Number.isInteger(recommended)&&recommended>=0&&recommended<count?recommended:0;
  }
  const fresh=row=>!Number.isInteger(state(row.item).cursor[row.question.id])&&cursorOf(row)<0;
  // A choice only Enter picked (`default`) is not the person's: nothing they do themselves goes with it.
  function letGo(row){
    const local=state(row.item),id=row.question.id;
    if(local.default[id]){delete local.cursor[id];delete local.default[id];local.answers[id]=[];}
  }
  // The person chooses or writes on this question themselves.
  function engage(row){letGo(row);own.add(seatOf(row));if(again?.seat===seatOf(row))again=null;}
  // The first Enter's choice is let go when its question is left before the second.
  function takeBack(){if(again){const {row,picked}=again;again=null;if(picked)letGo(row);}}
  // Whether this Enter only stands on what the next one sends.
  function asksAgain(row){
    const here=seatOf(row),local=state(row.item),id=row.question.id,now=Date.now();
    if(!active(row)||own.has(here))return false;
    if(again?.seat===here){
      if(now-again.at<heldEnter){again.at=now;return true;}
      again=null;own.add(here);return false;
    }
    const at=cursorOf(row)>=0?cursorOf(row):offered(row),picked=!formValues(row)[id]&&at>=0;
    if(picked){local.cursor[id]=at;local.answers[id]=[value(choices(row)[at])];local.default[id]=true;local.typing[id]=false;}
    else if(!formValues(row)[id])return false;                       // a decision has no choice to stand on
    again={seat:here,row,picked,at:now};local.notice='';follow=true;return true;
  }
  // ↑↓ choose only while this question takes a choice; otherwise they scroll as before.
  function choosing(row){return !!row&&focused&&active(row)&&!state(row.item).typing[row.question.id]&&choices(row).length>0;}
  function resetParser(){clearTimeout(escapeTimer);escapeTimer=undefined;clearTimeout(heldTimer);heldTimer=undefined;held=-1;endPaste();decoder=new StringDecoder('utf8');escape='';skipTail=false;goal=null;}
  function endPaste(){clearTimeout(pasteTimer);pasteTimer=undefined;pasting=false;stalled=false;pasteCR=false;heldBreaks=0;pasteLines=false;}
  // A paste ends (its end mark, or a key pressed after it stalled): a secret pasted in several lines keeps one of the
  // line breaks it ended with (a private key needs its last one), a one-line secret none.
  function finishPaste(){
    const row=current();
    if(pasting&&heldBreaks&&pasteLines&&row&&active(row)&&writable(row)&&row.question.secret)append(row,'\n');
    endPaste();
  }
  function pasteGoesOn(){stalled=false;clearTimeout(pasteTimer);pasteTimer=setTimeout(()=>{if(pasting){stalled=true;changed();}},pasteIdle);}
  function discardRest(){discarding=true;discardTail='';armDiscard();}
  function armDiscard(){clearTimeout(discardTimer);discardTimer=setTimeout(()=>{discarding=false;discardTail='';changed();},pasteIdle);}
  function stopDiscard(){clearTimeout(discardTimer);discardTimer=undefined;discarding=false;discardTail='';}
  // The rest of a paste a pressed key ended. Only its bulk (a read of more than one key) is dropped, up to and with its
  // end mark (split across reads too); a read holding one key and a new paste are the person's and go on, and what
  // follows the end mark is given back. The dropping ends at that end mark, at a new paste, or a second after the last
  // read it dropped (only those count the second again); a read of the person's holding several keys is the bulk too.
  function swallow(data){
    if(!discarding)return data;
    const text=data.toString('latin1');
    if(text.startsWith('\x1b[200~')){stopDiscard();return data;}
    const joined=discardTail+text,end=joined.indexOf('\x1b[201~');
    if(end>=0){stopDiscard();return data.subarray(end+6-(joined.length-text.length));}
    discardTail=joined.slice(-5);
    if(oneKey(data))return data;
    armDiscard();return Buffer.alloc(0);
  }
  // A key pressed in a paste: nothing came within `keyWait` after it. It ends the paste (what is not whole of it, an
  // escape sequence not ended or a character's first bytes, is left out) and is that key; the paste's bulk that may
  // still come is dropped.
  function pressed(){
    heldTimer=undefined;const byte=held;held=-1;
    if(byte<0||!pasting||!focused)return;
    escape='';decoder=new StringDecoder('utf8');finishPaste();discardRest();
    if(byte===0x0d){const row=current();if(row&&row!==viewing)enterKey(row);}
    else{leave();if(byte===0x1b)escapedAt=Date.now();}
    changed();
  }
  // Correction 3 (11-13): a settled question (answered, expired, cancelled) is kept only while
  // the person reads its receipt in the focused editor; unfocused it is let go, so it is no
  // longer asked for as a retained reference and leaves the panel.
  // (A sent answer's line still standing, 11-16, is not let go.)
  // (`left`, 12-29: a closed window's question another window answered, or whose window is open again.)
  const settled=item=>item.answerable!==true&&phase(item)!=='sent'&&(item.left===true||['applied','expired','cancelled'].includes(item.request_state)||state(item).state==='applied');
  function release(){if(!focused)items=items.filter(item=>!settled(item));}
  function update(rows,guidance,presentation={}) {
    labels=presentation.labels||labels;styles=presentation.styles||styles;help=guidance||help;
    const previous=under();items=Array.isArray(rows)?rows.slice():[];
    for(const item of items){
      if(['submitted','received','applied','expired','cancelled'].includes(item.request_state)){
        const local=state(item);if(local.state!=='applied')local.state=item.request_state;if(item.request_state==='applied')local.notice='';
        // An answer seen on its way (sent here, or from another place) keeps its line from then.
        if(item.request_state==='submitted'&&!local.sentAt)local.sentAt=Date.now();
      }else if(item.request_state==='unknown'&&state(item).state==='submitted'&&!state(item).sending){
        // The delivery could not be confirmed: the question returns with its existing word.
        state(item).state='unknown';
      }
    }
    items=items.filter(item=>phase(item)!=='done');
    release();
    const listed=flat();
    const found=previous?listed.findIndex(row=>key(row.item)===key(previous.item)&&row.question.id===previous.question.id):-1;
    const firstOpen=listed.findIndex(row=>row.item.answerable===true&&!state(row.item).state);
    if(!focused&&previous&&state(previous.item).state&&firstOpen>=0){index=firstOpen;frozen=undefined;stale=false;scroll=0;follow=true;}
    else if(found>=0){index=found;frozen=undefined;stale=false;}
    else if(previous&&focused&&!state(previous.item).state&&(state(previous.item).drafts[previous.question.id]||Object.keys(state(previous.item).answers).length||Object.keys(state(previous.item).cursor).length)){
      frozen=previous;stale=true;state(previous.item).notice=text('changed','question changed · Tab next');
    }else{
      frozen=undefined;stale=false;index=Math.min(index,Math.max(0,listed.length-1));
      if(!viewing){scroll=0;follow=true;}
      // The question being read left with nothing typed to it and another stands in its place:
      // say so once, and Enter alone never answers the new one. An empty list in between keeps
      // only the seat (id@revision + question id, never its words): a different question
      // standing there after the gap is guarded the same way, the same one coming back is not.
      if(previous&&focused&&listed.length&&!state(previous.item).sending){
        state(listed[index].item).notice=text('changed','question changed · Tab next');changeArmed=true;gapArmed=false;
      }else if(listed.length&&gapSeat!==null){
        // Across a gap the word is derived while the guard holds (see layout), never
        // stored on the item, so closing or engaging leaves nothing behind (12-16 R3).
        if(seatOf(listed[index])!==gapSeat){changeArmed=true;gapArmed=true;}
        gapSeat=null;
      }
      if(!listed.length&&previous&&focused&&!state(previous.item).sending)gapSeat=seatOf(previous);
    }
    if(again&&again.seat!==seatOf(under()))takeBack();
    prune(listed);
    changed();
  }
  function prune(listed){
    const active=new Set(listed.map(row=>key(row.item)));if(frozen)active.add(key(frozen.item));if(viewing)active.add(key(viewing.item));
    for(const item of items)if(phase(item)==='sent')active.add(key(item));
    // Bounded volatile history, never a new question/answer store.
    for(const old of entries.keys())if(!active.has(old)&&entries.size>8)entries.delete(old);
  }
  // Ctrl+] opens on a question the person can answer now (11-14): when the one shown is not
  // (a receipt, a changed one), the first answerable one comes up instead.
  // 11-28: a press on one row of the panel's question box opens on that row's question (`open`, its `id@revision`):
  // a wait's own, else a sent answer's to read; any other press (`open` empty) as before.
  function enter(open='',how=''){
    opened={how,at:Date.now()};takeBack();own.clear();
    focused=true;scroll=0;follow=true;answeredAt=0;escapedAt=0;viewing=null;
    const sent=open&&items.find(item=>key(item)===open&&phase(item)==='sent');
    if(sent){
      const local=state(sent),status=local.sending?'submitted':local.state||sent.request_state;
      viewing={item:sent,question:(sent.questions||[])[0]||{},status,line:sentLine(sent)};
      changed();return;
    }
    changeArmed=false;
    const at=open?flat().findIndex(r=>key(r.item)===open):-1;
    if(at>=0){index=at;frozen=undefined;stale=false;}
    const row=current();
    if(!frozen&&(!row||!active(row))){const open=flat().findIndex(r=>active(r));if(open>=0)index=open;}
    changed();
  }
  function forgetPlaces(){for(const entry of entries.values())entry.caret={};}
  function leave(){takeBack();forgetPlaces();clearFullNotice(under());viewing=null;focused=false;escapedAt=0;changeArmed=false;gapSeat=null;resetParser();scroll=0;follow=true;release();index=Math.min(index,Math.max(0,flat().length-1));changed();}
  const seatOf=row=>row?key(row.item)+'\0'+row.question.id:null;
  function move(delta){
    if(viewing)return;
    takeBack();
    const count=flat().length;index=(index+delta+count+1)%(count+1);
    moves++;changeArmed=false;forgetPlaces();seat=seatOf(flat()[index]);
    frozen=undefined;stale=false;scroll=0;follow=true;resetParser();changed();
  }
  function terminalState(row){return row.item.request_state||state(row.item).state||'open';}
  // The backend's word for a wait not answerable here (spec E9 rule 54); without one, the
  // session's own window below, where an answer always goes.
  function unanswerable(row){return row.item.answerable===true?'':row.item.answer_state||'answer_below';}
  function active(row){return row!==viewing&&!stale&&row.item.answerable===true&&(!state(row.item).state||state(row.item).state==='open');}
  function waitingForReceipt(){
    const row=current();
    return focused&&!!row&&!busy&&!stale&&['submitted','received','applied'].includes(state(row.item).state);
  }
  // `instead` (12-11): a question's value sent in place of none picked, never kept as picked (`{id: value}`).
  function formValues(row,instead={}){
    const local=state(row.item),result={};
    for(const question of row.item.questions||[]){
      const id=question.id;
      const selected=(local.answers[id]||[]).length||!(id in instead)?local.answers[id]||[]:[instead[id]],draft=local.drafts[id]||'';
      const values=[...selected,...(writable({item:row.item,question})&&draft.trim()?[draft]:[])];
      if(values.length)result[id]=values;
    }
    return result;
  }
  function complete(row,values){return row.item.answer_kind==='decision'?!!values[row.question.id]:(row.item.questions||[]).every(q=>values[q.id]);}
  function references(){return items.map(item=>({id:item.id,revision:item.revision,...(item.asker?{asker:item.asker}:{})}));}
  // 11-27 (design 가; reviews of #1908): laid out as the same question without words, the rows the popup could still
  // grow by take the words under the names shown: the highlighted choice's first, then from the top, a cut one ending `…`.
  let pendingWords=null;
  function preview(args){pendingWords=null;const rows=layout(args),given=pendingWords;pendingWords=null;return given?withWords(rows,given):rows;}
  function withWords(rows,{options,full,limit,columns}){
    let room=limit-rows.length;
    if(room<=0)return rows;
    const groups=[];
    options.forEach((parts,i)=>{
      if(/^\d+\s+$/.test(String(parts[0]?.text??'')))groups.push({names:[],words:[]});
      if(groups.length)groups.at(-1)[full[i].some(part=>part.role==='choice-detail')?'words':'names'].push(full[i]);
    });
    const shown=groups.filter(group=>group.words.length&&rows.includes(group.names.at(-1)));
    const lit=shown.find(group=>group.names.some(parts=>parts[0]?.text==='▶')),take=new Map();
    for(const group of [...(lit?[lit]:[]),...shown.filter(group=>group!==lit)]){
      const n=Math.min(group.words.length,room);if(!n)break;take.set(group,n);room-=n;
    }
    return rows.flatMap(parts=>{
      const group=shown.find(one=>one.names.at(-1)===parts),n=group?take.get(group)||0:0;
      if(!n)return [parts];
      const said=group.words.slice(0,n);
      if(n<group.words.length){
        const cut=said[n-1].map(part=>({...part})),width=()=>cut.reduce((sum,part)=>sum+measure(String(part.text)),0);
        let end=cut.length-1;
        while(width()+1>columns&&end>=0){const chars=[...String(cut[end].text)];chars.pop();cut[end].text=chars.join('');if(!chars.length)end--;}
        cut[Math.max(0,end)].text=String(cut[Math.max(0,end)].text)+'…';said[n-1]=cut;
      }
      return [parts,...said];
    });
  }
  function layout({budget=10,columns=100}={}) {
    // Every key line is packed by the popup's one rule: broken between its ` · ` pieces, the closing key last.
    const keys=(pieces,rows)=>keyRows(pieces.flatMap(piece=>String(piece).split(' · ')),columns,{rows,cellWidth}).map(line=>[span(line)]);
    const row=current();if(!row)return focused?keys([help||text('navigate','Tab next · Esc/Ctrl+] back')],Math.max(1,budget)):[];
    const local=state(row.item),id=row.question.id,view=row.question.display;
    const status=row===viewing?viewing.status:local.sending?'submitted':local.state||row.item.request_state||(row.item.answerable===true?'open':unanswerable(row));
    let head=view?.head||[span('◑ '+(index+1)+'/'+flat().length+' · '+text(status,status),'g_blocked')];
    if(view){head=head.map((part,i)=>i===3?span(text(status,status),status==='applied'?'lvl_g':status==='open'?'g_blocked':'dim'):part);}
    // 11-27 (the eight marks): the question this popup is on leads with `▶`, the place every list marks.
    if(focused)head=[span('▶ ','g_blocked'),...head];
    const body=view?.body||[[span(row.question.question||'?','loc_repo')]];
    // Spec E9 rule 54: a wait not answerable here shows the backend's whole words for its
    // reason (never the machine reason); a send state of its own shows nothing more.
    const options=status!=='open'?(status===unanswerable(row)&&view?.options?view.options:[]):view?.options||(choices(row).length?choices(row).map((c,i)=>[span(`${i+1}  `,'g_blocked'),span(typeof c==='object'?c.label||c.value:c,'loc_repo')]):[[span(text('text','type answer'))]]);
    const selected=choosing(row)||focused&&writable(row)&&cursorOf(row)>=0;
    const on=several(row)?new Set((local.answers[id]||[]).map(v=>choices(row).findIndex(c=>value(c)===v))):null;
    const full=status==='open'&&choices(row).length?highlight(options,selected?cursorOf(row):-1,!!selected,writable(row),on):options;
    const marked=full.filter(parts=>!parts.some(part=>part.role==='choice-detail'));
    if(marked.length<full.length)pendingWords={options,full,limit:Math.max(2,budget),columns};
    // 11-17 (the person: "질문이랑 선지가 잘 구분되게" / "구분선 위에 여백도 하나 두고"): a question with choices
    // ends its words with one empty row and a thin line (the frame's own color, dim where the frame is bright)
    // before its choices; a question answered in words has neither. Short of rows the empty row goes first.
    // 12-29: a closed window's question says there, between its words and the choices, who asked and which window takes the answer.
    const note=status==='open'&&view?.note||[],line=[{text:'─'.repeat(Math.max(0,columns)),popupLine:true,dim:true}];
    const split=status==='open'&&choices(row).length?[[],line,...note,...(note.length?[[]]:[])]:note.length?[[],...note]:[];
    let gap=split;
    const lines=()=>[...body,...gap,...marked,...(view?.source||[])];
    let content=lines();
    const tail=[];let keyLines=[];
    // The answer's summary row reads what Enter sends or sent: the picked choice and the written words (12-02).
    const picked=formValues(row)[id];
    if(row===viewing)tail.push(viewing.line);
    else if(status==='open'&&writable(row)){
      const shownChars=shownOf(local.drafts[id]||'',row.question.secret),rows=answerRows(shownChars,columns);
      answerColumns=columns;
      const live=focused&&!!local.typing[id],at=caretAt(local,id),home=rowOf(rows,at);
      // 11-26: the answer grows a row per line (and per wrap) while the question's first words, its choices
      // and the key line stay in sight; taller than that, the rows shown follow the place (one unbroken
      // stretch; only the answer's first row leads with `› `, so a missing one says the start is above).
      const words=body.length+(view?.source||[]).length;
      const room=Math.max(1,Math.max(2,budget)-1-Math.min(words,2)-(words>2?1:0)-(choices(row).length?marked.length+2:0)-(note.length?note.length+1:0)-1-((local.notice||(changeArmed&&gapArmed)||again?.seat===seatOf(row))?1:0));
      const size=Math.min(rows.length,room),here=seatOf(row);
      if(answerSeat!==here){answerSeat=here;answerTop=0;}
      if(!live)answerTop=0;else if(home<answerTop)answerTop=home;else if(home>=answerTop+size)answerTop=home-size+1;
      answerTop=Math.max(0,Math.min(answerTop,rows.length-size));
      for(let i=answerTop;i<answerTop+size;i++){
        const one=rows[i],lead=i===0?'› ':'  ';
        const mark={...span(lead+shownChars.slice(one.start,one.end).join(''),'loc_repo'),answerRow:true};
        if(!live||i!==home){tail.push(chosenRow([mark],live));continue;}
        const front=lead+shownChars.slice(one.start,at).join(''),rest=shownChars.slice(at,one.end).join('');
        tail.push(chosenRow([{...mark,text:front,caret:true},...(rest?[{...span(rest,'loc_repo'),answerRow:true}]:[])],true));
      }
    }else if(picked&&!choosing(row)){
      const selected=picked.map(v=>{if(row.question.secret)return '•'.repeat([...String(v)].length);const n=choices(row).findIndex(c=>value(c)===v);return (n>=0?String(n+1)+' · ':'')+v;});
      tail.push(chosenRow([span('▶ '+selected.join(', ').replace(/\s+/g,' '),'loc_repo')],active(row)));
    }
    const shownNotice=local.notice||(changeArmed&&gapArmed?text('changed','question changed · Tab next'):again?.seat===seatOf(row)?text('enter_again','Enter once more: send'):'');
    const notice=row!==viewing&&shownNotice?[span(shownNotice===ANSWER_FULL?text('full','answer is full · 4,096 bytes'):shownNotice,stale?'lvl_r':'lvl_y')]:null;
    if(notice)tail.push(notice);
    if(focused){
      const ready=complete(row,formValues(row));
      const count=(local.answers[id]||[]).length;
      const toggles=!several(row)?'':count?String(text('multi_choose_on','Space/1-9 toggle · Enter send {count} · ↑↓ move · type a note')).replace('{count}',count)
        :text('multi_choose','Space/1-9 toggle · Enter send · ↑↓ move · type a note');
      const instruction=active(row)?(choosing(row)?toggles||text('choose','↑↓ choose · Enter send'):ready?text('send','Enter send'):text('text','type answer')):text(status,status);
      const editing=active(row)&&writable(row);
      // What an Enter does here now, where the key row says it sends.
      const sends=text('send','Enter send'),enters=!active(row)||own.has(seatOf(row))||again?.seat===seatOf(row)?sends
        :formValues(row)[id]||cursorOf(row)>=0?text('enter_twice','Enter twice: send'):offered(row)<0?sends
        :row.question.recommended===undefined||row.question.recommended===null?text('enter_first','Enter pick the first'):text('enter_pick','Enter pick the recommended');
      const navigate=text(editing?'navigate_write':'navigate','Tab next · Esc/Ctrl+] back');
      const close=String(navigate).split(' · ').at(-1);
      let writeHint=toggles||text('choose_write','↑↓ choose · type to write · Enter send');
      if(local.typing[id]){
        if(row.question.secret)writeHint=choices(row).length
          ?text('secret_writing_choices','Enter send · ↑ choices'):text('send','Enter send');
        else if(choices(row).length)writeHint=text('writing_choices','Enter send · \\⏎ newline · ↑ choices');
        else writeHint=text('writing','Enter send · \\⏎ newline');
      }
      // 11-26 (review 1861): a paste stalled: what comes is still its text; the way out is a key pressed, Enter
      // (sends what came) or the closing key, named on the same row. PR 1871: while it still comes in, its Enter and
      // Esc are its own bytes, so the row says it is under way and that Enter sends once it stops (a frame late too).
      const pieces=row===viewing?[close]:pasting&&stalled?[text('paste_stalled','paste stalled'),text('send','Enter send'),close]
        :pasting?[text('pasting','pasting · Enter sends once it stops')]
        :[...(active(row)?[String(writable(row)?writeHint:instruction).replace(sends,enters)]:[]),navigate];
      // 12-11: choosing where several may be chosen, its keys (Space and the numbers, Enter, a note) take up to two rows.
      keyLines=keys(pieces,toggles&&row!==viewing&&!local.typing[id]?2:editing?1:Math.max(1,Math.max(2,budget)-2));
      tail.push(...keyLines);
    }else if(status==='open'){keyLines=[[span('Ctrl+] · '+text('open','answer needed'))]];tail.push(...keyLines);}
    const limit=Math.max(2,budget),tailLimit=Math.min(tail.length,Math.max(1,limit-2));
    let footer=tail.slice(-tailLimit);
    const edit=tail.find(line=>line.some(part=>part.caret))||tail.findLast(line=>line.some(part=>part.answerRow));
    // At small heights notices and key hints yield before the live input cell.
    if(edit&&!footer.includes(edit)){
      // The rows that stay are one unbroken stretch of the answer holding the place, then the end of the tail
      // (notice, key hints) as far as it fits: the answer's rows are never shown with some left out between.
      const last=tail.findLastIndex(line=>line.some(part=>part.answerRow)),ends=tail.slice(last+1);
      let keep=tailLimit>1?ends.slice(-(tailLimit-1)):[];
      if(keep.length===1&&local.notice===ANSWER_FULL)keep=[notice];
      const size=tailLimit-keep.length,from=Math.max(0,Math.min(tail.indexOf(edit),last+1-size));
      footer=[...tail.slice(from,from+size),...keep];
    }
    const space=Math.max(0,limit-1-footer.length);
    if(edit&&!space)return [head,...footer].slice(0,limit);
    // The reading hint names the keys that page the body.
    const readingDown=row!==viewing&&focused&&local.typing[id]&&choices(row).length>0;
    const readingWords=()=>choosing(row)?text('more_choose','more · PgUp/PgDn to read'):
      readingDown?text('more_down','more · ↓ to read'):
      !focused&&active(row)&&choices(row).length?text('more_page','more · focus and PgUp/PgDn to read'):
      text('more','more · focus and ↑↓ to read');
    // 11-22 (the person: "선지가 선택이 안되고 그냥 글에 있는 경우도 있다는거야. 그게 거슬린다"): a question with
    // choices always shows its choice rows (and its answer row), focused or not. Only the question's words page
    // (`+N · more …`, PgUp/PgDn, the wheel). Short of rows it gives up, in this order: the key hints, the empty
    // row, then the thin line, then the words down to one row and the `more` line, and last the choices
    // themselves, which then slide to keep the highlighted one in sight with a line saying there are more.
    if(status==='open'&&choices(row).length>0){
      const words=[...body,...(view?.source||[])],lessKeys=footer.filter(line=>!keyLines.includes(line));
      if(edit&&!lessKeys.includes(edit))lessKeys.splice(0,lessKeys.length,edit);
      const configs=[[gap,footer],[gap,lessKeys],[gap.slice(1),lessKeys],...(note.length?[[note,lessKeys]]:[]),[[],lessKeys]];
      const fit=configs.find(([g,f])=>limit-1-f.length-g.length-marked.length>=Math.min(words.length,2));
      if(fit){
        const [g,f]=fit,room=limit-1-f.length-g.length-marked.length;
        if(words.length<=room){scroll=0;return [head,...words,...g,...marked,...f].slice(0,limit);}
        const page=room-1;
        scroll=Math.max(0,Math.min(scroll,words.length-page));
        const more=[span(`+${words.length-page} · ${readingWords()} ${scroll+1}/${words.length}`)];
        return [head,...words.slice(scroll,scroll+page),more,...g,...marked,...f].slice(0,limit);
      }
      // Not even a row of words, its `more` line and the choices fit: the words keep one row and the `more` line
      // (PgUp/PgDn read them on), and the choices slide in what is left, the highlighted one in sight with a line
      // saying there are more. Tighter still the words keep one row with the head saying they page, and last
      // (one row left, or a limit of 2) the choices alone; with no row of words shown the head promises none.
      const f=lessKeys,room=limit-1-f.length;
      if(room<=0)return [head,...f].slice(0,limit);
      const wordRows=Math.min(words.length,room>=3?2:1),left=room-wordRows;
      const showWords=wordRows>0&&left>=1,spare=showWords?left:room,page=wordRows===2&&words.length>2?1:wordRows;
      let top=[];
      if(showWords){
        scroll=Math.max(0,Math.min(scroll,words.length-page));
        top=words.slice(scroll,scroll+page);
        if(wordRows===2&&page===1)top.push([span(`+${words.length-page} · ${readingWords()} ${scroll+1}/${words.length}`)]);
        else if(words.length>page)head=[...head,span(` +${words.length-page} ${choosing(row)?'PgUp/PgDn':readingDown?'↓':'↑↓'}`)];
      }else scroll=0;
      if(marked.length<=spare)return [head,...top,...marked,...f].slice(0,limit);
      const size=spare>=2?spare-1:spare,lit=Math.max(0,marked.findIndex(parts=>parts[0]?.text==='▶'));
      const from=Math.max(0,Math.min(marked.length-size,lit-Math.floor(size/2)));
      return [head,...top,...marked.slice(from,from+size),...(spare>=2?[[span(`+${marked.length-size} · ${text('more_choices','more choices · ↑↓')}`)]]:[]),...f].slice(0,limit);
    }
    if(content.length>space&&gap.length>1&&!note.length){gap=gap.slice(1);content=lines();}
    if(content.length<=space){scroll=0;return [head,...content,...footer].slice(0,limit);}
    const page=Math.max(1,space-1);
    // The highlighted choice comes onto the page when it changes (↑↓, a number);
    // PgUp/PgDn then read the body from its first row to its last, and the page
    // stays where the reading left it until the choice changes again.
    const mark=choosing(row)?marked.findIndex(parts=>parts[0]?.text==='▶'):-1;
    const lit=mark>=0?body.length+gap.length+mark:-1;
    if(follow&&lit>=0){if(lit<scroll)scroll=lit;else if(lit>=scroll+page)scroll=lit-page+1;}
    scroll=Math.max(0,Math.min(scroll,Math.max(0,content.length-page)));
    // While ↑↓ choose, the body pages with PgUp/PgDn: the hint names the keys that read it.
    // A question with choices reads with PgUp/PgDn once focused (↑↓ choose): the hint names
    // those keys before focus too (11-14), as it does while choosing.
    const reading=readingWords();
    const more=[span(`+${Math.max(0,content.length-page)} · ${reading} ${scroll+1}/${content.length}`)];
    if(space<=1)head=[...head,span(` +${content.length-page} ${choosing(row)?'PgUp/PgDn':readingDown?'↓':'↑↓'}`)];
    return [head,...content.slice(scroll,scroll+page),...(space>1?[more]:[]),...footer].slice(0,limit);
  }
  // The option rows of one choice start with its number (`2 `); its wrapped rows
  // with spaces. Spec E9 rule 53: every option row leads with a two-cell column for the
  // mark (blank, so focusing shifts nothing). While ↑↓ choose, the chosen choice's first row
  // carries `▶` (11-27; `▸` before) in this session's harness color, bold, and every row of it (each row of a
  // wrapped one) has its words bold in the bright body color; every other choice reads dim
  // grey. Without color the mark and the weight alone tell them apart. 11-15 ("질문 선지 선택 효과를
  // 틴트로 해 명확하게"): every row of the chosen one is marked `tint`, so the popup lays the chosen ground
  // across it (one ground, no other inside it); the answer being typed, and an answer picked, are
  // marked alike while this question is answered here.
  const chosenRow=(parts,on=true)=>on?parts.map(part=>({...part,tint:true})):parts;
  // 11-17: the number is the question's rose and bold on every row (the mark `◑`'s own color; where there is no
  // color, its weight tells it from the words), two cells before the words.
  // 11-27 (design 가): a choice's words under its name (`choice-detail`) read dim on every row, the chosen
  // choice's too (the popup draws them in its floor gray, on the chosen ground there); and a press on any
  // row of a choice, its words' rows too, picks that choice.
  // 12-11: a question where several may be chosen (`on`: the indexes turned on) has a box after the mark column on
  // each choice's first row, `[x]` on and `[ ]` off (the rows under it keep its four cells blank); a press on it
  // turns that choice on or off as a press on its row does.
  function highlight(options,at,choosing,canPick,on=null){
    let n=-1;
    const quiet=part=>part.role==='choice-detail'||part.role==='choice-recommendation';
    const bold=part=>({...part,bold:true});
    const dim=part=>quiet(part)?part:part.role==='question-markdown'?{...part,dim:true}:
      {...part,...(styles.dim||{dim:true}),bold:false};
    const light=part=>quiet(part)?part:part.role==='question-markdown'?{...part,bold:true,dim:false}:
      {...part,...(styles.loc_repo||{}),bold:true,dim:false};
    return options.map(parts=>{
      const lead=String(parts[0]?.text??''),number=/^(\d+)\s+$/.exec(lead);
      if(number)n=Number(number[1])-1;else if(lead.trim())n=-1;
      const [head,...rest]=number?[bold(parts[0]),...parts.slice(1)]:[null,...parts];
      const pick=canPick&&n>=0?{choiceIndex:n}:{};
      const first=head?[{...head,...pick}]:[],gap={...span('  ',''),...pick};
      const box=!on?[]:[{...(number?on.has(n)?{...span('[x] ','harness'),bold:true}:span('[ ] ','dim'):span('    ','')),role:'choice-box',...pick}];
      if(!choosing||at<0)return [gap,...box,...first,...rest];
      if(n!==at)return [gap,...box,...first,...rest.map(dim)];
      const words=rest.map(light);
      return chosenRow(number?[{...span('▶','harness'),bold:true,role:'choice-mark',...pick},span(' ',''),...box,...first,...words]:[gap,...box,...words]);
    });
  }
  // Use the answer record's `sent` first when another place's claim won (review 1633, follow-up 3).
  // The record already hides secrets. The fallback uses this window's values, with secrets masked as `•••`.
  function sentLine(item){
    const label=(question,v)=>{
      const listed=item.answer_kind==='decision'?[]:question.choices||[];
      const choice=listed.find(c=>value(c)===v);
      return choice===undefined?undefined:String(typeof choice==='object'?choice.label||choice.value:v);
    };
    const headOf=(question)=>{
      const text=String(question&&question.question||'').replace(/\s+/g,' ').trim();
      return !text?'':text.length>10?text.slice(0,10).trimEnd()+'…':text;
    };
    const pair=(answer,question)=>{
      const head=headOf(question);
      return head?`${answer} (${head})`:answer;
    };
    const local=state(item),shown=[];
    if(Array.isArray(item.sent)&&item.sent.length){
      // The head names the question, so it is written once per question: a
      // question's values are joined first, then paired with its head.
      const groups=[];
      for(const v of item.sent.map(String)){
        const question=(item.questions||[]).filter(q=>!q.secret).find(q=>label(q,v)!==undefined);
        const named=question?label(question,v):undefined;
        const text=question&&named!==undefined?named:v;
        const group=groups.find(g=>g.question===question);
        if(group)group.values.push(text);else groups.push({question,values:[text]});
      }
      for(const {question,values} of groups)
        shown.push(question?pair(values.join(', '),question):values.join(', '));
    }else for(const question of item.questions||[]){
      const values=local.answers[question.id]||[];
      if(question.secret){for(const _v of values)shown.push('•••');continue;}
      if(values.length)
        shown.push(pair(values.map(v=>label(question,v)??String(v)).join(', '),question));
    }
    const said=shown.join(', ').replace(/\s+/g,' ').trim();
    // This window's own reading keeps it from taking the answer: say so, in the words its messages carry.
    const why=text('hold_'+hold().replace(/-/g,'_'),'');
    return [span(text('sent','✓ answer sent'),'lvl_g'),...(said?[span(' · '),span(said,'loc_repo')]:[]),
      ...(why?[span(' · '),span(why,'dim')]:[])];
  }
  // The panel's sent lines, each carrying its question (`open`: a press on it opens that question to read).
  function sentLines(){return items.filter(item=>phase(item)==='sent').map(item=>Object.assign(sentLine(item),{open:key(item)}));}
  async function submit(instead={}){
    const row=current();if(!row)return;
    const local=state(row.item),id=row.question.id;
    if(busy){local.notice=text('busy','action pending · wait for receipt');changed();return;}
    if(!active(row)){const word=terminalState(row)==='open'?unanswerable(row):terminalState(row);
      local.notice=stale?text('changed','question changed · Tab next'):text(word,word);changed();return;}
    const values=formValues(row,instead);
    if(writable(row)&&!values[id]){local.notice=text('empty','empty answer');changed();return;}
    if(!complete(row,values)){local.notice=text('complete','answer every field · Tab next');changed();return;}
    // `picked`: the person chose or wrote every part themselves; none is the choice only Enter picked.
    const picked=!(row.item.questions||[]).some(q=>local.default[q.id]);
    busy=true;local.sending=true;local.notice='';changed();
    let sent=false;const started=moves;
    try{
      const result=await answer({question_id:row.item.id,revision:row.item.revision,...(opened.how?{via:{opened:opened.how,picked,after_ms:Date.now()-opened.at}}:{}),...(row.item.answer_kind==='decision'?{decision:values[id][0]}:{answers:values})});
      if(['submitted','received','applied'].includes(result.state)){local.answers=values;local.drafts={};local.typing={};local.caret={};local.state=result.state;sent=true;local.sentAt=Date.now();}
      else{local.state=null;local.notice=result.reason==='action-pending'?text('action_pending','not sent · another action is running · Enter again'):result.reason==='question-changed'?text('changed','question changed · Tab next'):result.reason||text('unknown','unknown · check receipt');}
    }catch{local.state='unknown';local.notice=text('unknown','unknown · check receipt');}
    finally{
      busy=false;local.sending=false;
      // Rule 5: the answered question folds and the person is back at the native input; the
      // next question to answer is the panel's first one (Ctrl+] opens on it), so a second
      // Enter never answers it unseen. Had the person moved to another question while this
      // one was sent, they stay there. A refused answer stays in sight with its word.
      const at=sent&&moves!==started&&seat?flat().findIndex(r=>seatOf(r)===seat):-1;
      if(sent&&at<0&&focused){index=Math.max(0,flat().findIndex(r=>active(r)));answeredAt=Date.now();leave();return;}
      if(at>=0)index=at;
      else if(!sent&&moves===started){const back=flat().findIndex(r=>seatOf(r)===seatOf(row));if(back>=0)index=back;}
      changed();
    }
  }
  function pick(row,at,toggle=false){
    const local=state(row.item),id=row.question.id,choice=choices(row)[at];
    if(!active(row)||choice===undefined)return;
    changeArmed=false;engage(row); // an explicit pick engages the new question (12-16)
    // 12-11: several may be chosen: this one turns on or off (a press, its number, Space on it), the others stay.
    // The last one turned off leaves no choice marked, as a number repeated in a question of one does (cursor -1).
    if(several(row)){const on=new Set(local.answers[id]||[]),v=value(choice);if(on.has(v))on.delete(v);else on.add(v);
      local.answers[id]=choices(row).map(value).filter(x=>on.has(x));local.cursor[id]=local.answers[id].length?at:-1;}
    else if(toggle&&writable(row)&&local.cursor[id]===at&&local.answers[id]?.length){local.answers[id]=[];local.cursor[id]=-1;}
    else{local.answers[id]=[value(choice)];local.cursor[id]=at;delete local.carried[id];}
    local.typing[id]=false;delete local.caret[id];local.notice='';follow=true;
  }
  function clearFullNotice(row){
    if(row&&row!==viewing&&state(row.item).notice===ANSWER_FULL)state(row.item).notice='';
  }
  // A cursor without an answer is the default, not a choice the person made; it leaves the choices when the answer
  // row is entered (the first accepted character, paste too, a click on the row, ↓ past the last choice), and so
  // does a mark the arrows carried past the last choice (`drop`, 12-02): writing never shows or sends a choice the
  // person did not pick. A choice picked by its number or a click, or one an arrow stood on as writing began, stays.
  // 12-11: in a question where several may be chosen the cursor leaves the choices for the note and those turned on stay.
  function enterRow(local,id,drop=false,toggles=false){
    if(toggles)local.cursor[id]=-1;
    else if(drop||!Number.isInteger(local.cursor[id])||local.cursor[id]<0){local.cursor[id]=-1;local.answers[id]=[];}
    local.typing[id]=true;
  }
  function append(row,c){
    const local=state(row.item),id=row.question.id,chars=[...(local.drafts[id]||'')],at=caretAt(local,id);
    const joined=chars.slice(0,at).join('')+c+chars.slice(at).join('');
    if(Buffer.byteLength(joined)>4096){local.notice=ANSWER_FULL;return;}
    engage(row);enterRow(local,id,false,several(row));local.drafts[id]=joined;local.caret[id]=at+[...c].length;
    changeArmed=false; // only text that actually landed disarms (12-16: a full answer does not)
    if(local.notice===text('changed','question changed · Tab next'))local.notice='';
  }
  // The place moves and deletes only in a row being typed to that has text (11-22).
  function placing(row){return !!row&&active(row)&&writable(row)&&!!state(row.item).typing[row.question.id]&&!!state(row.item).drafts[row.question.id];}
  // Home/End (Ctrl+A/E) go to the ends of the line holding the place, Ctrl+Home/End to the ends of the text.
  function place(row,to){
    const local=state(row.item),id=row.question.id,chars=[...local.drafts[id]],at=caretAt(local,id);
    local.caret[id]=moved(chars,at,to);
  }
  function cut(row,from,to){
    const local=state(row.item),id=row.question.id,chars=[...local.drafts[id]];
    if(to<=from)return;
    engage(row);chars.splice(from,to-from);local.drafts[id]=chars.join('');local.caret[id]=from;
  }
  function removeAt(row){
    const local=state(row.item),id=row.question.id,chars=[...local.drafts[id]],at=caretAt(local,id);
    if(at<chars.length)cut(row,at,after(chars,at));
  }
  // Ctrl+W / Alt+Backspace the word before the place, Alt+D / Ctrl+Delete the one after it; Ctrl+U the line
  // before it, Ctrl+K the line after it.
  function cutWord(row,dir){
    const local=state(row.item),chars=[...local.drafts[row.question.id]],at=caretAt(local,row.question.id);
    if(dir<0)cut(row,wordLeft(chars,at),at);else cut(row,at,wordRight(chars,at));
  }
  function cutLine(row,dir){
    const local=state(row.item),chars=[...local.drafts[row.question.id]],at=caretAt(local,row.question.id);
    if(dir<0)cut(row,lineStart(chars,at),at);else cut(row,at,lineEnd(chars,at));
  }
  // 11-26: a line break goes in a written answer that is no secret; in a secret every line-break key is Enter,
  // as Ctrl+J was before (a line break in a password is a slip). `\` then Enter follows the same rule.
  function breaks(row){return !!row&&active(row)&&writable(row)&&!row.question.secret;}
  function newline(row){if(breaks(row))append(row,'\n');else if(row&&active(row)&&writable(row))enterKey(row);}
  function enterKey(row){
    const local=state(row.item),id=row.question.id;
    if(changeArmed){
      // Stay armed until the person engages the new question (a move, a pick,
      // an arrow choice, or text that landed): a repeated Enter only keeps the
      // same word up, so it can never send the untouched default (12-16). A
      // gap-armed guard derives its word in layout instead of storing it here.
      if(!gapArmed)local.notice=text('changed','question changed · Tab next');changed();return;
    }
    // `\` then Enter (the native input's own way): the `\` before the place becomes a line break.
    if(breaks(row)&&local.typing[id]){
      const chars=[...(local.drafts[id]||'')],at=caretAt(local,id);
      if(at>0&&chars[at-1]==='\\'){engage(row);chars[at-1]='\n';local.drafts[id]=chars.join('');local.caret[id]=at;return;}
    }
    if(asksAgain(row)){changed();return;}
    // 12-11: several may be chosen: Enter sends those turned on; with none on and nothing written, the cursor's one as
    // below, sent only (a refused answer leaves what is on as it was; with no choice marked nothing is sent, as below).
    if(active(row)&&several(row)){
      const instead=!formValues(row)[id]&&cursorOf(row)>=0?{[id]:value(choices(row)[cursorOf(row)])}:{};
      local.notice='';
      if(!complete(row,formValues(row,instead))&&(row.item.questions||[]).length>1){move(1);return;}
      submit(instead);return;
    }
    // Enter sends the highlighted choice, the same value its number key picks.
    else if(active(row)&&cursorOf(row)>=0){
      local.answers[id]=[value(choices(row)[cursorOf(row)])];local.notice='';
      if(!complete(row,formValues(row))&&(row.item.questions||[]).length>1){move(1);return;}
    }
    submit();
  }
  // ↑↓ inside a written answer of several rows: the place goes to the row above or below, at the cell column
  // it stood in (held while ↑↓ repeat). False on the first or last row, where ↑↓ keep their meaning.
  function vertical(row,dir){
    const local=state(row.item),id=row.question.id,chars=shownOf(local.drafts[id]||'',row.question.secret),at=caretAt(local,id);
    const next=edit.vertical(chars,answerRows(chars,answerColumns),at,dir,goal,cells);
    if(!next)return false;
    goal=next.goal;local.caret[id]=next.at;return true;
  }
  function character(c){
    const row=current();
    goal=null;
    if(pasting){
      // 11-26: a pasted text goes in whole: its line breaks (CR, LF or CR LF, as terminals paste them) are
      // line breaks, never Enter, and a tab stays; any other control character is left out (the delivery
      // to the session refuses them).
      if(row&&active(row)&&writable(row)){
        if(c==='\n'&&pasteCR){pasteCR=false;return;}
        pasteCR=c==='\r';
        if(c==='\r'||c==='\n'){if(row.question.secret)heldBreaks++;else append(row,'\n');}
        else if(c==='\t'||!/[\x00-\x1f\x7f-\x9f]/.test(c)){
          // A secret's line breaks between its characters stay; the ones it ends with wait for its end (`finishPaste`).
          if(heldBreaks){const held=heldBreaks;heldBreaks=0;pasteLines=true;append(row,'\n'.repeat(held));}
          append(row,c);
        }
      }
      return;
    }
    if(c==='\x1d'||c==='\x1b'){leave();return;}
    if(viewing)return;
    clearFullNotice(row);
    if(c==='\t'){move(1);return;}
    // Ctrl+J (LF) puts a line break in a written answer; on a question answered only by a choice, and in a
    // secret, it is Enter, as before.
    if(c==='\n'&&breaks(row)){newline(row);return;}
    if(c==='\r'||c==='\n'){if(row)enterKey(row);return;}
    if(!row){if('rwfp'.includes(c))action(c);return;}
    if(!active(row))return;
    const local=state(row.item),id=row.question.id;
    if(c==='\x01'||c==='\x05'){if(placing(row))place(row,c==='\x01'?'home':'end');return;}
    if(c==='\x17'||c==='\x15'||c==='\x0b'){if(placing(row)){if(c==='\x17')cutWord(row,-1);else cutLine(row,c==='\x15'?-1:1);}return;}
    if(c==='\x7f'||c==='\b'){
      const chars=[...(local.drafts[id]||'')],at=caretAt(local,id),from=before(chars,at);
      if(!at){takeBack();return;}                                   // nothing to delete: the first Enter's choice goes
      engage(row);chars.splice(from,at-from);local.drafts[id]=chars.join('');local.caret[id]=from;return;
    }
    if(local.typing[id]){if(c>=' ')append(row,c);return;}
    if(/^[1-9]$/.test(c)&&choices(row).length){
      pick(row,Number(c)-1,true);return;
    }
    if(c===' '&&several(row)){const at=fresh(row)?offered(row):cursorOf(row);if(at>=0)pick(row,at,true);return;}
    if(writable(row)&&c>=' '){append(row,c);return;}
    if('rwfp'.includes(c)){action(c);return;}
  }
  function input(data){
    if(discarding){data=swallow(data);if(!data.length){changed();return data;}}
    // 11-26 (review 1861): in a paste a key the person pressed is told from the paste's own bytes by one rule: a read
    // holding one key (`oneKey`), with nothing after it for `keyWait`. Ctrl+] at any time, Enter and Esc once the paste
    // stalled; such a read waits (`held`). A byte within the wait makes it the paste's own (a line break, an escape
    // sequence's start, a control character), read on with what came.
    if(held>=0){clearTimeout(heldTimer);heldTimer=undefined;data=Buffer.concat([Buffer.from([held]),data]);held=-1;}
    else if(pasting&&focused&&data.length===1&&oneKey(data)&&(data[0]===0x1d||stalled&&(data[0]===0x0d||data[0]===0x1b))){
      held=data[0];heldTimer=setTimeout(pressed,keyWait);changed();return Buffer.alloc(0);
    }
    for(let i=0;i<data.length;i++){
      if(!focused){changed();return data.subarray(i);}
      const byte=data[i],c=String.fromCharCode(byte);
      if(skipTail){if((byte&0xc0)===0x80)continue;skipTail=false;}
      if(escape){
        clearTimeout(escapeTimer);escapeTimer=undefined;
        // An application-cursor terminal sends arrows as SS3 (`ESC O A`).
        if(escape==='\x1b'&&c!=='['&&!(c==='O'&&!pasting)){
          // In a paste the Esc is left out and what follows is text (its bytes read whole, as Fleet reads them);
          // another Esc may start a sequence.
          if(pasting){pasteGoesOn();if(byte===0x1b){escape=c;continue;}escape='';for(const char of decoder.write(data.subarray(i,i+1)))character(char);continue;}
          const row=current();clearFullNotice(row);goal=null;
          // What follows an Esc in this read (or within the Esc window) other than `[` or `O` (an arrow or
          // function key) is an Alt combination. 11-26: Alt/Option+Enter (`ESC CR`, `ESC LF`) puts a line break
          // in a written answer, Alt+B/F step a word, Alt+D and Alt+Backspace delete one. Any other one (Esc
          // then a control byte too) is dropped, never the native's (an Enter there would submit its text, a ^C
          // interrupt its turn); the popup stands. Only a second Esc closes it, and is dropped. (12-23: one that begins
          // a sequence of its own, a focus report or a paste's start, is no second Esc: the first closed the popup and
          // the sequence goes on whole, or its `[I` would reach the native as text.)
          escape='';
          if(byte===0x1b){leave();escapedAt=Date.now();return data.subarray(/^\x1b(?:\[|O[\s\S])/.test(data.toString('latin1',i,i+3))?i:i+1);}
          if(byte===0x0d||byte===0x0a)newline(row);
          else if(c==='b'||c==='f'){if(placing(row))place(row,c==='b'?'wordLeft':'wordRight');}
          else if(c==='d'){if(placing(row))cutWord(row,1);}
          else if(byte===0x7f||byte===0x08){if(placing(row))cutWord(row,-1);}
          else if(byte>=0xc0)skipTail=true;
          continue;
        }
        escape+=c;
        if(pasting)pasteGoesOn();
        if(escape==='\x1b[200~'){if(!pasting){clearFullNotice(current());pasteCR=false;heldBreaks=0;}pasting=true;escape='';pasteGoesOn();}
        else if(escape==='\x1b[201~'){finishPaste();escape='';}
        else if(escape.length>2&&byte>=0x40&&byte<=0x7e||escape.length===3&&escape[1]==='O'){
          if(!pasting){
            const up=escape==='\x1b[A'||escape==='\x1bOA',down=escape==='\x1b[B'||escape==='\x1bOB',row=current();
            clearFullNotice(row);
            if(!up&&!down)goal=null;
            if(escape==='\x1b[Z')move(-1);
            else if(NEWLINE_CSI.test(escape))newline(row);
            else if(WORD_LEFT.includes(escape)||WORD_RIGHT.includes(escape)){if(placing(row))place(row,WORD_LEFT.includes(escape)?'wordLeft':'wordRight');}
            else if(TEXT_START.includes(escape)||TEXT_END.includes(escape)){if(placing(row))place(row,TEXT_START.includes(escape)?'start':'finish');}
            else if(WORD_DELETE.includes(escape)){if(placing(row))cutWord(row,1);}
            else if(escape==='\x1b[C'||escape==='\x1b[D'||escape==='\x1bOC'||escape==='\x1bOD'){
              // 11-22 (the person: "구획을 안옮겨도 되는데. 굳이"): in the question input ←→ only move the place in
              // the text; with no text they do nothing, and no longer change sections.
              if(placing(row))place(row,escape.endsWith('C')?1:-1);
            }
            else if(START.includes(escape)||END.includes(escape)){if(placing(row))place(row,START.includes(escape)?'home':'end');}
            else if(escape==='\x1b[3~'){if(placing(row))removeAt(row);}
            // 11-26: in a written answer of several rows ↑↓ go between its rows; from its first row ↑ goes to the
            // choices (or reads the question) and from its last ↓ reads on, as they did.
            else if((up||down)&&placing(row)&&vertical(row,up?-1:1)){/* the place moved a row */}
            else if(up&&row&&row!==viewing&&state(row.item).typing[row.question.id]&&choices(row).length){state(row.item).typing[row.question.id]=false;delete state(row.item).caret[row.question.id];scroll=0;follow=true;}
            // 12-02: with no choice marked (back from the answer row, or a number repeated) a written answer's place is the
            // row below the choices: ↓ writes again and ↑ comes onto the last choice; a decision's first arrow is as it was.
            else if((up||down)&&choosing(row)){const local=state(row.item),id=row.question.id,n=choices(row).length,at=fresh(row)?offered(row):cursorOf(row);engage(row);
              if(down&&(at===n-1||at<0)&&writable(row))enterRow(local,id,!!local.carried[id],several(row));
              else{local.cursor[id]=at<0?(writable(row)?n-1:0):Math.max(0,Math.min(n-1,at+(up?-1:1)));
                // 12-11: where several may be chosen an arrow only moves; what is on stays on.
                if(!several(row)){local.answers[id]=[value(choices(row)[local.cursor[id]])];local.carried[id]=true;}}
              changeArmed=false;if(local.notice===text('changed','question changed · Tab next'))local.notice='';scroll=0;follow=true;}
            else if(up||escape==='\x1b[5~'){scroll-=escape.includes('5')?4:1;follow=false;}else if(down||escape==='\x1b[6~'){scroll+=escape.includes('6')?4:1;follow=false;}
          }
          escape='';
        }else if(escape.length>64)escape='';
      }else if(byte===0x1b){escape=c;if(pasting)pasteGoesOn();else escapeTimer=setTimeout(()=>{if(escape==='\x1b'){leave();escapedAt=Date.now();}},25);}
      // Ctrl+] leaves the popup (pressed in a paste it is taken before this loop). One inside the pasted bytes is their
      // control character, left out.
      else if(byte===0x1d&&!pasting){leave();return data.subarray(i+1);}
      else{if(pasting)pasteGoesOn();for(const char of decoder.write(data.subarray(i,i+1)))character(char);}
    }
    changed();return Buffer.alloc(0);
  }
  // The first input after an answer returned focus: a lone Esc within a few seconds was meant
  // for the popup it left (rule 5), so it is taken here, and so is a lone Enter (11-15: the
  // second press of an Enter meant for the popup never submits the native input's text); any
  // other input goes on as typed. The same goes for the lone Esc within a second of the Esc that closed
  // the popup (a second press of the key that closed it is no interrupt or cancel of the native's).
  function answeredEscape(data){
    const now=Date.now(),fresh=answeredAt&&now-answeredAt<10000,closed=escapedAt&&now-escapedAt<1000;answeredAt=escapedAt=0;
    return data.length===1&&(!!fresh&&[0x1b,0x0d,0x0a].includes(data[0])||!!closed&&data[0]===0x1b);
  }
  // 11-15 (popup design A): the panel's summary of the questions waiting here: how many there are and
  // (11-28, the person: "선지는 미리 보기를 날리고 … 앞에 답 대기를 붉은 색으로 쓴다던지해서 답 보냄과 표현 일관성을 맞추되")
  // each waiting request's one row, `◑ to answer · <its first line>` (`답 대기`, the folded strip's word), in order: `word`,
  // `line` (its first question's first line that draws), `answerable` (a press answers it here, now; else `word` is its
  // state's) and `open` (a press on its row opens on it). Fix 1: only a request answered here has a row (a display reference
  // of one that left this session's waits has none). `answerable`: one of them is. The popup reads each whole.
  function summary(){
    const listed=flat();if(!listed.length)return null;
    const waiting=text('waiting','◑ to answer').replace(/^◑\s*/u,'');
    const waits=items.filter(item=>!phase(item)&&item.answerable===true&&(item.questions||[]).length).map(item=>{
      const row={item,question:item.questions[0]},view=row.question.display||{},status=terminalState(row);
      const first=String(row.question.question||'').split(/[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/u)
        .map(line=>line.replace(/[\p{White_Space}\x1f]+/gu,' ').replace(/^ | $/g,'')
          .replace(/[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/gu,''))
        .find(line=>/[^ ]/.test(line))||'?';
      // (`route`: the route a `human gate` wait belongs to; the panel's direction box finds its own question by it, 12-16.)
      // (12-29: a closed window's question leads with that window, `◑ [42] closed · <its first line>`.)
      const word=status!=='open'?text(status,status):view.brief_word?view.brief_word.map(part=>part.text).join(''):waiting;
      return {word,answerable:active(row),open:key(item),route:item.route_id||'',
        line:view.brief_line||[span(first,'loc_repo')]};
    });
    return {count:listed.length,label:text('questions','QUESTIONS'),waits,answerable:waits.some(w=>w.answerable)};
  }
  return {answeredEscape,escaped(){escapedAt=Date.now();},get focused(){return focused;},get waitingForReceipt(){return waitingForReceipt();},
    // `pasting`: a paste stands (the panel's mouse reader leaves its bytes alone); `discarding`: the bulk of one a pressed
    // key ended is dropped (`swallow`, which the host asks first of every read).
    get pasting(){return pasting;},get stalled(){return pasting&&stalled;},get discarding(){return discarding;},swallow,
    get question(){return !!current();},
    // The question the popup is on (the same string while it is that one), and its own words as they were asked, before any fold.
    get at(){return seatOf(current());},
    get words(){const row=current();return row?[row.question.question,...choices(row).flatMap(c=>typeof c==='object'?[c.label,c.value,c.description]:[c]),...(row.question.descriptions||[])].filter(Boolean).map(String):[];},
    get typing(){const row=current();return focused&&!!row&&row!==viewing&&!!state(row.item).typing[row.question.id];},
    enter,leave,update,input,detail:preview,summary,sent:sentLines,references,
    // Where the terminal's cursor stands in the popup: while writing the caret; else the draft row (`› ` and its
    // text). A choice's words (`choice-detail`) are never the editor, whatever they begin with (review of #1908).
    editPart(part){return this.typing?part.caret===true:part.role!=='question-markdown'&&part.role!=='choice-detail'&&String(part.text).startsWith('› ')&&String(part.text).length>2;},
    choose(at){const row=current();if(focused&&row){pick(row,at);changed();}},
    write(){const row=current();if(focused&&row&&active(row)&&writable(row)){engage(row);enterRow(state(row.item),row.question.id,false,several(row));changed();}},
    // The wheel over the popup reads the question on, a row at a time, as ↑↓ and PgUp/PgDn do.
    wheel(delta){if(!focused||!current())return;scroll+=delta;follow=false;changed();}};
};
