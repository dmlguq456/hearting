"""Real PTY/control loop with synthetic native UI and private dependency assets."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from pathlib import Path
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import unittest
from unittest import mock

ROOT=Path(__file__).resolve().parents[1]

FAKE_NATIVE=r"""
import json,os,select,socket,subprocess,sys,time,tty
from pathlib import Path
sid=sys.argv[1]
def claude_start(start):
    # Claude Code on macOS writes procStart as `ps -o lstart=` text in UTC (12-10): this token in that form.
    if os.environ.get('LOOP_PROCSTART_FORM')!='lstart':return start
    return time.strftime('%a %b %e %H:%M:%S %Y',time.gmtime(int(start)))
def event(kind,identity=sid):
    raw=open('/proc/self/stat').read(); start=raw.rsplit(') ',1)[1].split()[19]
    request={'op':'event','event':kind,'harness':'claude','sid':identity,
        'native_model':'NATIVE_SELECTED_MODEL',
        'pid':os.getpid(),'start':start,'token':os.environ['HEARTING_SHELL_TOKEN'],
        'seq':time.monotonic_ns()//1000}
    registry=Path(os.environ['CLAUDE_CONFIG_DIR'])/'sessions'/str(os.getpid())
    registry=registry.with_suffix('.json');registry.parent.mkdir(parents=True,exist_ok=True)
    registry.write_text(json.dumps({'pid':os.getpid(),'procStart':claude_start(start),'sessionId':identity,
        'status':'busy' if kind=='prompt' else 'waiting' if kind=='blocked' else 'idle',
        **({'waitingFor':'permission prompt'} if kind=='blocked' else {})}))
    with socket.socket(socket.AF_UNIX) as channel:
        channel.settimeout(5);channel.connect(os.environ['HEARTING_SHELL_SOCKET'])
        channel.sendall((json.dumps(request)+'\n').encode());channel.recv(8192)
if '--headless-event' in sys.argv:
    event('start',sid+'-child');raise SystemExit()
tty.setraw(0)
exit_fd=os.open(os.environ['LOOP_NATIVE_EXIT'],os.O_RDWR|os.O_NONBLOCK)
began=time.monotonic();event('start');delay=(time.monotonic()-began)*1000
print('\x1b]2;OWN_NATIVE_TITLE\x07\x1b[?2004hACK_MS='+str(delay)+'\r\nREADY\r\n❯ \r\n──────────────────\r\n',end='',flush=True)
if os.environ.get('LOOP_INPUT_LATENCY'):
    # Compare the actual inner PTY stream with the same fixture bytes in each
    # run. Only the length and equality are drawn; no byte is echoed or saved.
    expected=b'abcd\x1b[200~p\x1b[201~'+ '한'.encode()+b'xy\x1b[I\x1b[A\rnt'
    count=0
    equal=True
    while True:
        readable,_,_=select.select([0,exit_fd],[],[])
        command=None
        if exit_fd in readable:
            command=os.read(exit_fd,1)
            if command==b'P':os.write(1,b'\x1b[1;1HLATENCY_NATIVE_ROW')
            elif command==b'S':
                event('select')
                os.write(1,b'\x1b]2;LATENCY_SELECTED\x07')
            elif command!=b'Q':break
        if 0 in readable:
            data=os.read(0, 65536)
            if not data:break
            for byte in data:
                equal=equal and count<len(expected) and byte==expected[count]
                count+=1
                if count==1:os.write(1,b'\x1b]2;LATENCY_FIRST_OUTPUT\x07')
                if count==len(expected)-1:os.write(1,b'\x1b]2;LATENCY_NO_ROW\x07')
                if count==len(expected):
                    os.write(1,b'\x1b[?1049h\x1b[?1049l\x1b[1;1HLATENCY_STREAM_END')
        if command==b'Q':os.write(1,f'\x1b]2;LATENCY_PARITY_{int(equal)}_{count}!\x07'.encode())
    raise SystemExit()
pending=''
# `live-*` lines act like Claude itself: the REPL writes its own UI state into its
# session record as it paints (busy, waiting with a dialog, idle), while each hook is
# its own process (a new python that imports what the real hook imports) reporting
# over the socket some time later.
# Each hook lands 1.5 s late (review R5): a state the hooks drew would cross the test's
# 400 ms bound, so the bound holds only while the record itself is read.
HOOK=(
 "import json,os,socket,sys,time\n"
 "time.sleep(1.5)\n"
 "began=time.monotonic()\n"
 "kind,sid,pid,start,log=sys.argv[1:6]\n"
 "utilities=os.environ['LOOP_UTILITIES'];sys.path[:0]=[utilities,os.path.join(utilities,'..','tools')]\n"
 "import session_shell\n"
 "if kind=='prompt':import session_tidy\n"
 "if kind in('blocked','working'):import fleet.interaction\n"
 "req={'op':'event','event':kind,'harness':'claude','sid':sid,'pid':int(pid),'start':start,"
 "'token':os.environ['HEARTING_SHELL_TOKEN'],'seq':time.monotonic_ns()//1000}\n"
 "c=socket.socket(socket.AF_UNIX);c.settimeout(5);c.connect(os.environ['HEARTING_SHELL_SOCKET'])\n"
 "c.sendall((json.dumps(req)+'\\n').encode());c.recv(8192);c.close()\n"
 "open(log,'a').write(json.dumps([kind,round((time.monotonic()-began)*1000,1)])+'\\n')\n")
def hook(kind):
    raw=open('/proc/self/stat').read(); start=raw.rsplit(') ',1)[1].split()[19]
    subprocess.Popen([sys.executable,'-c',HOOK,kind,sid,str(os.getpid()),start,os.environ.get('LOOP_HOOK_LOG','/dev/null')],
        stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
def record(status,waiting=None,**identity):
    raw=open('/proc/self/stat').read(); start=raw.rsplit(') ',1)[1].split()[19]
    path=Path(os.environ['CLAUDE_CONFIG_DIR'])/'sessions'/(str(os.getpid())+'.json');path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps({'pid':os.getpid(),'procStart':claude_start(start),'sessionId':sid,'status':status,
        **({'waitingFor':waiting} if waiting else {}),**identity,'statusUpdatedAt':int(time.time()*1000)}))
later=[]
def after(seconds,action):later.append((time.monotonic()+seconds,action))
def screen(text):print('\x1b[2J\x1b[H'+text+'\r\n❯ \r\n──────────────────\r\n',end='',flush=True)
def live(line):
    if line.startswith('live-turn-'):
        n=line[10:];record('busy');screen('✻ Working… (esc to interrupt) LIVE_BUSY_'+n);hook('prompt')
        def end():record('idle');screen('LIVE_IDLE_'+n);hook('stop')
        after(0.7,end)
    elif line.startswith('live-perm-'):
        n=line[10:];record('busy');screen('✻ Working… LIVE_BUSY_'+n);hook('prompt')
        def form():record('waiting','permission prompt');print('\x1b[2J\x1b[HDo you want to proceed?\r\n❯ 1. Yes\r\n  2. No\r\nLIVE_FORM_'+n+'\r\n',end='',flush=True);hook('blocked')
        after(0.3,form)
    elif line.startswith('live-yes-'):
        n=line[9:];record('busy');screen('✻ Running the tool… LIVE_APPROVED_'+n)
        def done():hook('working')
        def end():record('idle');screen('LIVE_IDLE_'+n);hook('stop')
        after(1.0,done);after(1.3,end)
    elif line.startswith('live-menu-'):
        # An Enter the native does not take as a prompt, opening a menu dialog (Claude
        # writes `waiting` with `dialog open`): no turn and no answer wait.
        record('waiting','dialog open');screen('LIVE_MENU_'+line[10:])
        after(0.6,lambda:record('idle'))
    elif line.startswith('live-foreign-'):
        # A record written for another session, then for another process: nothing changes.
        n=line[13:];record('busy',sessionId=sid+'-other')
        def second():record('busy',procStart='1');screen('LIVE_FOREIGN_'+n)
        after(0.05,second);after(0.6,lambda:record('idle'))
while True:
    wait=max(0,min(due for due,_ in later)-time.monotonic()) if later else None
    readable,_,_=select.select([0,exit_fd],[],[],wait)
    for item in [item for item in later if item[0]<=time.monotonic()]:later.remove(item);item[1]()
    if not readable:continue
    if exit_fd in readable:break
    data=os.read(0,65536)
    if not data or data==b'\x03':break
    # What the native itself read, byte for byte, for a scenario that has to know when a key arrived.
    with open(os.environ['LOOP_NATIVE_EXIT']+'.read','ab') as got:got.write(data)
    pending+=data.decode()
    while '\r' in pending:
        line,pending=pending.split('\r',1)
        line=line.replace('\x1b[200~','').replace('\x1b[201~','')
        if line.startswith('live-'):live(line);continue
        callback_missing='PEER_NO_CALLBACK' in line
        if not callback_missing and line not in ('turn-close','turn-wait'):event('prompt')
        if line=='turn-wait':event('blocked')
        if line=='spawn-child':
            subprocess.run([sys.executable,__file__,sid,'--headless-event'],
                stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=True)
        if not callback_missing and line not in ('turn-open','turn-wait'):event('stop')
        print('\x1b[2J\x1b[HDONE_'+line+'\r\n❯ '+pending+'\r\n──────────────────\r\n',end='',flush=True)
        if line.startswith('geometry'):print('GEOMETRY_'+line+'_'+str(os.get_terminal_size(0).columns)+'x'+str(os.get_terminal_size(0).lines)+'\r\n',end='',flush=True)
        if '\x1b' in line:print('NATIVE_ESC_'+line.replace('\x1b','^')+'\r\n',end='',flush=True)
        if line=='side-unicode':print('\x1b[3;1H🙂',end='',flush=True)
        if line=='form':print('Do you want to proceed?\r\n1. Yes\r\n2. No\r\n',end='',flush=True)
        if line=='mouse-on':print('\x1b[?1000h\x1b[?1006h',end='',flush=True)
        if line=='paint-bg':print('\x1b[48;5;232m\x1b[2KPAINTED_BG\x1b[0m\r\n'
                                  '\x1b[48;5;24m\x1b[2KINVERSE_EDGE\x1b[138G\x1b[7;38;5;88;48;5;52mX\x1b[0m\r\n'
                                  '\x1b[48;5;24m\x1b[2KINVERSE_PLAIN\x1b[138G\x1b[7;48;5;52mX\x1b[0m\r\n',end='',flush=True)
"""

HOST_LAUNCHER=r"""
const fs=require('node:fs'),net=require('node:net');
const cfg=JSON.parse(fs.readFileSync(process.env.LOOP_CONFIG,'utf8'));
if(process.argv.includes(cfg.host)){
 if(cfg.darwin){
  // The host's process questions take the macOS path (`ps` and `lsof` once per request), answered
  // from this /proc in the forms those tools print there; every call is logged with its reading.
  const rows=require(require('node:path').join(require('node:path').dirname(cfg.host),'process-row.cjs'));
  const DAYS=['Sun','Mon','Tue','Wed','Thu','Fri','Sat'],MONTHS=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  const two=n=>String(n).padStart(2,'0');
  // This start token as `ps -o lstart=` prints it in UTC: the macOS token reads back as the same digits.
  const lstart=seconds=>{const d=new Date(seconds*1000);return DAYS[d.getUTCDay()]+' '+MONTHS[d.getUTCMonth()]+' '+String(d.getUTCDate()).padStart(2,' ')
    +' '+two(d.getUTCHours())+':'+two(d.getUTCMinutes())+':'+two(d.getUTCSeconds())+' '+d.getUTCFullYear();};
  const ps=pids=>pids.map(pid=>{try{
    const uid=fs.statSync('/proc/'+pid).uid,text=fs.readFileSync('/proc/'+pid+'/stat','utf8'),f=text.slice(text.lastIndexOf(') ')+2).trim().split(/\s+/);
    const tty=Number(f[4]);
    return pid+' '+uid+' '+f[1]+' '+f[0]+'s '+(tty?(tty>>8&0xfff)+'/'+(tty&0xff):'??')+' '+lstart(Number(f[19]));
  }catch{return '';}}).join('\n');
  const lsof=pids=>pids.map(pid=>{try{
    const st=fs.statSync('/proc/'+pid+'/fd/0');
    return 'p'+pid+'\nf0\nt'+(st.isCharacterDevice()?'CHR':st.isFIFO()?'PIPE':'REG')+'\nn'+fs.readlinkSync('/proc/'+pid+'/fd/0');
  }catch{return '';}}).join('\n');
  // `cfg.hangFile` says `dead`: the tool does not answer, and the module's own runners give up on it as
  // on a real one; `slow`: it answers after 1.5 s.
  const mode=()=>{try{return fs.readFileSync(cfg.hangFile,'utf8');}catch{return '';}};
  const hung=()=>!!cfg.hangFile&&mode()!=='';
  const hang=answer=>mode()==='slow'?(rows.toolOutput('/bin/sleep',['1.5']),answer()):rows.toolOutput('/bin/sleep',['30']);
  const hangLater=answer=>mode()==='slow'?rows.toolOutputLater('/bin/sleep',['1.5']).then(answer):rows.toolOutputLater('/bin/sleep',['30']);
  const frames=stack=>String(stack).split('\n').slice(1).map(line=>line.trim().replace(/^at (?:async )?/,'').split(' ')[0]);
  let next=0;const reading=rows.reading;
  rows.reading=(options={})=>{
   const id=++next,created=frames(new Error().stack);
   const log=(tool,pids)=>fs.appendFileSync(cfg.rowsLog,JSON.stringify({reading:id,tool,pids,created,at:frames(new Error().stack)})+'\n');
   const answers=reading({...options,platform:'darwin',ps:pids=>{log('ps',pids);return hung()?hang(()=>ps(pids)):ps(pids);},
     lsof:pids=>{log('lsof',pids);return hung()?hang(()=>lsof(pids)):lsof(pids);},
     psLater:pids=>{log('ps',pids);return hung()?hangLater(()=>ps(pids)):Promise.resolve(ps(pids));},
     lsofLater:pids=>{log('lsof',pids);return hung()?hangLater(()=>lsof(pids)):Promise.resolve(lsof(pids));}});
   const row=answers.row;answers.row=pid=>{log('row',[pid]);return row(pid);};
   return answers;
  };
  const sameStart=rows.sameStart;rows.sameStart=(recorded,start)=>sameStart(recorded,start,'darwin');
 }
 const report=error=>fs.appendFileSync(cfg.diagnostic,String(error?.stack||error)+'\n');
 process.on('uncaughtException',report);process.on('unhandledRejection',report);
 const cp=require('node:child_process'),spawn=cp.spawn;
 cp.spawn=function(file,args,options){
  if(args?.some(arg=>String(arg).endsWith('/session_shell.py'))){const child=spawn(file,args,{...options,stdio:['pipe','pipe','pipe']});child.stderr.on('data',data=>fs.appendFileSync(cfg.diagnostic,data));return child;}
  return spawn(file,args,options);
 };
 process.env.HEARTING_SHELL_PYTHON=cfg.backend;
 if(cfg.fakeFleet){const pty=require('node-pty'),start=pty.spawn;
  pty.spawn=function(file,args,options){return args?.includes('--explorer')?start(cfg.python,[cfg.fakeFleet],options):start(file,args,options);};
 }
 let advance=0,releaseWrite;
 if(cfg.inputLatency){
  const now=performance.now.bind(performance);
  Object.defineProperty(performance,'now',{value:()=>now()+advance});
  if(cfg.inputLatency==='off'){
   const Module=require('node:module'),compile=Module.prototype._compile;
   Module.prototype._compile=function(source,file,...args){
    return compile.call(this,file===cfg.host?source+'\nenterLatency=()=>undefined;':source,file,...args);
   };
  }
  if(cfg.inputLatency==='reordered'){
   const write=fs.write,fd=Number(process.env.HEARTING_SHELL_PTY_FD);
   let attempts=0;
   fs.write=function(target,data,offset,callback){
    if(target!==fd||attempts===2)return write.apply(this,arguments);
    if(++attempts===1){
     advance+=16;
     setImmediate(()=>callback(Object.assign(Error('fixture retry'),{code:'EAGAIN'}),0));
     return;
    }
    return write(target,data,offset,(error,count)=>{releaseWrite=()=>callback(error,count);});
   };
  }
 }
 fs.writeFileSync(cfg.hostPidFile,String(process.pid));
 const inlet=net.createServer(socket=>{let raw='';socket.on('data',data=>{
  raw+=data;if(!raw.includes('\n'))return;
  const input=JSON.parse(raw.split('\n')[0]);
  if(cfg.inputLatency){
   advance+=input.advance||0;
   if(input.release){if(!releaseWrite)throw Error('write callback was not captured');releaseWrite();releaseWrite=undefined;}
   for(const batch of input.batches||[])process.stdin.emit('data',Buffer.from(batch,'base64'));
  }else process.stdin.emit('data',Buffer.from(input.batch,'base64'));
  socket.end('{}\n');
 });});
 inlet.listen(cfg.inlet);
}
"""

DRIVER=r"""
const fs=require('node:fs'),net=require('node:net'),path=require('node:path');
const pty=require('node-pty'),cfg=JSON.parse(fs.readFileSync(process.env.LOOP_CONFIG,'utf8'));
let raw='',alive=true,ended,child,barrier;
const sideTerm=['side-columns','side-left','state-border','late-route','startup-state','live-state','border-motion','border-motion-bottom','rule-motion','native-bg'].includes(cfg.scenario)?new (require('@xterm/headless').Terminal)({cols:cfg.columns||180,rows:cfg.rows||40,allowProposedApi:true}):null;
const PAINT_OPEN='\x1b[?2026h',PAINT_CLOSE='\x1b[?2026l';
class SynchronizedPaints {
 constructor(terminal){
   this.terminal=terminal;
   this.pending='';
   this.received=0;
   this.onPaint=null;
 }
 write(text){
   // The host brackets both full paints and animation beats. A PTY read may
   // split either delimiter, or put the next paint in the same read.
   this.pending+=text;
   let close;
   while((close=this.pending.indexOf(PAINT_CLOSE))!==-1){
     const end=close+PAINT_CLOSE.length;
     const output=this.pending.slice(0,end);
     this.pending=this.pending.slice(end);
     const open=output.indexOf(PAINT_OPEN);
     if(open===-1){this.terminal.write(output);continue;}
     const number=++this.received;
     // One xterm write per closing delimiter. Capture inside its parse callback,
     // before a later queued write can advance the screen.
     this.terminal.write(output,()=>this.onPaint?.(number,output.slice(open),performance.now()));
   }
 }
 sampleNumber(){
   // If a paint has started at the sampling instant, its own close is due.
   return this.received+Number(this.pending.includes(PAINT_OPEN));
 }
}
const paints=['live-state','border-motion','border-motion-bottom'].includes(cfg.scenario)?new SynchronizedPaints(sideTerm):null;
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
async function observed(read,timeout=6000){
 const deadline=performance.now()+timeout;
 do{
   const value=read();
   if(value!==undefined)return value;
   await sleep(2);
 }while(performance.now()<deadline);
 return null;
}
const listeners=[];
const exit=new Promise(resolve=>ended=resolve);
function waitFor(pattern){return new Promise((resolve,reject)=>{
 if(pattern.test(raw))return resolve();
 const item={pattern,resolve:()=>{clearTimeout(timer);resolve();}};
 const timer=setTimeout(()=>{const at=listeners.indexOf(item);if(at>=0)listeners.splice(at,1);reject(Error('native output unavailable '+pattern+', last output '+JSON.stringify(raw.slice(-1500))));},12000);
 listeners.push(item);
});}
function rpc(endpoint,data){return new Promise((resolve,reject)=>{
 const socket=net.connect(endpoint),timer=setTimeout(()=>{socket.destroy();reject(Error('control timeout'));},6000);let raw='';
 socket.on('error',error=>{clearTimeout(timer);reject(error);});
 socket.on('connect',()=>socket.write(JSON.stringify(data)+'\n'));
 socket.on('data',part=>{raw+=part;if(raw.includes('\n')){clearTimeout(timer);socket.end();resolve(JSON.parse(raw.split('\n')[0]));}});
});}
function existing(file){return new Promise((resolve,reject)=>{
 if(fs.existsSync(file))return resolve();
 const watch=fs.watch(path.dirname(file),()=>{if(fs.existsSync(file)){clearTimeout(timer);watch.close();resolve();}});
 const timer=setTimeout(()=>{watch.close();reject(Error('binding unavailable'));},12000);
 if(fs.existsSync(file)){clearTimeout(timer);watch.close();resolve();}
});}
// The host publishes its seat as '-' at start; the native's start hook then selects cfg.sid (12-13).
function selected(file){return new Promise((resolve,reject)=>{
 const end=Date.now()+12000;
 const check=()=>{
   try{if(JSON.parse(fs.readFileSync(file,'utf8')).sid===cfg.sid)return resolve();}catch{}
   if(Date.now()>end)return reject(Error('binding unselected'));
   setTimeout(check,20);
 };
 check();
});}
(async()=>{try{
 if(cfg.barrier)barrier=fs.openSync(cfg.barrier,fs.constants.O_RDWR|fs.constants.O_NONBLOCK);
 // `hideMemfd`: the launcher's Python has no os.memfd_create (as on macOS); everything else is the same.
 const entryArgs=[cfg.entry,'claude',cfg.python,cfg.fake,cfg.sid];
 child=pty.spawn(cfg.python,cfg.hideMemfd?['-c',"import os,runpy,sys;del os.memfd_create;sys.argv=sys.argv[1:];sys.path[0]=os.path.dirname(sys.argv[0]);runpy.run_path(sys.argv[0],run_name='__main__')",...entryArgs]:entryArgs,
    {cols:cfg.columns||130,rows:cfg.rows||30,cwd:cfg.project,env:{...process.env,TERM:'xterm-256color',HEARTING_SHELL_DIRECTORY:cfg.directory,
        HEARTING_SHELL_PYTHON:cfg.backend,NODE_PATH:process.env.NODE_PATH,LOOP_NATIVE_EXIT:cfg.exit_fifo,LOOP_UTILITIES:cfg.utilities,LOOP_HOOK_LOG:path.join(cfg.directory,'hooks.log'),NODE_OPTIONS:'--require '+cfg.launcher,
        ...(cfg.inputLatency?{LOOP_INPUT_LATENCY:'1'}:{}),
        ...(cfg.procStartForm?{LOOP_PROCSTART_FORM:cfg.procStartForm}:{}),
        ...(cfg.scenario==='herdr'||cfg.peer?{HERDR_ENV:'1',HERDR_PANE_ID:'private:p1',HERDR_BIN_PATH:'/private/herdr',HERDR_SOCKET_PATH:path.join(process.env.XDG_CONFIG_HOME||path.join(process.env.HOME,'.config'),'herdr','herdr.sock')}:{})}});
 child.onData(text=>{if(paints)paints.write(text);else if(sideTerm)sideTerm.write(text);raw+=text;if(raw.length>1024*1024)raw=raw.slice(-512*1024);
    for(let n=listeners.length-1;n>=0;n--)if(listeners[n].pattern.test(raw))listeners.splice(n,1)[0].resolve();});
 child.onExit(()=>{alive=false;ended();});
 await waitFor(/READY/);
 if(cfg.scenario==='herdr'){
   await waitFor(/\x1b\]2;OWN_NATIVE_TITLE\x07/);
   if(!fs.readFileSync('/proc/'+child.pid+'/environ').includes(Buffer.from('HERDR_AGENT=claude\0')))throw Error('foreground initial exec environment has no native hint');
 }
 const ack=Number(raw.match(/ACK_MS=([0-9.]+)/)[1]);
 if(cfg.scenario==='startup-model')await waitFor(/NATIVE_SELECTED_MODEL/);
 if(barrier!==undefined){fs.writeSync(barrier,Buffer.from('1'));fs.closeSync(barrier);barrier=undefined;}
 await existing(cfg.hostPidFile);const hostPID=Number(fs.readFileSync(cfg.hostPidFile,'utf8'));
 const file=path.join(cfg.registry,'claude','session-shell-'+hostPID+'.json');
 await existing(file);await selected(file);
 // A published identity is not yet a completed display/readiness observation.
 await waitFor(/project\/|(?:\]|REPO)(?:\x1b\[[0-9;]*m)* +(?:\x1b\[[0-9;]*m)*project/);
 if(cfg.inputLatency){
   const assert=require('node:assert/strict'),{execFileSync}=require('node:child_process');
   const pin=JSON.parse(fs.readFileSync(file,'utf8'));
   const read=async()=> (await rpc(pin.socket,{...pin,op:'input-latency'})).input_latency;
   const send=(...batches)=>rpc(cfg.inlet,{batches:batches.map(s=>Buffer.from(s).toString('base64'))});
   const step=advance=>rpc(cfg.inlet,{advance});
   const signalNative=value=>{
     const fd=fs.openSync(cfg.exit_fifo,fs.constants.O_WRONLY|fs.constants.O_NONBLOCK);
     try{fs.writeSync(fd,value);}finally{fs.closeSync(fd);}
   };
   const enabled=cfg.inputLatency!=='off',reordered=cfg.inputLatency==='reordered';
   const empty=await read();
   assert.equal(empty.metrics.write_call_ms.n,0);
   assert.equal(empty.metrics.write_call_ms.p50,null);
   const stale=await rpc(pin.socket,{...pin,incarnation:'stale',op:'input-latency'});
   assert.equal(stale.ok,false);assert.equal(stale.input_latency,undefined);
   child.write('a');
   await waitFor(/LATENCY_FIRST_OUTPUT/);
   signalNative('P');
   await waitFor(/LATENCY_NATIVE_ROW/);
   if(reordered){
     assert.equal((await read()).metrics.write_callback_ms.n,0);
     await rpc(cfg.inlet,{release:true});
   }
   const names=fs.readdirSync(cfg.directory).sort();
   const body='import json,sys;sys.path.insert(0,sys.argv[1]);import session_shell as s;print(json.dumps(s.input_latency("claude",sys.argv[2])))';
   const sample=JSON.parse(execFileSync(cfg.python,['-B','-c',body,cfg.utilities,cfg.sid],{encoding:'utf8'}));
   assert.deepEqual(fs.readdirSync(cfg.directory).sort(),names);
   assert.deepEqual(sample,await read());assert.ok(Buffer.byteLength(JSON.stringify(sample))<=1024);
   assert.equal(sample.metrics.input_to_frame_ms.n,Number(enabled));
   assert.equal(sample.counts.multiple_output,Number(enabled));
   if(reordered){
     assert.equal(sample.counts.output_before_callback,1);
     assert.ok(sample.metrics.write_call_ms.p50>=16);
     assert.equal(sample.metrics.first_output_lower_ms.p95,0.125);
   }
   await step(70);
   await send('b','c','d');
   await send('\x1b[200~','p','\x1b[201~','한','xy','\x1b[I','\x1b[A','\r');
   await step(70);
   child.write('n');
   await waitFor(/LATENCY_NO_ROW/);
   const withoutFrame=await read();
   if(enabled){
     assert.equal(withoutFrame.counts.candidates,3);
     assert.equal(withoutFrame.counts.overlap,1);
     assert.equal(withoutFrame.counts.rate_limited,1);
     assert.equal(withoutFrame.counts.excluded_input,9);
     assert.equal(withoutFrame.metrics.first_output_lower_ms.n,2);
     assert.equal(withoutFrame.metrics.input_to_frame_ms.n,1);
   }
   await step(2000);
   const expired=await read();
   assert.equal(expired.counts.expired,Number(enabled));
   assert.equal(expired.counts.frame_missing,Number(enabled));
   child.write('t');
   await waitFor(/LATENCY_STREAM_END/);
   const switched=await read();
   assert.equal(switched.counts.transition,Number(enabled));
   assert.equal(switched.metrics.input_to_frame_ms.n,Number(enabled));
   signalNative('Q');await waitFor(/LATENCY_PARITY_[01]_\d+!/);
   const [,equality,bytes]=raw.match(/LATENCY_PARITY_([01])_(\d+)!/);
   signalNative('S');await waitFor(/LATENCY_SELECTED/);
   assert.equal((await read()).counts.candidates,0);
   if(enabled){
     await send('x');
     assert.equal((await read()).counts.events,1);
   }
   await step(60000);
   assert.deepEqual(await read(),empty);
   console.log(JSON.stringify({sample,expired,switched,bytes:Number(bytes),equal:equality==='1'}));
   return;
 }
 if(cfg.scenario==='retire-keys'){
   // The atomic check-and-send: an untouched empty composer takes the key in
   // the same turn it is checked; a draft typed since the last look refuses
   // it and nothing reaches the native.
   const assert=require('node:assert/strict');
   const pin=JSON.parse(fs.readFileSync(file,'utf8'));
   const status=async()=>(await rpc(pin.socket,{...pin,op:'status'}));
   const sendKeys=async(epoch,ref,deadline_ms)=>(await rpc(pin.socket,{...pin,op:'retire-keys',ref,epoch,deadline_ms,keys:[{op:'send-keys',value:'ctrl+d'}]}));
   const first=await status();
   assert.equal(first.empty,true);
   assert.equal(first.retire_deadline,true);
   const expired=await sendKeys(first.epoch,'retire-test-expired',Number(process.hrtime.bigint()/1000000n)-1);
   assert.equal(expired.refused,'retire-deadline');
   assert.equal(expired.not_started,true);
   assert.equal((await status()).epoch,first.epoch);
   assert.equal((await sendKeys(first.epoch,'retire-test-1')).ok,true);
   assert.equal((await sendKeys(first.epoch,'retire-test-1')).duplicate,true);
   child.write('\r');
   await waitFor(/DONE_/);
   const nativeRead=async bytes=>{
     const read=()=>fs.readFileSync(cfg.exit_fifo+'.read','latin1');
     await observed(()=>read()===bytes?true:undefined);
     assert.equal(read(),bytes);
   };
   await nativeRead('\x04\r');  // one exit key: the duplicate sent none
   // The draft has to stand at the native before the window is asked about it: a status answered
   // before the host took the key carries the old epoch, and the retire sent on it is refused for
   // that ('epoch'), or, arriving first, is accepted.
   child.write('x');
   await nativeRead('\x04\rx');
   const drafted=await status();
   const refused=await sendKeys(drafted.epoch,'retire-test-2');
   assert.equal(refused.ok,false);
   child.write('\r');
   await waitFor(/DONE_x/);
   assert.ok(!raw.includes('DONE_x\x04'),'refused key reached the native');
   await nativeRead('\x04\rx\r');
   // After the exit keys, the window must no longer read idle-and-empty:
   // status stops claiming a deliverable window and a fresh inject is refused.
   const afterExit=await status();
   assert.equal(afterExit.empty,false);
   assert.notEqual(afterExit.hold,'');
   const injected=await rpc(pin.socket,{...pin,op:'inject',ref:'retire-after-exit',epoch:afterExit.epoch,claim:'retire-test'});
   assert.equal(injected.ok,false);
   await nativeRead('\x04\rx\r');
   console.log(JSON.stringify({sent:true,duplicate:true,refused:refused.refused||refused.reason}));
   return;
 }
 const startup={};
 if(cfg.scenario==='startup-state'){
   // No key, no status request (which would run the readiness observation): the
   // border's word right after start comes from the native's own session record.
   const word=()=>{for(let y=0;y<sideTerm.rows;y++){const m=(sideTerm.buffer.active.getLine(sideTerm.buffer.active.viewportY+y)?.translateToString()||'').match(/┌ ([⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏●◑]) /);if(m)return m[1]==='●'?'idle':m[1]==='◑'?'waiting':'running';}return '';};
   const began=Date.now();
   while(Date.now()-began<8000&&!startup.word){await new Promise(resolve=>sideTerm.write('',resolve));startup.word=word();if(!startup.word)await new Promise(resolve=>setTimeout(resolve,20));}
   startup.ms=Date.now()-began;
 }
 const liveState={};let stall=null;
 if(cfg.scenario==='live-state'){
   // Spec 11-12 rule 6: how soon the panel's own state follows the native screen.
   // Times are taken where they happen: a native marker when its bytes reach this
   // terminal, the state when xterm has parsed the first complete paint showing it.
   const word=()=>{for(let y=0;y<sideTerm.rows;y++){const m=(sideTerm.buffer.active.getLine(sideTerm.buffer.active.viewportY+y)?.translateToString()||'').match(/┌ ([⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏●◑]) /);if(m)return m[1]==='●'?'idle':m[1]==='◑'?'waiting':'running';}return '';};
   const now=()=>performance.now(),states=[],markers=[];
   paints.onPaint=(_number,_paint,at)=>states.push({name:word(),at});
   let tail='';
   child.onData(text=>{
     const input=tail+text,at=now();
     for(const m of input.matchAll(/LIVE_(?:BUSY|IDLE|FORM|MENU|FOREIGN)_\d/g)){
       if(m.index+m[0].length>tail.length)markers.push({name:m[0],at});
     }
     tail=input.slice(-'LIVE_FOREIGN_0'.length);
   });
   const firstAfter=async (events,name,after)=>(await observed(()=>events.find(event=>event.name===name&&event.at>=after)))?.at??null;
   const until=(name,after)=>firstAfter(states,name,after);
   const shown=async (name,after)=>{
     const at=await firstAfter(markers,name,after);
     if(at===null)throw Error('never shown '+name);
     return at;
   };
   const window=async began=>{
     const end=began+400;
     await sleep(Math.max(0,end-now()));
     const before=states.findLast(frame=>frame.at<began);
     return [before,...states.filter(frame=>frame.at>=began&&frame.at<end)].filter(Boolean);
   };
   const send=text=>rpc(cfg.inlet,{batch:Buffer.from(text+'\r').toString('base64')});
   const since=(a,b)=>a===null?null:a-b;
   for(const key of ['submit','busy','idle','waiting','approve','approveIdle'])liveState[key]=[];
   liveState.false_running=0;liveState.false_back=[];liveState.false_waiting=0;liveState.foreign_changed=0;
   // One ordinary turn first (in-process events), so every version starts from idle.
   const warm=now();await send('warm');await waitFor(/DONE_warm/);
   if(await until('idle',warm)===null)throw Error('never idle before the turns');
   for(let n=0;n<10;n++){
     const turn=now();await send('live-turn-'+n);
     const running=await until('running',turn);
     liveState.submit.push(since(running,turn));liveState.busy.push(since(running,await shown('LIVE_BUSY_'+n,turn)));
     liveState.idle.push(since(await until('idle',running??turn),await shown('LIVE_IDLE_'+n,turn)));

     const permission=now();await send('live-perm-'+n);await shown('LIVE_BUSY_'+n,permission);
     const form=await shown('LIVE_FORM_'+n,permission);
     liveState.waiting.push(since(await until('waiting',permission),form));
     if(states.at(-1)?.name!=='waiting')throw Error('no completed waiting border before approval '+n);
     const approval=now();await send('live-yes-'+n);
     const approved=await until('running',approval);
     liveState.approve.push(since(approved,approval));
     liveState.approveIdle.push(since(await until('idle',approved??approval),await shown('LIVE_IDLE_'+n,approval)));

     // An Enter the native does not take as a prompt: the panel must not claim a turn.
     const menu=now();await send('live-menu-'+n);await shown('LIVE_MENU_'+n,menu);
     const menuFrames=await window(menu);
     if(menuFrames.some(frame=>frame.name==='waiting'))liveState.false_waiting++;
     const wrong=menuFrames.find(frame=>frame.name==='running');
     if(wrong){
       liveState.false_running++;
       const back=menuFrames.find(frame=>frame.at>wrong.at&&frame.name==='idle');
       if(back)liveState.false_back.push(Math.round(back.at-wrong.at));
     }
     await sleep(400);
     // A record of another session or process (review R5): the panel keeps its state.
     const foreign=now();await send('live-foreign-'+n);await shown('LIVE_FOREIGN_'+n,foreign);
     if((await window(now())).some(frame=>frame.name!=='idle'))liveState.foreign_changed++;
     await sleep(350);
   }
   await sleep(2000);   // the last hooks land 1.5 s late
   liveState.hooks=fs.existsSync(path.join(cfg.directory,'hooks.log'))?fs.readFileSync(path.join(cfg.directory,'hooks.log'),'utf8').trim().split('\n').map(line=>JSON.parse(line)):[];
 }
 if(!['initial','startup-state','live-state'].includes(cfg.scenario)){
   await rpc(cfg.inlet,{batch:Buffer.from('warm\r').toString('base64')});await waitFor(/DONE_warm/);
 }
 if(cfg.scenario==='mixed'){
   await rpc(cfg.inlet,{batch:Buffer.from('second\rdraft').toString('base64')});await waitFor(/DONE_second/);
 }else if(cfg.scenario==='child'){
   await rpc(cfg.inlet,{batch:Buffer.from('spawn-child\r').toString('base64')});await waitFor(/DONE_spawn-child/);
 }else if(cfg.scenario==='stall'){
   // Process tools that do not answer (`dead`) or answer after 1.5 s (`slow`): how long the host stops
   // passing typed input on (a line that sends no hook) and answering a second status request while a
   // first one waits on its tool. (A connection idle for 2 s is closed by the host, as before.)
   const pin=JSON.parse(fs.readFileSync(file,'utf8'));
   const phase=async mode=>{
     fs.writeFileSync(cfg.hangFile,mode);
     const began=performance.now(),at=()=>Math.round(performance.now()-began);
     const answered=call=>call.then(()=>({ms:at(),ok:true}),()=>({ms:at(),ok:false}));
     const first=answered(rpc(pin.socket,{...pin,op:'status'}));
     await sleep(50);
     const typed=at();
     rpc(cfg.inlet,{batch:Buffer.from('PEER_NO_CALLBACK '+mode+'\r').toString('base64')}).catch(()=>{});
     const second=answered(rpc(pin.socket,{...pin,op:'status'}));
     await waitFor(new RegExp('DONE_PEER_NO_CALLBACK '+mode));
     const input=at()-typed,[a,b]=await Promise.all([first,second]);
     fs.rmSync(cfg.hangFile);
     return {input_ms:input,first_ms:a.ms,first_answered:a.ok,second_ms:b.ms-typed,second_answered:b.ok};
   };
   stall={dead:await phase('dead'),slow:await phase('slow')};
 }else if(cfg.scenario==='form'){
   await rpc(cfg.inlet,{batch:Buffer.from('form\r').toString('base64')});await waitFor(/Do you want to proceed/);
 }else if(cfg.scenario==='unpainted-draft'){
   await rpc(cfg.inlet,{batch:Buffer.from('unpainted draft').toString('base64')});
 }else if(cfg.scenario==='missing-callback'||cfg.scenario==='missing-callback-enter'){
   const cp=require('node:child_process');
   // Each case leaves its delivery unreceipted on purpose. Give the independent
   // cases distinct senders so they do not share an unresolved delivery.
   const body="import json,sys;sys.path.insert(0,"+JSON.stringify(cfg.utilities)+");import session_shell as s;s.registry_root();p=s._peer_message();text,ref=p.prepare_peer_message('PEER_NO_CALLBACK '+sys.argv[2],{'harness':'codex','session_id':'synthetic-sender-'+sys.argv[2]},{'harness':'claude','session_id':sys.argv[1]},defer=True);print(json.dumps(s.deliver_pending(ref,'claude',sys.argv[1])))";
   const sent=JSON.parse(cp.execFileSync(cfg.python,['-c',body,cfg.sid,path.basename(cfg.directory)],{env:{...process.env},encoding:'utf8'}));
   if(!sent.ok)throw Error('synthetic admission failed '+JSON.stringify(sent));
   if(cfg.scenario==='missing-callback-enter'){
     // Typed at the terminal itself: while the host releases the delivery it pauses its input, and a
     // key put in through the inlet ignores that pause and is left in the already emptied hold file.
     child.write('held human\r');await waitFor(/DONE_held human/);
   }else{
     await rpc(cfg.inlet,{batch:Buffer.from('held human').toString('base64')});await waitFor(/PEER_NO_CALLBACK/);
   }
 }
 if(cfg.scenario==='block-focus'||cfg.scenario==='block-focus-batch'){
   const file=path.join(cfg.registry,'claude','session-shell-'+hostPID+'.json');
   const pinned=JSON.parse(fs.readFileSync(file,'utf8'));
   await rpc(cfg.inlet,{batch:Buffer.from('\x1d').toString('base64')});
   if(!(await rpc(pinned.socket,{...pinned,op:'status'})).focused)throw Error('block focus missing');
   await rpc(cfg.inlet,{batch:Buffer.from('123\t').toString('base64')});
   await rpc(cfg.inlet,{batch:Buffer.from('\x1d').toString('base64')});
   const restored=await rpc(pinned.socket,{...pinned,op:'status'});
   if(restored.focused)throw Error('block focus retained');
   if(!restored.empty)throw Error('block-only keys poisoned the native submitted frontier');
   await rpc(cfg.inlet,{batch:Buffer.from('r1w2f3\r').toString('base64')});await waitFor(/DONE_r1w2f3/);
   if(/DONE_123/.test(raw))throw Error('focused keys leaked into native');
   if(cfg.scenario==='block-focus-batch'){await rpc(cfg.inlet,{batch:Buffer.from('\x1d123\t\x1dBATCH_PRESERVED\r').toString('base64')});await waitFor(/DONE_BATCH_PRESERVED/);}
 }
 if(cfg.scenario==='native-escape-focus'){
   const file=path.join(cfg.registry,'claude','session-shell-'+hostPID+'.json');
   const pinned=JSON.parse(fs.readFileSync(file,'utf8'));
   await rpc(cfg.inlet,{batch:Buffer.from('\x1b').toString('base64')});
   await rpc(cfg.inlet,{batch:Buffer.from('\x1d').toString('base64')});
   if(!(await rpc(pinned.socket,{...pinned,op:'status'})).focused)throw Error('native Escape blocked the following block focus');
   await rpc(cfg.inlet,{batch:Buffer.from('\x1d').toString('base64')});
 }
 if(cfg.scenario==='side-columns'){
   await rpc(cfg.inlet,{batch:Buffer.from('side-unicode\r').toString('base64')});await waitFor(/🙂/);
   await new Promise(r=>setTimeout(r,100));await new Promise(r=>sideTerm.write('',r));
   const line=sideTerm.buffer.active.getLine(2);
   if(line.getCell(140).getChars()!=='│'||[138,139].some(x=>line.getCell(x).getChars().trim()))throw Error('side panel moved with native Unicode width');
 }
 if(cfg.scenario==='side-left'){
   // The same panel at the left: native keeps its column count and moves right.
   await rpc(cfg.inlet,{batch:Buffer.from('geometry-left\r').toString('base64')});await waitFor(/GEOMETRY_geometry-left_138x40/);
   await new Promise(r=>setTimeout(r,100));await new Promise(r=>sideTerm.write('',r));
   const row=y=>sideTerm.buffer.active.getLine(y).translateToString(true);
   // Spec rule 49 (a): the gear stands on the panel's last row inside, the fold button `▾` at its right end, in a left panel too.
   if(!row(0).startsWith('┌')||row(0).slice(0,40).includes('⚙')||row(0)[39]!=='┐')throw Error('left panel frame moved: '+row(0));
   if(!/⚙   ▾ │$/.test(row(38).slice(0,40)))throw Error('left panel last row: '+row(38));
   if(row(1).slice(40,42).trim()||!/^DONE_geometry-left/.test(row(1).slice(42))&&!/DONE_geometry-left/.test(row(0).slice(42)))throw Error('native area not beside the left panel: '+row(0)+'|'+row(1));
   if(/⚙/.test(row(38).slice(42)))throw Error('panel painted twice');
   // #1586 review follow-up 7, spec rule 49 (c): folded, a left panel's strip stands under the native
   // area, which takes the whole width again from the first column (one row fewer, 11-15: the strip is
   // one row): a press in the native area reaches the native at the same column, a press on the strip
   // opens the panel.
   const pinnedLeft=JSON.parse(fs.readFileSync(path.join(cfg.registry,'claude','session-shell-'+hostPID+'.json'),'utf8'));
   await rpc(pinnedLeft.socket,{...pinnedLeft,op:'panel',expanded:false});
   await rpc(cfg.inlet,{batch:Buffer.from('mouse-on\r').toString('base64')});await waitFor(/DONE_mouse-on/);
   await rpc(cfg.inlet,{batch:Buffer.from('geometry-strip\r').toString('base64')});await waitFor(/GEOMETRY_geometry-strip_180x39/);
   await rpc(cfg.inlet,{batch:Buffer.from('\x1b[<0;12;5M\x1b[<0;12;5mMOUSE_AT\r').toString('base64')});
   await waitFor(/NATIVE_ESC_\^\[<0;12;5M\^\[<0;12;5mMOUSE_AT/);
   await rpc(cfg.inlet,{batch:Buffer.from('\x1b[<0;4;40M\x1b[<0;4;40m').toString('base64')});await new Promise(r=>setTimeout(r,150));
   await rpc(cfg.inlet,{batch:Buffer.from('geometry-opened\r').toString('base64')});await waitFor(/GEOMETRY_geometry-opened_138x40/);
 }
 if(cfg.scenario==='side-layout'){
   await rpc(cfg.inlet,{batch:Buffer.from('geometry1\r').toString('base64')});await waitFor(/GEOMETRY_geometry1_138x40/);
   const press=async(x,y)=>{await rpc(cfg.inlet,{batch:Buffer.from(`\x1b[<0;${x};${y}M\x1b[<0;${x};${y}m`).toString('base64')});await new Promise(r=>setTimeout(r,80));};
   const geometry=async(name,size)=>{await rpc(cfg.inlet,{batch:Buffer.from(name+'\r').toString('base64')});await waitFor(new RegExp('GEOMETRY_'+name+'_'+size));};
   const resize=async(c,r)=>{child.resize(c,r);await new Promise(r=>setTimeout(r,80));};
   const pinnedFold=JSON.parse(fs.readFileSync(path.join(cfg.registry,'claude','session-shell-'+hostPID+'.json'),'utf8'));
   // A preview can repaint the gear behind the still open popup. Wait for the actual key owner.
   const editorClosed=async()=>{
     const deadline=performance.now()+6000;
     do{
       const status=await rpc(pinnedFold.socket,{...pinnedFold,op:'status'});
       if(status.ok&&status.focused===false)return;
       await sleep(20);
     }while(performance.now()<deadline);
     throw Error('settings still owns input');
   };
   // Spec rule 49 (d): where the open panel would leave the native under 60 columns it folds by
   // itself into the strip under the native area (the native keeps the whole width, one row
   // fewer: rule 49 (c), 11-15), and it opens again three columns past it.
   await resize(102,24);await geometry('geometry2','60x24');
   await resize(101,24);await geometry('geometry2a','101x23');
   await resize(104,24);await geometry('geometry2b','104x23');
   await resize(105,24);await geometry('geometry2c','63x24');
   await resize(80,24);await geometry('geometry2d','80x23');
   await resize(180,40);await geometry('geometry3','138x40');
   // The fold button `▾` (the last row inside, three cells right of the gear) folds by hand; a hand fold stays folded when wider.
   await press(178,39);await geometry('geometry4','180x39');
   await resize(200,40);await geometry('geometry5','200x39');
   // Any cell of the strip (the window's last row, 11-15) opens it.
   await press(198,40);await geometry('geometry6','158x40');
   // Opened by hand it stays open however the window is resized: beside while the native keeps 48
   // columns (here where it would fold by itself), under the native area narrower, and beside
   // again once the width returns.
   await resize(100,40);await geometry('geometry7','58x40');
   await resize(89,40);await geometry('geometry8','89x(?:[1-9]|[1-3]\\d)(?!\\d)');
   // The bottom panel opens the same centered overlay. A resize keeps its search and
   // draft. Esc from search returns to the list, and cancellation leaves the width alone.
   raw='';await press(83,39);await waitFor(/Layout & size|배치와 크기/);
   raw='';await rpc(cfg.inlet,{batch:Buffer.from('/side_width\r+').toString('base64')});
   await waitFor(/41(?: cols|열)/);
   raw='';await resize(112,40);await waitFor(/41(?: cols|열)/);
   raw='';await rpc(cfg.inlet,{batch:Buffer.from('\x1b').toString('base64')});await waitFor(/OpenCode/);
   raw='';await rpc(cfg.inlet,{batch:Buffer.from('\x1b').toString('base64')});await editorClosed();
   await geometry('geometry9','70x40');
   // A window of nine cells or fewer leaves the native a cell, and the open panel stands beside
   // again once the window widens.
   child.resize(9,40);await new Promise(r=>setTimeout(r,150));
   child.resize(180,40);await new Promise(r=>setTimeout(r,80));await geometry('geometry10','138x40');
   // #1586 review follow-up 6: folding by hand while the settings editor is open closes the
   // editor first; the strip stands and the keys reach the native.
   raw='';await press(174,39);await waitFor(/Layout & size|배치와 크기/);
   await rpc(pinnedFold.socket,{...pinnedFold,op:'panel',expanded:false});await new Promise(r=>setTimeout(r,150));
   await geometry('geometry11','180x39');
   const after=await rpc(pinnedFold.socket,{...pinnedFold,op:'status'});
   if(after.expanded!==false||after.focused!==false)throw Error('the editor outlived the fold '+JSON.stringify(after));
   await press(177,40);await geometry('geometry12','138x40');
   // #1586 review follow-up 3: a width set in the settings editor counts as opening the panel by
   // hand (as a drag does): applying a wider panel that would fold keeps it open, at the next
   // window width too.
   await resize(106,40);await geometry('geometry13','64x40');
   raw='';await press(100,39);await waitFor(/Layout & size|배치와 크기/);
   raw='';await rpc(cfg.inlet,{batch:Buffer.from('\r\x1b[B\x1b[B++++++s').toString('base64')});await editorClosed();
   await geometry('geometry14','58x40');
   await resize(107,40);await geometry('geometry15','59x40');
 }
 if(cfg.scenario==='fleet-modal'){
   await rpc(cfg.inlet,{batch:Buffer.from('\x1df').toString('base64')});await waitFor(/OWN_FLEET_READY/);
   // The open explorer holds the outer keys: the screen answer says the native cells are not their target.
   const pinned=JSON.parse(fs.readFileSync(path.join(cfg.registry,'claude','session-shell-'+hostPID+'.json'),'utf8'));
   const during=await rpc(pinned.socket,{...pinned,op:'screen'});
   if(!during.ok||during.focused!==true)throw Error('Fleet explorer key owner missing from screen '+JSON.stringify({ok:during.ok,focused:during.focused}));
   await rpc(cfg.inlet,{batch:Buffer.from('\x1b').toString('base64')});
   await rpc(cfg.inlet,{batch:Buffer.from('[A\x1b[200~PASTE\x1dTAIL\x1b[201~').toString('base64')});
   await rpc(cfg.inlet,{batch:Buffer.from('\x1dAFTER_FLEET\r').toString('base64')});
   await waitFor(/DONE_AFTER_FLEET/);
   const got=fs.readFileSync(cfg.fleetRead);
   if(!got.includes(Buffer.from('\x1b[A\x1b[200~PASTE\x1dTAIL\x1b[201~')))throw Error('Fleet CSI/paste leaked or lost');
   if(got.includes(Buffer.from('AFTER_FLEET')))throw Error('native suffix remained in Fleet');
 }
 if(cfg.scenario==='action-display'||cfg.scenario==='answer-display'){
   await rpc(cfg.inlet,{batch:Buffer.from(cfg.scenario==='answer-display'?'\x1d1\r':'\x1dw').toString('base64')});
   await existing(cfg.actionReady);
   const value=JSON.parse(fs.readFileSync(cfg.routeCache,'utf8'));value.observed_at=Date.now()/1000;value.route_status['claude\0'+cfg.sid]='route 1 · DURING_ACTION';value.route_sessions['claude\0'+cfg.sid]=Date.now()/1000;
   fs.writeFileSync(cfg.routeCache+'.new',JSON.stringify(value),{mode:0o600});fs.renameSync(cfg.routeCache+'.new',cfg.routeCache);
   await waitFor(/DURING_ACTION/);
   const gate=fs.openSync(cfg.actionGate,fs.constants.O_RDWR|fs.constants.O_NONBLOCK);fs.writeSync(gate,Buffer.from('1'));fs.closeSync(gate);
   await waitFor(cfg.scenario==='answer-display'?/ANSWER_DONE/:/ACTION_DONE/);
   await rpc(cfg.inlet,{batch:Buffer.from('\x1dAFTER_ACTION\r').toString('base64')});await waitFor(/DONE_AFTER_ACTION/);
 }
 const peer=[];
 if(cfg.peer){
   // peer-steward prompt from an unrelated process, addressed only by Hearting records.
   const cp=require('node:child_process');
   const tags=JSON.parse(fs.readFileSync(cfg.tags,'utf8')).assignments.filter(row=>row.session_id===cfg.sid);
   for(const [label,target,extra] of cfg.peer.targets){
     const address=target==='TAG'?'['+tags[0].tag+']':target;
     const body='PEER_HELLO_'+label+'_'+cfg.peer.round;
     const out=cp.execFileSync(cfg.python,[cfg.audit,cfg.peerCount+'-'+label,cfg.steward,'prompt',address,body],
       {env:{...process.env,PATH:cfg.peer.path,...(extra||{})},encoding:'utf8'});
     const count=JSON.parse(fs.readFileSync(cfg.peerCount+'-'+label,'utf8'));
     const row={label,address,receipt:out.trim().split('\n').pop(),...count};
     if(/prompted=queued/.test(row.receipt)&&/via=session-shell/.test(row.receipt)&&cfg.peer.expectInput){
       await waitFor(new RegExp('DONE_'+body));row.typed=true;
     }
     peer.push(row);
   }
   const log=cfg.peer.herdrLog&&fs.existsSync(cfg.peer.herdrLog)?fs.readFileSync(cfg.peer.herdrLog,'utf8'):'';
   peer.push({herdr_calls:log.split('\n').filter(Boolean).length});
 }
 const displayLag=[],stateLag=[],stateColors=[];
 if(cfg.scenario==='state-border'){
   // The border's own state word, read from the painted top border, and the color
   // of the border's own corner cell painted with it (spec rule 25).
   const border=()=>{for(let y=0;y<sideTerm.rows;y++){const m=(sideTerm.buffer.active.getLine(sideTerm.buffer.active.viewportY+y)?.translateToString()||'').match(/┌ ([⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏●◑]) /);if(m)return m[1]==='●'?'idle':m[1]==='◑'?'waiting':'running';}return '';};
   const corner=()=>{for(let y=0;y<sideTerm.rows;y++){const line=sideTerm.buffer.active.getLine(sideTerm.buffer.active.viewportY+y),x=(line?.translateToString()||'').indexOf('┌');if(x>=0){const c=line.getCell(x);return c.getFgColorMode()+':'+c.getFgColor()+(c.isDim()?':dim':'');}}return '';};
   const until=async(word,began)=>{while(Date.now()-began<4000){await new Promise(resolve=>sideTerm.write('',resolve));if(border()===word)return Date.now()-began;await new Promise(resolve=>setTimeout(resolve,20));}throw Error('the border never showed '+word+' (shows '+border()+')');};
   await until('idle',Date.now());stateColors.push(['idle',corner()]);
   // Every projection from here waits on a held backend: only the event itself can repaint.
   fs.writeFileSync(cfg.hold,'1');
   for(const [line,word] of [['turn-open','running'],['turn-close','idle']]){
     const began=Date.now();await rpc(cfg.inlet,{batch:Buffer.from(line+'\r').toString('base64')});
     stateLag.push(await until(word,began));stateColors.push([word,corner()]);
   }
 }
 const lateRoute={};
 if(cfg.scenario==='late-route'){
   const write=(title,state)=>{const value=JSON.parse(fs.readFileSync(cfg.routeCache,'utf8'));value.observed_at=Date.now()/1000;
     value.route_panels['claude\0'+cfg.sid]=[{id:'rt-late',title,state,kind:state,stages:[{name:'inline',st:state==='working'?'active':'done'}]}];
     fs.writeFileSync(cfg.routeCache+'.new',JSON.stringify(value),{mode:0o600});fs.renameSync(cfg.routeCache+'.new',cfg.routeCache);};
   const lines=()=>Array.from({length:sideTerm.rows},(_,y)=>sideTerm.buffer.active.getLine(sideTerm.buffer.active.viewportY+y)?.translateToString()||'').join('\n');
   // The route row's own mark: a running route's turns on the shared beat; one that
   // claims nothing stands still (the frame follows the session, spec rule 25).
   const mark=()=>(lines().match(/([⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏●✕✓◌·]) ROUTE_[A-Z]+/)||[])[1]||'';
   const turns=async()=>{const seen=new Set();for(let n=0;n<6;n++){await new Promise(resolve=>sideTerm.write('',resolve));seen.add(mark());await new Promise(resolve=>setTimeout(resolve,120));}return seen.size>1;};
   const until=async(test,what)=>{for(let n=0;n<800;n++){await new Promise(resolve=>sideTerm.write('',resolve));if(await test())return;await new Promise(resolve=>setTimeout(resolve,25));}throw Error('never '+what+'\n'+lines());};
   const pinned=JSON.parse(fs.readFileSync(file,'utf8'));
   write('ROUTE_OLD','working');await until(()=>/ROUTE_OLD/.test(lines()),'the first route');
   lateRoute.working=await turns();
   // The next projection is computed and then held past every host limit; the
   // newer record lands while it is held, so its own projection queues behind.
   fs.writeFileSync(cfg.hold,'1');write('ROUTE_MID','working');
   await until(()=>fs.existsSync(cfg.held),'a held projection');
   write('ROUTE_NEW','done');
   await until(async()=>(await rpc(pinned.socket,{...pinned,op:'status'})).projection_state==='unavailable','an unavailable projection');
   // Unrefreshed for long, the route row stops claiming its working state.
   await until(async()=>!(await turns()),'a route mark that no longer turns');
   lateRoute.stale=await turns();lateRoute.staleText=/ROUTE_(?:OLD|MID)/.test(lines());
   const gate=fs.openSync(cfg.holdGate,fs.constants.O_RDWR|fs.constants.O_NONBLOCK);fs.writeSync(gate,Buffer.from('1'));fs.closeSync(gate);
   await until(()=>/ROUTE_NEW/.test(lines()),'the newest route after the late reply');
   await until(async()=>(await rpc(pinned.socket,{...pinned,op:'status'})).projection_state==='current','a current projection');
   lateRoute.done=mark();lateRoute.final=lines().match(/ROUTE_[A-Z]+/g);
 }
 // Registry publication precedes the first complete display observation.
 if(cfg.scenario==='display')await waitFor(/project\/|(?:\]|REPO)(?:\x1b\[[0-9;]*m)* +(?:\x1b\[[0-9;]*m)*project/);
 if(cfg.scenario==='display')for(let index=0;index<4;index++){
   const title='event-title-'+index,before=process.hrtime.bigint();
   const projection=JSON.parse(fs.readFileSync(cfg.routeCache,'utf8'));projection.observed_at=Date.now()/1000;projection.route_status['claude\0'+cfg.sid]='route 1 · '+title;projection.route_sessions['claude\0'+cfg.sid]=Date.now()/1000;
   fs.writeFileSync(cfg.routeCache+'.new',JSON.stringify(projection),{mode:0o600});fs.renameSync(cfg.routeCache+'.new',cfg.routeCache);
   await waitFor(new RegExp(title));displayLag.push(Number(process.hrtime.bigint()-before)/1e6);
 }
 const borderMotion={};
 if(cfg.scenario==='border-motion'||cfg.scenario==='border-motion-bottom'){
   // Spec E9 rule 47 (d) (11-14): while the session runs, an arc goes round the panel's outer
   // frame on the spinner's beat, and a beat sends only the frame's changed cells; a wait breathes
   // the frame red; idle, nothing is sent. Beside the native area and under it alike.
   const bottom=cfg.scenario==='border-motion-bottom';
   const lineAt=y=>sideTerm.buffer.active.getLine(sideTerm.buffer.active.viewportY+y);
   // The panel's box: beside the native area its 40 columns at the right edge; under it, from its top border down.
   const box=()=>{if(!bottom)return {top:0,left:sideTerm.cols-40,W:40,H:sideTerm.rows};
     for(let y=0;y<sideTerm.rows;y++){const t=lineAt(y)?.translateToString()||'';if(t.startsWith('┌')&&t.endsWith('┐'))return {top:y,left:0,W:sideTerm.cols,H:sideTerm.rows-y};}return null;};
   // A frame cell's look: an arc shade (`0` the head .. `3`), `b` the neutral frame (the terminal's dim),
   // `p<N>` another color, `t` the head's words.
   const RAMP=[216,209,137,102];    // (11-18: this window is Claude's, and a running session's arc is its harness's ramp: `FACES.dark.ramp.claude.orbit`)
   const look=c=>{const ch=c.getChars();if(!ch||!'┌┐└┘─│'.includes(ch))return 't';
     if(c.isFgPalette()){const i=RAMP.indexOf(c.getFgColor());return i>=0?String(i):'p'+c.getFgColor();}return c.isFgDefault()&&c.isDim()?'b':'x';};
   const word=()=>{const m=(lineAt(box()?.top??0)?.translateToString()||'').match(/┌ ([⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏●◑]) /);return m?m[1]==='●'?'idle':m[1]==='◑'?'waiting':'running':'';};
   const read=timestamp=>{const b=box();if(!b)return null;const at=(y,x)=>lineAt(b.top+y).getCell(b.left+x),cells=[];
     for(let x=0;x<b.W;x++)cells.push(at(0,x));for(let y=1;y<b.H-1;y++)cells.push(at(y,b.W-1));
     for(let x=b.W-1;x>=0;x--)cells.push(at(b.H-1,x));for(let y=b.H-2;y>0;y--)cells.push(at(y,0));
     return {at:timestamp,looks:cells.map(look),top:b.top,left:b.left,W:b.W,H:b.H,word:word(),
       native:Array.from({length:bottom?b.top:sideTerm.rows},(_,y)=>(lineAt(y)?.translateToString()||'').slice(0,bottom?undefined:b.left-2)),
       inside:Array.from({length:b.H-2},(_,y)=>(lineAt(b.top+1+y)?.translateToString()||'').slice(b.left+1,b.left+b.W-1)),
       cursor:[sideTerm.buffer.active.cursorX,sideTerm.buffer.active.cursorY],
       screen:Array.from({length:sideTerm.rows},(_,y)=>lineAt(y)?.translateToString()||'')};};
   const readings=[];
   paints.onPaint=(number,paint,at)=>readings.push({number,paint,value:read(at)});
   const firstState=async (after,want,marker)=>{
     const result=await observed(()=>readings.find(r=>r.number>after&&r.value?.word===want&&
       r.value.native.some(row=>row.includes(marker))));
     if(!result)throw Error('no complete '+want+' border with '+marker);
     return result;
   };
   const sample=async ()=>{
     const number=paints.sampleNumber();
     const result=await observed(()=>readings.find(r=>r.number===number));
     if(!result)throw Error('no complete border paint '+number);
     return result;
   };
   const between=(from,through)=>readings.filter(r=>r.number>from.number&&r.number<=through.number);
   const send=text=>rpc(cfg.inlet,{batch:Buffer.from(text).toString('base64')});
   // The title first, so the panel has its rows before the turn (a row added later changes the frame's size).
   const now=Date.now()/1000;
   fs.writeFileSync(cfg.title,JSON.stringify({title:'BORDER_MOTION_TITLE',title_ts:now,ts:now,source:'test'}));
   await observed(()=>readings.find(r=>r.value?.screen.some(row=>row.includes('BORDER_MOTION_TITLE'))),5000);
   // Running, with a draft standing in the native's input row.
   const runStart=paints.received;
   await send('turn-open\rDRAFT_TEXT');await waitFor(/DONE_turn-open/);
   const opened=performance.now();
   const first=await firstState(runStart,'running','DRAFT_TEXT');
   borderMotion.lit_after_ms=Math.max(0,first.value.at-opened);
   await sleep(950);const second=await sample();
   await sleep(950);const third=await sample();
   Object.assign(borderMotion,{first:first.value,second:second.value,third:third.value,
     paints:between(first,third).map(r=>r.paint),window_ms:third.value.at-first.value.at});
   // Waiting: the whole frame breathes red (256 colors here: a shade every 1.2 s).
   // (The draft goes in as its own line first.)
   const waitStart=paints.received;
   await send('\rturn-wait\r');
   const w1=await firstState(waitStart,'waiting','DONE_turn-wait');
   // Allow the first breath beat in the same 100 + 1300 ms window. Its cursor
   // save/restore identifies it even if it paints the wrong shade.
   await sleep(1400);
   const waitEnd=await sample();
   const waitPaints=between(w1,waitEnd);
   const beat=waitPaints.find(r=>r.paint.startsWith(PAINT_OPEN+'\x1b7')&&r.paint.endsWith('\x1b8'+PAINT_CLOSE));
   const w2=beat??waitEnd;
   const waitingLooks=readings.filter(r=>r.number>waitStart&&r.number<=waitEnd.number&&r.value?.word==='waiting')
     .map(r=>[r.number<w2.number,[...new Set(r.value.looks)]]);
   Object.assign(borderMotion,{w1:w1.value,w2:w2.value,waiting_looks:waitingLooks,wait_paints:waitPaints.map(r=>r.paint)});
   // Idle: the still frame, nothing sent for it.
   const idleStart=paints.received;
   await send('turn-close\r');await firstState(idleStart,'idle','DONE_turn-close');
   await sleep(300);const i1=await sample();
   await sleep(600);const i2=await sample();
   Object.assign(borderMotion,{i1:i1.value,i2:i2.value,idle_paints:between(i1,i2).map(r=>r.paint)});
   paints.onPaint=null;
 }
 const ruleMotion={};
 if(cfg.scenario==='rule-motion'){
   // 11-15 (panel polish 4): under the default `rule motion` (`rule`), while the session runs the outer
   // frame stands lit and still and the head rule's light moves on the spinner's beat; only its changed
   // cells go out; through the light's rest nothing is written for the rule's row.
   const now=Date.now()/1000;
   fs.writeFileSync(cfg.title,JSON.stringify({title:'RULE_MOTION_TITLE',title_ts:now,ts:now,source:'test'}));
   {const began=Date.now();while(Date.now()-began<5000&&!Array.from({length:sideTerm.rows},(_,y)=>sideTerm.buffer.active.getLine(y)?.translateToString()||'').some(l=>l.includes('RULE_MOTION_TITLE'))){await new Promise(r=>sideTerm.write('',r));await new Promise(r=>setTimeout(r,20));}}
   await rpc(cfg.inlet,{batch:Buffer.from('turn-open\r').toString('base64')});await waitFor(/DONE_turn-open/);
   const opened=Date.now();
   const flush=()=>new Promise(resolve=>sideTerm.write('',resolve));
   // The rule's row (`at`: that row however it stands) and the frame's right column, as colors.
   const rule=(at=-1)=>{for(let y=0;y<sideTerm.rows;y++){const row=sideTerm.buffer.active.getLine(sideTerm.buffer.active.viewportY+y),line=row?.translateToString()||'';
     const m=line.slice(140).match(/^│ (─{36}) │$/);   // (11-22: the light runs over the SESSION head's rule alone; 11-26, panel B: the head is that rule, no word)
     const colors=m&&Array.from({length:36},(_,i)=>{const c=row.getCell(142+i);return c.isFgDefault()?'d':c.getFgColor()+(c.isDim()?'d':'');}).join(',');
     if(m&&(at<0?colors.split(',').some(c=>!c.endsWith('d')):y===at))return {y,native:line.slice(0,138),colors};}return null;};
   const frame=()=>Array.from({length:sideTerm.rows},(_,y)=>{const c=sideTerm.buffer.active.getLine(y)?.getCell(179);return c?(c.isFgDefault()?'d':c.getFgColor())+(c.isDim()?'d':''):'';}).join(',');
   let first=null;const began=Date.now();
   while(Date.now()-began<6000&&!(first=rule())){await flush();await new Promise(r=>setTimeout(r,20));}
   const litAfter=Date.now()-opened,frames=[frame()];
   let bytes=0,writes=0;const sub=child.onData(t=>{bytes+=Buffer.byteLength(t);writes++;});
   await new Promise(r=>setTimeout(r,950));await flush();const second=first&&rule(first.y);frames.push(frame());
   await new Promise(r=>setTimeout(r,1000));sub.dispose();await flush();frames.push(frame());
   const dark=()=>{const r=first&&rule(first.y);return !!r&&r.colors.split(',').every(c=>c.endsWith('d'));};
   let restAt=0;const looking=Date.now();
   while(!restAt&&Date.now()-looking<6000){await flush();if(dark()){await new Promise(r=>setTimeout(r,250));await flush();if(dark())restAt=Date.now();}else await new Promise(r=>setTimeout(r,20));}
   const rest=[];const restSub=child.onData(t=>rest.push(t));
   await new Promise(r=>setTimeout(r,500));restSub.dispose();await flush();
   const resting=first&&rule(first.y);
   let back=null;const waiting=Date.now();
   while(Date.now()-waiting<1500&&!(back=rule())){await flush();await new Promise(r=>setTimeout(r,20));}
   Object.assign(ruleMotion,{first,second,bytes,writes,rest,frames,rest_seen:!!restAt,lit_after_ms:litAfter,rest_row:resting&&resting.y,resting:resting&&resting.colors,back:back&&back.colors});
   await rpc(cfg.inlet,{batch:Buffer.from('turn-close\r').toString('base64')});await waitFor(/DONE_turn-close/);
 }
 const nativeBg={};
 if(cfg.scenario==='native-bg'){
   // A native that paints its own background to its last column (OpenCode does): the two cells
   // between it and the panel take that background; a row on the terminal's own keeps none.
   await rpc(cfg.inlet,{batch:Buffer.from('paint-bg\r').toString('base64')});await waitFor(/PAINTED_BG/);
   await new Promise(r=>setTimeout(r,300));await new Promise(resolve=>sideTerm.write('',resolve));
   const rowsOf=()=>Array.from({length:sideTerm.rows},(_,y)=>sideTerm.buffer.active.getLine(sideTerm.buffer.active.viewportY+y));
   const bg=(line,x)=>{const c=line.getCell(x);return c.isBgDefault()?'default':c.getBgColor();};
   const lines=rowsOf(),painted=lines.findIndex(l=>(l?.translateToString()||'').includes('PAINTED_BG'));
   const plain=lines.findIndex((l,y)=>y!==painted&&(l?.translateToString()||'').slice(140,141)==='│'&&bg(l,10)==='default');
   // #1583 review follow-up (다): an inverse edge cell shows its foreground as its background,
   // so the gap takes that color (the terminal's own where the foreground is the default).
   const edge=word=>{const y=lines.findIndex(l=>(l?.translateToString()||'').includes(word));return y<0?null:[138,139].map(x=>bg(lines[y],x));};
   Object.assign(nativeBg,{painted:painted<0?null:[137,138,139,140].map(x=>bg(lines[painted],x)),plain:plain<0?null:[137,138,139].map(x=>bg(lines[plain],x)),
     border:painted<0?null:lines[painted].getCell(140).getChars(),inverse:edge('INVERSE_EDGE'),inverse_plain:edge('INVERSE_PLAIN')});
 }
 const binding=JSON.parse(fs.readFileSync(file,'utf8'));
 const status=await rpc(binding.socket,{...binding,op:'status'});
 // What the host's held-input descriptor is: a memfd, or the launcher's unlinked session file.
 let heldInput=null;
 if(cfg.hideMemfd){
   const held=fs.readFileSync('/proc/'+hostPID+'/environ','latin1').split('\0').find(e=>e.startsWith('HEARTING_SHELL_HELD_FD='));
   heldInput=held?fs.readlinkSync('/proc/'+hostPID+'/fd/'+held.split('=')[1]):'';
 }
 console.log(JSON.stringify({native_bg:nativeBg,border_motion:borderMotion,rule_motion:ruleMotion,ack_ms:ack,status,display_lag_ms:displayLag,state_lag_ms:stateLag,state_colors:stateColors,late_route:lateRoute,startup,live_state:liveState,peer,held_input:heldInput,stall}));
 }catch(error){console.error(error.stack);process.exitCode=1;}
 finally{
   if(fs.existsSync(cfg.diagnostic)){console.error(fs.readFileSync(cfg.diagnostic,'utf8'));process.exitCode=1;}
   if(barrier!==undefined){fs.writeSync(barrier,Buffer.from('1'));fs.closeSync(barrier);}
   if(cfg.hold){try{fs.unlinkSync(cfg.hold);}catch{}const gate=fs.openSync(cfg.holdGate,fs.constants.O_RDWR|fs.constants.O_NONBLOCK);fs.writeSync(gate,Buffer.from('1111'));fs.closeSync(gate);}
   if(cfg.actionGate){const gate=fs.openSync(cfg.actionGate,fs.constants.O_RDWR|fs.constants.O_NONBLOCK);fs.writeSync(gate,Buffer.from('1'));fs.closeSync(gate);}
   if(child&&alive){
     const exitFD=fs.openSync(cfg.exit_fifo,fs.constants.O_RDWR|fs.constants.O_NONBLOCK);fs.writeSync(exitFD,Buffer.from('q'));fs.closeSync(exitFD);
     await new Promise((resolve,reject)=>{
     const timeout=setTimeout(()=>reject(Error('owned native child did not exit')),5000);
     exit.then(()=>{clearTimeout(timeout);resolve();});
   });}
 }
})().catch(error=>{console.error(error.stack);process.exitCode=1;});
"""


class SessionShellPTYTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node=shutil.which('node')
        if not cls.node or not shutil.which('npm'):
            raise unittest.SkipTest('native PTY dependency builder needs node/npm')
        sys.path.append(str(ROOT/'tools'))
        import fixture_processes
        cls.temporary=fixture_processes.short_temporary_directory('hearting-shell-loop-')
        cls.root=Path(cls.temporary.name)
        def _cleanup_root():
            # Detached writers of the isolated HOME (stewards the scenarios
            # spawn) can outlive the class and race a plain rmtree into
            # ENOTEMPTY; wait them out with bounded retries instead.
            import shutil as _shutil, time as _time
            for _ in range(60):
                try:
                    cls.temporary.cleanup()
                    return
                except OSError:
                    _time.sleep(0.25)
            _shutil.rmtree(cls.root, ignore_errors=True)
        cls.addClassCleanup(_cleanup_root)
        spec=importlib.util.spec_from_file_location('shell_loop_isolation',ROOT/'tools/run-tests.py')
        runner=importlib.util.module_from_spec(spec);sys.modules[spec.name]=runner;spec.loader.exec_module(runner)
        cls.env=runner.build_isolated_env(cls.root,repo_root=ROOT)
        cls.env['CLAUDE_CONFIG_DIR']=str(cls.root/'native-claude')
        policy=Path(cls.env.get('XDG_CONFIG_HOME') or Path(cls.env['HOME'])/'.config')/'hearting/session-shell.json'
        policy.parent.mkdir(parents=True,exist_ok=True);policy.write_text('{"enabled":true}');policy.chmod(0o600)
        cls.env['npm_config_cache']=str(cls.root/'npm-cache')
        cls.env['npm_config_devdir']=str(cls.root/'node-gyp')
        cls.env['npm_config_userconfig']=str(cls.root/'npmrc');(cls.root/'npmrc').write_text('')
        sys.path[:0]=[str(ROOT/'tools/install'),str(ROOT/'utilities')]
        import session_shell_install,session_shell
        with mock.patch.dict(os.environ,cls.env,clear=True):
            assets=session_shell_install.prepare_assets()
            cls.registry=Path(session_shell.registry_root())
        cls.env['NODE_PATH']=str(assets/'node_modules')
        (cls.registry/'claude').mkdir(parents=True,exist_ok=True)
        cls.fake=cls.root/'native.py';cls.fake.write_text(FAKE_NATIVE)
        cls.launcher=cls.root/'host.cjs';cls.launcher.write_text(HOST_LAUNCHER)
        cls.driver=cls.root/'driver.cjs';cls.driver.write_text(DRIVER)
        cls.project=cls.root/'project';cls.project.mkdir()

    def run_loop(self,scenario,*,blocked_backend=False,peer=None,case=None,input_latency=None,hide_memfd=False,
                 darwin=False,lstart=False):
        directory=self.root/('case-'+(case or scenario));directory.mkdir(mode=0o700)
        exit_fifo=directory/'native-exit';os.mkfifo(exit_fifo,0o600)
        sid='00000000-0000-4000-8000-000000000052'
        import time
        cache=Path(self.env['XDG_STATE_HOME'])/'hearting/human-waits'
        cache.mkdir(mode=0o700,parents=True,exist_ok=True);cache.chmod(0o700)
        key='claude\0'+sid;now=time.time()
        (cache/'projection.json').write_text(json.dumps({'schema_version':3,'observed_at':now,'items':[],
            'by_session':{},'total':0,'older':0,'complete':True,'route_panels':{key:[]},'route_status':{key:''},'route_sessions':{key:now}}))
        (cache/'projection.json').chmod(0o600)
        backend=sys.executable;barrier=None
        if blocked_backend:
            barrier=directory/'barrier';os.mkfifo(barrier,0o600)
            backend=str(directory/'python')
            Path(backend).write_text('#!'+sys.executable+'\nimport os,runpy,sys\nf=os.open('+repr(str(barrier))+',os.O_RDONLY)\nos.read(f,1);os.close(f)\nsys.argv=sys.argv[1:];runpy.run_path(sys.argv[0],run_name="__main__")\n')
            Path(backend).chmod(0o700)
        if scenario in {'action-display','answer-display'}:
            backend=directory/'action-python';gate=directory/'action-gate';ready=directory/'action-ready';os.mkfifo(gate,0o600)
            backend.write_text('#!'+sys.executable+'\nimport os,sys\nfrom pathlib import Path\nsys.path.insert(0,'+repr(str(ROOT/'utilities'))+')\nimport session_shell as m\ndef blocked(binding,request):\n Path('+repr(str(ready))+').touch()\n fd=os.open('+repr(str(gate))+',os.O_RDWR);os.read(fd,1);os.close(fd)\n return {"ok":True,"lines":["ACTION_DONE"]}\nm._block_action=blocked\nraise SystemExit(m._backend())\n')
            if scenario=='answer-display':
                setup=('original=m.panel_projection\ndef projection(*args,**kwargs):\n'
                       ' value=original(*args,**kwargs)\n'
                       ' value["questions"]=[{"id":"owned-question","revision":"0"*64,"answerable":True,"questions":[{"id":"q","question":"Owned question","choices":["Yes","No"]}]}]\n'
                       ' return value\nm.panel_projection=projection\nm._block_answer=blocked\n')
                backend.write_text(backend.read_text().replace('m._block_action=blocked\n',setup)
                                   .replace('{"ok":True,"lines":["ACTION_DONE"]}',
                                            '{"ok":False,"reason":"ANSWER_DONE"}'))
            backend.chmod(0o700)
        if scenario=='late-route':
            backend=directory/'held-python';hold=directory/'hold';held=directory/'held';hold_gate=directory/'hold-gate';os.mkfifo(hold_gate,0o600)
            backend.write_text('#!'+sys.executable+'\nimport os,sys\nsys.path.insert(0,'+repr(str(ROOT/'utilities'))+')\nimport session_shell as m\n'
                               'original=m.panel_projection\ndef projection(*args,**kwargs):\n'
                               ' value=original(*args,**kwargs)\n'
                               ' if os.path.exists('+repr(str(hold))+'):\n'
                               '  os.remove('+repr(str(hold))+');open('+repr(str(held))+',"w").close()\n'
                               '  fd=os.open('+repr(str(hold_gate))+',os.O_RDWR);os.read(fd,1);os.close(fd)\n'
                               ' return value\n'
                               'm.panel_projection=projection\nraise SystemExit(m._backend())\n')
            backend.chmod(0o700)
        if scenario=='state-border':
            backend=directory/'held-python';hold=directory/'hold';hold_gate=directory/'hold-gate';os.mkfifo(hold_gate,0o600)
            backend.write_text('#!'+sys.executable+'\nimport os,sys\nsys.path.insert(0,'+repr(str(ROOT/'utilities'))+')\nimport session_shell as m\n'
                               'original=m.panel_projection\ndef projection(*args,**kwargs):\n'
                               ' if os.path.exists('+repr(str(hold))+'):\n'
                               '  fd=os.open('+repr(str(hold_gate))+',os.O_RDWR);os.read(fd,1);os.close(fd)\n'
                               ' return original(*args,**kwargs)\n'
                               'm.panel_projection=projection\nraise SystemExit(m._backend())\n')
            backend.chmod(0o700)
        config={'directory':str(directory),'host':str(ROOT/'utilities/session-shell/host.cjs'),
                'startFile':str(directory/'started'),'inlet':str(directory/'input.sock'),
                'entry':str(ROOT/'utilities/session-shell/entry.py'),'hostPidFile':str(directory/'host-pid'),
                'diagnostic':str(directory/'display-errors'),
                'launcher':str(self.launcher),'python':sys.executable,'fake':str(self.fake),'sid':sid,
                'project':str(self.project),'backend':str(backend),'barrier':str(barrier) if barrier else None,
                'registry':str(self.registry),'scenario':scenario,'utilities':str(ROOT/'utilities'),
                'exit_fifo':str(exit_fifo),'routeCache':str(cache/'projection.json')}
        if input_latency:
            config.update(inputLatency=input_latency,columns=180,rows=40)
        if hide_memfd:config.update(hideMemfd=True)
        # `darwin`: the host reads processes as on macOS (HOST_LAUNCHER); `lstart`: Claude's records carry its macOS procStart.
        if darwin:config.update(darwin=True,rowsLog=str(directory/'rows.log'))
        if scenario=='stall':config.update(hangFile=str(directory/'hang'))
        if lstart:config.update(procStartForm='lstart')
        if scenario in {'action-display','answer-display'}:config.update(actionGate=str(gate),actionReady=str(ready))
        if scenario=='state-border':config.update(hold=str(hold),holdGate=str(hold_gate))
        if scenario=='late-route':config.update(hold=str(hold),held=str(held),holdGate=str(hold_gate))
        if peer is not None:
            audit=directory/'audit.py'
            # Counts every subprocess the sender starts and its wall time; nothing else changes.
            # The shared obligation runner is the one start counted apart: a queued message
            # is a retained duty, and the sender starts that runner only when none holds its lock.
            audit.write_text('import json,runpy,sys,time\nout=sys.argv[1];sys.argv=sys.argv[2:]\n'
                'calls=[];runners=[]\n'
                'def hook(e,a):\n'
                ' if e!="subprocess.Popen":return\n'
                ' argv=a[1] if isinstance(a[1],(list,tuple)) else []\n'
                ' (runners if len(argv)>2 and str(argv[2])=="__obligation-runner" else calls).append(str(argv[0]) if argv else "?")\n'
                'sys.addaudithook(hook)\n'
                'began=time.monotonic()\ntry:\n runpy.run_path(sys.argv[0],run_name="__main__")\nexcept SystemExit:\n pass\n'
                'finally:\n open(out,"w").write(json.dumps({"subprocesses":len(calls),"programs":sorted(set(calls)),"runner_starts":len(runners),"ms":round((time.monotonic()-began)*1000)}))\n')
            config.update(peer=peer,audit=str(audit),peerCount=str(directory/'count'),
                          steward=str(ROOT/'utilities/peer-steward.py'),
                          tags=str(Path(self.env['XDG_STATE_HOME'])/'agent-fleet/tag-assignments.json'))
        if scenario in {'side-layout','side-columns','side-left','state-border','late-route','startup-state','live-state','border-motion','rule-motion','native-bg'}:
            config.update(columns=180,rows=40)
        if scenario=='border-motion-bottom':config.update(columns=120,rows=30)  # the bottom layout (policy below)
        if scenario=='fleet-modal':
            fleet=directory/'fleet.py';read=directory/'fleet-read'
            fleet.write_text("import os,tty\nfrom pathlib import Path\ntty.setraw(0)\nprint('OWN_FLEET_READY\\r\\n',end='',flush=True)\nwhile True:\n data=os.read(0,65536)\n with open("+repr(str(read))+",'ab') as f:f.write(data)\n if b'q' in data:break\n")
            config.update(fakeFleet=str(fleet),fleetRead=str(read))
        from fleet import titles
        with mock.patch.dict(os.environ,self.env,clear=True):
            title=Path(titles.sidecar_path(sid,'claude'))
        title.parent.mkdir(parents=True,exist_ok=True);config['title']=str(title)
        configfile=directory/'config.json';configfile.write_text(json.dumps(config))
        env=dict(self.env,LOOP_CONFIG=str(configfile))
        policy=Path(self.env.get('XDG_CONFIG_HOME') or Path(self.env['HOME'])/'.config')/'hearting/session-shell.json'
        previous_policy=policy.read_bytes()
        # (11-15: the moving frame is the `border` value's; `rule-motion` keeps the default.)
        policy.write_text(json.dumps({'enabled':True,'layout':'side','side_width':40,'side_min_columns':132,
                                      **({'position':'left'} if scenario=='side-left' else {}),
                                      **({'rule_motion':'border'} if scenario=='border-motion' else {})}) if input_latency=='reordered' or scenario in {'side-layout','side-columns','side-left','state-border','late-route','startup-state','live-state','border-motion','rule-motion','native-bg'}
                          else '{"enabled":true,"layout":"bottom","rule_motion":"border"}' if scenario in {'border-motion-bottom'} else '{"enabled":true}')
        self.addCleanup(policy.write_bytes,previous_policy)
        child=subprocess.Popen([self.node,str(self.driver)],env=env,cwd=self.project,
                               stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        birth=Path('/proc/'+str(child.pid)+'/stat').read_text().rsplit(') ',1)[1].split()[19]
        try:
            stdout,stderr=child.communicate(timeout=90 if scenario=='live-state' else 35)
        except subprocess.TimeoutExpired:
            fd=os.pidfd_open(child.pid)
            try:
                current=Path('/proc/'+str(child.pid)+'/stat').read_text().rsplit(') ',1)[1].split()[19]
                if child.pid>1 and current==birth:signal.pidfd_send_signal(fd,signal.SIGTERM)
            finally:os.close(fd)
            child.communicate(timeout=5)
            raise
        self.assertEqual(child.returncode,0,stderr)
        return json.loads(stdout.splitlines()[-1])

    def peer_path(self,directory,*,herdr):
        # The sender's PATH: no herdr at all, or a private herdr that only records its argv.
        bin_dir=self.root/('peer-bin-'+directory);bin_dir.mkdir(exist_ok=True)
        log=self.root/('peer-herdr-'+directory+'.log')
        if herdr:
            fake=bin_dir/'herdr'
            fake.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> '+repr(str(log))+'\nexit 1\n');fake.chmod(0o700)
        dirs=[str(bin_dir)]+[d for d in self.env['PATH'].split(os.pathsep)
                              if d and not os.access(os.path.join(d,'herdr'),os.X_OK)]
        return os.pathsep.join(dirs),str(log)

    def peer_rows(self,result):
        rows=[row for row in result['peer'] if 'label' in row]
        return {row['label']:row for row in rows},result['peer'][-1]['herdr_calls']

    def test_retire_keys_are_checked_and_sent_in_one_host_turn(self):
        result = self.run_loop('retire-keys')
        self.assertEqual(result, {'sent': True, 'duplicate': True,
                                  'refused': result['refused']})
        self.assertIn(result['refused'], ('not-empty', 'state', 'keys', 'unsettled'))

    def test_input_latency_preserves_native_pty_bytes_and_observes_existing_frames(self):
        runs = {case: self.run_loop('latency-'+case, input_latency=case)
                for case in ('off', 'on', 'reordered')}
        for result in runs.values():
            self.assertTrue(result['equal'])
            self.assertEqual(result['bytes'], runs['off']['bytes'])
        self.assertGreater(runs['off']['bytes'], 0)
        print('private-pty-input-latency', json.dumps(runs['on'], sort_keys=True), flush=True)

    def test_peer_prompt_reaches_an_idle_shell_by_session_number_and_window_without_herdr(self):
        for herdr in (False,True):
            with self.subTest(herdr=herdr):
                path,log=self.peer_path('idle-'+str(herdr),herdr=herdr)
                sid='00000000-0000-4000-8000-000000000052'
                result=self.run_loop('warm',case='peer-idle-'+str(herdr),peer={
                    'path':path,'herdrLog':log,'expectInput':True,'round':'idle'+str(herdr),
                    'targets':[['sid','claude:'+sid],['tag','TAG'],['window','private:p1'],
                               ['other_server','private:p1',{'AGENT_HERDR_SESSION':'other-server'}],
                               # Same server name, another Herdr configuration: never this window.
                               ['other_namespace','private:p1',
                                {'HERDR_CONFIG_PATH':str(self.root/'other-herdr'/'config.toml')}]]})
                rows,herdr_calls=self.peer_rows(result)
                for label in ('sid','tag','window'):
                    self.assertIn('prompted=queued',rows[label]['receipt'])
                    self.assertIn('via=session-shell',rows[label]['receipt'])
                    self.assertTrue(rows[label].get('typed'),rows[label])
                    # Resolution and delivery start no process. The one start allowed is the shared
                    # obligation runner of the retained queued-message duty: it happens only when no
                    # runner holds the lock, which depends on whether an earlier send in this state
                    # root left one alive (the same result at origin/main when this test runs alone).
                    self.assertEqual(rows[label]['subprocesses'],0,rows[label])
                    self.assertLessEqual(rows[label]['runner_starts'],1,rows[label])
                for label in ('other_server','other_namespace'):
                    self.assertIn('prompted=unverified reason=target-pane-unresolved',rows[label]['receipt'])
                self.assertEqual(herdr_calls,0)

    def test_peer_prompt_leaves_a_form_or_draft_untouched_and_pending(self):
        for scenario in ('form','unpainted-draft'):
            with self.subTest(scenario=scenario):
                path,log=self.peer_path(scenario,herdr=True)
                result=self.run_loop(scenario,case='peer-'+scenario,peer={
                    'path':path,'herdrLog':log,'expectInput':False,'round':scenario,
                    'targets':[['held','claude:00000000-0000-4000-8000-000000000052']]})
                rows,herdr_calls=self.peer_rows(result)
                self.assertIn('prompted=queued',rows['held']['receipt'])
                self.assertIn('reason=not-idle-empty',rows['held']['receipt'])
                self.assertEqual(herdr_calls,0)

    def test_native_escape_closes_a_modal_without_disabling_the_next_block_focus(self):
        self.assertFalse(self.run_loop('native-escape-focus')['status']['focused'])

    def test_side_column_is_fixed_when_native_and_outer_terminal_disagree_about_emoji_width(self):
        self.run_loop('side-columns')

    def test_side_layout_resizes_the_same_native_pty_and_falls_back_when_narrow(self):
        self.run_loop('side-layout')

    def test_a_left_panel_keeps_the_native_columns_and_moves_native_right(self):
        self.run_loop('side-left')

    def test_foreground_exec_hint_and_native_title_survive_the_real_pty_loop(self):
        self.assertTrue(self.run_loop('herdr')['status']['ok'])

    def test_block_focus_keeps_digits_tabs_and_action_keys_out_of_native_only_while_focused(self):
        result=self.run_loop('block-focus')
        self.assertFalse(result['status']['focused'])

    def test_focus_changes_in_one_input_packet_preserve_following_native_bytes(self):
        result=self.run_loop('block-focus-batch')
        self.assertFalse(result['status']['focused'])

    def test_fleet_modal_preserves_csi_paste_and_following_native_input(self):
        result=self.run_loop('fleet-modal')
        self.assertFalse(result['status']['focused'])

    def test_a_blocked_read_action_does_not_delay_event_driven_values(self):
        result=self.run_loop('action-display')
        self.assertFalse(result['status']['focused'])

    def test_the_border_state_follows_the_event_while_the_projection_is_held(self):
        # The border's running/idle is the host's own state: it is painted when the
        # native event arrives, not after a (here held) display projection returns,
        # and the border's color changes in that same paint (spec rule 25).
        result=self.run_loop('state-border')
        print(json.dumps({'event':'session-shell-border-state','lag_ms':result['state_lag_ms']}))
        self.assertEqual(len(result['state_lag_ms']),2)
        self.assertLess(max(result['state_lag_ms']),1000)
        colors=dict((word,color) for word,color in result['state_colors'][:2])
        self.assertEqual([word for word,_ in result['state_colors']],['idle','running','idle'])
        self.assertNotEqual(colors['idle'],colors['running'])
        self.assertEqual(result['state_colors'][2][1],colors['idle'])

    @staticmethod
    def written_cells(chunk):
        # The cells a chunk of terminal output writes (1-based row, column), following its cursor.
        import re,unicodedata
        row=col=0;out=[]
        for token in re.findall(r'\x1b\[[0-9;?]*[A-Za-z]|\x1b[78]|\x1b\][^\x07]*\x07|[\s\S]',chunk):
            if token.startswith('\x1b'):
                m=re.fullmatch(r'\x1b\[(\d+);(\d+)H',token)
                if m:row,col=int(m.group(1)),int(m.group(2))
                continue
            out.append((row,col));col+=2 if unicodedata.east_asian_width(token) in 'WF' else 1
        return out

    def beats(self,paints):
        # The beat's own writes (the spinner and the moving frame) keep the cursor.
        return [paint for paint in paints if paint.startswith('\x1b[?2026h\x1b7') and paint.endswith('\x1b8\x1b[?2026l')]

    @staticmethod
    def frame_cells(reading):
        top,left,W,H=reading['top']+1,reading['left']+1,reading['W'],reading['H']
        return ({(top,left+x) for x in range(W)}|{(top+H-1,left+x) for x in range(W)}
                |{(top+y,left) for y in range(H)}|{(top+y,left+W-1) for y in range(H)})

    @staticmethod
    def turned(a,b):
        # How many cells the arc moved on clockwise from reading a to reading b (the best match of their looks).
        n=len(a);score=lambda s:sum(1 for i in range(n) if a[i]!='t' and b[(i+s)%n]!='t' and a[i]==b[(i+s)%n])
        return max(range(n),key=score)

    def check_border_motion(self,result,cells):
        first,second,third=result['first'],result['second'],result['third']
        for value in (first,second,third):self.assertIsNotNone(value,result)
        P=len(first['looks'])
        self.assertEqual(P,cells(first),first)
        # Shown within 0.3 s of the turn (the arc starts with the state).
        self.assertLess(result['lit_after_ms'],300,result)
        for value in (first,second,third):
            # A quarter of the frame (of its size at that reading), less the cells behind the head's words.
            arc=round(cells(value)/4);lit=sum(1 for x in value['looks'] if x in '0123')
            # The head's words hide every arc cell they cover (their count read off this very
            # reading), and the beat that swaps the frame's cells can leave the arc's tail about
            # a 60th of the frame (one lap is 60 beats) dark yet at a reading: 22 measured against
            # the old fixed 20.
            dark=value['looks'].count('t')-(-cells(value)//60)
            self.assertTrue(arc-dark<=lit<=arc,(lit,arc,''.join(x[0] for x in value['looks'])))
            self.assertTrue(set(value['looks'])<={'0','1','2','3','b','t'},value['looks'])
            self.assertEqual(value['word'],'running')
        # One way round, at one lap every 6 s whatever the size: clockwise by the elapsed time's share
        # of the frame (two readings of one size; a panel that grew a row between them is not compared).
        pairs=[(a,b) for a,b in ((first,second),(second,third)) if len(a['looks'])==len(b['looks'])]
        self.assertTrue(pairs)
        for a,b in pairs:
            n=len(a['looks']);moved=self.turned(a['looks'],b['looks']);expected=n*(b['at']-a['at'])/6000
            self.assertTrue(0<moved<n/2 and abs(moved-expected)<=10,(moved,expected))
        # The native area (with its draft) and the cursor never move for it.
        self.assertEqual(first['native'],second['native']);self.assertEqual(second['native'],third['native'])
        self.assertTrue(any('DRAFT_TEXT' in row for row in first['native']),first['native'])
        self.assertEqual(first['cursor'],second['cursor']);self.assertEqual(second['cursor'],third['cursor'])
        # The beat: at most ten a second, each only the frame's changed cells and the spinner glyph,
        # never the native area, never the panel's inside, never the whole frame.
        frame=self.frame_cells(first)|self.frame_cells(second)|self.frame_cells(third)
        beats=self.beats(result['paints']);seconds=result['window_ms']/1000
        self.assertTrue(len(beats)>=7*seconds and len(beats)<=10.5*seconds+1,(len(beats),seconds))
        for chunk in beats:
            written=self.written_cells(chunk)
            self.assertTrue(written and set(written)<=frame,[c for c in written if c not in frame][:5])
            self.assertLess(len(written),P//2,chunk)
        sizes=[len(c.encode()) for c in beats]
        return {'beats':len(beats),'seconds':round(seconds,2),'beats_per_second':round(len(beats)/seconds,1),
                'bytes_per_beat':round(sum(sizes)/len(sizes)),'max_beat_bytes':max(sizes),
                'cells_per_beat':round(sum(len(self.written_cells(c)) for c in beats)/len(beats),1),
                'other_writes':len(result['paints'])-len(beats)}

    def check_border_wait_and_idle(self,result):
        w1,w2,i1,i2=result['w1'],result['w2'],result['i1'],result['i2']
        self.assertEqual([w1['word'],w2['word']],['waiting','waiting'])
        self.assertEqual([i1['word'],i2['word']],['idle','idle'])
        # Waiting: every line cell of the frame one red at a time, the brightest first, a shade 1.2 s on.
        # One paint can mix the two phases under load, so the two named readings
        # are settled by existence: some reading in the window is purely the
        # first shade, some purely the second, and no other tone ever appears.
        tones=[{x for x in w['looks'] if x!='t'} for w in (w1,w2)]
        for tone in tones:
            self.assertTrue(tone and tone<={'p217','p210'},tones)
        pure=[{x for x in looks if x!='t'} for _before,looks in result['waiting_looks']]
        self.assertIn({'p217'},pure,result['waiting_looks'])
        self.assertIn({'p210'},pure,result['waiting_looks'])
        for before_beat,looks in result['waiting_looks']:
            here={x for x in looks if x!='t'}
            self.assertTrue(here and here<={'p217','p210'},looks)
            self.assertIn('p217' if before_beat else 'p210',here,looks)
        self.assertEqual(w1['native'],w2['native']);self.assertEqual(w1['cursor'],w2['cursor'])
        waits=self.beats(result['wait_paints'])
        self.assertTrue(1<=len(waits)<=2,len(waits))
        for chunk in waits:self.assertTrue(set(self.written_cells(chunk))<=self.frame_cells(w1))
        # Idle: the still frame in this harness's color one step back (12-22, `FACES.dark.rest.claude`); nothing is sent for it.
        self.assertEqual(set(i1['looks']),{'p130','t'},i1['looks']);self.assertEqual(i1['looks'],i2['looks'])
        self.assertEqual(self.beats(result['idle_paints']),[])
        return {'wait_beats':len(waits),'wait_bytes':[len(c.encode()) for c in waits]}

    def test_the_outer_frame_turns_on_the_spinner_beat_sending_only_its_changed_cells(self):
        # Spec E9 rule 47 (d) (11-14: the outer frame instead of the head rule): a running session's
        # frame carries an arc round it on the beat the spinner already keeps; each beat sends only
        # the frame's changed cells (and the spinner glyph), so a beat stays small and the native
        # area, its draft and the cursor stay put. A wait breathes the frame red; idle sends nothing.
        result=self.run_loop('border-motion')['border_motion']
        load=self.check_border_motion(result,lambda reading:2*40+2*38)
        load.update(self.check_border_wait_and_idle(result))
        print(json.dumps({'event':'session-shell-border-motion',**load}))
        # A beat is a small part of the frame's 156 cells: about 2 KB would repaint the whole frame.
        self.assertLess(load['bytes_per_beat'],700,load)

    def test_the_outer_frame_turns_alike_under_the_native_area(self):
        # The bottom layout's frame moves the same way, and its beats never write the native rows above it.
        result=self.run_loop('border-motion-bottom')['border_motion']
        first=result['first'];self.assertIsNotNone(first,result)
        load=self.check_border_motion(result,lambda reading:2*120+2*(reading['H']-2))
        load.update(self.check_border_wait_and_idle(result))
        print(json.dumps({'event':'session-shell-border-motion-bottom','rows':first['H'],**load}))
        top=min(result[k]['top'] for k in ('first','second','third'))
        for chunk in self.beats(result['paints']):
            self.assertTrue(all(row>top for row,_ in self.written_cells(chunk)),chunk)

    def test_the_head_rule_moves_under_a_lit_still_frame_by_default(self):
        # 11-15 (panel polish 4): the default `rule motion` (`rule`): a running session's outer frame
        # stands lit and still (one color down every row, the same on every reading), and the head
        # rule carries the moving light on the beat the spinner already keeps; each beat sends only the
        # rule's changed cells, so a beat stays small, and the native half stays put. Through the
        # light's rest nothing is written to the rule's row; then the light comes back in.
        result=self.run_loop('rule-motion')['rule_motion']
        print(json.dumps({'event':'session-shell-rule-motion','bytes':result['bytes'],'writes':result['writes'],
                          'rest_writes':len(result['rest']),'rest_bytes':[len(c.encode()) for c in result['rest']]}))
        first,second=result['first'],result['second']
        self.assertIsNotNone(first);self.assertIsNotNone(second)
        self.assertNotEqual(first['colors'],second['colors'])
        self.assertEqual(first['native'],second['native'])
        self.assertGreaterEqual(result['writes'],15)
        self.assertLess(result['bytes']/result['writes'],400,result)
        # The frame: lit (209, never dim) and still on every reading.
        frames=result['frames'];self.assertEqual(len(set(frames)),1,frames)
        column=[c for c in frames[0].split(',')[1:39]];self.assertTrue(column and all(c=='209' for c in column),frames[0])      # (11-18: Claude's lit frame, `FACES.dark.ramp.claude.orbit[1]`; was the vanilla 187)
        self.assertLess(result['lit_after_ms'],300,result)
        self.assertTrue(result['rest_seen'],result)
        y=result['rest_row'];self.assertIsNotNone(y,result)
        self.assertTrue(all(c.endswith('d') for c in result['resting'].split(',')),result['resting'])
        self.assertTrue(result['rest'],result)
        for chunk in result['rest']:
            self.assertNotIn('\x1b[%d;'%(y+1),chunk,result['rest'])
            self.assertLess(len(chunk.encode()),96,chunk)
        self.assertIsNotNone(result['back'],result)
        self.assertTrue(any(not c.endswith('d') for c in result['back'].split(',')),result['back'])

    def test_the_gap_beside_the_panel_takes_the_natives_own_background(self):
        # A native that paints its whole area (OpenCode) reaches the panel's frame: the two cells
        # between them take the native's background at that edge, so the panel stands with the
        # same space on both sides; a native on the terminal's own background keeps them plain.
        result=self.run_loop('native-bg')['native_bg']
        self.assertEqual(result['painted'],[232,232,232,'default'],result)
        self.assertEqual(result['border'],'│')
        self.assertEqual(result['plain'],['default','default','default'],result)
        self.assertEqual(result['inverse'],[88,88],result)
        self.assertEqual(result['inverse_plain'],['default','default'],result)

    def test_the_border_names_the_state_right_after_start_without_a_key(self):
        # Spec rule 26: a start event leaves the host's own state unknown; until the
        # next lifecycle event the border shows the native's own session record
        # (here `idle`), read by the projection the start already runs.
        result=self.run_loop('startup-state')['startup']
        print(json.dumps({'event':'session-shell-startup-state','ms':result.get('ms')}))
        self.assertEqual(result.get('word'),'idle')

    def test_the_panel_state_follows_the_natives_own_screen_before_its_hooks(self):
        # Spec 11-12 rule 6: the panel's state is the host's own observation of the
        # native (Claude's REPL writes its UI state into its session record as it
        # paints); each hook (a new process, as the real ones) only confirms it later.
        # An Enter the native does not take as a prompt claims nothing.
        result=self.run_loop('live-state')['live_state']
        import statistics
        summary={key:{'median':statistics.median(values),'max':max(values)} for key,values in result.items()
                 if isinstance(values,list) and values and all(isinstance(v,(int,float)) for v in values)}
        hooks={}
        for kind,ms in result.get('hooks',()):hooks.setdefault(kind,[]).append(ms)
        print(json.dumps({'event':'session-shell-live-state','ms':summary,'false_running':result['false_running'],
                          'hook_ms':{kind:{'median':statistics.median(v),'max':max(v)} for kind,v in hooks.items()}}))
        for key in ('submit','busy','idle','waiting','approve','approveIdle'):
            self.assertEqual(len(result[key]),10,key);self.assertNotIn(None,result[key],key)
            self.assertLess(max(result[key]),400,key)
        self.assertEqual(result['false_running'],0)
        self.assertEqual(result['false_waiting'],0)      # a menu dialog is not an answer wait (R1)
        self.assertEqual(result['foreign_changed'],0)    # another session's or process's record (R5)

    def test_a_late_projection_is_applied_and_never_replaces_a_newer_one(self):
        # A projection held past the host's limit is still painted when it comes,
        # the newer record queued behind it follows, and nothing older returns.
        # While it is held the route row stops claiming its working state.
        result=self.run_loop('late-route')['late_route']
        self.assertTrue(result['working'])
        self.assertFalse(result['stale'])
        self.assertTrue(result['staleText'])
        self.assertEqual(set(result['final']),{'ROUTE_NEW'})
        self.assertEqual(result['done'],'✓')

    def test_a_blocked_answer_keeps_projection_and_native_keyboard_responsive(self):
        self.assertFalse(self.run_loop('answer-display')['status']['focused'])

    def test_native_start_ack_does_not_wait_for_a_blocked_display_backend(self):
        result=self.run_loop('start',blocked_backend=True)
        self.assertLess(result['ack_ms'],250)

    def test_native_model_paints_before_the_optional_backend_is_released(self):
        result=self.run_loop('startup-model',blocked_backend=True)
        self.assertLess(result['ack_ms'],250)

    def test_enter_and_following_draft_in_one_chunk_stays_nonempty(self):
        result=self.run_loop('mixed')
        self.assertEqual(result['status']['state'],'idle')
        self.assertFalse(result['status']['empty'])

    def test_headless_descendant_cannot_replace_the_native_session_identity(self):
        result=self.run_loop('child')
        self.assertTrue(result['status']['ok'])
        self.assertEqual(result['status']['sid'],'00000000-0000-4000-8000-000000000052')

    def test_record_changes_update_the_line_without_waiting_for_a_collection_tick(self):
        result=self.run_loop('display')
        print(json.dumps({'event':'session-shell-record-update','lag_ms':result['display_lag_ms']}))
        self.assertEqual(len(result['display_lag_ms']),4)
        self.assertLess(max(result['display_lag_ms']),500)

    def test_new_idle_session_has_a_verified_empty_composer_before_its_first_prompt(self):
        result=self.run_loop('initial')
        self.assertEqual(result['status']['state'],'idle')
        self.assertTrue(result['status']['empty'])

    def test_a_form_appearing_after_stop_is_not_an_empty_ready_composer(self):
        result=self.run_loop('form')
        self.assertFalse(result['status']['empty'])

    def test_a_draft_waiting_for_native_paint_is_not_proved_empty_by_the_old_screen(self):
        result=self.run_loop('unpainted-draft')
        self.assertFalse(result['status']['empty'])

    def test_a_held_enter_still_advances_the_existing_input_frontier(self):
        result=self.run_loop('missing-callback-enter')
        self.assertTrue(result['status']['empty'],result['status'])

    def test_missing_native_callback_cannot_leave_human_keyboard_bytes_held(self):
        result=self.run_loop('missing-callback')
        self.assertEqual(result['status']['held_bytes'],0)

    def test_without_memfd_the_shell_holds_input_in_an_unlinked_session_file(self):
        # macOS has no os.memfd_create (12-09): the panel still starts, and a held Enter still
        # reaches the native through a private file the launcher unlinked at once.
        result=self.run_loop('missing-callback-enter',case='no-memfd',hide_memfd=True)
        self.assertTrue(result['status']['empty'],result['status'])
        self.assertEqual(result['status']['held_bytes'],0)
        self.assertRegex(result['held_input'],r'^/tmp/hearting-shell-[^/]+/held-input \(deleted\)$')

    def macos_readings(self,case):
        """The host's process readings in a `darwin` run: by reading, what asked and what each `ps`/`lsof` read."""
        readings={}
        for line in (self.root/('case-'+case)/'rows.log').read_text().splitlines():
            entry=json.loads(line)
            reading=readings.setdefault(entry['reading'],{'created':entry['created'],'ps':0,'lsof':0,'row':0,'at':set()})
            reading[entry['tool']]+=1;reading['at'].update(entry['at'])
        # A request's reading is the one its questions (`request` on their stack) read through.
        requests=[r for r in readings.values() if 'request' in r['at']]
        kind=lambda r:'event' if 'lifecycle' in r['at'] else 'inject' if 'safe' in r['at'] else 'exact' if 'exact' in r['at'] else 'other'
        return requests,kind

    def test_on_macos_one_ps_answers_each_hook_status_and_inject_request(self):
        # 12-10, review 🟡2: one `ps` costs 24 ms on the Mac. A hook event, a status and an inject
        # request each read their processes with one `ps` (a hook also one `lsof` for both inputs).
        result=self.run_loop('missing-callback-enter',case='macos-requests',darwin=True)
        self.assertTrue(result['status']['ok'],result['status'])
        self.assertTrue(result['status']['empty'],result['status'])
        requests,kind=self.macos_readings('macos-requests')
        self.assertTrue(requests)
        for reading in requests:
            # Every question of a request goes through the one reading `serve` holds for it (none
            # made afresh by `processReading`), and that reading runs `ps` at most once.
            self.assertNotIn('processReading',reading['created'],reading)
            self.assertLessEqual(reading['ps'],1,reading)
        seen={kind(r) for r in requests if r['ps']==1}
        self.assertLessEqual({'event','inject','exact'},seen,[(kind(r),r['ps'],r['lsof']) for r in requests])
        for reading in requests:
            if kind(reading)=='event':self.assertEqual(reading['lsof'],1,reading)

    def test_on_macos_a_descendant_reading_other_input_cannot_take_the_session(self):
        # 12-10, review 🟡1: the native's child shares its controlling terminal but reads
        # /dev/null; as on Linux, only the same input device binds a session.
        result=self.run_loop('child',case='macos-child',darwin=True)
        self.assertTrue(result['status']['ok'])
        self.assertEqual(result['status']['sid'],'00000000-0000-4000-8000-000000000052')
        requests,kind=self.macos_readings('macos-child')
        self.assertTrue(any(kind(r)=='event' and r['lsof']==1 for r in requests))

    def test_on_macos_a_process_tool_that_does_not_answer_stops_neither_input_nor_other_requests(self):
        # 12-10: `ps`/`lsof` that do not answer (the real call gives up after 2 s) must not stop the
        # host: typed input still reaches the native, and another request waits only on its own tool.
        result=self.run_loop('stall',case='macos-stall',darwin=True)['stall']
        print(json.dumps({'event':'session-shell-tool-stall',**result}),flush=True)
        for mode in ('dead','slow'):
            self.assertLess(result[mode]['input_ms'],500,result)
        # A slow tool: each request waits on its own 1.5 s, the second not behind the first.
        self.assertTrue(result['slow']['first_answered'] and result['slow']['second_answered'],result)
        self.assertLess(result['slow']['second_ms'],2500,result)

    def test_on_macos_the_panel_reads_claudes_own_lstart_start(self):
        # 12-10: Claude Code on macOS writes procStart as `ps -o lstart=` text in UTC. The panel's
        # state still follows its record before the hooks, as test_the_panel_state_follows… asserts.
        result=self.run_loop('live-state',case='macos-live-state',darwin=True,lstart=True)['live_state']
        for key in ('busy','idle','waiting'):
            self.assertEqual(len(result[key]),10,key);self.assertNotIn(None,result[key],key)
            self.assertLess(max(result[key]),400,key)
        self.assertEqual(result['foreign_changed'],0)


if __name__=='__main__':unittest.main()
