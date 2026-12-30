'use strict';
// One editor per opening. The backend owns the catalog, accepted actions and files.
// Keep the cursor, picker and search separate from the draft and the saved values.
const panel=require('./panel-view.cjs');
const edit=require('./text-edit.cjs');
const {StringDecoder}=require('node:string_decoder');
const harnesses={claude:'Claude',codex:'Codex',opencode:'OpenCode'};
const pages={placement:['layout','position','side_width','narrow','bottom_rows'],
  appearance:['auxiliary','theme','shade','route_line','worker_box','rule_motion'],
  allocation:['allocation_strategy','allocation_window','allocation_gate','allocation_exponent',
    'allocation_owner_pref','allocation_worker_pref','allocation_pref_weight',
    'allocation_share_claude','allocation_share_codex','allocation_share_opencode']};
const fleetKeys=Object.keys(panel.fleetDefaults);
const stewardKeys=['steward_interval','steward_max'];
const POLICY_MAX_LINES=40,POLICY_MAX_CHARS=300;
const PREF_KEYS=['allocation_owner_pref','allocation_worker_pref'];
const NUMERIC_CHOICE_KEYS=['allocation_pref_weight','allocation_share_claude','allocation_share_codex','allocation_share_opencode'];
const names={side_width:'width',bottom_rows:'height'};
const units={side_width:'cols',bottom_rows:'rows',allocation_window:'attempts',allocation_gate:'%',steward_max:'people'};
const equal=(a,b)=>a===b||Array.isArray(a)&&Array.isArray(b)&&a.length===b.length&&a.every((v,i)=>v===b[i]);
const changed=(s,k)=>!equal(s.base[k],s.value[k]);
const edits=s=>Object.keys(s.value).filter(k=>changed(s,k));
const profileKey=(h,p)=>h+'/profile/'+p;
const followKey=(h,target)=>h+'/follow/'+target;
const windowKey=h=>h+'/context-window';
// Two profiles may read one shared line (`cell.profiles`). One whose model is changed here gets a line of its own when it is
// saved: what a newer version does to it is from then on its own too (`ownFollow`), and goes with its model.
const cellOf=(s,h,name)=>Object.entries(s.models?.[h]?.follow||{}).find(([,cell])=>(cell.profiles||[cell.profile]).includes(name));
const ownFollow=(s,h,name)=>cellOf(s,h,name)?.[1].profiles?.length>1&&s.value[profileKey(h,name)]&&changed(s,profileKey(h,name))?
  followKey(h,'profile/'+name):'';
const readersOf=(s,h,cell)=>(cell.profiles||[cell.profile]).filter(name=>!ownFollow(s,h,name));
// Whether a harness is connected (`harnesses.enabled`). What `hearting connect` may connect, and why
// not, is the backend's to say: this editor only holds the choice until `s`.
const connectKey=h=>'connect:'+h;
const connectOf=k=>k.startsWith('connect:')?k.slice(8):'';
const text=(s,key,fallback)=>s.labels?.['gear_'+key]||s.labels?.[key]||fallback||key.replaceAll('_',' ');
// A word the command shares, as a name in this list: its first letter large.
const named=(s,key,fallback)=>{const word=text(s,key,fallback);return word.charAt(0).toUpperCase()+word.slice(1);};
// The per-tier candidate bands (profiles.<grade>.primary/relief/last_resort plus the
// relief threshold), held as flat value keys so the existing draft/save machinery
// carries them: band keys hold harness lists, the promote key holds the threshold.
const TIER_GRADES=['deep','balanced-deep','balanced','light','mini'];
const TIER_BANDS=['primary','relief','last_resort'];
const TIER_CYCLE=[...TIER_BANDS,'none'];
const TIER_THRESHOLDS=[5,10,15,20,30,50];
const TIER_GRADES_BY_LEN=[...TIER_GRADES].sort((a,b)=>b.length-a.length);
const tierBandKey=(g,b)=>'allocation_tier_'+g+'_'+b;
const tierThresholdKey=g=>'allocation_tier_'+g+'_promote';
function parseTierKey(key){
  if(typeof key!=='string'||!key.startsWith('allocation_tier_'))return null;
  const rest=key.slice('allocation_tier_'.length);
  for(const g of TIER_GRADES_BY_LEN){
    if(!rest.startsWith(g+'_'))continue;
    const tail=rest.slice(g.length+1);
    if(tail==='promote')return {grade:g,threshold:true};
    if(TIER_BANDS.includes(tail))return {grade:g,band:tail};
    return null;
  }
  return null;
}
const tierValueKeys=g=>[...TIER_BANDS.map(b=>tierBandKey(g,b)),tierThresholdKey(g)];
function tierBandOf(s,g,h,src){
  const values=src||s.value;
  for(const b of TIER_BANDS)if((values[tierBandKey(g,b)]||[]).includes(h))return b;
  return 'none';
}
function bandWord(s,band){
  return band==='none'?text(s,'tier_unused','Not used'):text(s,'tier_'+band,band);
}
function tierThresholdText(s,v){
  return !v?text(s,'none','None'):String(v)+'%';
}
function tierGradeChanged(s,g){
  return TIER_BANDS.some(b=>!equal(s.base[tierBandKey(g,b)],s.value[tierBandKey(g,b)]))||
    s.base[tierThresholdKey(g)]!==s.value[tierThresholdKey(g)];
}
function tierGradeSummary(s,g){
  const parts=[];
  for(const b of TIER_BANDS){
    const list=s.value[tierBandKey(g,b)]||[];
    if(!list.length)continue;
    const th=s.value[tierThresholdKey(g)];
    parts.push(b==='relief'&&th?fill(text(s,'tier_relief_below','Relief (below {value}%)'),{value:th})+' '+list.join(' · '):
      bandWord(s,b)+' '+list.join(' · '));
  }
  return parts.join(' │ ')||'—';
}
function tierSummary(s){
  const parts=[];
  for(const b of ['relief','last_resort'])for(const h of Object.keys(harnesses)){
    const grades=TIER_GRADES.filter(g=>(s.value[tierBandKey(g,b)]||[]).includes(h));
    if(grades.length)parts.push(grades.join(' · ')+': '+h+' '+bandWord(s,b));
  }
  return parts.join(' · ')||'—';
}
function tierHarnesses(s,g){
  const placed=TIER_BANDS.flatMap(b=>s.value[tierBandKey(g,b)]||[]);
  const enabled=Array.isArray(s.policyData?.enabled)?s.policyData.enabled:Object.keys(harnesses);
  return [...enabled,...Object.keys(harnesses).filter(h=>placed.includes(h)&&!enabled.includes(h))]
    .filter(h=>harnesses[h]);
}
function tierThresholdOptions(s,g){
  return [...new Set([0,...TIER_THRESHOLDS,s.base[tierThresholdKey(g)],s.value[tierThresholdKey(g)]])]
    .filter(Number.isInteger).sort((a,b)=>a-b);
}
// Take values as the file has them now: a changed one keeps the person's choice.
function adopt(s,values){
  for(const [k,v] of Object.entries(values)){const own=changed(s,k);s.base[k]=v;if(!own)s.value[k]=Array.isArray(v)?[...v]:v;}
}
function loadTiers(s,profiles){
  if(!profiles||typeof profiles!=='object')return;
  let any=false;
  for(const g of TIER_GRADES){
    const p=profiles[g];if(!p||typeof p!=='object')continue;
    any=true;
    for(const b of TIER_BANDS)adopt(s,{[tierBandKey(g,b)]:Array.isArray(p[b])?p[b].filter(h=>typeof h==='string'):[]});
    adopt(s,{[tierThresholdKey(g)]:Number.isInteger(p.promote_relief_below)?p.promote_relief_below:0});
  }
  if(any)s.tierLoaded=true;
}
const home=s=>!s.page&&!s.pick&&s.query==null;
const itemName=(s,key)=>text(s,names[key]||key);
const harnessTitle=(s,page)=>harnesses[page]||text(s,page);
const tokens=n=>n===1000000?'1M':n&&n%1000===0?n/1000+'k':String(n??'—');

