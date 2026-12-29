'use strict';
// The places and moves of a written text, shared by the shell's two editors: the question answer
// (`block-input.cjs`) and the allocation policy text (`settings-popup.cjs`). Pure: a text is its array of
// characters, a place a count of characters before it. Each editor keeps its own draft, keys and limits.

// Home and End as terminals send them: `ESC [ H/F`, SS3, and the `~` forms of tmux/screen and rxvt.
const START=['\x1b[H','\x1bOH','\x1b[1~','\x1b[7~'],END=['\x1b[F','\x1bOF','\x1b[4~','\x1b[8~'];
// The word keys (Alt/Ctrl+←→, Alt+B/F, Ctrl+W, Alt+Backspace, Alt+D, Ctrl+Delete) step over one run of letters
// and digits and what stands before it, as the native inputs do.
const WORD_LEFT=['\x1b[1;3D','\x1b[1;5D'],WORD_RIGHT=['\x1b[1;3C','\x1b[1;5C'],WORD_DELETE=['\x1b[3;3~','\x1b[3;5~'];
const TEXT_START=['\x1b[1;5H'],TEXT_END=['\x1b[1;5F'];
const wordChar=c=>/[\p{L}\p{N}\p{M}_]/u.test(c||'');
// One step is one character as the person sees it: a character with the marks that join it.
const joins=c=>/[\p{M}\u200d\u{1f3fb}-\u{1f3ff}\u1160-\u11ff\ud7b0-\ud7ff]/u.test(c);
function after(chars,at){let i=at+1;while(i<chars.length&&joins(chars[i])){const zwj=chars[i]==='\u200d';i++;if(zwj&&i<chars.length)i++;}return Math.min(i,chars.length);}
function before(chars,at){let i=at-1;while(i>0&&(joins(chars[i])||chars[i-1]==='\u200d'))i--;return Math.max(i,0);}
function lineStart(chars,at){let i=at;while(i>0&&chars[i-1]!=='\n')i--;return i;}
function lineEnd(chars,at){let i=at;while(i<chars.length&&chars[i]!=='\n')i++;return i;}
function wordLeft(chars,at){let i=at;while(i>0&&!wordChar(chars[before(chars,i)]))i=before(chars,i);while(i>0&&wordChar(chars[before(chars,i)]))i=before(chars,i);return i;}
function wordRight(chars,at){let i=at;while(i<chars.length&&!wordChar(chars[i]))i=after(chars,i);while(i<chars.length&&wordChar(chars[i]))i=after(chars,i);return i;}
// Where a move from `at` ends: the ends of its line (`home`, `end`) or of the text (`start`, `finish`), a word
// (`wordLeft`, `wordRight`), or one character on (1) or back (-1).
function moved(chars,at,to){
  return to==='home'?lineStart(chars,at):to==='end'?lineEnd(chars,at):to==='start'?0:to==='finish'?chars.length:
    to==='wordLeft'?wordLeft(chars,at):to==='wordRight'?wordRight(chars,at):to>0?after(chars,at):before(chars,at);
}
// The row holding a place: the last row (`{start,end}`) starting at or before it.
function rowOf(rows,at){let home=0;for(let i=0;i<rows.length;i++)if(rows[i].start<=at)home=i;return home;}
// The place one row up or down at the cell column `goal` (null: the column `at` stands in), or null past the first
// or last row. `width` measures a list of characters.
function vertical(chars,rows,at,dir,goal,width){
  const home=rowOf(rows,at),to=home+dir;
  if(to<0||to>=rows.length)return null;
  const column=goal??width(chars.slice(rows[home].start,at)),target=rows[to];
  let i=target.start,used=0;
  while(i<target.end){const j=after(chars,i),w=width(chars.slice(i,j));if(used+w>column)break;used+=w;i=j;}
  // A wrapped row's end is the next row's start: the place stays on this row, before its last character.
  if(i===target.end&&i>target.start&&to+1<rows.length&&rows[to+1].start===target.end)i=before(chars,i);
  return {at:i,goal:column};
}
module.exports={START,END,WORD_LEFT,WORD_RIGHT,WORD_DELETE,TEXT_START,TEXT_END,after,before,lineStart,lineEnd,wordLeft,wordRight,moved,rowOf,vertical};
