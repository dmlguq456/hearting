'use strict';
// Selecting text in the native area with the mouse, for a native that does not read the mouse
// itself, and in the shell's own popups. Pure helpers over the host's own VT copy of the native screen: nothing here opens a
// process, a file or a timer. The cells are the native's (column 0 is its first column; the
// columns a side panel took on the left are the host's business, not counted here).
const MULTI_CLICK_MS=450,MAX_COPY=100000;

// A selection is two cells (`a` where it was pressed, `b` where it is now) and a `mode`:
// `cell` (a drag), `word` or `line` (a double or triple press). `ordered` puts the earlier cell first.
function ordered(a,b){return a.y<b.y||a.y===b.y&&a.x<=b.x?[a,b]:[b,a];}

// The cell range a row shows flipped: [from,to] inclusive, widened so a wide character is taken
// whole (its second cell is empty and carries nothing of its own), or null for a row outside.
function rowSpan(view,selection,y){
  const [a,b]=ordered(selection.a,selection.b);
  if(y<a.y||y>b.y)return null;
  const line=view.buffer.active.getLine(view.buffer.active.viewportY+y);
  let from=y===a.y?a.x:0,to=y===b.y?b.x:view.cols-1;
  if(line){
    if(from>0&&line.getCell(from)?.getWidth()===0)from--;
    if(to+1<view.cols&&line.getCell(to)?.getWidth()===2)to++;
  }
  return from>to?null:[from,to];
}