function create(before,labels={}){
  const base={...panel.defaults,...before};
  return {before,base,value:{...base},labels,page:'',index:0,query:null,pick:null,offset:0,
    models:null,readings:null,said:{},setBy:{},fleetBefore:null,decoder:new StringDecoder('utf8'),saved:[],failed:[],
    policyData:null,policyDraft:null,policyCaret:0,policyOpen:false,policySaving:false,
    policyFailed:false,policyColumns:60,policyGoal:null,policyRows:null,editorScroll:null,_editorView:null,
    tierLoaded:false,tierGrade:'',
    sceneOpen:false,sceneReturn:'settings',sceneOffset:0,scenePage:10};
}
const numText=v=>{const t=String(Number(v));return t.includes('.')||/[eE]/.test(t)?t:t+'.0';};
const fill=(tpl,obj)=>String(tpl).replace(/\{(\w+)\}/g,(m,k)=>obj[k]??m);
function cleanSentence(v){
  return String(v).replace(/[\x00-\x1f\x7f-\x9f\u2028\u2029]/g,' ').trim()
    .replace(/^(?:\d{1,3}\s*[.)]|[-*•])\s*/,'').trim();
}
function draftSentences(text){
  return String(text||'').split('\n').map(cleanSentence).filter(Boolean)
    .slice(0,POLICY_MAX_LINES).map(sentence=>sentence.slice(0,POLICY_MAX_CHARS));
}
function policySavedText(s){return (s.policyData?.sentences||[]).join('\n');}
function policyDirty(s){
  return s.policyOpen&&s.policyDraft!=null&&
    draftSentences(s.policyDraft).join('\n')!==draftSentences(policySavedText(s)).join('\n');
}
function policySummary(s){
  const data=s.policyData;
  if(!data)return text(s,'loading','Loading…');
  if(data.reason){const line=(data.lines||[])[0]||'';return line.slice(line.indexOf('=')+1)||text(s,'unread','Unavailable');}
  if(!data.sentences)return text(s,'policy_absent','None · Enter to write');
  if(data.counts)return fill(text(s,'policy_summary','Policy text {count} sentences · {changes} changed · {same} same · {unread} not translated'),data.counts);
  return fill(text(s,'policy_count','{count} sentences'),{count:data.sentences.length});
}
function policyCountWords(s){
  const data=s.policyData;
  if(!data?.sentences)return '';
  return fill(text(s,'policy_count','{count} sentences'),{count:data.counts?.count??data.sentences.length});
}
function policyLineParts(entry){
  const at=entry.indexOf('=');
  return {key:at<0?entry:entry.slice(0,at),value:at<0?'':entry.slice(at+1)};
}
function previewLinesOf(s){
  return (s.policyData?.preview||[]).map(policyLineParts).map(part=>part.value);
}
function loaded(s,kind,result){
  if(kind==='policy'){
    if(result?.ok&&result.policy)s.policyData=result.policy;
    return;
  }
  const values=result?.ok&&result[kind];
  if(kind==='harnesses'){s.readings=values||false;return;}
  if(kind==='fleet'){
    s.fleetBefore??=values||false;
    if(values)adopt(s,Object.fromEntries(fleetKeys.map(k=>[k,values[k]])));
    if(result?.policy)s.policyData=result.policy;
    if(result?.policy?.profiles)loadTiers(s,result.policy.profiles);
    const on=result?.policy?.enabled;
    if(on?.length)adopt(s,Object.fromEntries(Object.keys(harnesses).map(h=>[connectKey(h),on.includes(h)])));
  }else{
    s.models=values||false;
    for(const [h,data] of Object.entries(s.models)){
      for(const [name,pair] of Object.entries(data.profiles))s.base[profileKey(h,name)]=pair;
      for(const [target,cell] of Object.entries(data.follow))s.base[followKey(h,target)]=cell.state;
      s.base[windowKey(h)]=data.context;
    }
    Object.assign(s.value,Object.fromEntries(Object.entries(s.base).filter(([k])=>k.includes('/'))));
  }
}
function format(s,key,value){
  if(value==null)return '—';
  if(connectOf(key))return text(s,value?'connect_on':'connect_off',value?'connected':'disconnected');
  const tp=parseTierKey(key);
  if(tp)return tp.threshold?tierThresholdText(s,value):
    Array.isArray(value)&&value.length?value.join(' · '):'—';
  if(Array.isArray(value))return value.join('@');
  if(key.endsWith('/context-window'))return tokens(value)+' '+text(s,'tokens');
  if(key==='steward_interval'){
    const h=Math.floor(value/3600),m=Math.floor(value%3600/60),sec=value%60;
    return [h?h+text(s,'hours','h'):'',m?m+text(s,'minutes','m'):'',sec?sec+text(s,'seconds','s'):''].filter(Boolean).join(' ');
  }
  if(PREF_KEYS.includes(key))return value==='none'?text(s,'none','None'):value;
  if(NUMERIC_CHOICE_KEYS.includes(key))return numText(value);
  if(key in units)return value+(units[key]==='%'?'%':text(s,units[key]));
  if(key.includes('/follow/')){
    const back=!['keep','follow','held'].includes(value),word=back?'restore':value;
    return text(s,'follow_'+word,word)+(back?' '+value:'');
  }
  if(key.includes('/'))return value;
  const name=['theme','shade','position'].includes(key)?key+'_'+value:value;
  return s.labels?.[name]||String(value);
}
// What is still being read, or could not be.
const waiting=(s,source)=>source===null?text(s,'loading','Loading…'):text(s,'unread','Unavailable');
// A harness row's connection, as `cells` of [text, style]: the mark and the state from the settings file, then
// the obstacle its CLI's own answer named.
function connectionCells(s,h){
  const on=s.value[connectKey(h)],read=s.readings?.[h],checking=[' · '+text(s,'checking','checking'),'dim'];
  if(on===undefined)return {mark:[' ','dim'],cells:[[s.fleetBefore===null?text(s,'checking','checking'):text(s,'unread','Unavailable'),'dim']]};
  const why=read?.why,style=on?'lvl_g':'dim';
  return {mark:[on?'●':'○',style],cells:[[format(s,connectKey(h),on),style],
    ...(s.readings===null?[checking]:why&&why!=='ready'?[[' · '+text(s,'why_'+why,why),'lvl_y']]:[])]};
}
// The top group of a harness: the one setting, then what its CLI answered (read, never set here).
function connectionRows(s,h){
  const read=s.readings?.[h],group='connection',key=connectKey(h);
  const line=(name,label,judge)=>{
    const cells=read?judge(read):[[s.readings===null?text(s,'checking','checking'):text(s,'unread','Unavailable'),'dim']];
    return {key:'read:'+h+':'+name,page:h,group,name:label,cells,detail:read?.hint||''};
  };
  const good=['✓','lvl_g'],bad=['✕','lvl_r'],none=text(s,'connect_absent','not found');
  const usage=s.usage?.find(row=>row.harness===h)?.parts;
  return [{key,page:h,group,name:named(s,'connect_connected','connected to Hearting'),connect:h,locked:s.value[key]===undefined},
    line('installed',named(s,'connect_installed','installed'),r=>r.installed?[good,[' '+[h,r.version].filter(Boolean).join(' '),'dim']]:[bad,[' '+none,'dim']]),
    line('signed_in',named(s,'connect_signed_in','signed in'),r=>r.signed_in?[good]:!r.installed?[['—','dim']]:
      r.signed_in===null?[['? '+text(s,'why_unknown','sign-in not confirmed'),'dim']]:
      [bad,[' '+fill(text(s,'in_terminal','run {login}'),{login:r.login}),'dim']]),
    line('files',named(s,'connect_files','Hearting files'),r=>r.files?[good,[' '+text(s,'files_in_place','in place'),'dim']]:
      [s.base[key]?bad:['—','dim'],[' '+none,'dim']]),
    ...(usage?.length?[{key:'read:'+h+':usage',page:h,group,name:text(s,'usage','Usage'),cells:usage,detail:''}]:[])];
}
function rowsFor(s,page){
  const field=key=>({key,page,name:itemName(s,key),group:page||'Fleet',locked:!page&&!s.fleetBefore});
  if(page==='allocation'){
    const previewCount=s.policyData?.scenes?.length??
      (s.policyData?.preview?Math.max(0,s.policyData.preview.length-1):0);
    const previewTpl=text(s,'preview_all','Show all scenes');
    const previewName=previewCount?fill(previewTpl,{count:previewCount}):
      previewTpl.replace('{count}개 ','').replace('{count} scenes, ','').replace('{count}','').trim();
    return [...pages.allocation.map(field),
      {key:'allocation_tiers',page,name:text(s,'allocation_tiers','Tier candidates'),group:'allocation',
       tiers:true,locked:!s.tierLoaded,summary:tierSummary(s),
       dirty:TIER_GRADES.some(g=>tierGradeChanged(s,g))},
      {key:'allocation_policy',page,name:policySummary(s),group:'allocation',policy:true},
      {key:'allocation_preview_all',page,name:previewName,group:'allocation',previewAll:true}];
  }
  if(page==='tiers')return TIER_GRADES.map(g=>({key:'allocation_tier_'+g,page,name:g,
    group:'allocation_tiers',tierList:g,summary:tierGradeSummary(s,g),dirty:tierGradeChanged(s,g)}));
  if(page==='tier'){
    if(!TIER_GRADES.includes(s.tierGrade))return [];
    const g=s.tierGrade;
    return [...tierHarnesses(s,g).map(h=>({key:'allocation_tier_'+g+'_'+h,page,name:h,
        group:'allocation_tiers',tierGrade:g,tierHarness:h,
        dirty:tierBandOf(s,g,h)!==tierBandOf(s,g,h,s.base)})),
      {key:tierThresholdKey(g),page,name:text(s,'tier_threshold','Switch-to-relief threshold'),
       group:'allocation_tiers',tierGrade:g,tierThreshold:true,options:tierThresholdOptions(s,g)}];
  }
  if(pages[page])return pages[page].map(field);
  if(!page){
    const folder=(key,group,summary,dirty,locked=false)=>({key,group,name:harnessTitle(s,key),summary,dirty,locked,folder:true});
    const v=s.value,show=k=>format(s,k,v[k]);
    return [...Object.entries(pages).filter(([key])=>key!=='allocation').map(([key,keys])=>folder(key,'panel',
      key==='placement'?[show('layout'),show('position'),show('side_width')].join(' · '):show('theme')+' · '+show('auxiliary'),
      keys.some(k=>changed(s,k)))),
      // A harness opens before its models are read, and when they cannot be: its connection stands apart from them.
      ...Object.keys(harnesses).map(h=>({...folder(h,'connect_harness',
        s.models?.[h]?(v[profileKey(h,'deep')]?.[0]||'—')+' · '+tokens(v[windowKey(h)]):waiting(s,s.models),
        edits(s).some(k=>k.startsWith(h+'/')||k===connectKey(h))),harness:h,...connectionCells(s,h)})),
      folder('allocation','Fleet',
        [show('allocation_strategy'),show('allocation_gate'),policyCountWords(s)].filter(Boolean).join(' · '),
        pages.allocation.some(k=>changed(s,k)),!s.fleetBefore),
      ...stewardKeys.map(field)];
  }
  if(!harnesses[page])return [];
  const connection=connectionRows(s,page),data=s.models?.[page];
  if(!data)return [...connection,{key:'models:'+page,page,name:text(s,'profiles'),group:'profiles',locked:true,models:true}];
  // One row for each profile: its model (Enter), and beside it what a newer version does to it (`←→`). A name that stands for the
  // newest model (`newest`: the model it is now) has nothing to set there.
  const profiles=Object.keys(data.profiles).map(name=>{
    const key=profileKey(page,name),held=s.value[key]?.[0],newest=held===s.base[key]?.[0]?data.newest?.[name]:data.aliases?.[held],found=newest?null:cellOf(s,page,name),own=ownFollow(s,page,name);
    return {key,page,name,group:'profiles',profile:true,newest,
      ...(found?{target:found[0],follow:own||followKey(page,found[0]),options:['keep','follow',!own&&found[1].undo].filter(Boolean)}:{})};
  });
  return [...connection,...profiles,{key:windowKey(page),page,name:text(s,'context_window'),group:'window_group',options:data.windows}];
}
function items(s){
  const query=s.query?.trim().toLowerCase();
  if(s.pick){
    const {page,name,model}=s.pick,data=s.models[page],efforts=data.choices.find(([id])=>id===model)?.[1];
    const choices=efforts||[...data.choices.map(([id])=>id),...(data.clearable.includes(name)?['off']:[])];
    const newest=id=>efforts?undefined:data.aliases?.[id],some=!efforts&&choices.some(newest);
    return choices.filter(id=>!query||id.toLowerCase().includes(query))
      .map(id=>({name:id,group:efforts?'effort':newest(id)?'newest':some?'pinned':'model',newest:newest(id)}));
  }
  if(s.query==null)return rowsFor(s,s.page);
  const all=[...rowsFor(s,'').filter(r=>!r.folder),...Object.keys({...pages,...harnesses}).flatMap(p=>rowsFor(s,p))];
  return all.filter(r=>!query||[r.name,r.key,r.group,r.page,text(s,r.group),r.target,format(s,r.key,s.value[r.key])]
    .join(' ').replaceAll('_',' ').toLowerCase().includes(query.replaceAll('_',' ')));
}
function findIndex(rows,test){return Math.max(0,rows.findIndex(test));}
function leaveSearch(s){
  s.query=null;s.index=s.returnIndex;s.offset=0;
}
function back(s){
  if(s.query!=null)leaveSearch(s);
  else if(s.pick?.model){
    const model=s.pick.model;s.pick.model=null;s.index=findIndex(items(s),r=>r.name===model);
  }else if(s.pick){s.index=s.pick.index;s.pick=null;}
  else if(s.page==='tier'){const g=s.tierGrade;s.page='tiers';s.tierGrade='';s.index=findIndex(rowsFor(s,'tiers'),r=>r.tierList===g);}
  else if(s.page==='tiers'){s.page='allocation';s.index=findIndex(rowsFor(s,'allocation'),r=>r.tiers);}
  else if(s.page){s.index=findIndex(rowsFor(s,''),r=>r.key===s.page);s.page='';}
  else return 'cancel';
}
function choose(s,r){
  if(!r)return;
  if(s.query!=null&&!s.pick){
    s.page=r.page;s.query=null;s.index=findIndex(rowsFor(s,s.page),item=>item.key===r.key);return;
  }
  if(r.locked)return;
  if(s.pick){
    const p=s.pick;
    s.query=null;
    if(!p.model&&r.name!=='off'){
      p.model=r.name;
      s.index=findIndex(items(s),item=>item.name===s.value[p.key]?.[1]);return;
    }
    const linked=cellOf(s,p.page,p.name),shared=linked&&followKey(p.page,linked[0]);
    const held=linked&&s.value[ownFollow(s,p.page,p.name)||shared];
    s.value[p.key]=p.model?[p.model,r.name]:null;
    if(linked?.[1].profiles?.length>1){
      // The row keeps the state it showed, on the line it will have; back at its old model it reads the shared line again.
      // A state set on this very row goes with it, and the other rows of the shared line read what they had.
      const own=followKey(p.page,'profile/'+p.name);
      s.base[own]=s.base[shared];
      s.value[own]=ownFollow(s,p.page,p.name)&&['keep','follow'].includes(held)?held:s.base[own];
      if(s.setBy[shared]===p.name&&changed(s,p.key)||!readersOf(s,p.page,linked[1]).length)s.value[shared]=s.base[shared];
    }else if(linked){
      // Restoring the preceding model and choosing a new one edit the same line.
      if(!p.model||!['keep','follow'].includes(s.value[shared]))s.value[shared]=s.base[shared];
    }
    s.pick=null;s.index=p.index;
  }else if(r.policy){openPolicy(s);}
  else if(r.tiers){s.page='tiers';s.tierGrade='';s.index=0;}
  else if(r.tierList){s.tierGrade=r.tierList;s.page='tier';s.index=0;}
  else if(r.previewAll){s.sceneOpen=true;s.sceneReturn='settings';s.sceneOffset=0;}
  else if(r.folder){s.page=r.key;s.index=0;}
  else if(r.profile){
    s.pick={...r,index:s.index,model:null};
    s.index=findIndex(items(s),item=>item.name===(s.value[r.key]?.[0]||'off'));
  }else return adjust(s,r,1);
}
function adjust(s,r,step){
  if(!r||r.locked||r.folder||r.profile&&!r.follow||r.policy||r.previewAll||r.tiers||r.tierList||r.cells)return;
  const k=r.follow||r.key;
  if(r.connect){s.value[k]=!s.value[k];delete s.said[k];return;}
  if(r.tierHarness){
    const g=r.tierGrade,h=r.tierHarness,cur=tierBandOf(s,g,h);
    const next=TIER_CYCLE[(TIER_CYCLE.indexOf(cur)+step+TIER_CYCLE.length)%TIER_CYCLE.length];
    if(next!==cur){
      for(const b of TIER_BANDS){
        const bk=tierBandKey(g,b),list=s.value[bk]||[];
        if(list.includes(h))s.value[bk]=list.filter(x=>x!==h);
      }
      if(next!=='none')s.value[tierBandKey(g,next)]=[...(s.value[tierBandKey(g,next)]||[]),h];
    }
    return;
  }
  if(r.options){
    const opts=r.options;if(!opts.length)return;
    const i=opts.indexOf(s.value[k]);
    s.value[k]=opts[i<0?(step>0?0:opts.length-1):(i+step+opts.length)%opts.length];
    if(r.target){
      const profile=profileKey(r.page,r.name);
      if(!s.value[profile]||!['keep','follow'].includes(s.value[k]))s.value[profile]=s.base[profile];
      s.setBy[k]=r.name;
    }
  }else{
    s.value=panel.change(s.value,k,step);
    if(k in panel.defaults)return 'preview';
  }
}
function key(s,k){
  if(s.saving)return;
  if(s.sceneOpen)return sceneKey(s,k);
  if(s.policyOpen)return policyKey(s,k);
  const rows=items(s),n=rows.length;
  s.index=Math.min(s.index,Math.max(0,n-1));
  const r=rows[s.index];
  if(k==='\x1d')return 'cancel';
  if(k==='\x1b'){s.offset=0;return back(s);}
  if(k==='\x1b[A'||k==='\x1b[B'){s.index=n?(s.index+(k.endsWith('A')?-1:1)+n)%n:0;s.offset=0;return;}
  if(k==='\r'||k==='\n'){s.offset=0;return choose(s,r);}
  if(s.query!=null){
    if(k==='\x7f'||k==='\b')s.query=[...s.query].slice(0,-1).join('');
    else if(!/[\x00-\x1f\x7f-\x9f]/.test(k))s.query=[...s.query+k].slice(0,100).join('');
    s.index=s.offset=0;return;
  }
  if(k==='/'&&!s.pick?.model){s.query='';s.returnIndex=s.index;s.index=s.offset=0;return;}
  if(k==='\t'||k==='\x1b[Z'){
    const starts=rows.map((r,i)=>i===0||r.group!==rows[i-1].group?i:-1).filter(i=>i>=0);
    const pos=starts.findIndex(i=>rows[i].group===r?.group),step=k==='\t'?1:-1;
    s.index=starts[(pos+step+starts.length)%starts.length]||0;s.offset=0;return;
  }
  if(['\x1b[C','\x1b[D','+','-'].includes(k)){
    const step=k==='-'||k.endsWith('D')?-1:1;
    if(s.pick||r?.profile&&!r.follow){
      const id=s.pick?.model||(r?.profile?format(s,r.key,s.value[r.key]):r?.name)||'';
      s.offset=Math.max(0,Math.min([...id].length+24,s.offset+step*8));return;
    }
    return adjust(s,r,step);
  }
  if(!s.pick&&k==='s')return 'save';
  if(home(s)&&k==='d'){
    for(const keys of Object.values(pages))for(const name of keys)s.value[name]=panel.defaults[name];
    Object.assign(s.value,s.fleetBefore||{});
    for(const g of TIER_GRADES)for(const tk of tierValueKeys(g))
      if(tk in s.value)s.value[tk]=Array.isArray(s.base[tk])?[...s.base[tk]]:s.base[tk];
    return 'preview';
  }
}
const measureOf=str=>[...String(str)].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0);
function wrapPlain(str,columns,measure){
  // Break only between words (a blank or a joining dot): a word is never split,
  // and one wider than the line is cut with an ellipsis instead.
  const words=String(str).replace(/[\x00-\x1f\x7f-\x9f]/g,' ').split(/\s+/).filter(Boolean);
  const cut=word=>{let out='',used=0;for(const c of word){const w=measure(c);if(used+w>=columns)break;out+=c;used+=w;}return columns>0?out+'…':'';};
  const out=[];let cur='';
  for(const word of words){
    if(measure(word)>columns){if(cur){out.push(cur);cur='';}out.push(cut(word));continue;}
    if(!cur)cur=word;
    else if(measure(cur)+1+measure(word)<=columns)cur+=' '+word;
    else{out.push(cur);cur=word;}
  }
  if(cur||!out.length)out.push(cur);
  return out;
}
function openPolicy(s){
  s.policyOpen=true;s.policyGoal=null;s.policyFailed=false;s.editorScroll=null;
  if(s.policyDraft==null){s.policyDraft=policySavedText(s);s.policyCaret=[...s.policyDraft].length;}
}
function policyChars(s){return [...(s.policyDraft||'')];}
function clampCaret(s){s.policyCaret=Math.max(0,Math.min(policyChars(s).length,s.policyCaret||0));return s.policyCaret;}
function insertPolicyText(s,str){
  const chars=policyChars(s);let at=clampCaret(s);
  for(const c of String(str).replace(/\r\n?/g,'\n')){
    if(c==='\n'){
      if(chars.join('').split('\n').length>=POLICY_MAX_LINES)continue;
      chars.splice(at,0,c);at++;
    }else if(c==='\t'){if(edit.lineEnd(chars,at)-edit.lineStart(chars,at)>=POLICY_MAX_CHARS)continue;chars.splice(at,0,' ');at++;}
    else if(/[\x00-\x1f\x7f-\x9f]/.test(c))continue;
    else{
      if(edit.lineEnd(chars,at)-edit.lineStart(chars,at)>=POLICY_MAX_CHARS)continue;
      chars.splice(at,0,c);at++;
    }
  }
  s.policyDraft=chars.join('');s.policyCaret=at;s.policyGoal=null;s.policyFailed=false;s.editorScroll=null;
}
function cutPolicy(s,from,to){
  const chars=policyChars(s);if(to<=from)return;
  chars.splice(from,to-from);s.policyDraft=chars.join('');s.policyCaret=from;s.policyGoal=null;s.editorScroll=null;
}
function policyVertical(s,dir){
  const chars=policyChars(s),at=clampCaret(s),rows=s.policyRows;
  if(!rows||!rows.length)return false;
  const next=edit.vertical(chars,rows,at,dir,s.policyGoal,list=>measureOf(list.join('')));
  if(!next)return false;
  s.policyGoal=next.goal;s.policyCaret=next.at;s.editorScroll=null;return true;
}
function policyKey(s,k){
  if(s.policySaving&&(k==='\r'||k==='\n'))return;
  if(k==='\x1b'||k==='\x1d'){s.policyOpen=false;s.policyGoal=null;return;}
  if(k==='\t'||k==='\x1b[Z'){s.sceneOpen=true;s.sceneReturn='editor';s.sceneOffset=0;s.policyGoal=null;return;}
  if(k==='\x1b[5~'||k==='\x1b[6~'){
    const view=s._editorView||{start:0,page:10};
    const base=s.editorScroll==null?view.start:s.editorScroll;
    const step=Math.max(1,(view.page||10)-1);
    s.editorScroll=Math.max(0,base+(k==='\x1b[5~'?-step:step));
    return;
  }
  if(k==='\r'){
    const chars=policyChars(s),at=clampCaret(s);
    // `\` then Enter puts a line break in, as the question answer does.
    if(at>0&&chars[at-1]==='\\'&&chars.join('').split('\n').length<POLICY_MAX_LINES){
      chars[at-1]='\n';s.policyDraft=chars.join('');s.policyCaret=at;s.editorScroll=null;return;
    }
    return 'policy-save';
  }
  if(k==='\n'){insertPolicyText(s,'\n');return;}
  const chars=policyChars(s),at=clampCaret(s);
  const place=to=>{s.policyCaret=edit.moved(chars,at,to);s.policyGoal=null;s.editorScroll=null;};
  if(k==='\x1bb'){place('wordLeft');return;}
  if(k==='\x1bf'){place('wordRight');return;}
  if(k==='\x1bd'){cutPolicy(s,at,edit.wordRight(chars,at));return;}
  if(k==='\x1b\x7f'){cutPolicy(s,edit.wordLeft(chars,at),at);return;}
  if(k==='\x1b\r'||k==='\x1b\n'){insertPolicyText(s,'\n');return;}
  if(k.startsWith('\x1b')){
    if(k==='\x1b[A'||k==='\x1bOA'){if(!policyVertical(s,-1))s.policyGoal=null;return;}
    if(k==='\x1b[B'||k==='\x1bOB'){if(!policyVertical(s,1))s.policyGoal=null;return;}
    if(k==='\x1b[C'||k==='\x1bOC'){place(1);return;}
    if(k==='\x1b[D'||k==='\x1bOD'){place(-1);return;}
    if(edit.START.includes(k)){place('home');return;}
    if(edit.END.includes(k)){place('end');return;}
    if(edit.TEXT_START.includes(k)){place('start');return;}
    if(edit.TEXT_END.includes(k)){place('finish');return;}
    if(edit.WORD_LEFT.includes(k)){place('wordLeft');return;}
    if(edit.WORD_RIGHT.includes(k)){place('wordRight');return;}
    if(k==='\x1b[3~'){cutPolicy(s,at,edit.after(chars,at));return;}
    if(edit.WORD_DELETE.includes(k)){cutPolicy(s,at,edit.wordRight(chars,at));return;}
    return;
  }
  if(k.length>1){insertPolicyText(s,k);return;}
  if(k==='\x01'){place('home');return;}
  if(k==='\x05'){place('end');return;}
  if(k==='\x17'){cutPolicy(s,edit.wordLeft(chars,at),at);return;}
  if(k==='\x15'){cutPolicy(s,edit.lineStart(chars,at),at);return;}
  if(k==='\x0b'){cutPolicy(s,at,edit.lineEnd(chars,at));return;}
  if(k==='\x7f'||k==='\b'){cutPolicy(s,edit.before(chars,at),at);return;}
  if(k>=' ')insertPolicyText(s,k);
}
async function savePolicy(s,write){
  if(s.policySaving||!s.policyOpen)return false;
  const sentences=draftSentences(s.policyDraft||'');
  s.policySaving=true;s.policyFailed=false;
  try{
    const result=await write('allocation-policy',{sentences});
    if(result?.ok&&result.policy){
      s.policyData=result.policy;
      s.policyDraft=result.policy.sentences?result.policy.sentences.join('\n'):sentences.join('\n');
      s.policyCaret=Math.min(s.policyCaret,[...s.policyDraft].length);
      return true;
    }
    s.policyFailed=true;return false;
  }catch{s.policyFailed=true;return false;}
  finally{s.policySaving=false;}
}
function sceneTexts(s){
  if(s.sceneReturn==='editor'){
    const compared=(s.policyData?.lines||[]).map(policyLineParts)
      .filter(e=>e.key.startsWith('compare.')).map(e=>e.value);
    if(compared.length)return compared;
  }
  const pv=previewLinesOf(s);
  return pv.length>1?pv.slice(1):pv;
}
function sceneKey(s,k){
  if(k==='\x1b'||k==='\x1d'||k==='\t'||k==='\x1b[Z'){s.sceneOpen=false;return;}
  const step=Math.max(1,(s.scenePage||10)-1);
  if(k==='\x1b[A'||k==='\x1bOA')s.sceneOffset=Math.max(0,(s.sceneOffset||0)-1);
  else if(k==='\x1b[B'||k==='\x1bOB')s.sceneOffset=(s.sceneOffset||0)+1;
  else if(k==='\x1b[5~')s.sceneOffset=Math.max(0,(s.sceneOffset||0)-step);
  else if(k==='\x1b[6~')s.sceneOffset=(s.sceneOffset||0)+step;
}
function press(s,action){
  if(s.saving)return;
  if(s.sceneOpen&&action==='popup-close'){s.sceneOpen=false;return;}
  if(s.policyOpen&&action==='popup-close'){s.policyOpen=false;s.policyGoal=null;return;}
  if(action.startsWith('policy-caret:')){
    const [,row,col]=action.split(':').map((v,i)=>i?v:v),wrapped=Number(row),column=Number(col);
    const rows=s.policyRows||[],target=rows[wrapped];
    if(target){
      const chars=policyChars(s),lead=measureOf(target.lead??'');
      let at=target.start,width=lead;
      while(at<target.end){const j=edit.after(chars,at),w=chars.slice(at,j).reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0);
        if(width+w>column)break;width+=w;at=j;}
      s.policyCaret=at;s.policyGoal=null;
    }
    return;
  }
  if(action==='popup-close'||action==='cancel')return 'cancel';
  if(action==='back')return key(s,'\x1b');
  if(action==='apply')return key(s,'s');
  if(action==='defaults')return key(s,'d');
  if(action==='find')return key(s,'/');
  const [,index,op]=action.split(':');
  const row=items(s)[index];if(!row)return;
  s.index=Number(index);s.offset=0;
  if(op==='enter')return choose(s,row);
  if(op==='select')return row.folder||row.profile||row.policy||row.previewAll||row.tiers||row.tierList||s.pick||s.query!=null?choose(s,row):undefined;
  return adjust(s,row,op==='down'?-1:1);
}
function panelValues(s){return Object.fromEntries(Object.keys(panel.defaults).map(k=>[k,s.value[k]]));}
function modelChange(s,key){
  const [h,kind,...parts]=key.split('/'),name=parts.join('/'),value=s.value[key];
  if(kind==='profile')return value?[h,kind,name,...value]:[h,'profile-off',name,'off'];
  if(kind!=='follow')return [h,kind,value];
  const cell=s.models[h].follow[name],own=name.replace('profile/','');
  return cell?[h,kind,name,value,readersOf(s,h,cell)[0]||cell.profile]:[h,kind,cellOf(s,h,own)[0],value,own];
}
async function save(s,write){
  const keys=edits(s),fleet=keys.filter(k=>fleetKeys.includes(k)),models=keys.filter(k=>k.includes('/'));
  const panelKeys=keys.filter(k=>k in panel.defaults),connects=keys.filter(connectOf);
  // A changed tier sends all four of its lines: a grade the file does not hold yet
  // (balanced derived from light) is written as the whole block it read as.
  const tierGrades=[...new Set(keys.map(k=>parseTierKey(k)?.grade).filter(Boolean))];
  const tierKeys=tierGrades.flatMap(g=>tierValueKeys(g));
  const fleetAll=[...fleet,...tierKeys.filter(k=>!fleet.includes(k))];
  s.saving=true;s.failed=[];s.said={};s.saved=s.saved.filter(k=>!keys.includes(k));
  function done(k){s.base[k]=s.value[k];s.saved.push(k);}
  try{
    if(fleetAll.length){
      const result=await write('fleet-settings',Object.fromEntries(fleetAll.map(k=>[k,s.value[k]])));
      for(const k of fleetAll)if(result.ok||equal(result.committed?.[k],s.value[k]))done(k);
      if(result?.policy)s.policyData=result.policy;
    }
    // After the tiers: a harness the person just placed there keeps that place instead of the usual one.
    if(connects.length){
      const result=await write('harness-settings',Object.fromEntries(connects.map(k=>[connectOf(k),s.value[k]])));
      for(const k of connects)if(result.saved?.includes(connectOf(k)))done(k);
        else if(result.said?.[connectOf(k)])s.said[k]=result.said[connectOf(k)];
      if(result.fleet)loaded(s,'fleet',{ok:true,fleet:result.fleet,policy:result.policy});
    }
    if(models.length){
      const result=await write('model-settings',models.map(k=>modelChange(s,k)));
      for(const i of result.saved||[])done(models[i]);
      if(result.models){
        // A setter can write the file and still fail while projecting it.
        // Keep the original comparison and the draft until the action succeeds.
        const pending=models.filter(k=>!s.saved.includes(k)).map(k=>[k,s.base[k],s.value[k]]);
        // A failed pair still belongs to the originally displayed profile,
        // even when another window moved its reference in the meantime.
        const fresh={...result.models};
        for(const [k] of pending){
          const [h,kind,...parts]=k.split('/');
          fresh[h]??=s.models[h];
          const target=parts.join('/');
          if(kind==='follow'&&s.models[h].follow[target]){
            fresh[h]={...fresh[h],follow:{...fresh[h].follow,[target]:s.models[h].follow[target]}};
          }
        }
        loaded(s,'models',{ok:true,models:fresh});
        for(const [k,before,value] of pending){s.base[k]=before;s.value[k]=value;}
      }
    }
    if(panelKeys.length){
      const result=await write('display-settings',Object.fromEntries(panelKeys.map(k=>[k,s.value[k]])));
      if(result.ok){
        s.before=result.settings;
        Object.assign(s.base,result.settings);
        Object.assign(s.value,result.settings);
        panelKeys.forEach(done);
      }
    }
  }finally{
    s.saving=false;s.failed=keys.filter(k=>!s.saved.includes(k));
  }
  return !s.failed.length;
}

