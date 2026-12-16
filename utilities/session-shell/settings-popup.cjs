'use strict';
// One editor per opening. The backend owns the catalog, accepted actions and files.
// Keep the cursor, picker and search separate from the draft and the saved values.
const panel=require('./panel-view.cjs');
const {StringDecoder}=require('node:string_decoder');
const harnesses={claude:'Claude',codex:'Codex',opencode:'OpenCode'};
const pages={placement:['layout','position','side_width','narrow','bottom_rows'],
  appearance:['auxiliary','theme','shade','route_line','worker_box','rule_motion']};
const fleetKeys=Object.keys(panel.fleetDefaults);
const names={side_width:'width',bottom_rows:'height'};
const units={side_width:'cols',bottom_rows:'rows',allocation_window:'attempts',allocation_gate:'%',steward_max:'people'};
const equal=(a,b)=>a===b||Array.isArray(a)&&Array.isArray(b)&&a[0]===b[0]&&a[1]===b[1];
const changed=(s,k)=>!equal(s.base[k],s.value[k]);
const edits=s=>Object.keys(s.value).filter(k=>changed(s,k));
const profileKey=(h,p)=>h+'/profile/'+p;
const followKey=(h,target)=>h+'/follow/'+target;
const windowKey=h=>h+'/context-window';
const text=(s,key,fallback)=>s.labels?.['gear_'+key]||s.labels?.[key]||fallback||key.replaceAll('_',' ');
const home=s=>!s.page&&!s.pick&&s.query==null;
const itemName=(s,key)=>text(s,names[key]||key);
const harnessTitle=(s,page)=>harnesses[page]||text(s,page);
const tokens=n=>n===1000000?'1M':n&&n%1000===0?n/1000+'k':String(n??'—');

