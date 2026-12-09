'use strict';
// One process as the kernel reports it now: Linux /proc, macOS `ps` (Node has no libproc).
// `start` is the token utilities/process_row.py reads for the same process: Linux's start
// ticks (field 22 of /proc/<pid>/stat), macOS's start time in whole seconds since the epoch,
// here from `ps -o lstart=` in UTC. Python and this host must agree for a binding to match.
const fs=require('node:fs');
const cp=require('node:child_process');

const MONTHS=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
const PS_ENV={LC_ALL:'C',TZ:'UTC'};

// `ps -o lstart=` under LC_ALL=C TZ=UTC (`Wed Dec  9 07:30:14 2026`) as whole epoch seconds.
function lstartSeconds(words){
  if(words.length!==5)return null;
  const month=MONTHS.indexOf(words[1]),day=Number(words[2]),clock=words[3].split(':').map(Number),year=Number(words[4]);
  if(month<0||clock.length!==3||![day,year,...clock].every(Number.isSafeInteger))return null;
  const seconds=Date.UTC(year,month,day,clock[0],clock[1],clock[2])/1000;
  return Number.isSafeInteger(seconds)&&seconds>0?String(seconds):null;
}
// `ps -o tdev=` (`16/0` as major/minor, `??` for none) as the device number libproc's e_tdev
// and a tty's st_rdev carry (major<<24|minor); 0 for no terminal.
function terminalNumber(text){
  const match=/^(\d+)\/(\d+)$/.exec(text);
  return match?Number(match[1])*16777216+Number(match[2]):0;
}
// One `ps -o uid=,ppid=,stat=,tdev=,lstart=` line as a row; null when it is not one.
function psRow(pid,text){
  const words=String(text).trim().split(/\s+/);
  if(words.length!==9)return null;
  const uid=Number(words[0]),parent=Number(words[1]),start=lstartSeconds(words.slice(4));
  if(!Number.isSafeInteger(uid)||!Number.isSafeInteger(parent)||!start)return null;
  return {pid,start,parent,uid,state:words[2][0],tty:terminalNumber(words[3])};
}
function psRead(pid){
  return cp.execFileSync('/bin/ps',['-o','uid=,ppid=,stat=,tdev=,lstart=','-p',String(pid)],
    {env:PS_ENV,encoding:'utf8',stdio:['ignore','pipe','ignore'],timeout:2000});
}
function darwinRow(pid,read=psRead){
  try{return psRow(pid,read(pid));}catch{return null;}
}
// Live, owned by this user and not a zombie: {pid,start,parent}; null otherwise.
function processRow(pid,{platform=process.platform,read=psRead,uid=process.getuid()}={}){
  if(!Number.isSafeInteger(pid)||pid<=1)return null;
  if(platform==='darwin'){
    const row=darwinRow(pid,read);
    if(!row||row.uid!==uid||row.state==='Z')return null;
    return {pid,start:row.start,parent:row.parent};
  }
  try{
    const st=fs.statSync(`/proc/${pid}`),text=fs.readFileSync(`/proc/${pid}/stat`,'utf8');
    const fields=text.slice(text.lastIndexOf(') ')+2).trim().split(/\s+/);
    if(st.uid!==uid||['Z','X'].includes(fields[0]))return null;
    return {pid,start:fields[19],parent:Number(fields[1])};
  }catch{return null;}
}
// macOS: the controlling terminal's device number; 0 for none or an unread process.
function controllingTerminal(pid,read=psRead){
  if(!Number.isSafeInteger(pid)||pid<=1)return 0;
  const row=darwinRow(pid,read);
  return row?row.tty:0;
}
module.exports={processRow,controllingTerminal,psRow,lstartSeconds,terminalNumber};