function drawScenes(s,{width,height,model={},configuration,cellWidth,background,ground}){
  const t=(k,f)=>text(s,k,f),measure=cellWidth||(str=>measureOf(str));
  const W=panel.popupWidth(width,'question'),inner=Math.max(1,W-4),room=Math.max(3,panel.popupRoom(height));
  const clean=str=>String(str??'').replace(/[\x00-\x1f\x7f-\x9f]/g,' ');
  const fit=(str,n)=>{
    str=clean(str);if(measure(str)<=n)return str;
    let out='',used=0;for(const c of str){used+=measure(c);if(used>=n)break;out+=c;}
    return n>0?out+'…':'';
  };
  const parts=(str,extra={})=>[{text:fit(str,inner),...extra}];
  const lines=sceneTexts(s).flatMap(value=>wrapPlain(value,inner,measure));
  const visible=Math.max(1,room-1);
  s.scenePage=visible;
  const maxStart=Math.max(0,lines.length-visible);
  const start=Math.max(0,Math.min(maxStart,s.sceneOffset||0));
  s.sceneOffset=start;
  const body=lines.slice(start,start+visible).map(line=>parts(line));
  body.push(parts(t('scenes_keys','↑↓ scroll · PgUp · PgDn page · Esc back'),{dim:true}));
  const view=panel.popup({cols:width,rows:height,kind:'question',model,configuration,cellWidth,background,ground,
    title:[{text:t('preview','Preview'),bold:true}],body});
  return {...view,groups:[],spins:[],motion:null,animated:false,blinks:false};
}