function create(before,labels={}){
  const base={...panel.defaults,...before};
  return {before,base,value:{...base},labels,page:'',index:0,query:null,pick:null,offset:0,
    models:null,fleetBefore:null,decoder:new StringDecoder('utf8'),saved:[],failed:[]};
}
function loaded(s,kind,result){
  const values=result?.ok&&result[kind];
  if(kind==='fleet'){
    s.fleetBefore=values||false;
    if(values)for(const k of fleetKeys)s.base[k]=s.value[k]=values[k];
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
  if(Array.isArray(value))return value.join('@');
  if(key.endsWith('/context-window'))return tokens(value)+' '+text(s,'tokens');
  if(key==='steward_interval'){
    const h=Math.floor(value/3600),m=Math.floor(value%3600/60),sec=value%60;
    return [h?h+text(s,'hours','h'):'',m?m+text(s,'minutes','m'):'',sec?sec+text(s,'seconds','s'):''].filter(Boolean).join(' ');
  }
  if(key in units)return value+(units[key]==='%'?'%':text(s,units[key]));
  if(key.includes('/follow/')&&!['keep','follow','held'].includes(value))return text(s,'restore','Restore')+' '+value;
  if(key.includes('/'))return value;
  const name=['theme','shade','position'].includes(key)?key+'_'+value:value;
  return s.labels?.[name]||String(value);
}
function rowsFor(s,page){
  const field=key=>({key,page,name:itemName(s,key),group:page||'Fleet',locked:!page&&!s.fleetBefore});
  if(pages[page])return pages[page].map(field);
  if(!page){
    const folder=(key,group,summary,dirty,locked=false)=>({key,group,name:harnessTitle(s,key),summary,dirty,locked,folder:true});
    const v=s.value,show=k=>format(s,k,v[k]);
    return [...Object.entries(pages).map(([key,keys])=>folder(key,'panel',
      key==='placement'?[show('layout'),show('position'),show('side_width')].join(' · '):show('theme')+' · '+show('auxiliary'),
      keys.some(k=>changed(s,k)))),
      ...Object.keys(harnesses).map(h=>folder(h,'models',(v[profileKey(h,'deep')]?.[0]||'—')+' · '+tokens(v[windowKey(h)]),
        edits(s).some(k=>k.startsWith(h+'/')),!s.models?.[h])),...fleetKeys.map(field)];
  }
  const data=s.models?.[page];if(!data)return [];
  const profiles=Object.keys(data.profiles).map(name=>({key:profileKey(page,name),page,name,group:'profiles',profile:true}));
  const follow=Object.entries(data.follow).map(([target,cell])=>({key:followKey(page,target),page,name:cell.profile,
    group:'follow',target,options:['keep','follow',cell.undo].filter(Boolean)}));
  return [...profiles,...follow,{key:windowKey(page),page,name:text(s,'context_window'),group:'window_group',options:data.windows}];
}
function items(s){
  const query=s.query?.trim().toLowerCase();
  if(s.pick){
    const {page,name,model}=s.pick,data=s.models[page],efforts=data.choices.find(([id])=>id===model)?.[1];
    const choices=efforts||[...data.choices.map(([id])=>id),...(data.clearable.includes(name)?['off']:[])];
    return choices.filter(id=>!query||id.toLowerCase().includes(query)).map(id=>({name:id,group:efforts?'effort':'model'}));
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
    s.value[p.key]=p.model?[p.model,r.name]:null;
    // Restoring the preceding model and choosing a new one edit the same line.
    const linked=Object.entries(s.models[p.page].follow).find(([,cell])=>cell.profile===p.name);
    if(linked){
      const follow=followKey(p.page,linked[0]);
      if(!p.model||!['keep','follow'].includes(s.value[follow]))s.value[follow]=s.base[follow];
    }
    s.pick=null;s.index=p.index;
  }else if(r.folder){s.page=r.key;s.index=0;}
  else if(r.profile){
    s.pick={...r,index:s.index,model:null};
    s.index=findIndex(items(s),item=>item.name===(s.value[r.key]?.[0]||'off'));
  }else return adjust(s,r,1);
}
function adjust(s,r,step){
  if(!r||r.locked||r.folder||r.profile)return;
  const k=r.key;
  if(r.options){
    const opts=r.options;if(!opts.length)return;
    const i=opts.indexOf(s.value[k]);
    s.value[k]=opts[i<0?(step>0?0:opts.length-1):(i+step+opts.length)%opts.length];
    if(r.target){
      const profile=profileKey(r.page,r.name);
      if(!s.value[profile]||!['keep','follow'].includes(s.value[k]))s.value[profile]=s.base[profile];
    }
  }else{
    s.value=panel.change(s.value,k,step);
    if(k in panel.defaults)return 'preview';
  }
}
function key(s,k){
  if(s.saving)return;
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
    if(s.pick||r?.profile){
      const id=s.pick?.model||(r?.profile?format(s,r.key,s.value[r.key]):r?.name)||'';
      s.offset=Math.max(0,Math.min([...id].length+24,s.offset+step*8));return;
    }
    return adjust(s,r,step);
  }
  if(!s.pick&&k==='s')return 'save';
  if(home(s)&&k==='d'){
    for(const keys of Object.values(pages))for(const name of keys)s.value[name]=panel.defaults[name];
    Object.assign(s.value,s.fleetBefore||{});return 'preview';
  }
}
function press(s,action){
  if(s.saving)return;
  if(action==='popup-close'||action==='cancel')return 'cancel';
  if(action==='back')return key(s,'\x1b');
  if(action==='apply')return key(s,'s');
  if(action==='defaults')return key(s,'d');
  if(action==='find')return key(s,'/');
  const [,index,op]=action.split(':');
  const row=items(s)[index];if(!row)return;
  s.index=Number(index);s.offset=0;
  if(op==='enter')return choose(s,row);
  if(op==='select')return row.folder||row.profile||s.pick||s.query!=null?choose(s,row):undefined;
  return adjust(s,row,op==='down'?-1:1);
}
function panelValues(s){return Object.fromEntries(Object.keys(panel.defaults).map(k=>[k,s.value[k]]));}
function modelChange(s,key){
  const [h,kind,...parts]=key.split('/'),name=parts.join('/'),value=s.value[key];
  if(kind==='profile')return value?[h,kind,name,...value]:[h,'profile-off',name,'off'];
  return kind==='follow'?[h,kind,name,value,s.models[h].follow[name].profile]:[h,kind,value];
}
async function save(s,write){
  const keys=edits(s),fleet=keys.filter(k=>fleetKeys.includes(k)),models=keys.filter(k=>k.includes('/'));
  const panelKeys=keys.filter(k=>k in panel.defaults);
  s.saving=true;s.failed=[];s.saved=s.saved.filter(k=>!keys.includes(k));
  function done(k){s.base[k]=s.value[k];s.saved.push(k);}
  try{
    if(fleet.length){
      const result=await write('fleet-settings',Object.fromEntries(fleet.map(k=>[k,s.value[k]])));
      for(const k of fleet)if(result.ok||result.committed?.[k]===s.value[k])done(k);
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
          if(kind==='follow'){
            const target=parts.join('/');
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

function draw({width,height,settings,model={},configuration,cellWidth,background,ground}){
  const s=settings.base?settings:{...create(settings.value,model.labels),...settings};
  s.labels=model.labels||s.labels;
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
  const body=[],hits=[],rows=items(s),dirty=edits(s),search=s.query!=null,p=s.pick;
  const index=Math.min(s.index,Math.max(0,rows.length-1)),current=rows[index];
  const title=p?[harnesses[p.page],p.name,(p.model?'2/2 '+t('effort'):'1/2 '+t('model'))].join(' › '):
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
  for(const [i,r] of rows.entries()){
    const active=i===index,k=r.key,group=r.group;
    if(!i||rows[i-1].group!==group||search&&rows[i-1].page!==r.page){
      const word=(search&&r.page?harnessTitle(s,r.page)+' · ':'')+(group==='Fleet'?group:t(group));
      lines.push({parts:parts(word+' '+'─'.repeat(Math.max(0,inner-measure(word)-1)),{dim:true})});
    }
    if(active)selected=lines.length;
    const prefix=(active?'▶':' ')+(r.dirty||k&&changed(s,k)?'*':s.saved.includes(k)?'✓':' ')+' ';
    const buttons=[],arrow=!p&&!search&&!r.folder&&!r.profile&&!r.locked;
    let value;
    if(p){
      const pair=s.base[p.key],saved=p.model?pair?.[0]===p.model&&pair[1]===r.name:(pair?.[0]||'off')===r.name;
      value=saved?'✓ '+t('saved','Saved'):'';
    }else if(r.locked){
      value=(r.folder?s.models:s.fleetBefore)===null?t('loading','Loading…'):t('unread','Unavailable');
    }else if(r.folder)value=r.summary+'  ›';
    else value=format(s,k,s.value[k]);
    let str;
    if(arrow){
      const v=fit(value,Math.max(1,inner-Math.min(16,Math.ceil(inner*.45))-5)),button='‹ '+v+' ›';
      const left=inner-measure(button);
      str=fit(prefix+r.name,left-1);str+=' '.repeat(Math.max(0,left-measure(str)))+button;
      buttons.push({left,right:left+1,action:'row:'+i+':down'},{left:inner-2,right:inner-1,action:'row:'+i+':up'});
    }else str=value?join(prefix+r.name,value):prefix+r.name;
    buttons.push({left:0,right:inner-1,action:'row:'+i+':select'});
    lines.push({parts:parts(str,{tint:active,bold:active,dim:!!r.locked}),buttons});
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
    if(!k.includes('/'))return itemName(s,k);
    const [h,kind,...name]=k.split('/');
    return harnesses[h]+' '+(kind==='context-window'?t('context_window'):kind==='profile'?name[0]:'follow '+name.join('/'));
  }
  const delta=k=>keyName(k)+'   '+format(s,k,s.base[k])+(changed(s,k)?' → '+format(s,k,s.value[k]):'');
  if(foot>=4)body.push(parts('─'.repeat(inner),{dim:true}));
  if(foot>=3){
    let detail='';
    if(current){
      if(p)detail=p.model?p.model+'   '+(s.base[p.key]?.[1]||'—')+' → '+current.name:current.name;
      else if(current.folder)detail=current.locked?(s.models===null?t('loading','Loading…'):t('unread','Unavailable')):current.summary;
      else if(!current.locked)detail=delta(current.key);
    }
    const chars=[...detail];let from=Math.min(chars.length,s.offset);
    while(from>0&&measure(chars.slice(from-1).join(''))<inner)from--;
    body.push(parts(s.failed.length&&!p&&!search?'✓ '+t('saved','Saved')+' '+s.saved.length+'   '+s.saved.map(keyName).join(', '):
      (from?'…':'')+chars.slice(from).join('')));
  }
  if(foot>=2){
    const other=dirty.find(k=>k!==current?.key);
    const note=search&&!p?t('search_hint','↑↓ Move · Enter Go to setting'):p?t('pick_hint','↑↓ Move · ←→ Read full name'):
      s.failed.length?'* '+t('save_failed','Save failed')+'   '+s.failed.map(keyName).join(', '):
      current?.key==='steward_interval'?t('interval_hint','10 min steps · 10 min–24 h'):
      other?'* '+delta(other):t('keys','↑↓ Move · Tab Group · ←→ Adjust · Enter Open');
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
module.exports={create,loaded,items,edits,key,press,draw,save,panelValues};