const kind=ch=>/\s/u.test(ch)?0:/[\p{L}\p{N}_\-./~:@%+#]/u.test(ch)?1:2;
// The word under a cell (a run of letters, digits and path-like marks; a run of spaces or of
// other marks is its own kind of word), on its own row.
function wordAt(view,x,y){
  const line=view.buffer.active.getLine(view.buffer.active.viewportY+y);
  if(!line)return {a:{x,y},b:{x,y}};
  const at=i=>{const cell=line.getCell(i);return !cell?' ':cell.getWidth()===0?null:cell.getChars()||' ';};
  // A cell that is the second half of a wide character stands for the first half.
  let c=x;while(c>0&&at(c)===null)c--;
  const want=kind(at(c)||' ');
  let from=c,to=c;
  for(let i=c-1;i>=0;i--){const ch=at(i);if(ch===null)continue;if(kind(ch)!==want)break;from=i;}
  for(let i=c+1;i<view.cols;i++){const ch=at(i);if(ch===null){to=i;continue;}if(kind(ch)!==want)break;to=i;}
  return {a:{x:from,y},b:{x:to,y}};
}
// The whole logical line under a row: the rows a long line wrapped onto are one line.
function lineAt(view,y){
  const buffer=view.buffer.active,top=buffer.viewportY;
  let first=y,last=y;
  while(first>0&&buffer.getLine(top+first)?.isWrapped)first--;
  while(last+1<view.rows&&buffer.getLine(top+last+1)?.isWrapped)last++;
  return {a:{x:0,y:first},b:{x:view.cols-1,y:last}};
}

// The cells a row's text takes, from its first cell on (a blank row takes none).
function used(line,cols){
  for(let x=cols-1;x>=0;x--){const cell=line.getCell(x);if(cell?.getChars())return x+Math.max(1,cell.getWidth());}
  return 0;
}

// The text of the selection as the person reads it: a row that wrapped onto the next joins it
// without a break, any other row ends its line, and the blanks at the end of a line are cut.
function textOf(view,selection){
  const buffer=view.buffer.active,[a,b]=ordered(selection.a,selection.b);
  let out='';
  for(let y=a.y;y<=b.y&&y<view.rows;y++){
    const line=buffer.getLine(buffer.viewportY+y);
    if(!line)continue;
    const span=rowSpan(view,selection,y);
    if(!span)continue;
    let part=line.translateToString(false,span[0],span[1]+1);
    const continues=y<b.y&&!!buffer.getLine(buffer.viewportY+y+1)?.isWrapped;
    if(!continues&&(span[1]>=view.cols-1||span[1]>=used(line,view.cols)-1))part=part.replace(/[ \t]+$/,'');
    out+=part+(y<b.y&&!continues?'\n':'');
  }
  return out;
}

// What the outer terminal is told to copy: OSC 52 to the clipboard, the text in base64.
function copySequence(text){
  if(!text)return '';
  let bytes=Buffer.from(text,'utf8');
  // A copy this long is cut on a character boundary (the cut half-character decodes to U+FFFD).
  if(bytes.length>MAX_COPY)bytes=Buffer.from(bytes.subarray(0,MAX_COPY).toString('utf8').replace(/\uFFFD+$/,''),'utf8');
  return '\x1b]52;c;'+bytes.toString('base64')+'\x07';
}

// A clipboard write the native itself asked for (`Pc;Pd`): only a write whose data is plain base64
// goes on. A read (`?`), an empty or a malformed one goes nowhere.
function nativeCopy(data){
  const at=String(data).indexOf(';');
  if(at<0)return '';
  const target=data.slice(0,at),payload=data.slice(at+1);
  if(!payload||payload.length>1048576||!/^[A-Za-z0-9+/]+={0,2}$/.test(payload)||payload.length%4===1)return '';
  return '\x1b]52;'+(/^[cpqs0-7]+$/.test(target)?target:'c')+';'+payload+'\x07';
}

// Presses of the same cell within a short time count up: one cell, two a word, three a line.
function clicks(previous,x,y,now){
  return previous&&previous.x===x&&previous.y===y&&now-previous.time<=MULTI_CLICK_MS?previous.count%3+1:1;
}

// ---- a popup's own rows ----
// 12-26 (the person: "팝업에서는 드래그 및 복사가 안되서 불편하네. 질문에 링크를 복사하고 싶어"): a popup is drawn from rows
// of text, not from a terminal's cells. `grid` stands those rows as the view the helpers above read, so
// the same cells, words and lines are chosen in it. A popup's rows were folded before they came here, so where
// a fold fell is read back: `joints[y]` is what stood between row y and the next one ('' a word cut at the edge,
// ' ' a fold at a space), or null where the line ended there.
function grid(texts,cols,measure,sources=[]){
  const lines=texts.map(text=>{
    const cells=[];
    for(const ch of String(text)){
      const width=measure(ch);
      if(!width){if(cells.length)cells[cells.length-1].chars+=ch;continue;}
      if(cells.length+width>cols)break;
      cells.push({chars:ch,width});for(let i=1;i<width;i++)cells.push({chars:'',width:0});
    }
    while(cells.length<cols)cells.push({chars:' ',width:1});
    return {isWrapped:false,getCell:x=>cells[x]&&{getChars:()=>cells[x].chars,getWidth:()=>cells[x].width},
      translateToString:(trim,from=0,to=cols)=>{const out=cells.slice(from,to).map(cell=>cell.chars).join('');return trim?out.trimEnd():out;}};
  });
  const view={cols,rows:lines.length,joints:[],buffer:{active:{viewportY:0,getLine:y=>lines[y]}}};
  const plain=sources.map(source=>String(source??'').replace(/[*_`]/g,''));
  let carried='';
  for(let y=0;y+1<lines.length;y++){
    const upper=lines[y].translateToString(true),lower=lines[y+1].translateToString(true).trimStart();
    const last=/\S*$/.exec(upper)[0],next=/^\S*/.exec(lower)[0],token=(/^\s*\S+$/.test(upper)?carried:'')+last;
    let joint=null;
    if(last&&next){
      const free=cols-blankFrom(lines[y],cols),bare=text=>text.replace(/[*_`]/g,'');
      // The words themselves say it where they are known (a question's own text): both ends stand side by side there, and nowhere on two lines.
      const known=join=>plain.some(text=>text.includes(bare(last)+join+bare(next)));
      const apart=plain.some(text=>{const at=text.indexOf(bare(last)+'\n');return at>=0&&text.slice(at+bare(last).length).trimStart().startsWith(bare(next));});
      if(!apart&&free<=EDGE&&known(''))joint='';
      else if(!apart&&free<=measure(next)+EDGE&&known(' '))joint=' ';
      // Else only a link or a path that runs to the very edge goes on (a table's column that ends there does not).
      else if(!apart&&free<measure([...next][0])&&LINK_LEAD.test(token)&&/^[\p{L}\p{N}_\-./~:@%+#?=&,;]/u.test(next))joint='';
    }
    view.joints[y]=joint;lines[y+1].isWrapped=joint!==null;carried=joint===''?token:'';
  }
  return view;
}
// (A choice's words fold a few cells before the popup's edge: its mark column stands before them.)
const EDGE=6;
const LINK_LEAD=/(?:^|[^\p{L}\p{N}_])(?:[a-z][a-z0-9+.-]*:\/\/|(?:~|\.{1,2})?\/)\S*$/iu;
function blankFrom(line,cols){let x=cols;while(x>0&&!String(line.getCell(x-1)?.getChars()||'').trim()&&line.getCell(x-1)?.getWidth()!==0)x--;return x;}

// A link or a path: an address with its scheme, a path from `/`, `~/`, `./` or `../`, or a relative path to a file.
const LINKS=/[a-z][a-z0-9+.-]*:\/\/[^\s<>"'`「」『』│]+|(?<![\p{L}\p{N}_])(?:~|\.{1,2})?\/(?=[^\s/])[^\s<>"'`「」『』│]+|(?<![\p{L}\p{N}_/])[\p{L}\p{N}_.@-]+(?:\/[\p{L}\p{N}_.@+-]+)+\.[a-z][a-z0-9]{0,5}(?::\d+)*/giu;
// Its end without the sentence's own marks after it: `.`, `)` that it did not open, a Korean particle after a file's name.
function linkEnd(link){
  for(let before='';before!==link;){
    before=link;link=link.replace(/[.,;:!?…、。'"]+$/u,'');
    for(const [open,close] of ['()','[]','{}'])if(link.endsWith(close)&&link.split(close).length>link.split(open).length)link=link.slice(0,-1);
    link=link.replace(/(\.[a-z][a-z0-9]{0,5}(?::\d+)*)[가-힣]{1,4}$/iu,'$1');
    if(/^https?:/i.test(link))link=link.replace(/([a-z0-9])[가-힣]{1,4}$/iu,'$1');
  }
  return link;
}
// The link or path under a cell, whole over the rows it was cut onto, or null.
function linkAt(view,x,y){
  let first=y,last=y;
  while(first>0&&view.joints?.[first-1]==='')first--;
  while(view.joints?.[last]==='')last++;
  let text='',here=-1;const places=[];
  for(let row=first;row<=last;row++){
    const line=view.buffer.active.getLine(row);if(!line)break;
    const end=blankFrom(line,view.cols);let lead=row>first;
    for(let at=0;at<end;at++){
      const cell=line.getCell(at),chars=cell.getChars();
      if(lead&&!chars.trim())continue;
      lead=false;
      if(row===y&&at<=x)here=text.length;
      for(let i=0;i<chars.length;i++)places.push({x:at,y:row,width:cell.getWidth()});
      text+=chars;
      if(row===y&&at<=x&&x<at+Math.max(1,cell.getWidth()))here=text.length-chars.length;
    }
    if(row===y&&x>=end)return null;
  }
  for(const match of text.matchAll(LINKS)){
    const link=linkEnd(match[0]),from=match.index,to=from+link.length;
    if(link&&here>=from&&here<to)return {a:{x:places[from].x,y:places[from].y},b:{x:places[to-1].x+places[to-1].width-1,y:places[to-1].y}};
  }
  return null;
}
// The text of a selection in a popup: a folded line is one line again, without the blanks its rows were laid out with.
function joinedText(view,selection){
  const [a,b]=ordered(selection.a,selection.b),rows=[];
  for(let y=a.y;y<=b.y&&y<view.rows;y++){
    const span=rowSpan(view,selection,y);
    rows.push(span?view.buffer.active.getLine(y).translateToString(false,span[0],span[1]+1):'');
  }
  return rows.map((row,i)=>{
    const joint=view.joints[a.y+i],before=i?view.joints[a.y+i-1]:null;
    const text=(before!=null?row.trimStart():row).trimEnd();
    return text+(i+1<rows.length?joint??'\n':'');
  }).join('');
}

module.exports={ordered,rowSpan,wordAt,lineAt,textOf,copySequence,nativeCopy,clicks,grid,linkAt,joinedText,MAX_COPY};