function drawPolicy(s,{width,height,model={},configuration,cellWidth,background,ground}){
  const t=(k,f)=>text(s,k,f),measure=cellWidth||(str=>measureOf(str));
  const W=panel.popupWidth(width,'question'),inner=Math.max(1,W-4),room=Math.max(3,panel.popupRoom(height));
  const clean=str=>String(str??'').replace(/[\x00-\x1f\x7f-\x9f]/g,' ');
  const fit=(str,n)=>{
    str=clean(str);if(measure(str)<=n)return str;
    let out='',used=0;for(const c of str){used+=measure(c);if(used>=n)break;out+=c;}
    return n>0?out+'…':'';
  };
  const parts=(str,extra={})=>[{text:fit(str,inner),...extra}];
  s.policyColumns=inner;
  const notice=s.policySaving?t('policy_translating','Translating…'):s.policyFailed?t('save_failed','Save failed'):
    s.policyData?.state==='translating'?t('policy_translating','Translating…'):
    policyDirty(s)?'* '+t('unsaved','unsaved'):'✓ '+t('saved','Saved');
  const chars=[...(s.policyDraft??'')],at=Math.max(0,Math.min(chars.length,s.policyCaret||0));
  const logical=[];{let start=0;for(let i=0;i<=chars.length;i++)if(i===chars.length||chars[i]==='\n'){logical.push({start,end:i});start=i+1;}}
  const rows=[];
  logical.forEach((line,li)=>{
    const lead=(li+1)+'. ',leadW=measure(lead),avail=Math.max(1,inner-leadW),segs=[];
    if(line.start===line.end)segs.push({start:line.start,end:line.end});
    else{let curStart=line.start,w=0;
      for(let i=line.start;i<line.end;i++){const cw=measure(chars[i]);if(w+cw>avail&&i>curStart){segs.push({start:curStart,end:i});curStart=i;w=0;}w+=cw;}
      segs.push({start:curStart,end:line.end});}
    segs.forEach((seg,si)=>rows.push({start:seg.start,end:seg.end,lead:si===0?lead:' '.repeat(leadW),leadW,line:li}));
  });
  let caretRow=0;for(let i=0;i<rows.length;i++)if(rows[i].start<=at)caretRow=i;
  const caretCol=rows[caretRow].leadW+measure(chars.slice(rows[caretRow].start,at).join(''));
  s.policyRows=rows;
  const content=[];
  content.push({parts:parts(notice,{bold:true})});
  content.push({parts:parts(t('allocation_policy','Policy text')+' — '+t('policy_hint','One line, one sentence'),{dim:true})});
  rows.forEach((row,wi)=>{
    const shown=chars.slice(row.start,row.end).join('');
    const lineParts=wi===caretRow?
      [{text:row.lead+chars.slice(row.start,at).join(''),caret:true,bold:true},
       ...(at<row.end?[{text:chars.slice(at,row.end).join('')}]:[])]:
      [{text:row.lead+shown}];
    content.push({parts:lineParts,draftRow:wi});
  });
  const entries=(s.policyData?.lines||[]).map(policyLineParts);
  const head=entries.find(e=>e.key==='policy');
  const sentences=entries.filter(e=>/^policy\.\d+$/.test(e.key));
  const compareHead=entries.find(e=>e.key==='compare');
  const sceneLines=entries.filter(e=>e.key.startsWith('compare.'));
  const result=[];
  if(s.policySaving)result.push({text:t('policy_translating','Translating…')});
  else{
    if(head)result.push({text:head.value,bold:true});
    else if(!s.policyData)result.push({text:t('loading','Loading…'),dim:true});
    // The sentence itself stands in the draft above: only its reading follows.
    const readRows=s.policyData?.policyRows;
    if(Array.isArray(readRows)&&readRows.length)readRows.forEach(row=>result.push({text:row.n+' '+row.text}));
    else sentences.forEach((e,i)=>{
      const mark='」 → ',at=e.value.indexOf(mark);
      result.push({text:(i+1)+' '+(at>=0?e.value.slice(at+mark.length):e.value)});
    });
    if(compareHead)result.push({text:compareHead.value,dim:true});
  }
  if(result.length){
    content.push({parts:parts(t('policy_result','Moved result'),{dim:true})});
    for(const line of result){const segs=wrapPlain(line.text,inner,measure);
      segs.forEach((seg,si)=>content.push({parts:[{...line,text:seg,bold:!!line.bold&&si===0}]}));}
  }
  const caretBody=content.findIndex(entry=>entry.draftRow===caretRow);
  const visible=Math.max(1,room-1);
  const maxStart=Math.max(0,content.length-visible);
  let start=s.editorScroll==null?(caretBody>visible-1?caretBody-visible+1:0):s.editorScroll;
  start=Math.max(0,Math.min(maxStart,start));
  // Past either end a page key stops there: the next one the other way moves at once.
  if(s.editorScroll!=null)s.editorScroll=start;
  s._editorView={start,page:visible,maxStart};
  const shownContent=content.slice(start,start+visible);
  const body=shownContent.map(entry=>entry.parts);
  body.push(parts(t('policy_keys','Enter save · Ctrl+J newline · Esc leave (draft kept)'),{dim:true}));
  const hits=[];
  shownContent.forEach((entry,bi)=>{
    if(entry.draftRow==null)return;
    const row=rows[entry.draftRow];let x=row.leadW;
    hits.push({row:bi,left:0,right:Math.max(0,row.leadW-1),action:'policy-caret:'+entry.draftRow+':0'});
    for(let i=row.start;i<row.end;i++){const w=measure(chars[i]);
      hits.push({row:bi,left:x,right:x+Math.max(1,w)-1,action:'policy-caret:'+entry.draftRow+':'+x});x+=w;}
    hits.push({row:bi,left:x,right:inner-1,action:'policy-caret:'+entry.draftRow+':'+x});
  });
  const view=panel.popup({cols:width,rows:height,kind:'question',model,configuration,cellWidth,background,ground,
    title:[{text:t('policy_title','Allocation policy text'),bold:true}],body});
  for(const hit of hits)if(hit.left<inner)view.hits.push({...hit,row:view.frame.top+hit.row+1,
    left:view.frame.left+2+hit.left,right:view.frame.left+2+Math.min(inner-1,hit.right)});
  const caretShown=caretBody-start;
  if(caretShown>=0&&caretShown<shownContent.length)
    view.cursor={row:view.frame.top+1+caretShown,col:view.frame.left+2+Math.min(inner-1,caretCol)};
  return {...view,groups:[],spins:[],motion:null,animated:false,blinks:false};
}

