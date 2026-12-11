'use strict';
// One process as the kernel reports it now: Linux /proc, macOS `ps` and `lsof` (Node has no libproc).
// `start` is the token utilities/process_row.py reads for the same process: Linux's start
// ticks (field 22 of /proc/<pid>/stat), macOS's start time in whole seconds since the epoch,
// here from `ps -o lstart=` in UTC. Python and this host must agree for a binding to match.
const fs=require('node:fs');
const cp=require('node:child_process');

const DAYS=['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
const MONTHS=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
const TOOL_ENV={LC_ALL:'C',TZ:'UTC'};
const PS_FIELDS='pid=,uid=,ppid=,stat=,tdev=,lstart=';
// macOS pids stay below 100000 (XNU PID_MAX); its `ps -p` refuses a larger one and then prints
// nothing for the whole list (measured 12-10: `ps: process id too large: 100000`).
const DARWIN_PID_MAX=99999;
const TOOL_LIMIT=2000;

// `ps -o lstart=` under LC_ALL=C TZ=UTC (`Wed Dec  9 07:30:14 2026`) as whole epoch seconds; null
// for any other form or a date that does not exist. Claude Code writes its `procStart` on macOS
// in this same form (MACOS-FACTS 12-10); utilities/process_row.py `lstart_seconds` is the same rule.
function lstartSeconds(words){
  if(words.length!==5||!/^\d{1,2}$/.test(words[2])||!/^\d{2}:\d{2}:\d{2}$/.test(words[3])||!/^\d{4}$/.test(words[4]))return null;
  const weekday=DAYS.indexOf(words[0]),month=MONTHS.indexOf(words[1]),day=Number(words[2]),year=Number(words[4]);
  const [hour,minute,second]=words[3].split(':').map(Number);
  if(weekday<0||month<0)return null;
  const date=new Date(Date.UTC(year,month,day,hour,minute,second));
  if(date.getUTCFullYear()!==year||date.getUTCMonth()!==month||date.getUTCDate()!==day||date.getUTCHours()!==hour
     ||date.getUTCMinutes()!==minute||date.getUTCSeconds()!==second||date.getUTCDay()!==weekday)return null;
  const seconds=date.getTime()/1000;
  return seconds>0?String(seconds):null;
}
// Whether a start another program wrote down (Claude Code's `procStart`) names the process start
// `start`. Linux: the same text. macOS: the `ps -o lstart=` text Claude Code writes names the same
// second as this host's token. utilities/process_row.py `same_start` is the same judgment.
function sameStart(recorded,start,platform=process.platform){
  if(recorded===start)return true;
  if(platform!=='darwin')return false;
  const seconds=value=>typeof value!=='string'?null:/^\d+$/.test(value)?value:lstartSeconds(value.trim().split(/\s+/));
  const left=seconds(recorded);
  return left!==null&&left===seconds(start);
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
// `ps -o pid=,uid=,…` output, one line per process, by pid.
function psTable(text){
  const rows=new Map();
  for(const line of String(text).split('\n')){
    const [first,...rest]=line.trim().split(/\s+/),pid=Number(first);
    const row=Number.isSafeInteger(pid)&&pid>0?psRow(pid,rest.join(' ')):null;
    if(row)rows.set(pid,row);
  }
  return rows;
}
// `lsof -F ptn` output: each process's fd 0 as {type,name} (`CHR`, `/dev/ttys000`), by pid.
function lsofInputs(text){
  const inputs=new Map();let pid=null,fd=null;
  for(const line of String(text).split('\n')){
    const field=line[0],value=line.slice(1);
    if(field==='p'){pid=Number(value);fd=null;}
    else if(field==='f')fd=value;
    else if(pid!==null&&(fd===null||fd==='0')&&(field==='t'||field==='n')){
      const input=inputs.get(pid)||{type:'',name:''};
      input[field==='t'?'type':'name']=value;inputs.set(pid,input);
    }
  }
  return inputs;
}
// A tool that exits non-zero for one absent pid still prints the others. This one holds the event
// loop while it runs (up to its 2 s): only what a request did not read ahead comes here.
function toolOutput(file,args){
  try{return cp.execFileSync(file,args,{env:TOOL_ENV,encoding:'utf8',stdio:['ignore','pipe','ignore'],timeout:TOOL_LIMIT});}
  catch(error){return typeof error?.stdout==='string'?error.stdout:'';}
}
// The same without holding the event loop: input and other requests go on while it runs. A tool
// past its time that does not end on SIGTERM (a wait the kernel does not interrupt) still frees
// its request half a second later: it is sent SIGKILL and left to end.
function toolOutputLater(file,args){
  return new Promise(resolve=>{
    let child,done=false;
    const finish=text=>{if(done)return;done=true;clearTimeout(guard);resolve(text);};
    const guard=setTimeout(()=>{try{child?.kill('SIGKILL');}catch{}finish('');},TOOL_LIMIT+500);
    guard.unref?.();
    try{child=cp.execFile(file,args,{env:TOOL_ENV,encoding:'utf8',timeout:TOOL_LIMIT},(_error,stdout)=>finish(typeof stdout==='string'?stdout:''));}
    catch{finish('');}
  });
}
// A larger pid names no process there, so it is never handed to `ps` with the others.
const psAsked=pids=>pids.filter(pid=>pid<=DARWIN_PID_MAX);
function psRead(pids){
  const asked=psAsked(pids);
  return asked.length?toolOutput('/bin/ps',['-o',PS_FIELDS,'-p',asked.join(',')]):'';
}
function psLaterRead(pids){
  const asked=psAsked(pids);
  return asked.length?toolOutputLater('/bin/ps',['-o',PS_FIELDS,'-p',asked.join(',')]):Promise.resolve('');
}
// `-b`: no stat of every mount at start, which waits as long as a network mount is stalled
// (measured 12-10: the same lines, 2.7 ms against 7.4); `-w`: no warning for each mount it skips.
const LSOF_ARGS=pids=>['-b','-w','-a','-p',pids.join(','),'-d','0','-F','ptn'];
const lsofRead=pids=>toolOutput('/usr/sbin/lsof',LSOF_ARGS(pids));
const lsofLaterRead=pids=>toolOutputLater('/usr/sbin/lsof',LSOF_ARGS(pids));
function linuxRow(pid,uid){
  try{
    const st=fs.statSync(`/proc/${pid}`),text=fs.readFileSync(`/proc/${pid}/stat`,'utf8');
    const fields=text.slice(text.lastIndexOf(') ')+2).trim().split(/\s+/);
    if(st.uid!==uid||['Z','X'].includes(fields[0]))return null;
    return {pid,start:fields[19],parent:Number(fields[1])};
  }catch{return null;}
}
// One request's view of processes. Linux reads /proc at every question, as before. macOS reads
// each pid at most once while the reading lasts: one `ps` for all the pids asked for together, so
// a hook, a status or an inject request costs one `ps`. `ready` reads them (and an event's two
// inputs) before the request runs, without holding the event loop; `prefetch` and an unread pid
// read in place. A reading never outlives its request: a pid used again later would be another process.
function reading({platform=process.platform,ps=psRead,lsof=lsofRead,uid=process.getuid(),
  psLater=ps===psRead?psLaterRead:async pids=>ps(pids),lsofLater=lsof===lsofRead?lsofLaterRead:async pids=>lsof(pids)}={}){
  const seen=new Map(),inputs=new Map(),inputAsked=new Set();
  const unread=pids=>[...new Set(pids)].filter(pid=>Number.isSafeInteger(pid)&&pid>1&&!seen.has(pid));
  function store(pids,text){
    let table=new Map();
    try{table=psTable(text);}catch{}
    for(const pid of pids)if(!seen.has(pid))seen.set(pid,table.get(pid)||null);
  }
  function storeInputs(pids,text){
    let found=new Map();
    try{found=lsofInputs(text);}catch{}
    for(const pid of pids){inputAsked.add(pid);if(found.has(pid))inputs.set(pid,found.get(pid));}
  }
  function load(pids){
    const missing=unread(pids);
    if(!missing.length)return;
    let text='';
    try{text=ps(missing);}catch{}
    store(missing,text);
  }
  return {
    async ready(pids,pair){
      if(platform!=='darwin')return;
      const missing=unread(pids||[]);
      const both=Array.isArray(pair)&&pair.every(pid=>Number.isSafeInteger(pid)&&pid>1)?[...new Set(pair)].filter(pid=>!inputAsked.has(pid)):[];
      const [table,listing]=await Promise.all([missing.length?Promise.resolve().then(()=>psLater(missing)).catch(()=>''):'',
        both.length?Promise.resolve().then(()=>lsofLater(both)).catch(()=>''):'']);
      store(missing,table);
      if(both.length)storeInputs(both,listing);
    },
    prefetch(pids){if(platform==='darwin')load(pids);},
    // Live, owned by this user and not a zombie: {pid,start,parent}; null otherwise.
    row(pid){
      if(!Number.isSafeInteger(pid)||pid<=1)return null;
      if(platform!=='darwin')return linuxRow(pid,uid);
      load([pid]);
      const row=seen.get(pid);
      return row&&row.uid===uid&&row.state!=='Z'?{pid,start:row.start,parent:row.parent}:null;
    },
    // Whether both read their input from the same terminal: fd 0 is the same character device.
    // Linux stats /proc/<pid>/fd/0; macOS asks `lsof` once for both. Anything unread is "no".
    sameTerminal(pid,root){
      if(platform!=='darwin'){
        try{
          const candidate=fs.statSync(`/proc/${pid}/fd/0`),original=fs.statSync(`/proc/${root}/fd/0`);
          return candidate.isCharacterDevice()&&original.isCharacterDevice()&&candidate.rdev===original.rdev;
        }catch{return false;}
      }
      if(!Number.isSafeInteger(pid)||pid<=1||!Number.isSafeInteger(root)||root<=1)return false;
      const missing=[...new Set([pid,root])].filter(value=>!inputAsked.has(value));
      if(missing.length){
        let text='';
        try{text=lsof(missing);}catch{}
        storeInputs(missing,text);
      }
      const a=inputs.get(pid),b=inputs.get(root);
      return !!a&&!!b&&a.type==='CHR'&&b.type==='CHR'&&a.name!==''&&a.name===b.name;
    },
  };
}
// One question, one reading: {pid,start,parent} or null.
function processRow(pid,options){return reading(options).row(pid);}
module.exports={reading,processRow,sameStart,lstartSeconds,terminalNumber,psRow,psTable,lsofInputs,toolOutput,toolOutputLater};