function draw({width,height,settings,model={},configuration,cellWidth,background,ground}){
  const s=settings.base?settings:{...create(settings.value,model.labels),...settings};
  s.labels=model.labels||s.labels;
  // The usage the panel already shows, as it stood when this list was first drawn (a row must not come in under the cursor).
  if(model.usage?.length)s.usage??=model.usage;
  const t=(k,f)=>text(s,k,f),measure=cellWidth||(str=>[...str].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0));
  const inner=Math.max(1,Math.min(width,panel.popupWidth(width))-4),room=Math.min(20,panel.popupRoom(height));
  const clean=str=>String(str??'').replace(/[\x00-\x1f\x7f-\x9f]/g,' ');
  const fit=(str,n)=>{
    str=clean(str);if(measure(str)<=n)return str;
    let out='',used=0;for(const c of str){used+=measure(c);if(used>=n)break;out+=c;}
    return n>0?out+'…':'';
  };
  const join=(left,right)=>{
    const value=fit(right,Math.max(0,inner-Math.min(measure(left)+1,Math.ceil(inner*.6))));
    const name=fit(left,inner-measure(value)-1);
    return name+' '.repeat(Math.max(0,inner-measure(value)-measure(name)))+value;
  };
  const parts=(str,extra={})=>[{text:fit(str,inner),...extra}];
  // A row of a name, a state in its own colors and a value at the right end. Short of cells the value goes first, then the state's end.
  const styles=model.styles||{},paint=([word,key])=>({text:word,...(styles[key]||{dim:key==='dim'})});
  const stateRow=(prefix,r,extra)=>{
    const lead=[{text:prefix,...extra},...(r.mark?[{...paint(r.mark),...extra},{text:' ',...extra}]:[]),{text:r.name,...extra}];
    const size=list=>list.reduce((n,part)=>n+measure(clean(part.text)),0),column=inner>=64?22:r.mark?15:18;
    const used=size(lead),out=[...lead,{text:' '.repeat(Math.max(1,column-used))}];let room=inner-size(out);
    for(const cell of r.cells){
      const part=Array.isArray(cell)?paint(cell):{...cell},word=fit(part.text,room);if(!word)break;
      out.push({...part,text:word});room-=measure(word);
    }
    const value=!r.folder||room<2?'':room>8?fit(r.summary,room-5)+'  ›':'›';
    out.push({text:' '.repeat(Math.max(0,room-measure(value)))},...(value?[{text:value,dim:true}]:[]));
    return out.map(part=>({...part,tint:extra.tint}));
  };
  if(s.sceneOpen)return drawScenes(s,{width,height,model,configuration,cellWidth,background,ground});
  if(s.policyOpen)return drawPolicy(s,{width,height,model,configuration,cellWidth,background,ground});
  const body=[],hits=[],rows=items(s),dirty=edits(s),search=s.query!=null,p=s.pick;
  const index=Math.min(s.index,Math.max(0,rows.length-1)),current=rows[index];
  const title=p?[harnesses[p.page],p.name,(p.model?'2/2 '+t('effort'):'1/2 '+t('model'))].join(' › '):
    s.page==='tiers'||s.page==='tier'?
      [t('title','Settings'),t('allocation','Allocation'),t('allocation_tiers','Tier candidates'),
       s.page==='tier'?s.tierGrade:''].filter(Boolean).join(' › '):
    [t('title','Settings'),s.page&&harnessTitle(s,s.page)].filter(Boolean).join(' › ');
  const notice=s.saving?t('saving','Saving…'):s.failed.length?t('save_failed','Save failed')+' '+s.failed.length:
    dirty.length?'* '+t('unsaved')+' '+dirty.length:'✓ '+t('saved','Saved');
  const hint=search?'/ '+s.query+'▏':p?.model?'1  '+p.model:'/ '+t('find','Find');
  if(room>2){
    body.push(parts(join(hint,notice),{bold:true}));
    if(!search&&!p?.model)hits.push({row:0,left:0,right:measure(hint)-1,action:'find'});
  }
  const lines=[];
  let selected=0;
  // The column for what a newer version does to a profile stands only where every profile's name and a piece of its model fit before it.
  const stateWide=Math.max(...['keep','follow','held','restore'].map(w=>measure(t('follow_'+w,w))),measure(t('newest','Newest'))-2);
  const profileNames=p?[]:rows.filter(r=>r.profile).map(r=>measure(r.name)),beside=inner-stateWide-6;
  const stated=profileNames.length>0&&beside>=3+Math.max(...profileNames)+7;
  for(const [i,r] of rows.entries()){
    const active=i===index,k=r.key,group=r.group;
    if(!i||rows[i-1].group!==group||search&&rows[i-1].page!==r.page){
      const word=(search&&r.page?harnessTitle(s,r.page)+' · ':'')+(group==='Fleet'?group:named(s,group));
      const end=group==='profiles'&&!search&&stated?' '+t('follow','When a newer version comes'):'';
      lines.push({parts:parts(word+' '+'─'.repeat(Math.max(0,inner-measure(word)-1-measure(end)))+end,{dim:true})});
    }
    if(r.policy&&s.page==='allocation'){
      const word=t('allocation_policy','Policy text');
      lines.push({parts:parts(word+' '+'─'.repeat(Math.max(0,inner-measure(word)-1)),{dim:true})});
    }
    if(r.previewAll&&s.page==='allocation'){
      const word=t('preview','Preview');
      lines.push({parts:parts(word+' '+'─'.repeat(Math.max(0,inner-measure(word)-1)),{dim:true})});
      const pv=previewLinesOf(s),sceneLines=pv.length>1?pv.slice(1):pv;
      const panels=s.policyData?.scenes||[];
      const shown=panels.length?panels.slice(0,2).map(scene=>
        join(scene.name||scene.label||'',scene.pick?scene.reason?scene.pick+' · '+scene.reason:scene.pick:''))
        :sceneLines.slice(0,2);
      for(const value of shown)lines.push({parts:parts(value,{dim:true})});
    }
    if(active)selected=lines.length;
    const prefix=(active?'▶':' ')+(r.dirty||k&&changed(s,k)||r.follow&&changed(s,r.follow)?'*':s.saved.includes(k)||s.saved.includes(r.follow)?'✓':' ')+' ';
    const buttons=[],arrow=!p&&!search&&!r.folder&&!r.profile&&!r.locked&&!r.policy&&!r.previewAll&&!r.tiers&&!r.tierList&&!r.cells;
    let value;
    if(p){
      const pair=s.base[p.key],saved=p.model?pair?.[0]===p.model&&pair[1]===r.name:(pair?.[0]||'off')===r.name;
      value=[r.newest&&fill(t('newest_now','now {model}'),{model:r.newest}),saved&&'✓ '+t('saved','Saved')].filter(Boolean).join('   ');
    }else if(r.locked){
      value=waiting(s,r.models?s.models:s.fleetBefore);
    }else if(r.folder)value=r.summary+'  ›';
    else if(r.policy)value=t('policy_edit','Enter to edit');
    else if(r.previewAll)value='';
    else if(r.tiers)value=r.summary;
    else if(r.tierList)value=r.summary+'  ›';
    else if(r.tierHarness)value=bandWord(s,tierBandOf(s,r.tierGrade,r.tierHarness));
    else value=format(s,k,s.value[k]);
    // The model to put back stands in the place of the one it has.
    const f=r.follow&&s.value[r.follow],back=!!f&&!['keep','follow','held'].includes(f);
    if(back)value=f;
    let str;
    if(arrow){
      const v=fit(value,Math.max(1,inner-Math.min(16,Math.ceil(inner*.45))-5)),button='‹ '+v+' ›';
      const left=inner-measure(button);
      str=fit(prefix+r.name,left-1);str+=' '.repeat(Math.max(0,left-measure(str)))+button;
      buttons.push({left,right:left+1,action:'row:'+i+':down'},{left:inner-2,right:inner-1,action:'row:'+i+':up'});
    }else if(r.profile&&stated){
      const say=(w,wide)=>w+' '.repeat(Math.max(0,wide-measure(w))),head=prefix+r.name;
      const end=r.newest?'  '+say(t('newest','Newest'),stateWide+2):f?'‹ '+say(t('follow_'+(back?'restore':f),f),stateWide)+' ›':'';
      const v=fit(value,beside-measure(head)-1);
      str=head+' '.repeat(Math.max(1,beside-measure(head)-measure(v)))+v+'  '+end;
      if(f)buttons.push({left:beside+2,right:beside+3,action:'row:'+i+':down'},{left:inner-2,right:inner-1,action:'row:'+i+':up'});
    }else str=value?join(prefix+r.name,value):prefix+r.name;
    buttons.push({left:0,right:inner-1,action:'row:'+i+':select'});
    lines.push({parts:r.cells?stateRow(prefix,r,{tint:active,bold:active}):
      parts(str,{tint:active,bold:active,dim:!!r.locked}),buttons});
  }
  if(!rows.length)lines.push({parts:parts(t('empty','No matches'),{dim:true})});
  // Reserve keys first. The list scrolls within the same frame on every screen.
  const foot=Math.max(0,Math.min(4,room-body.length-1,Math.max(1,room-3))),available=room-body.length-foot;
  const start=Math.max(0,Math.min(lines.length-available,selected-available+1));
  for(const line of lines.slice(start,start+available)){
    for(const hit of line.buttons||[])hits.push({...hit,row:body.length});
    body.push(line.parts);
  }
  while(body.length<room-foot)body.push([]);
  function keyName(k){
    if(k==='allocation_preview_all')return t('preview_all','Show all scenes');
    if(k==='allocation_policy')return t('allocation_policy','Policy text');
    const tp=parseTierKey(k);
    if(tp)return tp.threshold?tp.grade+' '+t('tier_threshold','Switch-to-relief threshold'):
      tp.grade+' '+bandWord(s,tp.band);
    if(connectOf(k))return harnesses[connectOf(k)]+' '+named(s,'connect_connected','connected to Hearting');
    if(!k.includes('/'))return itemName(s,k);
    const [h,kind,...name]=k.split('/');
    if(kind!=='follow')return harnesses[h]+' '+(kind==='context-window'?t('context_window'):name[0]);
    const cell=s.models?.[h]?.follow[name.join('/')];
    return harnesses[h]+' '+(cell?readersOf(s,h,cell).join(' · '):name.at(-1))+' · '+t('follow','When a newer version comes');
  }
  const delta=k=>keyName(k)+'   '+format(s,k,s.base[k])+(changed(s,k)?' → '+format(s,k,s.value[k]):'');
  if(foot>=4)body.push(parts('─'.repeat(inner),{dim:true}));
  // Why a connection was not saved takes both lines: the command's own words, whole where they fit.
  const refused=!p&&!search&&s.failed.length?s.said[current?.key]||Object.values(s.said)[0]:'';
  // (short of cells the mark goes first: the row has its own)
  const told=['* '+refused,refused].map(line=>wrapPlain(line,inner,measure)),why=refused?told.find(rows=>rows.length<3)||told[0]:[];
  if(why.length>1)why.splice(1,why.length,why.slice(1).join(' '));
  if(foot>=3&&why.length>1)body.push(parts(why[0]));
  else if(foot>=3){
    let detail='';
    if(current){
      if(p)detail=p.model?p.model+'   '+(s.base[p.key]?.[1]||'—')+' → '+current.name:current.name;
      else if(current.previewAll)detail='';
      else if(current.policy)detail=current.name;
      else if(current.tierHarness){
        const cur=tierBandOf(s,current.tierGrade,current.tierHarness),
          before=tierBandOf(s,current.tierGrade,current.tierHarness,s.base);
        detail=current.name+'   '+bandWord(s,before)+(cur!==before?' → '+bandWord(s,cur):'');
      }
      else if(current.tiers||current.tierList)detail=current.summary;
      else if(current.harness)detail=s.value[connectKey(current.harness)]===false?fill(t('harness_off','{name} · disconnected'),{name:current.name}):
        s.readings?.[current.harness]?.hint||current.summary;
      else if(current.newest)detail=delta(current.key)+'   '+fill(t('newest_now','now {model}'),{model:current.newest});
      else if(current.follow&&changed(s,current.follow))detail=[!stated&&'→ '+format(s,current.follow,s.value[current.follow]),
        changed(s,current.key)&&delta(current.key),delta(current.follow)].filter(Boolean).join('   ');
      // No column for it here: what the arrows set is said below, its value first.
      else if(current.follow&&!stated&&!changed(s,current.key))
        detail=format(s,current.follow,s.value[current.follow])+' · '+t('follow','When a newer version comes');
      else if(current.folder)detail=current.locked?waiting(s,s.fleetBefore):current.summary;
      else if(current.cells)detail=current.detail||current.name+'   '+current.cells.map(cell=>Array.isArray(cell)?cell[0]:cell.text).join('');
      else if(current.connect&&!current.locked&&!changed(s,current.key)){
        const read=s.value[current.key]?null:s.readings?.[current.connect];
        detail=read?.why==='absent'?read.hint:read?.why==='login'?t('connect_login_first'):t('connect_adjust');
      }
      else if(!current.locked)detail=delta(current.key);
    }
    const chars=[...detail];let from=Math.min(chars.length,s.offset);
    while(from>0&&measure(chars.slice(from-1).join(''))<inner)from--;
    body.push(parts(s.failed.length&&!p&&!search?'✓ '+t('saved','Saved')+' '+s.saved.length+'   '+s.saved.map(keyName).join(', '):
      (from?'…':'')+chars.slice(from).join('')));
  }
  if(foot>=2){
    const other=dirty.find(k=>k!==current?.key&&k!==current?.follow);
    const obstacle=current?.connect&&changed(s,current.key)&&s.value[current.key]&&s.readings?.[current.connect]?.why!=='ready'&&
      s.readings?.[current.connect]?.hint;
    const note=why.length?why.at(-1):search&&!p?t('search_hint','↑↓ Move · Enter Go to setting'):p?t('pick_hint','↑↓ Move · ←→ Read full name'):
      s.failed.length?'* '+t('save_failed','Save failed')+'   '+s.failed.map(keyName).join(', '):
      obstacle?obstacle:current?.key==='steward_interval'?t('interval_hint','10 min steps · 10 min–24 h'):
      other?'* '+delta(other):current?.profile?t(current.follow?'profile_keys':'profile_keys_newest','Enter Model · ←→ When a newer version comes'):t('keys','↑↓ Move · Tab Group · ←→ Adjust · Enter Open');
    body.push(parts(note,{dim:true}));
  }
  if(foot){
    const actions=search||p?[['row:'+index+':enter','Enter '+t('choose','Select')]]:
      [['apply','s '+t('save','Save')],...(home(s)?[['defaults','d '+t('defaults','Defaults')]]:[])];
    actions.push([home(s)?'cancel':'back','Esc '+(home(s)?t('cancel','Cancel'):t('back','Back'))]);
    const labelsWidth=actions.reduce((n,a)=>n+measure(a[1]),0);
    const gap=labelsWidth+3*(actions.length-1)<=inner?' · ':' ';
    if(labelsWidth+actions.length-1>inner)for(const a of actions)a[1]=a[1].split(' ')[0];
    let str='';
    for(const [action,word] of actions){
      if(str)str+=gap;
      hits.push({row:body.length,left:measure(str),right:measure(str+word)-1,action});str+=word;
    }
    body.push(parts(str,{bold:true}));
  }
  const view=panel.popup({cols:width,rows:height,model,configuration,cellWidth,background,ground,title:[{text:title,bold:true}],body});
  for(const hit of hits)if(hit.left<inner)view.hits.push({...hit,row:view.frame.top+hit.row+1,
    left:view.frame.left+2+hit.left,right:view.frame.left+2+Math.min(inner-1,hit.right)});
  if(search)view.cursor={row:view.frame.top+2,col:view.frame.left+3+Math.min(inner-1,measure('/ '+s.query))};
  return {...view,groups:[],spins:[],motion:null,animated:false,blinks:false};
}
module.exports={create,loaded,items,edits,key,press,draw,save,savePolicy,policyDirty,panelValues};
